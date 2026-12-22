"""The local record of runs and reservations.

SQLite's write lock makes "check the limits, then reserve" one step for every
process that uses the same state folder. Other machines, and another ``BLUEBOX_STATE`` on
this one, start from zero: this is not a shared budget. To move a ledger, it is frozen,
copied with SQLite's backup API and retired, and the copy is activated where it goes.
"""

from __future__ import annotations

import contextlib
import fcntl
import hashlib
import json
import os
import re
import secrets
import sqlite3
import stat
from collections.abc import Callable, Iterator
from dataclasses import dataclass, field
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path
from typing import Any

from .errors import BlueBoxError, InvalidInput, PolicyRefused, RunNotFound
from .runstate import DONE_STATES, SLOT_STATES, holds_slot

# Defined in runstate.py, and kept importable from here.
__all__ = ["DONE_STATES", "SLOT_STATES"]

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


def _holding(db: sqlite3.Connection, now: float) -> int:
    """How many runs hold a place among the active runs (runstate.holds_slot)."""
    rows = db.execute(
        "SELECT run_id, spec_hash, state, created_unix, reserved_micros, data FROM runs "
        "WHERE state != 'voided'"  # it never reached the provider, so it never holds one
    ).fetchall()
    return sum(holds_slot(Ledger._record(row), now) for row in rows)


def _previous_voids(earlier: Record) -> list[dict[str, Any]]:
    """What is kept of a voided attempt when its key is used again: when, why, what was left."""
    kept = {
        "created_unix": earlier.created_unix,
        "spec_hash": earlier.spec_hash,
        "void_reason": earlier.data.get("void_reason"),
        "uploads": earlier.data.get("uploads"),
    }
    for name in ("workload", "cleanup"):
        if name in earlier.data:
            kept[name] = earlier.data[name]
    return [*earlier.data.get("previous_voids", []), kept]


LEDGER_FILE = "ledger.db"
# Anything here means that a ledger exists, or did: ``init --new-ledger`` never builds over it.
REMNANTS = (*(f"{LEDGER_FILE}{end}" for end in ("", "-journal", "-wal", "-shm")), "locks")
_SQLITE = b"SQLite format 3\x00"
LOCK_WAIT_S = 30.0  # how long to wait for another process's lock, then refuse
INSTALL_ID = re.compile(r"[0-9a-f]{12}")

# The owner's settings can be pinned. The record of pins is append-only, and its newest row is
# the pin. It is checked twice: by this version before it reserves, and by SQLite itself for
# every new run, so that a version that knows nothing of it (v0.2.0 included) fails too.
_APPEND_ONLY = "BEGIN SELECT RAISE(ABORT, 'blueboxctl: the record of pins is append-only'); END"
_PINS = (
    """CREATE TABLE IF NOT EXISTS pins (
  seq INTEGER PRIMARY KEY AUTOINCREMENT,
  version TEXT NOT NULL,
  parts TEXT NOT NULL,
  previous TEXT,
  unix REAL NOT NULL,
  tool_version TEXT NOT NULL,
  reason TEXT
)""",
    f"CREATE TRIGGER IF NOT EXISTS pins_kept_update BEFORE UPDATE ON pins {_APPEND_ONLY}",
    f"CREATE TRIGGER IF NOT EXISTS pins_kept_delete BEFORE DELETE ON pins {_APPEND_ONLY}",
    """CREATE TRIGGER IF NOT EXISTS pinned_settings BEFORE INSERT ON runs
WHEN EXISTS (SELECT 1 FROM pins)
  AND json_extract(NEW.data, '$.settings_version')
      IS NOT (SELECT version FROM pins ORDER BY seq DESC LIMIT 1)
BEGIN
  SELECT RAISE(ABORT, 'blueboxctl: this ledger is pinned to other settings');
END""",
)
# A ledger set up by `init --new-ledger` for a strict configuration belongs to it. This
# version checks the configuration's ledger_id; SQLite refuses a new run from a version that
# does not say which ledger it means, so an older version cannot add runs to it either.
_KEPT = "('install_id', 'mode', 'bound', 'created_unix', 'created_by')"
_IDENTITY = "BEGIN SELECT RAISE(ABORT, 'blueboxctl: this ledger keeps its identity'); END"
_BOUND = (
    """CREATE TRIGGER IF NOT EXISTS bound_ledger BEFORE INSERT ON runs
WHEN EXISTS (SELECT 1 FROM meta WHERE name = 'bound')
  AND json_extract(NEW.data, '$.ledger_id')
      IS NOT (SELECT value FROM meta WHERE name = 'install_id')
BEGIN
  SELECT RAISE(ABORT, 'blueboxctl: this ledger belongs to one configuration');
END""",
    f"CREATE TRIGGER IF NOT EXISTS meta_kept_update BEFORE UPDATE ON meta "
    f"WHEN OLD.name IN {_KEPT} {_IDENTITY}",
    f"CREATE TRIGGER IF NOT EXISTS meta_kept_delete BEFORE DELETE ON meta "
    f"WHEN OLD.name IN {_KEPT} {_IDENTITY}",
)


