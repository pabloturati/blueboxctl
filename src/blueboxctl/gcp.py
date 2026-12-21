"""The only module that talks to Google Cloud.

Request builders are plain functions so that tests can check them without a client.
Facts marked UNVERIFIED need a live run; see docs/provider-assumptions.md.
"""

from __future__ import annotations

import json
import os
import re
from collections.abc import Iterator, Mapping
from contextlib import contextmanager
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any

from google.api import launch_stage_pb2  # type: ignore[import-untyped]
from google.api_core import exceptions as api
from google.auth import exceptions as auth
from google.cloud import logging_v2, run_v2, storage  # type: ignore[attr-defined]
from google.cloud.storage.retry import DEFAULT_RETRY  # type: ignore[import-untyped]
from google.protobuf import duration_pb2
from google.protobuf.json_format import MessageToDict
from requests import exceptions as http

from .config import (
    HARD_MAX_CPU,
    HARD_MAX_MEMORY_MIB,
    HARD_MAX_TASKS,
    HARD_MAX_TIMEOUT_S,
    LABEL_KEY,
    LABEL_VALUE,
    MAX_LABELS,
    MAX_SECRETS,
    NETWORKS,
    RESERVED_LABELS,
    RUNNER_MARGIN_S,
    SCRIPT_USER,
    SECRET_DELIVERIES,
    SECRET_ID,
    SECRET_NAME,
    Config,
)
from .errors import (
    AlreadyExists,
    InvalidInput,
    ProviderAmbiguous,
    ProviderAuthError,
    ProviderError,
    StateRefused,
)
from .provider import (
    EXECUTION_TOKEN,
    MAX_LOG_LINES,
    TOOL_LABEL,
    BucketFacts,
    ExecutionView,
    JobSpec,
    JobView,
    LogLine,
    ObjectView,
    TaskView,
    job_labels,
    job_name,
    run_prefix,
)
from .runner import (
    DELIVERY_OPTION,
    HOST_INPUT,
    HOST_WORK,
    INPUT_VOLUME,
    NETWORK_OPTION,
    SECRET_FILE,
    SECRETS_HOST,
    TEMPLATE,
    WORK_VOLUME,
)

if TYPE_CHECKING:
    from google.auth.credentials import Credentials

TIMEOUT_S = 30.0
# The bucket check is the first call of a run. Without a network it should fail soon.
FIRST_CALL_S = 10.0
INPUT_MOUNT = "/bluebox/in"
OUTPUT_MOUNT = "/bluebox/out"
SCOPE = "https://www.googleapis.com/auth/cloud-platform"
# Read by the client libraries. Each can send requests, with the access token, elsewhere.
REDIRECTS = (
    "STORAGE_EMULATOR_HOST",
    "API_ENDPOINT_OVERRIDE",
    "API_VERSION_OVERRIDE",
    "GOOGLE_CLOUD_UNIVERSE_DOMAIN",
)
QUOTA_PROJECT = "GOOGLE_CLOUD_QUOTA_PROJECT"
SECRET_MODE = 0o400  # read by the runner only; it copies the value for the sandbox


@contextmanager
def translated() -> Iterator[None]:
    """Map client errors to "did not happen", "may have happened" or "no access"."""
    try:
        yield
    except (api.AlreadyExists, api.PreconditionFailed, api.Conflict) as error:
        raise AlreadyExists("already_exists", type(error).__name__) from error
    except auth.TransportError as error:  # no network; it says nothing about the sign-in
        raise ProviderAmbiguous("provider_unclear", type(error).__name__) from error
    except (auth.GoogleAuthError, api.Unauthenticated, api.Unauthorized) as error:
        raise ProviderAuthError(
            "auth_failed", "Google credentials are missing or expired; sign in again"
        ) from error
    except (api.ServerError, api.RetryError, api.TooManyRequests, api.Cancelled) as error:
        raise ProviderAmbiguous("provider_unclear", type(error).__name__) from error
    except api.FailedPrecondition as error:
        # A refusal because of the resource's state, such as a cancellation of an execution
        # that cannot be cancelled. Told apart by its type only; the message is the same.
        raise StateRefused("provider_rejected", type(error).__name__) from error
    except api.GoogleAPICallError as error:
        # A definite refusal. Only the type: messages can hold identifiers.
        raise ProviderError("provider_rejected", type(error).__name__) from error
    except (http.RequestException, api.GoogleAPIError, OSError) as error:
        raise ProviderAmbiguous("provider_unclear", type(error).__name__) from error


