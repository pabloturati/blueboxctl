"""Reservations, including real processes racing for the last slot."""

from __future__ import annotations

import stat
import subprocess
import sys
import time
from decimal import Decimal
from pathlib import Path

import pytest

from blueboxctl.errors import InvalidInput, PolicyRefused, RunNotFound
from blueboxctl.ledger import Ledger, Record

NOW = 1_800_000_000.0


def reserve(
    ledger: Ledger, name: str, amount: str = "0.10", spec: str = "h", active: int = 2,
    day: str = "2", now: float = NOW,
) -> tuple[Record, bool]:  # fmt: skip
    return ledger.reserve(
        name, spec, Decimal(amount), now, {"a": 1}, max_active=active, max_day=Decimal(day)
    )


def test_same_request_returns_the_same_run(tmp_path: Path) -> None:
    ledger = Ledger(tmp_path)
    assert reserve(ledger, "r1")[1] is True
    assert reserve(ledger, "r1")[1] is False
    assert ledger.reserved_today(NOW) == Decimal("0.1")
    with pytest.raises(InvalidInput, match="different request"):
        reserve(ledger, "r1", spec="other")


def test_active_and_daily_limits(tmp_path: Path) -> None:
    ledger = Ledger(tmp_path)
    reserve(ledger, "r1", "1.00")
    reserve(ledger, "r2", "0.90")
    with pytest.raises(PolicyRefused, match="active"):
        reserve(ledger, "r3", "0.05")
    ledger.update("r1", "closed")
    with pytest.raises(PolicyRefused, match="estimates"):
        reserve(ledger, "r3", "0.11")  # a finished run still counts for its day
    reserve(ledger, "r3", "0.10")
    ledger.update("r2", "closed")
    reserve(ledger, "r4", "1.50", now=NOW + 86400)


def test_only_unsent_runs_release_their_reservation(tmp_path: Path) -> None:
    ledger = Ledger(tmp_path)
    reserve(ledger, "r1")
    assert ledger.void("r1", "test").state == "voided"
    assert ledger.reserved_today(NOW) == 0
    assert reserve(ledger, "r1")[1] is True
    ledger.update("r1", "submit_unknown")
    assert ledger.void("r1", "test").state == "submit_unknown"
    assert ledger.reserved_today(NOW) == Decimal("0.1")


def test_closed_runs_never_reopen(tmp_path: Path) -> None:
    ledger = Ledger(tmp_path)
    reserve(ledger, "r1")
    ledger.update("r1", "closed", note=1)
    record = ledger.update("r1", "running", note=2)
    assert (record.state, record.data["note"]) == ("closed", 1)


def test_ledger_is_private_and_keeps_its_identity(tmp_path: Path) -> None:
    first = Ledger(tmp_path / "state")
    assert stat.S_IMODE(first.path.stat().st_mode) == 0o600
    assert Ledger(tmp_path / "state").install_id == first.install_id
    with pytest.raises(RunNotFound):
        first.get("r9")


RACER = """
import sys, time
from decimal import Decimal
from pathlib import Path
from blueboxctl.errors import PolicyRefused
from blueboxctl.ledger import Ledger
folder, name, start, active, day = sys.argv[1:]
ledger = Ledger(Path(folder))
time.sleep(max(0, float(start) - time.time()))
try:
    ledger.reserve(name, "h", Decimal("0.10"), 1.8e9, {}, max_active=int(active), max_day=Decimal(day))
    print("won")
except PolicyRefused:
    print("refused")
"""  # noqa: E501


@pytest.mark.parametrize(("active", "day", "winners"), [("3", "2", 3), ("50", "0.45", 4)])
def test_processes_racing_for_the_last_slots(
    tmp_path: Path, active: str, day: str, winners: int
) -> None:
    start = str(time.time() + 1)
    racers = [
        subprocess.Popen(
            [sys.executable, "-c", RACER, str(tmp_path), f"r{i}", start, active, day],
            stdout=subprocess.PIPE,
            text=True,
        )
        for i in range(12)
    ]
    results = [racer.communicate(timeout=60)[0].strip() for racer in racers]
    assert sorted(set(results)) == ["refused", "won"]
    assert results.count("won") == winners
    assert len(Ledger(tmp_path).all()) == winners
