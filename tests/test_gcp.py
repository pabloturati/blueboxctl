"""The Google adapter: request shapes and error mapping. No client is ever real."""

from __future__ import annotations

import io
import json
import socket
import time
from collections.abc import Callable
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any
from unittest.mock import MagicMock

import google.auth
import pytest
import requests
from conftest import RAW_CONFIG, Bench, NetworkBlocked
from google.api_core import exceptions as api
from google.auth import exceptions as auth
from google.auth.credentials import AnonymousCredentials
from google.cloud import run_v2, storage
from google.cloud.storage._bucket_metadata_cache import BucketMetadataCache
from google.oauth2.credentials import Credentials

from blueboxctl.config import parse_config
from blueboxctl.errors import (
    AlreadyExists,
    InvalidInput,
    JobNotCreated,
    ProviderAmbiguous,
    ProviderAuthError,
    ProviderError,
)
from blueboxctl.gcp import (
    FIRST_CALL_S,
    QUOTA_PROJECT,
    REDIRECTS,
    GoogleProvider,
    bucket_expiry_days,
    build_job,
    check_job,
    connect,
    execution_state,
    log_line,
    payload_text,
    refuse_redirects,
    require_sandbox_support,
    translated,
    view_execution,
    view_job,
)
from blueboxctl.ledger import Ledger
from blueboxctl.lifecycle import Lifecycle
from blueboxctl.provider import (
    JobSpec,
    JobView,
    LogLine,
    ObjectView,
    execution_name,
    job_name,
    labels,
)

CONFIG = parse_config(RAW_CONFIG)
RUN = "r" + "a" * 12
SPEC = JobSpec(
    name=job_name(RUN),
    labels=labels(RUN, "b" * 12, "c" * 64),
    image=CONFIG.image,
    worker_identity=CONFIG.worker_identity,
    cpu=1,
    memory_mib=2048,
    tasks=4,
    provider_timeout_s=630,
    bucket="example-bucket",
    prefix=f"runs/{RUN}/",
    input_volume_mib=17,
    work_volume_mib=66,
)


def provider(**clients: Any) -> GoogleProvider:
    names = ("jobs", "executions", "tasks", "bucket_client", "log_client")
    return GoogleProvider(CONFIG, **{name: clients.get(name, MagicMock()) for name in names})


# --- the guard itself -----------------------------------------------------------------


def test_network_and_credentials_are_unavailable(monkeypatch: pytest.MonkeyPatch) -> None:
    with pytest.raises(NetworkBlocked):
        socket.create_connection(("example.com", 443))
    with pytest.raises((NetworkBlocked, requests.RequestException)):
        requests.get("https://example.com", timeout=1)
    with pytest.raises(auth.DefaultCredentialsError):
        google.auth.default()
    with pytest.raises(ProviderError, match="BLUEBOX_OFFLINE"):
        connect(CONFIG)
    monkeypatch.delenv("BLUEBOX_OFFLINE")
    with pytest.raises(ProviderAuthError):
        connect(CONFIG)


# --- request shapes -------------------------------------------------------------------


def test_job_request_sets_every_safety_field() -> None:
    body = run_v2.Job.to_dict(build_job(SPEC), use_integers_for_enums=False)
    execution = body["template"]
    task = execution["template"]
    assert body["start_execution_token"] == "x1"
    assert body["labels"] == execution["labels"] == SPEC.labels
    assert (execution["task_count"], execution["parallelism"]) == (4, 4)
    assert task["timeout"] == "630s"
    assert task["max_retries"] == 0
    assert task["service_account"] == CONFIG.worker_identity
    container = task["containers"][0]
    assert "@sha256:" in container["image"]
    assert container["resources"]["limits"] == {"cpu": "1", "memory": "2048Mi"}
    assert container["command"] == ["python3"]
    assert container["args"] == [
        "-I", "/bluebox/in/runner.py", "/bluebox/in", "/bluebox/out",
    ]  # fmt: skip
    mounts = {item["name"]: item["gcs"] for item in task["volumes"] if "gcs" in item}
    assert mounts["in"]["read_only"] is True
    assert mounts["in"]["mount_options"] == [f"only-dir=runs/{RUN}/in"]
    assert mounts["out"]["read_only"] is False
    assert mounts["out"]["mount_options"] == [f"only-dir=runs/{RUN}/out"]


