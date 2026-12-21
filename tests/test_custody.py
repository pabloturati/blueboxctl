"""Custody: a ledger can be frozen, copied consistently, and retired when it moves.

A ledger is active, frozen or retired. A frozen ledger takes no new run, while the runs it
holds can still be followed and settled. ``backup PATH`` copies it with SQLite's backup API;
the copy is frozen until it is activated where it is used. ``backup PATH --retire`` is the
hand-over: it needs a frozen ledger in which every run is finished, and retires it for good
once the copy is in place. A retired ledger takes no run and changes no run. Each step is a
row of an append-only record, and SQLite itself refuses a new run on a frozen or retired
ledger, so an older version cannot add one either.

These are marks inside one file: they make a stale copy refuse on the computer that holds
it. They cannot stop a copy made by other means, or someone who holds the submitter identity.
"""

from __future__ import annotations

import json
import os
import sqlite3
import stat
import subprocess
import sys
import time
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest
from conftest import Bench
from test_cli import Terminal
from test_policy_pin import old_run

from blueboxctl import ledger as ledger_module
from blueboxctl.ledger import ACTIVE, Ledger

RUN = ("run", "task.py", "--timeout", "1m", "--detach")
PLAN = ("plan", "task.py", "--timeout", "1m")


@pytest.fixture
def terminal(
    bench: Bench, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> Terminal:
    monkeypatch.chdir(bench.folder)
    made = Terminal(bench, capsys)
    monkeypatch.setenv("BLUEBOX_CONFIG", str(made.config))
    return made


def state() -> Path:
    return Path(os.environ["BLUEBOX_STATE"])


def refused(terminal: Terminal, *arguments: str) -> tuple[int, str]:
    code, data = terminal.json(*arguments)
    return code, data.get("error", {}).get("code", "")


def budget(terminal: Terminal) -> dict[str, Any]:
    code, data = terminal.json("budget")
    assert code == 0, data
    found: dict[str, Any] = data["ledger"]
    return found


def run_id(terminal: Terminal, key: str) -> str:
    code, data = terminal.json(*RUN, "--idempotency-key", key)
    assert code == 0, data
    return str(data["run_id"])


def move(copy: Path, folder: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Install a copy as the ledger of another state folder, and use that folder."""
    folder.mkdir(mode=0o700)
    copy.rename(folder / "ledger.db")
    monkeypatch.setenv("BLUEBOX_STATE", str(folder))


def reserve(ledger: Ledger, name: str) -> None:
    ledger.reserve(name, "h", Decimal("0.01"), 0, {}, max_active=999, max_day=Decimal(999))


# --- freeze and activate --------------------------------------------------------------------


def test_a_ledger_without_the_record_is_active(terminal: Terminal) -> None:
    assert Ledger(state()).custody == ACTIVE
    found = budget(terminal)
    assert found["custody"] == {
        "state": "active", "since": None, "reason": None, "handover": None, "records": 0,
    }  # fmt: skip
    assert "Custody" not in terminal.call("budget")[1], "nothing new to read by default"


def test_a_frozen_ledger_refuses_new_runs_and_still_settles_its_runs(terminal: Terminal) -> None:
    earlier = run_id(terminal, "a")
    connected = terminal.connected
    code, data = terminal.json("init", "--freeze", "--reason", "moving it")
    assert (code, data["custody_changed"], data["custody"]["state"]) == (0, True, "frozen")
    for arguments in (PLAN, RUN):
        assert refused(terminal, *arguments) == (3, "ledger_frozen")
    assert terminal.connected == connected, "refused before any client was made"
    code, _, errors = terminal.call(*RUN)
    assert "blueboxctl init --activate" in errors
    assert "no cloud job was created" in errors
    assert terminal.json("fetch", earlier)[0] == 0, "a run it holds is settled as before"
    assert terminal.json("list")[0] == 0
    found = budget(terminal)
    assert (found["custody"]["state"], found["custody"]["reason"]) == ("frozen", "moving it")
    assert "FROZEN since " in terminal.call("budget")[1]


def test_activate_takes_runs_again_and_every_step_is_recorded(terminal: Terminal) -> None:
    terminal.json("init", "--new-ledger")
    terminal.json("init", "--freeze", "--reason", "a")
    code, data = terminal.json("init", "--activate", "--reason", "b")
    assert (code, data["custody_changed"], data["custody"]["records"]) == (0, True, 2)
    assert terminal.json("init", "--activate")[1]["custody_changed"] is False
    assert terminal.json("init", "--freeze")[1]["custody_changed"] is True
    assert terminal.json("init", "--freeze")[1]["custody_changed"] is False
    terminal.json("init", "--activate")
    assert run_id(terminal, "b")
    rows = sqlite3.connect(state() / "ledger.db").execute(
        "SELECT state, reason, tool_version FROM custody ORDER BY seq"
    )
    assert [row[:2] for row in rows] == [
        ("frozen", "a"), ("active", "b"), ("frozen", None), ("active", None),
    ]  # fmt: skip


@pytest.mark.parametrize(
    "arguments",
    [
        ("init", "--freeze", "--activate"),
        ("init", "--freeze", "--new-ledger"),
        ("init", "--activate", "--pin-policy"),
        ("init", "--reason", "why"),
        ("init", "--freeze", "--reason", ""),
    ],
)
def test_custody_options_are_checked(terminal: Terminal, arguments: tuple[str, ...]) -> None:
    assert terminal.call(*arguments)[0] == 2


def test_the_record_of_custody_is_append_only(terminal: Terminal) -> None:
    terminal.json("init", "--new-ledger")
    terminal.json("init", "--freeze")
    db = sqlite3.connect(state() / "ledger.db")
    for statement in ("UPDATE custody SET state = 'active'", "DELETE FROM custody"):
        with pytest.raises(sqlite3.IntegrityError, match="append-only"):
            db.execute(statement)


def test_sqlite_itself_refuses_a_new_run_on_a_frozen_ledger(terminal: Terminal) -> None:
    terminal.json("init", "--new-ledger")
    terminal.json("init", "--freeze")
    db = sqlite3.connect(state() / "ledger.db")
    with pytest.raises(sqlite3.IntegrityError, match="takes no new runs"):
        db.execute("INSERT INTO runs VALUES ('old', 'h', 'prepared', 0, '1970-01-01', 0, '{}')")


def test_the_real_v020_cannot_add_a_run_to_a_frozen_ledger(v020: Path, bench: Bench) -> None:
    folder = bench.folder / "frozen"
    ledger = Ledger(folder)
    ledger.set_custody("frozen", now=0, tool_version="test", reason=None)
    ledger.db.close()
    output = old_run(v020, bench, folder, "f").splitlines()
    assert output == ["refused: blueboxctl: this ledger takes no new runs", "uploads: 0"]
    assert Ledger(folder).all() == []


# --- backup ---------------------------------------------------------------------------------


def test_a_backup_is_a_frozen_copy_and_the_ledger_stays_as_it_was(
    terminal: Terminal, tmp_path: Path
) -> None:
    run_id(terminal, "a")
    before = budget(terminal)
    copy = tmp_path / "copy.db"
    code, made = terminal.json("backup", str(copy), "--reason", "nightly")
    assert code == 0, made
    assert (made["retired"], made["runs"], made["install_id"]) == (False, 1, before["install_id"])
    assert made["content_sha256"] == before["content_sha256"]
    assert stat.S_IMODE(copy.stat().st_mode) == 0o600
    assert budget(terminal) == before, "the ledger itself is unchanged"
    db = sqlite3.connect(f"{copy.as_uri()}?mode=ro", uri=True)
    assert db.execute("PRAGMA integrity_check").fetchone() == ("ok",)
    assert ledger_module.content_digest(db) == before["content_sha256"]
    assert db.execute("SELECT state, reason, handover FROM custody").fetchall() == [
        ("frozen", "nightly", made["handover"])
    ]


def test_a_backup_never_replaces_a_file_and_never_makes_a_ledger(
    terminal: Terminal, tmp_path: Path
) -> None:
    taken = tmp_path / "taken.db"
    taken.write_text("mine")
    assert refused(terminal, "backup", str(tmp_path / "none.db")) == (2, "ledger_missing")
    assert not (tmp_path / "none.db").exists()
    assert not (state() / "ledger.db").exists(), "no ledger was created to be copied"
    run_id(terminal, "a")
    assert refused(terminal, "backup", str(taken)) == (2, "backup_exists")
    assert taken.read_text() == "mine"
    assert refused(terminal, "backup", str(tmp_path / "no" / "copy.db")) == (2, "usage")
    assert [path.name for path in tmp_path.glob(".*.new-*")] == [], "no half-made copy"


def test_a_backup_is_consistent_while_other_processes_write(tmp_path: Path) -> None:
    folder = tmp_path / "state"
    Ledger(folder).db.close()
    racers = [
        subprocess.Popen([sys.executable, "-c", WRITER, str(folder), f"w{i}", "40"])
        for i in range(4)
    ]
    time.sleep(0.3)
    ledger = Ledger(folder, create=False)
    made = ledger.backup(
        tmp_path / "copy.db", retire=False, now=0, tool_version="test", reason=None
    )
    ledger.db.close()
    for racer in racers:
        racer.wait(60)
    copy = sqlite3.connect(tmp_path / "copy.db")
    assert copy.execute("PRAGMA integrity_check").fetchone() == ("ok",)
    copied = set(copy.execute("SELECT * FROM runs"))
    assert len(copied) == made.runs
    final = set(sqlite3.connect(folder / "ledger.db").execute("SELECT * FROM runs"))
    assert copied <= final, "every copied run is whole, as it was written"


WRITER = """
import sys
from decimal import Decimal
from pathlib import Path
from blueboxctl.ledger import Ledger
folder, name, count = sys.argv[1:]
ledger = Ledger(Path(folder), create=False)
for index in range(int(count)):
    ledger.reserve(f"{name}-{index}", "h", Decimal("0.01"), 0, {}, max_active=999,
                   max_day=Decimal(999))
"""


# --- hand-over ------------------------------------------------------------------------------


def test_a_hand_over_needs_a_frozen_ledger_with_every_run_finished(
    terminal: Terminal, tmp_path: Path
) -> None:
    pending = run_id(terminal, "a")
    copy = tmp_path / "copy.db"
    assert refused(terminal, "backup", str(copy), "--retire") == (2, "ledger_not_frozen")
    terminal.json("init", "--freeze")
    assert refused(terminal, "backup", str(copy), "--retire") == (3, "ledger_busy")
    assert not copy.exists()
    assert budget(terminal)["custody"]["state"] == "frozen", "nothing was retired"
    assert terminal.json("fetch", pending)[0] == 0
    code, made = terminal.json("backup", str(copy), "--retire", "--reason", "to the new host")
    assert (code, made["retired"]) == (0, True)
    found = budget(terminal)["custody"]
    assert (found["state"], found["handover"], found["reason"]) == (
        "retired",
        made["handover"],
        "to the new host",
    )


def retired(terminal: Terminal, tmp_path: Path) -> tuple[str, dict[str, Any]]:
    """A ledger with one closed run, handed over to tmp_path / copy.db."""
    earlier = run_id(terminal, "a")
    assert terminal.json("fetch", earlier)[0] == 0
    terminal.json("init", "--freeze")
    code, made = terminal.json("backup", str(tmp_path / "copy.db"), "--retire")
    assert code == 0, made
    return earlier, made


def test_a_retired_ledger_takes_no_run_and_changes_no_run(
    terminal: Terminal, tmp_path: Path
) -> None:
    earlier, _ = retired(terminal, tmp_path)
    connected = terminal.connected
    for arguments in (
        PLAN,
        RUN,
        ("status", earlier),
        ("fetch", earlier),
        ("cancel", earlier),
        ("reconcile", earlier),
        ("reconcile",),
        ("init", "--activate"),
        ("init", "--freeze"),
        ("init", "--pin-policy"),
        ("backup", str(tmp_path / "again.db")),
    ):
        assert refused(terminal, *arguments) == (3, "ledger_retired"), arguments
    assert terminal.connected == connected
    assert terminal.json("list")[1]["runs"][0]["run_id"] == earlier, "it can still be read"
    assert terminal.json("init")[1]["custody"]["state"] == "retired"
    assert "RETIRED since " in terminal.call("budget")[1]
    db = sqlite3.connect(state() / "ledger.db")
    for statement in (
        "UPDATE runs SET state = 'pending'",
        "DELETE FROM runs",
        "INSERT INTO custody (state, unix, tool_version) VALUES ('active', 0, 'x')",
    ):
        with pytest.raises(sqlite3.IntegrityError, match="retired"):
            db.execute(statement)


def test_the_copy_takes_over_where_it_is_activated(
    terminal: Terminal, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    earlier, made = retired(terminal, tmp_path)
    before = budget(terminal)
    move(tmp_path / "copy.db", tmp_path / "new-state", monkeypatch)
    after = budget(terminal)
    assert (after["install_id"], after["content_sha256"]) == (
        before["install_id"],
        made["content_sha256"],
    )
    assert (after["custody"]["state"], after["custody"]["handover"]) == (
        "frozen",
        made["handover"],
    )
    assert refused(terminal, *PLAN) == (3, "ledger_frozen"), "not before it is activated"
    reserved = Decimal(terminal.json("budget")[1]["reserved_today_usd"])
    terminal.json("init", "--activate", "--reason", "taken over")
    later = run_id(terminal, "b")
    _, data = terminal.json("budget")
    assert Decimal(data["reserved_today_usd"]) > reserved > 0, "today's total carried on"
    assert {row["run_id"] for row in terminal.json("list")[1]["runs"]} == {earlier, later}
    assert terminal.json("status", earlier)[0] == 0


def test_a_cut_off_hand_over_leaves_the_original_in_charge(
    terminal: Terminal, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Killed after the copy was in place, before the original was retired."""
    terminal.json("init", "--new-ledger")
    terminal.json("init", "--freeze")
    first = tmp_path / "first.db"
    real = Ledger._copy

    def copy_then_die(self: Ledger, *arguments: Any) -> tuple[str, str]:
        real(self, *arguments)
        raise KeyboardInterrupt

    monkeypatch.setattr(Ledger, "_copy", copy_then_die)
    code, _, errors = terminal.call("backup", str(first), "--retire")
    assert code == 20
    assert "says whether the ledger was retired" in errors
    monkeypatch.setattr(Ledger, "_copy", real)
    original = budget(terminal)["custody"]
    assert original["state"] == "frozen", "never retired: the original is still the ledger"
    orphan = sqlite3.connect(first).execute("SELECT state, handover FROM custody").fetchall()
    assert orphan[-1][0] == "frozen", "and the copy was never activated"
    # The decision: hand over again, to a new file. The first copy's ID matches nothing.
    code, made = terminal.json("backup", str(tmp_path / "second.db"), "--retire")
    assert code == 0
    assert budget(terminal)["custody"]["handover"] == made["handover"] != orphan[-1][1]


def test_a_copy_cut_off_before_it_is_in_place_leaves_nothing(
    terminal: Terminal, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    terminal.json("init", "--new-ledger")
    terminal.json("init", "--freeze")

    def no_link(*arguments: Any) -> None:
        raise KeyboardInterrupt

    real = os.link
    monkeypatch.setattr(os, "link", no_link)
    assert terminal.call("backup", str(tmp_path / "copy.db"), "--retire")[0] == 20
    monkeypatch.setattr(os, "link", real)
    assert list(tmp_path.glob("*copy.db*")) == []
    assert budget(terminal)["custody"]["state"] == "frozen"


def test_a_strict_ledger_keeps_its_binding_and_pin_through_a_hand_over(
    terminal: Terminal, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    text = terminal.config.read_text()
    terminal.config.write_text("strict_state = true\n" + text)
    install = terminal.json("init", "--new-ledger")[1]["install_id"]
    terminal.config.write_text(f'strict_state = true\nledger_id = "{install}"\n' + text)
    terminal.json("init", "--pin-policy")
    terminal.json("init", "--freeze")
    terminal.json("backup", str(tmp_path / "copy.db"), "--retire")
    move(tmp_path / "copy.db", tmp_path / "new-state", monkeypatch)
    terminal.json("init", "--activate")
    assert terminal.call(*PLAN)[0] == 0
    found = budget(terminal)
    assert (found["bound"], found["install_id"], found["pins"]) == (True, install, 1)
    terminal.config.write_text("strict_state = true\n" + text)  # without its ledger_id
    assert refused(terminal, *PLAN) == (2, "ledger_mismatch")
    terminal.config.write_text(
        f'strict_state = true\nledger_id = "{install}"\n' + text + "\n[policy]\nmax_tasks = 2\n"
    )
    assert refused(terminal, *PLAN) == (3, "policy_changed")


# --- many processes at once -----------------------------------------------------------------

RESERVER = """
import sys, time
from decimal import Decimal
from pathlib import Path
from blueboxctl.errors import PolicyRefused
from blueboxctl.ledger import Ledger
folder, name = sys.argv[1:]
ledger = Ledger(Path(folder), create=False)
won = 0
for index in range(5_000):
    try:
        ledger.reserve(f"{name}-{index}", "h", Decimal("0.01"), 0, {}, max_active=10**6,
                       max_day=Decimal(10**6))
    except PolicyRefused as error:
        print(won, error.code)
        break
    won += 1
    time.sleep(0.002)  # SQLite's lock is not fair: let the freeze in, as real callers would
"""


def test_a_freeze_is_never_missed_by_racing_reservations(tmp_path: Path) -> None:
    """After the freeze is committed, not one more run is added, by any process."""
    folder = tmp_path / "state"
    Ledger(folder).db.close()
    racers = [
        subprocess.Popen(
            [sys.executable, "-c", RESERVER, str(folder), f"p{i}"],
            stdout=subprocess.PIPE,
            text=True,
        )
        for i in range(8)
    ]
    ledger = Ledger(folder, create=False)
    while ledger.db.execute("SELECT COUNT(*) FROM runs").fetchone()[0] < 50:
        time.sleep(0.01)
    ledger.set_custody("frozen", now=0, tool_version="test", reason="race")
    (at_freeze,) = ledger.db.execute("SELECT COUNT(*) FROM runs").fetchone()
    results = [racer.communicate(timeout=90)[0].split() for racer in racers]
    assert all(result[1] == "ledger_frozen" for result in results), results
    (final,) = ledger.db.execute("SELECT COUNT(*) FROM runs").fetchone()
    assert final == at_freeze == sum(int(result[0]) for result in results)
    ledger.db.close()


def test_json_shows_custody_and_the_content_digest(terminal: Terminal) -> None:
    _, data = terminal.json("budget")
    assert (data["ledger"]["custody"], data["ledger"]["content_sha256"]) == (None, None)
    reserve(Ledger(state()), "x")
    first = budget(terminal)["content_sha256"]
    reserve(Ledger(state()), "y")
    assert budget(terminal)["content_sha256"] != first, "a new run changes it"
    terminal.json("init", "--freeze")
    assert set(terminal.json("init")[1]) >= {"custody", "custody_changed"}
    assert json.dumps(budget(terminal)["custody"])
