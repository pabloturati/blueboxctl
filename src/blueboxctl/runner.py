"""Runs in the container: stage inputs, run one script in a sandbox, hash, report last.

Standard library only, and no import from the rest of the package, because this
file is uploaded on its own. It has two roles:

- **Outer** (``runner.py INPUT_DIR OUTPUT_DIR``): trusted. It sees the bucket mounts and
  the worker identity. It never runs the script itself.
- **Inner** (``runner.py --inside``): runs in the provider's sandbox, next to the script.
  It checks the isolation, starts the script and records its exit code.

Secrets, if the request named any, are mounted by the job for the outer part only. It
copies each value into the sandbox's read-only, in-memory input volume, and never writes it
anywhere else. Inside, the script and everything it starts can read those files.

The job may add ``--network internet`` to the outer part's command line, if the owner's
configuration allows it. Then the sandbox may reach the internet, and only the internet
check is left out; the metadata server and the Google API address must still not answer.

There is no path that runs the script outside the sandbox. What the inner part writes is
a claim: the script runs as the same user and could forge it, but only about itself.
"""

from __future__ import annotations

import contextlib
import hashlib
import json
import os
import platform
import re
import shutil
import signal
import socket
import stat
import subprocess
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import IO, Any

SCHEMA_VERSION = 1
TERM_GRACE_S = 5.0
POLL_S = 0.2
NAME = re.compile(r"[A-Za-z0-9_][A-Za-z0-9._-]{0,99}")

# The provider's launcher, and the image template that the job request defines.
LAUNCHER = ["/usr/local/gcp/bin/sandbox"]
TEMPLATE = "script"
PYTHON = "/usr/local/bin/python3"  # in the pinned official image
# Keeps a template session running for `exec`. Longer than any allowed time limit, so the
# session never ends first; deleting it, or the provider's limit, is what ends it.
IDLE = ["/usr/bin/sleep", "7200"]
LAUNCH_LIMIT_S = 15.0
DELETE_LIMIT_S = 5.0
INNER_SLACK_S = 1.0  # the inner part enforces the deadline first

# Two in-memory volumes: (volume name, path out here, path in the sandbox).
INPUT_VOLUME = "sandbox-input"
WORK_VOLUME = "sandbox-work"
HOST_INPUT = "/bluebox/sandbox-input"
HOST_WORK = "/bluebox/sandbox-work"
INSIDE_INPUT = "/sandbox/input"
INSIDE_WORK = "/sandbox/work"
SCRATCH = "/tmp"  # noqa: S108 - private to the sandbox, in memory, gone with it
# The job's secret volumes, one folder per name, for this outer part only. A sandbox can
# only be given in-memory volumes, so the value is copied into one. The provider's CLI
# reference advises against giving secrets to a sandbox at all: this is done only for
# secrets that the owner's configuration lists and the request names.
SECRETS_HOST = "/bluebox/secrets"
SECRET_FILE = "value"  # noqa: S105 - a file name, not a value
SECRETS = "secrets"  # the folder in the sandbox's input volume
MAX_SECRET_BYTES = 64 * 1024