def test_job_request_always_asks_for_the_sandbox() -> None:
    """Checked in the JSON form that the public API reference documents."""
    body = json.loads(run_v2.Job.to_json(build_job(SPEC), use_integers_for_enums=False))
    task = body["template"]["template"]
    container = task["containers"][0]
    assert body["launchStage"] == "BETA"
    assert container["sandboxLauncher"] is True
    (template,) = task["sandboxes"]["templates"]
    assert (template["name"], template["image"]) == ("script", container["image"])
    for field in ("env", "volumeMounts", "command", "args"):
        assert not template.get(field), "the runner names the mounts when it starts the sandbox"
    assert not container.get("env")
    volumes = {item["name"]: item for item in task["volumes"]}
    assert volumes["sandbox-input"]["emptyDir"] == {"medium": "MEMORY", "sizeLimit": "17Mi"}
    assert volumes["sandbox-work"]["emptyDir"] == {"medium": "MEMORY", "sizeLimit": "66Mi"}
    assert {item["name"]: item["mountPath"] for item in container["volumeMounts"]} == {
        "in": "/bluebox/in",
        "out": "/bluebox/out",
        "sandbox-input": "/bluebox/sandbox-input",
        "sandbox-work": "/bluebox/sandbox-work",
    }
    assert not task.get("vpcAccess")


@pytest.mark.parametrize("missing", ["SandboxConfiguration", "sandbox_launcher"])
def test_old_client_library_is_refused_before_anything_is_sent(
    monkeypatch: pytest.MonkeyPatch, missing: str
) -> None:
    require_sandbox_support()
    if missing == "SandboxConfiguration":
        monkeypatch.delattr(run_v2, missing)
    else:
        fields = {k: v for k, v in run_v2.Container.meta.fields.items() if k != missing}
        monkeypatch.setattr(run_v2.Container.meta, "fields", fields)
    monkeypatch.delenv("BLUEBOX_OFFLINE")
    with pytest.raises(ProviderError) as caught:
        connect(CONFIG)
    assert caught.value.code == "sandbox_unsupported"


def test_zero_retries_is_sent_explicitly() -> None:
    """Left unset, the provider would default to 3 retries and four times the cost."""
    task = run_v2.TaskTemplate.pb(build_job(SPEC).template.template)
    assert task.WhichOneof("retries") == "max_retries"
    assert task.max_retries == 0


def test_32_tasks_are_requested_at_once_with_one_attempt_each() -> None:
    jobs = MagicMock()
    provider(jobs=jobs).create_job(replace(SPEC, tasks=32))
    execution = jobs.create_job.call_args.args[0].job.template
    assert (execution.task_count, execution.parallelism) == (32, 32)
    assert execution.template.max_retries == 0


@pytest.mark.parametrize(
    "damage",
    [
        lambda job: setattr(job.template, "parallelism", 3),
        lambda job: setattr(job.template, "parallelism", 0),
        lambda job: setattr(job.template, "task_count", 5),
        lambda job: setattr(job.template.template, "max_retries", 1),
        lambda job: run_v2.TaskTemplate.pb(job.template.template).ClearField("max_retries"),
        lambda job: run_v2.TaskTemplate.pb(job.template.template).ClearField("timeout"),
    ],
)
def test_a_wrong_job_is_never_sent(
    monkeypatch: pytest.MonkeyPatch, damage: Callable[[run_v2.Job], None]
) -> None:
    job, jobs = build_job(SPEC), MagicMock()
    check_job(job, SPEC)
    damage(job)
    monkeypatch.setattr("blueboxctl.gcp.build_job", lambda spec: job)
    with pytest.raises(ProviderError) as caught:
        provider(jobs=jobs).create_job(SPEC)
    assert caught.value.code == "unsafe_job"
    assert jobs.mock_calls == []


def _task(job: run_v2.Job) -> run_v2.TaskTemplate:
    return job.template.template


def _container(job: run_v2.Job) -> run_v2.Container:
    return _task(job).containers[0]


