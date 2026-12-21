"""Submit, watch, collect and clean up one run.

Two rules shape this module:

1. A create call that might have worked is never sent again. The run is looked up by
   its exact name, and stays "uncertain" until evidence or time settles it.
2. The workload result and the cleanup result are separate facts.
"""

from __future__ import annotations

import contextlib
import fcntl
import hashlib
import json
import os
import shutil
import tempfile
import time
from collections.abc import Callable, Iterator
from datetime import UTC, date, datetime
from decimal import Decimal
from pathlib import Path
from typing import Any, ParamSpec, TypeVar

from . import __version__, results
from .config import (
    ANY_SANDBOX_USER,
    ISOLATION,
    SCRIPT_USER,
    SHUTDOWN_S,
    START_WINDOW_S,
    STARTUP_ALLOWANCE_S,
    Config,
    Request,
    policy_version,
    run_totals,
    settings_parts,
    settings_version,
)
from .errors import (
    EXIT_CANCELLED,
    EXIT_CLEANUP,
    EXIT_NOT_SUBMITTED,
    EXIT_OK,
    EXIT_TIMED_OUT,
    EXIT_UNCERTAIN,
    EXIT_WORKLOAD_FAILED,
    AlreadyExists,
    BlueBoxError,
    Cancelled,
    CancelledWithLeftovers,
    InvalidInput,
    JobNotCreated,
    NotSubmitted,
    PolicyRefused,
    ProviderAmbiguous,
    ProviderAuthError,
    ProviderError,
    RunNotFound,
    StartRefused,
    StateRefused,
    Uncertain,
)
from .estimate import MIN_BILLED_S, Estimate, Prices, check_run_limit, estimate, load_prices
from .ledger import Ledger, Record
from .provider import (
    TOOL_LABEL,
    ExecutionView,
    JobSpec,
    JobView,
    ObjectView,
    Provider,
    execution_name,
    job_name,
    labels,
    never_started,
    run_prefix,
)

P = ParamSpec("P")
T = TypeVar("T")

POLL_S = 2.0
READ_ATTEMPTS = 5
HURRIED_ATTEMPTS = 2  # before a job exists, giving up early costs little
MAX_BACKOFF_S = 30.0
MISSING_POLLS = 5
REFUSED_CANCEL_LOOKS = 3
WATCH_SLACK_S = 120  # beyond the provider limit, before calling the state uncertain
# How long an execution that the provider reports as unable to start is watched, from when
# this tool first saw it so, before the watch stops and says so. It deletes nothing.
START_REFUSED_WAIT_S = 120
PAUSE_NOTICE_S = 30  # a gap between the wall clock and the steady clock: the computer slept
MAX_PROVIDER_MESSAGE = 300  # characters of the provider's own message that are kept
MAX_LOG_BYTES = 1024 * 1024
SPEC_FILE = "in/spec.json"
RUNNER_PATH = Path(__file__).with_name("runner.py")


class Clock:
    """Wall time, a monotonic timer and sleep. Tests replace it."""

    def now(self) -> float:
        return time.time()

    def monotonic(self) -> float:
        return time.monotonic()

    def sleep(self, seconds: float) -> None:
        time.sleep(seconds)


SIMULATED = "sim"  # run IDs of the simulator start with this, real ones with "r"


def is_simulated(run_id: str) -> bool:
    return run_id.startswith(SIMULATED)


def make_run_id(config: Config, key: str) -> str:
    """The same key in the same place always gives the same name, even without a ledger.

    The name stops a second start only while the job or files exist. After a verified
    cleanup, only the ledger still knows that the work was done.
    """
    text = f"{config.project}|{config.region}|{key}"
    prefix = SIMULATED if config.simulated else "r"
    return prefix + hashlib.sha256(text.encode()).hexdigest()[:12]


def _holds_exactly(folder: Path, wanted: dict[str, dict[str, Any]]) -> bool:
    """Read the files back: these names with these hashes, and nothing else."""
    if folder.is_symlink() or not folder.is_dir():
        return False
    entries = [path for path in folder.rglob("*") if path.is_symlink() or not path.is_dir()]
    if len(entries) != len(wanted) or any(path.is_symlink() for path in entries):
        return False
    for label, item in wanted.items():
        path = folder / label
        if not path.is_file() or path.stat().st_size != item["size"]:
            return False
        with path.open("rb") as handle:
            if hashlib.file_digest(handle, "sha256").hexdigest() != item["sha256"]:
                return False
    return True


def _check_writable(target: Path) -> None:
    """Refuse before anything is sent if the output folder clearly cannot be made later."""
    parent = target.parent
    while not parent.exists():
        parent = parent.parent
    if not parent.is_dir() or not os.access(parent, os.W_OK | os.X_OK):
        raise InvalidInput("output_not_writable", f"{target} cannot be created in {parent}")


def _flush(folder: Path, *, disk: bool = False) -> None:
    """Make new names in a folder survive a power loss, as far as the file system allows."""
    with contextlib.suppress(OSError):
        handle = os.open(folder, os.O_RDONLY)
        try:
            os.fsync(handle)
            # On a Mac, fsync does not empty the disk's own cache. This does, for everything.
            if disk and (full := getattr(fcntl, "F_FULLFSYNC", None)):
                fcntl.fcntl(handle, full)
        finally:
            os.close(handle)


def _may_compute(job: JobView, execution: ExecutionView | None) -> bool:
    """A job that failed to launch has no execution and never gets one."""
    return execution.active if execution else job.launch_error is None


def _failed_cleanup(error: BlueBoxError) -> dict[str, str]:
    return {"status": "failed", "reason": error.code, "message": error.message}


def _watch_limit(record: Record) -> float:
    """After this, the provider must have ended the run, even if it started late."""
    allowed: float = record.data["not_after_unix"] + record.data["provider_timeout_s"]
    return allowed + SHUTDOWN_S + WATCH_SLACK_S


def _iso(unix: float | None) -> str | None:
    return None if unix is None else datetime.fromtimestamp(unix, UTC).isoformat()


def _moment(unix: float) -> str:
    """A time for a message, to the second."""
    return datetime.fromtimestamp(unix, UTC).isoformat(timespec="seconds").replace("+00:00", "Z")


def _provider_words(text: str) -> str:
    """The provider's own message, on one line and within the usual length."""
    return " ".join(text.split())[:MAX_PROVIDER_MESSAGE]


def start_refused_since(record: Record) -> float | None:
    """When this tool first saw the provider report that the run's execution cannot start.

    None unless the last look still showed it so.
    """
    seen = (record.data.get("observed") or {}).get("start_refused_since")
    try:
        return datetime.fromisoformat(seen).timestamp() if isinstance(seen, str) else None
    except ValueError:
        return None


# What the script may reach. A record from an older version has none of it, which was true.
# Secrets appear by name only: never a value, and not even the reference.
NO_ACCESS: dict[str, Any] = {"network": "none", "secrets": []}


def access(request: Request) -> dict[str, Any]:
    found = {"network": request.network, "secrets": [item.name for item in request.secrets]}
    if request.secrets:  # only then: a default run's record and report stay as they were
        found["secret_delivery"] = request.secret_delivery
    return found


def access_warnings(request: Request) -> list[str]:
    warnings = ["workload_network_internet"] if request.network == "internet" else []
    warnings += ["workload_secrets"] if request.secrets else []
    if request.secrets and request.secret_delivery == ANY_SANDBOX_USER:
        warnings.append("workload_secrets_any_sandbox_user")
    return warnings


