"""8, 16 and 32 tasks against the simulated cloud only.

The limits come from an explicit study policy, loaded the way a configuration file is.
Without one, more than 4 tasks are refused, and the last tests check that. Nothing here
proves provider capacity, isolation or billing at that scale.
"""

from __future__ import annotations

import json
import tomllib
from decimal import Decimal
from typing import Any

import pytest
from conftest import RAW_CONFIG, STUDY, Bench

from blueboxctl.config import HARD_MAX_TASKS, Policy, parse_config
from blueboxctl.errors import InvalidInput, PolicyRefused, ProviderAmbiguous, Uncertain
from blueboxctl.lifecycle import exit_code, report
from blueboxctl.provider import job_name

LIMIT = 10_000
# Each task adds the numbers n with n mod count == index. Together they must give
# 1 + 2 + ... + LIMIT exactly once, for any number of tasks.
PARTITION_SCRIPT = f"""
import json, os, pathlib
index = int(os.environ["BLUEBOX_TASK_INDEX"])
count = int(os.environ["BLUEBOX_TASK_COUNT"])
numbers = range(index or count, {LIMIT} + 1, count)
out = pathlib.Path(os.environ["BLUEBOX_OUTPUT_DIR"])
(out / "part.json").write_text(json.dumps({{"index": index, "count": count,
    "sum": sum(numbers), "n": len(numbers)}}))
"""


def study(bench: Bench, **changes: Any) -> None:
    """The study policy, through the same parser as a real configuration file."""
    policy = tomllib.loads(STUDY)["policy"] | changes
    bench.config = parse_config(RAW_CONFIG | {"policy": policy})
    bench.script.write_text(PARTITION_SCRIPT)


def parts(bench: Bench, tasks: int) -> list[dict[str, Any]]:
    return [
        json.loads((bench.out() / f"task-{index}/part.json").read_text()) for index in range(tasks)
    ]


@pytest.mark.parametrize("tasks", [8, 16, 32])
def test_partitions_cover_the_range_once_with_one_execution(bench: Bench, tasks: int) -> None:
    study(bench)
    lifecycle = bench.lifecycle()
    record = lifecycle.finish(lifecycle.submit(bench.request(tasks=tasks), bench.out()).run_id)
    assert exit_code(record) == 0
    data = report(record)
    assert data["workload"]["tasks_with_valid_result"] == tasks
    assert data["outputs"]["files"] == tasks
    found = parts(bench, tasks)
    assert [part["index"] for part in found] == list(range(tasks))
    assert {part["count"] for part in found} == {tasks}
    assert sum(part["n"] for part in found) == LIMIT
    assert sum(part["sum"] for part in found) == LIMIT * (LIMIT + 1) // 2
    assert bench.started() == 1
    assert bench.cloud.count("create_job") == 1
    assert bench.leftovers() == 0


@pytest.mark.parametrize("tasks", [8, 32])
def test_one_failing_task_fails_the_run_but_keeps_the_others(bench: Bench, tasks: int) -> None:
    study(bench)
    bench.script.write_text(PARTITION_SCRIPT + "\nif index == 3:\n    raise SystemExit(7)\n")
    lifecycle = bench.lifecycle()
    record = lifecycle.finish(lifecycle.submit(bench.request(tasks=tasks), bench.out()).run_id)
    data = report(record)
    assert data["workload"]["status"] == "failed"
    statuses = [task["status"] for task in data["workload"]["tasks"]]
    assert statuses.count("failed") == 1
    assert statuses.count("succeeded") == tasks - 1
    assert data["cleanup"]["status"] == "verified"
    assert bench.leftovers() == 0


def test_repeated_request_at_32_tasks_submits_once(bench: Bench) -> None:
    study(bench)
    first = bench.lifecycle().submit(bench.request(tasks=32), bench.out())
    second = bench.lifecycle().submit(bench.request(tasks=32), bench.out())
    assert first.run_id == second.run_id
    assert bench.cloud.count("create_job") == 1
    bench.lifecycle().finish(first.run_id)
    assert bench.started() == 1


@pytest.mark.parametrize("tasks", [16, 32])
def test_cancel_stops_every_task_once(bench: Bench, tasks: int) -> None:
    study(bench)
    bench.cloud.mode = "manual"
    lifecycle = bench.lifecycle()
    record = lifecycle.submit(bench.request(tasks=tasks), bench.out())
    first = lifecycle.cancel(record.run_id)
    second = bench.lifecycle().cancel(record.run_id)
    assert exit_code(first) == exit_code(second) == 12
    assert bench.cloud.count("cancel_execution") == 1
    assert bench.leftovers() == 0


class Crash(BaseException):
    """Like a killed process: no handler in the code under test may catch it."""


