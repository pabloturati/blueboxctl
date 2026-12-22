"""The failure matrix around settling a run whose execution the provider never starts.

Each case changes one thing that a real settlement can meet: a process killed between two
steps, a job that is not this run's, an old record, a provider that does not answer, refuses,
or shows a change late, a job that did start, outputs that a runner left behind. In every one,
nothing is deleted without fresh provider evidence, the reservation is counted once, and a
later command converges. Simulator only: nothing here is evidence of what the provider does.
"""

from __future__ import annotations

import json
from dataclasses import replace
from typing import Any

import pytest
from conftest import Bench
from test_never_started import (
    REFUSED_CANCEL,
    active,
    after_the_start_window,
    ledger_of,
    record_of,
    unstartable,
)

from blueboxctl.errors import (
    InvalidInput,
    ProviderAmbiguous,
    ProviderError,
    RunNotFound,
    StartRefused,
    Uncertain,
)
from blueboxctl.lifecycle import (
    READ_ATTEMPTS,
    START_REFUSED_WAIT_S,
    compute_state,
    exit_code,
    next_command,
    report,
)
from blueboxctl.provider import execution_name, job_name, run_prefix
from blueboxctl.runstate import holds_slot

# Every test here has a time limit, so that "no command loops" is checked, not only claimed.
pytestmark = pytest.mark.usefixtures("time_limit")

UNCLEAR = ProviderAmbiguous("provider_unclear", "DeadlineExceeded")
DENIED = ProviderError("provider_rejected", "PermissionDenied")


class Killed(BaseException):
    """Like a killed process: no handler in the code under test may catch it."""


def settled_once(bench: Bench, run_id: str, reserved: Any) -> None:
    """Closed, verified, counted once in the day's total, holding no slot."""
    record = record_of(bench, run_id)
    assert record.state == "closed"
    assert record.data["cleanup"]["status"] == "verified"
    assert record.reserved_usd == reserved
    assert ledger_of(bench).reserved_today(bench.clock.now()) == reserved
    assert active(bench) == 0
    assert bench.leftovers() == 0


# --- a process killed between the steps of a settlement ---------------------------------------


def test_killed_after_the_delete_and_before_the_record_converges(bench: Bench) -> None:
    """The job is gone, but the record was not changed: the next command cannot know who
    deleted it, so it holds the run for an explicit decision instead of calling it settled."""
    run_id = unstartable(bench)
    reserved = record_of(bench, run_id).reserved_usd
    after_the_start_window(bench, run_id)
    real = bench.cloud.delete_job

    def delete_then_die(job: Any) -> None:
        real(job)
        raise Killed

    bench.cloud.delete_job = delete_then_die  # type: ignore[method-assign]
    with pytest.raises(Killed):
        bench.lifecycle().cancel(run_id)
    bench.cloud.delete_job = real  # type: ignore[method-assign]
    record = record_of(bench, run_id)
    assert (record.state, "workload" in record.data) == ("pending", False)
    assert active(bench) == 1, "the slot is still held after the crash"

    record = bench.lifecycle().cancel(run_id)
    assert record.state == "held"
    assert "provider_status_missing" in record.data["warnings"]
    # Its end was not seen: look again. Discarding is a person's decision, never the next step.
    assert next_command(record) == f"blueboxctl fetch {run_id}"
    record = bench.lifecycle().reconcile(run_id, discard=True)
    assert bench.cloud.count("delete_job") == 1, "never deleted twice"
    settled_once(bench, run_id, reserved)
    assert exit_code(record) == 20, "an unexplained end is reported as uncertain"
    assert holds_slot(record, bench.clock.now()), "counted until its time limit all the same"


