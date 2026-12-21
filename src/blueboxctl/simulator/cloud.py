"""A fake cloud kept in a folder, so separate processes can share it.

It mimics the provider contract as documented, and runs the real runner as a real
process. Its timings say nothing about Google Cloud.

Run as a module, it plays the provider for one execution: start the tasks, enforce the
provider's own time limit (SIGTERM, then SIGKILL), and record what happened.
"""

from __future__ import annotations

import contextlib
import fcntl
import json
import os
import shutil
import signal
import subprocess
import sys
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

from ..errors import AlreadyExists, ProviderError, StateRefused
from ..provider import (
    EXECUTION_TOKEN,
    BucketFacts,
    ExecutionView,
    JobSpec,
    JobView,
    LogLine,
    ObjectView,
    TaskView,
    job_labels,
)
from .sandbox import kill_seen, kill_tree, started

HERE = __package__ or "blueboxctl.simulator"


def save(path: Path, value: dict[str, Any]) -> None:
    side = path.with_name(f"{path.name}.{os.getpid()}.tmp")
    side.write_text(json.dumps(value))
    side.replace(path)


class FakeCloud:
    """``mode``: "inline" finishes during create; "spawn" runs detached; "manual" waits.

    Secrets come from a folder that stands for Secret Manager: tests put values there. With
    ``made_up_secrets``, a secret that is not there gets a made-up value; the command line's
    ``--simulate`` uses that, so it never needs or reads a real one.

    A secret that tests mark with ``deny_secret`` is one that the worker may not read. As seen
    once live, the provider then never starts the execution: it stays pending, with no task,
    a failed start in its message, and a cancellation is refused (FailedPrecondition). It
    never ends by itself; deleting the job is the only way out. A secret that is merely not
    there still reaches the runner, which refuses to start the script.
    """

    hurried = False

    def __init__(
        self,
        root: Path,
        mode: str = "inline",
        now: Callable[[], float] = time.time,
        tidy: bool = False,
        made_up_secrets: bool = False,
    ) -> None:
        self.root = root
        self.mode = mode
        self.tidy = tidy  # remove each task's private folder once it has ended
        self.made_up_secrets = made_up_secrets
        self.now = now
        self.calls: list[str] = []
        self.faults: dict[str, list[Any]] = {}
        self.facts = BucketFacts("US-CENTRAL1", 0, True, 2)
        for name in ("jobs", "objects", "executions"):
            (root / name).mkdir(parents=True, exist_ok=True)

    # --- fault injection --------------------------------------------------------------

    def fail(self, method: str, *errors: Exception | None, after: bool = False) -> None:
        """Queue errors for coming calls. ``after`` applies the call, then raises."""
        self.faults.setdefault(method, []).extend((error, after) for error in errors)

    def _call[T](self, method: str, action: Callable[[], T]) -> T:
        self.calls.append(method)
        with (self.root / "calls.log").open("a") as log:
            log.write(method + "\n")
        queue = self.faults.get(method, [])
        error, after = queue.pop(0) if queue else (None, False)
        if error and not after:
            raise error
        value = action()
        if error:
            raise error
        return value

    def _secret(self, secret: str, version: str) -> Path:
        return self.root / "secret-manager" / secret / version

    def put_secret(self, secret: str, version: str, value: bytes) -> None:
        path = self._secret(secret, version)
        path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        path.write_bytes(value)
        path.chmod(0o600)

    def _denied(self, secret: str, version: str) -> Path:
        return self.root / "secret-denied" / secret / version

    def deny_secret(self, secret: str, version: str) -> None:
        """The worker identity may not read this secret: no execution of it ever starts."""
        path = self._denied(secret, version)
        path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        path.touch()

    def _start_refusal(self, spec: JobSpec) -> str | None:
        """Why the provider would not start an execution of this job, if it would not."""
        first = 4  # the job's volumes: in, out, the sandbox's two, then one per secret
        for number, (_, secret, version) in enumerate(spec.secrets):
            if self._denied(secret, version).exists():
                return (
                    f"spec.template.spec.volumes[{first + number}].secret.items[0].key: "
                    f"Permission denied on secret {secret} version {version} for the job's "
                    f"service account {spec.worker_identity} (simulated). The service account "
                    "must be allowed to read the secret"
                )
        return None

    def count(self, method: str) -> int:
        log = self.root / "calls.log"
        return log.read_text().splitlines().count(method) if log.exists() else 0

    @property
    def writes(self) -> int:
        names = ("create_job", "upload", "delete_job", "delete_object", "cancel_execution")
        return sum(self.count(name) for name in names)

    # --- the provider contract --------------------------------------------------------

    def _job(self, name: str) -> Path:
        return self.root / "jobs" / f"{name}.json"

    def _execution(self, name: str) -> Path:
        return self.root / "executions" / f"{name}.json"

    def bucket_facts(self) -> BucketFacts:
        return self._call("bucket_facts", lambda: self.facts)

    def _view(self, path: Path) -> JobView:
        raw = json.loads(path.read_text())
        return JobView(raw["name"], raw["labels"], raw.get("launch_error"), "etag")

    def list_jobs(self) -> list[JobView]:
        paths = sorted((self.root / "jobs").glob("*.json"))
        return self._call("list_jobs", lambda: [self._view(path) for path in paths])

    def get_job(self, name: str) -> JobView | None:
        path = self._job(name)
        return self._call("get_job", lambda: self._view(path) if path.exists() else None)

    def create_job(self, spec: JobSpec) -> None:
        name = f"{spec.name}-{EXECUTION_TOKEN}"
        refused = self._start_refusal(spec)

        def records() -> dict[str, Any]:
            for alias, secret, version in spec.secrets:
                if self.made_up_secrets and not self._secret(secret, version).exists():
                    self.put_secret(secret, version, f"made-up value of {alias}\n".encode())
            # The job comes last: a job without an execution could never be settled.
            execution = {"state": "pending", "created": self.now()}
            save(self._execution(name), execution | ({"start_refused": refused} if refused else {}))
            save(self._job(spec.name), {"name": spec.name, "labels": job_labels(spec)})
            with (self.root / "started.log").open("a") as log:
                log.write(spec.name + "\n")
            plan = {
                "execution": str(self._execution(name)),
                "folder": str(self.root / "objects" / spec.prefix),
                "tasks": spec.tasks,
                "timeout": spec.provider_timeout_s,
                "grace": 10,
                "tidy": self.tidy,
                "network": spec.network,
                "secret_delivery": spec.secret_delivery,
                # Where each value is kept, never the value: this goes on a command line.
                "secrets": {
                    alias: str(self._secret(secret, version))
                    for alias, secret, version in spec.secrets
                },
            }
            override = self.root / "timing.json"  # tests shorten the provider's limits
            return plan | (json.loads(override.read_text()) if override.exists() else {})

        def action() -> None:
            if self._job(spec.name).exists():
                raise AlreadyExists("already_exists", "AlreadyExists")
            if refused:  # created, and never started: nothing plays it
                records()
            elif self.mode == "inline":
                play_provider(records())
            elif self.mode == "manual":
                records()
            else:
                # The player keeps this lock for as long as it lives. Who can take it knows that
                # the player is gone, also after a restart of the computer. It is taken before
                # the records exist, so nobody can see a run without it.
                with self._lock_file(name).open("w") as lock:
                    fcntl.flock(lock, fcntl.LOCK_EX)
                    subprocess.Popen(
                        [sys.executable, "-I", "-m", f"{HERE}.cloud", json.dumps(records())],
                        env=clean_environment(),  # nothing of the caller's is passed on
                        pass_fds=[lock.fileno()],
                        start_new_session=True,
                        stdin=subprocess.DEVNULL,
                        stdout=subprocess.DEVNULL,
                        stderr=subprocess.DEVNULL,
                    )

        self._call("create_job", action)

    def delete_job(self, job: JobView) -> None:
        def action() -> None:
            execution = f"{job.name}-{EXECUTION_TOKEN}"
            if self.tidy and not remove_boxes(self._execution(execution)):
                raise ProviderError("folder_remains", "a task's private folder cannot be deleted")
            self._job(job.name).unlink(missing_ok=True)

        self._call("delete_job", action)

    def _lock_file(self, execution: str) -> Path:
        return self.root / "executions" / f"{execution}.lock"

    def _settle_lost(self, execution: str) -> None:
        """Record the end of an execution whose player was killed."""
        record, path = self._execution(execution), self._lock_file(execution)
        if not path.exists():
            return
        with path.open() as lock:
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                return  # alive
            state = json.loads(record.read_text())  # read again: it may just have finished
            if state["state"] in ("pending", "running"):
                kill_seen(state.get("containers", {}))
                for box in boxes(record):
                    for session in box.glob("sessions/*"):
                        with contextlib.suppress(OSError, ValueError):
                            kill_seen(json.loads(session.read_text()).get("seen", {}))
                now = time.time()
                state |= {"state": "failed", "completed": now, "message": "simulator stopped"}
                save(record, {"started": now} | state)

    def set_execution(self, job: str, **changes: Any) -> None:
        path = self._execution(f"{job}-{EXECUTION_TOKEN}")
        save(path, (json.loads(path.read_text()) if path.exists() else {}) | changes)

    def get_execution(self, job: str, execution: str) -> ExecutionView | None:
        def action() -> ExecutionView | None:
            path = self._execution(execution)
            if not path.exists() or not self._job(job).exists():
                return None
            raw = json.loads(path.read_text())
            if raw["state"] in ("pending", "running"):
                self._settle_lost(execution)
                raw = json.loads(path.read_text())
            refused = self._refused(raw)
            return ExecutionView(
                execution,
                raw["state"],
                raw.get("created"),
                raw.get("started"),
                raw.get("completed"),
                raw.get("retried", 0),
                refused or raw.get("message", ""),
                tuple(TaskView(*item) for item in raw.get("tasks", [])),
                start_failed=bool(refused),
            )

        return self._call("get_execution", action)

    @staticmethod
    def _refused(raw: dict[str, Any]) -> str:
        """The provider's message, while an execution that failed to start stays pending."""
        if raw["state"] == "pending" and not raw.get("started"):
            return str(raw.get("start_refused") or "")
        return ""

    def cancel_execution(self, job: str, execution: str) -> None:
        def action() -> None:
            path = self._execution(execution)
            if path.exists() and self._refused(json.loads(path.read_text())):
                # As seen live: such an execution cannot be cancelled.
                raise StateRefused("provider_rejected", "FailedPrecondition")
            (self.root / "executions" / f"{execution}.json.cancel").touch()
            if self.mode == "manual":
                self.set_execution(job, state="cancelled", completed=self.now())

        self._call("cancel_execution", action)

    def list_objects(self, prefix: str) -> list[ObjectView]:
        def action() -> list[ObjectView]:
            base = self.root / "objects"
            found = []
            for path in sorted(base.rglob("*")):
                name = path.relative_to(base).as_posix()
                if path.is_file() and name.startswith(prefix):
                    info = path.stat()
                    found.append(ObjectView(name, info.st_size, info.st_mtime_ns))
            return found

        return self._call("list_objects", action)

    def put(self, name: str, data: bytes) -> None:
        path = self.root / "objects" / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)

    def upload(self, name: str, data: bytes) -> None:
        def action() -> None:
            if (self.root / "objects" / name).exists():
                raise AlreadyExists("already_exists", "PreconditionFailed")
            self.put(name, data)

        self._call("upload", action)

    def download(self, item: ObjectView) -> bytes:
        return self._call("download", (self.root / "objects" / item.name).read_bytes)

    def delete_object(self, item: ObjectView) -> None:
        path = self.root / "objects" / item.name
        self._call("delete_object", lambda: path.unlink(missing_ok=True))

    def logs(self, job: str, execution: str) -> list[str]:
        path = self.root / "executions" / f"{execution}.json.log"
        if not path.exists():
            raise ProviderError("provider_rejected", "NotFound")
        return self._call("logs", lambda: path.read_text(errors="replace").splitlines())

    def log_entries(self, job: str, execution: str) -> list[LogLine]:
        """Text only: the simulated log has no times, entry IDs or task numbers."""
        return [LogLine(line) for line in self.logs(job, execution)]


