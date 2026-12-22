"""Submission, recovery, collection and cleanup against the fake cloud."""

from __future__ import annotations

import json
import time
from dataclasses import replace
from decimal import Decimal
from threading import Thread
from typing import Any

import pytest
from conftest import Bench

from blueboxctl.errors import (
    AlreadyExists,
    BlueBoxError,
    Cancelled,
    CancelledWithLeftovers,
    InvalidInput,
    JobNotCreated,
    PolicyRefused,
    ProviderAmbiguous,
    ProviderAuthError,
    ProviderError,
    RunNotFound,
    Uncertain,
)
from blueboxctl.ledger import Ledger, Record
from blueboxctl.lifecycle import (
    Lifecycle,
    compute_state,
    exit_code,
    make_run_id,
    next_command,
    report,
)
from blueboxctl.provider import BucketFacts, execution_name, job_name

UNCLEAR = ProviderAmbiguous("provider_unclear", "DeadlineExceeded")
REFUSED = ProviderError("provider_rejected", "InvalidArgument")
NO_LOGIN = ProviderAuthError("auth_failed", "expired")


def run(bench: Bench, **options: Any) -> Record:
    lifecycle = bench.lifecycle()
    record = lifecycle.submit(bench.request(**options), bench.out())
    return lifecycle.finish(record.run_id)


# --- the normal path ------------------------------------------------------------------


def test_run_returns_verified_outputs_and_leaves_nothing(bench: Bench) -> None:
    record = run(bench, tasks=3)
    assert exit_code(record) == 0
    data = report(record)
    assert data["workload"]["status"] == "succeeded"
    assert data["workload"]["tasks_with_valid_result"] == 3
    assert data["outputs"] == {
        "verified": True, "files": 3, "directory": str(bench.out()), "problems": [],
    }  # fmt: skip
    assert data["cleanup"]["status"] == "verified"
    assert data["billed_cost_usd"] is None
    assert data["next_command"] is None
    assert [(bench.out() / f"task-{i}/index.txt").read_text() for i in range(3)] == ["0", "1", "2"]
    assert bench.leftovers() == 0
    assert bench.started() == 1


def test_failed_script_is_reported_collected_and_cleaned(bench: Bench) -> None:
    bench.script.write_text(bench.script.read_text() + "\nraise SystemExit(7)")
    record = run(bench)
    assert exit_code(record) == 10
    assert record.data["workload"]["exit_code"] == 7
    assert (bench.out() / "task-0/index.txt").exists()
    assert bench.leftovers() == 0


def test_repeated_request_starts_nothing_new(bench: Bench) -> None:
    first = run(bench)
    again = run(bench)
    assert (again.run_id, again.state) == (first.run_id, "closed")
    assert bench.started() == 1
    with pytest.raises(InvalidInput, match="different request"):
        run(bench, timeout="21s")


def test_existing_output_folder_is_refused_before_anything_else(bench: Bench) -> None:
    bench.out().mkdir()
    with pytest.raises(InvalidInput, match="already exists"):
        run(bench)
    assert bench.cloud.calls == []


# --- refusals before any write --------------------------------------------------------


@pytest.mark.parametrize(
    "facts",
    [
        BucketFacts("US-EAST1", 0, True, 2),
        BucketFacts("US-CENTRAL1", 604800, True, 2),
        BucketFacts("US-CENTRAL1", 0, False, 2),
        BucketFacts("US-CENTRAL1", 0, True, None),
        BucketFacts("US-CENTRAL1", 0, True, 30),
        BucketFacts("US-CENTRAL1", 0, True, 2, versioned=True),
    ],
)
def test_unsafe_bucket_is_refused(bench: Bench, facts: BucketFacts) -> None:
    bench.cloud.facts = facts
    with pytest.raises(PolicyRefused, match="not safe"):
        run(bench)
    assert bench.cloud.writes == 0
    assert bench.lifecycle().ledger.reserved_today(bench.clock.now()) == 0


def test_active_runs_from_another_machine_count(bench: Bench) -> None:
    bench.cloud.mode = "manual"
    for key in ("a", "b"):
        other = bench.lifecycle("other-machine")
        other.submit(bench.request(key), bench.out(key))
    with pytest.raises(PolicyRefused, match="project already has 2"):
        run(bench)
    assert bench.started() == 2


def test_files_left_by_a_voided_attempt_are_never_forgotten(bench: Bench) -> None:
    """Two processes with one key: B looks it up before A exists and reserves after A failed."""
    a, b = bench.lifecycle(), bench.lifecycle()
    real = b.ledger.reserve

    def reserve(*args: Any, **options: Any) -> Any:
        bench.cloud.fail("upload", None, *[UNCLEAR] * 5)  # one file arrives
        bench.cloud.fail("list_objects", *[UNCLEAR] * 5)  # and cannot be deleted
        with pytest.raises(JobNotCreated):
            a.submit(bench.request(), bench.out())
        return real(*args, **options)

    b.ledger.reserve = reserve  # type: ignore[method-assign]
    bench.cloud.fail("bucket_facts", None, NO_LOGIN)
    with pytest.raises(JobNotCreated) as caught:
        b.submit(bench.request(), bench.out())
    assert "files may have been uploaded" in caught.value.message
    record = b.ledger.get(make_run_id(bench.config, "k1"))
    assert (record.state, record.data["uploads"], exit_code(record)) == ("voided", "possible", 20)


