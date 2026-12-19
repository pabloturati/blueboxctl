"""Real processes: the command line is killed, and the fake provider keeps going.

This proves the tool's control flow. It does not prove anything about Google Cloud.
"""

from __future__ import annotations

import json
import os
import signal
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

import pytest
from conftest import OK_SCRIPT, RAW_CONFIG, STUDY

from blueboxctl.simulator.cloud import FakeCloud

CLI = Path(__file__).with_name("fake_cli.py")
STUBBORN = Path(__file__).parents[1] / "workloads/stubborn.py"


class Shell:
    def __init__(self, folder: Path, env: dict[str, str]) -> None:
        self.folder, self.env = folder, env
        self.cloud = FakeCloud(folder / "cloud")
        lines = [f"{key} = {json.dumps(value)}" for key, value in RAW_CONFIG.items()]
        (folder / "config.toml").write_text("\n".join(lines))
        (folder / "task.py").write_text(OK_SCRIPT)

    def study(self) -> None:
        with (self.folder / "config.toml").open("a") as config:
            config.write("\n" + STUDY)

    def start(self, *arguments: str) -> subprocess.Popen[str]:
        return subprocess.Popen(
            [sys.executable, CLI, *arguments, "--json"],
            cwd=self.folder,
            env=self.env,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            # Ctrl-C works, also if the tests themselves run in the background, which ignores it.
            preexec_fn=lambda: signal.signal(signal.SIGINT, signal.SIG_DFL),
        )

    def call(self, *arguments: str) -> tuple[int, dict[str, Any]]:
        process = self.start(*arguments)
        output, errors = process.communicate(timeout=60)
        assert output, errors
        return process.returncode, json.loads(output)

    def started(self) -> int:
        log = self.cloud.root / "started.log"
        return len(log.read_text().splitlines()) if log.exists() else 0

    def wait_for_log(self, text: str) -> None:
        for _ in range(400):
            for path in (self.cloud.root / "executions").glob("*.log"):
                if text in path.read_text():
                    return
            time.sleep(0.05)
        raise AssertionError(f"{text!r} never appeared")


@pytest.fixture
def shell(tmp_path: Path, child_env: dict[str, str]) -> Shell:
    return Shell(tmp_path, child_env)


def test_killed_client_is_recovered_by_a_new_process(shell: Shell) -> None:
    (shell.folder / "slow.py").write_text(
        "import time\nprint('working', flush=True)\ntime.sleep(3)\n" + OK_SCRIPT
    )
    client = shell.start("run", "slow.py", "--timeout", "30s", "--out", "result")
    shell.wait_for_log("working")
    client.send_signal(signal.SIGKILL)
    client.communicate()
    _, listing = shell.call("list", "--active")
    run_id = listing["runs"][0]["run_id"]
    code, data = shell.call("fetch", run_id)
    assert (code, data["state"]) == (0, "closed")
    assert (shell.folder / "result/task-0/index.txt").read_text() == "0"
    assert shell.started() == 1
    assert shell.call("reconcile")[1]["leftovers"] == []


def test_lost_client_and_stubborn_script_are_ended_by_the_provider(shell: Shell) -> None:
    """Rehearsal of E13 with short provider limits: 3 s limit, 2 s grace."""
    (shell.cloud.root / "timing.json").write_text('{"timeout": 3, "grace": 2}')
    client = shell.start("run", str(STUBBORN), "--timeout", "60s", "--provider-stop-test")
    shell.wait_for_log("heartbeat 0")
    client.send_signal(signal.SIGKILL)
    client.communicate()
    run_id = shell.call("list")[1]["runs"][0]["run_id"]
    code, data = shell.call("fetch", run_id)
    observed = data["observed"]
    assert observed["provider_state"] == "failed"
    assert observed["tasks"][0]["exit_code"] == -signal.SIGKILL
    assert data["workload"]["tasks_with_valid_result"] == 0
    assert data["workload"]["status"] in ("failed", "timed_out")
    assert code in (10, 11)
    assert data["cleanup"]["status"] == "verified"
    assert shell.cloud.count("cancel_execution") == 0, "a lost client is not a cancellation"
    assert shell.started() == 1


def test_interrupt_stops_watching_without_cancelling(shell: Shell) -> None:
    (shell.folder / "slow.py").write_text("import time\nprint('working',flush=True)\ntime.sleep(9)")
    client = shell.start("run", "slow.py", "--timeout", "30s")
    shell.wait_for_log("working")
    client.send_signal(signal.SIGINT)
    _, errors = client.communicate(timeout=10)
    assert client.returncode == 20
    assert "blueboxctl fetch r" in errors
    assert "blueboxctl cancel r" in errors
    assert shell.cloud.count("cancel_execution") == 0
    run_id = shell.call("list")[1]["runs"][0]["run_id"]
    assert shell.call("fetch", run_id)[0] == 0