# Set in the runner's own environment. Seen in the sandbox, it proves inheritance.
MARKER = "BLUEBOX_RUNNER_MARKER"
# The provider sets these two counters in a template sandbox itself (seen live, 2026-12-17).
# The script does not get them. Any other name that starts with CLOUD_RUN_ or GOOGLE_ fails
# the check. A variable with another prefix is not noticed, but the script does not get it.
COUNTERS = ("CLOUD_RUN_TASK_ATTEMPT", "CLOUD_RUN_TASK_INDEX")
METADATA_SERVER = ("169.254.169.254", 80)
INTERNET = "the internet"
# None of these may answer. They are numbers because names do not resolve in the sandbox.
CLOSED = {
    "the metadata server": METADATA_SERVER,
    INTERNET: ("1.1.1.1", 443),  # the address that the accepted live probe used
    # private.googleapis.com, which private routing inside Google's network uses
    "a Google API address": ("199.36.153.8", 443),
}
# With the network on, the script may reach the internet. These must still not answer: the
# metadata server hands out the worker identity's token. Its IPv6 address is the one that
# Compute Engine documents; whether Cloud Run has it is not known, so it is tried as well.
NETWORK_OPTION = "--network"
NETWORKS = ("none", "internet")
EGRESS_CLOSED = {name: address for name, address in CLOSED.items() if name != INTERNET} | {
    "the metadata server's IPv6 address": ("fd20:ce::254", 80),
}
MAX_STATUS_BYTES = 64 * 1024
MAX_FOLDERS = 1000  # apart from the file limit, because they hold no data
MAX_LOG_LINES = 10_000  # per task, on top of the size limit: each line is one log entry


class Rejected(Exception):
    """The run or its outputs broke a rule. The message is safe to show."""


class SandboxError(Exception):
    """The script could not be started, or not provably ended, in the sandbox."""

    def __init__(self, status: str, message: str) -> None:
        super().__init__(message)
        self.status = status


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        while chunk := handle.read(1 << 20):
            digest.update(chunk)
    return digest.hexdigest()


def write_json(path: Path, value: dict[str, Any]) -> None:
    with path.open("w", encoding="utf-8") as handle:
        json.dump(value, handle, sort_keys=True)
        handle.flush()
        os.fsync(handle.fileno())


def scan_outputs(root: Path, max_bytes: int, max_files: int) -> list[Path]:
    """List output files in a stable order, refusing links, odd names and unreadable parts."""
    try:
        return _scan(root, max_bytes, max_files)
    except OSError as error:  # a closed folder, or a path that is too long
        raise Rejected(f"an output cannot be read ({type(error).__name__})") from None


def _fail(error: OSError) -> None:
    raise error


def _scan(root: Path, max_bytes: int, max_files: int) -> list[Path]:
    found: list[Path] = []
    total = seen_folders = 0
    if root.is_symlink() or not root.is_dir():
        raise Rejected("the output folder was replaced")
    for folder, folders, names in os.walk(root, onerror=_fail, followlinks=False):
        for name in [*folders, *names]:
            path = Path(folder) / name
            info = path.lstat()
            if not NAME.fullmatch(name):
                raise Rejected("an output has an unsupported name")
            if stat.S_ISDIR(info.st_mode):
                seen_folders += 1
                if seen_folders > MAX_FOLDERS:
                    raise Rejected(f"more than {MAX_FOLDERS} output folders")
                continue
            if not stat.S_ISREG(info.st_mode):
                raise Rejected("an output is a link or a special file")
            total += info.st_size
            found.append(path)
            if total > max_bytes:
                raise Rejected(f"outputs are above {max_bytes} bytes")
            if len(found) > max_files:
                raise Rejected(f"more than {max_files} output files")
    return sorted(found)


def over_limit(root: Path, max_bytes: int, max_files: int) -> str | None:
    """A cheap check while the script runs. Files may vanish underneath it."""
    total = count = seen_folders = 0
    if root.is_symlink():
        return "the output folder was replaced"
    for folder, folders, names in os.walk(root, followlinks=False):
        seen_folders += len(folders)
        for name in names:
            with contextlib.suppress(OSError):
                total += (Path(folder) / name).lstat().st_size
                count += 1
    if total > max_bytes:
        return f"outputs are above {max_bytes} bytes"
    if seen_folders > MAX_FOLDERS:
        return f"more than {MAX_FOLDERS} output folders"
    return f"more than {max_files} output files" if count > max_files else None