class Lifecycle:
    def __init__(
        self,
        config: Config,
        ledger: Ledger,
        price_table: dict[str, Any],
        provider: Provider | None = None,
        clock: Clock | None = None,
        progress: Callable[[str], None] = lambda text: None,
    ) -> None:
        self.config = config
        self.ledger = ledger
        self.price_table = price_table
        self._provider = provider
        self.clock = clock or Clock()
        self.progress = progress
        self._attempts = READ_ATTEMPTS
        self._may_cancel_again = False  # one more cancellation for each `cancel` command

    @property
    def provider(self) -> Provider:
        if self._provider is None:
            raise RuntimeError("this command must not reach a provider")
        return self._provider

    # --- planning: no provider access -------------------------------------------------

    def price(self, request: Request) -> Estimate:
        """Also the first check of custody and pinned settings, before any client is made."""
        self.ledger.check_custody()
        self.ledger.check_settings(settings_version(self.config), settings_parts(self.config))
        today: date = datetime.fromtimestamp(self.clock.now(), UTC).date()
        prices: Prices = load_prices(
            self.price_table, self.config.region, today, self.config.policy.price_max_age_days
        )
        result = estimate(request, prices)
        check_run_limit(request, result)
        return result

    def plan(self, request: Request) -> dict[str, Any]:
        result = self.price(request)
        today = self.ledger.reserved_today(self.clock.now())
        limit = self.config.policy.max_estimated_cost_per_day_usd
        if today + result.total > limit:
            raise PolicyRefused(
                "daily_limit",
                f"today's estimates ${today} plus ${result.total} pass the limit ${limit}",
            )
        return {
            "schema_version": 1,
            "project": self.config.project,
            "region": self.config.region,
            "image": self.config.image,
            "uploads": [
                {"name": item.name, "bytes": len(item.data), "sha256": item.sha256}
                for item in (request.script, *request.inputs)
            ],
            "tasks": request.tasks,
            "cpu": request.cpu,
            "memory_mib": request.memory_mib,
            "script_timeout_s": request.timeout_s,
            "provider_timeout_s": request.provider_timeout_s,
            "max_retries": 0,
            "parallelism": request.tasks,
            "totals": run_totals(request),
            "isolation": ISOLATION,
            "estimate": result.to_json(),
            "reserved_today_usd": str(today),
            "submitter_identity": self.config.submitter_identity,
            "access": access(request),
            "labels": dict(request.labels),
            "warnings": ([] if self.config.submitter_identity else ["no_submitter_identity"])
            + access_warnings(request),
        }

    # --- the right run in the right place -----------------------------------------------

    def known(self, run_id: str) -> Record:
        """A run from the ledger, only if this configuration is where it was created."""
        record = self.ledger.get(run_id)
        self._require_same_place(record)
        return record

    def _elsewhere(self, record: Record) -> list[str]:
        places = ("project", "region", "bucket")
        return [key for key in places if record.data.get(key) != getattr(self.config, key)]

    def _require_same_place(self, record: Record) -> None:
        """In another project, "not found" would look like a verified cleanup."""
        if wrong := self._elsewhere(record):
            raise InvalidInput(
                "wrong_configuration",
                f"run {record.run_id} belongs to another {' and '.join(wrong)} than this "
                f"configuration ({record.data.get('project')}, {record.data.get('region')}, "
                f"{record.data.get('bucket')}); pass the --config it was submitted with",
            )

    # --- provider reads ---------------------------------------------------------------

    def _read(self, call: Callable[P, T], *args: P.args, **kwargs: P.kwargs) -> T:
        """Reads are safe to repeat. Credential errors are not worth repeating.

        Every provider call has a time limit of its own (gcp.py), so a connection that died,
        for example while the computer slept, ends in ``ProviderAmbiguous``. This asks a few
        more times, and says so each time, then gives up. Nothing is written in between.
        """
        for attempt in range(self._attempts):
            try:
                return call(*args, **kwargs)
            except ProviderAmbiguous as error:
                if attempt == self._attempts - 1:
                    raise
                pause = min(MAX_BACKOFF_S, 2.0**attempt)
                self.progress(
                    f"no clear answer from the provider ({_provider_words(error.message)}); "
                    f"asking again in {pause:g} s (attempt {attempt + 2} of {self._attempts})"
                )
                self.clock.sleep(pause)
        raise AssertionError("unreachable")

    @contextlib.contextmanager
    def _hurry(self) -> Iterator[None]:
        """While no job exists, nothing runs and nothing can be lost: do not wait for long."""
        self._attempts, self.provider.hurried = HURRIED_ATTEMPTS, True
        try:
            yield
        finally:
            self._attempts, self.provider.hurried = READ_ATTEMPTS, False

    def _owned(self, job: JobView, record: Record) -> bool:
        wanted = labels(record.run_id, self.ledger.install_id, record.spec_hash)
        return job.name == job_name(record.run_id) and all(
            job.labels.get(key) == value for key, value in wanted.items()
        )

    def _find_owned_job(self, record: Record) -> JobView | None:
        self._require_same_place(record)
        job = self._read(self.provider.get_job, job_name(record.run_id))
        if job is not None and not self._owned(job, record):
            raise Uncertain(
                "foreign_job", f"{job.name} exists but does not carry this run's labels"
            )
        return job

    # --- submission ---------------------------------------------------------------------

    def _check_bucket(self) -> None:
        facts = self._read(self.provider.bucket_facts)
        problems = []
        if facts.location.lower() != self.config.region:
            problems.append(f"it is in {facts.location}, not {self.config.region}")
        if facts.soft_delete_seconds:
            problems.append("soft delete is on, so deleted files keep billing")
        if facts.versioned:
            problems.append("object versioning is on, so deleted files are kept as old versions")
        if not facts.public_access_blocked:
            problems.append("public access is not blocked")
        if facts.expires_after_days is None or facts.expires_after_days > 2:
            problems.append("it has no rule that deletes files under runs/ within 2 days")
        if problems:
            raise PolicyRefused("unsafe_bucket", "the bucket is not safe: " + "; ".join(problems))

    def _check_remote_slots(self, run_id: str) -> None:
        """A second look for runs from other machines. It can race; the ledger cannot."""
        active = []
        for job in self._read(self.provider.list_jobs):
            other = job.labels.get("bluebox-run", "")
            if job.labels.get("managed-by") != TOOL_LABEL or other == run_id:
                continue
            execution = self._read(
                self.provider.get_execution,
                job.name,
                execution_name(other),
            )
            if _may_compute(job, execution):
                active.append(job.name)
        if len(active) >= self.config.policy.max_active_runs:
            raise PolicyRefused(
                "too_many_active_remote", f"the project already has {len(active)} active runs"
            )

    def _spec_files(self, record: Record, request: Request) -> dict[str, bytes]:
        files = {f"script/{request.script.name}": request.script.data}
        files |= {f"inputs/{item.name}": item.data for item in request.inputs}
        spec = {
            "schema_version": 1,
            "run_id": record.run_id,
            "install_id": self.ledger.install_id,
            "spec_hash": record.spec_hash,
            "script": f"script/{request.script.name}",
            "files": {name: hashlib.sha256(data).hexdigest() for name, data in files.items()},
            "task_count": request.tasks,
            "timeout_s": request.timeout_s,
            "not_after_unix": record.data["not_after_unix"],
            "max_output_bytes": request.max_output_bytes,
            "max_files": results.MAX_FILES,
            "max_log_bytes": MAX_LOG_BYTES,
            "provider_stop_test": request.provider_stop_test,
        }
        if request.network != "none":
            spec["network"] = request.network  # the runner checks it against the job
        if request.secrets:  # names only; the runner checks them against the job's mounts
            spec["secrets"] = [item.name for item in request.secrets]
            if request.secret_delivery != SCRIPT_USER:  # also on the job's command line
                spec["secret_delivery"] = request.secret_delivery
        files["runner.py"] = RUNNER_PATH.read_bytes()
        uploads = {f"in/{name}": data for name, data in files.items()}
        uploads[SPEC_FILE] = json.dumps(spec, sort_keys=True).encode()
        uploads["out/.keep"] = b""  # the output mount needs an existing folder
        return uploads

    def _upload(self, record: Record, request: Request) -> None:
        """Claim the run's folder with its specification, then upload the rest.

        Every upload carries a "must not exist" condition, so nothing is overwritten.
        """
        prefix = run_prefix(record.run_id)
        files = self._spec_files(record, request)
        self._upload_one(f"{prefix}{SPEC_FILE}", files.pop(SPEC_FILE))
        self.ledger.update(record.run_id, claimed=True)
        for name, data in files.items():
            self._stop_if_cancelled(record.run_id)
            self._upload_one(prefix + name, data)

    def _stop_if_cancelled(self, run_id: str) -> None:
        if self.ledger.get(run_id).data.get("cancel_requested"):
            raise Cancelled("cancelled_before_submit", "cancelled before a job was created")

    def _upload_one(self, name: str, data: bytes) -> None:
        try:
            self._read(self.provider.upload, name, data)
            return
        except AlreadyExists:
            pass
        # Either our own earlier attempt, or somebody else's run with the same key.
        for item in self._read(self.provider.list_objects, name):
            same_size = item.name == name and item.size == len(data)
            if same_size and self._read(self.provider.download, item) == data:
                return
        raise PolicyRefused(
            "run_exists_elsewhere",
            "a run with this key exists in the project but not in this ledger; "
            "use `blueboxctl reconcile` to see it",
        )

    def submit(self, request: Request, out_dir: Path | None = None) -> Record:
        result = self.price(request)
        run_id = make_run_id(self.config, request.key)
        spec_hash = request.spec_hash(self.config)
        target = (out_dir or Path("out") / run_id).absolute()
        known = self.ledger.find(run_id)
        if (known is None or known.state == "voided") and target.exists():
            raise InvalidInput("output_exists", f"{target} already exists")
        if known is None or known.state == "voided":
            _check_writable(target)
        now = self.clock.now()
        record, _ = self.ledger.reserve(
            run_id,
            spec_hash,
            result.total,
            now,
            {
                "project": self.config.project,
                "region": self.config.region,
                "bucket": self.config.bucket,
                "out_dir": str(target),
                "tasks": request.tasks,
                "cpu": request.cpu,
                "memory_mib": request.memory_mib,
                "script_timeout_s": request.timeout_s,
                "provider_timeout_s": request.provider_timeout_s,
                "max_output_bytes": request.max_output_bytes,
                "not_after_unix": now + START_WINDOW_S,
                # The ledger changes this if a voided attempt with this key left files behind.
                "uploads": "none",
                "estimate": result.to_json(),
                "policy_version": policy_version(self.config.policy),
                # Both are checked by the ledger itself for every new run, if it is pinned
                # or bound; an older version writes neither, and is refused there.
                "settings_version": settings_version(self.config),
                "ledger_id": self.ledger.install_id,
                "tool_version": __version__,
                "access": access(request),
                "labels": dict(request.labels),
                "idempotency_key": request.key,
                "warnings": [],
                "timings": {},
            },
            max_active=self.config.policy.max_active_runs,
            max_day=self.config.policy.max_estimated_cost_per_day_usd,
        )
        with self.ledger.run_lock(run_id):
            record = self.ledger.get(run_id)
            if record.spec_hash != spec_hash:  # voided and reserved again in the meantime
                raise InvalidInput(
                    "key_reused", "this idempotency key now belongs to a different request"
                )
            if record.state != "prepared":
                return self._settle_submission(record)
            return self._submit_prepared(record, request)

    def _submit_prepared(self, record: Record, request: Request) -> Record:
        run_id = record.run_id
        began = self.clock.monotonic()
        try:
            if self.clock.now() > record.data["not_after_unix"]:
                raise PolicyRefused("start_window_passed", "this request is too old; use a new key")
            with self._hurry():
                self._check_bucket()
                self._check_remote_slots(run_id)
                self.progress("uploading")
                # Written before the first upload, so that a crash cannot hide one.
                record = self.ledger.update(run_id, uploads="possible")
                self._upload(record, request)
            # A job created too late can only refuse to start, and bills its minimum.
            if self.clock.now() > record.data["not_after_unix"] - STARTUP_ALLOWANCE_S:
                raise PolicyRefused(
                    "start_window_passed",
                    "the uploads took too long, so no job was created; run the command again",
                )
            # A cancel that comes later waits for this lock, and then stops the job.
            self._stop_if_cancelled(run_id)
        except (PolicyRefused, ProviderError, Cancelled) as error:
            # No create call was sent, so nothing can be running.
            self._abandon(record, error.code)
            if isinstance(error, ProviderError):
                raise no_job(error, self.ledger.get(run_id)) from error
            if isinstance(error, Cancelled) and cleanup_failed(self.ledger.get(run_id)):
                raise CancelledWithLeftovers(
                    "cancelled_files_left",
                    f"{error.message}, but uploaded files may remain; "
                    f"use `blueboxctl reconcile {run_id}` to delete them",
                ) from error
            raise
        spec = JobSpec(
            name=job_name(run_id),
            # The tool's labels win; the caller's cannot use those names anyway.
            labels=dict(request.labels) | labels(run_id, self.ledger.install_id, record.spec_hash),
            image=self.config.image,
            worker_identity=self.config.worker_identity,
            cpu=request.cpu,
            memory_mib=request.memory_mib,
            tasks=request.tasks,
            provider_timeout_s=request.provider_timeout_s,
            bucket=self.config.bucket,
            prefix=run_prefix(run_id),
            input_volume_mib=request.input_volume_mib,
            work_volume_mib=request.work_volume_mib,
            network=request.network,
            secrets=tuple((item.name, item.secret, item.version) for item in request.secrets),
            secret_delivery=request.secret_delivery,
        )
        # Written before the call: after a crash here, the run is treated as maybe sent.
        record = self.ledger.update(run_id, "submitting", submitted_unix=self.clock.now())
        self.progress("creating the job")
        try:
            self.provider.create_job(spec)
        except AlreadyExists:
            return self._settle_submission(record)
        except (ProviderAmbiguous, ProviderAuthError):
            return self._settle_submission(record)
        except ProviderError as error:
            self._abandon(record, error.code)
            raise no_job(error, self.ledger.get(run_id)) from error
        timings = {"submit_ms": round((self.clock.monotonic() - began) * 1000)}
        return self.ledger.update(run_id, "pending", timings=timings)

    def _settle_submission(self, record: Record) -> Record:
        """Decide what an unclear submission became. Never sends the create call again."""
        if record.state not in ("submitting", "submit_unknown"):
            return record
        record = self.ledger.update(record.run_id, "submit_unknown")
        for attempt in range(3):
            if self._find_owned_job(record) is not None:
                return self.ledger.update(record.run_id, "pending")
            if attempt < 2:
                self.clock.sleep(2.0 * (attempt + 1))
        raise Uncertain(
            "submission_unknown",
            f"run {record.run_id} may or may not have started; nothing was sent again",
        )

    def _abandon(self, record: Record, reason: str) -> None:
        """Remove uploads of a run that never became a job, then free its slot."""
        if reason == "cancelled_before_submit":
            self.ledger.update(
                record.run_id,
                workload={"status": "cancelled", "category": reason, "exit_code": None},
            )
        try:
            if not nothing_sent(record):
                with self._hurry():
                    self._delete_files(record)
        except (ProviderError, Uncertain) as error:
            reason += "; uploaded files may remain until the bucket rule deletes them"
            self.ledger.update(record.run_id, cleanup=_failed_cleanup(error))
        self.ledger.void(record.run_id, reason)

    # --- watching -----------------------------------------------------------------------

    def refresh(self, record: Record) -> tuple[Record, ExecutionView | None, JobView | None]:
        """Read the provider once and store what was seen."""
        self._require_same_place(record)
        job = self._find_owned_job(record)
        execution = None
        if job is not None:
            execution = self._read(
                self.provider.get_execution, job.name, execution_name(record.run_id)
            )
        if execution is not None:
            state = record.state
            if execution.active and state in ("submit_unknown", "submitting", "pending", "running"):
                state = execution.state
            # The two reads took time. A newer state in the ledger wins over this one.
            record = self.ledger.update(
                record.run_id,
                state,
                expected=record.state,
                observed=self._observe(record, execution),
            )
        return record, execution, job

    def _observe(self, record: Record, execution: ExecutionView) -> dict[str, Any]:
        """Provider timestamps, and a usage figure derived from them. Not a bill."""
        seconds: float | None = 0.0
        for task in execution.tasks:
            if seconds is None or task.started_unix is None or task.completed_unix is None:
                seconds = None
                break
            seconds += max(MIN_BILLED_S, task.completed_unix - task.started_unix)
        if len(execution.tasks) != record.data["tasks"]:
            seconds = None
        refused: dict[str, Any] = {}
        if execution.start_failed and never_started(execution):
            # Only while it is so; the first time this tool saw it is carried over.
            before = (record.data.get("observed") or {}).get("start_refused_since")
            refused["start_refused_since"] = before or _iso(self.clock.now())
        return refused | {
            "provider_state": execution.state,
            "provider_message": execution.message[:300],
            "created_at": _iso(execution.created_unix),
            "started_at": _iso(execution.started_unix),
            "completed_at": _iso(execution.completed_unix),
            "retried": execution.retried,
            "tasks": [
                {
                    "index": task.index,
                    "started_at": _iso(task.started_unix),
                    "completed_at": _iso(task.completed_unix),
                    "exit_code": task.exit_code,
                    "retried": task.retried,
                }
                for task in execution.tasks
            ],
            "approx_billable_task_seconds": None if seconds is None else round(seconds, 1),
            # Only known once the execution has ended.
            "concurrency": None
            if execution.active
            else results.concurrency(execution, record.data["tasks"]),
            "startup_s": None
            if execution.active
            else results.startup(execution, record.data["tasks"]),
        }

    def wait(self, record: Record) -> tuple[Record, ExecutionView | None, JobView | None]:
        """Poll until the execution ends. Gives up as uncertain, never as finished.

        An execution that the provider reports as unable to start may never end. Once that has
        been seen for ``START_REFUSED_WAIT_S``, this stops with ``StartRefused``.
        """
        limit = _watch_limit(record)
        if record.data.get("cancel_requested"):
            # A late cancel still gets the time to see the execution end.
            limit = max(limit, self.clock.now() + SHUTDOWN_S + WATCH_SLACK_S)
        shown = ""
        missing = 0
        wall, steady = self.clock.now(), self.clock.monotonic()
        while True:
            record, execution, job = self.refresh(record)
            if record.data.get("cancel_requested"):
                record = self._send_cancel(record, execution)
            if execution is not None and not execution.active:
                return record, execution, job
            if execution is None and job is not None and job.launch_error:
                return record, None, job
            # One "not found" proves nothing. Several in a row mean the job is gone.
            missing = missing + 1 if job is None else 0
            if missing >= MISSING_POLLS:
                return record, None, None
            state = execution.state if execution else "pending"
            since = start_refused_since(record) if execution is not None else None
            label = "not started; the provider reports that it cannot start" if since else state
            if label != shown:
                self.progress(label)
                shown = label
            if since is not None and self.clock.now() - since >= START_REFUSED_WAIT_S:
                assert execution is not None
                raise self._start_refused(record, execution)
            if self.clock.now() > limit:
                raise Uncertain(
                    "watch_limit", f"run {record.run_id} is still {state} past its time limit"
                )
            self.clock.sleep(POLL_S)
            # The steady clock stands still while the computer sleeps; the wall clock does not.
            before, wall, steady = (wall, steady), self.clock.now(), self.clock.monotonic()
            if (paused := (wall - before[0]) - (steady - before[1])) > PAUSE_NOTICE_S:
                self.progress(
                    f"this computer seems to have been asleep or paused for about {paused:.0f} s; "
                    "the cloud run was not affected; looking at it again"
                )

    def _start_refused(
        self, record: Record, execution: ExecutionView, *, cancel_refused: bool = False
    ) -> StartRefused:
        """Say what the provider reported, and how the run is settled. Changes nothing."""
        run_id = record.run_id
        seen = (
            "the provider refused to cancel it because of its state (FailedPrecondition)"
            if cancel_refused
            else "the provider reports that it failed to start"
        )
        why = _provider_words(execution.message)
        text = (
            f"run {run_id} has not started, and {seen}"
            + (f": {why}" if why else "")
            + ". The script has not run, and the provider may never end this execution by "
            "itself. Nothing was deleted. "
        )
        until = record.data["not_after_unix"]
        settle = f"`blueboxctl cancel {run_id}` deletes its job and files and settles it"
        if self.clock.now() > until:
            text += settle
        else:
            text += f"After {_moment(until)}, when its start window has closed, {settle}"
        return StartRefused("start_refused", text, cancel_refused=cancel_refused)

    def _send_cancel(self, record: Record, execution: ExecutionView | None) -> Record:
        if execution is None or not execution.active:
            return record
        sent_before = bool(record.data.get("cancel_sent"))
        if sent_before and not self._may_cancel_again:
            return record
        job = job_name(record.run_id)
        try:
            self._read(self.provider.cancel_execution, job, execution.name)
        except AlreadyExists:
            # Seen live: with two `cancel` commands at once, the provider answers the
            # second with a conflict ("Aborted"). That is not a failure, but it does not
            # prove that a cancellation was applied either: the next poll looks again, and
            # sends it again if the execution is still active.
            self.progress("the provider reported a conflict; checking again")
            if sent_before:
                self._may_cancel_again = False
            return record
        except (ProviderAmbiguous, ProviderAuthError):
            raise
        except ProviderError as error:
            # The execution may have ended a moment ago, or another command's cancellation is
            # stopping it, which that command may not have written down yet.
            for attempt in range(REFUSED_CANCEL_LOOKS):
                if attempt:
                    self.clock.sleep(POLL_S)
                record, execution, found = self.refresh(self.ledger.get(record.run_id))
                ended = execution is not None and not execution.active
                # `record.done`: another command has settled it meanwhile.
                if ended or record.done or record.data.get("cancel_sent"):
                    self._may_cancel_again = False
                    self.progress("the provider refused: the run is already stopping or ended")
                    return record
                if found is None:
                    # Its job is not listed: another command may be settling it. The watch
                    # looks again, and only several such answers in a row count as gone.
                    self.progress("the provider refused, and the run's job is not listed now")
                    return record
            # Refused because of its state, while nothing of it has started: the provider will
            # not cancel it, and has not started it. See _withdraw for how it is settled.
            if isinstance(error, StateRefused) and execution and never_started(execution):
                raise self._start_refused(record, execution, cancel_refused=True) from error
            raise
        self._may_cancel_again = False
        self.progress("cancellation sent")
        state = "cancelling" if record.state in ("pending", "running") else record.state
        return self.ledger.update(
            record.run_id, state, expected=record.state, cancel_requested=True, cancel_sent=True
        )

    # --- finishing ----------------------------------------------------------------------

    def finish(self, run_id: str) -> Record:
        """Wait, collect, clean up. Safe to call again, and from several processes."""
        record = self.known(run_id)
        if record.done:
            return record
        if record.state == "prepared":
            raise Uncertain(
                "not_submitted",
                f"run {run_id} is not submitted: another command is still preparing it, or was "
                "interrupted",
            )
        if record.state in ("submitting", "submit_unknown"):
            with self.ledger.run_lock(run_id):
                record = self._settle_submission(self.ledger.get(run_id))
        if outlived(record):
            with self.ledger.run_lock(run_id):
                record = self._reopen(self.ledger.get(run_id))
        # A run recorded as never started had its job seen gone first (_withdraw): there is
        # nothing to watch or collect, only its files to clean up, as an interrupted
        # settlement would have done.
        if record.state not in ("collected", "cleaning", "cleanup_failed") and not withdrawn(
            record
        ):
            record, execution, job = self.wait(record)
            with self.ledger.run_lock(run_id):
                record = self.ledger.get(run_id)
                # Another command may have recorded it as never started meanwhile, and then
                # been stopped before its cleanup: that record stands, and is cleaned up below.
                if record.state not in (
                    "collected", "cleaning", "cleanup_failed", "closed",
                ) and not withdrawn(record):  # fmt: skip
                    record = self._collect(record, execution, job)
        if record.state == "held":
            return record
        with self.ledger.run_lock(run_id):
            return self._clean(self.ledger.get(run_id))

    def _load_results(self, record: Record) -> tuple[dict[int, dict[str, Any]], list[str]]:
        """Valid results by task, and everything in the output folder that they do not explain."""
        self._require_same_place(record)
        prefix = run_prefix(record.run_id) + "out/"
        listed = {item.name: item for item in self._read(self.provider.list_objects, prefix)}
        loaded: dict[int, dict[str, Any]] = {}
        problems = []
        for index in range(record.data["tasks"]):
            item = listed.get(f"{prefix}task-{index}/result.json")
            if item is None:
                continue
            try:
                if item.size > results.MAX_RESULT_BYTES:
                    raise results.BadResult("the result file is too large")
                raw = self._read(self.provider.download, item)
                loaded[index] = results.parse_result(
                    raw,
                    run_id=record.run_id,
                    spec_hash=record.spec_hash,
                    index=index,
                    count=record.data["tasks"],
                    max_bytes=record.data["max_output_bytes"],
                )
            except results.BadResult as error:
                problems.append(f"task {index}: {error}")
        known = {f"{prefix}.keep"}
        for index in range(record.data["tasks"]):
            known |= {f"{prefix}task-{index}/{name}" for name in ("result.json", "started")}
            found = loaded.get(index, {"files": []})["files"]
            known |= {f"{prefix}task-{index}/files/{item['path']}" for item in found}
        # A name that ends with "/" only marks a folder; the bucket mount may create these.
        extra = sorted(name for name in listed if name not in known and not name.endswith("/"))
        if extra:
            problems.append(
                f"no valid result lists {extra[0].removeprefix(prefix)}"
                + (f" and {len(extra) - 1} more" if len(extra) > 1 else "")
            )
        return loaded, problems

    def _collect(
        self, record: Record, execution: ExecutionView | None, job: JobView | None
    ) -> Record:
        self.progress("collecting outputs")
        began = self.clock.monotonic()
        loaded, problems = self._load_results(record)
        verdict = results.judge(
            loaded,
            count=record.data["tasks"],
            execution=execution,
            provider_timeout_s=record.data["provider_timeout_s"],
            cancel_requested=bool(record.data.get("cancel_requested")),
        )
        if execution is None and not loaded and job is not None and job.launch_error:
            verdict.status, verdict.category = "failed", "launch_failed"
        if problems:
            verdict.status, verdict.category = "unknown", "result_invalid"
        files, file_problems = self._download(record, loaded)
        problems += file_problems
        timings = record.data["timings"] | {
            "transfer_ms": round((self.clock.monotonic() - began) * 1000)
        }
        # Anything that cannot be explained is kept for a person to look at.
        held = bool(problems) or verdict.status == "unknown"
        return self.ledger.update(
            record.run_id,
            "held" if held else "collected",
            timings=timings,
            warnings=sorted(
                verdict.warnings
                + results.concurrency_warnings(
                    (record.data.get("observed") or {}).get("concurrency"), record.data["tasks"]
                )
            ),
            workload={
                "status": verdict.status,
                "category": verdict.category,
                "exit_code": verdict.exit_code,
                "tasks_expected": record.data["tasks"],
                "tasks_with_valid_result": len(loaded),
                "tasks": [
                    {
                        "index": index,
                        "status": item["status"],
                        "reason": item.get("reason"),
                        "exit_code": item["exit_code"],
                        "attempt": item["attempt"],
                        "script_ms": item["script_ms"],
                        "log_truncated": item.get("log_truncated"),
                        "environment": item.get("environment"),
                        "sandbox": item.get("sandbox"),
                    }
                    # Only from runs with opt-in access: what the sandbox's own part saw.
                    | {key: item[key] for key in results.ACCESS_FACTS if key in item}
                    for index, item in sorted(loaded.items())
                ],
            },
            outputs={
                # False without a problem if a task legitimately left no result, for example
                # because it was cancelled, stopped by the provider or never launched.
                "verified": not problems and len(loaded) == record.data["tasks"],
                "files": files,
                "directory": record.data["out_dir"] if files else None,
                "problems": problems,
            },
        )

    def _download(self, record: Record, loaded: dict[int, dict[str, Any]]) -> tuple[int, list[str]]:
        """Fetch the listed files into a private side folder, check them, then move it."""
        wanted = {
            f"task-{index}/{item['path']}": item
            for index in sorted(loaded)
            for item in loaded[index]["files"]
        }
        if not wanted:
            return 0, []
        if results.collide(list(wanted)):
            return 0, ["two outputs would be one file on a disk that ignores upper and lower case"]
        target = Path(record.data["out_dir"])
        try:
            if target.exists():
                # An earlier command may have stopped right after it moved the folder here.
                if _holds_exactly(target, wanted):
                    return len(wanted), []
                return 0, [f"{target} already exists; nothing was overwritten"]
            target.parent.mkdir(parents=True, exist_ok=True)
            # A new name each time, and private. If this process is killed, the folder stays:
            # nothing here ever deletes a folder that it did not create itself.
            side = Path(tempfile.mkdtemp(prefix=".bluebox-partial-", dir=target.parent))
            try:
                if problems := self._fill(side, record, wanted):
                    return 0, problems
                if not _holds_exactly(side, wanted):
                    return 0, ["the files on this disk do not match what was downloaded"]
                side.rename(target)
                _flush(target.parent, disk=True)
            finally:
                shutil.rmtree(side, ignore_errors=True)  # gone already if it was moved
        except OSError as error:
            reason = error.strerror or type(error).__name__
            return 0, [f"the outputs cannot be saved in {target.parent}: {reason}"]
        return len(wanted), []

    def _fill(self, side: Path, record: Record, wanted: dict[str, dict[str, Any]]) -> list[str]:
        """Download into ``side``, for the user only. Written to disk before it returns."""
        prefix = run_prefix(record.run_id) + "out/"
        listed = {item.name: item for item in self._read(self.provider.list_objects, prefix)}
        problems = []
        folders = {side}
        for label, item in wanted.items():
            task, _, path = label.partition("/")
            found = listed.get(f"{prefix}{task}/files/{path}")
            if found is None or found.size != item["size"]:
                problems.append(f"{label} is missing or has the wrong size")
                continue
            data = self._read(self.provider.download, found)
            if hashlib.sha256(data).hexdigest() != item["sha256"]:
                problems.append(f"{label} does not match its hash")
                continue
            folder = side
            for part in label.split("/")[:-1]:
                folder /= part
                folder.mkdir(mode=0o700, exist_ok=True)
                folders.add(folder)
            flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL
            with os.fdopen(os.open(side / label, flags, 0o600), "wb") as handle:
                handle.write(data)
                handle.flush()
                os.fsync(handle.fileno())
        for folder in folders:
            _flush(folder)
        return problems

    # --- cleanup ------------------------------------------------------------------------

    def _owned_files(self, record: Record) -> list[ObjectView]:
        self._require_same_place(record)
        prefix = run_prefix(record.run_id)
        items = self._read(self.provider.list_objects, prefix)
        if items:
            spec = self._read_spec(record.run_id, items)
            mine = spec is not None and spec.get("install_id") == self.ledger.install_id
            if not mine and (spec is not None or not record.data.get("claimed")):
                raise Uncertain("foreign_files", f"files under {prefix} belong to another run")
        return items

    def _delete_files(self, record: Record) -> None:
        """Delete this run's folder. The specification goes last, as proof of ownership."""
        prefix = run_prefix(record.run_id)
        spec_name = prefix + SPEC_FILE
        items = self._owned_files(record)
        if not items:
            return
        items.sort(key=lambda item: item.name == spec_name)
        for item in items:
            if not item.name.startswith(prefix):  # never trust a listing blindly
                raise Uncertain("foreign_object", "the provider listed a file outside this run")
            self._read(self.provider.delete_object, item)
        if self._read(self.provider.list_objects, prefix):
            raise ProviderAmbiguous("files_remain", "some files are still listed")

    def _delete_job(self, record: Record, *, unstarted: bool = False) -> None:
        """Delete the run's job, only once its execution was seen to end.

        With ``unstarted``, only while its execution has never started instead: see _withdraw.
        """
        job = self._find_owned_job(record)
        if job is None and unstarted:
            # The settlement saw the job a moment ago, under the run's lock. One "not found"
            # proves nothing, and the run must not be recorded as settled while it may exist.
            raise Uncertain(
                "job_not_seen",
                f"run {record.run_id}: its job was not found just before the deletion; nothing "
                f"was deleted or recorded. Run `blueboxctl cancel {record.run_id}` again",
            )
        if job is None:
            return
        execution = self._read(self.provider.get_execution, job.name, execution_name(record.run_id))
        if unstarted and (execution is None or not never_started(execution)):
            raise Uncertain(
                "start_changed",
                f"run {record.run_id} changed while it was being settled; nothing was deleted. "
                f"Run `blueboxctl cancel {record.run_id}` again",
            )
        if not unstarted and execution is not None and execution.active:
            raise Uncertain("still_active", "the execution is still active; nothing was deleted")
        self._read(self.provider.delete_job, job)
        for attempt in range(READ_ATTEMPTS):
            if self._read(self.provider.get_job, job.name) is None:
                return
            self.clock.sleep(min(MAX_BACKOFF_S, 2.0**attempt))
        raise ProviderAmbiguous("job_remains", "the job is still listed after deletion")

    def _clean(self, record: Record, *, discard: bool = False) -> Record:
        if record.done or (record.state == "held" and not discard):
            return record
        self.progress("cleaning up")
        began = self.clock.monotonic()
        record = self.ledger.update(record.run_id, "cleaning")
        try:
            self._delete_job(record)
            self._delete_files(record)
        except (ProviderError, Uncertain) as error:
            return self.ledger.update(
                record.run_id,
                "cleanup_failed",
                cleanup=_failed_cleanup(error),
            )
        timings = record.data["timings"] | {
            "cleanup_ms": round((self.clock.monotonic() - began) * 1000)
        }
        return self.ledger.update(
            record.run_id,
            "closed",
            timings=timings,
            cleanup={
                "status": "verified",
                "checked_at": _iso(self.clock.now()),
                "deleted": ["job", "files"],
                "not_deleted": ["log entries (they expire with the project's retention)"],
            },
        )

    # --- commands on existing runs ------------------------------------------------------

    def cancel(self, run_id: str) -> Record:
        """Stop the run if its compute may be active, whatever the tool's own state says."""
        record = self.known(run_id)
        if record.done and may_compute(record):
            record = self._look_again(record)
        settled = record.state in ("held", "collected", "cleaning", "cleanup_failed")
        if not may_compute(record) and record.state != "prepared":
            return record if record.done or settled else self.finish(run_id)
        # Stored first, so that a command that is preparing this run sees it.
        record = self.ledger.update(run_id, cancel_requested=True)
        self._may_cancel_again = True
        try:
            if record.state == "prepared":
                with self.ledger.run_lock(run_id):
                    record = self.ledger.get(run_id)
                    if record.state == "prepared":  # nobody is working on it
                        self._abandon(record, "cancelled_before_submit")
                        return self.ledger.get(run_id)
            elif record.state in ("collected", "cleaning", "cleanup_failed"):
                self.wait(record)  # this stops it; `finish` then only cleans up
            return self.finish(run_id)
        except StartRefused as refused:
            return self._withdraw(run_id, refused)

    def _withdraw(self, run_id: str, refused: StartRefused) -> Record:
        """Settle a run whose execution the provider never started, and says it cannot start.

        Such an execution cannot be cancelled and may never end, so the run would keep its
        slot for ever. Its job is deleted while the run still holds the slot, and only if all
        of these hold just before: the provider shows no start, no end and no task of it; it
        reported the failed start, or refused the cancellation because of the execution's
        state; the start window has closed, so a runner that started now would refuse to start
        the script; and no runner has left anything in the run's output folder. If the run has
        moved on instead, it is followed as usual. Otherwise nothing is deleted.

        The record says what is known: the script never ran, and no task time was seen. The
        reservation is kept, as for any submitted run: only billing data can show the cost.
        """
        with self.ledger.run_lock(run_id):
            record, execution, job = self.refresh(self._reopen(self.ledger.get(run_id)))
            evidence = execution is not None and (execution.start_failed or refused.cancel_refused)
            if (
                record.state in ("pending", "running", "cancelling")
                and job is not None
                and execution is not None
                and never_started(execution)
                and evidence
            ):
                if self.clock.now() <= record.data["not_after_unix"]:
                    raise self._start_refused(
                        record, execution, cancel_refused=refused.cancel_refused
                    )
                outputs = run_prefix(run_id) + "out/"
                left = [
                    item.name.removeprefix(outputs)
                    for item in self._owned_files(record)
                    if item.name.startswith(outputs)
                    and item.name != f"{outputs}.keep"
                    and not item.name.endswith("/")
                ]
                if left:
                    raise Uncertain(
                        "runner_started",
                        f"run {run_id} shows no start at the provider, but its output folder "
                        f"holds {left[0]}: a runner has started. Nothing was deleted; "
                        f"`blueboxctl fetch {run_id}` follows it",
                    )
                self.progress("the provider never started this run; deleting its job")
                self._delete_job(record, unstarted=True)
                # The job is gone, and with it the execution: only now is the record changed.
                record = self.ledger.update(
                    run_id,
                    workload={
                        "status": "failed",
                        "category": "start_refused",
                        "exit_code": None,
                        "tasks_expected": record.data["tasks"],
                        "tasks_with_valid_result": 0,
                        "tasks": [],
                    },
                    outputs={"verified": False, "files": 0, "directory": None, "problems": []},
                    warnings=sorted({*record.data.get("warnings", []), "start_refused"}),
                )
                return self._clean(record)
        # Another command has moved it on, or the provider now shows something else.
        return self.finish(run_id)

    def _reopen(self, record: Record) -> Record:
        """Undo a never-started record that its job outlived. Needs the run's lock.

        An earlier development version could record a run as never started after a single
        "not found" for its job, while the job still existed; its cleanup then found the
        execution still there, and the run stopped holding its slot. Such a run takes its slot
        back and is followed again as a submitted run: `cancel` settles it on fresh evidence,
        as for any run that the provider never started, and a job that is really gone is
        handled as any lost job. The reservation never changed. Nothing is deleted here.
        """
        if not outlived(record):
            return record
        self.progress("this run was recorded as never started, but its job was still there")
        stale = ("workload", "outputs", "cleanup")
        data = {key: value for key, value in record.data.items() if key not in stale}
        data["warnings"] = [item for item in data.get("warnings", []) if item != "start_refused"]
        return self.ledger.reopen(record, data)

    def reconcile(self, run_id: str, *, discard: bool = False) -> Record:
        """Settle one named run that this ledger knows."""
        record = self.known(run_id)
        if record.done:
            record = self._look_again(record)
            if record.done:
                return record
        if record.state == "prepared":
            with self.ledger.run_lock(run_id):
                record = self.ledger.get(run_id)
                if record.state == "prepared":
                    self._abandon(record, "never_submitted")
            return self.ledger.get(run_id)
        if discard and record.state in ("held", "pending", "running", "cancelling"):
            return self._discard(run_id)
        if record.state == "held":
            return record
        try:
            return self.finish(run_id)
        except Uncertain as error:
            if error.code != "submission_unknown":
                raise
        return self._expire_unknown(self.ledger.get(run_id), discard=discard)

    def _look_again(self, record: Record) -> Record:
        """Reopen a finished run if its job or files are there after all.

        A late job can appear after an unclear submission was closed, and after a create
        call that was refused. The record is unchanged if nothing is found.
        """
        with self.ledger.run_lock(record.run_id):
            record = self.ledger.get(record.run_id)
            if not record.done:
                return record
            job = self._find_owned_job(record)
            files = self._owned_files(record)
            if job is None and not files and not cleanup_failed(record):
                return record
            self.progress("something is left of this finished run")
            outputs = run_prefix(record.run_id) + "out/"
            produced = any(
                item.name.startswith(outputs)
                and item.name != f"{outputs}.keep"
                and not item.name.endswith("/")
                for item in files
            )
            if job is None and record.state == "voided" and not produced:
                # Uploads of a run that never became a job. Its key stays free.
                self._delete_files(record)
                cleanup = {
                    "status": "verified",
                    "checked_at": _iso(self.clock.now()),
                    "deleted": ["files"],
                }
                return self.ledger.revise(record, "voided", record.data | {"cleanup": cleanup})
            amount = Decimal(record.data["estimate"]["total_usd"])
            if "outputs" not in record.data and (job is not None or produced):
                # Never collected, so treat it like any submitted run.
                stale = ("workload", "cleanup", "void_reason")
                data = {key: value for key, value in record.data.items() if key not in stale}
                return self.ledger.revise(record, "pending", data | {"warnings": []}, amount)
            cleanup = {
                "status": "failed",
                "reason": "leftovers_found",
                "message": "the job or files of this finished run were found again",
            }
            return self.ledger.revise(
                record, "cleanup_failed", record.data | {"cleanup": cleanup}, amount
            )

    def _discard(self, run_id: str) -> Record:
        """Clean up without collecting. Needs no readable result, only an ended execution."""
        with self.ledger.run_lock(run_id):
            record, execution, job = self.refresh(self.ledger.get(run_id))
            if job is None:
                # A held run was already watched to its end, or to the loss of its job.
                ended = record.state == "held"
            else:
                ended = not _may_compute(job, execution)
                if execution is None and record.state == "held":
                    # Its execution may still appear, but not for ever.
                    ended = ended or self.clock.now() > _watch_limit(record)
            if not ended:
                unstartable = execution is not None and start_refused_since(record) is not None
                raise Uncertain(
                    "still_active",
                    f"run {run_id} was not seen to end, so nothing was deleted; "
                    + (
                        "the provider reports that it cannot start it, and "
                        f"`blueboxctl cancel {run_id}` settles such a run"
                        if unstartable
                        else f"use `blueboxctl cancel {run_id}` first"
                    ),
                )
            if "outputs" not in record.data:
                self.ledger.update(
                    run_id,
                    workload={
                        "status": "unknown", "category": "outputs_discarded", "exit_code": None,
                    },
                    outputs={
                        "verified": False, "files": 0, "directory": None,
                        "problems": ["the outputs were discarded and not collected"],
                    },
                )  # fmt: skip
            return self._clean(self.ledger.get(run_id), discard=True)

    def _expire_unknown(self, record: Record, *, discard: bool) -> Record:
        """Close a submission nobody can find, once it can no longer do any work.

        After ``not_after`` the runner refuses to start the script, and with the input
        files gone there is no runner to start. A late job could then only bill the
        one-minute minimum, which the reservation keeps covering.
        """
        if self.clock.now() <= record.data["not_after_unix"]:
            raise Uncertain(
                "submission_unknown",
                f"run {record.run_id} is still unclear; check again after "
                f"{_iso(record.data['not_after_unix'])}",
            )
        with self.ledger.run_lock(record.run_id):
            late = self._find_owned_job(record) is not None
            if late:
                self.ledger.update(record.run_id, "pending", expected="submit_unknown")
            else:
                loaded, problems = self._load_results(record)
                if (loaded or problems) and not discard:
                    raise Uncertain(
                        "job_missing_with_results",
                        "results or outputs exist but the job is gone; to delete them, use "
                        f"`blueboxctl reconcile {record.run_id} --discard-outputs`",
                    )
                self.ledger.update(
                    record.run_id,
                    workload={
                        "status": "unknown", "category": "never_confirmed", "exit_code": None,
                    },
                    warnings=["submission_never_confirmed"],
                )  # fmt: skip
                return self._clean(self.ledger.get(record.run_id))
        return self.finish(record.run_id)

    def survey(self) -> dict[str, Any]:
        """Compare the ledger with the project. Reports only; deletes nothing."""
        jobs = {
            job.labels.get("bluebox-run", ""): job
            for job in self._read(self.provider.list_jobs)
            if job.labels.get("managed-by") == TOOL_LABEL
        }
        folders = {
            item.name.split("/")[1]
            for item in self._read(self.provider.list_objects, "runs/")
            if item.name.count("/") >= 2
        }
        known = {record.run_id: record for record in self.ledger.all()}
        found = []
        for run_id in sorted(set(jobs) | folders | {k for k, r in known.items() if not r.done}):
            record = known.get(run_id)
            row = {
                "run_id": run_id,
                "ledger_state": record.state if record else None,
                "job_exists": run_id in jobs,
                "files_exist": run_id in folders,
            }
            if record and self._elsewhere(record):
                row["other_configuration"] = True  # "not here" says nothing about this run
            found.append(row)
        return {"schema_version": 1, "leftovers": found}

    def remove_unlisted(self, run_id: str) -> None:
        """Delete one run that the ledger has lost. Needs the exact name and its labels."""
        if self.ledger.find(run_id) is not None:
            raise InvalidInput("run_is_listed", "this run is in the ledger; use reconcile")
        job = None
        for attempt in range(MISSING_POLLS):  # one "not found" proves nothing
            if attempt:
                self.clock.sleep(POLL_S)
            if job := self._read(self.provider.get_job, job_name(run_id)):
                break
        prefix = run_prefix(run_id)
        items = self._read(self.provider.list_objects, prefix)
        if job is None and not items:
            raise RunNotFound("run_not_found", f"nothing named {run_id} exists in the project")
        if job is not None:
            marks = {"managed-by": TOOL_LABEL, "bluebox-run": run_id}
            if any(job.labels.get(key) != value for key, value in marks.items()):
                raise PolicyRefused("foreign_job", f"{job.name} was not created by this tool")
            execution = self._read(self.provider.get_execution, job.name, execution_name(run_id))
            if _may_compute(job, execution):
                raise Uncertain("still_active", "the run may still be active; nothing was deleted")
        if items:
            spec = self._read_spec(run_id, items)
            if spec is None:
                raise PolicyRefused("foreign_files", f"files under {prefix} do not name this run")
            until = spec.get("not_after_unix")
            if job is None and not (isinstance(until, int | float) and self.clock.now() > until):
                raise Uncertain(
                    "may_still_start",
                    "another machine may be submitting this run right now; nothing was deleted. "
                    "Try again 15 minutes after it was prepared",
                )
        if job is not None:
            self._read(self.provider.delete_job, job)
        spec_name = prefix + SPEC_FILE
        for item in sorted(items, key=lambda item: item.name == spec_name):
            self._read(self.provider.delete_object, item)
        if self._read(self.provider.get_job, job_name(run_id)) or self._read(
            self.provider.list_objects, prefix
        ):
            raise ProviderAmbiguous("still_listed", "something is still listed after deletion")

    def _read_spec(self, run_id: str, items: list[ObjectView]) -> dict[str, Any] | None:
        """The uploaded specification, if it is readable and names this run."""
        for item in items:
            if item.name == run_prefix(run_id) + SPEC_FILE and item.size < 1 << 20:
                try:
                    spec = json.loads(self._read(self.provider.download, item))
                except ValueError:
                    return None
                if isinstance(spec, dict) and spec.get("run_id") == run_id:
                    return spec
        return None