def test_cancel_from_a_second_process(shell: Shell) -> None:
    (shell.folder / "slow.py").write_text(
        "import time\nprint('working',flush=True)\ntime.sleep(30)"
    )
    code, data = shell.call("run", "slow.py", "--timeout", "60s", "--detach")
    assert code == 0
    shell.wait_for_log("working")
    codes = [shell.call("cancel", data["run_id"])[0] for _ in range(2)]
    assert codes == [12, 12]
    assert shell.cloud.count("cancel_execution") == 1


def test_many_processes_with_one_key_start_one_job(shell: Shell) -> None:
    clients = [
        shell.start("run", "task.py", "--timeout", "30s", "--idempotency-key", "same", "--out", "o")
        for _ in range(6)
    ]
    results = [client.communicate(timeout=90) for client in clients]
    assert [client.returncode for client in clients] == [0] * 6, results
    assert shell.started() == 1
    assert shell.cloud.count("create_job") == 1
    assert len({json.loads(output)["run_id"] for output, _ in results}) == 1


def test_processes_with_different_keys_respect_the_active_limit(shell: Shell) -> None:
    (shell.folder / "slow.py").write_text("import time\ntime.sleep(4)")
    clients = [shell.start("run", "slow.py", "--timeout", "30s", "--detach") for _ in range(6)]
    for client in clients:
        client.communicate(timeout=60)
    assert sorted(client.returncode for client in clients) == [0, 0, 3, 3, 3, 3]
    assert shell.started() == 2
    assert os.environ["BLUEBOX_OFFLINE"] == "1"


def test_processes_racing_with_32_tasks_start_one_run(shell: Shell) -> None:
    """The study policy allows one run at a time, however many clients ask at once."""
    shell.study()
    options = ("--timeout", "60s", "--tasks", "32", "--detach")
    (shell.folder / "slow.py").write_text("import time\ntime.sleep(5)\n" + OK_SCRIPT)
    clients = [shell.start("run", "slow.py", *options) for _ in range(4)]
    results = [(client.communicate(timeout=90)[0], client.returncode) for client in clients]
    assert sorted(code for _, code in results) == [0, 3, 3, 3], results
    (run_id,) = [json.loads(output)["run_id"] for output, code in results if code == 0]
    refusals = {json.loads(output)["error"]["code"] for output, code in results if code == 3}
    assert refusals == {"too_many_active"}
    code, data = shell.call("fetch", run_id)
    assert (code, data["workload"]["tasks_with_valid_result"]) == (0, 32)
    assert shell.started() == shell.cloud.count("create_job") == 1


def test_processes_with_one_key_and_32_tasks_start_one_job(shell: Shell) -> None:
    shell.study()
    options = ("--timeout", "60s", "--tasks", "32", "--idempotency-key", "same", "--out", "o")
    clients = [shell.start("run", "task.py", *options) for _ in range(4)]
    results = [client.communicate(timeout=90) for client in clients]
    assert [client.returncode for client in clients] == [0] * 4, results
    assert shell.started() == shell.cloud.count("create_job") == 1
    assert len(list((shell.folder / "o").glob("task-*/index.txt"))) == 32


def test_unrelated_secrets_are_never_stored_or_printed_by_the_command_line(shell: Shell) -> None:
    """Made-up secrets in the caller's environment. What the script itself sees is checked in
    test_runner.py and test_sandbox.py."""
    canary = "canary-7f3a91-not-a-real-secret"
    names = ("OTHER_SERVICE_API_KEY", "SOME_SESSION_TOKEN", "AWS_SECRET_ACCESS_KEY")
    shell.env = shell.env | {name: canary for name in names} | {"BLUEBOX_DEBUG": "1"}
    (shell.folder / "show.py").write_text(
        "import os\nprint('names', sorted(os.environ))\nprint(dict(os.environ))\n" + OK_SCRIPT
    )
    (shell.folder / "bad.py").write_text("raise RuntimeError('stop')\n")
    said = ""
    for script in ("show.py", "bad.py"):
        client = shell.start("run", script, "--timeout", "20s", "--detach")
        output, errors = client.communicate(timeout=60)
        run_id = json.loads(output)["run_id"]
        said += output + errors
        shell.call("status", run_id)
        for _ in range(200):
            _, seen = shell.call("status", run_id)
            if seen["compute_state"] == "ended":
                break
            time.sleep(0.05)
        said += json.dumps(shell.call("logs", run_id)[1])
        files = [path for path in shell.folder.rglob("*") if path.is_file()]
        assert len(files) > 5
        for path in files:
            data = path.read_bytes()
            assert canary.encode() not in data, path
        said += json.dumps(shell.call("fetch", run_id)[1])
    # One error path that ends before anything is sent.
    said += json.dumps(shell.call("run", "absent.py")[1])
    assert "names" in said
    assert canary not in said
    assert not any(name in said for name in names)
