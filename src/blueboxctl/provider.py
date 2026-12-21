"""The narrow contract between the run lifecycle and the cloud.

There is one real implementation (``gcp.py``) and one simulator (``simulator/``), which the
tests and ``--simulate`` share. This exists for those two, not to support a second cloud.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Protocol

TOOL_LABEL = "blueboxctl"
MAX_LOG_LINES = 2000  # shown by `logs`
EXECUTION_TOKEN = "x1"  # noqa: S105 - a public name suffix, not a secret


def job_name(run_id: str) -> str:
    return f"bluebox-{run_id}"


def execution_name(run_id: str) -> str:
    """The provider names the execution after the job and its start token."""
    return f"{job_name(run_id)}-{EXECUTION_TOKEN}"


def run_prefix(run_id: str) -> str:
    return f"runs/{run_id}/"


def labels(run_id: str, install_id: str, spec_hash: str) -> dict[str, str]:
    return {
        "managed-by": TOOL_LABEL,
        "bluebox-install": install_id,
        "bluebox-run": run_id,
        "bluebox-spec": spec_hash[:40],  # label values stop at 63 characters
    }


@dataclass(frozen=True)
class JobSpec:
    name: str
    labels: dict[str, str]
    image: str
    worker_identity: str
    cpu: int
    memory_mib: int
    tasks: int
    provider_timeout_s: int
    bucket: str
    prefix: str
    input_volume_mib: int
    work_volume_mib: int
    network: str = "none"  # "internet" only if the configuration's [workload] allows it
    # (name, secret ID, version): references only. The job mounts each one for the runner.
    secrets: tuple[tuple[str, str, str], ...] = ()
    # "any-sandbox-user" only if the configuration says so and there are secrets.
    secret_delivery: str = "script-user"  # noqa: S105 - a mode's name, not a value


NETWORK_LABEL = "bluebox-network"


def job_labels(spec: JobSpec) -> dict[str, str]:
    """The labels sent on the job and on its executions.

    A job that opts in to network access also says so in a label, for audit and to match the
    job, and perhaps billing data, with the run. It names the access only ("internet"), never
    anything about secrets. A default job has none: its labels stay exactly ``spec.labels``,
    as in v0.2.0. The caller cannot set this label: names that start with "bluebox" are the
    tool's own.
    """
    if spec.network == "none":
        return dict(spec.labels)
    return dict(spec.labels) | {NETWORK_LABEL: spec.network}


@dataclass(frozen=True)
class JobView:
    name: str
    labels: dict[str, str]
    launch_error: str | None = None
    etag: str = ""


@dataclass(frozen=True)
class TaskView:
    index: int
    started_unix: float | None
    completed_unix: float | None
    exit_code: int | None
    retried: int


@dataclass(frozen=True)
class ExecutionView:
    name: str
    state: str  # pending, running, succeeded, failed or cancelled
    created_unix: float | None = None
    started_unix: float | None = None
    completed_unix: float | None = None
    retried: int = 0
    message: str = ""
    tasks: tuple[TaskView, ...] = field(default=())
    # The provider reports that the execution failed before any task started, but has not
    # ended it: it stays "pending" and does not end by itself at its time limit.
    start_failed: bool = False

    @property
    def active(self) -> bool:
        return self.state in ("pending", "running")


def never_started(execution: ExecutionView) -> bool:
    """Nothing of it has started or ended, as far as the provider says. It may still start."""
    return (
        execution.state == "pending"
        and execution.started_unix is None
        and execution.completed_unix is None
        and not execution.tasks
        and not execution.retried
    )


@dataclass(frozen=True)
class ObjectView:
    name: str
    size: int
    generation: int


@dataclass(frozen=True)
class LogLine:
    """One log entry of the script's output. None where the provider did not say."""

    text: str
    timestamp: str | None = None  # UTC, ISO 8601
    insert_id: str | None = None
    task_index: int | None = None


@dataclass(frozen=True)
class BucketFacts:
    location: str
    soft_delete_seconds: int
    public_access_blocked: bool
    expires_after_days: int | None
    versioned: bool = False


class Provider(Protocol):
    """Reads return None for "not found". Failures raise the errors in errors.py.

    ``log_entries`` returns the newest lines in time order: one more than ``MAX_LOG_LINES``
    if there are older ones that it leaves out. ``logs`` is the same, as text only.

    While ``hurried`` is true, file calls give up soon when the network is gone.
    """

    hurried: bool

    def bucket_facts(self) -> BucketFacts: ...
    def list_jobs(self) -> list[JobView]: ...
    def get_job(self, name: str) -> JobView | None: ...
    def create_job(self, spec: JobSpec) -> None: ...
    def delete_job(self, job: JobView) -> None: ...
    def get_execution(self, job: str, execution: str) -> ExecutionView | None: ...
    def cancel_execution(self, job: str, execution: str) -> None: ...
    def list_objects(self, prefix: str) -> list[ObjectView]: ...
    def upload(self, name: str, data: bytes) -> None: ...
    def download(self, item: ObjectView) -> bytes: ...
    def delete_object(self, item: ObjectView) -> None: ...
    def logs(self, job: str, execution: str) -> list[str]: ...
    def log_entries(self, job: str, execution: str) -> list[LogLine]: ...