def runner_arguments(network: str, delivery: str = SCRIPT_USER) -> list[str]:
    """The runner's command line. These modes are part of the job, not of the bucket.

    Each is added only when it is not the default, so a default job is as it always was.
    """
    arguments = ["-I", f"{INPUT_MOUNT}/runner.py", INPUT_MOUNT, OUTPUT_MOUNT]
    if network != "none":
        arguments += [NETWORK_OPTION, network]
    if delivery != SCRIPT_USER:
        arguments += [DELIVERY_OPTION, delivery]
    return arguments


def build_job(spec: JobSpec) -> run_v2.Job:
    """The complete job. Retries, timeout, mounts and the sandbox are always explicit.

    The bucket is mounted for the trusted runner only. The script runs in a container
    made from the sandbox template, which is given the two in-memory volumes at launch.
    Requested secrets are mounted for the runner too, by reference, one volume each.
    """

    def mount(name: str, folder: str, read_only: bool) -> run_v2.Volume:
        return run_v2.Volume(
            name=name,
            gcs=run_v2.GCSVolumeSource(
                bucket=spec.bucket,
                read_only=read_only,
                mount_options=[f"only-dir={spec.prefix}{folder}"],
            ),
        )

    def memory(name: str, size_mib: int) -> run_v2.Volume:
        return run_v2.Volume(
            name=name,
            empty_dir=run_v2.EmptyDirVolumeSource(
                medium=run_v2.EmptyDirVolumeSource.Medium.MEMORY, size_limit=f"{size_mib}Mi"
            ),
        )

    container = run_v2.Container(
        image=spec.image,
        sandbox_launcher=True,
        command=["python3"],
        args=runner_arguments(spec.network, spec.secret_delivery),
        resources=run_v2.ResourceRequirements(
            limits={"cpu": str(spec.cpu), "memory": f"{spec.memory_mib}Mi"}
        ),
        volume_mounts=[
            run_v2.VolumeMount(name="in", mount_path=INPUT_MOUNT),
            run_v2.VolumeMount(name="out", mount_path=OUTPUT_MOUNT),
            run_v2.VolumeMount(name=INPUT_VOLUME, mount_path=HOST_INPUT),
            run_v2.VolumeMount(name=WORK_VOLUME, mount_path=HOST_WORK),
            *(
                run_v2.VolumeMount(name=f"secret-{name}", mount_path=f"{SECRETS_HOST}/{name}")
                for name, _, _ in spec.secrets
            ),
        ],
    )
    secrets = [
        run_v2.Volume(
            name=f"secret-{name}",
            secret=run_v2.SecretVolumeSource(
                secret=secret,  # in the job's own project
                items=[run_v2.VersionToPath(path=SECRET_FILE, version=version, mode=SECRET_MODE)],
            ),
        )
        for name, secret, version in spec.secrets
    ]
    return run_v2.Job(
        labels=job_labels(spec),
        launch_stage=launch_stage_pb2.BETA,
        start_execution_token=EXECUTION_TOKEN,
        template=run_v2.ExecutionTemplate(
            labels=job_labels(spec),
            parallelism=spec.tasks,
            task_count=spec.tasks,
            template=run_v2.TaskTemplate(
                containers=[container],
                sandboxes=run_v2.SandboxConfiguration(
                    templates=[run_v2.SandboxTemplate(name=TEMPLATE, image=spec.image)]
                ),
                volumes=[
                    mount("in", "in", True),
                    mount("out", "out", False),
                    memory(INPUT_VOLUME, spec.input_volume_mib),
                    memory(WORK_VOLUME, spec.work_volume_mib),
                    *secrets,
                ],
                max_retries=0,
                timeout=duration_pb2.Duration(seconds=spec.provider_timeout_s),
                service_account=spec.worker_identity,
                execution_environment=run_v2.ExecutionEnvironment.EXECUTION_ENVIRONMENT_GEN2,
            ),
        ),
    )


