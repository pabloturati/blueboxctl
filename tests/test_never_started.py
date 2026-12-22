"""A run whose execution the provider never starts, and says it cannot start.

As seen once live: a job whose secret the worker could not read was created, and its
execution stayed pending with no start, no task and a failed start in its message, for longer
than 20 minutes. A cancellation was refused (FailedPrecondition). The simulator plays that
state for a secret marked with ``deny_secret``; the Google adapter is checked apart, with
stand-in clients. Nothing here is evidence of what the provider does.
"""

from __future__ import annotations

import json
import re
from datetime import UTC, datetime
from threading import Thread
from typing import Any
from unittest.mock import MagicMock

import pytest
from conftest import Bench
from google.api_core import exceptions as api
from google.auth.credentials import AnonymousCredentials
from google.cloud import run_v2
from test_cli import Terminal
from test_gcp import provider
from test_secrets import SECRETS, config_text

from blueboxctl.config import parse_config
from blueboxctl.errors import (
    PolicyRefused,
    ProviderError,
    StartRefused,
    StateRefused,
    Uncertain,
)
from blueboxctl.gcp import start_failed, translated, view_execution
from blueboxctl.ledger import SLOT_STATES, Ledger, Record
from blueboxctl.lifecycle import (
    MAX_PROVIDER_MESSAGE,
    START_REFUSED_WAIT_S,
    Lifecycle,
    compute_state,
    exit_code,
    next_command,
    report,
)
from blueboxctl.provider import execution_name, job_name, labels, run_prefix

REFUSED_CANCEL = StateRefused("provider_rejected", "FailedPrecondition")


def unstartable(bench: Bench, key: str = "k1") -> str:
    """A submitted run that asks for a secret the worker may not read."""
    bench.config = parse_config(SECRETS)
    bench.cloud.deny_secret("api-token", "3")
    return bench.lifecycle().submit(bench.request(key, secrets=["api"]), bench.out(key)).run_id


def ledger_of(bench: Bench) -> Ledger:
    return bench.lifecycle().ledger


def active(bench: Bench) -> int:
    return sum(record.state in SLOT_STATES for record in ledger_of(bench).all())


def after_the_start_window(bench: Bench, run_id: str) -> None:
    bench.clock.time = ledger_of(bench).get(run_id).data["not_after_unix"] + 1


def record_of(bench: Bench, run_id: str) -> Record:
    return ledger_of(bench).get(run_id)


# --- the simulated provider ---------------------------------------------------------------


def test_the_simulator_never_starts_a_job_whose_secret_the_worker_cannot_read(
    bench: Bench,
) -> None:
    run_id = unstartable(bench)
    view = bench.cloud.get_execution(job_name(run_id), execution_name(run_id))
    assert view is not None
    assert (view.state, view.started_unix, view.tasks, view.start_failed) == (
        "pending", None, (), True,
    )  # fmt: skip
    assert "Permission denied on secret api-token version 3" in view.message
    with pytest.raises(StateRefused):
        bench.cloud.cancel_execution(job_name(run_id), execution_name(run_id))
    folder = bench.cloud.root / "objects" / run_prefix(run_id)
    assert not (folder / "out/task-0/started").exists(), "no runner ever started"
    assert bench.cloud.get_job(job_name(run_id)) is not None


def test_a_missing_value_still_reaches_the_runner(bench: Bench) -> None:
    """Only a denied secret stops the start; a value that is not there is the runner's."""
    bench.config = parse_config(SECRETS)
    lifecycle = bench.lifecycle()
    record = lifecycle.finish(
        lifecycle.submit(bench.request(secrets=["other"]), bench.out()).run_id
    )
    assert record.data["workload"]["category"] == "refused"


# --- run, fetch and reconcile: a clear answer, and nothing deleted ---------------------------