MUTATIONS: dict[str, Callable[[run_v2.Job], Any]] = {
    "no container": lambda job: _task(job).containers.clear(),
    "second container": lambda job: _task(job).containers.append(run_v2.Container(image="x")),
    "no launcher": lambda job: setattr(_container(job), "sandbox_launcher", False),
    "no sandbox": lambda job: setattr(_task(job), "sandboxes", None),
    "no template": lambda job: _task(job).sandboxes.templates.clear(),
    "second template": lambda job: _task(job).sandboxes.templates.append(
        run_v2.SandboxTemplate(name="b", image=SPEC.image)
    ),
    "template name": lambda job: setattr(_task(job).sandboxes.templates[0], "name", "b"),
    "template image": lambda job: setattr(_task(job).sandboxes.templates[0], "image", "b"),
    "template variable": lambda job: (
        _task(job).sandboxes.templates[0].env.append(run_v2.EnvVar(name="A", value="b"))
    ),
    "image": lambda job: setattr(_container(job), "image", "python@sha256:" + "b" * 64),
    "no identity": lambda job: setattr(_task(job), "service_account", ""),
    "identity": lambda job: setattr(_task(job), "service_account", "owner@example.com"),
    "gen1": lambda job: setattr(_task(job), "execution_environment", 1),
    "no generation": lambda job: setattr(_task(job), "execution_environment", 0),
    "command": lambda job: setattr(_container(job), "command", ["sh"]),
    "no arguments": lambda job: _container(job).args.clear(),
    "argument": lambda job: _container(job).args.append("x"),
    "working folder": lambda job: setattr(_container(job), "working_dir", "/x"),
    "variable": lambda job: _container(job).env.append(run_v2.EnvVar(name="A", value="b")),
    "no volume": lambda job: _task(job).volumes.pop(0),
    "extra volume": lambda job: _task(job).volumes.append(
        run_v2.Volume(name="x", secret=run_v2.SecretVolumeSource(secret="s"))
    ),
    "no mount": lambda job: _container(job).volume_mounts.pop(0),
    "extra mount": lambda job: _container(job).volume_mounts.append(
        run_v2.VolumeMount(name="in", mount_path="/x")
    ),
    "mount path": lambda job: setattr(_container(job).volume_mounts[0], "mount_path", "/x"),
    "writable input": lambda job: setattr(_task(job).volumes[0].gcs, "read_only", False),
    "bucket": lambda job: setattr(_task(job).volumes[1].gcs, "bucket", "other"),
    "whole bucket": lambda job: _task(job).volumes[1].gcs.mount_options.clear(),
    "other run": lambda job: setattr(
        _task(job).volumes[0].gcs, "mount_options", ["only-dir=runs/rbbbbbbbbbbbb/in"]
    ),
    "volume on disk": lambda job: setattr(_task(job).volumes[3].empty_dir, "medium", 0),
    "volume size": lambda job: setattr(_task(job).volumes[3].empty_dir, "size_limit", "9Gi"),
    "network": lambda job: setattr(_task(job), "vpc_access", run_v2.VpcAccess(connector="c")),
    "cpu": lambda job: _container(job).resources.limits.update({"cpu": "8"}),
    "memory": lambda job: _container(job).resources.limits.update({"memory": "32Gi"}),
    "no limits": lambda job: _container(job).resources.limits.clear(),
    "extra limit": lambda job: _container(job).resources.limits.update({"nvidia.com/gpu": "1"}),
    "retries": lambda job: setattr(_task(job), "max_retries", 1),
    "other timeout": lambda job: setattr(_task(job), "timeout", timedelta(days=7)),
    "labels": lambda job: job.labels.clear(),
    "start token": lambda job: setattr(job, "start_execution_token", "x2"),
    "runs on change": lambda job: setattr(job, "run_execution_token", "y"),
}


@pytest.mark.parametrize("name", MUTATIONS)
def test_any_unset_changed_or_extra_field_is_refused(name: str) -> None:
    job = build_job(SPEC)
    before = run_v2.Job.to_json(job)
    MUTATIONS[name](job)
    assert run_v2.Job.to_json(job) != before, "the test must change something"
    with pytest.raises(ProviderError) as caught:
        check_job(job, SPEC)
    assert caught.value.code == "unsafe_job"