def expected_job(spec: JobSpec) -> dict[str, Any]:
    """The only job that may be sent, written out apart from ``build_job``."""

    def bucket(folder: str) -> dict[str, Any]:
        return {"bucket": spec.bucket, "mount_options": [f"only-dir={spec.prefix}{folder}"]}

    def memory(size_mib: int) -> dict[str, Any]:
        return {"medium": "MEMORY", "size_limit": f"{size_mib}Mi"}

    task = {
        "containers": [
            {
                "image": spec.image,
                "sandbox_launcher": True,
                "command": ["python3"],
                "args": ["-I", "/bluebox/in/runner.py", "/bluebox/in", "/bluebox/out"]
                + ([] if spec.network == "none" else ["--network", spec.network])
                + (
                    []
                    if spec.secret_delivery == SCRIPT_USER
                    else ["--secret-delivery", spec.secret_delivery]
                ),
                "resources": {
                    "limits": {"cpu": str(spec.cpu), "memory": f"{spec.memory_mib}Mi"},
                },
                "volume_mounts": [
                    {"name": "in", "mount_path": "/bluebox/in"},
                    {"name": "out", "mount_path": "/bluebox/out"},
                    {"name": "sandbox-input", "mount_path": "/bluebox/sandbox-input"},
                    {"name": "sandbox-work", "mount_path": "/bluebox/sandbox-work"},
                ]
                + [
                    {"name": f"secret-{name}", "mount_path": f"/bluebox/secrets/{name}"}
                    for name, _, _ in spec.secrets
                ],
            }
        ],
        "sandboxes": {"templates": [{"name": "script", "image": spec.image}]},
        "volumes": [
            {"name": "in", "gcs": bucket("in") | {"read_only": True}},
            {"name": "out", "gcs": bucket("out")},
            {"name": "sandbox-input", "empty_dir": memory(spec.input_volume_mib)},
            {"name": "sandbox-work", "empty_dir": memory(spec.work_volume_mib)},
        ]
        + [
            {
                "name": f"secret-{name}",
                "secret": {
                    "secret": secret,
                    "items": [{"path": "value", "version": version, "mode": 0o400}],
                },
            }
            for name, secret, version in spec.secrets
        ],
        "max_retries": 0,
        "timeout": f"{spec.provider_timeout_s}s",
        "service_account": spec.worker_identity,
        "execution_environment": "EXECUTION_ENVIRONMENT_GEN2",
    }
    # Written out here too, apart from job_labels: only a job with opt-in access has it.
    sent = spec.labels | ({} if spec.network == "none" else {"bluebox-network": spec.network})
    return {
        "labels": sent,
        "launch_stage": "BETA",
        "start_execution_token": "x1",
        "template": {
            "labels": sent,
            "parallelism": spec.tasks,
            "task_count": spec.tasks,
            "template": task,
        },
    }