def test_the_watch_stops_with_a_clear_reason_after_a_bounded_wait(bench: Bench) -> None:
    run_id = unstartable(bench)
    before = record_of(bench, run_id)
    began = bench.clock.now()
    with pytest.raises(StartRefused) as caught:
        bench.lifecycle().finish(run_id)
    waited = bench.clock.now() - began
    assert START_REFUSED_WAIT_S <= waited < START_REFUSED_WAIT_S + 10
    error = caught.value
    assert (error.code, error.exit_code, error.cancel_refused) == ("start_refused", 20, False)
    assert "has not started, and the provider reports that it failed to start" in error.message
    assert "Permission denied on secret api-token" in error.message
    assert "The script has not run" in error.message
    assert re.search(
        r"After \S+Z, when its start window has closed, `blueboxctl cancel", error.message
    )
    record = record_of(bench, run_id)
    assert record.state == "pending"
    assert (compute_state(record), exit_code(record)) == ("may_be_active", 20)
    assert next_command(record) == f"blueboxctl cancel {run_id}"
    assert record.reserved_usd == before.reserved_usd
    assert record.data["observed"]["provider_state"] == "pending"
    assert "Permission denied" in record.data["observed"]["provider_message"]
    assert bench.cloud.count("cancel_execution") == bench.cloud.count("delete_job") == 0
    assert bench.leftovers() > 0
    assert active(bench) == 1


def test_a_later_command_counts_from_the_first_sighting(bench: Bench) -> None:
    run_id = unstartable(bench)
    with pytest.raises(StartRefused):
        bench.lifecycle().finish(run_id)
    began = bench.clock.now()
    with pytest.raises(StartRefused):
        bench.lifecycle().finish(run_id)  # `fetch` later: no second full wait
    assert bench.clock.now() - began < 10


def test_reconcile_points_to_cancel_and_discarding_still_refuses(bench: Bench) -> None:
    run_id = unstartable(bench)
    with pytest.raises(StartRefused):
        bench.lifecycle().reconcile(run_id)
    after_the_start_window(bench, run_id)
    with pytest.raises(Uncertain) as caught:
        bench.lifecycle().reconcile(run_id, discard=True)
    assert caught.value.code == "still_active", "not seen to end: nothing is deleted"
    assert f"`blueboxctl cancel {run_id}` settles such a run" in caught.value.message
    assert bench.cloud.count("delete_job") == bench.cloud.count("delete_object") == 0
    assert record_of(bench, run_id).state == "pending"


def test_after_a_refused_cancel_every_command_says_why_at_once(bench: Bench) -> None:
    """Live, `reconcile` then failed with a bare FailedPrecondition."""
    run_id = unstartable(bench)
    with pytest.raises(StartRefused):
        bench.lifecycle().cancel(run_id)
    for command in ("finish", "reconcile"):
        began = bench.clock.now()
        with pytest.raises(StartRefused) as caught:
            getattr(bench.lifecycle(), command)(run_id)
        assert caught.value.cancel_refused
        assert "refused to cancel it because of its state (FailedPrecondition)" in (
            caught.value.message
        )
        assert bench.clock.now() - began < 10
    assert bench.cloud.count("delete_job") == 0


# --- cancel: the supported way to settle it ------------------------------------------------


def test_cancel_deletes_nothing_while_the_start_window_is_open(bench: Bench) -> None:
    run_id = unstartable(bench)
    with pytest.raises(StartRefused) as caught:
        bench.lifecycle().cancel(run_id)
    assert caught.value.cancel_refused
    until = datetime.fromtimestamp(record_of(bench, run_id).data["not_after_unix"], UTC)
    assert f"After {until.isoformat(timespec='seconds').replace('+00:00', 'Z')}" in (
        caught.value.message
    )
    assert bench.cloud.count("delete_job") == bench.cloud.count("delete_object") == 0
    record = record_of(bench, run_id)
    assert (record.state, compute_state(record)) == ("pending", "may_be_active")
    assert active(bench) == 1