class LogPump(threading.Thread):
    """Forward script output up to a size and a number of lines, then drain and drop the rest."""

    def __init__(self, source: IO[bytes], limit: int) -> None:
        super().__init__(daemon=True)
        self.source = source
        self.limit = limit
        self.lines = MAX_LOG_LINES
        self.seen = 0
        self.cut = False

    def run(self) -> None:
        target = sys.stdout.buffer
        while chunk := os.read(self.source.fileno(), 65536):
            room = max(0, self.limit - self.seen)
            self.seen += len(chunk)
            if self.cut:
                continue
            kept = chunk[:room]
            *lines, rest = kept.split(b"\n", self.lines)
            self.lines -= len(lines)
            if self.lines == 0:
                kept = kept[: len(kept) - len(rest)]
            target.write(kept)
            if len(kept) < len(chunk):
                self.cut = True
                target.write(b"\n[runner] log limit reached; later output is dropped\n")
            target.flush()


def kill_group(process: subprocess.Popen[bytes], how: signal.Signals) -> None:
    with contextlib.suppress(ProcessLookupError, PermissionError):
        os.killpg(process.pid, how)


def environment() -> dict[str, str]:
    cpu = platform.processor() or "unknown"
    with contextlib.suppress(OSError):
        for line in Path("/proc/cpuinfo").read_text("utf-8").splitlines():
            if line.startswith("model name"):
                cpu = line.split(":", 1)[1].strip()
                break
    return {"python": platform.python_version(), "machine": platform.machine(), "cpu": cpu}


# --- inner part: runs in the sandbox ------------------------------------------------------


def path_visible(path: str) -> bool:
    return os.path.lexists(path)


def can_connect(address: tuple[str, int]) -> bool:
    """Open and close a connection. Sends nothing and reads nothing."""
    try:
        socket.create_connection(address, timeout=1.0).close()
    except OSError:
        return False
    return True


def can_write(folder: str) -> bool:
    target = Path(folder) / f"write-check-{os.getpid()}"
    try:
        target.touch(exist_ok=False)
    except OSError:
        return False
    with contextlib.suppress(OSError):
        target.unlink()
    return True


def isolation_problems(hidden: list[str], network: str = "none") -> list[str]:
    """Cheap checks before every script. Finding nothing is not proof of isolation.

    With ``network`` "internet" only the internet check is left out. Everything else stays.
    """
    problems = []
    if any(path_visible(path) for path in hidden):
        problems.append("the runner's folders are visible")
    if MARKER in os.environ:
        problems.append("the runner's environment was inherited")
    # Names only: a value could be sensitive.
    for name, value in sorted(os.environ.items()):
        if name in COUNTERS and re.fullmatch(r"[0-9]{1,5}", value):
            continue
        if name.startswith(("CLOUD_RUN_", "GOOGLE_")):
            problems.append(f"provider variable present: {name}")
    if can_write(INSIDE_INPUT):
        problems.append("the input folder is writable")
    closed = CLOSED if network == "none" else EGRESS_CLOSED
    with ThreadPoolExecutor(len(closed)) as pool:  # together, so the check stays near 1 s
        reached = list(pool.map(can_connect, closed.values()))
    problems += [f"{name} is reachable" for name, yes in zip(closed, reached, strict=True) if yes]
    return problems


def readable(folder: str, name: str) -> bool:
    return NAME.fullmatch(name) is not None and os.access(f"{folder}/{name}", os.R_OK)


def write_status(value: dict[str, Any]) -> None:
    folder = Path(INSIDE_WORK) / "status"
    side = folder / "status.tmp"
    write_json(side, value)
    side.replace(folder / "status.json")