# Custody: whether this copy of the ledger may take new runs. "frozen" takes none, while the
# runs it holds can still be followed and settled; "retired" takes none and changes none, for
# good. An append-only record again; its newest row is the state, and a ledger without one is
# "active", as before. SQLite itself refuses a new run on a frozen or retired ledger, so a
# version that knows nothing of custody (v0.2.0 included) is refused too.
#
# These are marks inside one file. A copy made by other means keeps the mark it had then, and
# nothing here can tell two such copies apart: what stops another copy from submitting is
# that only one computer holds the right to act as the submitter identity.
CUSTODY_STATES = ("active", "frozen", "retired")
_LATEST = "(SELECT state FROM custody ORDER BY seq DESC LIMIT 1)"
_RETIRED = "BEGIN SELECT RAISE(ABORT, 'blueboxctl: this ledger is retired'); END"
_CUSTODY = (
    """CREATE TABLE IF NOT EXISTS custody (
  seq INTEGER PRIMARY KEY AUTOINCREMENT,
  state TEXT NOT NULL CHECK (state IN ('active', 'frozen', 'retired')),
  unix REAL NOT NULL,
  tool_version TEXT NOT NULL,
  reason TEXT,
  handover TEXT
)""",
    "CREATE TRIGGER IF NOT EXISTS custody_kept_update BEFORE UPDATE ON custody "
    "BEGIN SELECT RAISE(ABORT, 'blueboxctl: the record of custody is append-only'); END",
    "CREATE TRIGGER IF NOT EXISTS custody_kept_delete BEFORE DELETE ON custody "
    "BEGIN SELECT RAISE(ABORT, 'blueboxctl: the record of custody is append-only'); END",
    f"CREATE TRIGGER IF NOT EXISTS custody_retired_for_good BEFORE INSERT ON custody "
    f"WHEN {_LATEST} = 'retired' {_RETIRED}",
    f"""CREATE TRIGGER IF NOT EXISTS custody_no_new_runs BEFORE INSERT ON runs
WHEN {_LATEST} IN ('frozen', 'retired')
BEGIN
  SELECT RAISE(ABORT, 'blueboxctl: this ledger takes no new runs');
END""",
    f"CREATE TRIGGER IF NOT EXISTS custody_retired_update BEFORE UPDATE ON runs "
    f"WHEN {_LATEST} = 'retired' {_RETIRED}",
    f"CREATE TRIGGER IF NOT EXISTS custody_retired_delete BEFORE DELETE ON runs "
    f"WHEN {_LATEST} = 'retired' {_RETIRED}",
)


@dataclass(frozen=True)
class Custody:
    """The newest row of the record of custody, and how many rows there are."""

    state: str
    unix: float | None
    reason: str | None
    handover: str | None
    records: int


ACTIVE = Custody("active", None, None, None, 0)


def _custody(db: sqlite3.Connection) -> Custody:
    found = db.execute("SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'custody'")
    if found.fetchone():
        (count,) = db.execute("SELECT COUNT(*) FROM custody").fetchone()
        row = db.execute(
            "SELECT state, unix, reason, handover FROM custody ORDER BY seq DESC LIMIT 1"
        ).fetchone()
        if row is not None:
            return Custody(row[0], row[1], row[2], row[3], int(count))
    return ACTIVE


