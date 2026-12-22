"""What comes back after a run was finished, and what another machine left behind."""

from __future__ import annotations

import json
from decimal import Decimal
from typing import Any

import pytest
from conftest import Bench

from blueboxctl.errors import PolicyRefused, ProviderAmbiguous, ProviderError, Uncertain
from blueboxctl.ledger import Record
from blueboxctl.lifecycle import SPEC_FILE, compute_state, exit_code, make_run_id
from blueboxctl.provider import execution_name, job_name, run_prefix

UNCLEAR = ProviderAmbiguous("provider_unclear", "DeadlineExceeded")
REFUSED = ProviderError("provider_rejected", "PermissionDenied")


def lost_submission(bench: Bench) -> str:
    """The create call was applied, but neither its reply nor the job was seen in time."""
    bench.cloud.fail("create_job", UNCLEAR, after=True)
    bench.cloud.get_job = lambda name: None  # type: ignore[method-assign]
    with pytest.raises(Uncertain):
        bench.lifecycle().submit(bench.request(), bench.out())
    bench.clock.time += 1000
    return make_run_id(bench.config, "k1")


def visible_again(bench: Bench) -> None:
    del bench.cloud.get_job  # type: ignore[attr-defined]


def closed_then_late(bench: Bench, state: str) -> str:
    bench.cloud.mode = "manual"
    run_id = lost_submission(bench)
    record = bench.lifecycle().reconcile(run_id)
    assert (record.state, record.data["cleanup"]["status"]) == ("closed", "verified")
    visible_again(bench)
    bench.cloud.set_execution(job_name(run_id), state=state)
    return run_id


# --- a finished run -----------------------------------------------------------------------


def test_a_late_job_of_a_closed_run_is_settled_by_reconcile(bench: Bench) -> None:
    run_id = closed_then_late(bench, "failed")
    record = bench.lifecycle().reconcile(run_id)
    assert (record.state, exit_code(record)) == ("closed", 10)
    assert record.data["cleanup"]["status"] == "verified"
    assert compute_state(record) == "ended"
    assert bench.leftovers() == 0
    assert bench.lifecycle().survey()["leftovers"] == []


def test_a_late_active_job_is_cancelled_by_cancel(bench: Bench) -> None:
    run_id = closed_then_late(bench, "running")
    record = bench.lifecycle().cancel(run_id)
    assert bench.cloud.count("cancel_execution") == 1
    assert (record.state, exit_code(record), bench.leftovers()) == ("closed", 12, 0)


def test_a_late_active_job_is_never_called_verified(bench: Bench) -> None:
    run_id = closed_then_late(bench, "running")
    with pytest.raises(Uncertain, match="past its time limit"):
        bench.lifecycle().reconcile(run_id)
    record = bench.lifecycle().ledger.get(run_id)
    assert (record.state, compute_state(record)) == ("running", "may_be_active")
    assert "cleanup" not in record.data
    assert bench.leftovers() > 0


def test_leftovers_of_a_collected_run_are_removed_again(bench: Bench) -> None:
    lifecycle = bench.lifecycle()
    run_id = lifecycle.submit(bench.request(), bench.out()).run_id
    cloud = bench.cloud
    saved = {
        path: path.read_bytes()
        for folder in ("jobs", "executions", "objects")
        for path in (cloud.root / folder).rglob("*")
        if path.is_file() and ".box-" not in str(path)
    }
    assert exit_code(lifecycle.finish(run_id)) == 0
    for path, data in saved.items():
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)
    cloud.fail("delete_job", REFUSED)
    failed = lifecycle.reconcile(run_id)
    assert (failed.state, exit_code(failed)) == ("cleanup_failed", 30)
    again = lifecycle.reconcile(run_id)
    assert (again.state, exit_code(again)) == ("closed", 0), "the collected result is kept"
    assert bench.leftovers() == 0


def test_a_finished_run_with_nothing_left_is_unchanged(bench: Bench) -> None:
    lifecycle = bench.lifecycle()
    done = lifecycle.finish(lifecycle.submit(bench.request(), bench.out()).run_id)
    writes = bench.cloud.writes
    assert lifecycle.reconcile(done.run_id) == done
    assert bench.cloud.writes == writes