def test_cancel_settles_it_once_the_start_window_has_closed(bench: Bench) -> None:
    run_id = unstartable(bench)
    reserved = record_of(bench, run_id).reserved_usd
    after_the_start_window(bench, run_id)
    record = bench.lifecycle().cancel(run_id)
    assert (record.state, exit_code(record), compute_state(record)) == ("closed", 10, "not_started")
    assert record.data["workload"] == {
        "status": "failed",
        "category": "start_refused",
        "exit_code": None,
        "tasks_expected": 1,
        "tasks_with_valid_result": 0,
        "tasks": [],
    }
    assert record.data["outputs"] == {
        "verified": False, "files": 0, "directory": None, "problems": [],
    }  # fmt: skip
    assert record.data["cleanup"]["status"] == "verified"
    assert record.data["cleanup"]["deleted"] == ["job", "files"]
    assert record.data["cleanup"]["not_found"] == []
    assert "start_refused" in record.data["warnings"]
    assert record.reserved_usd == reserved, "the bill is unknown: the reservation stays"
    data = report(record)
    assert (data["billed_cost_usd"], data["next_command"]) == (None, None)
    assert bench.leftovers() == 0
    assert bench.cloud.count("delete_job") == 1
    assert active(bench) == 0
    assert not bench.out().exists(), "no output folder for a run that never ran"


def test_a_settlement_interrupted_after_the_job_was_deleted_records_it_as_not_found(
    bench: Bench,
) -> None:
    run_id = unstartable(bench)
    after_the_start_window(bench, run_id)
    bench.cloud.fail("delete_object", ProviderError("provider_rejected", "PermissionDenied"))
    record = bench.lifecycle().cancel(run_id)
    assert record.state == "cleanup_failed"
    assert record.data["workload"]["category"] == "start_refused"
    assert bench.cloud.count("delete_job") == 1
    record = bench.lifecycle().reconcile(run_id)
    cleanup = record.data["cleanup"]
    assert (record.state, cleanup["status"]) == ("closed", "verified")
    assert (cleanup["deleted"], cleanup["not_found"]) == (["files"], ["job"])
    assert bench.cloud.count("delete_job") == 1, "the job was deleted by the earlier command"
    assert bench.leftovers() == 0


def test_settling_again_changes_nothing(bench: Bench) -> None:
    run_id = unstartable(bench)
    after_the_start_window(bench, run_id)
    first = bench.lifecycle().cancel(run_id)
    ledger = ledger_of(bench)
    day = ledger.reserved_today(bench.clock.now())
    writes = bench.cloud.writes
    for again in (
        lambda: bench.lifecycle().cancel(run_id),
        lambda: bench.lifecycle().finish(run_id),
        lambda: bench.lifecycle().reconcile(run_id),
        lambda: bench.lifecycle().reconcile(run_id, discard=True),
    ):
        assert again() == first
    assert bench.cloud.writes == writes, "nothing more is sent"
    assert ledger_of(bench).reserved_today(bench.clock.now()) == day
    assert active(bench) == 0


def test_a_cancel_refused_for_its_state_alone_is_enough(bench: Bench) -> None:
    """If the failed start is not in the provider's status, the refused cancel still says it."""
    bench.cloud.mode = "manual"
    run_id = bench.lifecycle().submit(bench.request(), bench.out()).run_id  # plainly pending
    bench.cloud.fail("cancel_execution", *[REFUSED_CANCEL] * 10)
    after_the_start_window(bench, run_id)
    record = bench.lifecycle().cancel(run_id)
    assert (record.state, record.data["workload"]["category"]) == ("closed", "start_refused")
    assert bench.leftovers() == 0


def test_an_earlier_cancel_can_be_settled_by_the_next(bench: Bench) -> None:
    run_id = unstartable(bench)
    with pytest.raises(StartRefused):
        bench.lifecycle().cancel(run_id)
    after_the_start_window(bench, run_id)
    assert bench.lifecycle().cancel(run_id).state == "closed"


# --- what is still protected ------------------------------------------------------------------