@pytest.mark.parametrize(
    "change",
    [
        {"image": "python:3.12.13-slim"},
        {"image": "python@sha256:" + "b" * 64},
        {"worker_identity": "owner@example-project.iam.gserviceaccount.com"},
        {"worker_identity": ""},
        {"bucket": "another-bucket"},
        {"prefix": "runs/"},
        {"prefix": f"runs/{'r' + 'b' * 12}/"},
        {"name": "blueboxctl-other"},
        {"cpu": 8},
        {"memory_mib": 32 * 1024},
        {"provider_timeout_s": 3631},
    ],
)
def test_a_request_outside_the_configuration_or_fixed_limits_is_never_sent(
    change: dict[str, Any],
) -> None:
    jobs = MagicMock()
    with pytest.raises(ProviderError, match="not sent"):
        provider(jobs=jobs).create_job(replace(SPEC, **change))
    assert jobs.mock_calls == []


def test_more_than_32_tasks_are_never_sent() -> None:
    jobs = MagicMock()
    with pytest.raises(ProviderError, match="not sent"):
        provider(jobs=jobs).create_job(replace(SPEC, tasks=33))
    assert jobs.mock_calls == []


def test_names_and_labels_fit_the_provider_limits() -> None:
    assert len(execution_name(RUN)) < 63
    assert all(len(value) <= 63 for value in SPEC.labels.values())


def test_create_is_sent_once_without_client_retries() -> None:
    jobs = MagicMock()
    provider(jobs=jobs).create_job(SPEC)
    jobs.create_job.assert_called_once()
    request = jobs.create_job.call_args.args[0]
    assert request.parent == "projects/example-project/locations/us-central1"
    assert request.job_id == SPEC.name
    assert jobs.create_job.call_args.kwargs == {"retry": None, "timeout": 30.0}


def test_create_uses_one_attempt_in_the_real_client_library() -> None:
    """Through the generated client, with only the transport method replaced."""
    client = run_v2.JobsClient(credentials=AnonymousCredentials())
    calls = []

    def unavailable(*args: Any, **kwargs: Any) -> None:
        calls.append(kwargs)
        raise api.ServiceUnavailable("down")

    client.transport._wrapped_methods[client.transport.create_job] = unavailable
    with pytest.raises(ProviderAmbiguous):
        provider(jobs=client).create_job(SPEC)
    assert len(calls) == 1
    assert calls[0]["retry"] is None


def test_deletes_are_conditional() -> None:
    jobs, store = MagicMock(), MagicMock()
    google_provider = provider(jobs=jobs, bucket_client=store)
    google_provider.delete_job(JobView("j", {}, etag="tag"))
    assert jobs.delete_job.call_args.args[0].etag == "tag"
    blob = store.bucket.return_value.blob.return_value
    google_provider.delete_object(ObjectView("runs/a", 1, 77))
    assert blob.delete.call_args.kwargs["if_generation_match"] == 77
    blob.delete.side_effect = api.NotFound("gone")
    google_provider.delete_object(ObjectView("runs/a", 1, 77))


def test_uploads_never_overwrite_and_downloads_are_bounded() -> None:
    store = MagicMock()
    blob = store.bucket.return_value.blob.return_value
    google_provider = provider(bucket_client=store)
    google_provider.upload("runs/a", b"x")
    assert blob.upload_from_string.call_args.kwargs["if_generation_match"] == 0
    blob.upload_from_string.side_effect = api.PreconditionFailed("exists")
    with pytest.raises(AlreadyExists):
        google_provider.upload("runs/a", b"x")
    google_provider.download(ObjectView("runs/a", 10, 5))
    assert blob.download_as_bytes.call_args.kwargs["end"] == 9
    assert blob.download_as_bytes.call_args.kwargs["if_generation_match"] == 5
    assert google_provider.download(ObjectView("runs/empty", 0, 5)) == b""


def test_cancel_names_the_exact_execution() -> None:
    executions = MagicMock()
    provider(executions=executions).cancel_execution("j", "j-x1")
    assert executions.cancel_execution.call_args.kwargs["name"] == (
        "projects/example-project/locations/us-central1/jobs/j/executions/j-x1"
    )


def test_list_jobs_ignores_other_tools() -> None:
    jobs = MagicMock()
    jobs.list_jobs.return_value = [
        run_v2.Job(name="p/jobs/mine", labels={"managed-by": "blueboxctl"}),
        run_v2.Job(name="p/jobs/theirs", labels={}),
    ]
    assert [job.name for job in provider(jobs=jobs).list_jobs()] == ["mine"]