def test_uploads_that_use_up_the_start_window_create_no_job(bench: Bench) -> None:
    real = bench.cloud.upload

    def slow(name: str, data: bytes) -> None:
        real(name, data)
        bench.clock.time += 200  # 4 files, so 800 of the 900 s

    bench.cloud.upload = slow  # type: ignore[method-assign]
    with pytest.raises(PolicyRefused, match="no job was created"):
        bench.lifecycle().submit(bench.request(tasks=4), bench.out())
    assert bench.cloud.count("create_job") == 0
    assert bench.leftovers() == 0
    bench.cloud.upload = real  # type: ignore[method-assign]
    assert exit_code(run(bench, tasks=4)) == 0, "the key is free again"


# --- unclear submissions --------------------------------------------------------------


def test_lost_reply_is_adopted_not_repeated(bench: Bench) -> None:
    bench.cloud.fail("create_job", UNCLEAR, after=True)
    assert exit_code(run(bench)) == 0
    assert bench.cloud.count("create_job") == 1


@pytest.mark.parametrize("error", [UNCLEAR, NO_LOGIN])
def test_unclear_create_is_never_sent_again(bench: Bench, error: BlueBoxError) -> None:
    bench.cloud.fail("create_job", error)
    with pytest.raises(Uncertain) as caught:
        run(bench)
    assert caught.value.exit_code == 20
    lifecycle = bench.lifecycle()
    run_id = make_run_id(bench.config, "k1")
    assert lifecycle.ledger.get(run_id).state == "submit_unknown"
    assert lifecycle.ledger.reserved_today(bench.clock.now()) > 0
    # The same request, and reconcile, both refuse to guess.
    for action in (lambda: run(bench), lambda: lifecycle.reconcile(run_id)):
        with pytest.raises(Uncertain):
            action()
    assert bench.cloud.count("create_job") == 1


def test_job_that_appears_late_is_adopted(bench: Bench) -> None:
    bench.cloud.fail("create_job", UNCLEAR, after=True)
    real = bench.cloud.get_job
    bench.cloud.get_job = lambda name: None  # type: ignore[method-assign]
    with pytest.raises(Uncertain):
        run(bench)
    bench.cloud.get_job = real  # type: ignore[method-assign]
    assert exit_code(run(bench)) == 0
    assert bench.started() == 1


def test_unfound_submission_closes_only_after_its_start_window(bench: Bench) -> None:
    bench.cloud.fail("create_job", UNCLEAR)
    with pytest.raises(Uncertain):
        run(bench)
    run_id = make_run_id(bench.config, "k1")
    bench.clock.time += 1000
    record = bench.lifecycle().reconcile(run_id)
    assert (record.state, record.data["workload"]["status"]) == ("closed", "unknown")
    assert exit_code(record) == 20
    assert report(record)["compute_state"] == "unknown"
    assert record.reserved_usd > 0, "a late job could still bill its minimum"
    assert bench.leftovers() == 0
    assert bench.cloud.count("create_job") == 1


def test_definite_rejection_frees_the_slot(bench: Bench) -> None:
    bench.cloud.fail("create_job", REFUSED)
    with pytest.raises(ProviderError):
        run(bench)
    assert bench.leftovers() == 0
    assert bench.lifecycle().ledger.reserved_today(bench.clock.now()) == 0
    assert exit_code(run(bench)) == 0  # the key is free again


def test_foreign_job_with_our_name_is_not_adopted_or_deleted(bench: Bench) -> None:
    run_id = make_run_id(bench.config, "k1")
    path = bench.cloud.root / "jobs" / f"{job_name(run_id)}.json"
    path.write_text(json.dumps({"name": job_name(run_id), "labels": {"managed-by": "someone"}}))
    with pytest.raises(Uncertain, match="labels"):
        run(bench)
    with pytest.raises(Uncertain):
        bench.lifecycle().finish(run_id)
    assert path.exists()


# --- a crash at any point -------------------------------------------------------------


class Crash(BaseException):
    """Like a killed process: no handler in the code under test may catch it."""


def crash_points() -> list[tuple[int, bool]]:
    return [(number, after) for number in range(40) for after in (False, True)]


@pytest.mark.parametrize(("number", "after"), crash_points())
def test_crash_anywhere_never_starts_the_work_twice(bench: Bench, number: int, after: bool) -> None:
    """Die before or after the n-th provider call, then repeat the same request."""
    real, seen = bench.cloud._call, 0

    def dying(method: str, action: Any) -> Any:
        nonlocal seen
        seen += 1
        if seen - 1 == number and not after:
            raise Crash
        value = real(method, action)
        if seen - 1 == number:
            raise Crash
        return value

    bench.cloud._call = dying  # type: ignore[method-assign]
    crashed = False
    try:
        run(bench, tasks=2)
    except Crash:
        crashed = True
    bench.cloud._call = real  # type: ignore[method-assign]

    try:
        record = run(bench, tasks=2)
    except Uncertain:
        # Only acceptable when the crash hit right before the create call was applied.
        assert crashed
        assert bench.started() == 0
        bench.clock.time += 1000
        record = bench.lifecycle().reconcile(make_run_id(bench.config, "k1"))
        assert exit_code(record) == 20
        assert bench.started() == 0
    else:
        assert exit_code(record) == 0
        assert bench.started() == 1
    assert bench.leftovers() == 0


def test_the_crash_test_covers_the_whole_run(bench: Bench) -> None:
    run(bench, tasks=2)
    assert len(bench.cloud.calls) <= 40


# --- watching ---------------------------------------------------------------------------


