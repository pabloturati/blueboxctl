"""The container-side runner, as a real local process."""

from __future__ import annotations

import hashlib
import json
import os
import signal
import subprocess
import sys
import time
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest

from blueboxctl import runner
from blueboxctl.simulator.sandbox import kill_tree, process_tree

RUNNER = Path(runner.__file__)
CONTAINER = ("-I", "-m", "blueboxctl.simulator.container")


class Box:
    """A run's input and output folders, the way the container would see them."""

    def __init__(self, root: Path) -> None:
        self.root, self.starts = root, 0
        self.processes: list[subprocess.Popen[bytes]] = []
        self.arguments: list[str] = []  # what the job adds to the runner's command line
        self.input = root / "in"
        self.output = root / "out"
        (self.input / "script").mkdir(parents=True)
        (self.input / "inputs").mkdir()
        self.output.mkdir()

    def prepare(self, script: str, **changes: Any) -> None:
        path = self.input / "script/task.py"
        path.write_text(script)
        spec = {
            "schema_version": 1,
            "run_id": "r1",
            "spec_hash": "0" * 64,
            "script": "script/task.py",
            "files": {"script/task.py": hashlib.sha256(path.read_bytes()).hexdigest()},
            "task_count": 1,
            "timeout_s": 20,
            "not_after_unix": time.time() + 60,
            "max_output_bytes": 100_000,
            "max_files": 5,
            "max_log_bytes": 2000,
        } | changes
        (self.input / "spec.json").write_text(json.dumps(spec))

    def start(self, **env: str) -> subprocess.Popen[bytes]:
        """Each start is a new container with its own empty in-memory volumes."""
        self.starts += 1
        box = {"FAKE_BOX": str(self.root / f"box-{self.starts}")}
        process = subprocess.Popen(
            [sys.executable, *CONTAINER, RUNNER, self.input, self.output, *self.arguments],
            env={"PATH": os.environ["PATH"], "SECRET_MARK": "x"} | box | env,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            start_new_session=True,
        )
        self.processes.append(process)
        return process

    def close(self) -> None:
        """End whatever is left, also after a failed test.

        Each part has a session of its own, as in the cloud, so no single signal reaches all
        of them. A part that has lost its parent is found by this box's folder.
        """
        running = [process.pid for process in self.processes if process.poll() is None]
        kill_tree(*running, naming=f"{self.root}/")
        for process in self.processes:
            process.wait(10)
            if process.stdout is not None:
                process.stdout.close()

    def run(self, script: str, env: dict[str, str] | None = None, **changes: Any) -> dict[str, Any]:
        self.prepare(script, **changes)
        process = self.start(**(env or {}))
        self.log = process.communicate(timeout=30)[0]
        self.code = process.returncode
        return self.result()

    def result(self, index: int = 0) -> dict[str, Any]:
        value: dict[str, Any] = json.loads((self.output / f"task-{index}/result.json").read_text())
        return value


@pytest.fixture
def box(tmp_path: Path) -> Iterator[Box]:
    made = Box(tmp_path)
    yield made
    made.close()


FROZEN = "import os,signal,time\nos.kill(os.getppid(),signal.SIGSTOP)\ntime.sleep(60)"


def wait_until_frozen(box: Box) -> None:
    """The sandboxed part is started, and stopped by its own script."""
    for _ in range(200):
        status = box.root / f"box-{box.starts}" / runner.WORK_VOLUME / "status/status.json"
        if status.exists() and len(process_tree(naming=f"{box.root}/")) >= 3:
            time.sleep(0.3)
            return
        time.sleep(0.05)
    raise AssertionError("the script did not start")


@pytest.mark.parametrize("how", ["container frozen", "container killed"])
def test_nothing_survives_a_test_that_stops_half_way(box: Box, how: str) -> None:
    """Seen once: a whole tree that was still there two days after its test."""
    box.prepare(FROZEN)
    process = box.start()
    wait_until_frozen(box)
    process.send_signal(signal.SIGSTOP if how == "container frozen" else signal.SIGKILL)
    box.close()
    time.sleep(0.2)
    assert process_tree(naming=f"{box.root}/") == []


