"""Validation of task results, and the verdict from two kinds of evidence."""

from __future__ import annotations

import json
from typing import Any

import pytest

from blueboxctl.provider import ExecutionView, TaskView
from blueboxctl.results import (
    BadResult,
    concurrency,
    concurrency_warnings,
    judge,
    parse_result,
    safe_path,
    startup,
)

GOOD: dict[str, Any] = {
    "schema_version": 1,
    "run_id": "r1",
    "spec_hash": "h",
    "task_index": 0,
    "task_count": 2,
    "attempt": 0,
    "status": "succeeded",
    "exit_code": 0,
    "script_ms": 5,
    "files": [{"path": "a/b.txt", "size": 3, "sha256": "0" * 64}],
}


def parse(value: Any) -> dict[str, Any]:
    raw = value if isinstance(value, bytes) else json.dumps(value).encode()
    return parse_result(raw, run_id="r1", spec_hash="h", index=0, count=2, max_bytes=10)


def test_good_result_is_accepted() -> None:
    assert parse(GOOD)["status"] == "succeeded"


@pytest.mark.parametrize(
    "bad",
    [
        b"",
        b"{",
        b"[]",
        b"[" * 100_000,
        b"x" * 300_000,
        GOOD | {"schema_version": 2},
        GOOD | {"run_id": "r2"},
        GOOD | {"spec_hash": "other"},
        GOOD | {"task_index": 1},
        GOOD | {"task_count": 1},
        GOOD | {"status": "great"},
        GOOD | {"exit_code": 1},
        GOOD | {"exit_code": None},
        GOOD | {"attempt": -1},
        GOOD | {"script_ms": "fast"},
        GOOD | {"files": None},
        GOOD | {"files": [{"path": "a", "size": 1}]},
        GOOD | {"files": [{"path": "a", "size": -1, "sha256": "0" * 64}]},
        GOOD | {"files": [{"path": "a", "size": 11, "sha256": "0" * 64}]},
        GOOD | {"files": GOOD["files"] * 2},
        GOOD | {"files": [{"path": "../a", "size": 1, "sha256": "0" * 64}]},
    ],
)
def test_malformed_results_are_rejected(bad: Any) -> None:
    with pytest.raises(BadResult):
        parse(bad)


@pytest.mark.parametrize(
    "path", ["/etc/x", "..", "a/../b", "a//b", "a\\b", ".hidden", "", 3, "a\n"]
)
def test_unsafe_paths_are_rejected(path: Any) -> None:
    with pytest.raises(BadResult):
        safe_path(path)


def result(status: str = "succeeded", code: int | None = 0, attempt: int = 0) -> dict[str, Any]:
    return {"status": status, "exit_code": code, "attempt": attempt}


def execution(state: str, seconds: float = 5, retried: int = 0) -> ExecutionView:
    return ExecutionView(
        "e", state, 0, 1, 9, retried, "", (TaskView(0, 100, 100 + seconds, None, 0),)
    )


