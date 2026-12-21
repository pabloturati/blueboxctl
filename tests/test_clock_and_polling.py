"""The watch when this computer's clock or its polls misbehave.

A run was once seen to stay "pending" locally for a while after the cloud execution had
ended; the computer may have slept. These cases play what the local side can meet: a sleep
longer than the run's whole time limit, the wall clock set back or forward, and polls that
each take almost their full deadline. In each, the watch ends within a bound, says what it
saw, never reports a run as finished without seeing it end, and deletes nothing it should
not. Simulated clocks and provider only: this reproduces no live behaviour.
"""

from __future__ import annotations

from typing import Any

import pytest
from conftest import Bench, FakeClock
from test_never_started import after_the_start_window, record_of, unstartable

from blueboxctl.errors import StartRefused, Uncertain
from blueboxctl.gcp import TIMEOUT_S
from blueboxctl.ledger import Ledger
from blueboxctl.lifecycle import (
    POLL_S,
    START_REFUSED_WAIT_S,
    Lifecycle,
    _watch_limit,
    compute_state,
    exit_code,
)
from blueboxctl.provider import job_name


class JumpyClock(FakeClock):
    """The steady clock follows the sleeps; the wall clock also jumps once, by ``jump_s``,
    at the ``at``-th sleep. A sleep of the computer, or a clock set by hand or by the network."""

    def __init__(self, jump_s: float, at: int = 1) -> None:
        super().__init__()
        self.steady, self.jump_s, self.at = self.time, jump_s, at

    def monotonic(self) -> float:
        return self.steady

    def sleep(self, seconds: float) -> None:
        super().sleep(seconds)
        self.steady += seconds
        if len(self.slept) == self.at:
            self.time += self.jump_s


def watched(bench: Bench, clock: FakeClock) -> tuple[Lifecycle, list[str]]:
    lifecycle = Lifecycle(bench.config, Ledger(bench.folder / "state"), bench.table, bench.cloud)
    lifecycle.clock = clock
    said: list[str] = []
    lifecycle.progress = said.append
    return lifecycle, said


def ends_after(bench: Bench, polls: int, state: str = "succeeded") -> None:
    """The execution (manual mode) ends at the given poll."""
    real = bench.cloud.get_execution
    seen: list[int] = []

    def later(job: str, execution: str) -> Any:
        seen.append(1)
        if len(seen) == polls:
            bench.cloud.set_execution(job, state=state, completed=bench.cloud.now())
        return real(job, execution)

    bench.cloud.get_execution = later  # type: ignore[method-assign]


def test_a_sleep_longer_than_the_whole_limit_looks_again_before_giving_up(
    bench: Bench,
) -> None:
    """The limit is checked only after a fresh look: a run that ended during the sleep is
    collected, not reported as past its limit."""
    bench.cloud.mode = "manual"
    clock = JumpyClock(jump_s=6 * 3600)
    lifecycle, said = watched(bench, clock)
    run_id = lifecycle.submit(bench.request(), bench.out()).run_id
    bench.cloud.now = clock.now
    ends_after(bench, polls=2, state="cancelled")
    record = lifecycle.finish(run_id)
    assert record.state == "closed"
    assert [line for line in said if "asleep or paused for about 21600 s" in line]


def test_a_sleep_past_the_limit_of_a_run_still_shown_active_is_uncertain(bench: Bench) -> None:
    bench.cloud.mode = "manual"
    clock = JumpyClock(jump_s=6 * 3600)
    lifecycle, _ = watched(bench, clock)
    run_id = lifecycle.submit(bench.request(), bench.out()).run_id
    with pytest.raises(Uncertain) as caught:
        lifecycle.finish(run_id)
    assert caught.value.code == "watch_limit"
    record = record_of(bench, run_id)
    assert (record.state, compute_state(record)) == ("pending", "may_be_active")
    assert bench.cloud.count("delete_job") == bench.cloud.count("delete_object") == 0
    bench.cloud.set_execution(job_name(run_id), state="cancelled", completed=clock.now())
    assert lifecycle.finish(run_id).state == "closed", "`fetch` collects it later"


def test_a_clock_set_back_neither_stops_the_watch_nor_says_the_computer_slept(
    bench: Bench,
) -> None:
    bench.cloud.mode = "manual"
    clock = JumpyClock(jump_s=-3600)
    lifecycle, said = watched(bench, clock)
    run_id = lifecycle.submit(bench.request(), bench.out()).run_id
    ends_after(bench, polls=5, state="cancelled")
    assert lifecycle.finish(run_id).state == "closed"
    assert not [line for line in said if "asleep" in line]