# --- reporting --------------------------------------------------------------------------


def nothing_sent(record: Record | None) -> bool:
    """True only if no upload and no create call for this run can have reached the provider.

    ``uploads`` is set to "possible" before the first upload. A record without it, from an
    older version, proves nothing.
    """
    if record is None:
        return True
    return record.state in ("prepared", "voided") and record.data.get("uploads") == "none"


def withdrawn(record: Record) -> bool:
    """Recorded as never started. `_withdraw` writes this only once the job was seen gone."""
    return bool((record.data.get("workload") or {}).get("category") == "start_refused")


def outlived(record: Record) -> bool:
    """Recorded as never started, yet its cleanup then found the execution still there."""
    return (
        withdrawn(record)
        and record.state in ("cleaning", "cleanup_failed")
        and record.data.get("cleanup", {}).get("reason") == "still_active"
    )


def cleanup_failed(record: Record) -> bool:
    return bool(record.data.get("cleanup", {}).get("status") == "failed")


def not_submitted(error: ProviderError) -> NotSubmitted:
    """The cause by name. Only for a run whose ledger entry proves that nothing was sent."""
    if isinstance(error, ProviderAuthError):
        code, cause = "auth_failed_before_submit", "the Google sign-in failed"
    elif isinstance(error, ProviderAmbiguous):
        code = "network_failed_before_submit"
        cause = f"the network or the provider did not answer ({error.message})"
    else:
        code = "refused_before_submit"
        cause = f"the provider refused a first check ({error.message})"
    return NotSubmitted(
        code, f"{cause} before anything was uploaded or created; nothing was submitted"
    )


