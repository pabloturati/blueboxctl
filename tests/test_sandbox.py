"""The sandbox path with a fake launcher: command lines, and what happens when it breaks.

The fake isolates nothing. These tests show what the tool asks for, and that it refuses,
fails or holds when an answer is missing. Only a live probe can show that Google isolates.
"""

from __future__ import annotations

import json
import os
import subprocess
import time
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest
from conftest import Bench
from test_runner import WRITE, Box

from blueboxctl import runner
from blueboxctl.config import HARD_MAX_TIMEOUT_S, RUNNER_MARGIN_S, SHUTDOWN_S
from blueboxctl.lifecycle import exit_code

RAN = WRITE + "(out/'ran').write_text('1')\nprint('SCRIPT RAN')"


@pytest.fixture
def box(tmp_path: Path) -> Iterator[Box]:
    made = Box(tmp_path)
    yield made
    made.close()


# --- command lines ------------------------------------------------------------------------


class Recorder:
    """Stands in for ``subprocess`` inside the runner and keeps every argument list."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
        self.calls: list[list[str]] = []
        monkeypatch.setattr(runner.subprocess, "run", self.run)
        monkeypatch.setattr(runner.subprocess, "Popen", self.popen)

    def run(self, command: list[str], **options: Any) -> Any:
        assert "shell" not in options
        self.calls.append(command)
        return subprocess.CompletedProcess(command, 0)

    def popen(self, command: list[str], **options: Any) -> Any:
        assert "shell" not in options
        assert "env" not in options, "the launcher is trusted; the sandbox inherits nothing"
        self.calls.append(command)
        return None


def test_launcher_commands_are_exact(monkeypatch: pytest.MonkeyPatch) -> None:
    seen = Recorder(monkeypatch)
    sandbox = runner.Sandbox("task-0")
    sandbox.start()
    sandbox.execute()
    sandbox.delete()
    launcher = "/usr/local/gcp/bin/sandbox"
    assert seen.calls == [
        [
            launcher, "run", "--detach", "--template=script", "--write=false", "--workdir=/tmp",
            "--mount=type=volume,src=sandbox-input,dst=/sandbox/input,readonly",
            "--mount=type=volume,src=sandbox-work,dst=/sandbox/work",
            "task-0", "--", "/usr/bin/sleep", "7200",
        ],
        [
            launcher, "exec", "--stdin=false", "--workdir=/tmp", "task-0", "--",
            "/usr/local/bin/python3", "-I", "-u", "/sandbox/input/runner.py", "--inside",
        ],
        [launcher, "delete", "--force", "task-0"],
    ]  # fmt: skip


def test_the_idle_session_outlives_every_time_limit() -> None:
    assert int(runner.IDLE[-1]) > HARD_MAX_TIMEOUT_S + RUNNER_MARGIN_S + SHUTDOWN_S


def test_no_command_weakens_the_sandbox(monkeypatch: pytest.MonkeyPatch) -> None:
    seen = Recorder(monkeypatch)
    sandbox = runner.Sandbox("task-0")
    sandbox.start()
    sandbox.execute()
    words = [word for call in seen.calls for word in call]
    for banned in (
        "--allow-egress",
        "--env",
        "-e",
        "--rootfs",
        "type=bind",
        "/blueboxctl",
        "gs://",
    ):
        assert not any(word == banned or banned in word for word in words if len(banned) > 2)
        assert banned not in words


# --- what the script can see ----------------------------------------------------------------


def test_only_listed_files_are_staged(box: Box) -> None:
    script = (
        "import json,os,pathlib\n"
        "root=pathlib.Path(os.environ['BLUEBOX_INPUT_DIR']).parent\n"
        "print(json.dumps(sorted(str(p.relative_to(root)) for p in root.rglob('*'))))"
    )
    assert box.run(script)["status"] == "succeeded"
    found = json.loads(box.log.splitlines()[0])
    assert found == ["inputs", "runner.py", "script", "script/task.py", "task.json"]


def test_environment_is_exactly_the_documented_one(box: Box) -> None:
    box.run("import json,os\nprint(json.dumps(dict(os.environ)))", {"CLOUD_RUN_JOB": "j"})
    names = set(json.loads(box.log.splitlines()[0])) - {"__CF_USER_TEXT_ENCODING", "LC_CTYPE"}
    assert names == {
        "PATH", "HOME", "TMPDIR", "LANG", "PYTHONDONTWRITEBYTECODE", "BLUEBOX_INPUT_DIR",
        "BLUEBOX_OUTPUT_DIR", "BLUEBOX_TASK_INDEX", "BLUEBOX_TASK_COUNT",
    }  # fmt: skip


def test_inputs_cannot_be_written(box: Box) -> None:
    result = box.run(
        "import os,pathlib\n(pathlib.Path(os.environ['BLUEBOX_INPUT_DIR'])/'x').write_text('1')"
    )
    assert (result["status"], result["exit_code"]) == ("failed", 1)
    assert b"PermissionError" in box.log


def test_timings_separate_the_launcher_from_the_script(box: Box) -> None:
    result = box.run("import time\ntime.sleep(0.5)")
    sandbox = result["sandbox"]
    assert all(isinstance(sandbox[key], int) for key in ("prepare_ms", "exec_ms", "delete_ms"))
    assert 500 <= result["script_ms"] <= sandbox["exec_ms"]


# --- a broken or doubtful sandbox -------------------------------------------------------------


@pytest.mark.parametrize(
    ("fault", "status"),
    [
        ("no_launcher", "sandbox_failed"),
        ("run_fails", "sandbox_failed"),
        ("run_hangs", "sandbox_failed"),
        ("exec_fails", "sandbox_failed"),
        ("host_visible", "isolation_failed"),
        ("network_open", "isolation_failed"),
        ("open 169.254.169.254", "isolation_failed"),
        ("open 1.1.1.1", "isolation_failed"),
        ("open 199.36.153.8", "isolation_failed"),
        ("environment_inherited", "isolation_failed"),
        ("marker_inherited", "isolation_failed"),
        ("odd_counter", "isolation_failed"),
        ("writable_input", "isolation_failed"),
        ("killed_inside", "sandbox_failed"),
    ],
)
def test_script_never_runs_without_a_working_sandbox(box: Box, fault: str, status: str) -> None:
    result = box.run(RAN, {"FAKE_SANDBOX_FAULT": fault})
    assert (result["status"], result["files"], result["exit_code"]) == (status, [], None)
    assert result["reason"]
    assert b"SCRIPT RAN" not in box.log
    assert box.code == 1


def test_addresses_are_tried_together_and_nothing_is_sent(monkeypatch: pytest.MonkeyPatch) -> None:
    tried, closed = [], []

    class Link:
        """Has nothing but ``close``, so any attempt to send would fail."""

        def close(self) -> None:
            closed.append(1)

    def connect(address: tuple[str, int], timeout: float) -> Link:
        tried.append(address)
        assert timeout <= 1
        time.sleep(0.3)
        return Link()

    monkeypatch.setattr(runner.socket, "create_connection", connect)
    began = time.monotonic()
    problems = [item for item in runner.isolation_problems([]) if "reachable" in item]
    assert time.monotonic() - began < 0.8
    assert problems == [
        "the metadata server is reachable",
        "the internet is reachable",
        "a Google API address is reachable",
    ]
    assert sorted(tried) == sorted(runner.CLOSED.values())
    assert len(closed) == 3


def test_found_variables_are_named_without_values(box: Box) -> None:
    result = box.run(RAN, {"FAKE_SANDBOX_FAULT": "environment_inherited"})
    assert result["reason"] == "provider variable present: CLOUD_RUN_JOB"
    result_text = json.dumps(result)
    assert runner.MARKER not in result_text


@pytest.mark.parametrize("fault", ["delete_fails", "delete_hangs"])
def test_unconfirmed_end_publishes_nothing(box: Box, fault: str) -> None:
    """The script finished, but something inside might still change its files."""
    result = box.run(RAN, {"FAKE_SANDBOX_FAULT": fault})
    assert b"SCRIPT RAN" in box.log
    assert (result["status"], result["files"]) == ("unconfirmed", [])
    assert box.code == 1


def test_outer_deadline_works_when_the_inner_part_is_frozen(box: Box) -> None:
    result = box.run(
        "import os,signal,time\nos.kill(os.getppid(),signal.SIGSTOP)\ntime.sleep(60)", timeout_s=1
    )
    assert (result["status"], result["exit_code"]) == ("timed_out", None)
    assert 7000 <= result["script_ms"] < 10_000


def test_script_that_kills_the_inner_part_cannot_look_successful(box: Box) -> None:
    result = box.run("import os,signal\nos.kill(os.getppid(),signal.SIGKILL)")
    assert (result["status"], result["exit_code"]) == ("sandbox_failed", None)


@pytest.mark.parametrize("folder", ["out", "status"])
def test_replaced_folders_are_not_followed(box: Box, tmp_path: Path, folder: str) -> None:
    """A link in place of a shared folder must not lead the runner to its own files."""
    secret = tmp_path / "private"
    secret.mkdir()
    (secret / "status.json").write_text('{"stage":"finished","exit_code":0,"script_ms":1}')
    script = (
        "import os,pathlib,shutil\n"
        f"p=pathlib.Path(os.environ['BLUEBOX_OUTPUT_DIR']).parent/{folder!r}\n"
        f"shutil.rmtree(p)\np.symlink_to({str(secret)!r})\n"
    )
    result = box.run(script)
    assert result["files"] == []
    if folder == "out":
        assert result["status"] == "output_rejected"
        assert "replaced" in result["reason"]
    assert not list(box.output.rglob("files"))


def test_odd_status_files_count_as_none(tmp_path: Path) -> None:
    path = tmp_path / "status/status.json"
    path.parent.mkdir()
    assert runner.read_status(tmp_path) == {}
    for text in ("", "[]", "{", "[" * 50_000, '{"a":"' + "x" * 70_000 + '"}'):
        path.write_text(text)
        assert runner.read_status(tmp_path) == {}
    path.unlink()
    (tmp_path / "real").write_text('{"stage":"finished"}')
    path.symlink_to(tmp_path / "real")
    assert runner.read_status(tmp_path) == {}
    path.unlink()
    os.mkfifo(path)
    assert runner.read_status(tmp_path) == {}


# --- the same faults through the whole tool --------------------------------------------------


@pytest.mark.parametrize(
    ("fault", "category", "code", "state"),
    [
        ("no_launcher", "sandbox_failed", 10, "closed"),
        ("network_open", "isolation_failed", 10, "closed"),
        ("delete_fails", "sandbox_unconfirmed", 20, "held"),
    ],
)
def test_faults_reach_the_user(
    bench: Bench, fault: str, category: str, code: int, state: str
) -> None:
    (bench.cloud.root / "timing.json").write_text(json.dumps({"sandbox_fault": fault}))
    lifecycle = bench.lifecycle()
    record = lifecycle.finish(lifecycle.submit(bench.request(), bench.out()).run_id)
    assert record.data["workload"]["category"] == category
    assert (exit_code(record), record.state) == (code, state)
    assert not bench.out().exists()
    assert bench.started() == 1, "a sandbox failure is never retried"


def test_one_bad_task_spoils_the_run(bench: Bench) -> None:
    bench.script.write_text(
        "import os,signal\n"
        "if os.environ['BLUEBOX_TASK_INDEX']=='1': os.kill(os.getppid(),signal.SIGKILL)"
    )
    lifecycle = bench.lifecycle()
    record = lifecycle.finish(lifecycle.submit(bench.request(tasks=2), bench.out()).run_id)
    assert record.data["workload"]["category"] == "sandbox_failed"
    assert exit_code(record) == 10


def test_plan_names_the_isolation(bench: Bench) -> None:
    plan = bench.lifecycle().plan(bench.request())
    assert plan["isolation"] == "sandbox-template-1"
    assert bench.cloud.writes == 0