def test_login_expiry_keeps_the_run_recoverable(bench: Bench) -> None:
    lifecycle = bench.lifecycle()
    record = lifecycle.submit(bench.request(), bench.out())
    bench.cloud.fail("get_job", NO_LOGIN)
    with pytest.raises(ProviderAuthError) as caught:
        lifecycle.finish(record.run_id)
    assert caught.value.exit_code == 20
    saved = lifecycle.ledger.get(record.run_id)
    assert next_command(saved) == f"blueboxctl fetch {record.run_id}"
    assert exit_code(bench.lifecycle().finish(record.run_id)) == 0


def test_short_outages_are_retried(bench: Bench) -> None:
    bench.cloud.fail("get_execution", UNCLEAR, UNCLEAR, UNCLEAR)
    assert exit_code(run(bench)) == 0


def test_one_not_found_reply_does_not_end_the_watch(bench: Bench) -> None:
    lifecycle = bench.lifecycle()
    record = lifecycle.submit(bench.request(), bench.out())
    real, replies = bench.cloud.get_job, [None, None]
    bench.cloud.get_job = (  # type: ignore[method-assign]
        lambda name: replies.pop() if replies else real(name)
    )
    assert exit_code(lifecycle.finish(record.run_id)) == 0


def test_endless_run_becomes_uncertain_not_finished(bench: Bench) -> None:
    bench.cloud.mode = "manual"
    with pytest.raises(Uncertain, match="past its time limit"):
        run(bench)
    record = bench.lifecycle().ledger.get(make_run_id(bench.config, "k1"))
    assert record.state == "pending"
    assert bench.leftovers() > 0, "nothing is deleted while the run may be active"


def test_job_deleted_by_someone_is_unknown_and_held(bench: Bench) -> None:
    bench.cloud.mode = "manual"
    lifecycle = bench.lifecycle()
    record = lifecycle.submit(bench.request(), bench.out())
    (bench.cloud.root / "jobs" / f"{job_name(record.run_id)}.json").unlink()
    record = lifecycle.finish(record.run_id)
    assert (record.state, exit_code(record)) == ("held", 20)
    assert compute_state(record) == "unknown", "nobody saw the execution end"


def test_launch_failure_is_a_failure(bench: Bench) -> None:
    bench.cloud.mode = "manual"
    lifecycle = bench.lifecycle()
    record = lifecycle.submit(bench.request(), bench.out())
    name = job_name(record.run_id)
    path = bench.cloud.root / "jobs" / f"{name}.json"
    path.write_text(json.dumps(json.loads(path.read_text()) | {"launch_error": "no image"}))
    (bench.cloud.root / "executions" / f"{execution_name(record.run_id)}.json").unlink()
    record = lifecycle.finish(record.run_id)
    assert record.data["workload"]["category"] == "launch_failed"
    assert exit_code(record) == 10
    assert bench.leftovers() == 0


def test_slow_status_does_not_undo_a_newer_state(bench: Bench) -> None:
    """`status` reads the provider while `run` collects the outputs and fails to clean up."""
    run_command, status = bench.lifecycle(), bench.lifecycle()
    run_id = run_command.submit(bench.request(), bench.out()).run_id
    stale = status.ledger.get(run_id)
    real = bench.cloud.get_execution

    def slow(job: str, execution: str) -> Any:
        view = real(job, execution)
        bench.cloud.get_execution = real  # type: ignore[method-assign]
        bench.cloud.fail("delete_object", REFUSED)
        assert run_command.finish(run_id).state == "cleanup_failed"
        return view

    bench.cloud.get_execution = slow  # type: ignore[method-assign]
    record, _, _ = status.refresh(stale)
    assert record.state == "cleanup_failed"
    final = bench.lifecycle().reconcile(run_id)
    assert (final.state, exit_code(final)) == ("closed", 0)


def test_two_fetches_keep_the_success(bench: Bench) -> None:
    fast, slow = bench.lifecycle(), bench.lifecycle()
    run_id = fast.submit(bench.request(), bench.out()).run_id
    real = bench.cloud.get_execution

    def overtaken(job: str, execution: str) -> Any:
        view = real(job, execution)
        bench.cloud.get_execution = real  # type: ignore[method-assign]
        record, seen, found = fast.wait(fast.ledger.get(run_id))
        assert fast._collect(record, seen, found).state == "collected"
        return view

    bench.cloud.get_execution = overtaken  # type: ignore[method-assign]
    final = slow.finish(run_id)
    assert (final.state, exit_code(final)) == ("closed", 0)
    assert exit_code(fast.finish(run_id)) == 0


def test_a_held_run_is_not_cleaned_by_a_process_that_came_late(bench: Bench) -> None:
    lifecycle = bench.lifecycle()
    run_id = lifecycle.submit(bench.request(), bench.out()).run_id
    lifecycle.ledger.update(run_id, "held")
    assert lifecycle._clean(lifecycle.ledger.get(run_id)).state == "held"
    assert bench.leftovers() > 0


# --- evidence that disagrees ----------------------------------------------------------


def test_provider_failure_with_valid_results_is_success_with_a_warning(bench: Bench) -> None:
    lifecycle = bench.lifecycle()
    record = lifecycle.submit(bench.request(), bench.out())
    bench.cloud.set_execution(job_name(record.run_id), state="failed", retried=1)
    record = lifecycle.finish(record.run_id)
    assert exit_code(record) == 0
    assert record.data["warnings"] == ["provider_reported_retry", "provider_status_mismatch"]
    assert record.data["observed"]["provider_state"] == "failed"