@pytest.mark.parametrize(
    ("method", "after"),
    [
        ("upload", True), ("create_job", False), ("create_job", True), ("get_execution", False),
        ("download", False), ("delete_job", True), ("delete_object", True),
    ],
)  # fmt: skip
def test_crash_at_32_tasks_never_runs_the_work_twice(
    bench: Bench, method: str, after: bool
) -> None:
    study(bench)
    bench.cloud.fail(method, Crash(), after=after)  # type: ignore[arg-type]
    request = bench.request(tasks=32)
    with pytest.raises(Crash):
        bench.lifecycle().finish(bench.lifecycle().submit(request, bench.out()).run_id)
    if (method, after) == ("create_job", False):
        # Sent or not? The tool cannot know, so it refuses to try again.
        with pytest.raises(Uncertain):
            bench.lifecycle().submit(request, bench.out())
        assert bench.started() == 0
        return
    record = bench.lifecycle().submit(request, bench.out())
    assert exit_code(bench.lifecycle().finish(record.run_id)) == 0
    assert len(parts(bench, 32)) == 32
    assert bench.started() == 1
    assert bench.leftovers() == 0


def test_unclear_submission_at_32_tasks_is_not_sent_again(bench: Bench) -> None:
    study(bench)
    bench.cloud.fail("create_job", ProviderAmbiguous("provider_unclear", "DeadlineExceeded"))
    for _ in range(2):
        with pytest.raises(Uncertain) as caught:
            bench.lifecycle().submit(bench.request(tasks=32), bench.out())
        assert caught.value.exit_code == 20
    with pytest.raises(PolicyRefused) as refusal:  # it still holds the only slot
        bench.lifecycle().submit(bench.request("k2", tasks=32), bench.out("b"))
    assert refusal.value.code == "too_many_active"
    (record,) = bench.lifecycle().ledger.all()
    assert (record.state, report(record)["compute_state"]) == ("submit_unknown", "unknown")
    assert record.reserved_usd > 0
    assert bench.cloud.count("create_job") == 1


@pytest.mark.parametrize(
    "damage", ["missing", "not_json", "other_index", "bad_hash", "missing_file", "changed_file"]
)
def test_one_bad_result_in_32_holds_the_run(bench: Bench, damage: str) -> None:
    study(bench)
    lifecycle = bench.lifecycle()
    record = lifecycle.submit(bench.request(tasks=32), bench.out())
    task = bench.cloud.root / "objects/runs" / record.run_id / "out/task-17"
    manifest, part = task / "result.json", task / "files/part.json"
    if damage == "missing":
        manifest.unlink()
    elif damage == "not_json":
        manifest.write_text(manifest.read_text()[:-20])
    elif damage == "other_index":
        manifest.write_text((task.with_name("task-16") / "result.json").read_text())
    elif damage == "bad_hash":
        raw = json.loads(manifest.read_text())
        raw["files"][0]["sha256"] = "xyz"
        manifest.write_text(json.dumps(raw))
    elif damage == "missing_file":
        part.unlink()
    else:
        part.write_bytes(part.read_bytes()[::-1])
    record = lifecycle.finish(record.run_id)
    data = report(record)
    assert (record.state, exit_code(record)) == ("held", 20)
    assert data["workload"]["tasks_expected"] == 32
    assert data["workload"]["tasks_with_valid_result"] == (32 if "file" in damage else 31)
    if damage != "missing":
        assert data["outputs"]["verified"] is False
        assert "17" in data["outputs"]["problems"][0]
    assert bench.leftovers() > 0, "the evidence is kept"
    assert bench.started() == 1


# --- did the tasks really run together? ---------------------------------------------------


def observed(bench: Bench, times: list[tuple[float | None, float | None]]) -> dict[str, Any]:
    """A finished 32-task run whose provider times are replaced by offsets in seconds."""
    study(bench)
    lifecycle = bench.lifecycle()
    record = lifecycle.submit(bench.request(tasks=32), bench.out())
    created = bench.clock.now()
    tasks = [
        [index, *(None if moment is None else created + moment for moment in span), 0, 0]
        for index, span in enumerate(times)
    ]
    bench.cloud.set_execution(job_name(record.run_id), created=created, tasks=tasks)
    return report(lifecycle.finish(record.run_id))


def test_32_tasks_that_ran_together(bench: Bench) -> None:
    data = observed(bench, [(20 + index, 100) for index in range(32)])
    assert data["observed"]["concurrency"] == {
        "tasks_expected": 32, "tasks_with_times": 32, "start_spread_s": 31.0, "max_overlap": 32,
    }  # fmt: skip
    assert data["observed"]["startup_s"] == {"first_task": 20.0, "last_task": 51.0}
    assert data["warnings"] == []


def test_two_waves_are_reported_but_do_not_change_the_result(bench: Bench) -> None:
    data = observed(bench, [(20, 100)] * 20 + [(100, 180)] * 12)
    seen = data["observed"]["concurrency"]
    assert (seen["start_spread_s"], seen["max_overlap"]) == (80.0, 20)
    assert data["warnings"] == ["overlap_below_task_count", "start_spread_above_60_s"]
    assert (data["workload"]["status"], data["cleanup"]["status"]) == ("succeeded", "verified")


def test_a_missing_time_makes_the_overlap_unknown(bench: Bench) -> None:
    data = observed(bench, [(20, 100)] * 31 + [(90, None)])
    seen = data["observed"]["concurrency"]
    assert (seen["start_spread_s"], seen["max_overlap"], seen["tasks_with_times"]) == (70, None, 31)
    assert data["warnings"] == ["concurrency_unknown", "start_spread_above_60_s"]
    assert data["observed"]["approx_billable_task_seconds"] is None