def test_killed_after_the_record_and_before_the_cleanup_converges(bench: Bench) -> None:
    """The job was seen gone and the run recorded as never started; the files remain."""
    run_id = unstartable(bench)
    reserved = record_of(bench, run_id).reserved_usd
    after_the_start_window(bench, run_id)
    lifecycle = bench.lifecycle()

    def die(record: Any, **options: Any) -> Any:
        raise Killed

    lifecycle._clean = die  # type: ignore[method-assign]
    with pytest.raises(Killed):
        lifecycle.cancel(run_id)
    record = record_of(bench, run_id)
    assert (record.state, record.data["workload"]["category"]) == ("pending", "start_refused")
    assert compute_state(record) == "not_started"
    assert active(bench) == 1

    for command in ("cancel", "finish", "reconcile"):
        record = getattr(bench.lifecycle(), command)(run_id)
        assert (record.state, exit_code(record)) == ("closed", 10), command
        assert record.data["workload"]["category"] == "start_refused"
    assert bench.cloud.count("delete_job") == 1
    settled_once(bench, run_id, reserved)


def test_killed_during_the_cleanup_converges(bench: Bench) -> None:
    run_id = unstartable(bench)
    reserved = record_of(bench, run_id).reserved_usd
    after_the_start_window(bench, run_id)
    bench.cloud.fail("delete_object", Killed())  # type: ignore[arg-type]
    with pytest.raises(Killed):
        bench.lifecycle().cancel(run_id)
    record = bench.lifecycle().cancel(run_id)  # nothing left to stop: it says what is next
    assert record.state == "cleaning"
    assert next_command(record) == f"blueboxctl reconcile {run_id}"
    record = bench.lifecycle().reconcile(run_id)
    assert (record.state, record.data["workload"]["category"]) == ("closed", "start_refused")
    settled_once(bench, run_id, reserved)


# --- only this run's job, in this place, on fresh evidence ------------------------------------


@pytest.mark.parametrize("label", ["bluebox-install", "bluebox-spec", "managed-by"])
def test_a_job_with_this_name_but_not_this_run_is_never_deleted(bench: Bench, label: str) -> None:
    run_id = unstartable(bench)
    path = bench.cloud.root / "jobs" / f"{job_name(run_id)}.json"
    job = json.loads(path.read_text())
    job["labels"][label] = "someone-else"
    path.write_text(json.dumps(job))
    after_the_start_window(bench, run_id)
    with pytest.raises(Uncertain) as caught:
        bench.lifecycle().cancel(run_id)
    assert caught.value.code == "foreign_job"
    assert bench.cloud.count("delete_job") == bench.cloud.count("delete_object") == 0
    assert record_of(bench, run_id).state == "pending"
    assert active(bench) == 1


def test_another_run_id_or_another_place_deletes_nothing(bench: Bench) -> None:
    run_id = unstartable(bench)
    after_the_start_window(bench, run_id)
    with pytest.raises(RunNotFound):
        bench.lifecycle().cancel("r" + "0" * 12)
    bench.config = replace(bench.config, project="another-project")
    with pytest.raises(InvalidInput) as caught:
        bench.lifecycle().cancel(run_id)
    assert caught.value.code == "wrong_configuration"
    assert bench.cloud.count("delete_job") == bench.cloud.count("cancel_execution") == 0
    assert record_of(bench, run_id).state == "pending"


def test_an_old_sighting_in_the_record_is_not_evidence(bench: Bench) -> None:
    """The record still says "cannot start", but the provider now shows an ordinary pending
    execution that accepts a cancellation: it is cancelled as usual, and its job is deleted
    only once the execution was seen to end."""
    run_id = unstartable(bench)
    with pytest.raises(StartRefused):
        bench.lifecycle().finish(run_id)
    assert record_of(bench, run_id).data["observed"]["start_refused_since"]
    bench.cloud.mode = "manual"
    bench.cloud.set_execution(job_name(run_id), start_refused=None)  # the secret became readable
    after_the_start_window(bench, run_id)
    record = bench.lifecycle().cancel(run_id)
    assert (record.state, record.data["workload"]["category"]) == ("closed", "cancelled")
    assert "start_refused" not in record.data["warnings"]
    assert "start_refused_since" not in record.data["observed"]
    assert bench.cloud.count("cancel_execution") == 1


