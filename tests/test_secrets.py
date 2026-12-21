"""Secrets for the script: named in the configuration, chosen per request, never a value.

A made-up value stands in for a real one. The simulated cloud keeps it in a folder that
stands for Secret Manager; nothing here reads a real secret. The tests follow the value
and check that it reaches the script and nothing else this tool writes or prints.
"""

from __future__ import annotations

import hashlib
import json
import os
import signal
import stat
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
from test_offline_modes import User
from test_runner import Box

from blueboxctl import cli, runner
from blueboxctl.config import MAX_SECRET_BYTES, parse_config
from blueboxctl.errors import InvalidInput, PolicyRefused, ProviderError
from blueboxctl.gcp import build_job, check_job
from blueboxctl.lifecycle import exit_code, report
from blueboxctl.owner_setup import setup_text

SENTINEL = "SENTINEL-value-that-must-not-leak-4b7f"
REFERENCE = "projects/example-project/secrets/api-token/versions/3"
SECRETS = RAW_CONFIG | {
    "workload": {
        "secrets": {
            "api": REFERENCE,
            "other": "projects/example-project/secrets/other-token/versions/1",
        }
    }
}
# Reads the secret, and leaves only its hash, modes and owners where outputs go.
READER = """
import hashlib, json, os, pathlib, stat
folder = pathlib.Path(os.environ["BLUEBOX_SECRETS_DIR"])
path = folder / "api"
value = path.read_bytes()
out = pathlib.Path(os.environ["BLUEBOX_OUTPUT_DIR"])
handoff = out.parent / "handoff"
(out / "seen.json").write_text(json.dumps({
    "sha256": hashlib.sha256(value).hexdigest(),
    "mode": oct(stat.S_IMODE(path.stat().st_mode)),
    "names": sorted(p.name for p in folder.iterdir()),
    "folder": str(folder),
    "folder_mode": oct(stat.S_IMODE(folder.stat().st_mode)),
    "mine": path.stat().st_uid == os.getuid() and folder.stat().st_uid == os.getuid(),
    "handoff": sorted(p.name for p in handoff.iterdir()) if handoff.exists() else None,
}))
print("read", len(value), "bytes")
"""
DEFAULT_ACCESS = {"network": "none", "secrets": ["api"], "secret_delivery": "script-user"}
SHARED = SECRETS | {"workload": SECRETS["workload"] | {"secret_delivery": "any-sandbox-user"}}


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
def keeper(bench: Bench) -> Bench:
    """A configuration that lists two secrets, and a stand-in store that holds one."""
    bench.config = parse_config(SECRETS)
    bench.cloud.put_secret("api-token", "3", SENTINEL.encode())
    bench.script.write_text(READER)
    return bench


def sha(text: str) -> str:
    return hashlib.sha256(text.encode()).hexdigest()


def config_text(raw: dict[str, Any]) -> str:
    lines = [f"{key} = {json.dumps(value)}" for key, value in raw.items() if key != "workload"]
    if "secret_delivery" in raw["workload"]:
        lines += ["[workload]", f'secret_delivery = "{raw["workload"]["secret_delivery"]}"']
    lines.append("[workload.secrets]")
    lines += [f"{key} = {json.dumps(value)}" for key, value in raw["workload"]["secrets"].items()]
    return "\n".join(lines) + "\n"


def files_holding(root: Path, text: str, skip: Path | None = None) -> list[Path]:
    found = []
    for path in root.rglob("*"):
        if skip is not None and path.is_relative_to(skip):
            continue
        if path.is_file() and not path.is_symlink():
            path.chmod(stat.S_IMODE(path.stat().st_mode) | 0o400)
            if text.encode() in path.read_bytes():
                found.append(path)
    return found


# --- the configuration ----------------------------------------------------------------------


