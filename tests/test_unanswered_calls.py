"""A provider that does not answer, for example after the computer slept.

Every call made while a run is watched has a time limit of its own, so a dead connection
ends in a timeout error rather than a wait without end. The tool asks again a few times,
says so, and then gives up as uncertain. A read that failed never changes the ledger, so the
run can be collected later with `fetch`.
"""

from __future__ import annotations

import json
from datetime import UTC, datetime
from typing import Any
from unittest.mock import MagicMock

import pytest
from conftest import Bench, FakeClock
from google.api_core import exceptions as api
from google.auth.credentials import AnonymousCredentials
from google.cloud import run_v2
from test_cli import Terminal
from test_gcp import provider

from blueboxctl.errors import ProviderAmbiguous
from blueboxctl.gcp import FIRST_CALL_S, TIMEOUT_S
from blueboxctl.ledger import Ledger
from blueboxctl.lifecycle import (
    MAX_BACKOFF_S,
    READ_ATTEMPTS,
    Lifecycle,
    compute_state,
    exit_code,
    next_command,
)
from blueboxctl.provider import JobView, ObjectView

UNCLEAR = ProviderAmbiguous("provider_unclear", "DeadlineExceeded")
THEN = datetime(2026, 1, 1, tzinfo=UTC)
# The longest one read can take: each attempt waits for its own limit, then the pauses.
LONGEST_READ_S = READ_ATTEMPTS * TIMEOUT_S + sum(
    min(MAX_BACKOFF_S, 2.0**attempt) for attempt in range(READ_ATTEMPTS - 1)
)


# --- the Google adapter: a limit on every call ---------------------------------------------------


def test_every_call_made_while_waiting_has_its_own_time_limit() -> None:
    jobs, executions, tasks, store = MagicMock(), MagicMock(), MagicMock(), MagicMock()
    executions.get_execution.return_value = run_v2.Execution(completion_time=THEN)
    tasks.list_tasks.return_value = []
    store.list_blobs.return_value = []
    google = provider(jobs=jobs, executions=executions, tasks=tasks, bucket_client=store)
    blob = store.bucket.return_value.blob.return_value
    google.get_job("j")
    google.list_jobs()
    google.get_execution("j", "j-x1")
    google.cancel_execution("j", "j-x1")
    google.delete_job(JobView("j", {}, etag="e"))
    google.list_objects("runs/r/")
    google.download(ObjectView("runs/r/a", 3, 1))
    google.delete_object(ObjectView("runs/r/a", 3, 1))
    google.upload("runs/r/b", b"x")
    calls = [
        jobs.get_job, jobs.list_jobs, executions.get_execution, tasks.list_tasks,
        executions.cancel_execution, jobs.delete_job, store.list_blobs,
        blob.download_as_bytes, blob.delete, blob.upload_from_string,
    ]  # fmt: skip
    for call in calls:
        assert call.call_count == 1, call
        assert call.call_args.kwargs["timeout"] == TIMEOUT_S, call
    store.get_bucket.return_value = MagicMock(lifecycle_rules=[])
    google.bucket_facts()
    assert store.get_bucket.call_args.kwargs["timeout"] == FIRST_CALL_S


@pytest.mark.parametrize(
    ("client", "method", "read"),
    [
        (run_v2.ExecutionsClient, "get_execution", lambda google: google.get_execution("j", "e")),
        (run_v2.JobsClient, "get_job", lambda google: google.get_job("j")),
        (
            run_v2.ExecutionsClient,
            "cancel_execution",
            lambda google: google.cancel_execution("j", "e"),
        ),
    ],
)
def test_a_dead_connection_ends_at_the_deadline_with_no_hidden_retry(
    client: Any, method: str, read: Any
) -> None:
    """Through the generated client and its own retry and deadline wrapping; only the network
    call underneath is replaced by one that waited for its deadline."""
    made = client(credentials=AnonymousCredentials())
    wrapped = made.transport._wrapped_methods[getattr(made.transport, method)]
    calls: list[dict[str, Any]] = []

    def no_answer(*args: Any, **kwargs: Any) -> None:
        calls.append(kwargs)
        raise api.DeadlineExceeded("no answer within the deadline")

    wrapped._target = no_answer
    name = "executions" if client is run_v2.ExecutionsClient else "jobs"
    with pytest.raises(ProviderAmbiguous) as caught:
        read(provider(**{name: made}))
    assert caught.value.message == "DeadlineExceeded"
    assert len(calls) == 1, "the client library itself does not try again"
    assert calls[0]["timeout"] == TIMEOUT_S


