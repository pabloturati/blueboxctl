"""Who holds a place among the active runs, and how a run that comes back is counted.

A run whose compute may still exist keeps its place, whatever its state says, until it is
settled or the provider's own time limit must have ended it. A run that comes back (reopened
after its job outlived a never-started record) is never refused, but nothing new is admitted
while the places are taken. Simulator only: nothing here is evidence of what the provider does.
"""

from __future__ import annotations

import json
import threading
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest
from conftest import Bench
from test_cli import Terminal
from test_never_started import after_the_start_window, ledger_of, record_of
from test_secrets import SECRETS, config_text
from test_settlement_matrix import Killed, outlived_run, settled_once

from blueboxctl import runner
from blueboxctl.errors import PolicyRefused, StartRefused, StateRefused, Uncertain
from blueboxctl.ledger import Ledger, Record, read_only
from blueboxctl.lifecycle import Lifecycle, exit_code, report
from blueboxctl.provider import job_name
from blueboxctl.runstate import (
    DONE_STATES,
    SLOT_STATES,
    compute_state,
    holds_slot,
    phase,
    settle_after,
    watch_limit,
)

pytestmark = pytest.mark.usefixtures("time_limit")  # no command here may loop


def holding(bench: Bench) -> int:
    """The count that admission uses."""
    now = bench.clock.now()
    return sum(holds_slot(record, now) for record in ledger_of(bench).all())


def budget_count(bench: Bench) -> int:
    found = read_only(bench.folder / "state", "live", bench.clock.now())
    assert found is not None
    return found.active_runs


def refused_for_capacity(bench: Bench, key: str) -> bool:
    """True if a new run is refused for want of a place; any other refusal fails the test."""
    try:
        bench.lifecycle().submit(bench.request(key), bench.out(key))
    except PolicyRefused as error:
        if error.code != "too_many_active":
            raise
        return True
    return False


def lost_job(bench: Bench, key: str = "k1") -> str:
    """A run that was running when its job stopped being listed: held, end never seen."""
    bench.cloud.mode = "manual"
    run_id = bench.lifecycle().submit(bench.request(key), bench.out(key)).run_id
    bench.cloud.set_execution(job_name(run_id), state="running", started=bench.clock.now())
    job = bench.cloud.get_job(job_name(run_id))
    assert job is not None
    bench.cloud.delete_job(job)  # only the listing: whatever ran may still run
    record = bench.lifecycle().finish(run_id)
    assert record.state == "held"
    assert compute_state(record) == "unknown"
    return run_id


# --- the rule, from the record alone ---------------------------------------------------------


def record(state: str, **data: Any) -> Record:
    base = {"not_after_unix": 1000.0, "provider_timeout_s": 60, "tasks": 1}
    return Record("r1", "h", state, 0.0, Decimal("0.01"), base | data)


LIMIT = 1000.0 + 60 + 10 + 120  # not_after + timeout + shutdown + slack


def test_the_watch_limit_is_the_providers_own_end_plus_the_usual_margins() -> None:
    assert watch_limit(record("held")) == LIMIT
    assert watch_limit(Record("r1", "h", "held", 0.0, Decimal(0), {})) is None


@pytest.mark.parametrize("state", SLOT_STATES)
def test_every_slot_state_holds_a_place_at_any_time(state: str) -> None:
    assert holds_slot(record(state), 0.0)
    assert holds_slot(record(state), 10.0**12)


@pytest.mark.parametrize("state", DONE_STATES)
def test_a_finished_run_never_holds_a_place(state: str) -> None:
    unknown = record(state, warnings=["provider_status_missing"], observed={"provider_state": "x"})
    assert compute_state(unknown) == "unknown"
    assert not holds_slot(unknown, 0.0), "settled by a command: the job was seen gone"


LOST = {"warnings": ["provider_status_missing"], "observed": {"provider_state": "running"}}


@pytest.mark.parametrize(
    ("state", "data", "until"),
    [
        ("held", LOST, LIMIT),  # the job stopped being listed while it ran
        ("collected", {"observed": {"provider_state": "running"}}, LIMIT),
        ("cleanup_failed", {"cleanup": {"status": "failed", "reason": "leftovers_found"}}, LIMIT),
        ("cleanup_failed", {"cleanup": {"status": "failed", "reason": "still_active"}}, LIMIT),
    ],
    ids=["held_lost_job", "collected_seen_active", "leftovers_found", "still_active"],
)
def test_a_run_whose_end_was_never_seen_holds_its_place_until_the_providers_limit(
    state: str, data: dict[str, Any], until: float
) -> None:
    unresolved = record(state, **data)
    assert compute_state(unresolved) in ("unknown", "may_be_active")
    assert holds_slot(unresolved, until), "up to and including the limit"
    assert not holds_slot(unresolved, until + 1)