# --- responses --------------------------------------------------------------------------

THEN = datetime(2026, 1, 1, tzinfo=UTC)


@pytest.mark.parametrize(
    ("fields", "state"),
    [
        ({}, "pending"),
        ({"start_time": THEN}, "running"),
        ({"running_count": 1}, "running"),
        ({"completion_time": THEN, "task_count": 2, "succeeded_count": 2}, "succeeded"),
        ({"completion_time": THEN, "task_count": 2, "succeeded_count": 1}, "failed"),
        ({"completion_time": THEN, "task_count": 1, "failed_count": 1}, "failed"),
        ({"completion_time": THEN, "task_count": 1, "cancelled_count": 1}, "cancelled"),
        ({"completion_time": THEN}, "failed"),
    ],
)
def test_execution_states(fields: dict[str, Any], state: str) -> None:
    assert execution_state(run_v2.Execution(**fields)) == state


def test_execution_view_keeps_times_and_retries() -> None:
    execution = run_v2.Execution(
        name="p/executions/e", completion_time=THEN, create_time=THEN, task_count=1, retried_count=1
    )
    task = run_v2.Task(index=0, start_time=THEN, completion_time=THEN, retried=1)
    view = view_execution(execution, [task])
    assert (view.name, view.retried, view.started_unix) == ("e", 1, None)
    assert view.tasks[0].started_unix == THEN.timestamp()


def test_launch_error_needs_a_failed_job_without_an_execution() -> None:
    failed = run_v2.Condition(
        state=run_v2.Condition.State.CONDITION_FAILED, message="image not found"
    )
    assert view_job(run_v2.Job(terminal_condition=failed)).launch_error == "image not found"
    started = run_v2.ExecutionReference(name="e")
    job = run_v2.Job(terminal_condition=failed, latest_created_execution=started)
    assert view_job(job).launch_error is None


def test_bucket_facts_and_expiry_rules() -> None:
    delete = {"type": "Delete"}
    assert bucket_expiry_days([{"action": delete, "condition": {"age": 2}}]) == 2
    rule = {"action": delete, "condition": {"age": 2, "matchesPrefix": ["runs/"]}}
    assert bucket_expiry_days([rule]) == 2
    rule = {"action": delete, "condition": {"age": 2, "matchesPrefix": ["runs/x"]}}
    assert bucket_expiry_days([rule]) is None
    rule = {"action": delete, "condition": {"age": 2, "isLive": False}}
    assert bucket_expiry_days([rule]) is None
    store = MagicMock()
    store.get_bucket.return_value = SimpleNamespace(
        location="US-CENTRAL1",
        soft_delete_policy=SimpleNamespace(retention_duration_seconds=None),
        iam_configuration=SimpleNamespace(public_access_prevention="enforced"),
        lifecycle_rules=[{"action": delete, "condition": {"age": 2}}],
        versioning_enabled=False,
    )
    facts = provider(bucket_client=store).bucket_facts()
    assert (facts.soft_delete_seconds, facts.public_access_blocked) == (0, True)
    assert facts.versioned is False
    store.get_bucket.return_value.versioning_enabled = True
    assert provider(bucket_client=store).bucket_facts().versioned is True


@pytest.mark.parametrize(
    ("raised", "expected"),
    [
        (api.AlreadyExists("x"), AlreadyExists),
        (api.Conflict("x"), AlreadyExists),
        (api.Aborted("x"), AlreadyExists),
        (api.Unauthenticated("x"), ProviderAuthError),
        (auth.RefreshError("x"), ProviderAuthError),
        (auth.TransportError("no network"), ProviderAmbiguous),
        (api.DeadlineExceeded("x"), ProviderAmbiguous),
        (api.ServiceUnavailable("x"), ProviderAmbiguous),
        (api.InternalServerError("x"), ProviderAmbiguous),
        (api.RetryError("x", None), ProviderAmbiguous),
        (requests.ConnectionError("x"), ProviderAmbiguous),
        (ConnectionResetError("x"), ProviderAmbiguous),
        (api.InvalidArgument("secret-project"), ProviderError),
        (api.PermissionDenied("secret-project"), ProviderError),
        (api.NotFound("secret-project"), ProviderError),
    ],
)
def test_errors_are_classified(raised: Exception, expected: type[ProviderError]) -> None:
    with pytest.raises(ProviderError) as caught, translated():
        raise raised
    assert type(caught.value) is expected
    assert "secret-project" not in caught.value.message