def test_secrets_are_listed_by_reference_and_pinned() -> None:
    config = parse_config(SECRETS)
    (api, other) = config.workload.secrets
    assert (api.name, api.secret, api.version, api.reference) == (
        "api",
        "api-token",
        "3",
        REFERENCE,
    )
    assert other.name == "other"
    assert parse_config(RAW_CONFIG).workload.secrets == ()


@pytest.mark.parametrize(
    "secrets",
    [
        {"api": "projects/example-project/secrets/api-token/versions/latest"},
        {"api": "projects/another-project/secrets/api-token/versions/3"},
        {"api": "projects/example-project/secrets/api-token"},
        {"api": "projects/example-project/secrets/a b/versions/3"},
        {"api": 3},
        {"Api": REFERENCE},
        {"api_token": REFERENCE},
        {"a" * 41: REFERENCE},
        {f"s{index}": REFERENCE for index in range(9)},
        "api",
    ],
)
def test_a_wrong_secret_list_is_refused(secrets: Any) -> None:
    with pytest.raises(InvalidInput):
        parse_config(RAW_CONFIG | {"workload": {"secrets": secrets}})


def test_a_value_written_by_mistake_is_never_repeated() -> None:
    for secrets in ({"api": SENTINEL}, {"api": f"projects/x/secrets/{SENTINEL}/versions/1"}):
        with pytest.raises(InvalidInput) as caught:
            parse_config(RAW_CONFIG | {"workload": {"secrets": secrets}})
        assert SENTINEL not in caught.value.message


# --- the request ------------------------------------------------------------------------------


def test_a_request_names_only_listed_secrets(keeper: Bench) -> None:
    request = keeper.request(secrets=["other", "api"])
    assert [item.name for item in request.secrets] == ["api", "other"]
    assert keeper.request(secrets=["api", "other"]).spec_hash(keeper.config) == request.spec_hash(
        keeper.config
    )
    with pytest.raises(PolicyRefused) as caught:
        keeper.request(secrets=[SENTINEL])
    assert caught.value.code == "secret_not_allowed"
    assert SENTINEL not in caught.value.message
    with pytest.raises(InvalidInput):
        keeper.request(secrets=["api", "api"])


def test_without_a_list_every_secret_is_refused(bench: Bench) -> None:
    with pytest.raises(PolicyRefused):
        bench.request(secrets=["api"])
    assert bench.request().secrets == ()


def test_the_hash_covers_the_secret_and_its_version(keeper: Bench) -> None:
    base = keeper.request().spec_hash(keeper.config)
    first = keeper.request(secrets=["api"]).spec_hash(keeper.config)
    keeper.config = parse_config(
        SECRETS | {"workload": {"secrets": {"api": REFERENCE.replace("/3", "/4")}}}
    )
    assert len({base, first, keeper.request(secrets=["api"]).spec_hash(keeper.config)}) == 3