def inside() -> int:
    task = json.loads((Path(INSIDE_INPUT) / "task.json").read_text("utf-8"))
    if not task["enforce"]:
        signal.signal(signal.SIGTERM, signal.SIG_IGN)
    if problems := isolation_problems(task["hidden"], task.get("network", "none")):
        write_status({"stage": "isolation_failed", "problems": problems})
        return 1
    secrets = f"{INSIDE_INPUT}/{SECRETS}"
    if unreadable := [name for name in task.get("secrets", []) if not readable(secrets, name)]:
        write_status({"stage": "secrets_unreadable", "problems": unreadable})
        return 1
    environment = {
        "PATH": "/usr/local/bin:/usr/bin:/bin",
        "HOME": SCRATCH,
        "TMPDIR": SCRATCH,
        "LANG": "C.UTF-8",
        "PYTHONDONTWRITEBYTECODE": "1",
        "BLUEBOX_INPUT_DIR": f"{INSIDE_INPUT}/inputs",
        "BLUEBOX_OUTPUT_DIR": f"{INSIDE_WORK}/out",
        "BLUEBOX_TASK_INDEX": str(task["index"]),
        "BLUEBOX_TASK_COUNT": str(task["count"]),
    }
    if task.get("secrets"):
        environment["BLUEBOX_SECRETS_DIR"] = secrets  # the folder, never a value
    write_status({"stage": "started"})
    started = time.monotonic()
    process = subprocess.Popen(
        [sys.executable, "-u", f"{INSIDE_INPUT}/{task['script']}"],
        cwd=SCRATCH,
        env=environment,
        stdin=subprocess.DEVNULL,
        start_new_session=True,
    )
    timed_out = False
    try:
        process.wait(task["timeout_s"] if task["enforce"] else None)
    except subprocess.TimeoutExpired:
        timed_out = True
        kill_group(process, signal.SIGTERM)
        with contextlib.suppress(subprocess.TimeoutExpired):
            process.wait(TERM_GRACE_S)
    # Also ends background processes the script left in its group.
    kill_group(process, signal.SIGKILL)
    code = process.wait()
    write_status(
        {
            "stage": "finished",
            "exit_code": code,
            "timed_out": timed_out,
            "script_ms": round((time.monotonic() - started) * 1000),
        }
    )
    return 0


# --- outer part: the sandbox session ----------------------------------------------------


def read_status(work: Path) -> dict[str, Any]:
    """Read the inner part's claim. Anything odd counts as no status at all."""
    path = work / "status" / "status.json"
    try:
        if path.parent.is_symlink() or not stat.S_ISREG(path.lstat().st_mode):
            return {}
        if path.stat().st_size > MAX_STATUS_BYTES:
            return {}
        value = json.loads(path.read_text("utf-8"))
    except (OSError, ValueError, RecursionError):
        return {}
    return value if isinstance(value, dict) else {}