def test_a_started_execution_is_never_deleted_this_way(bench: Bench) -> None:
    bench.cloud.mode = "manual"
    run_id = bench.lifecycle().submit(bench.request(), bench.out()).run_id
    bench.cloud.set_execution(job_name(run_id), state="running", started=bench.clock.now())
    bench.cloud.fail("cancel_execution", REFUSED_CANCEL)
    after_the_start_window(bench, run_id)
    with pytest.raises(StateRefused):
        bench.lifecycle().cancel(run_id)
    assert bench.cloud.count("delete_job") == 0
    assert record_of(bench, run_id).state == "running"


def test_a_failed_start_that_started_after_all_is_followed_as_usual(bench: Bench) -> None:
    run_id = unstartable(bench)
    bench.cloud.mode = "manual"
    bench.cloud.set_execution(job_name(run_id), state="running", started=bench.clock.now())
    view = bench.cloud.get_execution(job_name(run_id), execution_name(run_id))
    assert view is not None
    assert not view.start_failed
    record = bench.lifecycle().cancel(run_id)
    assert (record.state, exit_code(record)) == ("closed", 12)
    assert record.data["workload"]["category"] == "cancelled"


@pytest.mark.parametrize("refusal", [ProviderError("provider_rejected", "PermissionDenied")])
def test_another_refusal_of_a_pending_run_deletes_nothing(
    bench: Bench, refusal: ProviderError
) -> None:
    bench.cloud.mode = "manual"
    run_id = bench.lifecycle().submit(bench.request(), bench.out()).run_id
    bench.cloud.fail("cancel_execution", refusal)
    after_the_start_window(bench, run_id)
    with pytest.raises(ProviderError) as caught:
        bench.lifecycle().cancel(run_id)
    assert caught.value is refusal
    assert bench.cloud.count("delete_job") == 0


def test_a_mark_left_by_a_runner_stops_the_settlement(bench: Bench) -> None:
    run_id = unstartable(bench)
    bench.cloud.put(f"{run_prefix(run_id)}out/task-0/started", b"{}")
    after_the_start_window(bench, run_id)
    with pytest.raises(Uncertain) as caught:
        bench.lifecycle().cancel(run_id)
    assert caught.value.code == "runner_started"
    assert "task-0/started" in caught.value.message
    assert bench.cloud.count("delete_job") == bench.cloud.count("delete_object") == 0
    assert record_of(bench, run_id).state == "pending"


def test_a_start_just_before_the_deletion_stops_it(bench: Bench) -> None:
    run_id = unstartable(bench)
    after_the_start_window(bench, run_id)
    lifecycle = bench.lifecycle()
    look = lifecycle._owned_files

    def starts_meanwhile(record: Record) -> Any:
        bench.cloud.set_execution(job_name(run_id), state="running", started=bench.clock.now())
        return look(record)

    lifecycle._owned_files = starts_meanwhile  # type: ignore[method-assign]
    with pytest.raises(Uncertain) as caught:
        lifecycle.cancel(run_id)
    assert caught.value.code == "start_changed"
    assert bench.cloud.count("delete_job") == 0
    record = record_of(bench, run_id)
    assert (record.state, compute_state(record)) == ("pending", "may_be_active")
    assert "workload" not in record.data
    assert active(bench) == 1
    bench.cloud.mode = "manual"  # the next cancel is an ordinary one, and is accepted
    assert exit_code(bench.lifecycle().cancel(run_id)) == 12


def test_a_job_that_cannot_be_seen_gone_keeps_the_slot(bench: Bench) -> None:
    run_id = unstartable(bench)
    after_the_start_window(bench, run_id)
    real = bench.cloud.delete_job
    bench.cloud.delete_job = lambda job: None  # type: ignore[method-assign]
    with pytest.raises(ProviderError) as caught:
        bench.lifecycle().cancel(run_id)
    assert caught.value.code == "job_remains"
    record = record_of(bench, run_id)
    assert record.state == "pending"
    assert "workload" not in record.data
    assert active(bench) == 1
    bench.cloud.delete_job = real  # type: ignore[method-assign]
    assert bench.lifecycle().cancel(run_id).state == "closed"