def test_a_container_ends_itself_if_the_test_run_was_killed(box: Box) -> None:
    box.prepare(FROZEN)
    process = box.start(FAKE_LIFE_S="2")
    assert process.wait(10) == -signal.SIGKILL
    time.sleep(0.2)
    assert process_tree(naming=f"{box.root}/") == []


WRITE = "import os,pathlib\nout=pathlib.Path(os.environ['BLUEBOX_OUTPUT_DIR'])\n"


def test_success_hashes_every_output(box: Box) -> None:
    result = box.run(WRITE + "(out/'d').mkdir();(out/'d/a.txt').write_text('abc')\nprint('hi')")
    assert (result["status"], result["exit_code"], box.code) == ("succeeded", 0, 0)
    digest = hashlib.sha256(b"abc").hexdigest()
    assert result["files"] == [{"path": "d/a.txt", "size": 3, "sha256": digest}]
    assert (box.output / "task-0/files/d/a.txt").read_text() == "abc"
    assert b"hi" in box.log


def test_failure_keeps_the_exit_code_and_earlier_outputs(box: Box) -> None:
    result = box.run(WRITE + "(out/'a').write_text('1')\nraise SystemExit(7)")
    assert (result["status"], result["exit_code"], box.code) == ("failed", 7, 7)
    assert len(result["files"]) == 1


def test_script_environment_is_clean(box: Box) -> None:
    result = box.run("import os,sys\nsys.exit('SECRET_MARK' in os.environ)")
    assert result["status"] == "succeeded"


def test_deadline_stops_the_script(box: Box) -> None:
    result = box.run("import time\ntime.sleep(60)", timeout_s=1)
    assert result["status"] == "timed_out"
    assert 1000 <= result["script_ms"] < 5000
    assert box.code == 1


def test_deadline_kills_a_script_that_ignores_sigterm(
    box: Box, monkeypatch: pytest.MonkeyPatch
) -> None:
    script = "import signal,time\nsignal.signal(signal.SIGTERM,signal.SIG_IGN)\ntime.sleep(60)"
    result = box.run(script, timeout_s=1)
    assert result["status"] == "timed_out"
    assert result["exit_code"] == -signal.SIGKILL
    assert result["script_ms"] >= 1000 + runner.TERM_GRACE_S * 1000


def test_background_processes_do_not_survive(box: Box) -> None:
    script = (
        "import subprocess,sys\n"
        "p=subprocess.Popen([sys.executable,'-c','import time;time.sleep(60)'])\n"
        "print('pid',p.pid)"
    )
    assert box.run(script)["status"] == "succeeded"
    pid = int(box.log.split(b"pid ")[1].split()[0])
    time.sleep(0.2)
    with pytest.raises(ProcessLookupError):
        os.kill(pid, 0)


def test_late_start_never_runs_the_script(box: Box) -> None:
    result = box.run(WRITE + "(out/'a').write_text('1')", not_after_unix=time.time() - 1)
    assert result["status"] == "refused"
    assert result["script_ms"] is None
    assert box.code == 1


def test_changed_input_never_runs(box: Box) -> None:
    result = box.run("print(1)", files={"script/task.py": "0" * 64})
    assert (result["status"], result["script_ms"]) == ("refused", None)


def test_wrong_task_count_never_runs(box: Box) -> None:
    result = box.run("print(1)", {"CLOUD_RUN_TASK_COUNT": "2"})
    assert result["status"] == "refused"