def test_a_settled_record_read_before_another_command_settled_it_changes_nothing(
    bench: Bench,
) -> None:
    run_id = unstartable(bench)
    after_the_start_window(bench, run_id)
    stale = bench.lifecycle()  # a process that started before the other settled the run
    first = bench.lifecycle().cancel(run_id)
    writes = bench.cloud.writes
    assert stale.cancel(run_id) == first
    assert stale.reconcile(run_id, discard=True) == first
    assert bench.cloud.writes == writes


# --- a provider that does not answer, refuses, or shows a change late ---------------------------


def test_a_status_read_that_fails_while_settling_deletes_nothing(bench: Bench) -> None:
    run_id = unstartable(bench)
    after_the_start_window(bench, run_id)
    refused = StartRefused("start_refused", "seen", cancel_refused=True)
    bench.cloud.fail("get_execution", *[UNCLEAR] * READ_ATTEMPTS)
    with pytest.raises(ProviderAmbiguous):
        bench.lifecycle()._withdraw(run_id, refused)
    assert bench.cloud.count("delete_job") == bench.cloud.count("delete_object") == 0
    record = record_of(bench, run_id)
    assert (record.state, compute_state(record)) == ("pending", "may_be_active")
    assert active(bench) == 1
    assert bench.lifecycle().cancel(run_id).state == "closed"


def test_a_few_unclear_answers_are_asked_again_before_the_settlement(bench: Bench) -> None:
    run_id = unstartable(bench)
    after_the_start_window(bench, run_id)
    bench.cloud.fail("get_execution", UNCLEAR, UNCLEAR)
    bench.cloud.fail("get_job", UNCLEAR)
    record = bench.lifecycle().cancel(run_id)
    assert (record.state, record.data["workload"]["category"]) == ("closed", "start_refused")
    assert bench.cloud.count("delete_job") == 1


def test_one_not_found_at_the_settlements_first_look_is_not_proof_of_anything(
    bench: Bench,
) -> None:
    """A single "not found" for the job when the settlement first reads the provider: nothing
    is deleted or recorded, and the run is not taken for gone. The next look finds the job."""
    run_id = unstartable(bench)
    after_the_start_window(bench, run_id)
    lifecycle = bench.lifecycle()
    real_get, real_withdraw = bench.cloud.get_job, lifecycle._withdraw
    answers: list[None] = []

    def missing_once(name: str) -> Any:
        found = real_get(name)
        return answers.pop() if answers else found

    def withdraw(run: str, refused: StartRefused) -> Any:
        answers.append(None)  # the settlement's own first look
        return real_withdraw(run, refused)

    bench.cloud.get_job = missing_once  # type: ignore[method-assign]
    lifecycle._withdraw = withdraw  # type: ignore[method-assign]
    with pytest.raises(StartRefused):
        lifecycle.cancel(run_id)
    assert not answers, "the transient answer was seen"
    assert bench.cloud.count("delete_job") == 0
    assert "workload" not in record_of(bench, run_id).data
    assert active(bench) == 1
    assert bench.lifecycle().cancel(run_id).state == "closed"
    assert bench.cloud.count("delete_job") == 1


def not_found_before_the_delete(bench: Bench, lifecycle: Any) -> list[int]:
    """The job's lookup inside the never-started deletion answers "not found", once."""
    real_get, real_delete = bench.cloud.get_job, lifecycle._delete_job
    armed: list[int] = []

    def get(name: str) -> Any:
        found = real_get(name)
        if armed:
            armed.clear()
            return None
        return found

    def delete(record: Any, *, unstarted: bool = False) -> Any:
        if unstarted:
            armed.append(1)
        return real_delete(record, unstarted=unstarted)

    bench.cloud.get_job = get  # type: ignore[method-assign]
    lifecycle._delete_job = delete
    return armed