def test_a_run_whose_record_has_no_limit_holds_its_place() -> None:
    bare = Record("r1", "h", "held", 0.0, Decimal(0), LOST)
    assert holds_slot(bare, 10.0**12)


def test_an_outlived_never_started_record_holds_its_place_until_settled() -> None:
    outlived = record(
        "cleanup_failed",
        workload={"category": "start_refused"},
        cleanup={"status": "failed", "reason": "still_active"},
    )
    assert holds_slot(outlived, 10.0**12), "the provider may never end such an execution"
    assert phase(outlived) == "start_refused"


@pytest.mark.parametrize(
    "data",
    [
        {"observed": {"provider_state": "succeeded"}},
        {"warnings": ["provider_status_missing"], "observed": {"provider_state": "failed"}},
        {"workload": {"category": "start_refused"}},  # written once the job was seen gone
    ],
)
@pytest.mark.parametrize("state", ["held", "collected", "cleaning", "cleanup_failed"])
def test_a_run_seen_to_end_holds_no_place(state: str, data: dict[str, Any]) -> None:
    assert not holds_slot(record(state, **data), 0.0)


SINCE = "2026-01-01T00:00:00+00:00"


@pytest.mark.parametrize(
    ("state", "data", "expected"),
    [
        ("prepared", {}, "preparing"),
        ("submitting", {}, "submission_unknown"),
        ("submit_unknown", {}, "submission_unknown"),
        ("pending", {}, "active"),
        ("running", {}, "active"),
        ("cancelling", {}, "active"),
        ("pending", {"observed": {"start_refused_since": SINCE}}, "start_refused"),
        ("held", {}, "held"),
        ("collected", {}, "cleaning"),
        ("cleaning", {}, "cleaning"),
        ("cleanup_failed", {"cleanup": {"status": "failed", "reason": "x"}}, "cleanup_failed"),
        ("closed", {}, "closed"),
        ("voided", {}, "not_submitted"),
        ("voided", {"workload": {"status": "cancelled"}}, "closed"),
        ("voided", {"cleanup": {"status": "failed", "reason": "x"}}, "cleanup_failed"),
    ],
)  # fmt: skip
def test_phase_names_each_state(state: str, data: dict[str, Any], expected: str) -> None:
    found = record(state, **data)
    assert phase(found) == expected
    assert (settle_after(found) is not None) == (expected == "start_refused")


def test_settle_after_is_the_end_of_the_start_window() -> None:
    since = {"observed": {"start_refused_since": "2026-01-01T00:00:00+00:00"}}
    assert settle_after(record("pending", **since)) == "1970-01-01T00:16:40+00:00"


# --- a job that stopped being listed (P14) ------------------------------------------------------


def test_a_held_run_whose_end_was_not_seen_blocks_new_runs_until_its_limit(bench: Bench) -> None:
    bench.policy(max_active_runs=1)
    run_id = lost_job(bench)
    held = record_of(bench, run_id)
    reserved = ledger_of(bench).reserved_today(bench.clock.now())
    assert (holding(bench), budget_count(bench)) == (1, 1)
    shown = report(held, now=bench.clock.now())
    assert (shown["phase"], shown["holds_slot"], shown["compute_state"]) == (
        "held", True, "unknown",
    )  # fmt: skip
    assert refused_for_capacity(bench, "k2"), "five 'not found' answers prove nothing"
    limit = watch_limit(held)
    assert limit is not None
    bench.clock.time = limit
    assert refused_for_capacity(bench, "k3"), "still inside the provider's own limit"
    bench.clock.time = limit + 1
    assert (holding(bench), budget_count(bench)) == (0, 0)
    assert record_of(bench, run_id).state == "held", "the outputs still wait for a decision"
    assert not refused_for_capacity(bench, "k4")
    assert ledger_of(bench).reserved_today(bench.clock.now()) >= reserved, "nothing released"