def check_job(job: run_v2.Job, spec: JobSpec) -> None:
    """Last look at the built request: exactly the expected fields, and nothing else.

    An unset or extra field is refused too. The provider would read an unset
    ``max_retries`` as 3, and an unset ``parallelism`` as "as many as possible".
    """
    run_id = spec.labels.get("bluebox-run", "")
    tool = ("managed-by", "bluebox-install", "bluebox-run", "bluebox-spec")
    caller = {key: value for key, value in spec.labels.items() if key not in tool}
    allowed = (
        spec.labels.get("managed-by") == TOOL_LABEL
        and len(caller) <= MAX_LABELS
        and all(
            LABEL_KEY.fullmatch(key)
            and LABEL_VALUE.fullmatch(value)
            and not key.startswith(RESERVED_LABELS)
            for key, value in caller.items()
        )
        and 1 <= spec.tasks <= HARD_MAX_TASKS
        and 1 <= spec.cpu <= HARD_MAX_CPU
        and 1 <= spec.memory_mib <= HARD_MAX_MEMORY_MIB
        and 1 <= spec.provider_timeout_s <= HARD_MAX_TIMEOUT_S + RUNNER_MARGIN_S
        and spec.network in NETWORKS
        and spec.secret_delivery in SECRET_DELIVERIES
        and (spec.secret_delivery == SCRIPT_USER or bool(spec.secrets))
        and len(spec.secrets) <= MAX_SECRETS
        and len({name for name, _, _ in spec.secrets}) == len(spec.secrets)
        and all(
            SECRET_NAME.fullmatch(name)
            and SECRET_ID.fullmatch(secret)
            and re.fullmatch(r"[1-9][0-9]{0,9}", version)
            for name, secret, version in spec.secrets
        )
        and re.fullmatch(r"[^@]+@sha256:[0-9a-f]{64}", spec.image)
        and spec.name == job_name(run_id)
        and spec.prefix == run_prefix(run_id)
    )
    # Only fields that are set appear here.
    built = MessageToDict(run_v2.Job.pb(job), preserving_proto_field_name=True)
    if not allowed or built != expected_job(spec):
        raise ProviderError(
            "unsafe_job", "the built job does not match the request; it was not sent"
        )


def _unix(stamp: Any) -> float | None:
    return float(stamp.timestamp()) if stamp else None


def execution_state(execution: run_v2.Execution) -> str:
    """Reduce the provider's counters and conditions to one word."""
    if not execution.completion_time:
        return "running" if execution.start_time or execution.running_count else "pending"
    reasons = {condition.execution_reason for condition in execution.conditions}
    if execution.cancelled_count or run_v2.Condition.ExecutionReason.CANCELLED in reasons:
        return "cancelled"
    # Anything short of "every task succeeded" counts as failed.
    if execution.task_count and execution.succeeded_count == execution.task_count:
        return "succeeded"
    return "failed"


def start_failed(execution: run_v2.Execution) -> bool:
    """The provider failed the execution before any task started, and has not ended it.

    Seen once live: a secret that the worker could not read left the execution with no start
    and no completion time, every task count unset, and its "Completed" condition false, with
    the reason in its message, for more than 20 minutes. That this API shows that condition as
    CONDITION_FAILED is UNVERIFIED (P9). If it does not, this is never true, and the run is
    still recognised when the provider refuses to cancel it (P10).
    """
    counts = (
        execution.running_count,
        execution.succeeded_count,
        execution.failed_count,
        execution.cancelled_count,
        execution.retried_count,
    )
    if execution.start_time or execution.completion_time or any(counts):
        return False
    return any(
        condition.type_ == "Completed"
        and condition.state == run_v2.Condition.State.CONDITION_FAILED
        for condition in execution.conditions
    )


def view_execution(execution: run_v2.Execution, tasks: list[run_v2.Task]) -> ExecutionView:
    messages = [condition.message for condition in execution.conditions if condition.message]
    return ExecutionView(
        name=execution.name.rsplit("/", 1)[-1],
        state=execution_state(execution),
        created_unix=_unix(execution.create_time),
        started_unix=_unix(execution.start_time),
        completed_unix=_unix(execution.completion_time),
        retried=execution.retried_count,
        message=" | ".join(messages),
        tasks=tuple(
            TaskView(
                index=task.index,
                started_unix=_unix(task.start_time),
                completed_unix=_unix(task.completion_time),
                exit_code=task.last_attempt_result.exit_code if task.completion_time else None,
                retried=task.retried,
            )
            for task in sorted(tasks, key=lambda item: item.index)
        ),
        start_failed=start_failed(execution),
    )