def no_job(error: ProviderError, record: Record) -> NotSubmitted | JobNotCreated:
    """For a failure without a create call, or a refused one. The ledger decides, not the error."""
    if nothing_sent(record):
        return not_submitted(error)
    return JobNotCreated(
        error.code, f"{error.message}; no job was created, but files may have been uploaded"
    )


def exit_code(record: Record) -> int:
    """Uncertain wins, then cleanup, then the workload."""
    workload = record.data.get("workload", {}).get("status", "unknown")
    if record.state == "voided" and workload == "cancelled":
        return EXIT_CLEANUP if cleanup_failed(record) else EXIT_CANCELLED
    if record.state == "voided" and nothing_sent(record):
        return EXIT_NOT_SUBMITTED
    if record.state not in ("closed", "cleanup_failed", "cleaning"):
        return EXIT_UNCERTAIN
    # Outputs without a problem can still be unverified: a run that failed, was cancelled or
    # never launched may have left no result. Its own exit code says more than "uncertain".
    outputs = record.data.get("outputs")
    if workload == "unknown" or outputs is None or outputs["problems"]:
        return EXIT_UNCERTAIN
    if record.state != "closed":
        return EXIT_CLEANUP
    return {
        "succeeded": EXIT_OK,
        "failed": EXIT_WORKLOAD_FAILED,
        "timed_out": EXIT_TIMED_OUT,
        "cancelled": EXIT_CANCELLED,
    }[workload]