def test_one_not_found_just_before_the_delete_records_nothing(bench: Bench) -> None:
    """The settlement saw the job, then one lookup right before the delete says "not found".
    Nothing is deleted or recorded, the run keeps its slot, and the next `cancel` settles it."""
    run_id = unstartable(bench)
    reserved = record_of(bench, run_id).reserved_usd
    after_the_start_window(bench, run_id)
    lifecycle = bench.lifecycle()
    armed = not_found_before_the_delete(bench, lifecycle)
    with pytest.raises(Uncertain) as caught:
        lifecycle.cancel(run_id)
    assert caught.value.code == "job_not_seen"
    assert caught.value.exit_code == 20
    assert f"`blueboxctl cancel {run_id}` again" in caught.value.message
    assert not armed, "the transient answer was seen"
    assert bench.cloud.count("delete_job") == bench.cloud.count("delete_object") == 0
    record = record_of(bench, run_id)
    assert (record.state, "workload" in record.data, "cleanup" in record.data) == (
        "pending", False, False,
    )  # fmt: skip
    assert compute_state(record) == "may_be_active"
    assert next_command(record) == f"blueboxctl cancel {run_id}"
    assert active(bench) == 1, "the slot is still held"
    record = bench.lifecycle().cancel(run_id)
    assert (record.state, record.data["workload"]["category"]) == ("closed", "start_refused")
    assert bench.cloud.count("delete_job") == 1
    settled_once(bench, run_id, reserved)


def test_one_not_found_then_each_documented_command_converges_once(bench: Bench) -> None:
    """One "not found" inside the deletion, then `cancel`, `reconcile` and
    `reconcile --discard-outputs` in turn: the first stops with nothing recorded, and the
    next settles the run once; the others find it settled. No command loops."""
    run_id = unstartable(bench)
    reserved = record_of(bench, run_id).reserved_usd
    after_the_start_window(bench, run_id)
    lifecycle = bench.lifecycle()
    real_get = bench.cloud.get_job
    not_found_before_the_delete(bench, lifecycle)
    with pytest.raises(Uncertain) as caught:
        lifecycle.cancel(run_id)
    assert caught.value.code == "job_not_seen"
    assert bench.cloud.get_job(job_name(run_id)) is not None
    assert (record_of(bench, run_id).state, active(bench)) == ("pending", 1)
    bench.cloud.get_job = real_get  # type: ignore[method-assign]
    outcomes = [
        bench.lifecycle().cancel(run_id),
        bench.lifecycle().reconcile(run_id),
        bench.lifecycle().reconcile(run_id, discard=True),
    ]
    for record in outcomes:
        assert (record.state, exit_code(record), compute_state(record)) == (
            "closed", 10, "not_started",
        )  # fmt: skip
        assert record.data["workload"]["category"] == "start_refused"
        assert next_command(record) is None
    assert bench.cloud.count("delete_job") == 1
    settled_once(bench, run_id, reserved)


def outlived_run(bench: Bench) -> str:
    """The state an earlier development version could leave: recorded as never started on
    one "not found", while the job still existed; its cleanup then found it still active."""
    run_id = unstartable(bench)
    after_the_start_window(bench, run_id)
    lifecycle = bench.lifecycle()
    real = lifecycle._delete_job

    def as_before(record: Any, *, unstarted: bool = False) -> Any:
        if unstarted:
            return None  # what that version did after one "not found"
        return real(record, unstarted=unstarted)

    lifecycle._delete_job = as_before  # type: ignore[method-assign]
    record = lifecycle.cancel(run_id)
    assert record.state == "cleanup_failed"
    assert record.data["workload"]["category"] == "start_refused"
    assert record.data["cleanup"]["reason"] == "still_active"
    assert compute_state(record) == "may_be_active"
    assert bench.cloud.get_job(job_name(run_id)) is not None
    assert active(bench) == 0, "the slot was freed while the job existed"
    assert bench.cloud.count("delete_job") == bench.cloud.count("delete_object") == 0
    return run_id


def test_a_run_that_outlived_its_never_started_record_is_settled_by_cancel(bench: Bench) -> None:
    run_id = outlived_run(bench)
    reserved = record_of(bench, run_id).reserved_usd
    assert next_command(record_of(bench, run_id)) == f"blueboxctl cancel {run_id}"
    record = bench.lifecycle().cancel(run_id)
    assert (record.state, exit_code(record), compute_state(record)) == ("closed", 10, "not_started")
    assert record.data["workload"]["category"] == "start_refused"
    assert record.data["warnings"].count("start_refused") == 1
    assert bench.cloud.count("delete_job") == 1
    settled_once(bench, run_id, reserved)