def custody_refused(custody: Custody, path: Path) -> PolicyRefused:
    when = "" if custody.unix is None else utc_text(custody.unix)
    if custody.state == "retired":
        return PolicyRefused(
            "ledger_retired",
            f"the ledger {path} was retired at {when or 'a hand-over'} (hand-over "
            f"{custody.handover}); it takes no run and changes no run",
        )
    since = f" since {when}" if when else ""
    return PolicyRefused(
        "ledger_frozen", f"the ledger {path} is frozen{since}, so it takes no new run"
    )


def utc_text(unix: float) -> str:
    return datetime.fromtimestamp(unix, UTC).isoformat(timespec="seconds").replace("+00:00", "Z")


def content_digest(db: sqlite3.Connection) -> str:
    """One hash of what the ledger holds: its identity, its runs and its pins.

    The record of custody is left out, because a hand-over changes it on purpose on both
    sides. A copy and its original have the same digest; any changed, missing or added run,
    pin or identity row changes it.
    """
    digest = hashlib.sha256()
    tables = {name for (name,) in db.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}
    for table, order in (("meta", "name"), ("runs", "run_id"), ("pins", "seq")):
        digest.update(f"{table}\n".encode())
        if table in tables:
            for row in db.execute(f"SELECT * FROM {table} ORDER BY {order}"):  # noqa: S608
                digest.update(json.dumps(list(row)).encode() + b"\n")
    return digest.hexdigest()


@dataclass(frozen=True)
class Backup:
    """What ``backup`` made."""

    path: Path
    install_id: str
    handover: str
    retired: bool
    runs: int
    digest: str
    file_sha256: str


@dataclass(frozen=True)
class Pin:
    """One row of the append-only record of pins."""

    version: str
    parts: dict[str, str]
    previous: str | None
    unix: float
    tool_version: str
    reason: str | None


def settings_changed(pinned: Pin, current: str, parts: dict[str, str] | None) -> PolicyRefused:
    """Name what changed. [workload] first: it is what moves the security boundary."""
    names = {"workload": "[workload]", "policy": "[policy]", "provider": "provider settings"}
    changed = [
        key for key in names if parts is not None and parts.get(key) != pinned.parts.get(key)
    ]
    code = {"workload": "workload_changed", "policy": "policy_changed"}.get(
        changed[0] if changed else "", "settings_changed"
    )
    what = " and ".join(names[key] for key in changed) or "the owner's settings"
    return PolicyRefused(
        code,
        f"this ledger is pinned to settings {pinned.version[:12]}; the configuration's {what} "
        f"changed since (now {current[:12]})",
    )


def _ledger_error(code: str, path: Path, text: str) -> InvalidInput:
    return InvalidInput(code, f"the ledger {path} {text}")


def missing_ledger(path: Path) -> InvalidInput:
    return _ledger_error(
        "ledger_missing", path, "does not exist, and strict state never starts a new one"
    )


def _classified(error: sqlite3.DatabaseError, path: Path) -> InvalidInput:
    """Locked or unreadable is not corrupt, and neither is missing."""
    name = str(getattr(error, "sqlite_errorname", ""))
    if name.startswith(("SQLITE_BUSY", "SQLITE_LOCKED")):
        return _ledger_error("ledger_unreadable", path, "is locked by another process")
    if name == "SQLITE_READONLY_ROLLBACK":
        return _ledger_error(
            "ledger_unreadable",
            path,
            "holds an interrupted write that must be rolled back first; the next command that "
            "writes to it, such as `blueboxctl list`, does that",
        )
    if name.startswith(("SQLITE_CANTOPEN", "SQLITE_PERM", "SQLITE_AUTH", "SQLITE_IOERR")):
        return _ledger_error("ledger_unreadable", path, f"cannot be read ({name})")
    if name.startswith("SQLITE_READONLY"):
        return _ledger_error("ledger_unreadable", path, f"cannot be written ({name})")
    return _ledger_error("ledger_corrupt", path, "is not a ledger that was set up by this tool")


