"""Strict state, ``init`` and ``budget``: the ledger is never started by accident.

By default a missing ledger is created, as before. With strict state, live commands refuse
a missing ledger and a relative state folder, and only ``init`` creates one. ``budget``
reads the ledger and nothing else: no client, no lock, no write.
"""

from __future__ import annotations

import hashlib
import json
import os
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from conftest import RAW_CONFIG, Bench
from test_cli import Terminal
from test_offline_modes import User

from blueboxctl.config import Policy, parse_config, policy_version
from blueboxctl.errors import InvalidInput
from blueboxctl.estimate import packaged_table
from blueboxctl.ledger import Ledger, read_only

LIVE = ("plan", "task.py", "--timeout", "1m")
RUN = ("run", "task.py", "--timeout", "1m", "--idempotency-key", "k")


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


def strict_config(terminal: Terminal) -> None:
    terminal.config.write_text(terminal.config.read_text() + "\nstrict_state = true\n")


def error(terminal: Terminal, *arguments: str) -> tuple[int, str]:
    code, data = terminal.json(*arguments)
    return code, data["error"]["code"]


# --- the configuration ----------------------------------------------------------------------


def test_strict_state_is_off_unless_set() -> None:
    assert parse_config(RAW_CONFIG).strict_state is False
    assert parse_config(RAW_CONFIG | {"strict_state": True}).strict_state is True
    for value in ("yes", 1, None):
        with pytest.raises(InvalidInput):
            parse_config(RAW_CONFIG | {"strict_state": value})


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


# --- strict state ---------------------------------------------------------------------------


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


def test_the_refusal_names_the_way_out(terminal: Terminal, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("BLUEBOX_STRICT_STATE", "1")
    code, _, errors = terminal.call(*RUN)
    assert code == 2
    assert "ledger_missing" in errors
    assert "blueboxctl init" in errors
    assert "no cloud job was created" in errors


@pytest.mark.parametrize("arguments", [LIVE, RUN, ("list",), ("budget",)])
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


def test_a_ledger_made_with_init_is_used(
    terminal: Terminal, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("BLUEBOX_STRICT_STATE", "1")
    code, made = terminal.json("init")
    assert code == 0
    assert made["created"] is True
    assert made["ledger"] == str(state() / "ledger.db")
    assert terminal.json("init")[1] == made | {"created": False}
    assert terminal.call(*RUN)[0] == 0
    code, budget = terminal.json("budget")
    assert (code, budget["ledger"]["install_id"]) == (0, made["install_id"])
    assert budget["ledger"]["strict"] is True


def test_the_environment_cannot_loosen_the_configuration(
    terminal: Terminal, monkeypatch: pytest.MonkeyPatch
) -> None:
    strict_config(terminal)
    monkeypatch.setenv("BLUEBOX_STRICT_STATE", "0")
    assert error(terminal, *LIVE) == (2, "ledger_missing")


@pytest.mark.parametrize("value", ["true", "yes", "2", " 1"])
def test_an_unclear_environment_value_is_refused(
    terminal: Terminal, monkeypatch: pytest.MonkeyPatch, value: str
) -> None:
    monkeypatch.setenv("BLUEBOX_STRICT_STATE", value)
    assert error(terminal, *LIVE) == (2, "usage")
    assert not state().exists()


def test_init_never_uses_a_relative_folder(
    terminal: Terminal, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("BLUEBOX_STATE", "relative-state")
    assert error(terminal, "init") == (2, "state_path_relative")
    assert not (terminal.bench.folder / "relative-state").exists()


def test_init_needs_no_configuration(user: User) -> None:
    user.env["BLUEBOX_STRICT_STATE"] = "1"
    code, data = user.json("init")
    assert code == 0, data
    assert data["created"] is True
    assert (user.state / "ledger.db").is_file()


def test_simulations_are_not_strict(user: User) -> None:
    user.env["BLUEBOX_STRICT_STATE"] = "1"
    code, data = user.simulate("split", "--tasks", "2")
    assert code == 0, data
    assert not (user.state / "ledger.db").exists(), "the live ledger is left alone"


@pytest.mark.parametrize("content", [b"", b"not a database"])
def test_a_file_that_is_not_a_set_up_ledger_counts_as_missing(
    tmp_path: Path, content: bytes
) -> None:
    (tmp_path / "ledger.db").write_bytes(content)
    with pytest.raises(InvalidInput) as caught:
        Ledger(tmp_path, create=False)
    assert caught.value.code == "ledger_missing"
    assert (tmp_path / "ledger.db").read_bytes() == content


def test_a_link_in_place_of_the_ledger_counts_as_missing(tmp_path: Path) -> None:
    Ledger(tmp_path / "real")
    (tmp_path / "linked").mkdir()
    (tmp_path / "linked" / "ledger.db").symlink_to(tmp_path / "real" / "ledger.db")
    with pytest.raises(InvalidInput) as caught:
        Ledger(tmp_path / "linked", create=False)
    assert caught.value.code == "ledger_missing"


# --- budget ---------------------------------------------------------------------------------


def test_budget_without_a_ledger_creates_nothing(terminal: Terminal) -> None:
    code, data = terminal.json("budget")
    assert code == 0
    assert data["ledger"] == {
        "path": str(state() / "ledger.db"),
        "exists": False,
        "install_id": None,
        "strict": False,
        "pinned_policy": None,
    }
    policy = Policy()
    assert data["reserved_today_usd"] == "0"
    assert data["remaining_today_usd"] == str(policy.max_estimated_cost_per_day_usd)
    assert data["active_runs"] == 0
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
    assert snapshot(tmp_path) == before


def test_human_budget(terminal: Terminal) -> None:
    terminal.call(*RUN, "--detach")
    code, text, _ = terminal.call("budget")
    assert code == 0
    lines: list[Any] = text.splitlines()
    assert [line.split()[0] for line in lines] == ["Ledger", "Today", "Active", "Per", "Prices"]
    assert "1 of 2 runs" in text
