"""The local record of runs and reservations.

SQLite's write lock makes "check the limits, then reserve" one step for every
process that uses the same state folder. Other machines, and another ``BLUEBOX_STATE`` on
this one, start from zero: this is not a shared budget.
"""

from __future__ import annotations

import contextlib
import fcntl
import json
import os
import secrets
import sqlite3
from collections.abc import Iterator
from dataclasses import dataclass, field
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path
from typing import Any

from .errors import InvalidInput, PolicyRefused, RunNotFound

# States in which compute might exist or still be created.
SLOT_STATES = ("prepared", "submitting", "submit_unknown", "pending", "running", "cancelling")
DONE_STATES = ("closed", "voided")

_SCHEMA = """
CREATE TABLE IF NOT EXISTS meta (name TEXT PRIMARY KEY, value TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS runs (
  run_id TEXT PRIMARY KEY,
  spec_hash TEXT NOT NULL,
  state TEXT NOT NULL,
  created_unix REAL NOT NULL,
  day TEXT NOT NULL,
  reserved_micros INTEGER NOT NULL CHECK (reserved_micros >= 0),
  data TEXT NOT NULL
);
"""


@dataclass
class Record:
    run_id: str
    spec_hash: str
    state: str
    created_unix: float
    reserved_usd: Decimal
    data: dict[str, Any] = field(default_factory=dict)

    @property
    def done(self) -> bool:
        return self.state in DONE_STATES


def _micros(amount: Decimal) -> int:
    return int((amount * 1_000_000).to_integral_value(rounding="ROUND_CEILING"))


def utc_day(unix: float) -> str:
    return datetime.fromtimestamp(unix, UTC).date().isoformat()


LEDGER_FILE = "ledger.db"
# A pinned policy is checked twice: by this version before it reserves, and by SQLite itself
# for every new run, so that a version that knows nothing of pinning fails too.
_PIN_TRIGGER = """
CREATE TRIGGER IF NOT EXISTS pinned_policy BEFORE INSERT ON runs
WHEN EXISTS (SELECT 1 FROM meta WHERE name = 'pinned_policy')
  AND json_extract(NEW.data, '$.policy_version')
      IS NOT (SELECT value FROM meta WHERE name = 'pinned_policy')
BEGIN
  SELECT RAISE(ABORT, 'blueboxctl: this ledger is pinned to another policy');
END
"""


def policy_changed(pinned: str, current: str) -> PolicyRefused:
    return PolicyRefused(
        "policy_changed",
        f"this ledger is pinned to policy {pinned}, and the configuration's [policy] is now "
        f"{current}",
    )


def missing_ledger(path: Path) -> InvalidInput:
    return InvalidInput(
        "ledger_missing",
        f"there is no ledger at {path}, and strict state never starts a new one",
    )


def _initialised(db: sqlite3.Connection) -> bool:
    try:
        row = db.execute("SELECT value FROM meta WHERE name = 'install_id'").fetchone()
    except sqlite3.DatabaseError:
        return False
    return row is not None


@dataclass(frozen=True)
class Summary:
    """What ``budget`` shows, read without a write lock and without writing."""

    install_id: str
    reserved_today: Decimal
    active_runs: int
    pinned_policy: str | None


def read_only(folder: Path, mode: str, now: float) -> Summary | None:
    """None if there is no ledger. Never creates or changes a file, not even a journal."""
    path = folder / LEDGER_FILE
    if not path.is_file():
        return None
    db = sqlite3.connect(f"{path.absolute().as_uri()}?mode=ro", uri=True, timeout=30)
    try:
        if not _initialised(db):
            return None
        found = db.execute("SELECT value FROM meta WHERE name = 'mode'").fetchone()
        if found is not None and found[0] != mode:
            text = f"{folder} holds the records of {found[0]} runs"
            raise InvalidInput("wrong_state_folder", text)
        (install_id,) = db.execute("SELECT value FROM meta WHERE name = 'install_id'").fetchone()
        pinned = db.execute("SELECT value FROM meta WHERE name = 'pinned_policy'").fetchone()
        (micros,) = db.execute(
            "SELECT COALESCE(SUM(reserved_micros), 0) FROM runs WHERE day = ?", (utc_day(now),)
        ).fetchone()
        marks = ",".join("?" * len(SLOT_STATES))
        (active,) = db.execute(
            f"SELECT COUNT(*) FROM runs WHERE state IN ({marks})",  # noqa: S608 - only "?" marks
            SLOT_STATES,
        ).fetchone()
    finally:
        db.close()
    return Summary(
        str(install_id), Decimal(micros) / 1_000_000, int(active), pinned and str(pinned[0])
    )