@pytest.mark.parametrize("discard", [False, True], ids=["reconcile", "discard outputs"])
def test_reconcile_gives_an_outlived_run_its_slot_back_and_points_to_cancel(
    bench: Bench, discard: bool
) -> None:
    run_id = outlived_run(bench)
    reserved = record_of(bench, run_id).reserved_usd
    with pytest.raises(StartRefused) as caught:
        bench.lifecycle().reconcile(run_id, discard=discard)
    assert f"`blueboxctl cancel {run_id}` deletes its job and files" in caught.value.message
    record = record_of(bench, run_id)
    assert record.state == "pending"
    assert not {"workload", "outputs", "cleanup"} & set(record.data)
    assert "start_refused" not in record.data["warnings"]
    assert (compute_state(record), next_command(record)) == (
        "may_be_active", f"blueboxctl cancel {run_id}",
    )  # fmt: skip
    assert record.reserved_usd == reserved
    assert active(bench) == 1, "it holds its slot again"
    assert bench.cloud.count("delete_job") == bench.cloud.count("delete_object") == 0
    with pytest.raises(Uncertain) as again:
        bench.lifecycle().reconcile(run_id, discard=discard)
    # As for any never-started run that holds its slot: pointed to `cancel`, nothing deleted.
    assert again.value.code == ("still_active" if discard else "start_refused")
    assert f"`blueboxctl cancel {run_id}`" in again.value.message
    assert bench.cloud.count("delete_job") == bench.cloud.count("delete_object") == 0
    assert bench.lifecycle().cancel(run_id).state == "closed"
    assert bench.cloud.count("delete_job") == 1
    settled_once(bench, run_id, reserved)


def test_an_outlived_run_whose_job_then_goes_is_held_not_settled(bench: Bench) -> None:
    """Gone by other means: as for any lost job, several "not found" answers in a row, then
    held for an explicit decision. It is not recorded as never started."""
    run_id = outlived_run(bench)
    reserved = record_of(bench, run_id).reserved_usd
    job = bench.cloud.get_job(job_name(run_id))
    assert job is not None
    bench.cloud.delete_job(job)
    record = bench.lifecycle().reconcile(run_id)
    assert record.state == "held"
    assert "provider_status_missing" in record.data["warnings"]
    assert record.data["workload"]["category"] != "start_refused"
    assert compute_state(record) == "unknown"
    record = bench.lifecycle().reconcile(run_id, discard=True)
    assert (record.state, exit_code(record)) == ("closed", 20)
    settled_once(bench, run_id, reserved)


def test_an_outlived_run_that_shows_a_start_is_never_deleted_this_way(bench: Bench) -> None:
    run_id = outlived_run(bench)
    bench.cloud.mode = "manual"
    bench.cloud.set_execution(job_name(run_id), state="running", started=bench.clock.now())
    deletes = bench.cloud.count("delete_job")
    lifecycle = bench.lifecycle()
    seen: list[bool] = []
    real = lifecycle._delete_job

    def watched(record: Any, *, unstarted: bool = False) -> Any:
        seen.append(unstarted)
        return real(record, unstarted=unstarted)

    lifecycle._delete_job = watched  # type: ignore[method-assign]
    record = lifecycle.cancel(run_id)  # followed as an ordinary run: cancelled, seen to end
    assert True not in seen, "never the never-started deletion"
    assert (record.state, record.data["workload"]["category"]) == ("closed", "cancelled")
    assert "start_refused" not in record.data["warnings"]
    assert bench.cloud.count("delete_job") == deletes + 1


