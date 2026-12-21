"""The opt-in network for the script: off by default, owner-only, and never the token.

Everything here runs against the simulated cloud and a fake sandbox launcher, which
isolate nothing. These tests show what the tool asks for and when it refuses. Whether the
provider's sandbox really keeps the metadata server closed with egress on is not known
until a live check: see docs/provider-assumptions.md (A32 to A34).
"""

from __future__ import annotations

import errno
import hashlib
import json
from collections.abc import Iterator
from dataclasses import replace
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock

import pytest
from conftest import RAW_CONFIG, Bench
from google.cloud import run_v2
from test_cli import Terminal
from test_gcp import SPEC, provider
from test_runner import Box
from test_sandbox import RAN, Recorder

from blueboxctl import cli, runner
from blueboxctl.config import ISOLATION, Workload, parse_config
from blueboxctl.errors import InvalidInput, ProviderError
from blueboxctl.estimate import UNBOUNDED
from blueboxctl.gcp import build_job, check_job, expected_job
from blueboxctl.lifecycle import exit_code, report
from blueboxctl.owner_setup import setup_text

INTERNET = RAW_CONFIG | {"workload": {"network": "internet"}}


@pytest.fixture
def box(tmp_path: Path) -> Iterator[Box]:
    made = Box(tmp_path)
    yield made
    made.close()