# --- the slot and the reservation, with other commands at the same time ------------------------


def test_the_slot_is_freed_once_the_job_is_gone_and_not_before(bench: Bench) -> None:
    run_id = unstartable(bench)
    bench.policy(max_active_runs=1)
    first = record_of(bench, run_id).reserved_usd
    with pytest.raises(PolicyRefused, match="active"):
        bench.lifecycle().submit(bench.request("k2"), bench.out("k2"))
    after_the_start_window(bench, run_id)
    tried: list[str] = []
    real = bench.cloud.delete_job

    def submit_meanwhile(job: Any) -> None:
        try:
            bench.lifecycle().submit(bench.request("k3"), bench.out("k3"))
        except PolicyRefused as error:
            tried.append(error.code)
        real(job)

    bench.cloud.delete_job = submit_meanwhile  # type: ignore[method-assign]
    assert bench.lifecycle().cancel(run_id).state == "closed"
    assert tried == ["too_many_active"], "the slot is still held while the job is deleted"
    bench.cloud.delete_job = real  # type: ignore[method-assign]
    second = bench.lifecycle().submit(bench.request("k4"), bench.out("k4"))
    assert ledger_of(bench).reserved_today(bench.clock.now()) == first + second.reserved_usd
    assert [r.run_id for r in ledger_of(bench).all() if r.state in SLOT_STATES] == [second.run_id]


def test_two_cancels_at_once_settle_it_once(bench: Bench) -> None:
    run_id = unstartable(bench)
    after_the_start_window(bench, run_id)
    results: list[str] = []
    errors: list[BaseException] = []

    def cancel() -> None:
        try:
            results.append(bench.lifecycle().cancel(run_id).state)
        except BaseException as error:  # reported below
            errors.append(error)

    threads = [Thread(target=cancel) for _ in range(2)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=60)
    assert errors == []
    # The second may return while the first is still cleaning up, as for any run whose
    # compute is known not to run: `cancel` then has nothing to stop.
    assert "closed" in results
    assert set(results) <= {"closed", "cleaning"}
    assert record_of(bench, run_id).state == "closed"
    assert bench.cloud.count("delete_job") == 1
    reserved = record_of(bench, run_id).reserved_usd
    assert ledger_of(bench).reserved_today(bench.clock.now()) == reserved
    assert active(bench) == 0


def test_a_job_deleted_by_another_command_meanwhile_is_not_a_refusal(bench: Bench) -> None:
    """The other command deleted the job and has not yet closed the run."""
    run_id = unstartable(bench)
    after_the_start_window(bench, run_id)
    real = bench.cloud.delete_job

    def gone_meanwhile(job: str, execution: str) -> None:
        found = bench.cloud.get_job(job)
        assert found is not None
        real(found)
        raise REFUSED_CANCEL

    bench.cloud.cancel_execution = gone_meanwhile  # type: ignore[method-assign]
    record = bench.lifecycle().cancel(run_id)  # no FailedPrecondition, and nothing deleted
    assert bench.cloud.count("delete_job") == 1, "only the other command deleted"
    assert record.state == "held"
    assert "provider_status_missing" in record.data["warnings"]
    # Its end was not seen: look again. Discarding is a person's decision, never the next step.
    assert next_command(record) == f"blueboxctl fetch {run_id}"


# --- the command line ---------------------------------------------------------------------------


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