def clean_environment() -> dict[str, str]:
    """Only the search path: no credentials, home folder or settings of the caller."""
    return {"PATH": os.environ.get("PATH", os.defpath)}


def play_provider(plan: dict[str, Any]) -> None:
    """Run every task once. This is the only thing that ends a stubborn container."""
    record = Path(plan["execution"])
    cancel = record.with_name(record.name + ".cancel")
    folder = Path(plan["folder"])
    state: dict[str, Any] = json.loads(record.read_text())
    state |= {"state": "running", "started": time.time()}
    save(record, state)
    running = {}
    with record.with_name(record.name + ".log").open("wb") as log:
        for index in range(plan["tasks"]):
            env = {
                **clean_environment(),
                "CLOUD_RUN_TASK_INDEX": str(index),
                "CLOUD_RUN_TASK_COUNT": str(plan["tasks"]),
                "CLOUD_RUN_TASK_ATTEMPT": "0",
                "FAKE_BOX": box_of(record, index),
                "FAKE_SANDBOX_FAULT": plan.get("sandbox_fault", ""),
                # Ends a container even if this process was killed and cannot.
                "FAKE_LIFE_S": str(plan["timeout"] + plan["grace"] + 60),
            }
            command = [
                sys.executable,
                "-I",
                "-m",
                f"{HERE}.container",
                str(folder / "in/runner.py"),
                str(folder / "in"),
                str(folder / "out"),
            ]
            if plan.get("network", "none") != "none":  # as the job's command line says
                command += ["--network", plan["network"]]
            if plan.get("secret_delivery", "script-user") != "script-user":
                command += ["--secret-delivery", plan["secret_delivery"]]
            mount_secrets(Path(box_of(record, index)), plan.get("secrets", {}))
            running[index] = (
                subprocess.Popen(command, env=env, stdout=log, stderr=log, start_new_session=True),
                time.time(),
            )
        # With its start time, a number names one process for good. See _settle_lost.
        times = started()
        pids = [process.pid for process, _ in running.values()]
        state["containers"] = {str(pid): times[pid] for pid in pids if pid in times}
        save(record, state)
        began_at = time.monotonic()  # stands still while the computer sleeps
        tasks: dict[int, list[Any]] = {}
        signalled: float | None = None
        while len(tasks) < len(running):
            for index, (process, began) in running.items():
                if index not in tasks and process.poll() is not None:
                    tasks[index] = [index, began, time.time(), process.returncode, 0]
            elapsed = time.monotonic() - began_at
            if signalled is None and (elapsed >= plan["timeout"] or cancel.exists()):
                signalled = time.time()
                for process, _ in running.values():
                    if process.poll() is None:
                        process.send_signal(signal.SIGTERM)
            if signalled is not None and time.time() - signalled >= plan["grace"]:
                for process, _ in running.values():
                    end_container(process)
            time.sleep(0.02)
    if plan.get("tidy"):
        remove_boxes(record)  # if that fails, deleting the job tries again and reports it
    codes = [item[3] for item in tasks.values()]
    final = "cancelled" if cancel.exists() else "failed" if any(codes) else "succeeded"
    state |= {"state": final, "completed": time.time(), "tasks": [tasks[i] for i in sorted(tasks)]}
    save(record, state)