def next_command(record: Record, options: str = "") -> str | None:
    """``options`` is added as it is, such as " --config PATH", already quoted."""
    if record.done and not cleanup_failed(record):
        return None
    if record.state == "held":
        return f"blueboxctl reconcile {record.run_id} --discard-outputs{options}"
    if record.state in ("pending", "running", "cancelling") and start_refused_since(record):
        return f"blueboxctl cancel {record.run_id}{options}"
    if outlived(record):
        return f"blueboxctl cancel {record.run_id}{options}"
    if record.done or record.state in (
        "submitting", "submit_unknown", "prepared", "cleanup_failed", "cleaning",
    ):  # fmt: skip
        return f"blueboxctl reconcile {record.run_id}{options}"
    return f"blueboxctl fetch {record.run_id}{options}"


_FINAL = ("succeeded", "failed", "cancelled")


def compute_state(record: Record) -> str:
    """Whether cloud compute may still exist for this run, from the ledger alone.

    ``not_started``: nothing was sent, or the provider never started the execution and its
    job was then deleted. ``unknown``: a create call may have reached the provider.
    ``may_be_active``: submitted and not yet seen to end; the provider still stops it at its
    own time limit, unless it reports that it cannot start it. ``ended``: the execution was
    seen to end (the job or files may remain until cleanup is verified). A provider's final
    state never changes, so an old observation of one is still true.

    This says nothing about the workload's result or the cleanup; both are reported apart.
    """
    data = record.data
    reason = data.get("cleanup", {}).get("reason")
    if reason == "still_active":
        return "may_be_active"
    if reason == "leftovers_found":
        return "unknown"
    workload, warnings = data.get("workload") or {}, data.get("warnings") or []
    if workload.get("category") == "never_confirmed":
        return "unknown"
    if workload.get("category") == "start_refused":
        return "not_started"  # written only once its job was seen to be gone
    if "provider_status_missing" in warnings and workload.get("category") != "launch_failed":
        seen = (data.get("observed") or {}).get("provider_state")
        return "ended" if seen in _FINAL else "unknown"
    if record.state in ("prepared", "voided"):
        return "not_started"
    if record.state in ("submitting", "submit_unknown"):
        return "unknown"
    seen = (data.get("observed") or {}).get("provider_state")
    if record.state in ("pending", "running", "cancelling"):
        return "ended" if seen in _FINAL else "may_be_active"
    # Later states are reached after the end, unless something was seen active again.
    return "ended" if seen is None or seen in _FINAL else "may_be_active"