@pytest.mark.parametrize("what", ["job", "files"])
def test_leftovers_of_another_ledger_are_not_touched(bench: Bench, what: str) -> None:
    lifecycle = bench.lifecycle()
    done = lifecycle.finish(lifecycle.submit(bench.request(), bench.out()).run_id)
    other = bench.lifecycle("other")
    other.submit(bench.request(), bench.folder / "o2")
    if what == "files":
        bench.cloud.delete_job(bench.cloud.get_job(job_name(done.run_id)))
    left = bench.leftovers()
    with pytest.raises(Uncertain) as caught:
        lifecycle.reconcile(done.run_id)
    assert caught.value.code == f"foreign_{what}"
    assert bench.leftovers() == left
    assert lifecycle.ledger.get(done.run_id) == done


def test_a_job_that_a_refused_create_call_left_behind_is_settled(bench: Bench) -> None:
    bench.cloud.mode = "manual"
    bench.cloud.fail("create_job", REFUSED, after=True)
    with pytest.raises(ProviderError):
        bench.lifecycle().submit(bench.request(), bench.out())
    run_id = make_run_id(bench.config, "k1")
    voided = bench.lifecycle().ledger.get(run_id)
    assert (voided.state, voided.reserved_usd) == ("voided", Decimal(0))
    bench.cloud.set_execution(job_name(run_id), state="failed")
    record = bench.lifecycle().reconcile(run_id)
    assert (record.state, bench.leftovers()) == ("closed", 0)
    assert str(record.reserved_usd) == record.data["estimate"]["total_usd"], "it may have billed"


def test_uploads_that_a_voided_run_left_behind_are_deleted(bench: Bench) -> None:
    bench.cloud.fail("upload", None, *[UNCLEAR] * 5)
    bench.cloud.fail("list_objects", *[UNCLEAR] * 5)
    with pytest.raises(ProviderError):
        bench.lifecycle().submit(bench.request(), bench.out())
    run_id = make_run_id(bench.config, "k1")
    bench.cloud.faults.clear()
    assert bench.leftovers() > 0
    record = bench.lifecycle().reconcile(run_id)
    assert (record.state, bench.leftovers()) == ("voided", 0)
    assert record.data["cleanup"]["status"] == "verified"
    assert (record.data["cleanup"]["deleted"], record.data["cleanup"]["not_found"]) == (
        ["files"], [],
    )  # fmt: skip
    lifecycle = bench.lifecycle()
    again = lifecycle.finish(lifecycle.submit(bench.request(), bench.out()).run_id)
    assert exit_code(again) == 0, "the key is still free"


def test_uploads_of_a_voided_run_already_gone_are_not_recorded_as_deleted(bench: Bench) -> None:
    bench.cloud.fail("upload", None, *[UNCLEAR] * 5)
    bench.cloud.fail("list_objects", *[UNCLEAR] * 5)
    with pytest.raises(ProviderError):
        bench.lifecycle().submit(bench.request(), bench.out())
    run_id = make_run_id(bench.config, "k1")
    bench.cloud.faults.clear()
    for path in list((bench.cloud.root / "objects").rglob("*")):
        if path.is_file():
            path.unlink()  # gone by the bucket's rule, say
    assert bench.leftovers() == 0
    deletions = bench.cloud.count("delete_object")
    record = bench.lifecycle().reconcile(run_id)
    assert record.state == "voided"
    cleanup = record.data["cleanup"]
    assert cleanup["status"] == "verified"
    assert (cleanup["deleted"], cleanup["not_found"]) == ([], ["files"])
    assert bench.cloud.count("delete_object") == deletions


def test_a_lost_submission_closed_without_its_job_records_the_job_as_not_found(
    bench: Bench,
) -> None:
    bench.cloud.mode = "manual"
    run_id = lost_submission(bench)
    record = bench.lifecycle().reconcile(run_id)
    cleanup = record.data["cleanup"]
    assert (record.state, cleanup["status"]) == ("closed", "verified")
    assert (cleanup["deleted"], cleanup["not_found"]) == (["files"], ["job"])
    assert bench.cloud.count("delete_job") == 0