def test_a_clock_set_back_does_not_watch_for_ever(bench: Bench) -> None:
    """The limit is in wall time, so a clock set back an hour waits about an hour longer:
    bounded, and never a "finished" without seeing the end."""
    bench.cloud.mode = "manual"
    clock = JumpyClock(jump_s=-3600)
    lifecycle, _ = watched(bench, clock)
    run_id = lifecycle.submit(bench.request(), bench.out()).run_id
    limit = _watch_limit(record_of(bench, run_id))
    began = clock.monotonic()
    allowed = limit - clock.now()
    with pytest.raises(Uncertain) as caught:
        lifecycle.finish(run_id)
    assert caught.value.code == "watch_limit"
    assert clock.monotonic() - began <= allowed + 3600 + 2 * POLL_S
    assert record_of(bench, run_id).state == "pending"


def test_a_clock_set_forward_ends_the_watch_as_uncertain_and_deletes_nothing(
    bench: Bench,
) -> None:
    bench.cloud.mode = "manual"
    clock = JumpyClock(jump_s=24 * 3600)
    lifecycle, _ = watched(bench, clock)
    run_id = lifecycle.submit(bench.request(), bench.out()).run_id
    with pytest.raises(Uncertain) as caught:
        lifecycle.finish(run_id)
    assert caught.value.code == "watch_limit"
    record = record_of(bench, run_id)
    assert exit_code(record) == 20
    assert bench.cloud.count("cancel_execution") == bench.cloud.count("delete_job") == 0


def test_a_clock_jump_inside_the_start_window_only_reports(bench: Bench) -> None:
    """The bounded wait for a run that cannot start is cut short by a jump, but that only
    reports: the delete needs the start window to be over, and a cancel to settle it."""
    run_id = unstartable(bench)
    clock = JumpyClock(jump_s=START_REFUSED_WAIT_S)
    clock.time = clock.steady = bench.clock.now()
    lifecycle, _ = watched(bench, clock)
    with pytest.raises(StartRefused):
        lifecycle.finish(run_id)
    assert clock.steady - bench.clock.now() < START_REFUSED_WAIT_S
    assert clock.now() <= record_of(bench, run_id).data["not_after_unix"]
    assert bench.cloud.count("cancel_execution") == bench.cloud.count("delete_job") == 0
    with pytest.raises(StartRefused):
        lifecycle.cancel(run_id)  # inside the window by this computer's clock
    assert bench.cloud.count("delete_job") == 0
    after_the_start_window(bench, run_id)
    assert bench.lifecycle().cancel(run_id).state == "closed"


def test_polls_that_each_take_almost_their_deadline_still_end(bench: Bench) -> None:
    """A slow provider: each status read takes just under the call deadline."""
    bench.cloud.mode = "manual"
    lifecycle = bench.lifecycle()
    run_id = lifecycle.submit(bench.request(), bench.out()).run_id
    real = bench.cloud.get_execution
    reads: list[int] = []

    def slow(job: str, execution: str) -> Any:
        bench.clock.time += TIMEOUT_S - 1
        reads.append(1)
        if len(reads) == 4:
            bench.cloud.set_execution(job, state="cancelled", completed=bench.clock.now())
        return real(job, execution)

    bench.cloud.get_execution = slow  # type: ignore[method-assign]
    assert lifecycle.finish(run_id).state == "closed"
    assert len(reads) >= 4


def test_polls_that_stay_slow_give_up_at_the_limit_with_a_bounded_number_of_reads(
    bench: Bench,
) -> None:
    bench.cloud.mode = "manual"
    lifecycle = bench.lifecycle()
    run_id = lifecycle.submit(bench.request(), bench.out()).run_id
    limit = _watch_limit(record_of(bench, run_id))
    began = bench.clock.now()
    real = bench.cloud.get_execution
    reads: list[int] = []

    def slow(job: str, execution: str) -> Any:
        bench.clock.time += TIMEOUT_S - 1
        reads.append(1)
        return real(job, execution)

    bench.cloud.get_execution = slow  # type: ignore[method-assign]
    with pytest.raises(Uncertain) as caught:
        lifecycle.finish(run_id)
    assert caught.value.code == "watch_limit"
    assert len(reads) <= (limit - began) / (TIMEOUT_S - 1 + POLL_S) + 2
    assert record_of(bench, run_id).state == "pending"