def inspect(path: Path) -> None:
    """Refuse anything but a regular, readable SQLite file. Creates and changes nothing.

    A link is refused, not followed, and so is an empty file: a first setup that was cut
    off, or a truncated copy, is not a ledger with no runs.
    """
    try:
        info = os.lstat(path)
    except FileNotFoundError:
        raise missing_ledger(path) from None
    except OSError as error:
        raise _ledger_error(
            "ledger_unreadable", path, f"cannot be looked at ({type(error).__name__})"
        ) from None
    if stat.S_ISLNK(info.st_mode):
        raise _ledger_error("ledger_is_link", path, "is a link; links are not followed")
    if not stat.S_ISREG(info.st_mode):
        raise _ledger_error("ledger_corrupt", path, "is not a regular file")
    if info.st_size == 0:
        raise _ledger_error("ledger_corrupt", path, "is empty, so it holds no ledger")
    try:
        with os.fdopen(os.open(path, os.O_RDONLY | os.O_NOFOLLOW), "rb") as handle:
            header = handle.read(len(_SQLITE))
    except OSError as error:
        raise _ledger_error(
            "ledger_unreadable", path, f"cannot be read ({type(error).__name__})"
        ) from None
    if header != _SQLITE:
        raise _ledger_error("ledger_corrupt", path, "is not a ledger")


def _meta(db: sqlite3.Connection, name: str) -> str | None:
    row = db.execute("SELECT value FROM meta WHERE name = ?", (name,)).fetchone()
    return None if row is None else str(row[0])


def _pins(db: sqlite3.Connection) -> tuple[int, Pin | None]:
    """How many pins there were, and the newest one."""
    if db.execute("SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'pins'").fetchone():
        (count,) = db.execute("SELECT COUNT(*) FROM pins").fetchone()
        row = db.execute(
            "SELECT version, parts, previous, unix, tool_version, reason "
            "FROM pins ORDER BY seq DESC LIMIT 1"
        ).fetchone()
        if row is not None:
            return int(count), Pin(row[0], json.loads(row[1]), row[2], row[3], row[4], row[5])
    return 0, None


@dataclass(frozen=True)
class Summary:
    """What ``budget`` shows, read without a write lock and without writing."""

    install_id: str
    reserved_today: Decimal
    active_runs: int
    bound: bool
    created_unix: float | None
    created_by: str | None
    pins: int
    pin: Pin | None
    custody: Custody = ACTIVE
    digest: str | None = None


def read_only(folder: Path, mode: str, now: float) -> Summary | None:
    """None if there is no ledger file. Never creates or changes a file, not even a journal.

    A file that is there but cannot be read consistently is an error, never "no ledger":
    a budget must not look full because the ledger could not be read.
    """
    path = folder / LEDGER_FILE
    try:
        inspect(path)
    except InvalidInput as error:
        if error.code == "ledger_missing":
            return None
        raise
    db = sqlite3.connect(f"{path.absolute().as_uri()}?mode=ro", uri=True, timeout=LOCK_WAIT_S)
    try:
        install_id = _meta(db, "install_id")
        if install_id is None:
            raise _ledger_error("ledger_corrupt", path, "was never set up")
        found = _meta(db, "mode")
        if found is not None and found != mode:
            raise InvalidInput("wrong_state_folder", f"{folder} holds the records of {found} runs")
        (micros,) = db.execute(
            "SELECT COALESCE(SUM(reserved_micros), 0) FROM runs WHERE day = ?", (utc_day(now),)
        ).fetchone()
        active = _holding(db, now)
        created = _meta(db, "created_unix")
        count, pin = _pins(db)
        bound = _meta(db, "bound") == "1"
        created_by = _meta(db, "created_by")
        custody = _custody(db)
        digest = content_digest(db)
    except sqlite3.DatabaseError as error:
        raise _classified(error, path) from None
    finally:
        db.close()
    return Summary(
        install_id,
        Decimal(micros) / 1_000_000,
        int(active),
        bound,
        None if created is None else float(created),
        created_by,
        count,
        pin,
        custody,
        digest,
    )