def test_a_job_that_appears_while_its_submission_expires_is_collected(bench: Bench) -> None:
    run_id = lost_submission(bench)
    lifecycle = bench.lifecycle()
    settle = lifecycle._settle_submission

    def then_appears(record: Record) -> Record:
        try:
            return settle(record)
        finally:
            visible_again(bench)

    lifecycle._settle_submission = then_appears  # type: ignore[method-assign]
    record = lifecycle.reconcile(run_id)
    assert (record.state, exit_code(record)) == ("closed", 0)
    assert (bench.out() / "task-0/index.txt").exists()


# --- a run of another machine ----------------------------------------------------------------


def test_files_of_a_run_that_may_still_start_are_not_deleted(bench: Bench) -> None:
    other = bench.lifecycle("laptop-2")
    run_id = make_run_id(bench.config, "k1")
    real = bench.cloud.create_job

    def create_job(spec: Any) -> None:
        with pytest.raises(Uncertain, match="may be submitting"):
            bench.lifecycle().remove_unlisted(run_id)
        real(spec)

    bench.cloud.create_job = create_job  # type: ignore[method-assign]
    record = other.finish(other.submit(bench.request(), bench.out()).run_id)
    assert exit_code(record) == 0


@pytest.mark.parametrize("until", [None, "0", float("nan"), "keep"])
def test_unlisted_files_are_deleted_only_after_a_known_start_window(
    bench: Bench, until: Any
) -> None:
    run_id = bench.lifecycle("lost").submit(bench.request(), bench.out()).run_id
    bench.cloud.delete_job(bench.cloud.get_job(job_name(run_id)))
    bench.clock.time += 1000
    if until != "keep":
        path = bench.cloud.root / "objects" / run_prefix(run_id) / SPEC_FILE
        path.write_text(json.dumps(json.loads(path.read_text()) | {"not_after_unix": until}))
        with pytest.raises(Uncertain):
            bench.lifecycle().remove_unlisted(run_id)
        assert bench.leftovers() > 0
    else:
        bench.lifecycle().remove_unlisted(run_id)
        assert bench.leftovers() == 0


@pytest.mark.parametrize("wrong", [1, 4])
def test_delete_unlisted_does_not_trust_a_single_not_found(bench: Bench, wrong: int) -> None:
    bench.cloud.mode = "manual"
    run_id = bench.lifecycle("lost").submit(bench.request(), bench.out()).run_id
    bench.cloud.set_execution(job_name(run_id), state="running")
    bench.clock.time += 1000
    left, real, missing = bench.leftovers(), bench.cloud.get_job, [None] * wrong
    bench.cloud.get_job = (  # type: ignore[method-assign]
        lambda name: missing.pop() if missing else real(name)
    )
    with pytest.raises(Uncertain, match="nothing was deleted"):
        bench.lifecycle().remove_unlisted(run_id)
    assert bench.leftovers() == left


def test_a_job_that_never_launched_does_not_block_other_runs(bench: Bench) -> None:
    bench.cloud.mode = "manual"
    bench.policy(max_active_runs=1)
    run_id = bench.lifecycle("lost").submit(bench.request("old"), bench.out("old-out")).run_id
    (bench.cloud.root / "executions" / f"{execution_name(run_id)}.json").unlink()
    fresh = bench.lifecycle()
    with pytest.raises(PolicyRefused, match="project already has 1"):
        fresh.submit(bench.request(), bench.out())
    with pytest.raises(Uncertain, match="may still be active"):
        fresh.remove_unlisted(run_id)
    path = bench.cloud.root / "jobs" / f"{job_name(run_id)}.json"
    path.write_text(json.dumps(json.loads(path.read_text()) | {"launch_error": "no image"}))
    bench.cloud.mode = "inline"
    assert exit_code(fresh.finish(fresh.submit(bench.request(), bench.out()).run_id)) == 0
    fresh.remove_unlisted(run_id)
    assert bench.leftovers() == 0