@pytest.mark.parametrize("damage", ["delete", "corrupt", "wrong_run"])
def test_bad_result_is_never_success_and_files_are_kept(bench: Bench, damage: str) -> None:
    lifecycle = bench.lifecycle()
    record = lifecycle.submit(bench.request(tasks=2), bench.out())
    path = bench.cloud.root / "objects/runs" / record.run_id / "out/task-1/result.json"
    if damage == "delete":
        path.unlink()
    elif damage == "corrupt":
        path.write_text("{")
    else:
        path.write_text(json.dumps(json.loads(path.read_text()) | {"run_id": "r0"}))
    record = lifecycle.finish(record.run_id)
    assert (record.state, exit_code(record)) == ("held", 20)
    assert record.data["workload"]["status"] == "unknown"
    assert bench.leftovers() > 0
    assert exit_code(lifecycle.reconcile(record.run_id)) == 20
    assert bench.leftovers() > 0
    record = lifecycle.reconcile(record.run_id, discard=True)
    assert record.state == "closed"
    assert exit_code(record) == 20, "cleaning up does not turn an unknown result into a success"
    assert bench.leftovers() == 0


def test_changed_output_is_not_delivered(bench: Bench) -> None:
    lifecycle = bench.lifecycle()
    record = lifecycle.submit(bench.request(), bench.out())
    path = bench.cloud.root / "objects/runs" / record.run_id / "out/task-0/files/index.txt"
    path.write_text("1")
    record = lifecycle.finish(record.run_id)
    assert (record.state, exit_code(record)) == ("held", 20)
    assert "hash" in record.data["outputs"]["problems"][0]
    assert not bench.out().exists()


def test_held_run_can_be_fetched_once_the_folder_is_free(bench: Bench) -> None:
    lifecycle = bench.lifecycle()
    record = lifecycle.submit(bench.request(), bench.out())
    bench.out().mkdir()
    assert exit_code(lifecycle.finish(record.run_id)) == 20
    bench.out().rmdir()
    assert exit_code(lifecycle.finish(record.run_id)) == 0


# --- cancelling -------------------------------------------------------------------------


def test_cancel_twice_sends_one_cancellation(bench: Bench) -> None:
    bench.cloud.mode = "manual"
    lifecycle = bench.lifecycle()
    record = lifecycle.submit(bench.request(), bench.out())
    first = lifecycle.cancel(record.run_id)
    second = lifecycle.cancel(record.run_id)
    assert exit_code(first) == exit_code(second) == 12
    assert bench.cloud.count("cancel_execution") == 1
    assert bench.leftovers() == 0


def test_cancel_racing_another_cancel_waits_instead_of_failing(bench: Bench) -> None:
    # Live E09: two `cancel` commands at once; the provider applied the first and
    # answered the second with a conflict. The tool exited 1 with the run unsettled.
    bench.cloud.mode = "manual"
    lifecycle = bench.lifecycle()
    record = lifecycle.submit(bench.request(), bench.out())
    bench.cloud.fail("cancel_execution", AlreadyExists("already_exists", "Aborted"), after=True)
    result = lifecycle.cancel(record.run_id)
    assert exit_code(result) == 12
    assert result.data["cleanup"]["status"] == "verified"
    assert exit_code(lifecycle.cancel(record.run_id)) == 12
    assert bench.cloud.count("cancel_execution") == 1
    assert bench.leftovers() == 0


CONFLICT = AlreadyExists("already_exists", "Aborted")


def running(bench: Bench) -> str:
    """A submitted run whose execution is active until it is cancelled."""
    bench.cloud.mode = "manual"
    run_id = bench.lifecycle().submit(bench.request(), bench.out()).run_id
    bench.cloud.set_execution(job_name(run_id), state="running")
    return run_id


def test_a_conflict_does_not_count_as_a_sent_cancellation(bench: Bench) -> None:
    run_id = running(bench)
    bench.cloud.fail("cancel_execution", CONFLICT)  # and not applied
    assert exit_code(bench.lifecycle().cancel(run_id)) == 12
    assert bench.cloud.count("cancel_execution") == 2


DEFINITE = ProviderError("provider_rejected", "FailedPrecondition")


def test_a_refused_cancel_goes_on_if_the_run_has_just_ended(bench: Bench) -> None:
    run_id = running(bench)

    def too_late(job: str, execution: str) -> None:
        bench.cloud.set_execution(job, state="failed", completed=1.0)
        raise DEFINITE

    bench.cloud.cancel_execution = too_late  # type: ignore[method-assign]
    record = bench.lifecycle().cancel(run_id)
    assert (record.state, bench.leftovers()) == ("closed", 0)


@pytest.mark.parametrize("looks", [0, 1])
def test_a_refused_cancel_goes_on_if_another_command_has_cancelled(
    bench: Bench, looks: int
) -> None:
    """The other command may write down its cancellation only after this one was refused."""
    run_id = running(bench)
    other = bench.lifecycle()
    real = bench.cloud.get_execution
    seen: list[int] = []

    def refuse(job: str, execution: str) -> None:
        bench.cloud.get_execution = look  # type: ignore[method-assign]
        raise DEFINITE

    def look(job: str, execution: str) -> Any:
        if len(seen) == looks:
            other.ledger.update(run_id, "cancelling", cancel_sent=True)
        if len(seen) == looks + 2:
            bench.cloud.set_execution(job, state="cancelled", completed=1.0)
        seen.append(1)
        return real(job, execution)

    bench.cloud.cancel_execution = refuse  # type: ignore[method-assign]
    record = bench.lifecycle().cancel(run_id)
    assert (record.state, exit_code(record), bench.leftovers()) == ("closed", 12, 0)


