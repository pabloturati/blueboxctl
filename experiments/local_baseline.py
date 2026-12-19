"""E01: time the workload on this computer. Local only; no cloud, no network.

Usage: local_baseline.py OUTPUT.jsonl [--repeats 5] [--sizes short medium long]
       [--processes 1] [--at-once N]

``--processes`` is the number of parts. ``--at-once`` runs them through a queue, N at a
time (default: all together). A queue keeps fast and slow cores equally busy.

Each observation starts fresh interpreter processes. ``process_ms`` covers the whole
process; ``makespan_ms`` for a split run goes from the first start to the last exit.
``verified_ms`` also covers reading, merging and checking the results.
"""

import argparse
import datetime
import json
import os
import platform
import subprocess
import sys
import tempfile
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any

ROOT = Path(__file__).parents[1]
sys.path.insert(0, str(ROOT / "workloads"))

from merge import checksum, merge  # type: ignore[import-not-found]  # noqa: E402


def observe(size: str, parts: int, at_once: int) -> dict[str, Any]:
    parameters = ROOT / f"workloads/params/{size}.json"
    load = os.getloadavg()[0]
    with tempfile.TemporaryDirectory() as folder:
        inputs = Path(folder) / "in"
        inputs.mkdir()
        (inputs / "params.json").write_bytes(parameters.read_bytes())
        outputs = [Path(folder) / f"out-{index}" for index in range(parts)]
        started_at = datetime.datetime.now(datetime.UTC).isoformat(timespec="seconds")
        began = time.monotonic()

        def part(index: int) -> int:
            outputs[index].mkdir()
            env = {
                "PATH": os.environ["PATH"],
                "BLUEBOX_INPUT_DIR": str(inputs),
                "BLUEBOX_OUTPUT_DIR": str(outputs[index]),
                "BLUEBOX_TASK_INDEX": str(index),
                "BLUEBOX_TASK_COUNT": str(parts),
            }
            command = [sys.executable, str(ROOT / "workloads/collatz.py")]
            return subprocess.run(command, env=env, stdout=subprocess.DEVNULL).returncode

        with ThreadPoolExecutor(at_once) as pool:
            codes = list(pool.map(part, range(parts)))
        makespan = time.monotonic() - began
        results = [json.loads((output / "histogram.json").read_text()) for output in outputs]
        digest = checksum(merge(results))
        verified = time.monotonic() - began
    frozen = json.loads((ROOT / "workloads/collatz.v1.json").read_text())["sizes"].get(size)
    return {
        "experiment_id": "E01",
        "environment": "local",
        "size": size,
        "limit": results[0]["limit"],
        "workload_version": results[0]["workload_version"],
        "processes": parts,
        "at_once": at_once,
        "makespan_ms": round(makespan * 1000),
        "verified_ms": round(verified * 1000),
        "exit_codes": codes,
        "sha256": digest,
        "matches_frozen": digest == frozen["sha256"] if frozen else None,
        "started_at_utc": started_at,
        "load_average_before": round(load, 2),
        "python_version": platform.python_version(),
        "machine": platform.machine(),
    }


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("output", type=Path)
    parser.add_argument("--repeats", type=int, default=5)
    parser.add_argument("--sizes", nargs="+", default=["short", "medium", "long"])
    parser.add_argument("--processes", type=int, default=1)
    parser.add_argument("--at-once", type=int)
    options = parser.parse_args()
    at_once = options.at_once or options.processes
    with options.output.open("a") as handle:
        for size in options.sizes:
            for _ in range(options.repeats):
                record = observe(size, options.processes, at_once)
                handle.write(json.dumps(record, sort_keys=True) + "\n")
                handle.flush()
                print(size, options.processes, at_once, record["makespan_ms"], "ms", flush=True)


if __name__ == "__main__":
    main()
