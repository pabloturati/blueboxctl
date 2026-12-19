"""Workload version 1: Collatz step counts. Integers only, single-threaded.

For every n from 1 to ``limit``, count the steps to reach 1. Task i of k takes the
numbers where n mod k equals i. The partial results add up to the same totals for
any number of tasks, on any machine.

Runs alone (BLUEBOX_INPUT_DIR and BLUEBOX_OUTPUT_DIR set by hand) or under the tool.
"""

import json
import os
import time
from pathlib import Path

WORKLOAD_VERSION = 1


def count_steps(limit: int, index: int, count: int) -> dict:
    histogram: dict[int, int] = {}
    best_steps, best_n = -1, 0
    for start in range(index or count, limit + 1, count):
        n, steps = start, 0
        while n != 1:
            n = n // 2 if n % 2 == 0 else 3 * n + 1
            steps += 1
        histogram[steps] = histogram.get(steps, 0) + 1
        if steps > best_steps:  # the smallest n wins a tie
            best_steps, best_n = steps, start
    return {
        "workload_version": WORKLOAD_VERSION,
        "limit": limit,
        "histogram": {str(key): histogram[key] for key in sorted(histogram)},
        "longest": {"steps": best_steps, "n": best_n},
    }


def main() -> None:
    parameters = json.loads((Path(os.environ["BLUEBOX_INPUT_DIR"]) / "params.json").read_text())
    index = int(os.environ.get("BLUEBOX_TASK_INDEX", "0"))
    count = int(os.environ.get("BLUEBOX_TASK_COUNT", "1"))
    began = time.monotonic()
    result = count_steps(parameters["limit"], index, count)
    seconds = time.monotonic() - began
    text = json.dumps(result, sort_keys=True, separators=(",", ":"))
    (Path(os.environ["BLUEBOX_OUTPUT_DIR"]) / "histogram.json").write_text(text)
    print(f"task {index} of {count}: limit {parameters['limit']}, {seconds:.2f} s")


if __name__ == "__main__":
    main()