@pytest.mark.parametrize("error", [DEFINITE, REFUSED, NO_LOGIN])
def test_a_refused_cancel_of_a_run_that_goes_on_is_an_error(
    bench: Bench, error: ProviderError
) -> None:
    run_id = running(bench)
    bench.cloud.fail("cancel_execution", error)
    began = bench.clock.now()
    with pytest.raises(type(error)) as caught:
        bench.lifecycle().cancel(run_id)
    assert caught.value is error
    assert bench.clock.now() - began < 10
    assert bench.cloud.count("cancel_execution") == 1
    assert bench.leftovers() > 0


def test_each_cancel_command_sends_once_more(bench: Bench) -> None:
    """The provider accepts every call, and the first ones have no effect."""
    run_id = running(bench)
    real = bench.cloud.cancel_execution
    calls: list[int] = []
    bench.cloud.cancel_execution = (  # type: ignore[method-assign]
        lambda job, execution: calls.append(1)
    )
    for number in (1, 2):
        with pytest.raises(Uncertain, match="past its time limit"):
            bench.lifecycle().cancel(run_id)
        assert len(calls) == number
    with pytest.raises(Uncertain, match="past its time limit"):
        bench.lifecycle().finish(run_id)  # `fetch` sends nothing
    assert len(calls) == 2
    bench.cloud.cancel_execution = real  # type: ignore[method-assign]
    assert exit_code(bench.lifecycle().cancel(run_id)) == 12


def test_a_conflict_after_an_accepted_cancel_is_not_repeated(bench: Bench) -> None:
    run_id = running(bench)
    bench.lifecycle().ledger.update(run_id, "cancelling", cancel_sent=True)
    bench.cloud.fail("cancel_execution", *[CONFLICT] * 100)
    with pytest.raises(Uncertain, match="past its time limit"):
        bench.lifecycle().cancel(run_id)
    assert bench.cloud.count("cancel_execution") == 1


def test_endless_conflicts_stop_at_the_watch_limit(bench: Bench) -> None:
    run_id = running(bench)
    bench.cloud.fail("cancel_execution", *[CONFLICT] * 10_000)
    for _ in range(2):  # the second command starts after the limit, and still tries
        sent, began = bench.cloud.count("cancel_execution"), bench.clock.now()
        with pytest.raises(Uncertain, match="past its time limit"):
            bench.lifecycle().cancel(run_id)
        assert bench.cloud.count("cancel_execution") > sent
        assert bench.clock.now() - began < 1200
    record = bench.lifecycle().ledger.get(run_id)
    assert not record.data.get("cancel_sent")
    assert compute_state(record) == "may_be_active"


def test_cancel_stops_a_held_run_that_still_computes(bench: Bench) -> None:
    run_id = running(bench)
    real, missing = bench.cloud.get_job, [None] * 5
    bench.cloud.get_job = (  # type: ignore[method-assign]
        lambda name: missing.pop() if missing else real(name)
    )
    held = bench.lifecycle().finish(run_id)
    assert (held.state, compute_state(held)) == ("held", "unknown")
    record = bench.lifecycle().cancel(run_id)
    assert bench.cloud.count("cancel_execution") == 1
    assert (record.state, exit_code(record)) == ("closed", 12)
    assert bench.leftovers() == 0


def test_cancel_stops_a_run_whose_cleanup_found_it_active(bench: Bench) -> None:
    lifecycle = bench.lifecycle()
    run_id = lifecycle.submit(bench.request(), bench.out()).run_id
    bench.cloud.fail("delete_job", REFUSED)
    lifecycle.finish(run_id)
    bench.cloud.mode = "manual"
    bench.cloud.set_execution(job_name(run_id), state="running")
    assert compute_state(lifecycle.reconcile(run_id)) == "may_be_active"
    record = lifecycle.cancel(run_id)
    assert bench.cloud.count("cancel_execution") == 1
    assert (record.state, compute_state(record)) == ("closed", "ended")
    assert exit_code(record) == 0, "the collected result is not changed by the late cancel"


def test_cancel_leaves_a_held_run_alone_once_its_compute_has_ended(bench: Bench) -> None:
    lifecycle = bench.lifecycle()
    run_id = lifecycle.submit(bench.request(), bench.out()).run_id
    bench.out().mkdir()
    held = lifecycle.finish(run_id)
    calls = len(bench.cloud.calls)
    assert lifecycle.cancel(run_id) == held
    assert len(bench.cloud.calls) == calls


@pytest.mark.parametrize("moment", ["upload", "create_job"])
def test_cancel_during_the_preparation_is_never_lost(bench: Bench, moment: str) -> None:
    """A second command, so a second process; here a thread with its own ledger."""
    bench.cloud.mode = "manual"
    run_id = make_run_id(bench.config, "k1")
    real = getattr(bench.cloud, moment)
    cancelled: list[Record] = []
    command = Thread(target=lambda: cancelled.append(bench.lifecycle().cancel(run_id)))

    def interrupted(*arguments: Any) -> None:
        if command.ident is None:
            command.start()
            while not bench.lifecycle().ledger.get(run_id).data.get("cancel_requested"):
                time.sleep(0.01)
        real(*arguments)

    setattr(bench.cloud, moment, interrupted)
    if moment == "upload":
        with pytest.raises(Cancelled) as caught:
            bench.lifecycle().submit(bench.request(), bench.out())
        assert caught.value.exit_code == 12
    else:  # too late to prevent the job, so it is cancelled
        bench.lifecycle().submit(bench.request(), bench.out())
    command.join(20)
    (record,) = cancelled
    assert exit_code(record) == 12
    assert record.state == ("voided" if moment == "upload" else "closed")
    assert (
        bench.cloud.count("create_job")
        == bench.cloud.count("cancel_execution")
        == (0 if moment == "upload" else 1)
    )
    assert bench.leftovers() == 0