def test_a_watch_under_way_keeps_a_never_started_record_written_meanwhile(bench: Bench) -> None:
    """`fetch` is watching when `cancel` settles the run and is stopped before its cleanup.
    The watch then sees the job missing, and cleans up instead of holding the run."""
    run_id = unstartable(bench)
    reserved = record_of(bench, run_id).reserved_usd
    after_the_start_window(bench, run_id)
    other = bench.lifecycle()

    def die(record: Any, **options: Any) -> Any:
        raise Killed

    other._clean = die  # type: ignore[method-assign]
    real = bench.cloud.get_job
    meanwhile: list[int] = []

    def settled_meanwhile(name: str) -> Any:
        if not meanwhile:
            meanwhile.append(1)
            with pytest.raises(Killed):
                other.cancel(run_id)
        return real(name)

    bench.cloud.get_job = settled_meanwhile  # type: ignore[method-assign]
    record = bench.lifecycle().finish(run_id)
    assert meanwhile
    assert (record.state, exit_code(record)) == ("closed", 10)
    assert record.data["workload"]["category"] == "start_refused"
    assert compute_state(record) == "not_started"
    assert "provider_status_missing" not in record.data["warnings"]
    assert bench.cloud.count("delete_job") == 1
    settled_once(bench, run_id, reserved)


def test_a_not_found_right_after_a_refused_cancel_is_looked_at_again(bench: Bench) -> None:
    run_id = unstartable(bench)
    after_the_start_window(bench, run_id)
    real = bench.cloud.get_job
    answers: list[None] = [None]

    def missing_once(name: str) -> Any:
        found = real(name)
        return answers.pop() if answers and bench.cloud.count("cancel_execution") else found

    bench.cloud.get_job = missing_once  # type: ignore[method-assign]
    record = bench.lifecycle().cancel(run_id)
    assert not answers
    # Settled only after a second refused cancellation, on a fresh look at the job.
    assert bench.cloud.count("cancel_execution") == 2
    assert (record.state, record.data["workload"]["category"]) == ("closed", "start_refused")
    assert bench.cloud.count("delete_job") == 1


def test_a_refused_delete_keeps_the_run_and_its_slot(bench: Bench) -> None:
    run_id = unstartable(bench)
    after_the_start_window(bench, run_id)
    bench.cloud.fail("delete_job", DENIED)
    with pytest.raises(ProviderError) as caught:
        bench.lifecycle().cancel(run_id)
    assert caught.value is DENIED
    record = record_of(bench, run_id)
    assert (record.state, "workload" in record.data) == ("pending", False)
    assert compute_state(record) == "may_be_active"
    assert active(bench) == 1
    assert bench.lifecycle().cancel(run_id).state == "closed"


def test_a_refused_status_read_deletes_nothing(bench: Bench) -> None:
    run_id = unstartable(bench)
    after_the_start_window(bench, run_id)
    bench.cloud.fail("get_execution", DENIED)
    with pytest.raises(ProviderError):
        bench.lifecycle().cancel(run_id)
    assert bench.cloud.count("delete_job") == bench.cloud.count("cancel_execution") == 0
    assert record_of(bench, run_id).state == "pending"


def test_a_failed_start_shown_late_is_counted_from_when_it_was_seen(bench: Bench) -> None:
    """Delayed status: the provider shows the failed start only after a while."""
    run_id = unstartable(bench)
    bench.cloud.mode = "manual"
    message = json.loads(
        (bench.cloud.root / "executions" / f"{execution_name(run_id)}.json").read_text()
    )["start_refused"]
    bench.cloud.set_execution(job_name(run_id), start_refused=None)
    real = bench.cloud.get_execution
    looks: list[int] = []

    def shown_late(job: str, execution: str) -> Any:
        looks.append(1)
        if len(looks) == 20:
            bench.cloud.set_execution(job, start_refused=message)
            shown_late.at = bench.clock.now()  # type: ignore[attr-defined]
        return real(job, execution)

    bench.cloud.get_execution = shown_late  # type: ignore[method-assign]
    with pytest.raises(StartRefused):
        bench.lifecycle().finish(run_id)
    waited = bench.clock.now() - shown_late.at  # type: ignore[attr-defined]
    assert START_REFUSED_WAIT_S <= waited < START_REFUSED_WAIT_S + 10
    assert bench.cloud.count("delete_job") == 0


# --- a job that did start is never settled this way ---------------------------------------------


