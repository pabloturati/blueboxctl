"""Strict state, ``init`` and ``budget``: the ledger is never started by accident.

By default a missing ledger is created, as before. With strict state, live commands refuse
a missing, empty, broken, locked or linked ledger, and an unnamed, relative or linked state
folder. Only ``init --new-ledger`` creates a ledger, and never over anything that is there.
A strict configuration can name its own ledger (``state_path``, ``ledger_id``); a ledger
made for it then refuses every other configuration. ``budget`` reads the ledger and
nothing else: no client, no lock, no write.
"""

from __future__ import annotations

import hashlib
import json
import os
import signal
import sqlite3
import subprocess
import sys
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest
from conftest import RAW_CONFIG, Bench
from test_cli import Terminal
from test_offline_modes import User

from blueboxctl import ledger as ledger_module
from blueboxctl.config import Policy, parse_config, policy_version, settings_version
from blueboxctl.errors import InvalidInput
from blueboxctl.estimate import packaged_table
from blueboxctl.ledger import Ledger, create_ledger, read_only

LIVE = ("plan", "task.py", "--timeout", "1m")
RUN = ("run", "task.py", "--timeout", "1m", "--idempotency-key", "k")
NEW = ("init", "--new-ledger")


@pytest.fixture
def terminal(
    bench: Bench, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> Terminal:
    monkeypatch.chdir(bench.folder)
    made = Terminal(bench, capsys)
    monkeypatch.setenv("BLUEBOX_CONFIG", str(made.config))
    return made


@pytest.fixture
def user(tmp_path: Path) -> User:
    return User(tmp_path)


def state() -> Path:
    return Path(os.environ["BLUEBOX_STATE"])


def snapshot(folder: Path) -> dict[str, tuple[str, int]]:
    """Every file, its content and its time of change."""
    return {
        str(path.relative_to(folder)): (
            hashlib.sha256(path.read_bytes()).hexdigest(),
            path.stat().st_mtime_ns,
        )
        for path in sorted(folder.rglob("*"))
        if path.is_file()
    }


def add(terminal: Terminal, text: str) -> None:
    """Top-level keys go before any table."""
    terminal.config.write_text(text + "\n" + terminal.config.read_text() + "\n")


def strict_config(terminal: Terminal, **keys: str) -> None:
    add(terminal, "strict_state = true\n" + "".join(f'{k} = "{v}"\n' for k, v in keys.items()))


def error(terminal: Terminal, *arguments: str) -> tuple[int, str]:
    code, data = terminal.json(*arguments)
    return code, data["error"]["code"]


def ledger_with_runs(folder: Path, count: int = 3) -> None:
    made = Ledger(folder)
    for index in range(count):
        made.reserve(f"r{index}", "h", Decimal("0.30"), 0, {}, max_active=9, max_day=Decimal(9))
    made.db.close()


# --- the configuration ----------------------------------------------------------------------


def test_strict_state_is_off_unless_set() -> None:
    assert parse_config(RAW_CONFIG).strict_state is False
    assert parse_config(RAW_CONFIG | {"strict_state": True}).strict_state is True
    for value in ("yes", 1, None):
        with pytest.raises(InvalidInput):
            parse_config(RAW_CONFIG | {"strict_state": value})


def test_a_configuration_can_name_its_state_folder_and_ledger() -> None:
    config = parse_config(
        RAW_CONFIG | {"strict_state": True, "state_path": "/srv/x", "ledger_id": "0123456789ab"}
    )
    assert (config.state_path, config.ledger_id) == ("/srv/x", "0123456789ab")
    assert (parse_config(RAW_CONFIG).state_path, parse_config(RAW_CONFIG).ledger_id) == (None, None)


@pytest.mark.parametrize(
    "keys",
    [
        {"state_path": "/srv/x"},  # without strict_state
        {"ledger_id": "0123456789ab"},
        {"strict_state": True, "state_path": "relative"},
        {"strict_state": True, "state_path": "~/state"},
        {"strict_state": True, "state_path": "/srv/../x"},
        {"strict_state": True, "state_path": "/srv/x/"},
        {"strict_state": True, "state_path": 3},
        {"strict_state": True, "ledger_id": "0123456789AB"},
        {"strict_state": True, "ledger_id": "0123"},
        {"strict_state": True, "ledger_id": "\uff10" * 10 + "ab"},  # wide digits
    ],
)
def test_a_wrong_state_binding_is_refused(keys: dict[str, Any]) -> None:
    with pytest.raises(InvalidInput) as caught:
        parse_config(RAW_CONFIG | keys)
    assert caught.value.code == "config_invalid"


def test_where_the_ledger_is_is_not_part_of_the_pinned_settings() -> None:
    plain = parse_config(RAW_CONFIG)
    bound = parse_config(
        RAW_CONFIG | {"strict_state": True, "state_path": "/srv/x", "ledger_id": "0123456789ab"}
    )
    assert settings_version(plain) == settings_version(bound)


# --- the default is unchanged ---------------------------------------------------------------


def test_by_default_a_missing_ledger_is_still_created(terminal: Terminal) -> None:
    assert not state().exists()
    code, _, _ = terminal.call(*LIVE)
    assert code == 0
    assert (state() / "ledger.db").is_file()


def test_by_default_a_relative_state_folder_still_works(
    terminal: Terminal, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("BLUEBOX_STATE", "relative-state")
    assert terminal.call(*LIVE)[0] == 0
    assert (terminal.bench.folder / "relative-state" / "ledger.db").is_file()


def test_by_default_the_per_user_folder_is_still_used(user: User) -> None:
    config = user.work / "c.toml"
    config.write_text("\n".join(f"{k} = {json.dumps(v)}" for k, v in RAW_CONFIG.items()))
    code, data = user.json("plan", "example:split", "--config", "c.toml")
    assert code == 0, data
    assert (user.state / "ledger.db").is_file()


def test_by_default_an_auto_made_ledger_is_as_before(terminal: Terminal) -> None:
    """No pins table, no triggers, no extra rows: an older version reads it as its own."""
    assert terminal.call(*RUN, "--detach")[0] == 0
    db = sqlite3.connect(state() / "ledger.db")
    tables = sorted(row[0] for row in db.execute("SELECT name FROM sqlite_master"))
    assert tables == ["meta", "runs", "sqlite_autoindex_meta_1", "sqlite_autoindex_runs_1"]
    assert sorted(row[0] for row in db.execute("SELECT name FROM meta")) == ["install_id", "mode"]


# --- strict state: the ledger ---------------------------------------------------------------


@pytest.mark.parametrize("how", ["environment", "configuration"])
@pytest.mark.parametrize(
    "arguments",
    [LIVE, RUN, ("run", *LIVE[1:], "--dry-run"), ("list",), ("status", "r123"), ("budget",)],
)
def test_strict_state_refuses_a_missing_ledger(
    terminal: Terminal, monkeypatch: pytest.MonkeyPatch, how: str, arguments: tuple[str, ...]
) -> None:
    if how == "environment":
        monkeypatch.setenv("BLUEBOX_STRICT_STATE", "1")
    else:
        strict_config(terminal)
    assert error(terminal, *arguments) == (2, "ledger_missing")
    assert not state().exists(), "not even the folder"
    assert terminal.connected == 0


def test_the_refusal_says_restore_not_init(
    terminal: Terminal, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("BLUEBOX_STRICT_STATE", "1")
    code, _, errors = terminal.call(*RUN)
    assert code == 2
    assert "ledger_missing" in errors
    assert "Restore it from its backup" in errors
    assert "would forget the runs and reservations" in errors
    assert "Only a new environment starts with `blueboxctl init --new-ledger" in errors
    assert "`blueboxctl init`" not in errors.replace("--new-ledger", "")
    assert "no cloud job was created" in errors


@pytest.mark.parametrize(
    ("content", "code"),
    [
        (b"", "ledger_corrupt"),  # a first setup cut off, or a truncated copy
        (b"not a database", "ledger_corrupt"),
        (b"SQLite format 3\x00" + b"\x00" * 200, "ledger_corrupt"),
    ],
)
def test_a_file_that_is_not_a_set_up_ledger_is_named_for_what_it_is(
    terminal: Terminal, monkeypatch: pytest.MonkeyPatch, content: bytes, code: str
) -> None:
    monkeypatch.setenv("BLUEBOX_STRICT_STATE", "1")
    state().mkdir()
    (state() / "ledger.db").write_bytes(content)
    for arguments in (LIVE, RUN, ("list",), ("budget",), ("init",)):
        assert error(terminal, *arguments) == (2, code), arguments
    assert (state() / "ledger.db").read_bytes() == content, "left as it was, for a person"
    assert terminal.connected == 0


def test_an_sqlite_file_of_something_else_is_not_a_ledger(tmp_path: Path) -> None:
    db = sqlite3.connect(tmp_path / "ledger.db")
    db.execute("CREATE TABLE other (x)")
    db.commit()
    db.close()
    with pytest.raises(InvalidInput) as caught:
        Ledger(tmp_path, create=False)
    assert caught.value.code == "ledger_corrupt"
    with pytest.raises(InvalidInput) as caught:
        read_only(tmp_path, "live", 0)
    assert caught.value.code == "ledger_corrupt"


def test_a_link_in_place_of_the_ledger_is_refused_everywhere(
    terminal: Terminal, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    Ledger(tmp_path / "real").db.close()
    state().mkdir()
    (state() / "ledger.db").symlink_to(tmp_path / "real" / "ledger.db")
    for strict in ("0", "1"):
        monkeypatch.setenv("BLUEBOX_STRICT_STATE", strict)
        assert error(terminal, "budget") == (2, "ledger_is_link")
        assert error(terminal, "init") == (2, "ledger_is_link")
        assert error(terminal, *NEW) == (2, "ledger_exists")
    assert error(terminal, *LIVE) == (2, "ledger_is_link")


@pytest.mark.skipif(os.geteuid() == 0, reason="root reads every file")
def test_an_unreadable_ledger_is_not_missing(
    terminal: Terminal, monkeypatch: pytest.MonkeyPatch
) -> None:
    ledger_with_runs(state())
    (state() / "ledger.db").chmod(0)
    try:
        monkeypatch.setenv("BLUEBOX_STRICT_STATE", "1")
        for arguments in (LIVE, ("budget",), ("init",)):
            assert error(terminal, *arguments) == (2, "ledger_unreadable"), arguments
        monkeypatch.setenv("BLUEBOX_STRICT_STATE", "0")
        assert error(terminal, "budget") == (2, "ledger_unreadable")
    finally:
        (state() / "ledger.db").chmod(0o600)


def hold_lock(path: Path) -> subprocess.Popen[str]:
    """Another process that holds the ledger's exclusive lock until it is ended."""
    holder = subprocess.Popen(
        [
            sys.executable,
            "-c",
            "import sqlite3, sys, time\n"
            "db = sqlite3.connect(sys.argv[1], isolation_level=None)\n"
            "db.execute('BEGIN EXCLUSIVE')\n"
            "print('held', flush=True)\n"
            "time.sleep(60)\n",
            str(path),
        ],
        stdout=subprocess.PIPE,
        text=True,
    )
    assert holder.stdout is not None
    assert holder.stdout.readline().strip() == "held"
    return holder


def test_a_locked_ledger_is_not_missing_and_budget_never_looks_full(
    terminal: Terminal, monkeypatch: pytest.MonkeyPatch
) -> None:
    ledger_with_runs(state())
    monkeypatch.setattr(ledger_module, "LOCK_WAIT_S", 0.2)
    holder = hold_lock(state() / "ledger.db")
    try:
        for strict in ("0", "1"):
            monkeypatch.setenv("BLUEBOX_STRICT_STATE", strict)
            assert error(terminal, "budget") == (2, "ledger_unreadable")
        assert error(terminal, *LIVE) == (2, "ledger_unreadable")
    finally:
        holder.kill()
        holder.wait()
    assert terminal.json("budget")[1]["active_runs"] == 3


def leave_a_hot_journal(path: Path) -> None:
    """A writer killed in the middle of a transaction, as in a crash."""
    writer = subprocess.Popen(
        [
            sys.executable,
            "-c",
            "import sqlite3, sys, time\n"
            "db = sqlite3.connect(sys.argv[1], isolation_level=None)\n"
            "db.execute('PRAGMA cache_size=1')\n"
            "db.execute('BEGIN IMMEDIATE')\n"
            "db.execute('UPDATE runs SET reserved_micros = 0, state = \"closed\"')\n"
            "db.execute('CREATE TABLE junk (x)')\n"
            "db.execute('INSERT INTO junk SELECT randomblob(4000) FROM (WITH RECURSIVE c(n) AS "
            "(SELECT 1 UNION ALL SELECT n + 1 FROM c WHERE n < 200) SELECT n FROM c)')\n"
            "print('written', flush=True)\n"
            "time.sleep(60)\n",
            str(path),
        ],
        stdout=subprocess.PIPE,
        text=True,
    )
    assert writer.stdout is not None
    assert writer.stdout.readline().strip() == "written"
    os.kill(writer.pid, signal.SIGKILL)
    writer.wait()
    assert path.with_name("ledger.db-journal").exists()


def test_an_interrupted_write_is_never_read_as_an_empty_budget(
    terminal: Terminal, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The reviewer's case: 3 active runs, $0.90 reserved, and a hot journal."""
    ledger_with_runs(state())
    terminal.bench.clock.time = 0
    leave_a_hot_journal(state() / "ledger.db")
    before = snapshot(state())
    for strict in ("0", "1"):
        monkeypatch.setenv("BLUEBOX_STRICT_STATE", strict)
        code, data = terminal.json("budget")
        assert (code, data["error"]["code"]) == (2, "ledger_unreadable")
        assert "rolled back first" in data["error"]["message"]
    assert snapshot(state()) == before, "budget wrote nothing, not even a rollback"
    # A command that writes rolls the journal back, and sees all three runs again.
    code, data = terminal.json("list")
    assert (code, len(data["runs"])) == (0, 3)
    budget = terminal.json("budget")[1]
    assert (budget["active_runs"], budget["reserved_today_usd"]) == (3, "0.9")


# --- strict state: the state folder ---------------------------------------------------------


@pytest.mark.parametrize("arguments", [LIVE, RUN, ("list",), ("budget",), NEW])
def test_strict_state_refuses_a_relative_state_folder(
    terminal: Terminal, monkeypatch: pytest.MonkeyPatch, arguments: tuple[str, ...]
) -> None:
    monkeypatch.setenv("BLUEBOX_STRICT_STATE", "1")
    for relative in ("relative-state", "~/state", "./state"):
        monkeypatch.setenv("BLUEBOX_STATE", relative)
        assert error(terminal, *arguments) == (2, "state_path_relative")
    assert sorted(path.name for path in terminal.bench.folder.iterdir()) == [
        "cloud",
        "config.toml",
        "task.py",
    ]


def test_strict_state_never_uses_the_per_user_default(user: User) -> None:
    """The reviewer's case: `init` without BLUEBOX_STATE made a ledger in the home folder."""
    config = user.work / "c.toml"
    lines = [f"{k} = {json.dumps(v)}" for k, v in RAW_CONFIG.items()]
    config.write_text("strict_state = true\n" + "\n".join(lines))
    for arguments in (NEW, ("init",), ("plan", "example:split"), ("budget",)):
        code, data = user.json(*arguments, "--config", "c.toml")
        assert (code, data["error"]["code"]) == (2, "state_path_unset"), arguments
    user.env["BLUEBOX_STRICT_STATE"] = "1"
    assert user.json(*NEW)[1]["error"]["code"] == "state_path_unset"
    assert not (user.home / ".local").exists()


def test_the_configuration_names_the_state_folder(
    terminal: Terminal, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    folder = tmp_path / "separate-state"
    strict_config(terminal, state_path=str(folder))
    monkeypatch.delenv("BLUEBOX_STATE")
    assert terminal.json(*NEW)[0] == 0
    assert (folder / "ledger.db").is_file()
    monkeypatch.setenv("BLUEBOX_STATE", str(tmp_path / "elsewhere"))
    assert error(terminal, *LIVE) == (2, "state_path_mismatch")
    monkeypatch.setenv("BLUEBOX_STATE", str(folder))  # the same folder is fine
    assert error(terminal, *LIVE) == (2, "ledger_mismatch"), "bound; ledger_id still missing"


def test_a_linked_state_folder_is_refused(
    terminal: Terminal, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    ledger_with_runs(tmp_path / "real")
    monkeypatch.setenv("BLUEBOX_STATE", str(tmp_path / "linked"))
    (tmp_path / "linked").symlink_to(tmp_path / "real")
    monkeypatch.setenv("BLUEBOX_STRICT_STATE", "1")
    for arguments in (LIVE, ("budget",), ("init",), NEW):
        assert error(terminal, *arguments) == (2, "state_path_link"), arguments


def test_a_moved_ledger_is_missing_where_the_configuration_expects_it(
    terminal: Terminal, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    folder = tmp_path / "separate-state"
    strict_config(terminal, state_path=str(folder))
    monkeypatch.delenv("BLUEBOX_STATE")
    install = terminal.json(*NEW)[1]["install_id"]
    add(terminal, f'ledger_id = "{install}"')
    assert terminal.call(*LIVE)[0] == 0
    (folder / "ledger.db").rename(tmp_path / "moved.db")
    assert error(terminal, *LIVE) == (2, "ledger_missing")
    assert error(terminal, *NEW) == (2, "ledger_id_named"), "never papered over"
    assert not (folder / "ledger.db").exists()


# --- init ----------------------------------------------------------------------------------


def test_init_creates_only_with_new_ledger(
    terminal: Terminal, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("BLUEBOX_STRICT_STATE", "1")
    code, data = terminal.json("init")
    assert (code, data["error"]["code"]) == (2, "ledger_missing")
    assert "init --new-ledger` makes one, for a new environment only" in data["error"]["message"]
    assert not state().exists()
    code, made = terminal.json(*NEW)
    assert code == 0
    assert made["created"] is True
    assert made["ledger"] == str(state() / "ledger.db")
    assert made["bound"] is False, "strict from the environment alone binds nothing"
    again = terminal.json("init")[1]
    assert again == made | {"created": False}
    assert terminal.call(*RUN)[0] == 0
    code, budget = terminal.json("budget")
    assert (code, budget["ledger"]["install_id"]) == (0, made["install_id"])
    assert budget["ledger"]["strict"] is True
    assert budget["ledger"]["created_by"] == "0.3.0rc1"
    assert budget["ledger"]["created"].endswith("Z")


def test_a_new_ledger_says_that_it_starts_from_zero(terminal: Terminal) -> None:
    code, text, _ = terminal.call(*NEW)
    assert code == 0
    assert "Created a NEW, empty ledger" in text
    assert "history and reservations start from zero" in text


def test_init_never_makes_a_ledger_over_an_existing_one(terminal: Terminal) -> None:
    ledger_with_runs(state())
    before = snapshot(state())
    code, data = terminal.json(*NEW)
    assert (code, data["error"]["code"]) == (2, "ledger_exists")
    assert snapshot(state()) == before


@pytest.mark.parametrize("left", ["ledger.db", "ledger.db-journal", "ledger.db-wal", "locks"])
def test_init_refuses_any_remnant_of_a_ledger(
    terminal: Terminal, monkeypatch: pytest.MonkeyPatch, left: str
) -> None:
    """The reviewer's case: a 0-byte ledger.db that `init` then adopted as new."""
    monkeypatch.setenv("BLUEBOX_STRICT_STATE", "1")
    state().mkdir()
    if left == "locks":
        (state() / left).mkdir()
    else:
        (state() / left).write_bytes(b"")
    assert error(terminal, *NEW) == (2, "ledger_exists")
    assert sorted(path.name for path in state().iterdir()) == [left], "nothing added"
    assert error(terminal, *LIVE)[0] == 2
    assert terminal.connected == 0


def test_a_cut_off_init_leaves_no_ledger_behind(
    terminal: Terminal, monkeypatch: pytest.MonkeyPatch
) -> None:
    def fail(*args: object) -> None:
        raise OSError("disk full")

    monkeypatch.setattr(ledger_module.os, "link", fail)
    with pytest.raises(OSError, match="disk full"):
        create_ledger(state(), "live", bound=False, tool_version="x", now=0)
    assert list(state().iterdir()) == [], "no ledger.db, no side file"


def test_init_never_uses_a_relative_folder(
    terminal: Terminal, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("BLUEBOX_STATE", "relative-state")
    for arguments in (("init",), NEW):
        assert error(terminal, *arguments) == (2, "state_path_relative")
    assert not (terminal.bench.folder / "relative-state").exists()


def test_init_needs_no_configuration(user: User) -> None:
    code, data = user.json(*NEW)
    assert code == 0, data
    assert data["created"] is True
    assert (user.state / "ledger.db").is_file()


def test_simulations_are_not_strict(user: User) -> None:
    user.env["BLUEBOX_STRICT_STATE"] = "1"
    code, data = user.simulate("split", "--tasks", "2")
    assert code == 0, data
    assert not (user.state / "ledger.db").exists(), "the live ledger is left alone"


# --- one ledger per configuration -----------------------------------------------------------


def test_a_ledger_made_for_a_strict_configuration_belongs_to_it(terminal: Terminal) -> None:
    strict_config(terminal)
    code, made = terminal.json(*NEW)
    assert (code, made["bound"]) == (0, True)
    for arguments in (LIVE, ("init",), ("budget",)):
        code, data = terminal.json(*arguments)
        assert (code, data["error"]["code"]) == (2, "ledger_mismatch")
        assert f'ledger_id = "{made["install_id"]}"' in data["error"]["message"]
    add(terminal, f'ledger_id = "{made["install_id"]}"')
    assert terminal.call(*LIVE)[0] == 0
    assert "Ledger: " in terminal.call("init")[1]
    assert terminal.call(*RUN, "--detach")[0] == 0


def test_init_prints_the_line_that_binds_the_configuration(terminal: Terminal) -> None:
    strict_config(terminal)
    code, text, _ = terminal.call(*NEW)
    install = Ledger(state(), create=False).install_id
    assert code == 0
    assert f'ledger_id = "{install}"' in text


def test_a_configuration_that_names_another_ledger_is_refused(
    terminal: Terminal, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("BLUEBOX_STRICT_STATE", "1")
    terminal.json(*NEW)
    strict_config(terminal, ledger_id="0" * 12)  # BLUEBOX_STRICT_STATE alone made it unbound
    for arguments in (LIVE, RUN, ("list",), ("budget",), ("init",), ("init", "--pin-policy")):
        assert error(terminal, *arguments) == (2, "ledger_mismatch"), arguments
    assert terminal.connected == 0


def test_init_never_replaces_the_ledger_a_configuration_names(terminal: Terminal) -> None:
    strict_config(terminal, ledger_id="0123456789ab")
    code, data = terminal.json(*NEW)
    assert (code, data["error"]["code"]) == (2, "ledger_id_named")
    assert not state().exists()
    code, _, errors = terminal.call(*NEW)
    assert "remove ledger_id from the configuration first" in errors


def test_two_environments_are_never_used_for_each_other(
    terminal: Terminal, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """A lab and a separate environment, each with its own configuration and ledger."""
    lab_state, separate_state = tmp_path / "lab-state", tmp_path / "separate-state"
    separate = terminal.config
    lab = tmp_path / "lab.toml"
    lab.write_text(separate.read_text())  # the default: not strict
    strict_config(terminal, state_path=str(separate_state))
    monkeypatch.delenv("BLUEBOX_STATE")
    install = terminal.json(*NEW)[1]["install_id"]
    add(terminal, f'ledger_id = "{install}"')
    assert terminal.call(*LIVE)[0] == 0
    terminal.config = lab
    monkeypatch.setenv("BLUEBOX_STATE", str(lab_state))
    assert terminal.call(*LIVE)[0] == 0
    # The lab's configuration, pointed at the separate environment's ledger.
    monkeypatch.setenv("BLUEBOX_STATE", str(separate_state))
    for arguments in (LIVE, RUN, ("budget",), ("list",), ("init", "--pin-policy")):
        assert error(terminal, *arguments) == (2, "ledger_mismatch"), arguments
    # The separate environment's configuration, pointed at the lab's ledger.
    terminal.config = separate
    monkeypatch.setenv("BLUEBOX_STATE", str(lab_state))
    assert error(terminal, *LIVE) == (2, "state_path_mismatch")
    terminal.config = tmp_path / "separate-without-path.toml"
    named = f'state_path = "{separate_state}"\n'
    terminal.config.write_text(separate.read_text().replace(named, ""))
    assert error(terminal, *LIVE) == (2, "ledger_mismatch")
    assert terminal.connected == 0


def test_an_older_version_cannot_add_runs_to_a_bound_ledger(terminal: Terminal) -> None:
    """It does not say which ledger it means, so SQLite refuses the run."""
    strict_config(terminal)
    terminal.json(*NEW)
    db = sqlite3.connect(state() / "ledger.db")
    with pytest.raises(sqlite3.IntegrityError, match="belongs to one configuration"):
        db.execute(
            "INSERT INTO runs VALUES ('old', 'h', 'prepared', 0, '1970-01-01', 0, ?)",
            (json.dumps({"policy_version": policy_version(Policy())}),),
        )
    for statement in ("DELETE FROM meta WHERE name = 'bound'", "UPDATE meta SET value = 'x'"):
        with pytest.raises(sqlite3.IntegrityError, match="keeps its identity"):
            db.execute(statement)


# --- budget ---------------------------------------------------------------------------------


def test_budget_without_a_ledger_creates_nothing(terminal: Terminal) -> None:
    code, data = terminal.json("budget")
    assert code == 0
    assert data["ledger"] == {
        "path": str(state() / "ledger.db"),
        "exists": False,
        "install_id": None,
        "strict": False,
        "bound": False,
        "created": None,
        "created_by": None,
        "custody": None,
        "content_sha256": None,
        "pinned_settings": None,
        "pins": 0,
        "last_pin": None,
    }
    policy = Policy()
    assert data["reserved_today_usd"] == "0"
    assert data["remaining_today_usd"] == str(policy.max_estimated_cost_per_day_usd)
    assert data["active_runs"] == 0
    assert data["settings_match_pin"] is None
    assert not state().exists()
    assert terminal.connected == 0


def test_budget_matches_the_ledger_and_writes_nothing(terminal: Terminal) -> None:
    assert terminal.call(*RUN, "--detach")[0] == 0
    ledger = Ledger(state())
    before = snapshot(state())
    code, data = terminal.json("budget")
    assert code == 0
    assert snapshot(state()) == before, "no file changed, and none was added"
    now = terminal.bench.clock.now()
    assert data["reserved_today_usd"] == str(ledger.reserved_today(now))
    assert data["active_runs"] == 1
    assert data["ledger"]["install_id"] == ledger.install_id
    assert data["today_utc"] == datetime.fromtimestamp(now, UTC).date().isoformat()
    left = Policy().max_estimated_cost_per_day_usd - ledger.reserved_today(now)
    assert data["remaining_today_usd"] == str(left)
    assert terminal.connected == 1, "only the run itself"


def test_budget_shows_the_limits_and_the_price_dates(terminal: Terminal) -> None:
    data = terminal.json("budget")[1]
    policy = terminal.bench.config.policy
    assert data["policy_version"] == policy_version(policy)
    assert data["settings_version"] == settings_version(terminal.bench.config)
    assert data["limits"]["max_estimated_cost_per_run_usd"] == "0.50"
    assert data["limits"]["max_active_runs"] == policy.max_active_runs
    as_of = date.fromisoformat(packaged_table()["as_of"])
    assert data["prices"] == {
        "as_of": as_of.isoformat(),
        "max_age_days": policy.price_max_age_days,
        "usable_until": (as_of + timedelta(days=policy.price_max_age_days)).isoformat(),
        "usable": data["prices"]["usable"],
    }
    late = as_of + timedelta(days=policy.price_max_age_days + 1)
    terminal.bench.clock.time = datetime(late.year, late.month, late.day, tzinfo=UTC).timestamp()
    assert terminal.json("budget")[1]["prices"]["usable"] is False
    code, text, _ = terminal.call("budget")
    assert code == 0
    assert "(STALE: runs are refused)" in text
    assert "(not created yet)" in text


def test_budget_never_opens_a_client_or_the_network(user: User) -> None:
    config = user.work / "c.toml"
    config.write_text("\n".join(f"{k} = {json.dumps(v)}" for k, v in RAW_CONFIG.items()))
    code, data = user.json("budget", "--config", "c.toml")
    assert code == 0, data
    assert data["mode"] == "live"
    assert not user.state.exists()


def test_budget_of_the_simulated_ledger(user: User) -> None:
    assert user.simulate("split", "--tasks", "2")[0] == 0
    code, data = user.json("budget", "--simulate")
    assert code == 0, data
    assert data["mode"] == "simulated"
    assert data["ledger"]["exists"] is True
    assert data["ledger"]["path"].endswith("simulated/ledger.db")
    assert data["active_runs"] == 0


def test_budget_refuses_a_ledger_of_the_other_mode(tmp_path: Path) -> None:
    Ledger(tmp_path, "simulated")
    with pytest.raises(InvalidInput) as caught:
        read_only(tmp_path, "live", 0)
    assert caught.value.code == "wrong_state_folder"


def test_read_only_reads_an_old_ledger_without_changing_it(tmp_path: Path) -> None:
    ledger = Ledger(tmp_path)
    install_id = ledger.install_id
    ledger.db.close()
    before = snapshot(tmp_path)
    found = read_only(tmp_path, "live", 0)
    assert found is not None
    assert found.install_id == install_id
    assert (found.bound, found.created_unix, found.pins, found.pin) == (False, None, 0, None)
    assert snapshot(tmp_path) == before


def test_human_budget(terminal: Terminal) -> None:
    terminal.call(*RUN, "--detach")
    code, text, _ = terminal.call("budget")
    assert code == 0
    lines: list[Any] = text.splitlines()
    assert [line.split()[0] for line in lines] == ["Ledger", "Today", "Active", "Per", "Prices"]
    assert "1 of 2 runs" in text