@pytest.fixture
def terminal(
    bench: Bench, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> Terminal:
    monkeypatch.chdir(bench.folder)
    made = Terminal(bench, capsys)
    monkeypatch.setenv("BLUEBOX_CONFIG", str(made.config))
    return made


@pytest.fixture
def online(bench: Bench) -> Bench:
    bench.config = parse_config(INTERNET)
    return bench


def egress_asked(box: Path) -> list[bool]:
    """For each sandbox the runner started there: was egress asked for?"""
    launches = (box / "launches.log").read_text().splitlines()
    return ["--allow-egress" in json.loads(line) for line in launches]


def config_text(raw: dict[str, Any]) -> str:
    lines = [f"{key} = {json.dumps(value)}" for key, value in raw.items() if key != "workload"]
    if "workload" in raw:
        lines.append("[workload]")
        lines += [f"{key} = {json.dumps(value)}" for key, value in raw["workload"].items()]
    return "\n".join(lines) + "\n"


# --- the configuration ----------------------------------------------------------------------


def test_the_network_is_off_unless_the_configuration_turns_it_on() -> None:
    assert parse_config(RAW_CONFIG).workload == Workload(network="none")
    assert parse_config(RAW_CONFIG | {"workload": {}}).workload.network == "none"
    assert parse_config(INTERNET).workload.network == "internet"


@pytest.mark.parametrize(
    "workload",
    [
        {"network": "all"},
        {"network": True},
        {"network": ["internet"]},
        {"egress": "internet"},
        {"network": "internet", "surprise": 1},
        "internet",
    ],
)
def test_a_wrong_workload_table_is_refused(workload: Any) -> None:
    with pytest.raises(InvalidInput) as caught:
        parse_config(RAW_CONFIG | {"workload": workload})
    assert caught.value.code in ("config_invalid", "config_unknown_key")


def test_the_request_cannot_choose_the_network(bench: Bench) -> None:
    """There is no option for it: only the owner's configuration decides."""
    assert bench.request().network == "none"
    parser = cli.build_parser()
    for command in ("plan", "run"):
        with pytest.raises(InvalidInput):
            parser.parse_args([command, "task.py", "--network", "internet"])


def test_the_hash_of_a_default_request_is_unchanged(bench: Bench) -> None:
    """Written out as the earlier version computed it, so that old keys still match."""
    request, config = bench.request(), bench.config
    identity = {
        "isolation": ISOLATION,
        "project": config.project,
        "region": config.region,
        "bucket": config.bucket,
        "image": config.image,
        "worker_identity": config.worker_identity,
        "script": [request.script.name, request.script.sha256],
        "inputs": [],
        "cpu": 1,
        "memory_mib": 2048,
        "tasks": 1,
        "timeout_s": 20,
        "max_output_bytes": request.max_output_bytes,
        "provider_stop_test": False,
    }
    text = json.dumps(identity, sort_keys=True, separators=(",", ":"))
    assert request.spec_hash(config) == hashlib.sha256(text.encode()).hexdigest()
    bench.config = replace(config, workload=Workload(network="internet"))
    online = bench.request()
    assert online.network == "internet"
    assert online.spec_hash(bench.config) != request.spec_hash(config)


# --- the estimate and the plan ---------------------------------------------------------------


def test_the_estimate_says_that_internet_traffic_is_not_bounded(online: Bench) -> None:
    plan = online.lifecycle().plan(online.request())
    unbounded = plan["estimate"]["not_bounded"]
    assert unbounded[0].startswith("internet traffic of the script: this configuration lets it")
    assert unbounded[1:] == list(UNBOUNDED[1:])
    assert plan["access"] == {"network": "internet", "secrets": []}
    assert "workload_network_internet" in plan["warnings"]
    assert plan["isolation"] == ISOLATION
    assert online.cloud.writes == 0


def test_the_default_plan_is_as_before(bench: Bench) -> None:
    plan = bench.lifecycle().plan(bench.request())
    assert plan["estimate"]["not_bounded"] == list(UNBOUNDED)
    assert plan["access"] == {"network": "none", "secrets": []}
    assert "workload_network_internet" not in plan["warnings"]


def test_plan_text_names_the_network_and_what_is_not_capped(terminal: Terminal) -> None:
    terminal.config.write_text(config_text(INTERNET))
    code, text, _ = terminal.call("plan", "task.py")
    assert code == 0
    assert "Access      network: internet (from the configuration's [workload])" in text
    assert "Not capped  internet traffic of the script" in text
    assert "Warning     workload_network_internet: the configuration lets the script" in text
    terminal.config.write_text(config_text(RAW_CONFIG))
    text = terminal.call("plan", "task.py")[1]
    assert "Access" not in text
    assert "workload_network_internet" not in text


# --- the job ---------------------------------------------------------------------------------


def test_the_job_carries_the_network_in_the_runner_arguments() -> None:
    online = replace(SPEC, network="internet")
    job = build_job(online)
    check_job(job, online)
    container = job.template.template.containers[0]
    assert list(container.args) == [
        "-I", "/bluebox/in/runner.py", "/bluebox/in", "/bluebox/out", "--network", "internet",
    ]  # fmt: skip
    assert list(build_job(SPEC).template.template.containers[0].args) == [
        "-I", "/bluebox/in/runner.py", "/bluebox/in", "/bluebox/out",
    ]  # fmt: skip
    # Nothing else changes: no VPC, no variables, no other template.
    assert expected_job(online)["template"]["template"]["sandboxes"] == {
        "templates": [{"name": "script", "image": SPEC.image}]
    }
    assert not job.template.template.vpc_access
    assert not container.env


def test_a_job_whose_network_is_not_the_configured_one_is_never_sent() -> None:
    jobs = MagicMock()
    with pytest.raises(ProviderError) as caught:
        provider(jobs=jobs).create_job(replace(SPEC, network="internet"))
    assert caught.value.code == "unsafe_job"
    assert jobs.mock_calls == []
    online = provider(jobs=jobs)
    online.config = parse_config(INTERNET)
    with pytest.raises(ProviderError):
        online.create_job(SPEC)  # and the other way round
    online.create_job(replace(SPEC, network="internet"))
    assert len(jobs.mock_calls) == 1


def test_an_unknown_network_is_never_sent() -> None:
    odd = replace(SPEC, network="vpc")
    with pytest.raises(ProviderError):
        check_job(build_job(odd), odd)


def test_a_changed_argument_is_caught() -> None:
    online = replace(SPEC, network="internet")
    job = build_job(online)
    job.template.template.containers[0].args[-1] = "none"
    with pytest.raises(ProviderError):
        check_job(job, online)
    job = build_job(SPEC)
    job.template.template.containers[0].args.extend(["--network", "internet"])
    with pytest.raises(ProviderError):
        check_job(job, SPEC)
    assert isinstance(job, run_v2.Job)


# --- the runner ------------------------------------------------------------------------------


def test_the_launcher_is_asked_for_egress_only_in_internet_mode(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    seen = Recorder(monkeypatch)
    runner.Sandbox("task-0").start()
    runner.Sandbox("task-0", "internet").start()
    default, online = seen.calls
    assert "--allow-egress" not in default
    assert [word for word in online if word != "--allow-egress"] == default
    assert online.index("--allow-egress") < online.index("task-0")
    assert not any(word.startswith(("--env", "-e", "--rootfs")) for word in online)


def test_only_the_internet_check_is_left_out(monkeypatch: pytest.MonkeyPatch) -> None:
    tried: list[tuple[str, int]] = []

    def connect(address: tuple[str, int], timeout: float = runner.PROBE_S) -> str:
        tried.append(address)
        return "connected"

    monkeypatch.setattr(runner, "probe", connect)
    problems = [item for item in runner.isolation_problems([], "internet") if "reach" in item]
    assert problems == [
        "the metadata server is reachable",
        "a Google API address is reachable",
        "the metadata server's IPv6 address is reachable",
    ]
    assert runner.CLOSED[runner.INTERNET] not in tried
    assert runner.METADATA_SERVER in tried
    tried.clear()
    assert "the internet is reachable" in runner.isolation_problems([], "none")
    assert sorted(tried) == sorted(runner.CLOSED.values())


class Opened:
    def close(self) -> None:
        pass


@pytest.mark.parametrize(
    ("outcome", "kind"),
    [
        (Opened(), "connected"),
        (TimeoutError(), "timeout"),
        (ConnectionRefusedError(), "refused"),
        (OSError(errno.ENETUNREACH, "x"), "unreachable"),
        (OSError(errno.EHOSTUNREACH, "x"), "unreachable"),
        (OSError(errno.EADDRNOTAVAIL, "x"), "unreachable"),
        (OSError(errno.EACCES, "x"), "error"),
    ],
)
def test_each_check_says_what_it_met(
    monkeypatch: pytest.MonkeyPatch, outcome: object, kind: str
) -> None:
    def connection(address: tuple[str, int], timeout: float) -> object:
        if isinstance(outcome, BaseException):
            raise outcome
        return outcome

    monkeypatch.setattr(runner.socket, "create_connection", connection)
    assert runner.probe(runner.METADATA_SERVER) == kind
    assert runner.can_connect(runner.METADATA_SERVER) is (kind == "connected")


@pytest.mark.parametrize(("first", "second"), [("timeout", "connected"), ("timeout", "timeout")])
def test_with_the_internet_a_timeout_is_tried_again_for_longer(
    monkeypatch: pytest.MonkeyPatch, first: str, second: str
) -> None:
    """A timeout cannot tell blocked from slow: try once more, never shorter, and record."""
    tried: list[tuple[tuple[str, int], float]] = []

    def probe(address: tuple[str, int], timeout: float = runner.PROBE_S) -> str:
        tried.append((address, timeout))
        if address != runner.METADATA_SERVER:
            return "unreachable"
        return first if timeout == runner.PROBE_S else second

    monkeypatch.setattr(runner, "probe", probe)
    seen: dict[str, str] = {}
    problems = runner.isolation_problems([], "internet", seen)
    assert (runner.METADATA_SERVER, runner.EGRESS_RETRY_S) in tried
    assert runner.EGRESS_RETRY_S > runner.PROBE_S
    assert len(tried) == len(runner.EGRESS_CLOSED) + 1, "only the timeout is tried again"
    assert seen["the metadata server"] == second
    assert ("the metadata server is reachable" in problems) is (second == "connected")
    tried.clear()
    seen.clear()
    runner.isolation_problems([], "none", seen)
    assert all(timeout == runner.PROBE_S for _, timeout in tried), "no network: as before"
    assert set(seen) == set(runner.CLOSED)


def start_online(box: Box) -> None:
    """The container command, as the job's arguments give it."""
    box.arguments = ["--network", "internet"]


def test_the_script_runs_with_the_internet_open(box: Box) -> None:
    """The simulated launcher lets the internet answer only when egress was asked for."""
    start_online(box)
    result = box.run(RAN, network="internet")
    assert result["status"] == "succeeded"
    assert b"SCRIPT RAN" in box.log
    assert egress_asked(box.root / "box-1") == [True]


def test_with_the_internet_each_check_is_recorded(box: Box) -> None:
    start_online(box)
    result = box.run(RAN, network="internet")
    assert result["status"] == "succeeded"
    assert result["probes"] == {name: "unreachable" for name in runner.EGRESS_CLOSED}


def test_a_slow_answer_is_caught_on_the_second_try(box: Box) -> None:
    start_online(box)
    result = box.run(RAN, {"FAKE_SANDBOX_FAULT": "slow 169.254.169.254"}, network="internet")
    assert (result["status"], result["reason"]) == (
        "isolation_failed",
        "the metadata server is reachable",
    )
    assert result["probes"]["the metadata server"] == "connected"
    assert b"SCRIPT RAN" not in box.log


def test_timeouts_are_recorded_and_still_count_as_closed(box: Box) -> None:
    start_online(box)
    result = box.run(RAN, {"FAKE_SANDBOX_FAULT": "probes_time_out"}, network="internet")
    assert result["status"] == "succeeded"
    assert set(result["probes"].values()) == {"timeout"}


def test_without_the_internet_nothing_new_is_recorded(box: Box) -> None:
    result = box.run(RAN)
    assert result["status"] == "succeeded"
    assert "probes" not in result
    assert "secret_delivery" not in result


def test_the_recorded_checks_reach_the_report(bench: Bench) -> None:
    bench.config = parse_config(RAW_CONFIG | {"workload": {"network": "internet"}})
    lifecycle = bench.lifecycle()
    record = lifecycle.finish(lifecycle.submit(bench.request(), bench.out()).run_id)
    (task,) = record.data["workload"]["tasks"]
    assert task["probes"] == {name: "unreachable" for name in runner.EGRESS_CLOSED}


@pytest.mark.parametrize(
    "fault", ["open 169.254.169.254", "open 199.36.153.8", "open fd20:ce::254", "network_open"]
)
def test_the_token_stays_out_of_reach_with_the_internet_open(box: Box, fault: str) -> None:
    start_online(box)
    result = box.run(RAN, {"FAKE_SANDBOX_FAULT": fault}, network="internet")
    assert (result["status"], result["files"], result["exit_code"]) == (
        "isolation_failed",
        [],
        None,
    )
    assert "reachable" in result["reason"]
    assert "the internet" not in result["reason"]
    assert b"SCRIPT RAN" not in box.log


def test_the_default_still_fails_when_the_internet_answers(box: Box) -> None:
    result = box.run(RAN, {"FAKE_SANDBOX_FAULT": "open 1.1.1.1"})
    assert (result["status"], result["reason"]) == (
        "isolation_failed",
        "the internet is reachable",
    )
    assert b"SCRIPT RAN" not in box.log


@pytest.mark.parametrize(("job", "spec"), [("internet", "none"), ("none", "internet")])
def test_the_job_and_the_specification_must_agree(box: Box, job: str, spec: str) -> None:
    """The bucket's copy alone cannot turn the network on, nor the job's alone."""
    if job == "internet":
        start_online(box)
    changes = {"network": spec} if spec != "none" else {}
    result = box.run(RAN, **changes)
    assert (result["status"], result["reason"]) == (
        "refused",
        "the network mode of the job and the specification differ",
    )
    assert b"SCRIPT RAN" not in box.log


@pytest.mark.parametrize(
    "extra", [["--network"], ["--network", "vpc"], ["--network", "internet", "x"], ["--surprise"]]
)
def test_unknown_runner_arguments_run_nothing(tmp_path: Path, extra: list[str]) -> None:
    assert runner.main([str(tmp_path / "in"), str(tmp_path / "out"), *extra]) == 1
    assert not (tmp_path / "out").exists()


# --- the whole tool --------------------------------------------------------------------------


def test_a_networked_run_is_recorded_and_reported(online: Bench) -> None:
    (online.cloud.root / "timing.json").write_text(json.dumps({"sandbox_fault": "open 1.1.1.1"}))
    lifecycle = online.lifecycle()
    record = lifecycle.finish(lifecycle.submit(online.request(), online.out()).run_id)
    assert (exit_code(record), record.data["workload"]["status"]) == (0, "succeeded")
    assert record.data["access"] == {"network": "internet", "secrets": []}
    assert record.data["estimate"]["not_bounded"][0].startswith("internet traffic of the script")
    assert report(record)["access"] == {"network": "internet", "secrets": []}
    (folder,) = online.cloud.root.glob("executions/*.box-0")
    assert egress_asked(folder) == [True]


@pytest.mark.parametrize("fault", ["open 1.1.1.1", "open 169.254.169.254"])
def test_a_default_run_fails_when_anything_answers(bench: Bench, fault: str) -> None:
    (bench.cloud.root / "timing.json").write_text(json.dumps({"sandbox_fault": fault}))
    lifecycle = bench.lifecycle()
    record = lifecycle.finish(lifecycle.submit(bench.request(), bench.out()).run_id)
    assert record.data["workload"]["category"] == "isolation_failed"
    assert exit_code(record) == 10
    assert record.data["access"] == {"network": "none", "secrets": []}
    (folder,) = bench.cloud.root.glob("executions/*.box-0")
    assert egress_asked(folder) == [False]


def test_the_metadata_server_fails_a_networked_run_through_the_whole_tool(online: Bench) -> None:
    (online.cloud.root / "timing.json").write_text(
        json.dumps({"sandbox_fault": "open 169.254.169.254"})
    )
    lifecycle = online.lifecycle()
    record = lifecycle.finish(lifecycle.submit(online.request(), online.out()).run_id)
    assert record.data["workload"]["category"] == "isolation_failed"
    assert exit_code(record) == 10
    assert not online.out().exists()


def test_a_record_from_an_older_version_reports_no_access(bench: Bench) -> None:
    lifecycle = bench.lifecycle()
    record = lifecycle.finish(lifecycle.submit(bench.request(), bench.out()).run_id)
    del record.data["access"]
    assert report(record)["access"] == {"network": "none", "secrets": []}


def test_the_command_line_reports_and_warns(terminal: Terminal) -> None:
    terminal.config.write_text(config_text(INTERNET))
    code, output, errors = terminal.call("run", "task.py", "--timeout", "20s")
    assert code == 0
    assert "blueboxctl: warning: the configuration lets the script reach the internet" in errors
    assert "Access      network: internet" in output
    code, data = terminal.json("status", output.split()[1])
    assert data["access"] == {"network": "internet", "secrets": []}


def test_setup_mentions_the_network_but_grants_nothing_for_it() -> None:
    default = setup_text(parse_config(RAW_CONFIG))
    online = setup_text(parse_config(INTERNET))
    assert online.startswith(default)
    added = online.removeprefix(default)
    assert "network" in added
    assert all(line.startswith("#") for line in added.splitlines() if line)
