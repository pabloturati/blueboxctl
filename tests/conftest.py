"""Shared fixtures, and a guard that blocks the network for every test."""

from __future__ import annotations

import contextlib
import io
import os
import signal
import socket
import stat
import subprocess
import tarfile
from collections.abc import Iterator
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest

from blueboxctl.config import Config, Policy, Request, build_request, parse_config
from blueboxctl.estimate import packaged_table
from blueboxctl.ledger import Ledger
from blueboxctl.lifecycle import Lifecycle
from blueboxctl.simulator.cloud import FakeCloud

REPOSITORY = Path(__file__).resolve().parents[1]
IMAGE = "python:3.12.13-slim@sha256:" + "a" * 64
RAW_CONFIG: dict[str, Any] = {
    "schema_version": 1,
    "project": "example-project",
    "region": "us-central1",
    "bucket": "example-bucket",
    "worker_identity": "worker@example-project.iam.gserviceaccount.com",
    "image": IMAGE,
}
# The limits of the 32-task study, as they are written in a configuration file.
STUDY = """
[policy]
max_tasks = 32
max_active_runs = 1
max_cpu = 1
max_memory_gib = 2
max_timeout_minutes = 9
max_output_mib = 1
max_total_vcpu = 32
max_total_memory_gib = 64
max_total_task_seconds = 20000
max_total_output_mib = 32
max_estimated_cost_per_run_usd = "0.60"
max_estimated_cost_per_day_usd = "2.50"
"""
OK_SCRIPT = """
import os, pathlib
out = pathlib.Path(os.environ["BLUEBOX_OUTPUT_DIR"])
(out / "index.txt").write_text(os.environ["BLUEBOX_TASK_INDEX"])
print("hello")
"""


class NetworkBlocked(RuntimeError):
    pass


@pytest.fixture(autouse=True)
def no_network(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """No test may open a connection, find credentials or touch the real state folder."""

    def blocked(*args: object, **kwargs: object) -> None:
        raise NetworkBlocked("tests must not use the network")

    monkeypatch.setattr(socket.socket, "connect", blocked)
    monkeypatch.setattr(socket.socket, "connect_ex", blocked)
    monkeypatch.setattr(socket, "getaddrinfo", blocked)
    monkeypatch.setenv("BLUEBOX_OFFLINE", "1")
    monkeypatch.setenv("BLUEBOX_STATE", str(tmp_path / "state"))
    monkeypatch.setenv("CLOUDSDK_CONFIG", str(tmp_path / "no-gcloud"))
    monkeypatch.setenv("GOOGLE_APPLICATION_CREDENTIALS", str(tmp_path / "absent.json"))
    monkeypatch.setenv("NO_GCE_CHECK", "true")
    for name in ("GOOGLE_CLOUD_PROJECT", "GCLOUD_PROJECT", "CLOUDSDK_CORE_PROJECT"):
        monkeypatch.delenv(name, raising=False)


@pytest.fixture(scope="session")
def v020(tmp_path_factory: pytest.TempPathFactory) -> Path:
    """The real v0.2.0 source, from this clone's tag. Skipped where the tag is absent."""
    try:
        archive = subprocess.run(
            ["git", "-C", str(REPOSITORY), "archive", "v0.2.0", "src/blueboxctl"],
            capture_output=True,
            check=True,
            timeout=60,
        ).stdout
    except (OSError, subprocess.SubprocessError):
        pytest.skip("the v0.2.0 tag is not in this clone (a shallow checkout)")
    folder = tmp_path_factory.mktemp("v020")
    with tarfile.open(fileobj=io.BytesIO(archive)) as bundle:
        bundle.extractall(folder, filter="data")
    return folder / "src"


@pytest.fixture(autouse=True)
def deletable(tmp_path: Path) -> Iterator[None]:
    """The simulator write-protects its copies of read-only volumes. Give the folders back
    their owner's write permission, so that pytest can delete them later without warnings."""
    yield
    for folder, _, _ in os.walk(tmp_path):
        with contextlib.suppress(OSError):
            mode = os.lstat(folder).st_mode
            if not stat.S_ISLNK(mode) and not mode & stat.S_IWUSR:
                os.chmod(folder, stat.S_IMODE(mode) | stat.S_IWUSR)


TEST_TIME_LIMIT_S = 120


@pytest.fixture
def time_limit() -> Iterator[None]:
    """Fails a test that runs longer than it can: a command that loops would hang instead.

    The fake clock moves only when the code sleeps, so a loop takes no fake time, only real.
    """

    def expired(signum: int, frame: object) -> None:
        raise TimeoutError(f"the test took over {TEST_TIME_LIMIT_S} s: a command may loop")

    previous = signal.signal(signal.SIGALRM, expired)
    signal.alarm(TEST_TIME_LIMIT_S)
    try:
        yield
    finally:
        signal.alarm(0)
        signal.signal(signal.SIGALRM, previous)


class FakeClock:
    """Sleeping moves the clock instead of waiting. Starts at the real time, because the
    runner inside the fake cloud is a real process with a real clock."""

    def __init__(self) -> None:
        self.time = datetime.now(UTC).timestamp()
        self.slept: list[float] = []

    def now(self) -> float:
        return self.time

    def monotonic(self) -> float:
        return self.time

    def sleep(self, seconds: float) -> None:
        self.slept.append(seconds)
        self.time += seconds


class Bench:
    """Everything one test needs: configuration, ledger, fake cloud and clock."""

    def __init__(self, folder: Path) -> None:
        self.folder = folder
        self.config: Config = parse_config(RAW_CONFIG)
        self.clock = FakeClock()
        self.cloud = FakeCloud(folder / "cloud", now=self.clock.now)
        self.script = folder / "task.py"
        self.script.write_text(OK_SCRIPT)
        table = packaged_table()
        table["as_of"] = datetime.now(UTC).date().isoformat()
        self.table = table

    def policy(self, **changes: Any) -> None:
        self.config = replace(self.config, policy=replace(Policy(), **changes))

    def lifecycle(self, state: str = "state") -> Lifecycle:
        """A new object each time, the way a new process would start."""
        return Lifecycle(
            self.config, Ledger(self.folder / state), self.table, self.cloud, self.clock
        )

    def request(self, key: str = "k1", **options: Any) -> Request:
        values: dict[str, Any] = {
            "inputs": [],
            "timeout": "20s",
            "cpu": 1,
            "memory": "2Gi",
            "tasks": 1,
        }
        return build_request(self.config, self.script, key=key, **(values | options))

    def out(self, name: str = "result") -> Path:
        return self.folder / name

    def leftovers(self) -> int:
        jobs = list((self.cloud.root / "jobs").glob("*.json"))
        files = [p for p in (self.cloud.root / "objects").rglob("*") if p.is_file()]
        return len(jobs) + len(files)

    def started(self) -> int:
        log = self.cloud.root / "started.log"
        return len(log.read_text().splitlines()) if log.exists() else 0


@pytest.fixture
def bench(tmp_path: Path) -> Bench:
    return Bench(tmp_path)


@pytest.fixture
def child_env(tmp_path: Path) -> dict[str, str]:
    """An environment for real child processes that use the fake command line."""
    return {
        "PATH": os.environ["PATH"],
        "HOME": str(tmp_path),
        "BLUEBOX_STATE": str(tmp_path / "state"),
        "BLUEBOX_CONFIG": str(tmp_path / "config.toml"),
        "BLUEBOX_FAKE": str(tmp_path / "cloud"),
        "BLUEBOX_OFFLINE": "1",
    }
