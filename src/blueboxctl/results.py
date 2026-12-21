"""Judge a run from two kinds of evidence: the task results and the provider's view.

Neither is trusted alone. Disagreements are kept and reported.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from typing import Any

from .provider import ExecutionView

MAX_RESULT_BYTES = 256 * 1024
MAX_FILES = 100
WAVE_SPREAD_S = 60  # tasks that start further apart than this count as started in waves
_PART = re.compile(r"[A-Za-z0-9_][A-Za-z0-9._-]{0,99}")
_HASH = re.compile(r"[0-9a-f]{64}")
_STATUSES = {
    "succeeded",
    "failed",
    "timed_out",
    "output_rejected",
    "refused",
    "stopped",
    "sandbox_failed",  # it did not start, or ended without an exit code
    "isolation_failed",  # the check inside found a hole; the script did not run
    "unconfirmed",  # the sandbox may still have been running
}


# What the sandbox's own part saw, for runs with opt-in access only: how the secrets were
# delivered (users, modes, owners; never a value) and what each network check met. Claims,
# like the exit code: the script runs as the same user.
ACCESS_FACTS = ("secret_delivery", "probes")


class BadResult(Exception):
    """A task result that cannot be trusted."""


def safe_path(text: Any) -> str:
    """Accept only plain relative paths. Rejects '..', absolute paths and odd names."""
    if not isinstance(text, str) or len(text) > 400:
        raise BadResult("an output path is not usable")
    if not all(_PART.fullmatch(part) for part in text.split("/")):
        raise BadResult("an output path is not usable")
    return text


def collide(paths: list[str]) -> bool:
    """Whether two outputs would meet on a disk that ignores case, such as a Mac's."""
    files = {tuple(path.lower().split("/")) for path in paths}
    folders = {parts[:length] for parts in files for length in range(1, len(parts))}
    return len(files) != len(paths) or bool(files & folders)


def _count(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool) and value >= 0


def parse_result(
    raw: bytes, *, run_id: str, spec_hash: str, index: int, count: int, max_bytes: int
) -> dict[str, Any]:
    """Validate one task's result.json against the request that was submitted."""
    if len(raw) > MAX_RESULT_BYTES:
        raise BadResult("the result file is too large")
    try:
        result = json.loads(raw)
    except (ValueError, RecursionError):
        raise BadResult("the result file is not valid JSON") from None
    if not isinstance(result, dict) or result.get("schema_version") != 1:
        raise BadResult("the result file has an unknown format")
    expected = {"run_id": run_id, "spec_hash": spec_hash, "task_index": index, "task_count": count}
    for key, value in expected.items():
        if result.get(key) != value:
            raise BadResult(f"the result file has the wrong {key}")
    status, code = result.get("status"), result.get("exit_code")
    if not isinstance(status, str) or status not in _STATUSES:
        raise BadResult("the result file has an unknown status")
    if code is not None and (not isinstance(code, int) or isinstance(code, bool)):
        raise BadResult("the result file has a malformed exit code")
    if status == "succeeded" and code != 0:
        raise BadResult("the result file says succeeded without exit code 0")
    if not _count(result.get("attempt")):
        raise BadResult("the result file has a malformed attempt number")
    if result.get("script_ms") is not None and not _count(result["script_ms"]):
        raise BadResult("the result file has a malformed duration")
    for key in ("environment", "sandbox", *ACCESS_FACTS):  # reported as they are
        if not isinstance(result.get(key), dict | None):
            raise BadResult(f"the result file has a malformed {key}")
    files = result.get("files")
    if not isinstance(files, list) or len(files) > MAX_FILES:
        raise BadResult("the result file has a malformed file list")
    paths = set()
    for item in files:
        if not isinstance(item, dict) or not _count(item.get("size")):
            raise BadResult("the result file has a malformed file entry")
        if not isinstance(item.get("sha256"), str) or not _HASH.fullmatch(item["sha256"]):
            raise BadResult("the result file has a malformed hash")
        paths.add(safe_path(item.get("path")))
    if len(paths) != len(files) or sum(item["size"] for item in files) > max_bytes:
        raise BadResult("the result file lists duplicate or oversized outputs")
    return result


@dataclass
class Verdict:
    status: str  # succeeded, failed, timed_out, cancelled or unknown
    category: str | None
    exit_code: int | None
    warnings: list[str] = field(default_factory=list)


