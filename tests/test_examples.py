"""The example configuration and demo script in examples/ stay usable."""

from __future__ import annotations

import json
import tomllib
from pathlib import Path

from conftest import RAW_CONFIG, Bench

from blueboxctl.config import build_request, load_config, parse_config
from blueboxctl.lifecycle import exit_code

EXAMPLES = Path(__file__).parents[1] / "examples"


def test_example_config_is_valid_and_synthetic() -> None:
    path = EXAMPLES / "config.example.toml"
    config = load_config(path)
    assert config.project == "my-bluebox-lab"
    assert config.region == "us-central1"
    assert config.worker_identity.endswith("@my-bluebox-lab.iam.gserviceaccount.com")
    raw = tomllib.loads(path.read_text())
    assert set(raw["policy"]) == {"max_active_runs", "max_output_mib"}


def test_the_optional_settings_in_the_example_configuration_are_valid() -> None:
    """With the comment marks removed, the commented examples must parse as they are."""
    text = (EXAMPLES / "config.example.toml").read_text()
    for line in ("# strict_state = true", "# [workload]", "# network = ", "# [workload.secrets]",
                 "# api = "):  # fmt: skip
        assert line in text
        text = text.replace(line, line.removeprefix("# "))
    config = parse_config(tomllib.loads(text))
    assert config.strict_state is True
    assert config.workload.network == "internet"
    assert [item.reference for item in config.workload.secrets] == [
        "projects/my-bluebox-lab/secrets/api-token/versions/3"
    ]


def test_demo_script_runs_and_splits_its_input(bench: Bench) -> None:
    request = build_request(
        bench.config,
        EXAMPLES / "hello.py",
        inputs=[EXAMPLES / "numbers.json"],
        timeout="1m",
        cpu=1,
        memory="2Gi",
        tasks=2,
        key="demo",
    )
    lifecycle = bench.lifecycle()
    record = lifecycle.finish(lifecycle.submit(request, bench.out()).run_id)
    assert exit_code(record) == 0
    results = [json.loads((bench.out() / f"task-{i}/result.json").read_text()) for i in (0, 1)]
    assert [item["sum"] for item in results] == [25, 30]
    assert sum(item["sum"] for item in results) == sum(
        json.loads((EXAMPLES / "numbers.json").read_text())
    )
    assert bench.leftovers() == 0


def test_readme_policy_for_more_than_four_tasks_is_valid() -> None:
    readme = (EXAMPLES.parent / "README.md").read_text()
    block = readme.split("```toml\n", 1)[1].split("```", 1)[0]
    policy = parse_config(RAW_CONFIG | tomllib.loads(block)).policy
    assert (policy.max_tasks, policy.max_active_runs, policy.max_total_vcpu) == (32, 1, 32)
