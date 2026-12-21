"""The caller's own labels, and what ``list --json`` says about each run.

Labels are for the caller's bookkeeping: they go on the job and into the ledger, and the
tool never reads them back to decide anything.
"""

from __future__ import annotations

import json
from dataclasses import replace
from datetime import UTC, datetime
from typing import Any

import pytest
from conftest import Bench
from test_cli import Terminal
from test_gcp import SPEC

from blueboxctl.config import parse_labels
from blueboxctl.errors import InvalidInput, ProviderError
from blueboxctl.gcp import build_job, check_job

RUN = ("run", "task.py", "--timeout", "1m", "--detach")


@pytest.fixture
def terminal(
    bench: Bench, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> Terminal:
    monkeypatch.chdir(bench.folder)
    made = Terminal(bench, capsys)
    monkeypatch.setenv("BLUEBOX_CONFIG", str(made.config))
    return made


def test_labels_are_sorted_pairs() -> None:
    assert parse_labels(["team=data", "batch-id=b_7", "note="]) == (
        ("batch-id", "b_7"),
        ("note", ""),
        ("team", "data"),
    )
    assert parse_labels([]) == ()


@pytest.mark.parametrize(
    ("items", "code"),
    [
        (["team"], "invalid_label"),
        (["Team=data"], "invalid_label"),
        (["team=Data"], "invalid_label"),
        (["1team=data"], "invalid_label"),
        (["team=a b"], "invalid_label"),
        (["team=d\u00e9j\u00e0"], "invalid_label"),
        (["k" * 64 + "=v"], "invalid_label"),
        (["k=" + "v" * 64], "invalid_label"),
        (["bluebox-run=x"], "reserved_label"),
        (["blueboxanything=x"], "reserved_label"),
        (["managed-by=me"], "reserved_label"),
        (["goog-x=y"], "reserved_label"),
        (["team=a", "team=b"], "duplicate_label"),
        ([f"k{index}=v" for index in range(9)], "too_many_labels"),
    ],
)
def test_a_wrong_label_is_refused(items: list[str], code: str) -> None:
    with pytest.raises(InvalidInput) as caught:
        parse_labels(items)
    assert caught.value.code == code


def test_labels_are_part_of_the_request(bench: Bench) -> None:
    plain = bench.request().spec_hash(bench.config)
    labelled = bench.request(labels=["team=data"]).spec_hash(bench.config)
    assert plain != labelled
    assert bench.request(labels=["b=1", "a=2"]).spec_hash(bench.config) == bench.request(
        labels=["a=2", "b=1"]
    ).spec_hash(bench.config)


def test_the_same_key_with_other_labels_is_refused(bench: Bench) -> None:
    lifecycle = bench.lifecycle()
    lifecycle.submit(bench.request(labels=["team=data"]), bench.out())
    with pytest.raises(InvalidInput) as caught:
        lifecycle.submit(bench.request(labels=["team=other"]), bench.out("other"))
    assert caught.value.code == "key_reused"


def test_the_job_carries_both_kinds_of_label(bench: Bench) -> None:
    lifecycle = bench.lifecycle()
    record = lifecycle.submit(bench.request(labels=["team=data"]), bench.out())
    (job,) = (bench.cloud.root / "jobs").glob("*.json")
    found = json.loads(job.read_text())["labels"]
    assert found["team"] == "data"
    assert found["bluebox-run"] == record.run_id
    assert found["managed-by"] == "blueboxctl"
    assert record.data["labels"] == {"team": "data"}
    assert record.data["idempotency_key"] == "k1"
    assert lifecycle.plan(bench.request(labels=["team=data"]))["labels"] == {"team": "data"}


def test_the_last_look_accepts_valid_caller_labels() -> None:
    spec = replace(SPEC, labels=SPEC.labels | {"team": "data", "note": ""})
    check_job(build_job(spec), spec)


@pytest.mark.parametrize(
    "extra",
    [
        {"Team": "data"},
        {"team": "Data"},
        {"goog-x": "y"},
        {"bluebox-other": "y"},
        {f"k{index}": "v" for index in range(9)},
    ],
)
def test_the_last_look_refuses_odd_labels(extra: dict[str, str]) -> None:
    spec = replace(SPEC, labels=SPEC.labels | extra)
    with pytest.raises(ProviderError) as caught:
        check_job(build_job(spec), spec)
    assert caught.value.code == "unsafe_job"


def test_the_last_look_needs_the_tools_own_label() -> None:
    spec = replace(SPEC, labels={k: v for k, v in SPEC.labels.items() if k != "managed-by"})
    with pytest.raises(ProviderError):
        check_job(build_job(spec), spec)


def test_list_shows_when_each_run_was_made_its_key_and_labels(terminal: Terminal) -> None:
    code, _, _ = terminal.call(*RUN, "--idempotency-key", "batch-7", "--label", "team=data")
    assert code == 0
    (row,) = terminal.json("list")[1]["runs"]
    created = datetime.fromtimestamp(terminal.bench.clock.now(), UTC)
    assert row["created"] == created.isoformat(timespec="seconds").replace("+00:00", "Z")
    assert row["idempotency_key"] == "batch-7"
    assert row["labels"] == {"team": "data"}
    assert set(row) == {
        "run_id",
        "state",
        "workload",
        "reserved_usd",
        "created",
        "idempotency_key",
        "labels",
        "access",
    }
    assert row["access"] == {"network": "none", "secrets": []}


def test_a_run_recorded_before_this_version_lists_null_and_no_labels(
    terminal: Terminal,
) -> None:
    terminal.call(*RUN)
    ledger = terminal.bench.lifecycle().ledger
    (record,) = ledger.all()
    data: dict[str, Any] = dict(record.data)
    del data["labels"], data["idempotency_key"], data["access"]
    ledger.db.execute(
        "UPDATE runs SET data = ? WHERE run_id = ?", (json.dumps(data), record.run_id)
    )
    (row,) = terminal.json("list")[1]["runs"]
    assert (row["idempotency_key"], row["labels"]) == (None, {})
    assert row["access"] == {"network": "none", "secrets": []}, "what such a run had"


def test_a_wrong_label_on_the_command_line_sends_nothing(terminal: Terminal) -> None:
    code, data = terminal.json(*RUN, "--label", "managed-by=me")
    assert (code, data["error"]["code"]) == (2, "reserved_label")
    assert terminal.connected == 0