def test_log_query_names_one_execution_and_asks_for_the_newest_lines() -> None:
    logs = MagicMock()
    logs.list_entries.return_value = [SimpleNamespace(payload={}), SimpleNamespace(payload="line")]
    entries = provider(log_client=logs).log_entries("j", "j-x1")
    assert [line.text for line in entries] == ["line", "{}"], "shown oldest first"
    options = logs.list_entries.call_args.kwargs
    assert 'execution_name"="j-x1"' in options["filter_"]
    assert (options["order_by"], options["max_results"]) == ("timestamp desc", 2001)


def test_log_query_leaves_out_the_audit_entries() -> None:
    """Those name the person who ran the command, with an email and a network address."""
    logs = MagicMock()
    logs.list_entries.return_value = []
    provider(log_client=logs).log_entries("j", "j-x1")
    folder = f"projects/{CONFIG.project}/logs/run.googleapis.com%2F"
    only = f'AND logName=("{folder}stdout" OR "{folder}stderr")'
    assert logs.list_entries.call_args.kwargs["filter_"].endswith(only)


@pytest.mark.parametrize(
    ("payload", "text"),
    [
        ("plain line", "plain line"),
        ({}, "{}"),
        # As a parsed JSON line comes back: every number a double, keys in any order.
        ({"b": 2.0, "a": True, "c": None}, '{"a": true, "b": 2, "c": null}'),
        (
            {"x": 0.5, "big": 2.0**60, "n": -3.0},
            '{"big": 1.152921504606847e+18, "n": -3, "x": 0.5}',
        ),
        ({"list": [1.0, "s", {"k": 1.0}]}, '{"list": [1, "s", {"k": 1}]}'),
        ({"text": 'caf\u00e9 "q"'}, '{"text": "caf\\u00e9 \\"q\\""}'),
    ],
)
def test_a_json_line_is_given_back_as_json(payload: Any, text: str) -> None:
    """Never Python's own notation (single quotes, True, None), never 2.0 for 2."""
    assert payload_text(payload) == text
    if isinstance(payload, dict):
        assert json.loads(text) == payload, "the same values"


def test_what_is_not_json_is_still_shown() -> None:
    assert payload_text({"nan": float("nan")}) == "{'nan': nan}"
    assert payload_text(None) == "None"


def test_each_line_carries_its_time_entry_and_task() -> None:
    entry = SimpleNamespace(
        payload={"step": 3.0},
        timestamp=datetime(2026, 12, 20, 1, 2, 3, 456000, tzinfo=UTC),
        insert_id="abc123",
        labels={"run.googleapis.com/task_index": "7", "other": "x"},
    )
    assert log_line(entry) == LogLine(
        text='{"step": 3}',
        timestamp="2026-12-20T01:02:03.456000Z",
        insert_id="abc123",
        task_index=7,
    )


@pytest.mark.parametrize(
    "odd",
    [
        {"timestamp": datetime(2026, 12, 20)},  # no time zone: not guessed
        {"timestamp": "2026-12-20"},
        {"insert_id": 5},
        {"insert_id": "x" * 201},
        {"labels": {"run.googleapis.com/task_index": "-1"}},
        {"labels": {"run.googleapis.com/task_index": "123456"}},
        {"labels": {"run.googleapis.com/task_index": "\u0663"}},  # a digit, not 0-9
        {"labels": "odd"},
    ],
)
def test_an_odd_field_is_left_out_never_guessed(odd: dict[str, Any]) -> None:
    line = log_line(SimpleNamespace(payload="x", **odd))
    assert line.text == "x"
    assert (line.timestamp, line.insert_id, line.task_index) == (None, None, None)