def view_job(job: run_v2.Job) -> JobView:
    condition = job.terminal_condition
    failed = condition.state == run_v2.Condition.State.CONDITION_FAILED
    started = bool(job.latest_created_execution.name)
    return JobView(
        name=job.name.rsplit("/", 1)[-1],
        labels=dict(job.labels),
        launch_error=(condition.message or "launch failed") if failed and not started else None,
        etag=job.etag,
    )


def bucket_expiry_days(rules: list[dict[str, Any]]) -> int | None:
    """The shortest delete-by-age rule that certainly covers ``runs/``."""
    ages = []
    for rule in rules:
        condition = rule.get("condition", {})
        if rule.get("action", {}).get("type") != "Delete" or "age" not in condition:
            continue
        if set(condition) - {"age", "matchesPrefix"}:
            continue  # extra conditions could stop it from applying
        prefixes = condition.get("matchesPrefix")
        if prefixes is None or any("runs/".startswith(prefix) for prefix in prefixes):
            ages.append(int(condition["age"]))
    return min(ages) if ages else None


def require_sandbox_support() -> None:
    """Refuse an old client library before anything is sent, not halfway through."""
    supported = hasattr(run_v2, "SandboxConfiguration") and (
        "sandbox_launcher" in run_v2.Container.meta.fields
        and "sandboxes" in run_v2.TaskTemplate.meta.fields
    )
    if not supported:
        raise ProviderError(
            "sandbox_unsupported", "the installed google-cloud-run has no sandbox support"
        )