def test_cancel_settles_a_run_whose_preparation_was_killed(bench: Bench) -> None:
    bench.cloud.fail("upload", None, Crash())  # type: ignore[arg-type]
    with pytest.raises(Crash):
        run(bench)
    record = bench.lifecycle().cancel(make_run_id(bench.config, "k1"))
    assert (record.state, exit_code(record), compute_state(record)) == (
        "voided", 12, "not_started",
    )  # fmt: skip
    assert bench.leftovers() == 0
    assert exit_code(run(bench)) == 0, "the key is free again"


def test_cancelled_preparation_that_leaves_files_is_a_cleanup_problem(bench: Bench) -> None:
    bench.cloud.fail("upload", None, None, Crash())  # type: ignore[arg-type]
    with pytest.raises(Crash):
        run(bench)
    run_id = make_run_id(bench.config, "k1")
    bench.cloud.fail("list_objects", *[UNCLEAR] * 2)
    record = bench.lifecycle().cancel(run_id)
    assert (record.state, exit_code(record), compute_state(record)) == ("voided", 30, "not_started")
    data = report(record)
    assert (data["workload"]["status"], data["cleanup"]["status"]) == ("cancelled", "failed")
    assert data["next_command"] == f"blueboxctl reconcile {run_id}"
    assert bench.leftovers() > 0
    settled = bench.lifecycle().reconcile(run_id)
    assert (settled.state, exit_code(settled), bench.leftovers()) == ("voided", 12, 0)
    assert report(settled)["next_command"] is None


def test_files_that_are_gone_by_themselves_end_the_cleanup_problem(bench: Bench) -> None:
    bench.cloud.fail("upload", None, Crash())  # type: ignore[arg-type]
    with pytest.raises(Crash):
        run(bench)
    run_id = make_run_id(bench.config, "k1")
    bench.cloud.fail("list_objects", *[UNCLEAR] * 2)
    bench.lifecycle().cancel(run_id)
    for path in (bench.cloud.root / "objects").rglob("*"):
        if path.is_file():  # the bucket's own rule
            path.unlink()
    record = bench.lifecycle().reconcile(run_id)
    assert (exit_code(record), record.data["cleanup"]["status"]) == (12, "verified")


def test_run_that_is_cancelled_and_leaves_files_says_so(bench: Bench) -> None:
    real = bench.cloud.upload

    def upload(name: str, data: bytes) -> None:
        real(name, data)
        bench.lifecycle().ledger.update(make_run_id(bench.config, "k1"), cancel_requested=True)
        bench.cloud.fail("list_objects", *[UNCLEAR] * 2)

    bench.cloud.upload = upload  # type: ignore[method-assign]
    with pytest.raises(CancelledWithLeftovers, match="blueboxctl reconcile") as caught:
        bench.lifecycle().submit(bench.request(), bench.out())
    assert caught.value.exit_code == 30


@pytest.mark.parametrize("state", ["prepared", "voided"])
def test_a_record_of_another_request_is_not_used(bench: Bench, state: str) -> None:
    """Between this command's reservation and its lock, the key went to another request."""
    first, other = bench.lifecycle(), bench.lifecycle()
    real = first.ledger.reserve

    def reserve(*args: Any, **options: Any) -> Any:
        result = real(*args, **options)
        other.cancel(args[0])
        smaller = args[4] | {"tasks": 1}
        limits: dict[str, Any] = {"max_active": 2, "max_day": Decimal(20)}
        other.ledger.reserve(args[0], "f" * 64, Decimal("0.01"), args[3], smaller, **limits)
        if state == "voided":
            other.cancel(args[0])
        return result

    first.ledger.reserve = reserve  # type: ignore[method-assign]
    with pytest.raises(InvalidInput, match="now belongs to a different request"):
        first.submit(bench.request(tasks=4), bench.out())
    record = other.ledger.get(make_run_id(bench.config, "k1"))
    assert (record.state, record.spec_hash) == (state, "f" * 64)
    assert bench.cloud.writes == 0


def test_only_the_preparation_is_hurried(bench: Bench) -> None:
    """Reads of a job that may exist, and its cleanup, keep their full patience."""
    hurried: dict[str, set[bool]] = {}
    real = bench.cloud._call

    def call(method: str, action: Any) -> Any:
        hurried.setdefault(method, set()).add(bench.cloud.hurried)
        return real(method, action)

    bench.cloud._call = call  # type: ignore[method-assign]
    lifecycle = bench.lifecycle()
    run_id = lifecycle.submit(bench.request(), bench.out()).run_id
    assert hurried == {
        "bucket_facts": {True}, "list_jobs": {True}, "upload": {True}, "create_job": {False},
    }  # fmt: skip
    hurried.clear()
    bench.cloud.fail("list_objects", *[UNCLEAR] * 4)
    assert exit_code(lifecycle.finish(run_id)) == 0
    assert set().union(*hurried.values()) == {False}


def test_cancel_after_success_keeps_the_success(bench: Bench) -> None:
    lifecycle = bench.lifecycle()
    record = lifecycle.submit(bench.request(), bench.out())
    assert exit_code(lifecycle.cancel(record.run_id)) == 0
    assert bench.cloud.count("cancel_execution") == 0