def test_the_command_line_names_the_cause_and_the_way_out(terminal: Terminal) -> None:
    run = ("run", "task.py", "--secret", "api", "--timeout", "20s", "--idempotency-key", "k")
    code, data = terminal.json(*run)
    run_id = data["run_id"]
    assert (code, data["error"]["code"], data["state"]) == (20, "start_refused", "pending")
    assert data["compute_state"] == "may_be_active"
    assert data["next_command"] == f"blueboxctl cancel {run_id}"
    assert data["cleanup"] == {"status": "pending"}
    assert "Permission denied" in data["observed"]["provider_message"]
    code, text, _ = terminal.call("status", run_id)
    assert code == 0
    assert "Compute     may still be active: the provider has not started it" in text
    assert f"Next        blueboxctl cancel {run_id}" in text
    code, data = terminal.json("cancel", run_id)
    assert (code, data["error"]["code"], data["state"]) == (20, "start_refused", "pending")
    assert "when its start window has closed" in data["error"]["message"]
    after_the_start_window(terminal.bench, run_id)
    code, data = terminal.json("cancel", run_id)
    assert (code, data["state"], data["compute_state"]) == (10, "closed", "not_started")
    assert data["workload"]["category"] == "start_refused"
    assert data["cleanup"]["status"] == "verified"
    assert "start_refused" in data["warnings"]
    connected = terminal.connected
    code, text, _ = terminal.call("cancel", run_id)
    assert code == 10
    assert terminal.connected == connected, "a settled run needs no sign-in"
    assert "Compute     never started: the provider did not start it" in text
    assert "Warning     start_refused: the provider never started this run" in text
    assert "Workload    failed, start_refused" in text
    code, data = terminal.json("reconcile")
    assert (code, data["leftovers"]) == (0, [])


def test_the_provider_message_is_kept_short_and_plain(terminal: Terminal) -> None:
    code, data = terminal.json("run", "task.py", "--secret", "api", "--timeout", "20s", "--detach")
    run_id = data["run_id"]
    assert code == 0
    noisy = "Permission denied\x1b[31m on\nsecret\r\t" + "x" * 1000 + "\u202e"
    terminal.bench.cloud.set_execution(job_name(run_id), start_refused=noisy)
    code, data = terminal.json("fetch", run_id)
    message = data["error"]["message"]
    assert code == 20
    for bad in ("\x1b", "\n", "\u202e"):
        assert bad not in message
    assert "Permission denied" in message
    assert "x" * (MAX_PROVIDER_MESSAGE + 1) not in message
    code, text, errors = terminal.call("fetch", run_id)
    for bad in ("\x1b", "\u202e"):
        assert bad not in text + errors


# --- the Google adapter, with stand-in clients ---------------------------------------------------

NOW = datetime(2026, 1, 1, tzinfo=UTC)
DENIED = (
    "spec.template.spec.volumes[4].secret.items[0].key: Permission denied on secret: "
    "projects/example-project/secrets/s/versions/1 for Revision service account w"
)


def unstarted(**fields: Any) -> run_v2.Execution:
    """The fields seen live, as this API is assumed to show them (P9)."""
    condition = run_v2.Condition(
        type_="Completed", state=run_v2.Condition.State.CONDITION_FAILED, message=DENIED
    )
    return run_v2.Execution(
        **({"name": "p/executions/e", "create_time": NOW, "conditions": [condition]} | fields)
    )


@pytest.mark.parametrize(
    ("fields", "expected"),
    [
        ({}, True),
        ({"start_time": NOW}, False),
        ({"completion_time": NOW}, False),
        ({"running_count": 1}, False),
        ({"succeeded_count": 1}, False),
        ({"failed_count": 1}, False),
        ({"cancelled_count": 1}, False),
        ({"retried_count": 1}, False),
        ({"conditions": []}, False),
        (
            {"conditions": [run_v2.Condition(type_="Completed", state="CONDITION_RECONCILING")]},
            False,
        ),
        (
            {"conditions": [run_v2.Condition(type_="Ready", state="CONDITION_FAILED")]},
            False,
        ),
    ],
)
def test_a_failed_start_needs_a_failed_completion_and_nothing_started(
    fields: dict[str, Any], expected: bool
) -> None:
    execution = unstarted(**fields)
    assert start_failed(execution) is expected
    view = view_execution(execution, [])
    assert view.start_failed is expected
    if expected:
        assert (view.state, view.message) == ("pending", DENIED)