def whole_number(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


class Sandbox:
    """One named session: start it idle, run one command in it, delete it."""

    def __init__(self, name: str, network: str = "none") -> None:
        self.name = name
        self.network = network

    def _call(self, limit: float, *arguments: str) -> int | None:
        """Exit code, or None if the launcher did not answer in time."""
        try:
            return subprocess.run(
                [*LAUNCHER, *arguments],
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=limit,
                check=False,
            ).returncode
        except subprocess.TimeoutExpired:
            return None
        except OSError:
            raise SandboxError("sandbox_failed", "the sandbox launcher is not available") from None

    def start(self) -> None:
        """Outbound traffic stays blocked unless the job asked for the network.

        ``--allow-egress`` is passed only then. The provider documents that it "disables
        network isolation"; the inner check still refuses the metadata server.
        """
        egress = ["--allow-egress"] if self.network == "internet" else []
        code = self._call(
            LAUNCH_LIMIT_S,
            "run",
            "--detach",
            f"--template={TEMPLATE}",
            "--write=false",
            f"--workdir={SCRATCH}",
            f"--mount=type=volume,src={INPUT_VOLUME},dst={INSIDE_INPUT},readonly",
            f"--mount=type=volume,src={WORK_VOLUME},dst={INSIDE_WORK}",
            *egress,
            self.name,
            "--",
            *IDLE,
        )
        if code != 0:
            with contextlib.suppress(SandboxError):
                self._call(DELETE_LIMIT_S, "delete", "--force", self.name)
            raise SandboxError("sandbox_failed", "the sandbox did not start")

    def execute(self) -> subprocess.Popen[bytes]:
        command = [PYTHON, "-I", "-u", f"{INSIDE_INPUT}/runner.py", "--inside"]
        return subprocess.Popen(
            [
                *LAUNCHER,
                "exec",
                "--stdin=false",
                f"--workdir={SCRATCH}",
                self.name,
                "--",
                *command,
            ],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            start_new_session=True,
        )

    def delete(self) -> None:
        """The session is idle until deleted, so any answer but 0 means: not confirmed."""
        if self._call(DELETE_LIMIT_S, "delete", "--force", self.name) != 0:
            raise SandboxError("unconfirmed", "the sandbox was not confirmed as ended")


class Runner:
    def __init__(
        self, input_dir: Path, output_dir: Path, env: dict[str, str], network: str = "none"
    ) -> None:
        self.began = time.monotonic()
        self.network = network  # from the job's own command line
        self.input_dir = input_dir
        self.spec: dict[str, Any] = json.loads((input_dir / "spec.json").read_text("utf-8"))
        self.index = int(env.get("CLOUD_RUN_TASK_INDEX", "0"))
        self.count = int(env.get("CLOUD_RUN_TASK_COUNT", "1"))
        self.attempt = int(env.get("CLOUD_RUN_TASK_ATTEMPT", "0"))
        self.output_dir = output_dir
        self.task_dir = output_dir / f"task-{self.index}"
        self.enforce = not self.spec.get("provider_stop_test", False)
        self.stop_requested = False
        self.result: dict[str, Any] = {
            "schema_version": SCHEMA_VERSION,
            "run_id": self.spec["run_id"],
            "spec_hash": self.spec["spec_hash"],
            "task_index": self.index,
            "task_count": self.count,
            "attempt": self.attempt,
            "status": "unknown",
            "reason": None,
            "exit_code": None,
            "files": [],
            "script_ms": None,
            "log_bytes": 0,
            "log_truncated": False,
            "environment": environment(),
            "sandbox": {"prepare_ms": None, "exec_ms": None, "delete_ms": None},
            "runner_started_unix": time.time(),
        }

    def on_stop(self, signum: int, frame: object) -> None:
        self.stop_requested = True

    def stage(self) -> None:
        """Copy the listed files for the sandbox, and check the copies."""
        if self.count != self.spec["task_count"] or not 0 <= self.index < self.count:
            raise Rejected("the task index or count does not match the specification")
        # Both must agree: the job, which the bucket cannot change, and the specification.
        if self.spec.get("network", "none") != self.network:
            raise Rejected("the network mode of the job and the specification differ")
        stage, work = Path(HOST_INPUT), Path(HOST_WORK)
        (stage / "inputs").mkdir(mode=0o755)
        for relative, expected in self.spec["files"].items():
            if not all(NAME.fullmatch(part) for part in relative.split("/")):
                raise Rejected("an input has an unsupported name")
            target = stage / relative
            target.parent.mkdir(mode=0o755, parents=True, exist_ok=True)
            shutil.copyfile(self.input_dir / relative, target)
            target.chmod(0o644)
            if sha256_file(target) != expected:
                raise Rejected(f"{relative} does not match its hash")
        names = self.spec.get("secrets", [])
        self.stage_secrets(stage, names)
        shutil.copyfile(__file__, stage / "runner.py")
        (stage / "runner.py").chmod(0o644)
        write_json(
            stage / "task.json",
            {
                "script": self.spec["script"],
                "index": self.index,
                "count": self.count,
                "timeout_s": self.spec["timeout_s"],
                "enforce": self.enforce,
                "network": self.network,
                "secrets": names,
                "hidden": [
                    str(self.input_dir),
                    str(self.output_dir),
                    HOST_INPUT,
                    HOST_WORK,
                    SECRETS_HOST,
                ],
            },
        )
        (stage / "task.json").chmod(0o644)
        for name in ("out", "status"):
            (work / name).mkdir()
            (work / name).chmod(0o777)  # the sandbox may use another user ID

    def stage_secrets(self, stage: Path, names: list[str]) -> None:
        """Copy each mounted secret into the sandbox's input volume.

        The job mounts exactly the requested secrets, and the specification names them; both
        must agree. A value is never hashed, printed or written anywhere else, and no message
        here holds one. The files are readable by any user, like the script, because the
        sandbox may use another user ID. Only this runner and the sandbox see that volume.
        """
        host = Path(SECRETS_HOST)
        mounted = sorted(path.name for path in host.iterdir()) if host.is_dir() else []
        if not isinstance(names, list) or sorted(names) != mounted:
            raise Rejected("the secrets of the job and the specification differ")
        if not names:
            return
        folder = stage / SECRETS
        folder.mkdir(mode=0o700)  # opened up once every file is written
        for name in names:
            if not isinstance(name, str) or not NAME.fullmatch(name):
                raise Rejected("a secret has an unsupported name")
            try:
                with (host / name / SECRET_FILE).open("rb") as handle:
                    value = handle.read(MAX_SECRET_BYTES + 1)
            except OSError as error:
                raise Rejected(f"secret {name} cannot be read ({type(error).__name__})") from None
            if len(value) > MAX_SECRET_BYTES:
                raise Rejected(f"secret {name} is above {MAX_SECRET_BYTES} bytes")
            flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW
            with os.fdopen(os.open(folder / name, flags, 0o400), "wb") as handle:
                handle.write(value)
            (folder / name).chmod(0o444)
        folder.chmod(0o555)

    def execute(self) -> None:
        """Run the script in the sandbox until it ends, or a limit or stop request."""
        timings = self.result["sandbox"]
        work = Path(HOST_WORK)
        sandbox = Sandbox(f"task-{self.index}", self.network)
        os.environ[MARKER] = "1"
        began = time.monotonic()
        sandbox.start()
        timings["prepare_ms"] = round((time.monotonic() - began) * 1000)
        status = "stopped" if self.stop_requested else None
        if status is None:
            status = self.watch(sandbox.execute(), work)
        began = time.monotonic()
        sandbox.delete()  # only after this are the output files safe to read
        timings["delete_ms"] = round((time.monotonic() - began) * 1000)
        self.settle(status, read_status(work))

    def watch(self, process: subprocess.Popen[bytes], work: Path) -> str | None:
        """Why the runner ended the script, or None if the command ended by itself."""
        assert process.stdout is not None
        started = time.monotonic()
        pump = LogPump(process.stdout, self.spec["max_log_bytes"])
        pump.start()
        deadline = started + self.spec["timeout_s"] + TERM_GRACE_S + INNER_SLACK_S
        status = None
        while process.poll() is None:
            if self.enforce and self.stop_requested:
                status = "stopped"
                break
            if self.enforce and time.monotonic() >= deadline:
                status = "timed_out"
                break
            if reason := over_limit(
                work / "out", self.spec["max_output_bytes"], self.spec["max_files"]
            ):
                status = "output_rejected"
                self.result["reason"] = reason
                break
            time.sleep(POLL_S)
        # This ends the launcher's client. Deleting the session ends what runs inside.
        kill_group(process, signal.SIGKILL)
        process.wait()
        self.result["sandbox"]["exec_ms"] = round((time.monotonic() - started) * 1000)
        pump.join(2.0)
        self.result["log_bytes"] = pump.seen
        self.result["log_truncated"] = pump.cut
        return status

    def settle(self, status: str | None, claim: dict[str, Any]) -> None:
        """Combine what the runner saw with what the inner part recorded."""
        stage = claim.get("stage")
        if stage == "secrets_unreadable":
            raise SandboxError("sandbox_failed", "the secret files cannot be read in the sandbox")
        if stage == "isolation_failed":
            listed = claim.get("problems")
            found = [str(item)[:100] for item in (listed if isinstance(listed, list) else [])][:10]
            raise SandboxError("isolation_failed", "; ".join(found) or "isolation check failed")
        code, duration = claim.get("exit_code"), claim.get("script_ms")
        finished = stage == "finished" and whole_number(code) and whole_number(duration)
        self.result["script_ms"] = (
            max(0, int(claim["script_ms"])) if finished else self.result["sandbox"]["exec_ms"]
        )
        if finished:
            self.result["exit_code"] = code
        if status is not None:
            self.result["status"] = status
        elif not finished:
            raise SandboxError("sandbox_failed", "the sandbox ended without an exit code")
        elif claim.get("timed_out") is True:
            self.result["status"] = "timed_out"
        else:
            self.result["status"] = "succeeded" if code == 0 else "failed"

    def publish(self, outputs: Path) -> None:
        """Copy finished outputs to the mounted bucket, hashing the local copy."""
        files = scan_outputs(outputs, self.spec["max_output_bytes"], self.spec["max_files"])
        listed = []
        try:
            for path in files:
                relative = path.relative_to(outputs)
                target = self.task_dir / "files" / relative
                target.parent.mkdir(parents=True, exist_ok=True)
                digest = sha256_file(path)
                shutil.copyfile(path, target)
                listed.append(
                    {"path": relative.as_posix(), "size": path.stat().st_size, "sha256": digest}
                )
        except OSError as error:
            # Files that were copied stay unlisted, so the tool holds the run.
            raise Rejected(f"an output cannot be copied ({type(error).__name__})") from None
        self.result["files"] = listed

    def run(self) -> int:
        result_path = self.task_dir / "result.json"
        started = self.task_dir / "started"
        if result_path.exists() or started.exists():
            # Whatever number the provider gives this start, it must not repeat the work or
            # hide the first result. Not atomic: the folder is a bucket mount, and a second
            # start at the same moment could still pass.
            print("[runner] refused: this task was already started", flush=True)
            return 1
        self.task_dir.mkdir(parents=True, exist_ok=True)
        write_json(started, {"attempt": self.attempt, "unix": time.time()})
        try:
            if self.attempt > 0:
                raise Rejected("a provider re-attempt is not allowed")
            if time.time() > self.spec["not_after_unix"]:
                raise Rejected("started after the allowed start window")
            self.stage()
            self.execute()
            if self.result["status"] in ("succeeded", "failed", "timed_out"):
                self.publish(Path(HOST_WORK) / "out")
        except SandboxError as error:
            self.result["status"] = error.status
            self.result["reason"] = str(error)
        except Rejected as error:
            ran = self.result["script_ms"] is not None
            self.result["status"] = "output_rejected" if ran else "refused"
            self.result["reason"] = str(error)
        self.result["runner_ms"] = round((time.monotonic() - self.began) * 1000)
        write_json(result_path, self.result)
        print(f"[runner] {self.result['status']}", flush=True)
        if self.result["status"] == "succeeded":
            return 0
        code = self.result["exit_code"]
        return code if isinstance(code, int) and 0 < code < 126 else 1


def main(arguments: list[str]) -> int:
    if arguments == ["--inside"]:
        return inside()
    network = "none"
    if len(arguments) == 4 and arguments[2] == NETWORK_OPTION and arguments[3] in NETWORKS:
        network = arguments[3]
    elif len(arguments) != 2:
        print("[runner] refused: unknown arguments", flush=True)
        return 1
    runner = Runner(Path(arguments[0]), Path(arguments[1]), dict(os.environ), network)
    if not runner.enforce:
        signal.signal(signal.SIGTERM, signal.SIG_IGN)
    else:
        # PID 1 ignores unhandled SIGTERM in the job environment, so handle it.
        signal.signal(signal.SIGTERM, runner.on_stop)
    return runner.run()


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