class Ledger:
    def __init__(self, folder: Path, mode: str = "live", *, create: bool = True) -> None:
        """``create=False`` (strict state) opens only a ledger that was set up before."""
        self.folder = folder
        self.path = folder / LEDGER_FILE
        if create:
            folder.mkdir(parents=True, exist_ok=True, mode=0o700)
            os.close(os.open(self.path, os.O_CREAT | os.O_RDWR, 0o600))
        else:
            try:
                os.close(os.open(self.path, os.O_RDWR | os.O_NOFOLLOW))
            except OSError:
                raise missing_ledger(self.path) from None
        self.db = sqlite3.connect(self.path, timeout=30, isolation_level=None)
        if not create and not _initialised(self.db):
            self.db.close()
            raise missing_ledger(self.path)
        with self._write() as db:
            for statement in _SCHEMA.split(";"):
                if statement.strip():
                    db.execute(statement)
            db.execute(
                "INSERT OR IGNORE INTO meta VALUES ('install_id', ?)", (secrets.token_hex(6),)
            )
            # A ledger without a mode, from an older version: its runs tell.
            row = db.execute("SELECT run_id FROM runs LIMIT 1").fetchone()
            own = mode if row is None else "simulated" if row[0].startswith("sim") else "live"
            db.execute("INSERT OR IGNORE INTO meta VALUES ('mode', ?)", (own,))
            (found,) = db.execute("SELECT value FROM meta WHERE name = 'mode'").fetchone()
        if found != mode:
            raise InvalidInput("wrong_state_folder", f"{folder} holds the records of {found} runs")

    @contextlib.contextmanager
    def _write(self) -> Iterator[sqlite3.Connection]:
        self.db.execute("BEGIN IMMEDIATE")
        try:
            yield self.db
        except BaseException:
            self.db.execute("ROLLBACK")
            raise
        self.db.execute("COMMIT")

    @property
    def install_id(self) -> str:
        row = self.db.execute("SELECT value FROM meta WHERE name = 'install_id'").fetchone()
        return str(row[0])

    @contextlib.contextmanager
    def run_lock(self, run_id: str) -> Iterator[None]:
        """One process at a time may submit, collect or clean a given run.

        The operating system drops the lock if the process dies.
        """
        folder = self.folder / "locks"
        folder.mkdir(exist_ok=True, mode=0o700)
        with (folder / run_id).open("w") as handle:
            fcntl.flock(handle, fcntl.LOCK_EX)
            yield

    @property
    def pinned_policy(self) -> str | None:
        row = self.db.execute("SELECT value FROM meta WHERE name = 'pinned_policy'").fetchone()
        return None if row is None else str(row[0])

    def check_policy(self, current: str) -> None:
        pinned = self.pinned_policy
        if pinned is not None and pinned != current:
            raise policy_changed(pinned, current)

    def pin_policy(self, version: str, *, change: bool) -> bool:
        """Pin the ledger to one policy. Returns whether the pin changed.

        A different pin is replaced only with ``change``: that is the owner's deliberate step.
        """
        with self._write() as db:
            db.execute("SELECT json_extract('{}', '$.x')")  # fails here if SQLite lacks JSON
            pinned = self.pinned_policy
            if pinned is not None and pinned != version and not change:
                raise policy_changed(pinned, version)
            db.execute("INSERT OR REPLACE INTO meta VALUES ('pinned_policy', ?)", (version,))
            db.execute(_PIN_TRIGGER)
        return pinned != version

    def reserved_today(self, now: float) -> Decimal:
        row = self.db.execute(
            "SELECT COALESCE(SUM(reserved_micros), 0) FROM runs WHERE day = ?", (utc_day(now),)
        ).fetchone()
        return Decimal(row[0]) / 1_000_000

    def reserve(
        self,
        run_id: str,
        spec_hash: str,
        amount: Decimal,
        now: float,
        data: dict[str, Any],
        *,
        max_active: int,
        max_day: Decimal,
    ) -> tuple[Record, bool]:
        """Return the run and whether it is new. Checking and reserving are atomic."""
        with self._write() as db:
            # A voided run certainly never became a job, so its key is free again.
            earlier = self.find(run_id)
            if earlier is not None and earlier.state == "voided":
                db.execute("DELETE FROM runs WHERE run_id = ?", (run_id,))
                if earlier.data.get("uploads") != "none":
                    data = data | {"uploads": "possible"}  # its files may still be there
            found = db.execute("SELECT spec_hash FROM runs WHERE run_id = ?", (run_id,)).fetchone()
            if found:
                if found[0] != spec_hash:
                    raise InvalidInput(
                        "key_reused", "this idempotency key belongs to a different request"
                    )
                return self.get(run_id), False
            self.check_policy(str(data.get("policy_version")))
            marks = ",".join("?" * len(SLOT_STATES))
            active = db.execute(
                f"SELECT COUNT(*) FROM runs WHERE state IN ({marks})",  # noqa: S608 - only "?" marks
                SLOT_STATES,
            ).fetchone()[0]
            if active >= max_active:
                raise PolicyRefused(
                    "too_many_active", f"{active} runs are active; the limit is {max_active}"
                )
            today = self.reserved_today(now)
            if today + amount > max_day:
                raise PolicyRefused(
                    "daily_limit",
                    f"today's estimates ${today} plus ${amount} pass the limit ${max_day}",
                )
            db.execute(
                "INSERT INTO runs VALUES (?, ?, 'prepared', ?, ?, ?, ?)",
                (run_id, spec_hash, now, utc_day(now), _micros(amount), json.dumps(data)),
            )
        return self.get(run_id), True

    @staticmethod
    def _record(row: tuple[Any, ...]) -> Record:
        return Record(
            row[0], row[1], row[2], row[3], Decimal(row[4]) / 1_000_000, json.loads(row[5])
        )

    _COLUMNS = "SELECT run_id, spec_hash, state, created_unix, reserved_micros, data FROM runs"

    def find(self, run_id: str) -> Record | None:
        row = self.db.execute(f"{self._COLUMNS} WHERE run_id = ?", (run_id,)).fetchone()
        return self._record(row) if row else None

    def get(self, run_id: str) -> Record:
        record = self.find(run_id)
        if record is None:
            raise RunNotFound("run_not_found", f"no run {run_id} in the local ledger")
        return record

    def all(self) -> list[Record]:
        rows = self.db.execute(f"{self._COLUMNS} ORDER BY created_unix DESC").fetchall()
        return [self._record(row) for row in rows]

    def update(
        self, run_id: str, state: str | None = None, *, expected: str | None = None, **data: Any
    ) -> Record:
        """Merge fields into the run. A finished run never reopens.

        With ``expected``, nothing is written if another process has moved the run on.
        """
        with self._write() as db:
            record = self.get(run_id)
            if not record.done and expected in (None, record.state):
                merged = record.data | data
                db.execute(
                    "UPDATE runs SET state = ?, data = ? WHERE run_id = ?",
                    (state or record.state, json.dumps(merged), run_id),
                )
        return self.get(run_id)

    def revise(
        self, seen: Record, state: str, data: dict[str, Any], amount: Decimal | None = None
    ) -> Record:
        """Replace a finished run, because its job or files came back. Nothing else may.

        ``amount`` reserves again what a voided run had released.
        """
        with self._write() as db:
            if self.get(seen.run_id) == seen and seen.done:
                db.execute(
                    "UPDATE runs SET state = ?, data = ?, "
                    "reserved_micros = MAX(reserved_micros, ?) WHERE run_id = ?",
                    (state, json.dumps(data), _micros(amount or Decimal(0)), seen.run_id),
                )
        return self.get(seen.run_id)

    def void(self, run_id: str, reason: str) -> Record:
        """Release a reservation. Only for runs that certainly never reached the provider."""
        with self._write() as db:
            data = self.get(run_id).data | {"void_reason": reason}
            db.execute(
                "UPDATE runs SET state = 'voided', reserved_micros = 0, data = ? "
                "WHERE run_id = ? AND state IN ('prepared', 'submitting')",
                (json.dumps(data), run_id),
            )
        return self.get(run_id)