@pytest.mark.parametrize(
    "script",
    [
        "(out/'big').write_bytes(b'x'*200_000)",
        "[(out/f'f{i}').write_text('1') for i in range(6)]",
        "(out/'link').symlink_to('/etc/hosts')",
        "(out/'bad name').write_text('1')",
        "os.mkfifo(out/'pipe')",
        "[(out/f'd{i}').mkdir() for i in range(1001)]",
        "(out/'d').mkdir();(out/'d/a').write_text('1');(out/'b').write_text('1');(out/'d').chmod(0)",
        "os.chdir(out)\nfor i in range(60):\n os.mkdir('x'*90);os.chdir('x'*90)",
    ],
)
def test_outputs_that_break_a_rule_are_not_published(box: Box, script: str) -> None:
    result = box.run(WRITE + script)
    for path in box.root.glob("box-*/sandbox-work/out/d"):
        path.chmod(0o755)  # so that the test folder can be removed
    assert (result["status"], result["files"]) == ("output_rejected", [])
    assert box.code == 1


def test_folders_do_not_count_as_files(box: Box) -> None:
    script = (
        "for i in range(5):\n d=out/f'n{i}/a/b'; d.mkdir(parents=True); (d/'r').write_text('1')"
    )
    result = box.run(WRITE + script)  # at most 5 files
    assert (result["status"], len(result["files"])) == ("succeeded", 5)


def test_folders_have_a_limit_of_their_own(tmp_path: Path) -> None:
    for number in range(runner.MAX_FOLDERS):
        (tmp_path / f"d{number}").mkdir()
    assert runner.scan_outputs(tmp_path, 10, 5) == []
    assert runner.over_limit(tmp_path, 10, 5) is None
    (tmp_path / "d0/one-more").mkdir()
    with pytest.raises(runner.Rejected, match="more than 1000 output folders"):
        runner.scan_outputs(tmp_path, 10, 5)
    assert runner.over_limit(tmp_path, 10, 5) == "more than 1000 output folders"


def test_a_path_too_long_for_the_system_is_rejected(box: Box) -> None:
    deep = "os.chdir(out)\nfor i in range(60):\n os.mkdir('x'*90);os.chdir('x'*90)"
    result = box.run(WRITE + deep, max_files=100)
    assert (result["status"], result["files"]) == ("output_rejected", [])
    assert "cannot be read" in result["reason"]


def test_an_output_that_cannot_be_copied_is_rejected(
    box: Box, monkeypatch: pytest.MonkeyPatch
) -> None:
    box.prepare("print(1)")
    outputs = box.root / "made"
    outputs.mkdir()
    (outputs / "a").write_text("1")

    def full(source: Path, target: Path) -> None:
        raise OSError(28, "No space left on device")

    monkeypatch.setattr(runner.shutil, "copyfile", full)
    with pytest.raises(runner.Rejected, match="cannot be copied"):
        runner.Runner(box.input, box.output, {}).publish(outputs)


@pytest.mark.parametrize("problems", [5, None, "text", {"a": 1}])
def test_a_forged_isolation_claim_still_gives_a_result(box: Box, problems: Any) -> None:
    box.prepare("print(1)")
    task = runner.Runner(box.input, box.output, {})
    with pytest.raises(runner.SandboxError) as caught:
        task.settle(None, {"stage": "isolation_failed", "problems": problems})
    assert (caught.value.status, str(caught.value)) == (
        "isolation_failed", "isolation check failed",
    )  # fmt: skip


def test_endless_output_is_stopped_early(box: Box) -> None:
    script = (
        WRITE + "import time\nf=(out/'big').open('wb')\n"
        "while True:\n f.write(b'x'*50_000);f.flush();time.sleep(0.05)"
    )
    result = box.run(script)
    assert result["status"] == "output_rejected"
    assert result["script_ms"] < 10_000


def test_log_is_capped_but_the_script_is_not_blocked(box: Box) -> None:
    result = box.run("print('x'*500_000)")
    assert result["status"] == "succeeded"
    assert result["log_truncated"] is True
    assert result["log_bytes"] == 500_001
    assert len(box.log) < 2200