class GoogleProvider:
    hurried = False

    def __init__(
        self,
        config: Config,
        *,
        jobs: run_v2.JobsClient,
        executions: run_v2.ExecutionsClient,
        tasks: run_v2.TasksClient,
        bucket_client: storage.Client,
        log_client: logging_v2.Client,
    ) -> None:
        self.config = config
        self.jobs = jobs
        self.executions = executions
        self.tasks = tasks
        self.storage = bucket_client
        self.log_client = log_client
        self.parent = f"projects/{config.project}/locations/{config.region}"

    def _job(self, name: str) -> str:
        return f"{self.parent}/jobs/{name}"

    def _execution(self, job: str, execution: str) -> str:
        return f"{self._job(job)}/executions/{execution}"

    def _patience(self) -> dict[str, Any]:
        """Time limits for a file call. The library keeps trying for two minutes by default."""
        if not self.hurried:
            return {"timeout": TIMEOUT_S}
        # A short limit to connect; an answer may still take its time after a large upload.
        retry = DEFAULT_RETRY.with_timeout(FIRST_CALL_S)
        return {"timeout": (FIRST_CALL_S, TIMEOUT_S), "retry": retry}

    def bucket_facts(self) -> BucketFacts:
        with translated():
            bucket = self.storage.get_bucket(
                self.config.bucket,
                timeout=FIRST_CALL_S,
                retry=DEFAULT_RETRY.with_timeout(FIRST_CALL_S),
            )
            return BucketFacts(
                location=bucket.location,
                soft_delete_seconds=int(bucket.soft_delete_policy.retention_duration_seconds or 0),
                public_access_blocked=(
                    bucket.iam_configuration.public_access_prevention == "enforced"
                ),
                expires_after_days=bucket_expiry_days([dict(r) for r in bucket.lifecycle_rules]),
                versioned=bool(bucket.versioning_enabled),
            )

    def list_jobs(self) -> list[JobView]:
        with translated():
            request = run_v2.ListJobsRequest(parent=self.parent)
            found = [view_job(job) for job in self.jobs.list_jobs(request, timeout=TIMEOUT_S)]
        return [job for job in found if job.labels.get("managed-by") == TOOL_LABEL]

    def get_job(self, name: str) -> JobView | None:
        with translated():
            try:
                return view_job(self.jobs.get_job(name=self._job(name), timeout=TIMEOUT_S))
            except api.NotFound:
                return None

    def create_job(self, spec: JobSpec) -> None:
        """Send the create call exactly once. No client retry, and no waiting here."""
        job = build_job(spec)
        check_job(job, spec)
        config = self.config
        delivery = config.workload.secret_delivery if spec.secrets else SCRIPT_USER
        configured = (
            config.image,
            config.worker_identity,
            config.bucket,
            config.workload.network,
            delivery,
        )
        allowed = {(item.name, item.secret, item.version) for item in config.workload.secrets}
        found = (spec.image, spec.worker_identity, spec.bucket, spec.network, spec.secret_delivery)
        if found != configured or not set(spec.secrets) <= allowed:
            raise ProviderError(
                "unsafe_job", "the job does not match the configuration; it was not sent"
            )
        with translated():
            self.jobs.create_job(
                run_v2.CreateJobRequest(parent=self.parent, job=job, job_id=spec.name),
                retry=None,
                timeout=TIMEOUT_S,
            )

    def delete_job(self, job: JobView) -> None:
        """The etag makes this fail if the job changed since it was checked."""
        with translated():
            try:
                self.jobs.delete_job(
                    run_v2.DeleteJobRequest(name=self._job(job.name), etag=job.etag),
                    timeout=TIMEOUT_S,
                )
            except api.NotFound:
                return

    def get_execution(self, job: str, execution: str) -> ExecutionView | None:
        with translated():
            name = self._execution(job, execution)
            try:
                found = self.executions.get_execution(name=name, timeout=TIMEOUT_S)
            except api.NotFound:
                return None
            tasks = []
            if found.completion_time:  # per-task times only matter at the end
                tasks = list(self.tasks.list_tasks(parent=name, timeout=TIMEOUT_S))
            return view_execution(found, tasks)

    def cancel_execution(self, job: str, execution: str) -> None:
        with translated():
            self.executions.cancel_execution(
                name=self._execution(job, execution), timeout=TIMEOUT_S
            )

    def list_objects(self, prefix: str) -> list[ObjectView]:
        with translated():
            blobs = self.storage.list_blobs(self.config.bucket, prefix=prefix, **self._patience())
            return [ObjectView(blob.name, blob.size or 0, blob.generation) for blob in blobs]

    def upload(self, name: str, data: bytes) -> None:
        with translated():
            blob = self.storage.bucket(self.config.bucket).blob(name)
            blob.upload_from_string(
                data,
                content_type="application/octet-stream",
                if_generation_match=0,
                **self._patience(),
            )

    def download(self, item: ObjectView) -> bytes:
        with translated():
            blob = self.storage.bucket(self.config.bucket).blob(item.name)
            # end is inclusive: never read more than the listed size.
            if item.size == 0:
                return b""
            data: bytes = blob.download_as_bytes(
                end=item.size - 1, if_generation_match=item.generation, **self._patience()
            )
            return data

    def delete_object(self, item: ObjectView) -> None:
        with translated():
            blob = self.storage.bucket(self.config.bucket).blob(item.name)
            try:
                blob.delete(if_generation_match=item.generation, **self._patience())
            except api.NotFound:
                return

    def logs(self, job: str, execution: str) -> list[str]:
        return [line.text for line in self.log_entries(job, execution)]

    def log_entries(self, job: str, execution: str) -> list[LogLine]:
        logs = f"projects/{self.config.project}/logs/run.googleapis.com%2F"
        query = (
            'resource.type="cloud_run_job" '
            f'AND resource.labels.job_name="{job}" '
            f'AND labels."run.googleapis.com/execution_name"="{execution}" '
            # Only what the container printed. Google's audit entries for the same job hold
            # the email and network address of whoever ran the command (seen live).
            f'AND logName=("{logs}stdout" OR "{logs}stderr")'
        )
        with translated():
            entries = self.log_client.list_entries(  # type: ignore[no-untyped-call]
                resource_names=[f"projects/{self.config.project}"],
                filter_=query,
                order_by="timestamp desc",  # a failure is explained at the end
                max_results=MAX_LOG_LINES + 1,
            )
            lines = [log_line(entry) for entry in entries]
            return lines[::-1]