def test_the_operator_can_settle_a_held_run_whose_end_was_not_seen(bench: Bench) -> None:
    """The way out before the limit: an explicit `reconcile --discard-outputs`."""
    bench.policy(max_active_runs=1)
    run_id = lost_job(bench)
    reserved = record_of(bench, run_id).reserved_usd
    assert refused_for_capacity(bench, "k2")
    record = bench.lifecycle().reconcile(run_id, discard=True)
    assert (record.state, exit_code(record), compute_state(record)) == ("closed", 20, "unknown")
    assert record.reserved_usd == reserved, "the reservation stays"
    assert holding(bench) == 0
    assert not refused_for_capacity(bench, "k3")


# --- weak evidence never counts a run out ------------------------------------------------------


def test_a_refused_cancel_of_a_started_run_keeps_its_place(bench: Bench) -> None:
    """FailedPrecondition alone is not evidence that nothing ran."""
    bench.policy(max_active_runs=1)
    bench.cloud.mode = "manual"
    run_id = bench.lifecycle().submit(bench.request(), bench.out()).run_id
    bench.cloud.set_execution(job_name(run_id), state="running", started=bench.clock.now())
    bench.cloud.fail("cancel_execution", StateRefused("provider_rejected", "FailedPrecondition"))
    after_the_start_window(bench, run_id)
    with pytest.raises(StateRefused):
        bench.lifecycle().cancel(run_id)
    record = record_of(bench, run_id)
    assert compute_state(record) == "may_be_active"
    assert holds_slot(record, bench.clock.now())
    assert refused_for_capacity(bench, "k2")
    assert bench.cloud.count("delete_job") == 0


def test_a_watch_that_reaches_its_limit_keeps_the_place(bench: Bench) -> None:
    """Giving up the watch is not evidence that the run ended."""
    bench.policy(max_active_runs=1)
    bench.cloud.mode = "manual"
    run_id = bench.lifecycle().submit(bench.request(), bench.out()).run_id
    bench.cloud.set_execution(job_name(run_id), state="running", started=bench.clock.now())
    limit = watch_limit(record_of(bench, run_id))
    assert limit is not None
    bench.clock.time = limit + 1
    with pytest.raises(Uncertain) as caught:
        bench.lifecycle().finish(run_id)
    assert caught.value.code == "watch_limit"
    record = record_of(bench, run_id)
    assert (record.state, compute_state(record), phase(record)) == (
        "running", "may_be_active", "active",
    )  # fmt: skip
    assert holds_slot(record, bench.clock.now() + 10**6), "a slot state never times out"
    assert refused_for_capacity(bench, "k2")


# --- a run that comes back (E-1) ----------------------------------------------------------------


def test_an_outlived_run_keeps_its_place_so_nothing_new_is_admitted(bench: Bench) -> None:
    run_id = outlived_run(bench)
    bench.policy(max_active_runs=1)
    assert holding(bench) == 1
    assert budget_count(bench) == 1
    assert refused_for_capacity(bench, "k2")
    reserved = record_of(bench, run_id).reserved_usd
    assert bench.lifecycle().cancel(run_id).state == "closed"
    settled_once(bench, run_id, reserved)
    assert holding(bench) == 0
    assert not refused_for_capacity(bench, "k2")


def test_a_run_reopened_while_the_places_are_taken_is_counted_and_blocks_new_runs(
    bench: Bench,
) -> None:
    """Admitted while A did not count, B keeps its place; A comes back above the limit;
    nothing new starts until both are settled. Each reservation is counted once."""
    a = outlived_run(bench)
    bench.policy(max_active_runs=1)
    data = record_of(bench, a).data
    # The moment before its cleanup found the execution: recorded as never started, cleaning.
    before = {key: value for key, value in data.items() if key != "cleanup"}
    ledger = ledger_of(bench)
    with ledger._write() as db:
        db.execute(
            "UPDATE runs SET state = 'cleaning', data = ? WHERE run_id = ?",
            (json.dumps(before), a),
        )
    assert holding(bench) == 0
    lifecycle = bench.lifecycle()
    # The look at the project's jobs usually refuses B while A's job is listed. It can race,
    # so here it misses A: only the ledger decides.
    lifecycle._check_remote_slots = lambda run_id: None  # type: ignore[method-assign]
    b = lifecycle.submit(bench.request("k2"), bench.out("k2"))
    assert b.state == "pending"
    with ledger._write() as db:  # then the cleanup found it still there
        db.execute(
            "UPDATE runs SET state = 'cleanup_failed', data = ? WHERE run_id = ?",
            (json.dumps(data), a),
        )
    with pytest.raises(StartRefused):
        bench.lifecycle().reconcile(a)  # takes its place back, without a capacity check
    assert record_of(bench, a).state == "pending"
    assert holding(bench) == 2, "above the limit, by recovery only"
    assert refused_for_capacity(bench, "k3")
    total = ledger.reserved_today(bench.clock.now())
    assert total == record_of(bench, a).reserved_usd + b.reserved_usd
    assert bench.lifecycle().cancel(a).state == "closed"
    assert holding(bench) == 1
    assert refused_for_capacity(bench, "k3"), "B still holds the only place"
    assert ledger.reserved_today(bench.clock.now()) == total, "nothing added or released"