@pytest.mark.parametrize(
    "sign",
    [
        {"state": "running", "started": 1.0},
        {"tasks": [[0, 1.0, None, None, 0]]},
        {"retried": 1},
    ],
    ids=["start time", "a task", "a retry"],
)
def test_any_sign_of_a_start_blocks_the_delete(bench: Bench, sign: dict[str, Any]) -> None:
    run_id = unstartable(bench)
    bench.cloud.set_execution(job_name(run_id), **sign)
    bench.cloud.fail("cancel_execution", *[REFUSED_CANCEL] * 10)
    after_the_start_window(bench, run_id)
    with pytest.raises(ProviderError):
        bench.lifecycle().cancel(run_id)
    assert bench.cloud.count("delete_job") == bench.cloud.count("delete_object") == 0
    record = record_of(bench, run_id)
    assert record.state in ("pending", "running")
    assert compute_state(record) == "may_be_active"
    assert active(bench) == 1


# --- outputs: kept on evidence, deleted only on an explicit choice ---------------------------


def test_outputs_left_by_a_runner_are_kept_even_when_discarding_is_asked(bench: Bench) -> None:
    run_id = unstartable(bench)
    result = f"{run_prefix(run_id)}out/task-0/result.json"
    bench.cloud.put(result, b"{}")
    after_the_start_window(bench, run_id)
    with pytest.raises(Uncertain) as caught:
        bench.lifecycle().cancel(run_id)
    assert caught.value.code == "runner_started"
    with pytest.raises(Uncertain) as caught:
        bench.lifecycle().reconcile(run_id, discard=True)
    assert caught.value.code == "still_active", "the operator's choice alone deletes nothing"
    assert (bench.cloud.root / "objects" / result).exists()
    assert bench.cloud.count("delete_job") == bench.cloud.count("delete_object") == 0


def test_a_settled_run_never_writes_an_output_folder(bench: Bench) -> None:
    run_id = unstartable(bench)
    after_the_start_window(bench, run_id)
    record = bench.lifecycle().cancel(run_id)
    assert record.data["outputs"] == {
        "verified": False, "files": 0, "directory": None, "problems": [],
    }  # fmt: skip
    assert not bench.out().exists()


# --- the reservation: kept on the record, counted once, no longer holding a slot ---------------


def test_a_settled_run_keeps_its_reservation_and_frees_its_slot(bench: Bench) -> None:
    run_id = unstartable(bench)
    reserved = record_of(bench, run_id).reserved_usd
    after_the_start_window(bench, run_id)
    bench.lifecycle().cancel(run_id)
    for _ in range(3):  # repeated commands neither add nor release anything
        bench.lifecycle().cancel(run_id)
        bench.lifecycle().reconcile(run_id)
    settled_once(bench, run_id, reserved)
    bench.policy(max_active_runs=1)
    other = bench.lifecycle().submit(bench.request("k2"), bench.out("k2"))
    assert other.state == "pending", "the slot is free for the next run"
    total = ledger_of(bench).reserved_today(bench.clock.now())
    assert total == reserved + other.reserved_usd, "both stay in the day's total"


# --- the JSON a caller reads ---------------------------------------------------------------------


def test_a_settled_run_reports_the_usual_fields_and_nothing_else(bench: Bench) -> None:
    usual = report(
        bench.lifecycle().finish(
            bench.lifecycle().submit(bench.request("plain"), bench.out("plain")).run_id
        )
    )
    run_id = unstartable(bench)
    after_the_start_window(bench, run_id)
    settled = report(bench.lifecycle().cancel(run_id))
    assert set(settled) == set(usual)
    assert set(settled["workload"]) == {
        "status", "category", "exit_code", "tasks_expected", "tasks_with_valid_result", "tasks",
    }  # fmt: skip
    assert set(settled["outputs"]) <= set(usual["outputs"])
    assert set(settled["cleanup"]) == set(usual["cleanup"])
    assert settled["compute_state"] == "not_started"
    assert settled["access"]["network"] == "none"
    assert settled["billed_cost_usd"] is None
    assert set(settled["observed"]) - set(usual["observed"]) <= {"start_refused_since"}