def _whole(value: Any) -> Any:
    """Cloud Logging keeps every JSON number as a double: give whole ones back as integers."""
    if isinstance(value, float) and value.is_integer() and abs(value) <= 2**53:
        return int(value)
    if isinstance(value, Mapping):
        return {str(key): _whole(item) for key, item in value.items()}
    if isinstance(value, list | tuple):
        return [_whole(item) for item in value]
    return value


def payload_text(payload: Any) -> str:
    """A line as the script printed it, as near as the provider allows.

    A line that was one JSON object may be stored parsed (``jsonPayload``). It is given back
    as JSON, with sorted keys, never as Python's own notation. UNVERIFIED live (P5).
    """
    if isinstance(payload, str):
        return payload
    if isinstance(payload, Mapping):
        try:
            return json.dumps(_whole(payload), sort_keys=True, allow_nan=False)
        except (TypeError, ValueError):
            pass
    return str(payload)


def log_line(entry: Any) -> LogLine:
    """Text, time, entry ID and task number. Anything odd is left out, never guessed."""
    stamp = getattr(entry, "timestamp", None)
    when = None
    if isinstance(stamp, datetime) and stamp.tzinfo is not None:
        when = stamp.astimezone(UTC).isoformat().replace("+00:00", "Z")
    insert_id = getattr(entry, "insert_id", None)
    labels = getattr(entry, "labels", None)
    task = labels.get("run.googleapis.com/task_index") if isinstance(labels, Mapping) else None
    return LogLine(
        text=payload_text(getattr(entry, "payload", None)),
        timestamp=when,
        insert_id=insert_id if isinstance(insert_id, str) and len(insert_id) <= 200 else None,
        task_index=int(task)
        if isinstance(task, str) and re.fullmatch(r"[0-9]{1,5}", task)
        else None,
    )


def refuse_redirects(config: Config) -> None:
    """The client libraries read more from the environment than this tool wants."""
    found = [name for name in REDIRECTS if os.environ.get(name)]
    if os.environ.get(QUOTA_PROJECT, "") not in ("", config.project):
        found.append(QUOTA_PROJECT)
    if found:
        raise InvalidInput(
            "unsafe_environment",
            f"{', '.join(found)} would send requests somewhere else; unset it first",
        )


def connect(config: Config) -> GoogleProvider:
    """Build real clients from application default credentials. Makes no API call itself.

    The project always comes from the configuration file, never from the environment.
    """
    if os.environ.get("BLUEBOX_OFFLINE"):
        raise ProviderError("offline", "BLUEBOX_OFFLINE is set; no cloud client was created")
    require_sandbox_support()
    refuse_redirects(config)
    import google.auth
    from google.auth import impersonated_credentials

    with translated():
        credentials: Credentials
        credentials, _ = google.auth.default(scopes=[SCOPE])
        if config.submitter_identity:
            credentials = impersonated_credentials.Credentials(  # type: ignore[no-untyped-call]
                source_credentials=credentials,
                target_principal=config.submitter_identity,
                target_scopes=[SCOPE],
                lifetime=3600,
            )
        return GoogleProvider(
            config,
            jobs=run_v2.JobsClient(credentials=credentials),
            executions=run_v2.ExecutionsClient(credentials=credentials),
            tasks=run_v2.TasksClient(credentials=credentials),
            bucket_client=storage.Client(project=config.project, credentials=credentials),
            log_client=logging_v2.Client(  # type: ignore[no-untyped-call]
                project=config.project, credentials=credentials
            ),
        )