def test_failed_precondition_is_a_refusal_told_apart_by_its_type() -> None:
    with pytest.raises(StateRefused) as caught, translated():
        raise api.FailedPrecondition("projects/secret-project/jobs/j cannot be cancelled")
    assert (caught.value.code, caught.value.message) == ("provider_rejected", "FailedPrecondition")
    assert isinstance(caught.value, ProviderError)


def test_a_refused_cancel_through_the_real_client_library() -> None:
    client = run_v2.ExecutionsClient(credentials=AnonymousCredentials())
    calls: list[dict[str, Any]] = []

    def refuse(*args: Any, **kwargs: Any) -> None:
        calls.append(kwargs)
        raise api.FailedPrecondition("projects/secret-project: not running")

    client.transport._wrapped_methods[client.transport.cancel_execution] = refuse
    with pytest.raises(StateRefused) as caught:
        provider(executions=client).cancel_execution("j", "j-x1")
    assert "secret-project" not in caught.value.message
    assert len(calls) == 1


class StandIn:
    """Run clients that answer as the provider did live; the bucket is the simulator's."""

    def __init__(self, bench: Bench, run_id: str) -> None:
        record = bench.lifecycle().ledger.get(run_id)
        install = bench.lifecycle().ledger.install_id
        self.job = run_v2.Job(
            name=f"p/jobs/{job_name(run_id)}",
            labels=labels(run_id, install, record.spec_hash),
            etag="tag-7",
        )
        self.deleted = False
        self.jobs, self.executions = MagicMock(), MagicMock()
        self.jobs.get_job.side_effect = self.get_job
        self.jobs.delete_job.side_effect = self.delete_job
        self.executions.get_execution.side_effect = self.get_execution
        self.executions.cancel_execution.side_effect = api.FailedPrecondition("not running")
        self.provider = provider(jobs=self.jobs, executions=self.executions)
        for name in ("list_objects", "download", "delete_object", "upload", "bucket_facts"):
            setattr(self.provider, name, getattr(bench.cloud, name))

    def get_job(self, **options: Any) -> run_v2.Job:
        assert options["timeout"] == 30.0
        if self.deleted:
            raise api.NotFound("gone")
        return self.job

    def delete_job(self, request: run_v2.DeleteJobRequest, **options: Any) -> None:
        assert (request.etag, options["timeout"]) == ("tag-7", 30.0)
        self.deleted = True

    def get_execution(self, **options: Any) -> run_v2.Execution:
        assert options["timeout"] == 30.0
        if self.deleted:
            raise api.NotFound("gone")
        return unstarted()


def test_the_adapter_and_the_lifecycle_settle_it_together(bench: Bench) -> None:
    bench.cloud.mode = "manual"
    run_id = bench.lifecycle().submit(bench.request(), bench.out()).run_id
    stand_in = StandIn(bench, run_id)

    def lifecycle() -> Lifecycle:
        ledger = Ledger(bench.folder / "state")
        return Lifecycle(bench.config, ledger, bench.table, stand_in.provider, bench.clock)

    with pytest.raises(StartRefused) as caught:
        lifecycle().finish(run_id)
    assert DENIED in caught.value.message
    assert not caught.value.cancel_refused
    with pytest.raises(StartRefused) as caught:
        lifecycle().cancel(run_id)
    assert caught.value.cancel_refused
    assert not stand_in.deleted
    after_the_start_window(bench, run_id)
    record = lifecycle().cancel(run_id)
    assert stand_in.deleted
    assert (record.state, exit_code(record), compute_state(record)) == ("closed", 10, "not_started")
    assert record.data["cleanup"]["status"] == "verified"
    assert bench.leftovers() == 1, "only the simulator's own job record, never the stand-in's"
    assert json.dumps(report(record)).count("Permission denied") == 1, "in observed only"
