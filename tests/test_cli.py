"""Output contracts and exit codes of the command line."""

from __future__ import annotations

import json
import re
import shlex
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest
from conftest import RAW_CONFIG, STUDY, Bench

from blueboxctl import cli
from blueboxctl.config import STARTUP_NOTE, Config, parse_config
from blueboxctl.errors import InvalidInput, ProviderAmbiguous, ProviderAuthError, ProviderError
from blueboxctl.provider import MAX_LOG_LINES, LogLine, Provider, job_name
from blueboxctl.simulator.cloud import FakeCloud

# Every key of a run report, exactly: a new key is a deliberate change to this set. The JSON
# contract is additive ("fields are added over time, not renamed or removed"), so a key may
# join but never leave or change its meaning. v0.2.0's own tests held the set without
# `access`, `phase`, `holds_slot`, `holds_slot_until` and `settle_after`; test_compatibility.py
# runs v0.2.0 beside
# this code and allows only those additions. `previous_voids` appears only on a run whose key
# was used again after a voided attempt.
REPORT_KEYS = {
    "schema_version", "mode", "run_id", "state", "workload", "outputs", "cleanup", "estimate",
    "reserved_usd", "observed", "billed_cost_usd", "billed_cost_reason", "timings", "versions",
    "warnings", "next_command", "compute_state", "access", "phase", "holds_slot", "settle_after",
    "holds_slot_until",
}  # fmt: skip


class Terminal:
    def __init__(self, bench: Bench, capsys: pytest.CaptureFixture[str]) -> None:
        self.bench, self.capsys = bench, capsys
        self.config = bench.folder / "config.toml"
        lines = [f"{key} = {json.dumps(value)}" for key, value in RAW_CONFIG.items()]
        self.config.write_text("\n".join(lines))
        self.connected = 0
        self.signed_in = True

    def factory(self, config: Config) -> Provider:
        if not self.signed_in:
            raise ProviderAuthError("auth_failed", "Google credentials are missing or expired")
        self.connected += 1
        return self.bench.cloud

    def study(self) -> None:
        """Use the 32-task study's limits."""
        self.config.write_text(self.config.read_text() + "\n" + STUDY)

    def call(self, *arguments: str) -> tuple[int, str, str]:
        command = [*arguments, "--config", str(self.config)]
        code = cli.main(command, self.factory, self.bench.clock)  # type: ignore[arg-type]
        captured = self.capsys.readouterr()
        return code, captured.out, captured.err

    def json(self, *arguments: str) -> tuple[int, Any]:
        code, output, _ = self.call(*arguments, "--json")
        assert output.count("\n") == 1, "exactly one JSON document"
        return code, json.loads(output)