def create_ledger(folder: Path, mode: str, *, bound: bool, tool_version: str, now: float) -> Ledger:
    """A new, empty ledger, on purpose. Never over anything that is there already.

    It is built under another name and linked into place, so a cut-off setup never leaves an
    empty or half-made ``ledger.db`` behind.
    """
    if folder.is_symlink():
        raise InvalidInput("state_path_link", f"the state folder {folder} is a link")
    folder.mkdir(parents=True, exist_ok=True, mode=0o700)
    if found := [name for name in REMNANTS if os.path.lexists(folder / name)]:
        raise InvalidInput(
            "ledger_exists",
            f"{folder} already holds {', '.join(found)}; a new ledger is never made over an "
            "old one, even an empty or broken one",
        )
    side = folder / f".{LEDGER_FILE}.new-{secrets.token_hex(4)}"
    os.close(os.open(side, os.O_CREAT | os.O_EXCL | os.O_RDWR | os.O_NOFOLLOW, 0o600))
    try:
        db = sqlite3.connect(side, isolation_level=None)
        try:
            db.execute("BEGIN IMMEDIATE")
            for statement in _SCHEMA.split(";"):
                if statement.strip():
                    db.execute(statement)
            rows = {
                "install_id": secrets.token_hex(6),
                "mode": mode,
                "created_unix": repr(now),
                "created_by": tool_version,
            }
            if bound:
                rows["bound"] = "1"
            db.executemany("INSERT INTO meta VALUES (?, ?)", rows.items())
            if bound:
                db.execute("SELECT json_extract('{}', '$.x')")  # fails here if SQLite lacks JSON
                for statement in _BOUND:
                    db.execute(statement)
            db.execute("COMMIT")
        finally:
            db.close()
        try:
            os.link(side, folder / LEDGER_FILE)  # refuses, like O_EXCL, if one appeared
        except FileExistsError:
            raise InvalidInput(
                "ledger_exists", f"{folder / LEDGER_FILE} appeared while the new one was made"
            ) from None
    finally:
        with contextlib.suppress(OSError):
            side.unlink()
    return Ledger(folder, mode, create=False)