@pytest.mark.parametrize(
    ("results", "view", "cancel", "status", "category", "warnings"),
    [
        ({0: result()}, execution("succeeded"), False, "succeeded", None, []),
        # The documented retry issue: the provider calls a good run failed.
        (
            {0: result()},
            execution("failed", retried=1),
            False,
            "succeeded",
            None,
            ["provider_reported_retry", "provider_status_mismatch"],
        ),
        (
            {},
            execution("succeeded"),
            False,
            "unknown",
            "result_missing",
            ["provider_status_mismatch"],
        ),
        ({}, None, False, "unknown", "no_provider_evidence", ["provider_status_missing"]),
        ({}, execution("running"), False, "unknown", "no_provider_evidence", []),
        ({}, execution("failed", 90), False, "timed_out", "provider_timeout", []),
        ({}, execution("failed", 100), False, "timed_out", "provider_timeout", []),
        ({}, execution("failed", 20), False, "failed", "result_missing", []),
        ({}, execution("cancelled"), True, "cancelled", "cancelled", []),
        ({0: result("stopped", -9)}, execution("cancelled"), True, "cancelled", "cancelled", []),
        (
            {0: result("stopped", -9)},
            execution("failed", 90),
            False,
            "timed_out",
            "provider_timeout",
            [],
        ),
        ({0: result("failed", 7)}, execution("failed"), False, "failed", "script_exit", []),
        (
            {0: result("failed", 7)},
            execution("succeeded"),
            False,
            "failed",
            "script_exit",
            ["provider_status_mismatch"],
        ),
        (
            {0: result("timed_out", -15)},
            execution("failed"),
            False,
            "timed_out",
            "script_timeout",
            [],
        ),
        ({0: result("refused", None)}, execution("failed"), False, "failed", "refused", []),
        (
            {0: result("isolation_failed", None)},
            execution("failed"),
            False,
            "failed",
            "isolation_failed",
            [],
        ),
        (
            {0: result("unconfirmed", 0)},
            execution("failed"),
            False,
            "unknown",
            "sandbox_unconfirmed",
            [],
        ),
        (
            {0: result(attempt=1)},
            execution("succeeded"),
            False,
            "succeeded",
            None,
            ["task_ran_again"],
        ),
        # The work finished before the cancellation reached it.
        ({0: result()}, execution("succeeded"), True, "succeeded", None, []),
    ],
)
def test_verdicts(
    results: dict[int, Any], view: ExecutionView | None, cancel: bool, status: str,
    category: str | None, warnings: list[str],
) -> None:  # fmt: skip
    verdict = judge(
        results, count=1, execution=view, provider_timeout_s=90, cancel_requested=cancel
    )
    assert (verdict.status, verdict.category) == (status, category)
    assert verdict.warnings == warnings


def test_one_missing_task_prevents_success() -> None:
    verdict = judge(
        {0: result()},
        count=2,
        execution=execution("succeeded"),
        provider_timeout_s=90,
        cancel_requested=False,
    )
    assert verdict.status == "unknown"


# --- starts and overlap -------------------------------------------------------------------


def spans(*times: tuple[float | None, float | None], created: float | None = 0) -> ExecutionView:
    tasks = tuple(TaskView(index, *span, 0, 0) for index, span in enumerate(times))
    return ExecutionView("e", "succeeded", created, tasks=tasks)


@pytest.mark.parametrize(
    ("times", "spread", "overlap", "warnings"),
    [
        ([(10, 70), (12, 60)], 2, 2, []),
        ([(10, 100), (70, 160)], 60, 2, []),
        ([(10, 100), (71, 160)], 61, 2, ["start_spread_above_60_s"]),
        ([(10, 20), (20, 30)], 10, 1, ["overlap_below_task_count"]),  # touching is not together
        ([(10, 50), (20, 30), (30, 60)], 20, 2, ["overlap_below_task_count"]),
        ([(10, 10), (10, 10)], 0, 2, []),
        ([(None, None), (10, 20)], None, None, ["concurrency_unknown"]),
        ([(10, None), (12, 20)], 2, None, ["concurrency_unknown"]),
        ([(10, 5), (12, 20)], 2, None, ["concurrency_unknown"]),  # ends before it starts
    ],
)
def test_start_spread_and_overlap(
    times: list[Any], spread: float | None, overlap: int | None, warnings: list[str]
) -> None:
    seen = concurrency(spans(*times), len(times))
    assert (seen["start_spread_s"], seen["max_overlap"]) == (spread, overlap)
    assert concurrency_warnings(seen, len(times)) == warnings


def test_one_task_needs_no_overlap_warning() -> None:
    assert concurrency_warnings(None, 1) == []
    assert concurrency_warnings(None, 2) == ["concurrency_unknown"]


def test_startup_is_never_taken_from_part_of_the_tasks() -> None:
    assert startup(spans((10, 20), (15.5, 20)), 2) == {"first_task": 10, "last_task": 15.5}
    assert startup(spans((10, 20), (None, 20)), 2) is None
    assert startup(spans((10, 20)), 2) is None
    assert startup(spans((10, 20), created=None), 1) is None
    assert startup(spans((10, 20), created=11), 1) is None