# --- the reopening and an unlocked cancellation (E-2) --------------------------------------------


def test_a_cancellation_written_during_the_reopening_is_kept_and_does_not_stop_it(
    bench: Bench,
) -> None:
    """`cancel` stores its request without the run's lock. If that lands between the read and
    the reopening, the run is still reopened, and the request is kept."""
    run_id = outlived_run(bench)
    reserved = record_of(bench, run_id).reserved_usd
    lifecycle = bench.lifecycle()
    real = lifecycle.ledger.reopen

    def raced(run: str, prepare: Any) -> Record:
        other = Ledger(bench.folder / "state")  # another process's connection
        other.update(run_id, cancel_requested=True)
        return real(run, prepare)

    lifecycle.ledger.reopen = raced  # type: ignore[method-assign]
    with pytest.raises(StartRefused):
        lifecycle.finish(run_id)
    record = record_of(bench, run_id)
    assert record.state == "pending", "reopened, not cleaned up as never started"
    assert record.data["cancel_requested"] is True
    assert holding(bench) == 1
    assert bench.cloud.count("delete_job") == 0
    assert bench.lifecycle().cancel(run_id).state == "closed"
    settled_once(bench, run_id, reserved)


def test_reopening_twice_changes_nothing_the_second_time(bench: Bench) -> None:
    run_id = outlived_run(bench)
    before = record_of(bench, run_id)
    lifecycle = bench.lifecycle()
    with lifecycle.ledger.run_lock(run_id):
        first = lifecycle._reopen(lifecycle.ledger.get(run_id))
        second = lifecycle._reopen(lifecycle.ledger.get(run_id))
    assert first == second
    assert (first.state, first.reserved_usd) == ("pending", before.reserved_usd)
    assert ledger_of(bench).reserved_today(bench.clock.now()) == before.reserved_usd


def test_the_ledger_reopens_only_what_prepare_accepts_on_the_current_record(
    tmp_path: Path,
) -> None:
    ledger = Ledger(tmp_path / "state", "simulated")
    ledger.reserve("sim1", "h", Decimal("0.01"), 0, {"x": 1}, max_active=9, max_day=Decimal(9))
    seen: list[dict[str, Any]] = []

    def prepare(current: Record) -> dict[str, Any] | None:
        seen.append(current.data)
        return None

    assert ledger.reopen("sim1", prepare).state == "prepared", "only from cleaning states"
    assert seen == []
    ledger.update("sim1", "cleanup_failed", y=2)
    assert ledger.reopen("sim1", prepare).state == "cleanup_failed", "declined: unchanged"
    assert seen == [{"x": 1, "y": 2}], "given the record as it is now"
    reopened = ledger.reopen("sim1", lambda current: current.data | {"z": 3})
    assert (reopened.state, reopened.data, reopened.reserved_usd) == (
        "pending", {"x": 1, "y": 2, "z": 3}, Decimal("0.01"),
    )  # fmt: skip


def test_killed_right_after_the_reopening_converges(bench: Bench) -> None:
    run_id = outlived_run(bench)
    reserved = record_of(bench, run_id).reserved_usd
    lifecycle = bench.lifecycle()
    real = lifecycle.ledger.reopen

    def then_killed(run: str, prepare: Any) -> Record:
        real(run, prepare)
        raise Killed

    lifecycle.ledger.reopen = then_killed  # type: ignore[method-assign]
    with pytest.raises(Killed):
        lifecycle.cancel(run_id)
    assert record_of(bench, run_id).state == "pending"
    assert holding(bench) == 1
    assert bench.lifecycle().cancel(run_id).state == "closed"
    settled_once(bench, run_id, reserved)