def test_a_task_the_provider_does_not_list_makes_everything_unknown(bench: Bench) -> None:
    data = observed(bench, [(20, 100)] * 31)
    seen = data["observed"]["concurrency"]
    assert (seen["start_spread_s"], seen["max_overlap"]) == (None, None)
    assert data["observed"]["startup_s"] is None
    assert data["warnings"] == ["concurrency_unknown"]


# --- refusals before anything is created --------------------------------------------------


def refused(bench: Bench, **options: Any) -> PolicyRefused:
    with pytest.raises(PolicyRefused) as caught:
        bench.lifecycle().submit(bench.request(**options), bench.out())
    assert bench.cloud.calls == []
    return caught.value


@pytest.mark.parametrize(
    ("tasks", "timeout", "upper"),
    [(8, "420s", "0.114"), (32, "180s", "0.288"), (32, "540s", "0.541")],
)
def test_every_planned_study_run_fits_the_study_policy(
    bench: Bench, tasks: int, timeout: str, upper: str
) -> None:
    study(bench)
    plan = bench.lifecycle().plan(bench.request(tasks=tasks, timeout=timeout))
    assert round(Decimal(plan["estimate"]["total_usd"]), 3) == Decimal(upper)
    assert plan["parallelism"] == plan["tasks"] == tasks
    assert plan["max_retries"] == 0
    assert bench.cloud.calls == []


def test_the_largest_planned_run_uses_provider_limits_for_task_seconds(bench: Bench) -> None:
    study(bench)
    plan = bench.lifecycle().plan(bench.request(tasks=32, timeout="540s"))
    assert plan["totals"] == {
        "vcpu": 32, "memory_mib": 65536, "task_seconds": 32 * 570, "output_bytes": 32 << 20,
    }  # fmt: skip


@pytest.mark.parametrize(
    ("changes", "key"),
    [
        ({"max_total_vcpu": 31}, "max_total_vcpu"),
        ({"max_total_memory_gib": 63}, "max_total_memory_gib"),
        ({"max_total_task_seconds": 18_239}, "max_total_task_seconds"),
        ({"max_total_output_mib": 31}, "max_total_output_mib"),
    ],
)
def test_each_total_is_refused_before_any_call(
    bench: Bench, changes: dict[str, int], key: str
) -> None:
    study(bench, **changes)
    error = refused(bench, tasks=32, timeout="540s")
    assert error.code == "above_policy"
    assert key in error.message


def test_raising_only_the_task_limit_is_not_enough(bench: Bench) -> None:
    bench.config = parse_config(RAW_CONFIG | {"policy": {"max_tasks": 32, "max_active_runs": 1}})
    assert "max_total_vcpu" in refused(bench, tasks=32).message


def test_the_cost_limit_refuses_a_large_run(bench: Bench) -> None:
    # 32 x (240 + 30 + 10 + 120) s x $0.000022 = $0.28 of compute alone, above $0.10
    study(bench, max_estimated_cost_per_run_usd="0.10")
    assert refused(bench, tasks=32, timeout="4m").code == "estimate_above_limit"


def test_the_daily_limit_counts_finished_large_runs(bench: Bench) -> None:
    study(bench, max_estimated_cost_per_day_usd="0.30")
    lifecycle = bench.lifecycle()
    record = lifecycle.finish(lifecycle.submit(bench.request(tasks=32), bench.out()).run_id)
    assert Decimal("0.15") < record.reserved_usd < Decimal("0.30")
    writes = bench.cloud.writes
    with pytest.raises(PolicyRefused) as caught:
        bench.lifecycle().submit(bench.request("k2", tasks=32), bench.out("b"))
    assert caught.value.code == "daily_limit"
    assert bench.cloud.writes == writes
    assert bench.started() == 1


def test_more_than_32_tasks_are_always_refused(bench: Bench) -> None:
    study(bench)
    assert refused(bench, tasks=33).code == "above_policy"
    with pytest.raises(InvalidInput, match="cannot be above 32"):
        study(bench, max_tasks=33)


# --- the normal policy stays at four ------------------------------------------------------


def test_the_fixed_limit_is_32_and_the_default_is_still_four() -> None:
    assert HARD_MAX_TASKS == 32
    assert Policy().max_tasks == parse_config(RAW_CONFIG).policy.max_tasks == 4


@pytest.mark.parametrize("tasks", [5, 8, 32])
def test_the_default_policy_refuses_more_than_four_tasks(bench: Bench, tasks: int) -> None:
    assert refused(bench, tasks=tasks).code == "above_policy"


def test_the_default_totals_accept_everything_the_default_policy_accepted(bench: Bench) -> None:
    assert bench.request(tasks=4, cpu=2, memory="8Gi", timeout="60m").max_output_bytes == 50 << 20


def test_more_than_four_tasks_need_one_active_run_at_a_time(bench: Bench) -> None:
    with pytest.raises(InvalidInput, match="max_active_runs = 1"):
        study(bench, max_active_runs=2)