def test_log_lines_are_capped_too(box: Box) -> None:
    result = box.run("import sys\nsys.stdout.write('a\\n' * 30_000)", max_log_bytes=1 << 20)
    assert (result["status"], result["log_truncated"]) == ("succeeded", True)
    assert box.log.count(b"a\n") == runner.MAX_LOG_LINES
    assert b"log limit reached" in box.log


def test_exactly_the_line_limit_is_not_cut(box: Box) -> None:
    result = box.run("import sys\nsys.stdout.write('a\\n' * 10_000)", max_log_bytes=1 << 20)
    assert result["log_truncated"] is False
    assert b"log limit" not in box.log


def test_stop_request_ends_quickly_with_a_result(box: Box) -> None:
    box.prepare("import time\nprint('up',flush=True)\ntime.sleep(60)")
    process = box.start()
    assert process.stdout is not None
    assert process.stdout.readline() == b"up\n"
    began = time.monotonic()
    process.send_signal(signal.SIGTERM)
    process.communicate(timeout=10)
    assert time.monotonic() - began < 5
    assert box.result()["status"] == "stopped"
    assert process.returncode == 1


def test_provider_stop_test_ignores_deadline_and_sigterm(box: Box) -> None:
    script = "import signal,time\nsignal.signal(signal.SIGTERM,signal.SIG_IGN)\nprint('up',flush=True)\ntime.sleep(60)"  # noqa: E501
    box.prepare(script, timeout_s=1, provider_stop_test=True)
    process = box.start()
    assert process.stdout is not None
    assert process.stdout.readline() == b"up\n"
    process.send_signal(signal.SIGTERM)
    time.sleep(2)
    assert process.poll() is None, "only SIGKILL may end this fixture"
    kill_tree(process.pid)
    process.communicate(timeout=5)
    assert not (box.output / "task-0/result.json").exists()


def test_reattempt_does_not_repeat_the_work(box: Box) -> None:
    first = box.run("print(1)")
    process = box.start(CLOUD_RUN_TASK_ATTEMPT="1")
    process.communicate(timeout=10)
    assert process.returncode == 1
    assert box.result() == first


@pytest.mark.parametrize("left", ["result.json", "started"])
def test_a_second_start_numbered_zero_does_not_repeat_the_work(box: Box, left: str) -> None:
    """The second case is a first start that died before it could write a result."""
    box.run(WRITE + "import time\n(out/'t').write_text(str(time.time()))\nprint('SCRIPT RAN')")
    task = box.output / "task-0"
    for name in {"result.json", "started"} - {left}:
        (task / name).unlink()
    before = {path: path.read_bytes() for path in task.rglob("*") if path.is_file()}
    process = box.start()
    log = process.communicate(timeout=10)[0]
    assert process.returncode == 1
    assert b"SCRIPT RAN" not in log
    assert {path: path.read_bytes() for path in task.rglob("*") if path.is_file()} == before


def test_reattempt_without_a_first_result_is_refused(box: Box) -> None:
    result = box.run("print(1)", {"CLOUD_RUN_TASK_ATTEMPT": "1"})
    assert (result["status"], result["script_ms"]) == ("refused", None)


def test_parallel_tasks_have_separate_folders(box: Box) -> None:
    box.prepare(WRITE + "(out/'i').write_text(os.environ['BLUEBOX_TASK_INDEX'])", task_count=3)
    processes = [box.start(CLOUD_RUN_TASK_INDEX=str(i), CLOUD_RUN_TASK_COUNT="3") for i in range(3)]
    for process in processes:
        process.communicate(timeout=20)
    for index in range(3):
        assert box.result(index)["task_index"] == index
        assert (box.output / f"task-{index}/files/i").read_text() == str(index)


def test_runner_is_standalone() -> None:
    """It is uploaded alone, so it may import only the standard library."""
    modules = {
        line.split()[1].split(".")[0]
        for line in RUNNER.read_text().splitlines()
        if line.startswith(("import ", "from "))
    }
    assert modules <= set(sys.stdlib_module_names)