class Ledger:
    def __init__(self, folder: Path, mode: str = "live", *, create: bool = True) -> None:
        """``create=False`` (strict state) opens only a ledger that was set up before.

        Then a missing, empty, linked, locked, unreadable or broken file is refused with its
        own code, and nothing is created: SQLite is asked to open the file read-write only.
        """
        self.folder = folder
        self.path = folder / LEDGER_FILE
        if create:
            folder.mkdir(parents=True, exist_ok=True, mode=0o700)
            os.close(os.open(self.path, os.O_CREAT | os.O_RDWR, 0o600))
            self.db = sqlite3.connect(self.path, timeout=30, isolation_level=None)
            self._set_up(mode)
            return
        inspect(self.path)
        uri = f"{self.path.absolute().as_uri()}?mode=rw"
        self.db = sqlite3.connect(uri, uri=True, timeout=LOCK_WAIT_S, isolation_level=None)
        try:
            if _meta(self.db, "install_id") is None:
                raise _ledger_error("ledger_corrupt", self.path, "was never set up")
            self._set_up(mode)
        except sqlite3.DatabaseError as error:
            self.db.close()
            raise _classified(error, self.path) from None
        except BlueBoxError:
            self.db.close()
            raise

    def _set_up(self, mode: str) -> None:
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
            raise InvalidInput(
                "wrong_state_folder", f"{self.folder} holds the records of {found} runs"
            )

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
    def bound(self) -> bool:
        """Whether this ledger belongs to the one configuration that names its install ID."""
        return _meta(self.db, "bound") == "1"

    @property
    def pin(self) -> Pin | None:
        return _pins(self.db)[1]

    @property
    def custody(self) -> Custody:
        return _custody(self.db)

    def check_custody(self) -> None:
        """Only an active ledger takes a new run."""
        if (custody := self.custody).state != "active":
            raise custody_refused(custody, self.path)

    def set_custody(self, state: str, *, now: float, tool_version: str, reason: str | None) -> bool:
        """Freeze ("frozen") or activate ("active") on purpose. Returns whether it changed.

        A retired ledger stays retired; only ``backup --retire`` retires one.
        """
        if state not in ("frozen", "active"):
            raise ValueError(state)
        with self._write() as db:
            current = _custody(db)
            if current.state == "retired":
                raise custody_refused(current, self.path)
            if current.state == state:
                return False
            for statement in _CUSTODY:
                db.execute(statement)
            db.execute(
                "INSERT INTO custody (state, unix, tool_version, reason) VALUES (?, ?, ?, ?)",
                (state, now, tool_version, reason),
            )
        return True

    def backup(
        self,
        target: Path,
        *,
        retire: bool,
        now: float,
        tool_version: str,
        reason: str | None,
    ) -> Backup:
        """A consistent copy, made with SQLite's backup API, never over an existing file.

        The copy is frozen: it takes no run until it is activated where it is used. While
        it is made, this ledger is locked for writing, so no run changes in between. With
        ``retire``, this is the hand-over: it needs a frozen ledger in which every run is
        finished, and it retires this ledger, for good, once the copy is complete and in
        place. Both carry the same hand-over ID. If it is cut off before that, this ledger
        is still the frozen original and the copy, if there is one, was never activated.
        """
        if os.path.lexists(target):
            raise InvalidInput("backup_exists", f"{target} already exists")
        handover = secrets.token_hex(8)
        with self._write() as db:  # no other process can write until this ends
            current = _custody(db)
            if current.state == "retired":
                raise custody_refused(current, self.path)
            if retire and current.state != "frozen":
                raise InvalidInput(
                    "ledger_not_frozen",
                    f"the ledger {self.path} is {current.state}; it is retired only from frozen",
                )
            marks = ",".join("?" * len(DONE_STATES))
            (unfinished,) = db.execute(
                f"SELECT COUNT(*) FROM runs WHERE state NOT IN ({marks})",  # noqa: S608
                DONE_STATES,
            ).fetchone()
            if retire and unfinished:
                raise PolicyRefused(
                    "ledger_busy",
                    f"{unfinished} run{'s are' if unfinished > 1 else ' is'} not finished; a "
                    "ledger is handed over only when every run is closed or voided",
                )
            (runs,) = db.execute("SELECT COUNT(*) FROM runs").fetchone()
            made = self._copy(target, handover, now, tool_version, reason)
            if retire:
                for statement in _CUSTODY:
                    db.execute(statement)
                db.execute(
                    "INSERT INTO custody (state, unix, tool_version, reason, handover) "
                    "VALUES ('retired', ?, ?, ?, ?)",
                    (now, tool_version, reason, handover),
                )
        return Backup(target, self.install_id, handover, retire, int(runs), *made)

    def _copy(
        self, target: Path, handover: str, now: float, tool_version: str, reason: str | None
    ) -> tuple[str, str]:
        """Copy, mark the copy frozen, check it, and only then link it into place."""
        side = target.parent / f".{target.name}.new-{secrets.token_hex(4)}"
        os.close(os.open(side, os.O_CREAT | os.O_EXCL | os.O_RDWR | os.O_NOFOLLOW, 0o600))
        try:
            # A second connection: this one holds the write lock, which still lets it read.
            source = sqlite3.connect(
                f"{self.path.absolute().as_uri()}?mode=ro", uri=True, timeout=LOCK_WAIT_S
            )
            copy = sqlite3.connect(side, isolation_level=None)
            try:
                source.backup(copy)
                copy.execute("BEGIN IMMEDIATE")
                for statement in _CUSTODY:
                    copy.execute(statement)
                copy.execute(
                    "INSERT INTO custody (state, unix, tool_version, reason, handover) "
                    "VALUES ('frozen', ?, ?, ?, ?)",
                    (now, tool_version, reason or "a copy made by backup", handover),
                )
                copy.execute("COMMIT")
                (check,) = copy.execute("PRAGMA integrity_check").fetchone()
                digest = content_digest(copy)
            finally:
                source.close()
                copy.close()
            if check != "ok":
                raise InvalidInput("backup_failed", f"the copy failed SQLite's check ({check})")
            with open(side, "rb") as handle:
                file_sha256 = hashlib.file_digest(handle, "sha256").hexdigest()
                os.fsync(handle.fileno())
            try:
                os.link(side, target)  # refuses, like O_EXCL, if one appeared
            except FileExistsError:
                raise InvalidInput("backup_exists", f"{target} appeared meanwhile") from None
            with contextlib.suppress(OSError):
                folder = os.open(target.parent, os.O_RDONLY)
                try:
                    os.fsync(folder)
                finally:
                    os.close(folder)
        finally:
            for leftover in (side, side.with_name(f"{side.name}-journal")):
                with contextlib.suppress(OSError):
                    leftover.unlink()
        return digest, file_sha256

    def check_settings(self, current: str, parts: dict[str, str] | None = None) -> None:
        pin = self.pin
        if pin is not None and pin.version != current:
            raise settings_changed(pin, current, parts)

    def pin_settings(
        self,
        version: str,
        parts: dict[str, str],
        *,
        change: bool,
        now: float,
        tool_version: str,
        reason: str | None,
    ) -> bool:
        """Pin the ledger to the owner's settings. Returns whether the pin changed.

        A different pin is replaced only with ``change``: that is the owner's deliberate step.
        Each pin is a new row of an append-only record, written in the same transaction.
        """
        with self._write() as db:
            if (custody := _custody(db)).state == "retired":
                raise custody_refused(custody, self.path)
            db.execute("SELECT json_extract('{}', '$.x')")  # fails here if SQLite lacks JSON
            for statement in _PINS:
                db.execute(statement)
            pinned = _pins(db)[1]
            if pinned is not None and pinned.version == version:
                return False
            if pinned is not None and not change:
                raise settings_changed(pinned, version, parts)
            db.execute(
                "INSERT INTO pins (version, parts, previous, unix, tool_version, reason) "
                "VALUES (?, ?, ?, ?, ?, ?)",
                (
                    version,
                    json.dumps(parts, sort_keys=True),
                    pinned and pinned.version,
                    now,
                    tool_version,
                    reason,
                ),
            )
        return True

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
            # First, and in the same transaction: a freeze that came first is never missed.
            if (custody := _custody(db)).state != "active":
                raise custody_refused(custody, self.path)
            # A voided run certainly never became a job, so its key is free again. Its record
            # is kept in the new one: the attempt is part of the history.
            earlier = self.find(run_id)
            if earlier is not None and earlier.state == "voided":
                db.execute("DELETE FROM runs WHERE run_id = ?", (run_id,))
                if earlier.data.get("uploads") != "none":
                    data = data | {"uploads": "possible"}  # its files may still be there
                data = data | {"previous_voids": _previous_voids(earlier)}
            found = db.execute("SELECT spec_hash FROM runs WHERE run_id = ?", (run_id,)).fetchone()
            if found:
                if found[0] != spec_hash:
                    raise InvalidInput(
                        "key_reused", "this idempotency key belongs to a different request"
                    )
                return self.get(run_id), False
            self.check_settings(str(data.get("settings_version")))
            # Runs whose compute may still exist count, whatever their state (runstate.py).
            # A run that came back after it was counted out (reopen, revise) can take the
            # count above the limit: it is never refused, but nothing new starts until then.
            active = _holding(db, now)
            if active >= max_active:
                raise PolicyRefused(
                    "too_many_active",
                    f"{active} runs hold a place among the active runs; the limit is {max_active}",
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

    def reopen(self, run_id: str, prepare: Callable[[Record], dict[str, Any] | None]) -> Record:
        """Put a held run, or one being cleaned up, back to ``pending``: it holds a slot again.

        ``prepare`` is given the record as it is now, inside the write lock, and returns its
        new data, or None to leave it. So a field that another command wrote a moment ago,
        such as a cancellation request, is neither lost nor a reason to give up. There is no
        check of ``max_active_runs``: the run's job exists, and a recovery is never refused.
        The reservation is not touched.
        """
        with self._write() as db:
            record = self.get(run_id)
            if record.state in ("held", "cleaning", "cleanup_failed"):
                data = prepare(record)
                if data is not None:
                    db.execute(
                        "UPDATE runs SET state = 'pending', data = ? WHERE run_id = ?",
                        (json.dumps(data), run_id),
                    )
        return self.get(run_id)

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