def test_the_client_library_has_no_default_retry_or_deadline_of_its_own() -> None:
    """Which is why each call above passes one. A retry of its own would be unbounded here."""
    for client, method in (
        (run_v2.JobsClient, "get_job"),
        (run_v2.ExecutionsClient, "get_execution"),
        (run_v2.TasksClient, "list_tasks"),
    ):
        made = client(credentials=AnonymousCredentials())
        wrapped = made.transport._wrapped_methods[getattr(made.transport, method)]
        assert (wrapped._retry, wrapped._timeout) == (None, None)


# --- the lifecycle: bounded, said, and nothing written ----------------------------------------


def progress_of(lifecycle: Lifecycle) -> list[str]:
    said: list[str] = []
    lifecycle.progress = said.append
    return said


def test_a_few_unanswered_reads_are_tried_again_and_said(bench: Bench) -> None:
    lifecycle = bench.lifecycle()
    said = progress_of(lifecycle)
    run_id = lifecycle.submit(bench.request(), bench.out()).run_id
    bench.cloud.fail("get_execution", UNCLEAR, UNCLEAR)
    record = lifecycle.finish(run_id)
    assert exit_code(record) == 0
    assert (
        "no clear answer from the provider (DeadlineExceeded); asking again in 1 s (attempt 2 of 5)"
    ) in said
    assert "no clear answer from the provider (DeadlineExceeded); asking again in 2 s " in (
        " ".join(said)
    )


def test_a_connection_that_stays_dead_gives_up_and_changes_nothing(bench: Bench) -> None:
    lifecycle = bench.lifecycle()
    run_id = lifecycle.submit(bench.request(), bench.out()).run_id  # it ends in the cloud
    before = lifecycle.ledger.get(run_id)
    real = bench.cloud.get_execution
    asked: list[float] = []

    def hangs_until_its_deadline(job: str, execution: str) -> Any:
        asked.append(bench.clock.now())
        bench.clock.time += TIMEOUT_S
        raise UNCLEAR

    bench.cloud.get_execution = hangs_until_its_deadline  # type: ignore[method-assign]
    began = bench.clock.now()
    with pytest.raises(ProviderAmbiguous):
        bench.lifecycle().finish(run_id)
    assert len(asked) == READ_ATTEMPTS
    assert bench.clock.now() - began <= LONGEST_READ_S
    record = bench.lifecycle().ledger.get(run_id)
    assert record == before, "a read that failed writes nothing"
    assert (compute_state(record), next_command(record)) == (
        "may_be_active",
        f"blueboxctl fetch {run_id}",
    )
    bench.cloud.get_execution = real  # type: ignore[method-assign]
    record = bench.lifecycle().finish(run_id)  # `fetch` once the network is back
    assert (record.state, exit_code(record)) == ("closed", 0)
    assert record.data["outputs"]["verified"] is True
    assert bench.leftovers() == 0


@pytest.mark.parametrize("call", ["get_job", "list_objects", "download"])
def test_an_unanswered_read_while_watching_or_collecting_leaves_the_run_to_fetch(
    bench: Bench, call: str
) -> None:
    lifecycle = bench.lifecycle()
    run_id = lifecycle.submit(bench.request(), bench.out()).run_id
    bench.cloud.fail(call, *[UNCLEAR] * READ_ATTEMPTS)
    with pytest.raises(ProviderAmbiguous):
        bench.lifecycle().finish(run_id)
    record = bench.lifecycle().ledger.get(run_id)
    assert record.state == "pending", "neither collected nor held"
    assert "outputs" not in record.data
    assert not bench.out().exists()
    assert exit_code(bench.lifecycle().finish(run_id)) == 0


