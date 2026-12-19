"""Configuration, limits, prices and the estimate."""

from __future__ import annotations

import copy
from datetime import date, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest
from conftest import IMAGE, RAW_CONFIG, Bench

from blueboxctl.config import (
    Policy,
    build_request,
    load_config,
    parse_config,
    parse_duration,
    parse_memory,
    parse_usd,
)
from blueboxctl.errors import BlueBoxError, InvalidInput, PolicyRefused, PriceUnavailable
from blueboxctl.estimate import estimate, load_prices, packaged_table


def test_default_run_matches_the_hand_calculation(bench: Bench) -> None:
    # 1 vCPU and 2 GiB for 600 + 30 + 10 + 120 s: 760 x $0.000022
    prices = load_prices(bench.table, "us-central1", date.today(), 30)
    result = estimate(bench.request(timeout="10m"), prices)
    assert result.billed_seconds_per_task == 760
    assert result.compute == Decimal("0.016720")
    assert result.total > result.compute
    four = estimate(bench.request(timeout="10m", tasks=4), prices)
    assert four.compute == Decimal("0.066880")


def test_largest_fixed_request_matches_the_hand_calculation(bench: Bench) -> None:
    # 2 vCPU and 8 GiB for 3760 s, 4 tasks: 4 x 3760 x ($0.000036 + $0.000016)
    prices = load_prices(bench.table, "us-central1", date.today(), 30)
    request = bench.request(timeout="60m", cpu=2, memory="8Gi", tasks=4)
    assert estimate(request, prices).compute == Decimal("0.782080")


def test_estimate_says_it_is_not_a_maximum_bill(bench: Bench) -> None:
    plan = bench.lifecycle().plan(bench.request())
    assert plan["estimate"]["is_maximum_bill"] is False
    assert any("internet" in item for item in plan["estimate"]["not_bounded"])
    assert plan["max_retries"] == 0
    assert bench.cloud.calls == []


@pytest.mark.parametrize(
    ("options", "error", "code"),
    [
        ({"timeout": "0s"}, InvalidInput, "invalid_timeout"),
        ({"timeout": "-5m"}, InvalidInput, "invalid_timeout"),
        ({"timeout": "600"}, InvalidInput, "invalid_timeout"),
        ({"timeout": "1.5h"}, InvalidInput, "invalid_timeout"),
        ({"timeout": "61m"}, PolicyRefused, "above_policy"),
        ({"cpu": 8}, PolicyRefused, "above_policy"),
        ({"cpu": 0}, InvalidInput, "invalid_size"),
        ({"tasks": 5}, PolicyRefused, "above_policy"),
        ({"tasks": 0}, InvalidInput, "invalid_size"),
        ({"memory": "8Gi"}, InvalidInput, "invalid_size"),  # 1 vCPU stops at 4 GiB
        ({"memory": "256Mi"}, InvalidInput, "invalid_size"),
        ({"memory": "2GB"}, InvalidInput, "invalid_memory"),
        ({"max_estimated_cost": "0"}, InvalidInput, "invalid_amount"),
        ({"max_estimated_cost": "-1"}, InvalidInput, "invalid_amount"),
        ({"max_estimated_cost": "nan"}, InvalidInput, "invalid_amount"),
        ({"max_estimated_cost": "inf"}, InvalidInput, "invalid_amount"),
        ({"max_estimated_cost": "1e-3"}, InvalidInput, "invalid_amount"),
        ({"max_estimated_cost": "0.51"}, PolicyRefused, "cost_limit_loosened"),
        ({"key": "bad key"}, InvalidInput, "invalid_key"),
    ],
)
def test_bad_requests_are_refused(
    bench: Bench, options: dict[str, Any], error: type[BlueBoxError], code: str
) -> None:
    with pytest.raises(error) as caught:
        bench.request(**options)
    assert caught.value.code == code


def test_three_vcpus_are_not_a_provider_size(bench: Bench) -> None:
    bench.policy(max_cpu=4)
    with pytest.raises(InvalidInput):
        bench.request(cpu=3)


def test_cost_limit_below_the_estimate_shows_both_numbers(bench: Bench) -> None:
    with pytest.raises(PolicyRefused, match=r"\$0\.0\d+ is above the limit \$0\.001"):
        bench.lifecycle().submit(bench.request(max_estimated_cost="0.001"))
    assert bench.cloud.writes == 0


def test_files_are_named_regular_and_bounded(bench: Bench, tmp_path: Path) -> None:
    link = tmp_path / "link.py"
    link.symlink_to(bench.script)
    odd = tmp_path / "odd name.txt"
    odd.write_text("x")
    folder = tmp_path / "folder"
    folder.mkdir()
    big = tmp_path / "big.bin"
    big.write_bytes(b"x" * (10 * 1024 * 1024 + 1))
    for path in (link, odd, folder, tmp_path / "absent"):
        with pytest.raises(InvalidInput):
            bench.request(inputs=[path])
    with pytest.raises(PolicyRefused):
        bench.request(inputs=[big])
    same = tmp_path / "again"
    same.mkdir()
    for place in (tmp_path, same):
        (place / "data.txt").write_text("x")
    with pytest.raises(InvalidInput, match="same file name"):
        bench.request(inputs=[tmp_path / "data.txt", same / "data.txt"])