def concurrency(execution: ExecutionView, count: int) -> dict[str, Any]:
    """How far apart the tasks started, and the most that ever ran at the same time.

    Asking for parallelism does not prove it. Both figures come from the provider's times
    for every task; if one is missing, the figure is None, which means unknown.
    """
    times = {task.index: (task.started_unix, task.completed_unix) for task in execution.tasks}
    starts = [begin for begin, _ in times.values() if begin is not None]
    spans = [
        (begin, end)
        for begin, end in times.values()
        if begin is not None and end is not None and end >= begin
    ]
    complete = len(execution.tasks) == count and set(times) == set(range(count))
    spread = max(starts) - min(starts) if complete and len(starts) == count else None
    overlap = None
    if complete and len(spans) == count:
        # The highest overlap is always reached at the moment some task starts.
        overlap = max(
            sum(begin == now or begin < now < end for begin, end in spans) for now, _ in spans
        )
    return {
        "tasks_expected": count,
        "tasks_with_times": len(spans),
        "start_spread_s": None if spread is None else round(spread, 1),
        "max_overlap": overlap,
    }


def startup(execution: ExecutionView, count: int) -> dict[str, float] | None:
    """Observed seconds from creating the execution to its first and last task start."""
    created = execution.created_unix
    begins = {task.index: task.started_unix for task in execution.tasks}
    waits = [
        begin - created
        for begin in begins.values()
        if created is not None and begin is not None and begin >= created
    ]
    if set(begins) != set(range(count)) or len(waits) != count:
        return None  # never from part of the tasks
    return {"first_task": round(min(waits), 1), "last_task": round(max(waits), 1)}


def concurrency_warnings(seen: dict[str, Any] | None, count: int) -> list[str]:
    if count == 1:
        return []
    spread = seen["start_spread_s"] if seen else None
    overlap = seen["max_overlap"] if seen else None
    warnings = []
    if spread is None or overlap is None:
        warnings.append("concurrency_unknown")
    if spread is not None and spread > WAVE_SPREAD_S:
        warnings.append("start_spread_above_60_s")
    if overlap is not None and overlap < count:
        warnings.append("overlap_below_task_count")
    return warnings


_RANK = ("unknown", "cancelled", "timed_out", "failed", "succeeded")


def _without_result(
    index: int, execution: ExecutionView | None, provider_timeout_s: int, cancel: bool
) -> tuple[str, str]:
    """Explain one task that left no usable result. Never a success."""
    if execution is None or execution.active:
        return "unknown", "no_provider_evidence"
    if execution.state == "cancelled" or (cancel and execution.state == "failed"):
        return "cancelled", "cancelled"
    if execution.state == "succeeded":
        return "unknown", "result_missing"
    for task in execution.tasks:
        if task.index != index or not task.started_unix or not task.completed_unix:
            continue
        # One second of slack: provider timestamps are rounded.
        if task.completed_unix - task.started_unix >= provider_timeout_s - 1:
            return "timed_out", "provider_timeout"
    return "failed", "result_missing"


def judge(
    results: dict[int, dict[str, Any]],
    *,
    count: int,
    execution: ExecutionView | None,
    provider_timeout_s: int,
    cancel_requested: bool,
) -> Verdict:
    """The worst task decides. Success needs a valid result from every expected task."""
    status: str
    category: str | None
    outcomes: list[tuple[str, str | None, int | None]] = []
    warnings: list[str] = []
    for index in range(count):
        result = results.get(index)
        if result is None or result["status"] == "stopped":
            status, category = _without_result(
                index, execution, provider_timeout_s, cancel_requested
            )
            outcomes.append((status, category, None))
            continue
        if result["attempt"] > 0:
            warnings.append("task_ran_again")
        status = result["status"]
        if status in ("succeeded", "failed", "timed_out"):
            category = {"failed": "script_exit", "timed_out": "script_timeout"}.get(status)
            outcomes.append((status, category, result["exit_code"]))
        elif status == "unconfirmed":
            outcomes.append(("unknown", "sandbox_unconfirmed", None))
        else:
            outcomes.append(("failed", status, result["exit_code"]))
    status, category, code = min(outcomes, key=lambda item: _RANK.index(item[0]))
    if execution is None:
        warnings.append("provider_status_missing")
    else:
        if (execution.state == "succeeded") != (status == "succeeded"):
            warnings.append("provider_status_mismatch")
        if execution.retried or any(task.retried for task in execution.tasks):
            warnings.append("provider_reported_retry")
    return Verdict(status, category, code, sorted(set(warnings)))