def test_an_unanswered_cleanup_is_reported_and_tried_again(bench: Bench) -> None:
    lifecycle = bench.lifecycle()
    run_id = lifecycle.submit(bench.request(), bench.out()).run_id
    bench.cloud.fail("delete_job", *[UNCLEAR] * READ_ATTEMPTS)
    record = bench.lifecycle().finish(run_id)
    assert (record.state, exit_code(record)) == ("cleanup_failed", 30)
    assert record.data["cleanup"]["reason"] == "provider_unclear"
    assert record.data["outputs"]["verified"] is True, "the collected outputs are kept"
    record = bench.lifecycle().reconcile(run_id)
    assert (record.state, exit_code(record)) == ("closed", 0)


class SleepyClock(FakeClock):
    """The wall clock jumps while the steady clock does not: the computer slept once."""

    def __init__(self, slept_s: float) -> None:
        super().__init__()
        self.steady = self.time
        self.slept_s = slept_s

    def monotonic(self) -> float:
        return self.steady

    def sleep(self, seconds: float) -> None:
        super().sleep(seconds)
        self.steady += seconds
        self.time += self.slept_s
        self.slept_s = 0


def test_a_computer_that_slept_is_said_and_the_run_still_collected(bench: Bench) -> None:
    clock = SleepyClock(slept_s=600)
    lifecycle = Lifecycle(bench.config, Ledger(bench.folder / "state"), bench.table, bench.cloud)
    lifecycle.clock = clock
    said = progress_of(lifecycle)
    run_id = lifecycle.submit(bench.request(), bench.out()).run_id
    real = bench.cloud.get_execution
    seen: list[int] = []

    def pending_once(job: str, execution: str) -> Any:
        view = real(job, execution)
        seen.append(1)
        return view if len(seen) > 1 or view is None else type(view)(view.name, "pending")

    bench.cloud.get_execution = pending_once  # type: ignore[method-assign]
    record = lifecycle.finish(run_id)
    assert exit_code(record) == 0
    notes = [line for line in said if "asleep" in line]
    assert notes == [
        "this computer seems to have been asleep or paused for about 600 s; the cloud run was "
        "not affected; looking at it again"
    ]


def test_a_steady_watch_says_nothing_about_sleep(bench: Bench) -> None:
    bench.cloud.mode = "manual"
    lifecycle = bench.lifecycle()
    said = progress_of(lifecycle)
    run_id = lifecycle.submit(bench.request(), bench.out()).run_id
    real = bench.cloud.get_execution

    def ends_later(job: str, execution: str) -> Any:
        if len(bench.clock.slept) >= 3:
            bench.cloud.set_execution(job, state="cancelled", completed=bench.clock.now())
        return real(job, execution)

    bench.cloud.get_execution = ends_later  # type: ignore[method-assign]
    assert lifecycle.finish(run_id).state == "closed"
    assert len(bench.clock.slept) >= 3
    assert not [line for line in said if "asleep" in line]


# --- the command line ---------------------------------------------------------------------------


@pytest.fixture
def terminal(
    bench: Bench, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> Terminal:
    monkeypatch.chdir(bench.folder)
    made = Terminal(bench, capsys)
    monkeypatch.setenv("BLUEBOX_CONFIG", str(made.config))
    return made


def test_run_says_what_happened_and_fetch_collects_later(terminal: Terminal) -> None:
    terminal.bench.cloud.fail("get_execution", *[UNCLEAR] * READ_ATTEMPTS)
    code, output, errors = terminal.call("run", "task.py", "--timeout", "20s", "--json")
    assert code == 20
    assert "asking again in 1 s (attempt 2 of 5)" in errors
    data = json.loads(output)
    assert (data["error"]["code"], data["state"]) == ("provider_unclear", "pending")
    assert data["next_command"] == f"blueboxctl fetch {data['run_id']}"
    code, data = terminal.json("fetch", data["run_id"])
    assert (code, data["state"], data["outputs"]["verified"]) == (0, "closed", True)
