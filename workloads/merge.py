"""Merge partial results and print the SHA-256 that any split must reproduce.

Usage: merge.py histogram.json [histogram.json ...]
"""

import hashlib
import json
import sys
from pathlib import Path


def merge(parts: list[dict]) -> dict:
    if len({(part["workload_version"], part["limit"]) for part in parts}) != 1:
        raise ValueError("the parts come from different workloads")
    histogram: dict[int, int] = {}
    for part in parts:
        for steps, amount in part["histogram"].items():
            histogram[int(steps)] = histogram.get(int(steps), 0) + amount
    longest = min((part["longest"] for part in parts), key=lambda item: (-item["steps"], item["n"]))
    if sum(histogram.values()) != parts[0]["limit"]:
        raise ValueError("the parts do not cover the whole range exactly once")
    return {
        "workload_version": parts[0]["workload_version"],
        "limit": parts[0]["limit"],
        "histogram": {str(key): histogram[key] for key in sorted(histogram)},
        "longest": longest,
    }


def checksum(merged: dict) -> str:
    text = json.dumps(merged, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(text.encode()).hexdigest()


if __name__ == "__main__":
    print(checksum(merge([json.loads(Path(name).read_text()) for name in sys.argv[1:]])))