@pytest.mark.parametrize("attempt", range(5))
def test_admission_and_reopening_at_the_same_time_never_admit_into_a_taken_place(
    bench: Bench, attempt: int
) -> None:
    """Threads with their own connections, as separate processes would have. Whatever the
    order, the outlived run holds its place throughout, so no new run is admitted."""
    run_id = outlived_run(bench)
    reserved = record_of(bench, run_id).reserved_usd
    bench.policy(max_active_runs=1)
    refusals: list[str] = []
    errors: list[BaseException] = []
    start = threading.Barrier(2)

    def admit() -> None:
        lifecycle = bench.lifecycle()
        start.wait()
        try:
            lifecycle.submit(bench.request("k2"), bench.out("k2"))
        except PolicyRefused as error:
            refusals.append(error.code)
        except BaseException as error:
            errors.append(error)

    def reopen() -> None:
        lifecycle = bench.lifecycle()
        start.wait()
        with lifecycle.ledger.run_lock(run_id):
            lifecycle._reopen(lifecycle.ledger.get(run_id))

    threads = [threading.Thread(target=admit), threading.Thread(target=reopen)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(60)
    assert errors == []
    assert refusals == ["too_many_active"]
    assert record_of(bench, run_id).state == "pending"
    assert holding(bench) == 1
    assert [record.run_id for record in ledger_of(bench).all()] == [run_id], "none admitted"
    assert ledger_of(bench).reserved_today(bench.clock.now()) == reserved


# --- a voided attempt is kept when its key is used again (P7) -------------------------------------


def test_a_voided_attempt_is_kept_in_the_record_that_reuses_its_key(bench: Bench) -> None:
    bench.policy(max_active_runs=1)
    blocker = bench.lifecycle().submit(bench.request("block"), bench.out("block"))
    lifecycle = bench.lifecycle()
    ledger = lifecycle.ledger
    estimate = lifecycle.price(bench.request("k1")).total
    for attempt in range(2):
        voided, _ = ledger.reserve(
            "r-reused", "h", estimate, bench.clock.now() + attempt, {"uploads": "none"},
            max_active=9, max_day=Decimal(9),
        )  # fmt: skip
        ledger.void(voided.run_id, f"refused_{attempt}")
    again, new = ledger.reserve(
        "r-reused", "h", estimate, bench.clock.now() + 5, {"uploads": "none"},
        max_active=9, max_day=Decimal(9),
    )  # fmt: skip
    assert new
    voids = again.data["previous_voids"]
    assert [item["void_reason"] for item in voids] == ["refused_0", "refused_1"]
    assert [item["created_unix"] for item in voids] == [bench.clock.now(), bench.clock.now() + 1]
    assert all(item["uploads"] == "none" and item["spec_hash"] == "h" for item in voids)
    assert report(again)["previous_voids"] == voids
    assert again.reserved_usd == estimate, "the voided attempts released theirs; this one counts"
    assert "previous_voids" not in report(blocker)


# --- the command line (E-4) --------------------------------------------------------------------


@pytest.fixture
def terminal(
    bench: Bench, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> Terminal:
    monkeypatch.chdir(bench.folder)
    made = Terminal(bench, capsys)
    made.config.write_text(config_text(SECRETS))
    monkeypatch.setenv("BLUEBOX_CONFIG", str(made.config))
    bench.cloud.deny_secret("api-token", "3")
    return made


RUN = ("run", "task.py", "--secret", "api", "--timeout", "20s", "--detach")


def test_cli_discard_outputs_cleans_up_a_run_interrupted_after_its_never_started_record(
    terminal: Terminal, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Interrupted between the record and the cleanup: `reconcile --discard-outputs` settles
    it like `reconcile` and `cancel`, as the changelog says."""
    code, data = terminal.json(*RUN, "--idempotency-key", "k")
    run_id = data["run_id"]
    after_the_start_window(terminal.bench, run_id)
    real = Lifecycle._clean

    def killed(self: Lifecycle, record: Record, *, discard: bool = False) -> Record:
        raise Killed

    monkeypatch.setattr(Lifecycle, "_clean", killed)
    with pytest.raises(Killed):
        terminal.call("cancel", run_id)
    monkeypatch.setattr(Lifecycle, "_clean", real)
    pending = record_of(terminal.bench, run_id)
    assert (pending.state, pending.data["workload"]["category"]) == ("pending", "start_refused")
    assert terminal.bench.cloud.get_job(job_name(run_id)) is None
    code, data = terminal.json("reconcile", run_id, "--discard-outputs")
    assert (code, data["state"], data["compute_state"]) == (10, "closed", "not_started")
    assert (data["phase"], data["holds_slot"]) == ("closed", False)
    assert data["cleanup"]["status"] == "verified"
    assert "error" not in data
    assert terminal.bench.leftovers() == 0


def test_cli_job_not_seen_keeps_the_place_and_says_to_cancel_again(
    terminal: Terminal, monkeypatch: pytest.MonkeyPatch
) -> None:
    code, data = terminal.json(*RUN, "--idempotency-key", "k")
    run_id = data["run_id"]
    after_the_start_window(terminal.bench, run_id)
    cloud = terminal.bench.cloud
    real_get, real_delete = cloud.get_job, Lifecycle._delete_job
    armed: list[int] = []

    def get(name: str) -> Any:
        found = real_get(name)
        if armed:
            armed.clear()
            return None
        return found

    def delete(self: Lifecycle, record: Record, *, unstarted: bool = False) -> None:
        if unstarted:
            armed.append(1)
        real_delete(self, record, unstarted=unstarted)

    monkeypatch.setattr(cloud, "get_job", get)
    monkeypatch.setattr(Lifecycle, "_delete_job", delete)
    code, data = terminal.json("cancel", run_id)
    assert (code, data["error"]["code"], data["state"]) == (20, "job_not_seen", "pending")
    assert (data["phase"], data["holds_slot"], data["compute_state"]) == (
        "start_refused", True, "may_be_active",
    )  # fmt: skip
    assert data["settle_after"] is not None
    assert data["next_command"] == f"blueboxctl cancel {run_id}"
    assert "workload" not in record_of(terminal.bench, run_id).data
    code, text, _ = terminal.call("cancel", run_id)  # armed again by the deletion
    assert code == 20
    assert "job_not_seen" in text
    assert "one lookup did not find the job, which proves nothing" in text
    monkeypatch.setattr(Lifecycle, "_delete_job", real_delete)
    code, data = terminal.json("cancel", run_id)
    assert (code, data["state"], data["holds_slot"]) == (10, "closed", False)
    assert cloud.count("delete_job") == 1


def test_cli_list_and_status_show_phase_and_place(terminal: Terminal) -> None:
    code, data = terminal.json(*RUN, "--idempotency-key", "k")
    run_id = data["run_id"]
    code, listed = terminal.json("list")
    (row,) = listed["runs"]
    assert (row["phase"], row["holds_slot"]) == ("active", True)
    code, data = terminal.json("fetch", run_id)
    assert (code, data["error"]["code"]) == (20, "start_refused")
    assert (data["phase"], data["holds_slot"]) == ("start_refused", True)
    assert data["settle_after"] is not None
    code, listed = terminal.json("list", "--active")
    assert [(r["run_id"], r["phase"]) for r in listed["runs"]] == [(run_id, "start_refused")]


def test_cli_held_run_whose_end_was_not_seen_says_it_still_counts(
    bench: Bench, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.chdir(bench.folder)
    plain = Terminal(bench, capsys)
    monkeypatch.setenv("BLUEBOX_CONFIG", str(plain.config))
    run_id = lost_job(bench)
    code, data = plain.json("list")
    (row,) = data["runs"]
    assert (row["run_id"], row["phase"], row["holds_slot"]) == (run_id, "held", True)
    code, text, _ = plain.call("fetch", run_id)
    assert code == 20
    assert "Slot        still counted among the active runs" in text
    limit = watch_limit(record_of(bench, run_id))
    assert limit is not None
    bench.clock.time = limit + 1
    code, text, _ = plain.call("fetch", run_id)
    assert "Slot        still counted" not in text


# --- the simulator's own delete limit stays the simulator's ---------------------------------------


def test_the_real_runner_keeps_its_own_delete_limit() -> None:
    """The simulated launcher gets 30 s, set on its own copy of the uploaded runner only."""
    assert runner.DELETE_LIMIT_S == 5.0
    source = (Path(runner.__file__).parent / "simulator" / "container.py").read_text()
    assert "runner.DELETE_LIMIT_S = 30.0" in source
    assert "load(Path(sys.argv[1]))" in source, "the uploaded file, not the installed module"
