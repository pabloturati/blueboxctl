"""The plain gcloud baseline: the same job as the tool's, and never more than one start.

A stub replaces gcloud. Whether the real command accepts the file is unknown until it runs.
"""

from __future__ import annotations

import json
import os
import subprocess
from pathlib import Path
from typing import Any

import pytest
import yaml
from conftest import IMAGE, RAW_CONFIG, Bench

from blueboxctl import runner
from blueboxctl.gcp import build_job
from blueboxctl.provider import JobSpec

ROOT = Path(__file__).parents[1]
RAW = yaml.safe_load((ROOT / "experiments/native/job.yaml").read_text())

STUB = """#!/bin/bash
echo "$*" >> "$STUB_LOG"
case "$*" in
  *"$STUB_FAIL"*) exit 1;;
  "run jobs executions list"*) echo one; [[ "$STUB_TWICE" ]] && echo two; exit 0;;
  "storage cp "*histogram.json*) cp "$STUB_RESULT" "${@: -2:1}";;
  "storage ls"*) echo "ERROR: One or more URLs matched no objects." >&2; exit 1;;
esac
exit 0
"""


def test_native_job_matches_the_tool(bench: Bench) -> None:
    bench.policy(max_output_mib=1)
    request = bench.request(timeout="480s")  # medium limit since the first live session
    tool = build_job(
        JobSpec(
            name="n",
            labels={},
            image=IMAGE,
            worker_identity="w",
            cpu=1,
            memory_mib=2048,
            tasks=1,
            provider_timeout_s=request.provider_timeout_s,
            bucket="b",
            prefix="runs/x/",
            input_volume_mib=request.input_volume_mib,
            work_volume_mib=request.work_volume_mib,
        )
    )
    ours = tool.template.template
    spec = RAW["spec"]["template"]["spec"]
    task = spec["template"]["spec"]
    (container,) = task["containers"]
    assert (spec["taskCount"], spec["parallelism"], task["maxRetries"]) == (1, 1, 0)
    assert int(task["timeoutSeconds"]) == ours.timeout.seconds == 510
    # the script limit inside the native job equals the tool's
    assert f"timeout {request.provider_timeout_s - 30} " in container["args"][0]
    assert container["resources"]["limits"] == dict(ours.containers[0].resources.limits)
    assert container["sandboxLauncher"] is True
    assert [item["name"] for item in task["sandboxes"]["templates"]] == [runner.TEMPLATE]
    assert {m["name"]: m["mountPath"] for m in container["volumeMounts"]} == {
        m.name: m.mount_path for m in ours.containers[0].volume_mounts
    }
    sizes = {v["name"]: v["emptyDir"]["sizeLimit"] for v in task["volumes"] if "emptyDir" in v}
    assert sizes == {v.name: v.empty_dir.size_limit for v in ours.volumes if v.empty_dir}


def test_native_sandbox_flags_match_the_runner(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[list[str]] = []
    monkeypatch.setattr(
        runner.Sandbox, "_call", lambda self, limit, *arguments: calls.append([*arguments]) or 0
    )
    runner.Sandbox("x").start()
    (container,) = RAW["spec"]["template"]["spec"]["template"]["spec"]["containers"]
    words = container["args"][0].replace("\\\n", " ").split()
    # The tool starts an idle session first; `sandbox do` runs the script directly.
    for flag in calls[0][: calls[0].index("--")]:
        assert flag in ("run", "--detach", "x") or flag in words
    assert "--allow-egress" not in words
    script = container["args"][0]
    assert subprocess.run(["sh", "-n"], input=script, text=True, check=False).returncode == 0


def native(tmp_path: Path, **stub: str) -> tuple[int, list[str]]:
    stub_path = tmp_path / "bin/gcloud"
    stub_path.parent.mkdir()
    stub_path.write_text(STUB)
    stub_path.chmod(0o755)
    (tmp_path / "result.json").write_text('{"workload_version": 1}')
    env = {
        "PATH": f"{stub_path.parent}:{os.environ['PATH']}",
        "PROJECT": RAW_CONFIG["project"],
        "REGION": RAW_CONFIG["region"],
        "BUCKET": RAW_CONFIG["bucket"],
        "WORKER": RAW_CONFIG["worker_identity"],
        "IMAGE": IMAGE,
        "STUB_LOG": str(tmp_path / "log"),
        "STUB_FAIL": "nothing fails",
        "STUB_TWICE": "",
        "STUB_RESULT": str(tmp_path / "result.json"),
    } | stub
    done = subprocess.run(
        [ROOT / "experiments/native/run.sh"], env=env, capture_output=True, text=True, check=False
    )
    log = tmp_path / "log"
    return done.returncode, log.read_text().splitlines() if log.exists() else []


def count(log: list[str], command: str) -> int:
    return sum(line.startswith(command) for line in log)


@pytest.mark.parametrize(
    ("stub", "executions"),
    [
        ({"STUB_FAIL": "run jobs replace"}, 0),
        ({"STUB_FAIL": "run jobs execute "}, 1),
        ({"STUB_TWICE": "1"}, 1),
        ({"IMAGE": "python:3.12-slim"}, 0),
    ],
)
def test_native_script_stops_and_never_repeats(
    tmp_path: Path, stub: dict[str, Any], executions: int
) -> None:
    code, log = native(tmp_path, **stub)
    assert code == 20
    assert count(log, "run jobs execute ") == executions
    assert count(log, "run jobs replace") <= 1
    assert count(log, "run jobs delete") == count(log, "storage rm") == 0, "evidence is kept"


def test_native_script_runs_once_and_cleans_up(tmp_path: Path) -> None:
    """The real medium result is not stored, so the checksum step is made to agree."""
    frozen = json.loads((ROOT / "workloads/collatz.v1.json").read_text())["sizes"]["medium"]
    fake = tmp_path / "bin"
    code, log = native(tmp_path)
    assert code == 20, "a wrong checksum stops before cleanup"
    assert count(log, "run jobs delete") == 0
    (fake / "python3").write_text(f"#!/bin/bash\necho checksum {frozen['sha256']}\n")
    (fake / "python3").chmod(0o755)
    (tmp_path / "log").unlink()
    (fake / "gcloud").unlink()
    (fake / "python3").rename(tmp_path / "python3")
    fake.rmdir()
    env_path = tmp_path / "python3"
    code, log = native(tmp_path, PATH=f"{tmp_path}/bin:{env_path.parent}:{os.environ['PATH']}")
    assert code == 0, log
    assert count(log, "run jobs execute ") == count(log, "run jobs replace") == 1
    assert count(log, "run jobs delete") == count(log, "storage rm") == 1
    assert all("--project=" in line for line in log)