# --- cleanup ----------------------------------------------------------------------------


@pytest.mark.parametrize("method", ["delete_job", "delete_object"])
@pytest.mark.parametrize("error", [REFUSED, NO_LOGIN])
def test_cleanup_failure_is_reported_apart_and_recovers(
    bench: Bench, method: str, error: BlueBoxError
) -> None:
    bench.cloud.fail(method, error)
    record = run(bench)
    assert record.data["workload"]["status"] == "succeeded"
    assert (record.state, exit_code(record)) == ("cleanup_failed", 30)
    assert bench.leftovers() > 0
    again = bench.lifecycle().reconcile(record.run_id)
    assert exit_code(again) == 0
    assert bench.leftovers() == 0
    assert bench.lifecycle().reconcile(record.run_id).state == "closed"


def test_deletion_that_does_not_happen_is_not_verified(bench: Bench) -> None:
    bench.cloud.delete_job = lambda job: None  # type: ignore[method-assign]
    record = run(bench)
    assert exit_code(record) == 30
    assert record.data["cleanup"]["reason"] == "job_remains"


def test_cleanup_lists_what_it_deleted(bench: Bench) -> None:
    cleanup = report(run(bench))["cleanup"]
    assert cleanup["status"] == "verified"
    assert (cleanup["deleted"], cleanup["not_found"]) == (["job", "files"], [])
    assert cleanup["not_deleted"] == ["log entries (they expire with the project's retention)"]
    assert bench.leftovers() == 0


def test_a_job_already_gone_is_recorded_as_not_found_not_as_deleted(bench: Bench) -> None:
    bench.cloud.fail("delete_object", REFUSED)
    record = run(bench)
    assert record.state == "cleanup_failed"
    assert bench.cloud.count("delete_job") == 1, "the first cleanup deleted the job"
    cleanup = report(bench.lifecycle().reconcile(record.run_id))["cleanup"]
    assert cleanup["status"] == "verified"
    assert (cleanup["deleted"], cleanup["not_found"]) == (["files"], ["job"])
    assert bench.cloud.count("delete_job") == 1, "this command deleted no job"
    assert bench.leftovers() == 0


def test_files_already_gone_are_recorded_as_not_found_not_as_deleted(bench: Bench) -> None:
    bench.cloud.fail("delete_job", REFUSED)
    record = run(bench)
    assert record.state == "cleanup_failed"
    for path in list((bench.cloud.root / "objects").rglob("*")):
        if path.is_file():
            path.unlink()  # gone by the bucket's rule, say
    deletions = bench.cloud.count("delete_object")
    cleanup = report(bench.lifecycle().reconcile(record.run_id))["cleanup"]
    assert cleanup["status"] == "verified"
    assert (cleanup["deleted"], cleanup["not_found"]) == (["job"], ["files"])
    assert bench.cloud.count("delete_object") == deletions, "this command deleted no file"
    assert bench.leftovers() == 0


def test_cleanup_refuses_while_the_execution_is_active(bench: Bench) -> None:
    lifecycle = bench.lifecycle()
    record = lifecycle.submit(bench.request(), bench.out())
    bench.cloud.fail("delete_job", REFUSED)
    record = lifecycle.finish(record.run_id)
    bench.cloud.set_execution(job_name(record.run_id), state="running")
    record = lifecycle.reconcile(record.run_id)
    assert record.data["cleanup"]["reason"] == "still_active"
    assert compute_state(record) == "may_be_active"
    assert bench.leftovers() > 0


def test_relabelled_job_survives_cleanup(bench: Bench) -> None:
    lifecycle = bench.lifecycle()
    record = lifecycle.submit(bench.request(), bench.out())
    bench.cloud.fail("delete_job", REFUSED)
    lifecycle.finish(record.run_id)
    path = bench.cloud.root / "jobs" / f"{job_name(record.run_id)}.json"
    raw = json.loads(path.read_text())
    raw["labels"]["bluebox-install"] = "someone-else"
    path.write_text(json.dumps(raw))
    record = lifecycle.reconcile(record.run_id)
    assert (record.state, exit_code(record)) == ("cleanup_failed", 30)
    assert path.exists()


def test_neighbouring_files_survive(bench: Bench) -> None:
    run_id = make_run_id(bench.config, "k1")
    names = ("runs/r000000000000/in/spec.json", f"runs/{run_id}x/in/a", "other/file")
    for name in names:
        bench.cloud.put(name, b"keep")
    assert exit_code(run(bench)) == 0
    assert all((bench.cloud.root / "objects" / name).exists() for name in names)


# --- the same key on two machines, and a lost ledger ----------------------------------


def test_second_machine_with_the_same_key_neither_starts_nor_deletes(bench: Bench) -> None:
    bench.cloud.mode = "manual"
    first = bench.lifecycle()
    record = first.submit(bench.request(), bench.out())
    before = bench.leftovers()
    second = bench.lifecycle("second-machine")
    with pytest.raises(PolicyRefused, match="not in this ledger"):
        second.submit(bench.request(), bench.out("b"))
    assert bench.started() == 1
    assert bench.leftovers() == before
    assert second.ledger.get(record.run_id).state == "voided"