def test_log_entries_and_lines_agree() -> None:
    logs = MagicMock()
    logs.list_entries.return_value = [
        SimpleNamespace(payload={"n": 1.0}, insert_id="2"),
        SimpleNamespace(payload="first", insert_id="1"),
    ]
    entries = provider(log_client=logs).log_entries("j", "j-x1")
    assert [(line.text, line.insert_id) for line in entries] == [("first", "1"), ('{"n": 1}', "2")]
    again = provider(log_client=logs).log_entries("j", "j-x1")
    assert [line.text for line in again] == ["first", '{"n": 1}']


# --- the environment ----------------------------------------------------------------------


@pytest.mark.parametrize("name", [*REDIRECTS, QUOTA_PROJECT])
def test_variables_that_redirect_the_clients_are_refused(
    monkeypatch: pytest.MonkeyPatch, name: str
) -> None:
    monkeypatch.delenv("BLUEBOX_OFFLINE")
    monkeypatch.setenv(name, "http://127.0.0.1:9")
    with pytest.raises(InvalidInput) as caught:
        connect(CONFIG)
    assert caught.value.code == "unsafe_environment"
    assert name in caught.value.message
    assert "127.0.0.1" not in caught.value.message


def test_the_configured_project_may_pay_for_the_quota(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(QUOTA_PROJECT, CONFIG.project)
    refuse_redirects(CONFIG)


@pytest.mark.parametrize("silent", [False, True])
@pytest.mark.parametrize("answers", [1, 3])
def test_a_network_lost_during_the_uploads_ends_soon(
    bench: Bench, monkeypatch: pytest.MonkeyPatch, answers: int, silent: bool
) -> None:
    """The real storage client. The first calls answer; then they fail at once or time out."""
    sends: list[str] = []
    # The library looks up the bucket in a thread of its own, which nothing waits for. Here it
    # would move the same simulated clock.
    monkeypatch.setattr(BucketMetadataCache, "_fetch_background", lambda *_: None)

    def sleep(seconds: float) -> None:
        bench.clock.time += seconds

    def send(self: Any, request: Any, **options: Any) -> requests.Response:
        sends.append(request.method)
        if len(sends) <= answers:
            response = requests.Response()
            response.status_code, response.url, response.request = 200, request.url, request
            response.headers["content-type"] = "application/json"
            response.raw = io.BytesIO(b"{}")
            return response
        if silent:
            limit = options["timeout"]
            bench.clock.time += limit[0] if isinstance(limit, tuple) else limit
            raise requests.ConnectTimeout("no answer")
        raise requests.ConnectionError("no route to host")

    monkeypatch.setattr(time, "sleep", sleep)
    monkeypatch.setattr(time, "monotonic", bench.clock.now)
    monkeypatch.setattr(requests.adapters.HTTPAdapter, "send", send)
    client = storage.Client(project="example-project", credentials=Credentials("x"))
    real = provider(bucket_client=client)
    real.bucket_facts = bench.cloud.bucket_facts  # type: ignore[method-assign]
    real.list_jobs = list  # type: ignore[assignment, method-assign]
    ledger = Ledger(bench.folder / "state")
    lifecycle = Lifecycle(bench.config, ledger, bench.table, real, bench.clock)
    began = bench.clock.now()
    with pytest.raises(JobNotCreated):
        lifecycle.submit(bench.request(), bench.out())
    assert len(sends) > answers
    assert real.hurried is False
    assert bench.clock.now() - began < 60


def test_the_first_call_gives_up_soon_without_a_network(monkeypatch: pytest.MonkeyPatch) -> None:
    """Through the real storage client and sign-in, with every HTTP send replaced."""
    waited: list[float] = []
    now = [1000.0]

    def sleep(seconds: float) -> None:
        waited.append(seconds)
        now[0] += seconds

    def send(*args: Any, **kwargs: Any) -> None:
        raise requests.ConnectionError("no route to host")

    monkeypatch.setattr(time, "sleep", sleep)
    monkeypatch.setattr(time, "monotonic", lambda: now[0])
    monkeypatch.setattr(requests.adapters.HTTPAdapter, "send", send)
    synthetic = Credentials(
        None, refresh_token="x", token_uri="https://example.com", client_id="x", client_secret="x"
    )
    client = storage.Client(project="example-project", credentials=synthetic)
    with pytest.raises(ProviderAmbiguous):
        provider(bucket_client=client).bucket_facts()
    assert sum(waited) <= FIRST_CALL_S
