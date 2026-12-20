"""A ledger pinned to one policy: a changed [policy] is refused until the owner re-pins.

Off unless ``init --pin-policy`` was run. The pin is checked by this version before it
reserves, and by a SQLite trigger for every new run, so a version without the check fails
too: its reservation is aborted, before anything is uploaded.
"""

from __future__ import annotations

import json
import sqlite3
from decimal import Decimal

import pytest
from conftest import Bench
from test_cli import Terminal

from blueboxctl import cli
from blueboxctl.config import Policy, policy_version
from blueboxctl.ledger import Ledger

RUN = ("run", "task.py", "--timeout", "1m", "--detach")


@pytest.fixture
def terminal(
    bench: Bench, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> Terminal:
    monkeypatch.chdir(bench.folder)
    made = Terminal(bench, capsys)
    monkeypatch.setenv("BLUEBOX_CONFIG", str(made.config))
    return made


def loosen(terminal: Terminal) -> None:
    terminal.config.write_text(terminal.config.read_text() + "\n[policy]\nmax_active_runs = 3\n")


def reserve(ledger: Ledger, run_id: str, version: str) -> None:
    ledger.reserve(
        run_id,
        "h" * 64,
        Decimal("0.01"),
        0,
        {"policy_version": version},
        max_active=9,
        max_day=Decimal(9),
    )


def test_without_a_pin_a_changed_policy_is_used_as_before(terminal: Terminal) -> None:
    assert terminal.call(*RUN, "--idempotency-key", "a")[0] == 0
    loosen(terminal)
    assert terminal.call(*RUN, "--idempotency-key", "b")[0] == 0


def test_a_pinned_ledger_refuses_a_changed_policy(terminal: Terminal) -> None:
    code, made = terminal.json("init", "--pin-policy")
    assert code == 0
    assert made["pinned_policy"] == policy_version(terminal.bench.config.policy)
    assert made["pin_changed"] is True
    assert terminal.call(*RUN, "--idempotency-key", "a")[0] == 0
    loosen(terminal)
    for arguments in (RUN, ("plan", "task.py")):
        code, data = terminal.json(*arguments)
        assert (code, data["error"]["code"]) == (3, "policy_changed")
    code, _, errors = terminal.call(*RUN)
    assert "init --pin-policy --accept-policy-change" in errors
    assert terminal.connected == 1, "only the first run"


def test_repinning_needs_a_deliberate_step(terminal: Terminal) -> None:
    terminal.call("init", "--pin-policy")
    assert terminal.json("init", "--pin-policy")[1]["pin_changed"] is False
    loosen(terminal)
    code, data = terminal.json("init", "--pin-policy")
    assert (code, data["error"]["code"]) == (3, "policy_changed")
    code, data = terminal.json("init", "--pin-policy", "--accept-policy-change")
    assert (code, data["pin_changed"]) == (0, True)
    assert terminal.call(*RUN)[0] == 0


def test_accepting_a_change_needs_the_pin_option(terminal: Terminal) -> None:
    code, data = terminal.json("init", "--accept-policy-change")
    assert (code, data["error"]["code"]) == (2, "usage")


def test_pinning_needs_the_real_configuration(
    terminal: Terminal, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("BLUEBOX_CONFIG")
    monkeypatch.setenv("HOME", str(terminal.bench.folder / "empty-home"))
    code = cli.main(["init", "--pin-policy", "--json"], terminal.factory, terminal.bench.clock)
    output = terminal.capsys.readouterr().out
    assert (code, json.loads(output)["error"]["code"]) == (2, "config_not_found")


def test_a_version_without_the_check_is_stopped_by_the_ledger(
    monkeypatch: pytest.MonkeyPatch, bench: Bench
) -> None:
    ledger = Ledger(bench.folder / "pinned")
    pinned = policy_version(Policy())
    ledger.pin_policy(pinned, change=False)
    monkeypatch.setattr(Ledger, "check_policy", lambda self, current: None)
    reserve(ledger, "same", pinned)
    with pytest.raises(sqlite3.IntegrityError, match="pinned to another policy"):
        reserve(ledger, "other", "0" * 12)
    with pytest.raises(sqlite3.IntegrityError):
        reserve(ledger, "missing", "")
    assert [record.run_id for record in ledger.all()] == ["same"]


def test_budget_shows_the_pin_and_writes_nothing(terminal: Terminal) -> None:
    terminal.call("init", "--pin-policy")
    ledger = terminal.bench.folder / "state" / "ledger.db"
    before = ledger.read_bytes()
    code, data = terminal.json("budget")
    assert code == 0
    assert data["ledger"]["pinned_policy"] == data["policy_version"]
    assert ledger.read_bytes() == before