@pytest.fixture
def terminal(
    bench: Bench, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> Terminal:
    monkeypatch.chdir(bench.folder)
    terminal = Terminal(bench, capsys)
    # The tests' configuration is also the default one, so printed commands stay short.
    monkeypatch.setenv("BLUEBOX_CONFIG", str(terminal.config))
    return terminal


def test_plan_never_builds_a_client(terminal: Terminal) -> None:
    code, plan = terminal.json("plan", "task.py")
    assert code == 0
    assert plan["estimate"]["compute_upper_usd"] == "0.016720"
    assert terminal.connected == 0
    code, text, _ = terminal.call("plan", "task.py")
    assert "Nothing was sent to the cloud." in text
    assert "Not capped  internet traffic" in text


def test_run_reports_every_field(terminal: Terminal) -> None:
    code, data = terminal.json("run", "task.py", "--timeout", "20s")
    assert code == 0
    assert set(data) == REPORT_KEYS
    assert (terminal.bench.folder / "out" / data["run_id"] / "task-0/index.txt").exists()
    code, text, _ = terminal.call("status", data["run_id"])
    assert code == 0
    assert "Workload    succeeded, exit 0" in text
    assert "Cleanup     verified" in text
    assert "not a maximum bill" in text


@pytest.mark.parametrize(
    ("arguments", "code", "name"),
    [
        (["plan", "absent.py"], 2, "invalid_file"),
        (["plan", "task.py", "--tasks", "many"], 2, "usage"),
        (["plan", "task.py", "--surprise"], 2, "usage"),
        (["frobnicate"], 2, "usage"),
        (["plan", "task.py", "--tasks", "5"], 3, "above_policy"),
        (["run", "task.py", "--tasks", "5"], 3, "above_policy"),
        (["run", "task.py", "--max-estimated-cost", "0.001"], 3, "estimate_above_limit"),
        (["status", "r000000000000"], 5, "run_not_found"),
        (["reconcile", "--delete-unlisted"], 2, "run_required"),
    ],
)
def test_errors_have_stable_codes_and_write_nothing(
    terminal: Terminal, arguments: list[str], code: int, name: str
) -> None:
    actual, data = terminal.json(*arguments)
    assert (actual, data["error"]["code"]) == (code, name)
    assert terminal.bench.cloud.writes == 0


def test_stale_prices_stop_plan_and_run(
    terminal: Terminal, monkeypatch: pytest.MonkeyPatch
) -> None:
    table = terminal.bench.table | {"as_of": "2020-01-01"}
    monkeypatch.setattr(cli, "packaged_table", lambda: table)
    for command in ("plan", "run"):
        code, data = terminal.json(command, "task.py")
        assert (code, data["error"]["code"]) == (4, "price_stale")
    assert terminal.connected == 0


def test_daily_limit_is_visible_in_plan(terminal: Terminal) -> None:
    terminal.config.write_text(
        terminal.config.read_text() + "\n[policy]\nmax_estimated_cost_per_day_usd = 0.02\n"
    )
    assert terminal.call("run", "task.py", "--timeout", "20s")[0] == 0
    code, data = terminal.json("plan", "task.py")
    assert (code, data["error"]["code"]) == (3, "daily_limit")


def test_detach_then_status_then_fetch(terminal: Terminal) -> None:
    terminal.bench.cloud.mode = "manual"
    code, data = terminal.json("run", "task.py", "--detach")
    assert (code, data["state"]) == (0, "pending")
    assert data["next_command"] == f"blueboxctl fetch {data['run_id']}"
    assert terminal.json("status", data["run_id"])[0] == 0
    code, found = terminal.json("reconcile")
    assert (code, len(found["leftovers"])) == (30, 1)
    assert terminal.json("cancel", data["run_id"])[0] == 12
    assert terminal.json("reconcile") == (
        0,
        {"schema_version": 1, "mode": "live", "leftovers": []},
    )
    _, listing = terminal.json("list", "--active")
    assert listing["runs"] == []


def test_logs_are_stripped_of_terminal_control(terminal: Terminal) -> None:
    terminal.bench.script.write_text(r"print('\x1b[31mred\x1b[0m \x1b]0;title\x07 \x00 plain')")
    _, data = terminal.json("run", "task.py", "--timeout", "20s")
    code, text, _ = terminal.call("logs", data["run_id"])
    assert code == 0
    assert "red" in text
    assert "plain" in text
    assert "\x1b" not in text
    assert "title" not in text


def test_logs_drop_characters_that_reverse_the_text(terminal: Terminal) -> None:
    terminal.bench.script.write_text(r"print('a\u202eb\u2066c\u200fd')")
    _, data = terminal.json("run", "task.py", "--timeout", "20s")
    assert "abcd" in terminal.json("logs", data["run_id"])[1]["lines"]


def test_cut_logs_show_the_newest_lines_and_say_so(
    terminal: Terminal, monkeypatch: pytest.MonkeyPatch
) -> None:
    _, data = terminal.json("run", "task.py", "--timeout", "20s")
    for count, cut in ((MAX_LOG_LINES, False), (MAX_LOG_LINES + 1, True)):
        lines = [str(number) for number in range(count)]
        monkeypatch.setattr(terminal.bench.cloud, "_log_lines", lambda *names, lines=lines: lines)
        _, shown = terminal.json("logs", data["run_id"])
        assert (shown["truncated"], len(shown["lines"])) == (cut, MAX_LOG_LINES)
        assert shown["lines"][-1] == lines[-1]
        assert ("earlier lines are missing" in terminal.call("logs", data["run_id"])[2]) is cut


def test_logs_json_adds_entries_and_keeps_the_lines(terminal: Terminal) -> None:
    terminal.bench.script.write_text('import json\nprint(json.dumps({"n": 2, "ok": True}))')
    _, data = terminal.json("run", "task.py", "--timeout", "20s")
    code, shown = terminal.json("logs", data["run_id"])
    assert code == 0
    assert set(shown) == {"schema_version", "mode", "run_id", "lines", "entries", "truncated"}
    assert '{"n": 2, "ok": true}' in shown["lines"]
    assert [entry["text"] for entry in shown["entries"]] == shown["lines"]
    for entry in shown["entries"]:  # the simulator records text only
        assert (entry["timestamp"], entry["insert_id"], entry["task_index"]) == (None, None, None)


def test_logs_json_shows_what_the_provider_says_of_each_line(
    terminal: Terminal, monkeypatch: pytest.MonkeyPatch
) -> None:
    _, data = terminal.json("run", "task.py", "--timeout", "20s")
    found = [
        LogLine("a\x1b[31m", "2026-12-20T00:00:00Z", "id\x1b1", 0),
        LogLine('{"n": 2}', None, None, 3),
    ]
    monkeypatch.setattr(terminal.bench.cloud, "log_entries", lambda *names: found)
    _, shown = terminal.json("logs", data["run_id"])
    assert shown["lines"] == ["a", '{"n": 2}']
    assert shown["entries"] == [
        {"text": "a", "timestamp": "2026-12-20T00:00:00Z", "insert_id": "id1", "task_index": 0},
        {"text": '{"n": 2}', "timestamp": None, "insert_id": None, "task_index": 3},
    ]


def test_the_identity_that_acts_is_named(terminal: Terminal) -> None:
    _, plan = terminal.json("plan", "task.py")
    assert (plan["submitter_identity"], plan["warnings"]) == (None, ["no_submitter_identity"])
    _, text, _ = terminal.call("plan", "task.py")
    assert "Acts as     your own Google sign-in" in text
    assert "Warning     no_submitter_identity: " in text
    _, _, errors = terminal.call("run", "task.py", "--timeout", "20s")
    assert "warning: without submitter_identity" in errors
    identity = "submitter@example-project.iam.gserviceaccount.com"
    terminal.config.write_text(f'submitter_identity = "{identity}"\n' + terminal.config.read_text())
    _, plan = terminal.json("plan", "task.py")
    assert (plan["submitter_identity"], plan["warnings"]) == (identity, [])
    assert f"Acts as     {identity}" in terminal.call("plan", "task.py")[1]
    _, _, errors = terminal.call("run", "task.py", "--timeout", "20s")
    assert f"acting as {identity}" in errors
    assert "warning" not in errors


# --- two configurations and one ledger ----------------------------------------------------


class TwoPlaces:
    """A run in one project, and a default configuration that names another place."""

    def __init__(self, terminal: Terminal, monkeypatch: pytest.MonkeyPatch, **other: str) -> None:
        self.terminal, self.bench = terminal, terminal.bench
        self.other = FakeCloud(self.bench.folder / "other-cloud", now=self.bench.clock.now)
        self.default = self.bench.folder / "default.toml"
        raw = RAW_CONFIG | other
        self.place = parse_config(raw)
        self.default.write_text("\n".join(f"{k} = {json.dumps(v)}" for k, v in raw.items()))
        monkeypatch.setenv("BLUEBOX_CONFIG", str(self.default))

    def call(self, *arguments: str) -> tuple[int, str, str]:
        """Like a shell: nothing is added to the command."""
        clouds = {True: self.other, False: self.bench.cloud}
        code = cli.main(
            [*arguments],
            lambda config: clouds[config == self.place],
            self.bench.clock,  # type: ignore[arg-type]
        )
        captured = self.terminal.capsys.readouterr()
        return code, captured.out, captured.err


@pytest.mark.parametrize("key", ["project", "region", "bucket"])
@pytest.mark.parametrize("state", ["running", "cleanup_failed", "held", "closed"])
def test_another_configuration_is_refused_before_anything_is_read_or_written(
    terminal: Terminal, monkeypatch: pytest.MonkeyPatch, key: str, state: str
) -> None:
    value = {"project": "other-project", "region": "us-east1", "bucket": "other-bucket"}[key]
    places = TwoPlaces(terminal, monkeypatch, **{key: value})
    bench = terminal.bench
    lifecycle = bench.lifecycle()
    run_id = lifecycle.submit(bench.request(), bench.out()).run_id
    lifecycle.ledger.update(run_id, state)
    before = lifecycle.ledger.get(run_id)
    for command in (
        ("status", run_id), ("logs", run_id), ("fetch", run_id), ("cancel", run_id),
        ("reconcile", run_id), ("reconcile", run_id, "--discard-outputs"),
    ):  # fmt: skip
        code, output, _ = places.call(*command, "--json")
        error = json.loads(output)["error"]
        assert (code, error["code"]) == (2, "wrong_configuration")
        assert f"another {key}" in error["message"]
        assert "pass the --config" in error["message"]
    assert lifecycle.ledger.get(run_id) == before
    assert places.other.calls == []
    assert bench.leftovers() > 0


def test_ownership_and_deletion_check_the_place_themselves(bench: Bench) -> None:
    record = bench.lifecycle().submit(bench.request(), bench.out())
    bench.config = replace(bench.config, bucket="other-bucket")
    wrong = bench.lifecycle()
    calls = len(bench.cloud.calls)
    for action in (wrong.refresh, wrong._find_owned_job, wrong._delete_files, wrong._load_results):
        with pytest.raises(InvalidInput, match="another bucket"):
            action(record)
    assert len(bench.cloud.calls) == calls


def test_printed_commands_name_the_configuration_and_work(
    terminal: Terminal, monkeypatch: pytest.MonkeyPatch
) -> None:
    places = TwoPlaces(terminal, monkeypatch, project="other-project")
    folder = terminal.bench.folder / "it's $HOME; here"
    folder.mkdir()
    config = terminal.config.rename(folder / "lab.toml")
    places.bench.cloud.mode = "manual"
    code, text, _ = places.call("run", "task.py", "--detach", "--config", str(config))
    run_id = text.split()[1]
    steps = [line[12:].split("  #")[0] for line in text.splitlines() if "blueboxctl " in line]
    assert [shlex.split(step) for step in steps] == [
        ["blueboxctl", command, run_id, "--config", str(config)]
        for command in ("fetch", "status", "cancel")
    ]
    monkeypatch.chdir(folder)  # a relative path is completed
    _, output, _ = places.call("status", run_id, "--config", "lab.toml", "--json")
    command = shlex.split(json.loads(output)["next_command"])
    assert command == ["blueboxctl", "fetch", run_id, "--config", str(config)]
    code, output, _ = places.call("cancel", *command[2:], "--json")
    assert (code, json.loads(output)["state"]) == (12, "closed")
    assert places.other.calls == []


def test_messages_complete_their_commands_too(
    terminal: Terminal, monkeypatch: pytest.MonkeyPatch
) -> None:
    places = TwoPlaces(terminal, monkeypatch, project="other-project")
    places.bench.cloud.mode = "manual"
    config = ("--config", str(terminal.config))
    for _ in range(2):
        places.call("run", "task.py", "--detach", *config)
    code, _, errors = places.call("run", "task.py", *config)
    assert code == 3
    assert f"`blueboxctl list --active --config {terminal.config}`" in errors


def test_survey_marks_runs_of_another_configuration(
    terminal: Terminal, monkeypatch: pytest.MonkeyPatch
) -> None:
    places = TwoPlaces(terminal, monkeypatch, project="other-project")
    places.bench.cloud.mode = "manual"
    places.call("run", "task.py", "--detach", "--config", str(terminal.config))
    code, output, _ = places.call("reconcile", "--json")
    (row,) = json.loads(output)["leftovers"]
    assert (code, row["job_exists"], row["other_configuration"]) == (30, False, True)
    assert "submitted with another configuration" in places.call("reconcile")[1]


WORKER = '"serviceAccount:$WORKER"'
SUBMITTER = '"serviceAccount:$SUBMITTER"'
OPERATOR = '"$OPERATOR"'


def test_setup_gives_the_submitter_only_the_role_the_tool_needs(terminal: Terminal) -> None:
    text = terminal.json("setup", "--print")[1]["script"]
    commands = "\n".join(line for line in text.splitlines() if not line.startswith("#"))
    granted = re.search(r'--permissions="([^"]+)"', commands)
    assert granted
    assert set(granted[1].split(",")) == {
        "run.jobs.create", "run.jobs.get", "run.jobs.list", "run.jobs.run", "run.jobs.delete",
        "run.executions.get", "run.executions.list", "run.executions.cancel",
        "run.tasks.get", "run.tasks.list", "run.operations.get",
    }  # fmt: skip
    flat = commands.replace("\\\n", " ")
    bound = re.findall(r"gcloud (.+) add-iam-policy-binding \"(\S+)\" .*--role=(\S+)", flat)
    members = re.findall(r"--member=(\S+)", flat)
    assert list(zip(*zip(*bound, strict=True), members, strict=True)) == [
        ("storage buckets", "gs://$BUCKET", "roles/storage.objectUser", WORKER),
        ("projects", "$PROJECT", '"projects/$PROJECT/roles/blueboxSubmitter"', SUBMITTER),
        ("projects", "$PROJECT", "roles/logging.viewer", SUBMITTER),
        ("iam service-accounts", "$WORKER", "roles/iam.serviceAccountUser", SUBMITTER),
        ("storage buckets", "gs://$BUCKET", "roles/storage.objectUser", SUBMITTER),
        ("storage buckets", "gs://$BUCKET", "roles/storage.legacyBucketReader", SUBMITTER),
        ("iam service-accounts", "$SUBMITTER", "roles/iam.serviceAccountTokenCreator", OPERATOR),
    ]


def test_setup_only_prints(terminal: Terminal) -> None:
    code, data = terminal.json("setup", "--print")
    assert code == 0
    assert data["executed"] is False
    script = data["script"]
    assert "PRINTED ONLY" in script
    assert "--soft-delete-duration=0" in script
    assert "roles/owner" not in script
    assert "keys create" not in script
    assert terminal.connected == 0
    assert terminal.call("setup")[0] == 2


def test_internal_errors_hide_details(terminal: Terminal, monkeypatch: pytest.MonkeyPatch) -> None:
    def broken(config: Path) -> None:
        raise RuntimeError("token=abc123")

    monkeypatch.setattr(cli, "load_config", broken)
    code, _, errors = terminal.call("plan", "task.py")
    assert code == 1
    assert "abc123" not in errors


@pytest.mark.parametrize(
    ("arguments", "name"),
    [
        (["plan", "task.py", "--timeout", "9" * 5000 + "s"], "invalid_timeout"),
        (["plan", "task.py", "--memory", "9" * 5000 + "Gi"], "invalid_memory"),
        (["reconcile", "r000000000000", "--discard"], "usage"),
    ],
)
def test_odd_arguments_are_invalid_not_internal(
    terminal: Terminal, arguments: list[str], name: str
) -> None:
    code, data = terminal.json(*arguments)
    assert (code, data["error"]["code"]) == (2, name)


def test_json_cannot_be_abbreviated(terminal: Terminal) -> None:
    code, output, errors = terminal.call("plan", "task.py", "--js")
    assert (code, output) == (2, "")
    assert "unrecognized arguments: --js" in errors


def test_a_folder_as_configuration_is_invalid(terminal: Terminal) -> None:
    assert cli.main(["plan", "task.py", "--config", str(terminal.bench.folder), "--json"]) == 2
    assert json.loads(terminal.capsys.readouterr().out)["error"]["code"] == "config_invalid"


def test_internal_errors_are_one_json_document_too(terminal: Terminal) -> None:
    state = terminal.bench.folder / "state"
    state.mkdir()
    (state / "ledger.db").write_bytes(b"not a database" * 100)
    code, data = terminal.json("run", "task.py")
    assert code == 1
    assert data["error"] == {
        "code": "internal_error", "message": "internal error (DatabaseError)",
    }  # fmt: skip
    assert terminal.bench.cloud.calls == []


def test_real_client_is_refused_offline(terminal: Terminal) -> None:
    command = ["run", "task.py", "--config", str(terminal.config), "--json"]
    assert cli.main(command) == 1
    output = json.loads(terminal.capsys.readouterr().out)
    assert output["error"]["code"] == "offline"


@pytest.mark.parametrize(
    ("method", "error", "code"),
    [
        ("create_job", ProviderAmbiguous("provider_unclear", "x"), "submission_unknown"),
        ("get_execution", ProviderAuthError("auth_failed", "x"), "auth_failed"),
    ],
)
def test_uncertain_runs_still_report_how_to_continue(
    terminal: Terminal, method: str, error: Exception, code: str
) -> None:
    terminal.bench.cloud.fail(method, error)
    actual, data = terminal.json("run", "task.py", "--timeout", "20s")
    assert actual == 20
    assert set(data) == REPORT_KEYS | {"error"}
    assert data["error"]["code"] == code
    assert data["next_command"].endswith(data["run_id"])
    assert data["cleanup"]["status"] == "pending"


# --- sign-in problems: what was sent, and what was not ------------------------------------

BY_RUN = ("status", "logs", "fetch", "cancel", "reconcile")
NO_LOGIN = ProviderAuthError("auth_failed", "expired")


@pytest.mark.parametrize("command", BY_RUN)
def test_unknown_run_is_not_found_even_without_credentials(
    terminal: Terminal, command: str
) -> None:
    terminal.signed_in = False
    code, data = terminal.json(command, "r000000000000")
    assert (code, data["error"]["code"]) == (5, "run_not_found")
    code, output, errors = terminal.call(command, "r000000000000")
    assert (code, output) == (5, "")
    assert "run_not_found" in errors


def test_unknown_run_is_not_found_with_the_real_client_and_no_credentials(
    terminal: Terminal, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("BLUEBOX_OFFLINE")  # sockets and credentials stay blocked
    for arguments, code in ((["status", "r000000000000"], 5), (["run", "task.py"], 6)):
        assert cli.main([*arguments, "--config", str(terminal.config), "--json"]) == code
    assert terminal.bench.lifecycle().ledger.all() == []


@pytest.mark.parametrize("command", BY_RUN)
def test_known_active_run_without_credentials_stays_uncertain(
    terminal: Terminal, command: str
) -> None:
    terminal.bench.cloud.mode = "manual"
    run_id = terminal.json("run", "task.py", "--detach")[1]["run_id"]
    terminal.signed_in = False
    code, data = terminal.json(command, run_id)
    assert (code, data["error"]["code"]) == (20, "auth_failed")
    assert "submitted" not in data["error"]
    code, _, errors = terminal.call(command, run_id)
    assert code == 20
    assert "auth_failed" in errors
    assert "nothing was submitted" not in errors


def test_closed_run_is_reported_without_credentials(terminal: Terminal) -> None:
    arguments = ("run", "task.py", "--timeout", "20s", "--idempotency-key", "k")
    run_id = terminal.json(*arguments)[1]["run_id"]
    terminal.signed_in = False
    for command in (("status", run_id), ("fetch", run_id), ("cancel", run_id), arguments):
        code, data = terminal.json(*command)
        assert (code, data["run_id"], data["state"]) == (0, run_id, "closed")
    assert terminal.json("logs", run_id)[0] == 20, "logs are only in the cloud"
    assert terminal.bench.started() == 1


def test_run_without_credentials_says_nothing_was_submitted(terminal: Terminal) -> None:
    command = ("run", "task.py", "--timeout", "20s", "--idempotency-key", "k")
    terminal.signed_in = False
    code, data = terminal.json(*command)
    assert code == 6
    assert data["error"]["code"] == "auth_failed_before_submit"
    assert data["error"]["submitted"] is False
    code, output, errors = terminal.call(*command)
    assert (code, output) == (6, "")
    assert "nothing was submitted" in errors
    assert "safe to reuse" in errors
    assert "uncertain" not in errors
    assert terminal.bench.cloud.calls == []
    assert terminal.json("list")[1]["runs"] == []
    terminal.signed_in = True
    assert terminal.json(*command)[0] == 0
    assert terminal.bench.started() == 1


@pytest.mark.parametrize("method", ["bucket_facts", "list_jobs"])
def test_expired_login_before_the_first_upload_frees_the_key(
    terminal: Terminal, method: str
) -> None:
    command = ("run", "task.py", "--timeout", "20s", "--idempotency-key", "k")
    terminal.bench.cloud.fail(method, NO_LOGIN, NO_LOGIN)
    code, data = terminal.json(*command)
    assert (code, data["error"]["submitted"]) == (6, False)
    code, _, errors = terminal.call(*command)
    assert code == 6
    assert "nothing was submitted" in errors
    assert terminal.bench.cloud.writes == 0
    ledger = terminal.bench.lifecycle().ledger
    (record,) = ledger.all()
    assert (record.state, record.data["void_reason"]) == ("voided", "auth_failed")
    assert ledger.reserved_today(terminal.bench.clock.now()) == 0
    code, text, _ = terminal.call("status", record.run_id)
    assert code == 6
    assert "Compute     not started; nothing was sent to the cloud" in text
    assert terminal.json(*command)[0] == 0
    assert terminal.bench.started() == 1


UNCLEAR = ProviderAmbiguous("provider_unclear", "ConnectionError")
REFUSED = ProviderError("provider_rejected", "Forbidden")
KEYED = ("run", "task.py", "--timeout", "20s", "--idempotency-key", "k")


@pytest.mark.parametrize("method", ["bucket_facts", "list_jobs", "get_execution"])
@pytest.mark.parametrize(
    ("error", "name"),
    [
        (UNCLEAR, "network_failed_before_submit"),
        (REFUSED, "refused_before_submit"),
        (NO_LOGIN, "auth_failed_before_submit"),
    ],
)
def test_any_failure_before_the_first_upload_is_not_submitted(
    terminal: Terminal, method: str, error: ProviderError, name: str
) -> None:
    bench = terminal.bench
    if method == "get_execution":  # only read for another machine's job
        bench.cloud.mode = "manual"
        bench.lifecycle("laptop-2").submit(bench.request("other"), bench.out("other"))
        bench.cloud.mode = "inline"
    before, began = bench.cloud.writes, bench.clock.now()
    bench.cloud.fail(method, *[error] * 2)
    code, data = terminal.json(*KEYED)
    assert (code, data["error"]["code"], data["error"]["submitted"]) == (6, name, False)
    assert bench.cloud.writes == before
    assert bench.clock.now() - began < 5
    run_id = bench.lifecycle().ledger.all()[0].run_id
    code, data = terminal.json("status", run_id)
    assert (code, data["compute_state"]) == (6, "not_started")
    bench.cloud.faults.clear()
    bench.cloud.fail(method, *[error] * 2)
    code, _, errors = terminal.call(*KEYED)
    assert code == 6
    assert "nothing was submitted" in errors
    assert ("sign-in failed" in errors) is (error is NO_LOGIN)
    assert "the cloud run is not affected" not in errors
    bench.cloud.faults.clear()
    assert terminal.json(*KEYED)[0] == 0


@pytest.mark.parametrize(
    ("method", "error"),
    [("upload", UNCLEAR), ("upload", REFUSED), ("upload", NO_LOGIN), ("create_job", REFUSED)],
)
def test_a_failure_after_the_first_upload_only_says_that_no_job_exists(
    terminal: Terminal, method: str, error: ProviderError
) -> None:
    terminal.bench.cloud.fail(method, *[error] * 5)
    code, data = terminal.json(*KEYED)
    assert (code, data["error"]["code"]) == (20, error.code)
    assert data["error"]["job_created"] is False
    assert "submitted" not in data["error"]
    (record,) = terminal.bench.lifecycle().ledger.all()
    assert terminal.json("status", record.run_id)[0] == 20
    terminal.bench.cloud.faults.clear()
    terminal.bench.cloud.fail(method, *[error] * 5)
    _, _, errors = terminal.call(*KEYED)
    assert "no job was created, but files may have been uploaded" in errors
    assert "nothing was" not in errors
    terminal.bench.cloud.faults.clear()
    assert terminal.json(*KEYED)[0] == 0
    assert terminal.bench.started() == 1


def test_an_unclear_create_call_is_never_called_not_submitted(terminal: Terminal) -> None:
    terminal.bench.cloud.fail("create_job", UNCLEAR)
    code, data = terminal.json(*KEYED)
    assert (code, data["error"]["code"]) == (20, "submission_unknown")
    assert not {"submitted", "job_created"} & set(data["error"])
    assert data["compute_state"] == "unknown"


def test_run_that_is_cancelled_while_preparing_says_so(terminal: Terminal) -> None:
    real = terminal.bench.cloud.upload

    def upload(name: str, data: bytes) -> None:
        real(name, data)
        ledger = terminal.bench.lifecycle().ledger
        ledger.update(ledger.all()[0].run_id, cancel_requested=True)  # as `cancel` does

    terminal.bench.cloud.upload = upload  # type: ignore[method-assign]
    code, data = terminal.json(*KEYED)
    assert (code, data["error"]["code"]) == (12, "cancelled_before_submit")
    assert data["error"]["job_created"] is False
    (record,) = terminal.bench.lifecycle().ledger.all()
    code, text, _ = terminal.call("status", record.run_id)
    assert code == 12
    assert "Workload    cancelled, cancelled_before_submit" in text
    assert "no job was created, but files may have been uploaded" in text


def test_no_network_while_connecting_is_not_submitted(terminal: Terminal) -> None:
    def offline(config: Config) -> Provider:
        raise UNCLEAR

    arguments = [*KEYED, "--json"]
    assert cli.main(arguments, offline) == 6
    error = json.loads(terminal.capsys.readouterr().out)["error"]
    assert (error["code"], error["submitted"]) == ("network_failed_before_submit", False)
    assert terminal.bench.lifecycle().ledger.all() == []


@pytest.mark.parametrize("applied", [False, True])
def test_login_lost_during_the_uploads_never_claims_that_nothing_was_sent(
    terminal: Terminal, applied: bool
) -> None:
    command = ("run", "task.py", "--timeout", "20s", "--idempotency-key", "k")
    terminal.bench.cloud.fail("upload", NO_LOGIN, after=applied)
    code, data = terminal.json(*command)
    assert (code, data["error"]["code"]) == (20, "auth_failed")
    assert "submitted" not in data["error"]
    (record,) = terminal.bench.lifecycle().ledger.all()
    code, text, _ = terminal.call("status", record.run_id)
    assert code == 20
    assert "no job was created, but files may have been uploaded" in text
    terminal.signed_in = False
    code, _, errors = terminal.call(*command)
    assert code == 20
    assert "nothing was submitted" not in errors
    terminal.signed_in = True
    assert terminal.json(*command)[0] == 0
    assert terminal.bench.started() == 1


def test_crash_during_the_uploads_is_remembered(terminal: Terminal) -> None:
    command = ("run", "task.py", "--timeout", "20s", "--idempotency-key", "k")
    real = terminal.bench.cloud.upload

    def crash(name: str, data: bytes) -> None:
        real(name, data)
        raise KeyboardInterrupt

    terminal.bench.cloud.upload = crash  # type: ignore[method-assign]
    assert terminal.call(*command)[0] == 20
    terminal.bench.cloud.upload = real  # type: ignore[method-assign]
    terminal.signed_in = False
    code, data = terminal.json(*command)
    assert (code, data["error"]["code"], data["state"]) == (20, "auth_failed", "prepared")


def test_login_lost_at_the_create_call_is_uncertain_and_never_repeated(terminal: Terminal) -> None:
    command = ("run", "task.py", "--timeout", "20s", "--idempotency-key", "k")
    terminal.bench.cloud.fail("create_job", NO_LOGIN, after=True)
    terminal.bench.cloud.fail("get_job", NO_LOGIN)
    code, data = terminal.json(*command)
    assert (code, data["error"]["code"]) == (20, "auth_failed")
    assert (data["state"], data["compute_state"]) == ("submit_unknown", "unknown")
    terminal.signed_in = False
    code, text, _ = terminal.call(*command)
    assert code == 20
    assert "Compute     UNKNOWN: the submission may have reached the provider" in text
    terminal.signed_in = True
    assert terminal.json(*command)[0] == 0
    assert terminal.bench.cloud.count("create_job") == 1


# --- human output and help ---------------------------------------------------------------


def test_plan_text_shows_estimate_parts_price_age_and_limits(
    terminal: Terminal, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(cli, "packaged_table", lambda: terminal.bench.table)  # dated today
    code, text, _ = terminal.call("plan", "task.py", "--timeout", "1m", "--tasks", "2")
    assert code == 0
    assert "Limits      script 60 s; the provider stops each task at 90 s; 0 retries" in text
    assert "an upper estimate; not a maximum bill" in text
    assert "2 x 220 s: 90 s limit + 10 s shutdown + 120 s start-up allowance" in text
    for part in ("storage", "operations", "download"):
        assert f"            {part}" in text
    assert "0 days old (refused after 30 days)" in text
    assert "Refuses     above $0.50 for this run, or above $2.00 a day" in text
    assert "nothing reserved today" in text
    assert "Policy      up to 4 tasks, 2 vCPU, 8 GiB and 60 min per run" in text
    assert f"the start-up allowance is {STARTUP_NOTE}" in text
    assert "bill" not in text.replace("not a maximum bill", "").replace(STARTUP_NOTE, "")


def test_plan_text_shows_the_tighter_cost_limit(terminal: Terminal) -> None:
    _, text, _ = terminal.call("plan", "task.py", "--max-estimated-cost", "0.25")
    assert "Refuses     above $0.25 for this run" in text


def test_help_explains_the_three_limits(
    terminal: Terminal, capsys: pytest.CaptureFixture[str]
) -> None:
    with pytest.raises(SystemExit) as caught:
        cli.main(["run", "--help"])
    assert caught.value.code == 0
    text = " ".join(capsys.readouterr().out.split())
    assert "the provider stops the whole task 30 s later, even if this computer is off" in text
    assert "A refusal threshold, not a bill cap" in text
    assert "at most 4" in text
    assert "blueboxctl fetch RUN" in text
    with pytest.raises(SystemExit):
        cli.main(["--help"])
    text = capsys.readouterr().out
    assert "not a bill and not a bill cap" in text
    assert "20 uncertain" in text
    assert "30 cleanup incomplete" in text


def test_version_is_printed(capsys: pytest.CaptureFixture[str]) -> None:
    with pytest.raises(SystemExit) as caught:
        cli.main(["--version"])
    assert caught.value.code == 0
    assert capsys.readouterr().out.strip() == cli.__version__


def test_detached_run_says_compute_may_be_active_and_what_to_run(terminal: Terminal) -> None:
    terminal.bench.cloud.mode = "manual"
    code, text, _ = terminal.call("run", "task.py", "--detach")
    assert code == 0
    run_id = text.split()[1]
    assert "Compute     may still be active; the provider stops it at its time limit" in text
    assert f"Next        blueboxctl fetch {run_id} " in text
    assert f"blueboxctl status {run_id}  # check once without waiting" in text
    assert f"blueboxctl cancel {run_id}  # stop it, then collect and clean up" in text
    assert terminal.call("cancel", run_id)[0] == 12


def test_status_of_an_ended_run_says_it_is_not_collected(terminal: Terminal) -> None:
    terminal.bench.cloud.mode = "manual"
    _, data = terminal.json("run", "task.py", "--detach")
    run_id = data["run_id"]
    terminal.bench.cloud.set_execution(job_name(run_id), state="failed")
    code, text, _ = terminal.call("status", run_id)
    assert code == 0
    assert "Compute     ended; the outputs are not collected yet" in text
    assert f"Next        blueboxctl fetch {run_id}  # collect the outputs and clean up" in text
    assert "cancel" not in text
    _, again = terminal.json("status", run_id)
    assert set(again) == REPORT_KEYS
    assert (again["state"], again["compute_state"]) == ("pending", "ended")
    assert (again["workload"]["status"], again["cleanup"]["status"]) == (None, "pending")


def test_finished_run_text_names_cpu_and_never_calls_usage_a_bill(terminal: Terminal) -> None:
    code, text, _ = terminal.call("run", "task.py", "--timeout", "20s", "--tasks", "2")
    assert code == 0
    assert "Compute     ended" in text
    assert "CPU         " in text
    assert "(2 tasks)" in text
    assert "billable task-seconds (minimum 60 per task), from provider times; not a bill" in text
    assert "Billing     not known yet; billing data arrives hours later" in text
    assert "Next" not in text


def test_cpu_models_are_listed_per_task_when_they_differ() -> None:
    tasks = [
        {"index": 0, "environment": {"cpu": "AMD EPYC 7B13"}},
        {"index": 1, "environment": {"cpu": "Intel(R) Xeon(R) CPU @ 2.20GHz"}},
        {"index": 2, "environment": None},
    ]
    assert cli._cpu_models(tasks) == (
        "task 0: AMD EPYC 7B13; task 1: Intel(R) Xeon(R) CPU @ 2.20GHz"
    )
    assert cli._cpu_models(tasks[:1]) == "AMD EPYC 7B13 (1 task)"
    assert cli._cpu_models([{"index": 0, "environment": {"cpu": "\x1b[31mx"}}]) == "x (1 task)"
    assert cli._cpu_models([]) is None
    many = [{"index": i, "environment": {"cpu": "A" if i % 3 else "B"}} for i in range(32)]
    assert cli._cpu_models(many) == "A (21 tasks); B (11 tasks)"


def test_text_shows_waves_and_unknown_overlap(terminal: Terminal) -> None:
    terminal.study()
    names = ("--tasks", "32", "--timeout", "20s", "--detach", "--idempotency-key")
    now = terminal.bench.clock.now()
    waves = [[i, now + 20 + 70 * (i > 19), now + 80 + 70 * (i > 19), 0, 0] for i in range(32)]
    for key, tasks, expected in (
        ("a", waves, [
            "Start-up    20.0 to 90.0 s from creation to task start, observed",
            "Overlap     up to 20 of 32 tasks ran at the same time; starts spread over 70.0 s",
            "Warning     start_spread_above_60_s: the tasks did not start together",
            "Warning     overlap_below_task_count: some tasks started only after others had ended",
        ]),
        ("b", [[0, None, None, 0, 0], *waves[1:]], [
            "Start-up    unknown",
            "Overlap     unknown: times are missing for 1 of 32 tasks; unknown start spread",
            "Warning     concurrency_unknown",
        ]),
    ):  # fmt: skip
        _, data = terminal.json("run", "task.py", *names, key)
        terminal.bench.cloud.set_execution(job_name(data["run_id"]), created=now, tasks=tasks)
        code, text, _ = terminal.call("fetch", data["run_id"])
        assert code == 0, "slow or uneven starts do not change the result"
        for line in expected:
            assert line in text


@pytest.mark.parametrize(
    ("arguments", "hint"),
    [
        (["run", "task.py", "--max-estimated-cost", "0.001"], "shorten --timeout"),
        (["plan", "task.py", "--tasks", "5"], "[policy]"),
    ],
)
def test_refusals_say_why_what_to_change_and_that_nothing_was_created(
    terminal: Terminal, arguments: list[str], hint: str
) -> None:
    code, output, errors = terminal.call(*arguments)
    assert (code, output) == (3, "")
    lines = errors.splitlines()
    assert lines[0].startswith("blueboxctl: ")
    assert hint in lines[1]
    assert lines[2] == "blueboxctl: no cloud job was created"
    assert terminal.bench.cloud.writes == 0


def test_not_found_does_not_claim_anything_about_the_cloud(terminal: Terminal) -> None:
    code, _, errors = terminal.call("status", "r000000000000")
    assert code == 5
    assert "cloud job" not in errors


def test_lost_network_while_watching_explains_recovery(terminal: Terminal) -> None:
    """A sleeping or disconnected laptop: the watch fails, the run stays recoverable."""
    unclear = ProviderAmbiguous("provider_unclear", "ConnectionError")
    terminal.bench.cloud.fail("get_job", *[unclear] * 5)
    code, text, _ = terminal.call("run", "task.py", "--timeout", "20s")
    assert code == 20
    run_id = text.split()[1]
    assert "Problem     provider_unclear: ConnectionError" in text
    assert "If this computer slept or went offline, the cloud run is not affected" in text
    assert f"Next        blueboxctl fetch {run_id}" in text
    assert terminal.call("fetch", run_id)[0] == 0


def test_interrupted_watch_says_compute_may_still_be_active(
    terminal: Terminal, monkeypatch: pytest.MonkeyPatch
) -> None:
    def interrupted(self: object, run_id: str) -> None:
        raise KeyboardInterrupt

    monkeypatch.setattr(cli.Lifecycle, "finish", interrupted)
    code, _, errors = terminal.call("run", "task.py", "--timeout", "20s")
    assert code == 20
    assert "Its compute may still be active" in errors
    assert "resume: blueboxctl fetch r" in errors
    assert "stop:   blueboxctl cancel r" in errors


def test_output_counts_read_naturally(terminal: Terminal) -> None:
    _, text, _ = terminal.call("run", "task.py", "--timeout", "20s")
    assert "Outputs     1 file, hashes match" in text
    terminal.bench.cloud.mode = "manual"
    _, data = terminal.json("run", "task.py", "--detach", "--idempotency-key", "k2")
    (terminal.bench.cloud.root / "jobs" / f"{job_name(data['run_id'])}.json").unlink()
    code, text, _ = terminal.call("fetch", data["run_id"])
    assert code == 20
    assert "Outputs     none collected" in text
    assert "hashes match" not in text