def may_compute(record: Record) -> bool:
    """Whether a cancellation could still have something to stop."""
    return compute_state(record) in ("unknown", "may_be_active")


def report(record: Record, options: str = "") -> dict[str, Any]:
    data = record.data
    empty: dict[str, Any] = {}
    simulated = is_simulated(record.run_id)
    return {
        "schema_version": 1,
        "mode": "simulated" if simulated else "live",
        "run_id": record.run_id,
        "state": record.state,
        "compute_state": compute_state(record),
        "workload": data.get("workload", {"status": None}),
        "outputs": data.get("outputs", {"verified": False, "files": 0}),
        "cleanup": data.get("cleanup", {"status": "pending"}),
        "estimate": data.get("estimate", empty),
        "reserved_usd": str(record.reserved_usd.quantize(Decimal("0.000001"))),
        "observed": data.get("observed"),
        "billed_cost_usd": None,
        "billed_cost_reason": "simulated: nothing is billed"
        if simulated
        else "read it from billing data; it can take a day or more",
        "timings": data.get("timings", empty),
        "versions": {"tool": data.get("tool_version"), "policy": data.get("policy_version")},
        "access": data.get("access", NO_ACCESS),
        "warnings": data.get("warnings", []),
        "next_command": next_command(record, options),
    }