def mount_secrets(box: Path, secrets: dict[str, str]) -> None:
    """The job's secret volumes, for the runner only. A missing value is a failed read."""
    for name, kept in secrets.items():
        folder = box / "secrets" / name
        folder.mkdir(parents=True, mode=0o700)
        with contextlib.suppress(FileNotFoundError):
            shutil.copyfile(kept, folder / "value")
            (folder / "value").chmod(0o400)


def box_of(record: Path, index: int | str) -> str:
    """A task's private folder."""
    return str(record.with_name(f"{record.stem}.box-{index}"))


def boxes(record: Path) -> list[Path]:
    return [path for path in record.parent.iterdir() if str(path).startswith(box_of(record, ""))]


def remove_boxes(record: Path) -> bool:
    """Delete the private folders of one execution. False if something is left."""
    found = boxes(record)
    for box in found:
        if box.is_symlink():  # a script can do that; never follow it
            box.unlink()
            continue
        # Read-only copies and the script's own folders may have no write bits.
        with contextlib.suppress(OSError):
            box.chmod(0o700)
        for folder, names, _ in os.walk(box):
            for name in names:
                path = Path(folder, name)
                if not path.is_symlink():
                    with contextlib.suppress(OSError):
                        path.chmod(0o700)
        shutil.rmtree(box, ignore_errors=True)
    return not any(box.exists() for box in found)


def end_container(process: subprocess.Popen[bytes]) -> None:
    """Ending a container ends every process in it, including its sandboxes."""
    if process.poll() is not None:
        return
    kill_tree(process.pid)


if __name__ == "__main__":
    play_provider(json.loads(sys.argv[1]))