def test_room_is_kept_for_the_values(keeper: Bench) -> None:
    plain, both = keeper.request(), keeper.request(secrets=["api", "other"])
    size = len(both.script.data) + 2 * MAX_SECRET_BYTES
    assert both.input_volume_mib == -(-size // (1024 * 1024)) + 16 >= plain.input_volume_mib


def test_plan_names_the_secrets_and_what_is_not_capped(keeper: Bench) -> None:
    plan = keeper.lifecycle().plan(keeper.request(secrets=["api"]))
    assert plan["access"] == {
        "network": "none",
        "secrets": ["api"],
        "secret_delivery": "script-user",
    }
    assert "workload_secrets" in plan["warnings"]
    assert plan["estimate"]["not_bounded"][-1].startswith("Secret Manager")
    assert keeper.cloud.writes == 0
    assert REFERENCE not in json.dumps(plan), "names only"


# --- the job ----------------------------------------------------------------------------------


def test_the_job_mounts_each_secret_for_the_runner_by_reference() -> None:
    spec = replace(SPEC, secrets=(("api", "api-token", "3"),))
    job = build_job(spec)
    check_job(job, spec)
    body = json.loads(run_v2.Job.to_json(job))
    task = body["template"]["template"]
    volumes = {item["name"]: item for item in task["volumes"]}
    assert volumes["secret-api"]["secret"].pop("defaultMode") == 0  # the JSON form shows it
    assert volumes["secret-api"]["secret"] == {
        "secret": "api-token",
        "items": [{"path": "value", "version": "3", "mode": 0o400}],
    }
    mounts = {item["name"]: item["mountPath"] for item in task["containers"][0]["volumeMounts"]}
    assert mounts["secret-api"] == "/bluebox/secrets/api"
    (template,) = task["sandboxes"]["templates"]
    assert not template["volumeMounts"], "never mounted in the sandbox by the job"
    assert not template["env"]
    assert not task["containers"][0]["env"]


def test_a_secret_the_configuration_does_not_list_is_never_sent() -> None:
    jobs = MagicMock()
    listed = provider(jobs=jobs)
    listed.config = parse_config(SECRETS)
    for secrets in ((("api", "api-token", "4"),), (("api", "other-token", "1"),)):
        with pytest.raises(ProviderError) as caught:
            listed.create_job(replace(SPEC, secrets=secrets))
        assert caught.value.code == "unsafe_job"
    assert jobs.mock_calls == []
    listed.create_job(replace(SPEC, secrets=(("api", "api-token", "3"),)))
    assert len(jobs.mock_calls) == 1


@pytest.mark.parametrize(
    "secrets",
    [
        (("api", "api-token", "3"), ("api", "api-token", "3")),
        (("API", "api-token", "3"),),
        (("api", "api token", "3"),),
        (("api", "api-token", "latest"),),
        (("api", "api-token", "\u0663"),),  # a digit, but not one of 0-9
        (("api", "api-token", "0"),),
    ],
)
def test_an_odd_secret_mount_is_never_sent(secrets: Any) -> None:
    spec = replace(SPEC, secrets=secrets)
    with pytest.raises(ProviderError):
        check_job(build_job(spec), spec)


def runner_arguments_of(spec: Any) -> list[str]:
    body = json.loads(run_v2.Job.to_json(build_job(spec)))
    args: list[str] = body["template"]["template"]["containers"][0]["args"]
    return args


def test_the_default_delivery_adds_nothing_to_the_job() -> None:
    spec = replace(SPEC, secrets=(("api", "api-token", "3"),))
    assert "--secret-delivery" not in runner_arguments_of(spec)
    assert runner_arguments_of(SPEC) == runner_arguments_of(
        replace(SPEC, secret_delivery="script-user")
    )


def test_the_shared_delivery_is_named_on_the_job() -> None:
    spec = replace(SPEC, secrets=(("api", "api-token", "3"),), secret_delivery="any-sandbox-user")
    job = build_job(spec)
    check_job(job, spec)
    assert runner_arguments_of(spec)[-2:] == ["--secret-delivery", "any-sandbox-user"]
    with pytest.raises(ProviderError):  # the job and the specification disagree
        check_job(job, replace(spec, secret_delivery="script-user"))


@pytest.mark.parametrize(
    "spec",
    [
        replace(SPEC, secret_delivery="any-sandbox-user"),  # nothing to deliver
        replace(SPEC, secrets=(("api", "api-token", "3"),), secret_delivery="everyone"),
    ],
)
def test_an_odd_delivery_is_never_sent(spec: Any) -> None:
    with pytest.raises(ProviderError):
        check_job(build_job(spec), spec)


def test_the_provider_sends_only_the_configured_delivery() -> None:
    jobs = MagicMock()
    listed = provider(jobs=jobs)
    listed.config = parse_config(SECRETS)
    shared = replace(SPEC, secrets=(("api", "api-token", "3"),), secret_delivery="any-sandbox-user")
    with pytest.raises(ProviderError) as caught:
        listed.create_job(shared)
    assert caught.value.code == "unsafe_job"
    assert jobs.mock_calls == []


@pytest.mark.parametrize("value", ["everyone", "", 3, "SCRIPT-USER"])
def test_an_unknown_delivery_is_refused(value: Any) -> None:
    raw = SECRETS | {"workload": SECRETS["workload"] | {"secret_delivery": value}}
    with pytest.raises(InvalidInput):
        parse_config(raw)


def test_the_delivery_changes_the_hash_only_when_it_is_not_the_default(keeper: Bench) -> None:
    def hashed(*secrets: str) -> str:
        return keeper.request(secrets=list(secrets)).spec_hash(keeper.config)

    default, without = hashed("api"), hashed()
    keeper.config = parse_config(SHARED)
    assert hashed("api") != default
    assert hashed() == without, "no secrets, nothing delivered"


def test_the_shared_delivery_is_warned_and_shown(terminal: Terminal) -> None:
    terminal.config.write_text(config_text(SHARED))
    terminal.bench.cloud.put_secret("api-token", "3", SENTINEL.encode())
    terminal.bench.script.write_text(READER)
    code, output, errors = terminal.call("plan", "task.py", "--secret", "api")
    assert code == 0
    assert "readable by any user in the sandbox" in output
    assert "lets EVERY user in the sandbox read the secrets" in " ".join((output + errors).split())
    code, data = terminal.json("plan", "task.py", "--secret", "api")
    assert data["access"]["secret_delivery"] == "any-sandbox-user"
    assert "workload_secrets_any_sandbox_user" in data["warnings"]
    run = ("run", "task.py", "--secret", "api", "--timeout", "20s", "--idempotency-key", "s")
    code, data = terminal.json(*run)
    assert code == 0, data
    (task,) = data["workload"]["tasks"]
    assert task["secret_delivery"]["files"]["api"]["mode"] == "0444"
    assert SENTINEL not in json.dumps(data)
    # Without secrets the setting is moot: nothing to deliver, nothing warned.
    code, data = terminal.json("plan", "task.py")
    assert "secret_delivery" not in data["access"]
    assert "workload_secrets_any_sandbox_user" not in data["warnings"]


# --- the runner -------------------------------------------------------------------------------


def mount(box: Box, values: dict[str, bytes]) -> None:
    """What the provider mounts for the runner in the next container."""
    for name, value in values.items():
        folder = box.root / f"box-{box.starts + 1}" / "secrets" / name
        folder.mkdir(parents=True)
        (folder / "value").write_bytes(value)


def test_by_default_only_the_script_user_can_read_the_secret(box: Box) -> None:
    """A private folder (0700) and file (0400) of the script's own user, and no shared copy."""
    mount(box, {"api": SENTINEL.encode()})
    result = box.run(READER, secrets=["api"])
    assert result["status"] == "succeeded", result
    seen = json.loads((box.output / "task-0/files/seen.json").read_text())
    assert seen == {
        "sha256": sha(SENTINEL),
        "mode": "0o400",
        "names": ["api"],
        "folder": seen["folder"],
        "folder_mode": "0o700",
        "mine": True,
        "handoff": [],  # removed before the script started
    }
    assert Path(seen["folder"]).name.startswith(runner.PRIVATE_PREFIX)
    assert Path(seen["folder"]).parent == box.root / "box-1" / "tmp"  # the sandbox's /tmp
    staged = box.root / "box-1" / f"{runner.INPUT_VOLUME}.host"
    assert not (staged / runner.SECRETS).exists(), "never in the shared input volume"
    assert not (box.root / "box-1" / runner.WORK_VOLUME / runner.HANDOFF).exists()
    assert SENTINEL.encode() not in box.log
    assert files_holding(box.output, SENTINEL) == []


def test_the_run_records_who_could_read_the_secret_never_the_value(box: Box) -> None:
    mount(box, {"api": SENTINEL.encode()})
    record = box.run(READER, secrets=["api"])["secret_delivery"]
    assert record == {
        "delivery": "script-user",
        "uid": os.getuid(),
        "gid": os.getgid(),
        "euid": os.geteuid(),
        "egid": os.getegid(),
        "folder": {"mode": "0700", "uid": os.geteuid(), "gid": record["folder"]["gid"]},
        "files": {
            "api": {"mode": "0400", "uid": os.geteuid(), "gid": record["files"]["api"]["gid"]}
        },
        "handoff_removed": True,
        "handoff_left_after_run": 0,
        "private_removed": True,  # after the script
        "processes": record["processes"],
        "process_uids": record["process_uids"],
    }
    assert SENTINEL not in json.dumps(record)


def test_the_shared_mode_is_opt_in_and_recorded(box: Box) -> None:
    """For a first live check with a made-up value: every user in the sandbox can read it."""
    mount(box, {"api": SENTINEL.encode()})
    box.arguments = ["--secret-delivery", "any-sandbox-user"]
    result = box.run(READER, secrets=["api"], secret_delivery="any-sandbox-user")
    assert result["status"] == "succeeded", result
    seen = json.loads((box.output / "task-0/files/seen.json").read_text())
    assert (seen["mode"], seen["folder_mode"], seen["handoff"]) == ("0o444", "0o555", None)
    assert seen["folder"].endswith("/secrets")
    record = result["secret_delivery"]
    assert record["delivery"] == "any-sandbox-user"
    assert record["files"]["api"]["mode"] == "0444"
    assert "handoff_left_after_run" not in record
    assert SENTINEL not in json.dumps(result)


@pytest.mark.parametrize(
    ("job", "spec"),
    [("any-sandbox-user", None), (None, "any-sandbox-user"), (None, "script-user ")],
)
def test_the_job_and_the_specification_must_agree_on_the_delivery(
    box: Box, job: str | None, spec: str | None
) -> None:
    """The bucket's copy alone cannot open the secrets to every user, nor the job's alone."""
    mount(box, {"api": SENTINEL.encode()})
    box.arguments = ["--secret-delivery", job] if job else []
    result = box.run(READER, secrets=["api"], **({"secret_delivery": spec} if spec else {}))
    assert (result["status"], result["reason"]) == (
        "refused",
        "the secret delivery of the job and the specification differ",
    )
    assert b"read" not in box.log


@pytest.mark.parametrize(
    "extra",
    [
        ["--secret-delivery"],
        ["--secret-delivery", "everyone"],
        ["--secret-delivery", "script-user", "--secret-delivery", "script-user"],
        ["--network", "internet", "--network", "internet"],
    ],
)
def test_odd_delivery_arguments_run_nothing(tmp_path: Path, extra: list[str]) -> None:
    assert runner.main([str(tmp_path / "in"), str(tmp_path / "out"), *extra]) == 1
    assert not (tmp_path / "out").exists()


def test_a_shared_copy_that_cannot_be_removed_stops_the_script(box: Box) -> None:
    mount(box, {"api": SENTINEL.encode()})
    result = box.run(READER, {"FAKE_SANDBOX_FAULT": "handoff_stuck"}, secrets=["api"])
    assert (result["status"], result["reason"]) == (
        "sandbox_failed",
        "the secrets could not be moved to the script user's own folder",
    )
    assert b"read" not in box.log
    assert result["secret_delivery"]["handoff_left_after_run"] == 1
    assert SENTINEL not in json.dumps(result)
    assert private_copies(box) == [], "the copy it had made is removed again"
    assert not handoff(box).exists(), "the runner removes the hand-off folder anyway"


def private_copies(box: Box) -> list[Path]:
    """The script user's private folders left in the sandbox's /tmp (the simulator keeps it)."""
    scratch = box.root / f"box-{box.starts}" / "tmp"
    return sorted(scratch.glob(f"{runner.PRIVATE_PREFIX}*"))


def handoff(box: Box) -> Path:
    return box.root / f"box-{box.starts}" / runner.WORK_VOLUME / runner.HANDOFF


def test_the_private_copy_is_removed_after_the_script(box: Box) -> None:
    """The modes keep other users out while the script runs; afterwards nothing is kept."""
    mount(box, {"api": SENTINEL.encode()})
    result = box.run(READER, secrets=["api"])
    assert result["status"] == "succeeded", result
    assert result["secret_delivery"]["private_removed"] is True
    assert private_copies(box) == []
    assert not handoff(box).exists()


def test_the_private_copy_is_removed_after_a_timeout(box: Box) -> None:
    mount(box, {"api": SENTINEL.encode()})
    result = box.run(READER + "\nimport time\ntime.sleep(60)", secrets=["api"], timeout_s=1)
    assert result["status"] == "timed_out", result
    assert result["secret_delivery"]["private_removed"] is True
    assert private_copies(box) == []


@pytest.mark.parametrize(
    ("fault", "reason"),
    [
        # A second name would keep the value readable to any user after the move.
        ("handoff_linked", "the secrets could not be moved to the script user's own folder"),
        # A link in place of the copy is not followed.
        ("handoff_symlink", "the secret files cannot be read in the sandbox"),
    ],
)
def test_an_odd_hand_off_copy_stops_the_script(box: Box, fault: str, reason: str) -> None:
    mount(box, {"api": SENTINEL.encode()})
    result = box.run(READER, {"FAKE_SANDBOX_FAULT": fault}, secrets=["api"])
    assert (result["status"], result["reason"]) == ("sandbox_failed", reason)
    assert b"read" not in box.log, "the script never started"
    assert result["files"] == [], "nothing was collected"
    assert private_copies(box) == []
    assert not handoff(box).exists()
    assert SENTINEL not in json.dumps(result)


def test_the_hand_off_copy_is_removed_when_the_sandbox_never_starts(box: Box) -> None:
    mount(box, {"api": SENTINEL.encode()})
    result = box.run(READER, {"FAKE_SANDBOX_FAULT": "run_fails"}, secrets=["api"])
    assert (result["status"], result["reason"]) == ("sandbox_failed", "the sandbox did not start")
    assert result["secret_delivery"] == {"delivery": "script-user", "handoff_left_after_run": 1}
    assert not handoff(box).exists()


def test_a_refusal_half_way_through_staging_leaves_no_hand_off_copy(box: Box) -> None:
    mount(box, {"api": SENTINEL.encode()})
    (box.root / "box-1" / "secrets" / "other").mkdir()  # mounted, but the read fails
    result = box.run(READER, secrets=["api", "other"])
    assert (result["status"], result["reason"]) == (
        "refused",
        "secret other cannot be read (FileNotFoundError)",
    )
    assert result["secret_delivery"]["handoff_left_after_run"] == 1  # api was already copied
    assert not handoff(box).exists()


def test_a_stop_request_still_removes_the_hand_off_folder(box: Box) -> None:
    """Cancelling deletes the sandbox, and with it its /tmp; the runner removes the rest."""
    mount(box, {"api": SENTINEL.encode()})
    box.prepare(READER + "\nimport time\nprint('up', flush=True)\ntime.sleep(60)", secrets=["api"])
    process = box.start()
    assert process.stdout is not None
    lines = [process.stdout.readline() for _ in range(2)]  # "read N bytes", then "up"
    assert lines[-1] == b"up\n", lines
    process.send_signal(signal.SIGTERM)
    process.communicate(timeout=10)
    result = box.result()
    assert result["status"] == "stopped"
    assert result["secret_delivery"]["handoff_left_after_run"] == 0
    assert not handoff(box).exists()
    assert SENTINEL not in json.dumps(result)


def test_the_folder_is_named_only_when_secrets_were_given(box: Box) -> None:
    script = "import os\nprint('BLUEBOX_SECRETS_DIR' in os.environ)"
    box.run(script)
    assert box.log.splitlines()[0] == b"False"


@pytest.mark.parametrize(
    ("mounted", "named"),
    [({"api": b"x"}, []), ({}, ["api"]), ({"api": b"x", "other": b"y"}, ["api"])],
)
def test_the_job_and_the_specification_must_name_the_same_secrets(
    box: Box, mounted: dict[str, bytes], named: list[str]
) -> None:
    mount(box, mounted)
    result = box.run(READER, **({"secrets": named} if named else {}))
    assert (result["status"], result["reason"]) == (
        "refused",
        "the secrets of the job and the specification differ",
    )
    assert b"read" not in box.log


def test_a_failed_read_stops_the_run_and_names_no_value(box: Box) -> None:
    folder = box.root / "box-1" / "secrets" / "api"
    folder.mkdir(parents=True)  # mounted, but the read fails
    result = box.run(READER, secrets=["api"])
    assert (result["status"], result["reason"]) == (
        "refused",
        "secret api cannot be read (FileNotFoundError)",
    )


def test_a_value_above_the_limit_is_refused(box: Box) -> None:
    mount(box, {"api": b"x" * (runner.MAX_SECRET_BYTES + 1)})
    result = box.run(READER, secrets=["api"])
    assert result["status"] == "refused"
    assert "above" in result["reason"]


def test_a_secret_the_sandbox_cannot_read_stops_the_script(box: Box) -> None:
    mount(box, {"api": SENTINEL.encode()})
    result = box.run(READER, {"FAKE_SANDBOX_FAULT": "secret_unreadable"}, secrets=["api"])
    assert (result["status"], result["reason"]) == (
        "sandbox_failed",
        "the secret files cannot be read in the sandbox",
    )
    assert b"read" not in box.log


def test_the_secrets_folder_is_checked_as_hidden(box: Box) -> None:
    mount(box, {"api": SENTINEL.encode()})
    box.run(READER, secrets=["api"])
    staged = box.root / "box-1" / f"{runner.INPUT_VOLUME}.host"  # the simulator's own copy
    task = json.loads((staged / "task.json").read_text())
    assert task["hidden"][-1] == str(box.root / "box-1" / "secrets")  # SECRETS_HOST here
    assert task["secrets"] == ["api"]


# --- the whole tool ---------------------------------------------------------------------------


def test_the_value_reaches_the_script_and_nothing_this_tool_keeps(keeper: Bench) -> None:
    keeper.cloud.tidy = True  # the tasks' memory is gone after the run, as in the cloud
    lifecycle = keeper.lifecycle()
    record = lifecycle.finish(
        lifecycle.submit(keeper.request(secrets=["api"]), keeper.out()).run_id
    )
    assert (exit_code(record), record.data["workload"]["status"]) == (0, "succeeded")
    seen = json.loads((keeper.out() / "task-0/seen.json").read_text())
    assert (seen["sha256"], seen["mode"], seen["names"]) == (sha(SENTINEL), "0o400", ["api"])
    assert record.data["access"] == DEFAULT_ACCESS
    assert report(record)["access"] == DEFAULT_ACCESS
    (task,) = report(record)["workload"]["tasks"]
    assert task["secret_delivery"]["files"]["api"]["mode"] == "0400"
    assert task["secret_delivery"]["handoff_removed"] is True
    assert "probes" not in task, "only with the network on"
    # The ledger, the bucket, the logs, the outputs: anything but the stand-in store.
    store = keeper.cloud.root / "secret-manager"
    assert files_holding(keeper.folder, SENTINEL, skip=store) == []
    assert SENTINEL not in json.dumps(report(record))
    assert REFERENCE not in json.dumps(report(record))


def test_a_missing_value_fails_the_run_without_the_script(keeper: Bench) -> None:
    lifecycle = keeper.lifecycle()
    request = keeper.request(secrets=["other"])  # listed, but the store does not hold it
    record = lifecycle.finish(lifecycle.submit(request, keeper.out()).run_id)
    assert record.data["workload"]["category"] == "refused"
    assert exit_code(record) == 10


def test_the_command_line_never_prints_the_value(terminal: Terminal) -> None:
    terminal.config.write_text(config_text(SECRETS))
    terminal.bench.cloud.put_secret("api-token", "3", SENTINEL.encode())
    terminal.bench.script.write_text(READER)
    run = ("run", "task.py", "--secret", "api", "--timeout", "20s", "--idempotency-key", "k")
    calls = [
        terminal.call(*arguments)
        for arguments in (
            ("plan", "task.py", "--secret", "api"),
            ("plan", "task.py", "--secret", "api", "--json"),
            run,
            (*run, "--json"),
            ("list", "--json"),
            ("plan", "task.py", "--secret", SENTINEL),
            ("plan", "task.py", "--secret", SENTINEL, "--json"),
        )
    ]
    assert [code for code, _, _ in calls] == [0, 0, 0, 0, 0, 3, 3]
    for _, output, errors in calls:
        assert SENTINEL not in output + errors
    for _, output, errors in calls[5:]:
        assert "secret_not_allowed" in output + errors
    assert "Access      network: none; secrets: api (from" in calls[2][1]
    assert "can read the requested secrets" in calls[2][2]
    data = json.loads(calls[3][1])
    assert data["access"] == {
        "network": "none",
        "secrets": ["api"],
        "secret_delivery": "script-user",
    }
    code, output, errors = terminal.call("logs", data["run_id"])
    assert (code, SENTINEL in output + errors) == (0, False)
    assert f"read {len(SENTINEL)} bytes" in output


def test_there_is_no_way_to_give_a_value(keeper: Bench, capsys: pytest.CaptureFixture[str]) -> None:
    parser = cli.build_parser()
    for words in (["--secret-value", "x"], ["--env", "A=b"], ["--secrets", "api"]):
        with pytest.raises(InvalidInput):
            parser.parse_args(["plan", "task.py", *words])
    with pytest.raises(PolicyRefused):
        keeper.request(secrets=["api=" + SENTINEL])
    with pytest.raises(SystemExit):
        cli.main(["run", "--help"])
    assert "A value is never accepted here" in " ".join(capsys.readouterr().out.split())


def test_setup_prints_one_binding_per_listed_secret_for_the_worker_only() -> None:
    default = setup_text(parse_config(RAW_CONFIG))
    text = setup_text(parse_config(SECRETS))
    assert text.startswith(default)
    added = text.removeprefix(default)
    commands = [line for line in added.splitlines() if line.startswith("gcloud")]
    assert commands == [
        'gcloud services enable secretmanager.googleapis.com --project="$PROJECT"',
        'gcloud secrets add-iam-policy-binding api-token --project="$PROJECT" \\',
        'gcloud secrets add-iam-policy-binding other-token --project="$PROJECT" \\',
    ]
    assert added.count('--member="serviceAccount:$WORKER"') == 2
    assert added.count("roles/secretmanager.secretAccessor") == 2
    assert "projects add-iam-policy-binding" not in added, "never on the whole project"
    assert "SUBMITTER" not in added.replace("the submitter too", "")


def test_the_simulator_gives_a_made_up_value(user: User) -> None:
    config = user.work / "c.toml"
    config.write_text(config_text(SECRETS))
    script = user.work / "task.py"
    script.write_text(READER)
    code, data = user.json(
        "run", "task.py", "--simulate", "--trust-script", "--secret", "api", "--config", "c.toml",
        "--timeout", "1m",
    )  # fmt: skip
    assert code == 0, data
    assert data["access"] == {
        "network": "none",
        "secrets": ["api"],
        "secret_delivery": "script-user",
    }
    seen = json.loads(next(user.work.rglob("seen.json")).read_text())
    assert seen["sha256"] == sha("made-up value of api\n")
    assert user.left_in_the_cloud() == []


@pytest.fixture
def user(tmp_path: Path) -> User:
    return User(tmp_path)