@pytest.mark.parametrize(
    "change",
    [
        {"project": None},
        {"surprise": 1},
        {"schema_version": 2},
        {"schema_version": True},
        {"image": "python:3.12-slim"},
        {"image": "python@sha256:abc"},
        {"project": "Bad Project"},
        {"worker_identity": "someone@example.com"},
        {"policy": {"surprise": 1}},
        {"policy": {"max_tasks": 33, "max_active_runs": 1}},
        {"policy": {"max_tasks": 5}},  # needs max_active_runs = 1
        {"policy": {"max_tasks": 32, "max_active_runs": 2}},
        {"policy": {"max_total_vcpu": 33}},
        {"policy": {"max_total_memory_gib": 65}},
        {"policy": {"max_total_task_seconds": 20_001}},
        {"policy": {"max_total_output_mib": 801}},
        {"policy": {"max_tasks": 0}},
        {"policy": {"max_tasks": True}},
        {"policy": {"max_timeout_minutes": 61}},
        {"policy": {"max_cpu": 8}},
        {"policy": {"max_estimated_cost_per_day_usd": float("nan")}},
        {"policy": {"max_estimated_cost_per_day_usd": float("inf")}},
        {"policy": {"max_estimated_cost_per_run_usd": -1}},
        {"policy": {"max_estimated_cost_per_run_usd": "5.01"}},
        {"policy": {"max_estimated_cost_per_day_usd": "20.01"}},
        {"policy": {"max_active_runs": 9}},  # 4 x 9 = 36 active tasks
        {"policy": 3},
    ],
)
def test_bad_configuration_is_refused(change: dict[str, Any]) -> None:
    raw = {key: value for key, value in (RAW_CONFIG | change).items() if value is not None}
    with pytest.raises(InvalidInput):
        parse_config(raw)


def test_highest_allowed_dollar_and_task_limits() -> None:
    policy = {
        "max_estimated_cost_per_run_usd": 5,
        "max_estimated_cost_per_day_usd": "20",
        "max_active_runs": 8,
    }
    assert parse_config(RAW_CONFIG | {"policy": policy}).policy.max_active_runs == 8
    assert Policy().max_tasks * Policy().max_active_runs == 8


@pytest.mark.parametrize("text", ["9" * 5000 + "s", "9" * 10 + "h"])
def test_absurd_durations_and_sizes_are_invalid_input(text: str) -> None:
    with pytest.raises(InvalidInput) as caught:
        parse_duration(text)
    assert len(caught.value.message) < 100
    with pytest.raises(InvalidInput):
        parse_memory("9" * 5000 + "Gi")


def test_project_never_comes_from_the_environment(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("GOOGLE_CLOUD_PROJECT", "ambient-project")
    path = tmp_path / "config.toml"
    path.write_text('schema_version = 1\nregion = "us-central1"\n')
    with pytest.raises(InvalidInput, match="project"):
        load_config(path)


def test_amounts_reject_booleans() -> None:
    with pytest.raises(InvalidInput):
        parse_usd(True, "amount")


def test_prices_block_when_missing_stale_future_or_broken() -> None:
    table = packaged_table()
    as_of = date.fromisoformat(table["as_of"])
    assert load_prices(table, "us-central1", as_of + timedelta(days=30), 30).as_of == as_of
    for today, region in (
        (as_of, "europe-west1"),
        (as_of + timedelta(days=31), "us-central1"),
        (as_of - timedelta(days=2), "us-central1"),
    ):
        with pytest.raises(PriceUnavailable):
            load_prices(table, region, today, 30)
    for bad in ("nan", "-1", "0", "cheap", None):
        broken = copy.deepcopy(table)
        broken["regions"]["us-central1"]["vcpu_second"] = bad
        with pytest.raises(PriceUnavailable):
            load_prices(broken, "us-central1", as_of, 30)


def test_spec_hash_covers_what_would_run(bench: Bench, tmp_path: Path) -> None:
    base = bench.request().spec_hash(bench.config)
    assert bench.request(key="another").spec_hash(bench.config) == base
    data = tmp_path / "data.txt"
    data.write_text("x")
    changed = [
        bench.request(timeout="21s"),
        bench.request(tasks=2),
        bench.request(memory="1Gi"),
        bench.request(inputs=[data]),
        bench.request(provider_stop_test=True),
    ]
    hashes = {item.spec_hash(bench.config) for item in changed}
    bench.script.write_text("print(2)")
    hashes.add(bench.request().spec_hash(bench.config))
    assert len(hashes | {base}) == 7
    assert IMAGE.endswith("a" * 64)


def test_builder_is_usable_without_optional_arguments(bench: Bench) -> None:
    request = build_request(
        bench.config, bench.script, inputs=[], timeout="1m", cpu=1, memory="512Mi", tasks=1, key="k"
    )
    assert request.provider_timeout_s == 90


def test_memory_must_hold_the_files_and_the_script(tmp_path: Path) -> None:
    """Inputs and outputs live in memory volumes, so they compete with the script."""
    script = tmp_path / "a.py"
    script.write_text("1")
    config = parse_config(RAW_CONFIG | {"policy": {"max_output_mib": 200}})
    options: dict[str, Any] = {"inputs": [], "timeout": "1m", "cpu": 1, "tasks": 1, "key": "k"}
    request = build_request(config, script, memory="1Gi", **options)
    assert (request.input_volume_mib, request.work_volume_mib) == (17, 216)
    build_request(config, script, memory="512Mi", **options)
    (tmp_path / "big").write_bytes(b"x" * 9 * 1024 * 1024 * 5)
    config = parse_config(RAW_CONFIG | {"policy": {"max_output_mib": 200, "max_input_mib": 100}})
    with pytest.raises(InvalidInput, match="held in memory"):
        build_request(config, script, memory="512Mi", **options | {"inputs": [tmp_path / "big"]})