def test_lost_ledger_is_reported_and_deleted_only_by_name(bench: Bench) -> None:
    lifecycle = bench.lifecycle()
    record = lifecycle.submit(bench.request(), bench.out())
    fresh = bench.lifecycle("fresh")
    found = fresh.survey()["leftovers"]
    assert found == [
        {"run_id": record.run_id, "ledger_state": None, "job_exists": True, "files_exist": True}
    ]
    assert bench.leftovers() > 0
    with pytest.raises(RunNotFound):
        fresh.reconcile(record.run_id)
    with pytest.raises(InvalidInput):
        lifecycle.remove_unlisted(record.run_id)
    with pytest.raises(RunNotFound):
        fresh.remove_unlisted("r999999999999")
    fresh.remove_unlisted(record.run_id)
    assert bench.leftovers() == 0
    assert fresh.survey()["leftovers"] == []


def test_unlisted_run_is_not_deleted_while_active_or_foreign(bench: Bench) -> None:
    bench.cloud.mode = "manual"
    record = bench.lifecycle().submit(bench.request(), bench.out())
    fresh = bench.lifecycle("fresh")
    with pytest.raises(Uncertain, match="still be active"):
        fresh.remove_unlisted(record.run_id)
    bench.cloud.put("runs/r111111111111/data", b"not ours")
    with pytest.raises(PolicyRefused, match="do not name this run"):
        fresh.remove_unlisted("r111111111111")
    path = bench.cloud.root / "jobs" / f"{job_name('r222222222222')}.json"
    path.write_text(json.dumps({"name": job_name("r222222222222"), "labels": {}}))
    with pytest.raises(PolicyRefused, match="not created by this tool"):
        fresh.remove_unlisted("r222222222222")
    assert path.exists()


def test_prepared_run_is_discarded_by_reconcile(bench: Bench) -> None:
    def crash() -> None:
        raise Crash

    real = bench.cloud.bucket_facts
    bench.cloud.bucket_facts = crash  # type: ignore[method-assign, assignment]
    with pytest.raises(Crash):
        run(bench)
    bench.cloud.bucket_facts = real  # type: ignore[method-assign]
    record = bench.lifecycle().reconcile(make_run_id(bench.config, "k1"))
    assert (record.state, record.reserved_usd) == ("voided", 0)


def test_observed_usage_has_the_one_minute_minimum(bench: Bench) -> None:
    record = run(bench, tasks=2)
    assert record.data["observed"]["approx_billable_task_seconds"] == 120


def test_policy_can_be_tightened(bench: Bench) -> None:
    bench.config = replace(bench.config, policy=replace(bench.config.policy, max_active_runs=1))
    bench.cloud.mode = "manual"
    bench.lifecycle().submit(bench.request("a"), bench.out("a"))
    with pytest.raises(PolicyRefused, match="limit is 1"):
        bench.lifecycle().submit(bench.request("b"), bench.out("b"))


# --- clocks across processes --------------------------------------------------------------


class ProcessClock:
    """One process's view: shared wall time, and a monotonic timer with its own origin.

    On some systems (seen on macOS) the monotonic clock restarts near zero in each new
    process, so a monotonic reading from one process means nothing in another.
    """

    def __init__(self, bench: Bench, origin: float) -> None:
        self.wall, self.origin, self.start = bench.clock, origin, bench.clock.now()

    def now(self) -> float:
        return self.wall.now()

    def monotonic(self) -> float:
        return self.origin + (self.wall.now() - self.start)

    def sleep(self, seconds: float) -> None:
        self.wall.sleep(seconds)


def _numbers(value: Any) -> list[float]:
    if isinstance(value, dict):
        return [n for item in value.values() for n in _numbers(item)]
    if isinstance(value, list):
        return [n for item in value for n in _numbers(item)]
    if isinstance(value, int | float) and not isinstance(value, bool):
        return [float(value)]
    return []


def test_durations_never_mix_monotonic_readings_from_two_processes(bench: Bench) -> None:
    """Regression: a run submitted by one process and collected by another."""
    first = Lifecycle(
        bench.config, Ledger(bench.folder / "state"), bench.table, bench.cloud,
        ProcessClock(bench, origin=1_000_000.0),
    )  # fmt: skip
    record = first.submit(bench.request(), bench.out())
    second = Lifecycle(
        bench.config, Ledger(bench.folder / "state"), bench.table, bench.cloud,
        ProcessClock(bench, origin=0.0),
    )  # fmt: skip
    record = second.finish(record.run_id)
    assert exit_code(record) == 0
    timings = record.data["timings"]
    assert set(timings) == {"submit_ms", "transfer_ms", "cleanup_ms"}
    assert all(0 <= value < 3_600_000 for value in timings.values()), timings
    # No monotonic reading of the first process was stored for a later process to use.
    assert not [n for n in _numbers(record.data) if 999_000 <= n <= 1_100_000]


@pytest.mark.parametrize(
    ("state", "observed", "expected"),
    [
        ("prepared", None, "not_started"),
        ("voided", None, "not_started"),
        ("submitting", None, "unknown"),
        ("submit_unknown", None, "unknown"),
        ("pending", None, "may_be_active"),
        ("running", {"provider_state": "running"}, "may_be_active"),
        ("cancelling", {"provider_state": "pending"}, "may_be_active"),
        ("pending", {"provider_state": "succeeded"}, "ended"),
        ("running", {"provider_state": "failed"}, "ended"),
        ("cancelling", {"provider_state": "cancelled"}, "ended"),
        ("held", None, "ended"),
        ("collected", None, "ended"),
        ("cleanup_failed", None, "ended"),
        ("closed", None, "ended"),
    ],
)
def test_compute_state_says_when_compute_may_still_run(
    state: str, observed: dict[str, Any] | None, expected: str
) -> None:
    record = Record("r1", "h", state, 0.0, Decimal(0), {"observed": observed})
    assert compute_state(record) == report(record)["compute_state"] == expected
