"""--dry-run and --simulate: separate from the cloud, from real records and from credentials.

The commands run as real processes, the way a new user would start them. A hook in the
command's process ends it if it opens a connection, imports a Google library or touches a
planted credential file.
"""

from __future__ import annotations

import fcntl
import json
import os
import signal
import stat
import subprocess
import sys
import time
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from conftest import RAW_CONFIG, Bench

from blueboxctl import cli
from blueboxctl.config import Config
from blueboxctl.errors import InvalidInput
from blueboxctl.ledger import Ledger
from blueboxctl.provider import JobSpec, Provider, execution_name, job_name
from blueboxctl.simulator import cloud as cloud_module
from blueboxctl.simulator.cloud import FakeCloud, box_of, remove_boxes
from blueboxctl.simulator.sandbox import kill_seen, process_tree, started

SENTINEL = "SENTINEL-not-a-real-secret"
GUARD = """
import os, sys
def hook(event, args):
    if event in ("socket.connect", "socket.getaddrinfo", "socket.sendto"):
        os._exit(97)
    if event == "import" and args[0].split(".")[0] in ("google", "grpc", "requests", "urllib3"):
        os._exit(98)
    if event == "import" and args[0] == "blueboxctl.gcp":
        os._exit(98)
    if event == "open" and "planted" in str(args[0]):
        os._exit(99)
sys.addaudithook(hook)
from blueboxctl.cli import main
sys.exit(main(sys.argv[1:]))
"""


class User:
    """A computer with nothing set up: an empty home folder and almost no environment."""

    def __init__(self, folder: Path) -> None:
        self.home = folder / "home"
        self.work = folder / "work"
        self.home.mkdir()
        self.work.mkdir()
        self.env = {"PATH": os.environ["PATH"], "HOME": str(self.home)}
        self.state = self.home / ".local/state/blueboxctl"

    def start(self, *arguments: str) -> subprocess.Popen[str]:
        return subprocess.Popen(
            [sys.executable, "-I", "-c", GUARD, *arguments],
            cwd=self.work,
            env=self.env,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )

    def text(self, *arguments: str) -> tuple[int, str, str]:
        process = self.start(*arguments)
        output, errors = process.communicate(timeout=90)
        assert process.returncode not in (97, 98, 99), "reached for the cloud or a credential"
        return process.returncode, output, errors

    def json(self, *arguments: str) -> tuple[int, dict[str, Any]]:
        code, output, errors = self.text(*arguments, "--json")
        assert output.count("\n") == 1, errors
        return code, json.loads(output)

    def simulate(self, name: str, *arguments: str) -> tuple[int, dict[str, Any]]:
        return self.json("run", f"example:{name}", "--simulate", *arguments)

    def left_in_the_cloud(self) -> list[Path]:
        cloud = self.state / "simulated/cloud"
        kept = [p for name in ("jobs", "objects") for p in (cloud / name).rglob("*")]
        return [p for p in kept if p.is_file()] + list(cloud.glob("executions/*.box-*"))


@pytest.fixture
def user(tmp_path: Path) -> User:
    return User(tmp_path)


def plant_a_real_setup(user: User) -> dict[Path, bytes]:
    """A real configuration, a real ledger and credentials, all of them made up."""
    adc = user.home / ".config/gcloud/application_default_credentials.json"
    planted = user.home / "planted-key.json"
    adc.parent.mkdir(parents=True)
    for path in (adc, planted):
        path.write_text(json.dumps({"type": "authorized_user", "refresh_token": SENTINEL}))
    config = user.home / ".config/blueboxctl/config.toml"
    config.parent.mkdir(parents=True)
    config.write_text("\n".join(f"{k} = {json.dumps(v)}" for k, v in RAW_CONFIG.items()))
    Ledger(user.state).db.close()
    user.env |= {
        "GOOGLE_APPLICATION_CREDENTIALS": str(planted),
        "GOOGLE_CLOUD_PROJECT": "real-project",
        "SOME_TOKEN": SENTINEL,
    }
    return {path: path.read_bytes() for path in (adc, planted, config, user.state / "ledger.db")}


# --- dry run ------------------------------------------------------------------------------


def test_dry_run_is_plan_and_needs_no_setup(user: User) -> None:
    command = ("example:split", "--tasks", "3", "--timeout", "1m")
    code, plan = user.json("run", *command, "--dry-run")
    assert (code, plan["mode"], plan["tasks"]) == (0, "dry_run", 3)
    assert plan["warnings"] == ["example_configuration"]
    assert plan == user.json("plan", *command)[1]
    code, text, _ = user.text("run", *command, "--dry-run")
    assert text.startswith("DRY RUN ")
    assert "Nothing was sent to the cloud." in text
    assert "made-up names" in text


def test_dry_run_starts_nothing_and_reserves_nothing(user: User) -> None:
    (user.work / "task.py").write_text("open('ran', 'w')")
    code, _ = user.json("run", "task.py", "--dry-run", "--detach", "--out", "result")
    assert code == 0
    assert [p.name for p in user.work.iterdir()] == ["task.py"]
    assert Ledger(user.state).all() == []
    assert not (user.state / "simulated").exists()


def test_dry_run_uses_the_real_configuration_if_there_is_one(user: User) -> None:
    plant_a_real_setup(user)
    code, plan = user.json("run", "example:split", "--dry-run")
    assert (code, plan["project"]) == (0, RAW_CONFIG["project"])
    assert "example_configuration" not in plan["warnings"]


def test_a_configuration_that_was_named_must_exist(user: User) -> None:
    code, data = user.json("run", "example:split", "--dry-run", "--config", "absent.toml")
    assert (code, data["error"]["code"]) == (2, "config_not_found")
    user.env["BLUEBOX_CONFIG"] = "absent.toml"
    code, data = user.json("plan", "example:split")
    assert (code, data["error"]["code"]) == (2, "config_not_found")


# --- simulation ---------------------------------------------------------------------------


def test_simulated_success_goes_through_the_whole_run(user: User) -> None:
    code, data = user.simulate("split", "--tasks", "3", "--timeout", "1m", "--out", "result")
    assert (code, data["mode"], data["state"]) == (0, "simulated", "closed")
    assert data["run_id"].startswith("sim")
    assert data["workload"]["status"] == "succeeded"
    assert data["outputs"]["verified"]
    assert data["cleanup"]["status"] == "verified"
    assert data["billed_cost_usd"] is None
    assert "nothing is billed" in data["billed_cost_reason"]
    parts = [json.loads(p.read_text()) for p in sorted(user.work.glob("result/task-*/*.json"))]
    assert sum(part["sum"] for part in parts) == sum(range(1, 1_000_001))
    assert user.left_in_the_cloud() == []
    assert user.json("reconcile", "--simulate")[1]["leftovers"] == []


def test_simulated_text_is_marked(user: User) -> None:
    code, text, errors = user.text("run", "example:split", "--simulate", "--timeout", "1m")
    assert code == 0
    assert text.startswith("SIMULATED ")
    assert "Billing     none" in text
    for label in ("Start-up", "Usage"):
        assert next(x for x in text.splitlines() if x.startswith(label)).endswith("(simulated)")
    assert "SIMULATED run sim" in errors
    assert "LIVE" not in text + errors


def test_simulated_failure(user: User) -> None:
    code, data = user.simulate("fail", "--tasks", "2", "--timeout", "1m")
    assert (code, data["workload"]["status"]) == (10, "failed")
    assert [t["exit_code"] for t in data["workload"]["tasks"]] == [0, 3]
    assert data["cleanup"]["status"] == "verified"
    assert user.left_in_the_cloud() == []


def test_simulated_timeout(user: User) -> None:
    code, data = user.simulate("slow", "--timeout", "2s")
    assert (code, data["workload"]["status"]) == (11, "timed_out")
    assert user.left_in_the_cloud() == []


def test_simulated_cancel_status_and_logs(user: User) -> None:
    code, text, _ = user.text("run", "example:slow", "--simulate", "--detach", "--timeout", "1m")
    assert code == 0
    run_id = user.json("list", "--simulate", "--active")[1]["runs"][0]["run_id"]
    assert f"blueboxctl cancel {run_id} --simulate" in text
    for _ in range(100):
        code, data = user.json("status", run_id, "--simulate")
        assert code == 0
        if user.json("logs", run_id, "--simulate")[1].get("lines"):
            break
        time.sleep(0.1)
    assert data["next_command"] == f"blueboxctl fetch {run_id} --simulate"
    code, data = user.json("cancel", run_id, "--simulate")
    assert (code, data["workload"]["status"]) == (12, "cancelled")
    assert data["cleanup"]["status"] == "verified"
    assert user.left_in_the_cloud() == []


def test_simulated_cost_refusal_creates_nothing(user: User) -> None:
    code, data = user.simulate("split", "--max-estimated-cost", "0.001")
    assert (code, data["error"]["code"]) == (3, "estimate_above_limit")
    assert data["mode"] == "simulated"
    assert user.json("list", "--simulate")[1]["runs"] == []


def test_simulation_has_its_own_daily_budget(user: User) -> None:
    assert user.simulate("split", "--timeout", "1m")[0] == 0
    _, plan = user.json("plan", "example:split")
    assert plan["reserved_today_usd"] == "0"


def test_the_same_key_gives_the_same_simulated_run(user: User) -> None:
    first = user.simulate("split", "--idempotency-key", "a", "--timeout", "1m", "--out", "x")[1]
    again = user.simulate("split", "--idempotency-key", "a", "--timeout", "1m", "--out", "x")[1]
    assert again["run_id"] == first["run_id"]
    assert len(user.json("list", "--simulate")[1]["runs"]) == 1


def test_simulation_ignores_real_settings_records_and_credentials(user: User) -> None:
    before = plant_a_real_setup(user)
    user.env["BLUEBOX_OFFLINE"] = ""
    script = "import json,os,pathlib\nout=pathlib.Path(os.environ['BLUEBOX_OUTPUT_DIR'])\n"
    (user.work / "task.py").write_text(
        script + "(out/'env.json').write_text(json.dumps(dict(os.environ)))"
    )
    code, text, errors = user.text(
        "run", "task.py", "--simulate", "--trust-script", "--timeout", "1m", "--out", "result"
    )
    assert code == 0, errors
    assert "NO isolation" in errors
    assert RAW_CONFIG["project"] not in text + errors
    seen = json.loads((user.work / "result/task-0/env.json").read_text())
    allowed = {"PATH", "HOME", "TMPDIR", "LANG", "PYTHONDONTWRITEBYTECODE", "LC_CTYPE"}
    assert {name for name in seen if not name.startswith(("BLUEBOX_", "__CF"))} <= allowed
    assert seen["HOME"] != str(user.home)
    assert {path: path.read_bytes() for path in before} == before
    assert user.json("list")[1]["runs"] == [], "nothing in the real ledger"
    for path in (p for p in (user.state / "simulated").rglob("*") if p.is_file()):
        assert SENTINEL.encode() not in path.read_bytes()


def test_simulated_state_is_private_and_repeatable(user: User) -> None:
    for _ in range(2):
        assert user.simulate("split", "--timeout", "1m")[0] == 0
    for folder in (user.state, user.state / "simulated"):
        assert folder.stat().st_mode & 0o077 == 0
    assert user.left_in_the_cloud() == []


def test_a_named_configuration_only_gives_the_limits(user: User) -> None:
    lines = [f"{k} = {json.dumps(v)}" for k, v in RAW_CONFIG.items()]
    (user.work / "c.toml").write_text("\n".join(lines) + "\n[policy]\nmax_tasks = 2\n")
    code, data = user.simulate("split", "--tasks", "3", "--config", "c.toml")
    assert (code, data["error"]["code"]) == (3, "above_policy")


# --- the modes never mix ------------------------------------------------------------------


@pytest.mark.parametrize(
    ("arguments", "name"),
    [
        (("run", "example:split", "--dry-run", "--simulate"), "usage"),
        (("run", "example:split", "--trust-script"), "usage"),
        (("run", "example:split", "--dry-run", "--trust-script"), "usage"),
        (("run", "example:split"), "example_is_offline"),
        (("run", "example:nope", "--simulate"), "unknown_example"),
        (("run", "task.py", "--simulate"), "script_not_trusted"),
        (("plan", "example:split", "--simulate"), "usage"),
        (("setup", "--print", "--simulate"), "usage"),
        (("status", "sim000000000000"), "simulated_run"),
        (("logs", "sim000000000000"), "simulated_run"),
        (("fetch", "sim000000000000"), "simulated_run"),
        (("cancel", "sim000000000000"), "simulated_run"),
        (("reconcile", "sim000000000000"), "simulated_run"),
        (("reconcile", "sim000000000000", "--delete-unlisted"), "simulated_run"),
        (("cancel", "r000000000000", "--simulate"), "real_run"),
        (("reconcile", "r000000000000", "--delete-unlisted", "--simulate"), "real_run"),
    ],
)
def test_contradictions_are_refused(
    bench: Bench,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
    arguments: tuple[str, ...],
    name: str,
) -> None:
    def live(config: Config) -> Provider:
        raise AssertionError("the live provider was asked for")

    monkeypatch.chdir(bench.folder)
    code = cli.main([*arguments, "--json"], live)
    data = json.loads(capsys.readouterr().out)
    assert (code, data["error"]["code"]) == (2, name)
    assert data["mode"] == ("simulated" if "--simulate" in arguments else data["mode"])
    assert not (bench.folder / "state").exists(), "refused before any record is made"


def test_a_broken_simulator_never_falls_back_to_the_cloud(
    bench: Bench, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    def broken(folder: Path) -> Provider:
        raise OSError("no space")

    live: list[Config] = []
    monkeypatch.chdir(bench.folder)
    monkeypatch.setattr(cli.simulator, "connect", broken)
    code = cli.main(
        ["run", "example:split", "--simulate", "--json"],
        lambda config: live.append(config),  # type: ignore[arg-type, return-value]
    )
    assert code == 1
    assert json.loads(capsys.readouterr().out)["error"]["code"] == "internal_error"
    assert live == []


def test_the_real_client_refuses_a_simulated_configuration() -> None:
    with pytest.raises(InvalidInput, match="never uses a cloud client"):
        cli.google(cli.simulator.CONFIG)


def test_offline_modes_still_work_when_the_prices_are_old(
    bench: Bench, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    """The example names cannot be billed. A real configuration still refuses old prices."""
    monkeypatch.setattr(cli, "packaged_table", lambda: bench.table | {"as_of": "2020-01-01"})
    monkeypatch.setenv("HOME", str(bench.folder))
    assert cli.main(["plan", "example:split"]) == 0
    assert "a real run refuses old prices" in capsys.readouterr().out


def test_the_ledger_of_one_mode_refuses_the_other(user: User) -> None:
    plant_a_real_setup(user)
    (user.state / "simulated").symlink_to(user.state)
    code, data = user.simulate("split")
    assert (code, data["error"]["code"]) == (2, "wrong_state_folder")


# --- what a script or a crash can leave behind ----------------------------------------------


def trusted(user: User, script: str, *arguments: str) -> tuple[int, dict[str, Any]]:
    (user.work / "task.py").write_text(script)
    return user.json("run", "task.py", "--simulate", "--trust-script", *arguments)


@pytest.mark.parametrize("folder", ["state", "caf\u00e9"])
def test_a_killed_simulator_is_settled_by_the_next_command(user: User, folder: str) -> None:
    user.state = user.home / folder
    user.env["BLUEBOX_STATE"] = str(user.state)
    code, data = user.simulate("slow", "--detach", "--timeout", "1m")
    run_id = data["run_id"]
    for _ in range(100):
        if user.json("logs", run_id, "--simulate")[1].get("lines"):
            break
        time.sleep(0.1)
    mark = str(user.state / "simulated")
    # Its command line holds the run's own path, but it is not part of the run.
    runner = user.state / f"simulated/cloud/objects/runs/{run_id}/in/runner.py"
    reader = subprocess.Popen(["tail", "-f", str(runner)], stdout=subprocess.DEVNULL)
    own = process_tree(naming=f'"execution": {json.dumps(mark)[:-1]}')
    players = [pid for pid in own if "simulator.cloud" in command_of(pid)]
    assert len(own) >= 4, "the player, and its container, sandbox and script"
    assert len(players) == 1
    os.kill(players[0], signal.SIGKILL)
    code, data = user.json("fetch", run_id, "--simulate")
    assert (code, data["state"]) == (10, "closed")
    assert data["cleanup"]["status"] == "verified"
    assert user.left_in_the_cloud() == []
    assert reader.poll() is None, "only the run's own processes are ended"
    reader.kill()
    reader.wait()
    assert [pid for pid in own if command_of(pid)] == []


def command_of(pid: int) -> str:
    # Without -ww, ps on Linux may cut the line at 80 characters.
    command = ["ps", "-ww", "-o", "command=", "-p", str(pid)]
    return subprocess.run(command, capture_output=True, text=True).stdout


@pytest.mark.parametrize(("ending", "code"), [("", 0), ("time.sleep(60)", 11)])
def test_a_background_process_does_not_outlive_the_run(user: User, ending: str, code: int) -> None:
    beat = user.work / "beat"
    loop = f"import time\nwhile 1:\n open({str(beat)!r}, 'a').write('x')\n time.sleep(0.1)"
    script = (
        "import subprocess,sys,time\n"
        f"subprocess.Popen([sys.executable, '-c', {loop!r}], start_new_session=True)\n"
        f"time.sleep(3)\n{ending}"
    )
    assert trusted(user, script, "--timeout", "5s")[0] == code
    size = beat.stat().st_size
    time.sleep(1)
    assert beat.stat().st_size == size


def test_only_the_same_process_is_killed_not_a_reused_number() -> None:
    other = subprocess.Popen(["sleep", "30"], start_new_session=True)
    try:
        kill_seen({str(other.pid): "Thu Jan  1 00:00:00 1970"})
        time.sleep(0.2)
        assert other.poll() is None
        kill_seen({str(other.pid): started()[other.pid]})
        assert other.wait(5) == -signal.SIGKILL
    finally:
        other.kill()


def test_cleanup_stays_inside_the_private_folder(tmp_path: Path) -> None:
    outside = tmp_path / "outside"
    (outside / "inner").mkdir(parents=True)
    (outside / "inner").chmod(0o500)
    record = tmp_path / "runs" / "job-x1.json"
    closed = Path(box_of(record, 0)) / "a/b"
    closed.mkdir(parents=True)
    (closed / "link").symlink_to(outside)
    closed.chmod(0)
    closed.parent.chmod(0)
    Path(box_of(record, 1)).symlink_to(outside)
    assert remove_boxes(record)
    assert list(record.parent.iterdir()) == []
    assert (outside / "inner").stat().st_mode & 0o777 == 0o500


def test_a_command_that_dies_while_starting_leaves_nothing_stuck(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The records exist, the lock was released, and no player was ever started."""

    def killed(*args: object, **kwargs: object) -> None:
        raise KeyboardInterrupt

    cloud = FakeCloud(tmp_path, mode="spawn", tidy=True)
    name = job_name("sim1")
    spec = JobSpec(name, {}, "", "", 1, 512, 1, 60, "", "runs/sim1/", 1, 1)
    monkeypatch.setattr("blueboxctl.simulator.cloud.subprocess.Popen", killed)
    with pytest.raises(KeyboardInterrupt):
        cloud.create_job(spec)
    monkeypatch.undo()
    seen = cloud.get_execution(name, execution_name("sim1"))
    assert seen is not None
    assert seen.state == "failed"


def test_a_relative_state_folder_works(user: User) -> None:
    user.env["BLUEBOX_STATE"] = "st"
    assert user.simulate("split", "--timeout", "1m")[0] == 0


def test_an_older_ledger_gets_the_mode_of_its_runs(user: User) -> None:
    plant_a_real_setup(user)
    ledger = Ledger(user.state)
    ledger.db.execute("DELETE FROM meta WHERE name = 'mode'")
    ledger.db.execute("INSERT INTO runs VALUES ('r1', 'x', 'closed', 0, '2026-01-01', 0, '{}')")
    ledger.db.close()
    (user.state / "simulated").symlink_to(user.state)
    assert user.json("list", "--simulate")[1]["error"]["code"] == "wrong_state_folder"
    assert user.json("list")[0] == 0


def test_an_output_folder_that_cannot_be_made_is_refused_first(user: User) -> None:
    (user.work / "file").touch()
    code, data = user.simulate("split", "--out", "file/result")
    assert (code, data["error"]["code"]) == (2, "output_not_writable")
    assert user.json("list", "--simulate")[1]["runs"] == []


def test_no_record_of_a_run_is_visible_before_its_lock_is_held(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    class Stop(Exception):
        pass

    def stopped(*args: object, **kwargs: object) -> None:
        raise Stop

    saved: list[str] = []
    real = cloud_module.save

    def checked(path: Path, value: dict[str, Any]) -> None:
        lock = next((tmp_path / "executions").glob("*.lock"))
        with lock.open() as other, pytest.raises(BlockingIOError):
            fcntl.flock(other, fcntl.LOCK_EX | fcntl.LOCK_NB)
        saved.append(path.parent.name)
        real(path, value)

    monkeypatch.setattr(cloud_module, "save", checked)
    monkeypatch.setattr(cloud_module.subprocess, "Popen", stopped)
    spec = JobSpec(job_name("sim1"), {}, "", "", 1, 512, 1, 60, "", "runs/sim1/", 1, 1)
    with pytest.raises(Stop):
        FakeCloud(tmp_path, mode="spawn").create_job(spec)
    assert saved == ["executions", "jobs"], "a job alone could never be settled"


@pytest.mark.skipif(not hasattr(os, "chflags"), reason="needs a file that resists deletion")
def test_a_folder_that_cannot_be_deleted_is_reported(tmp_path: Path) -> None:
    record = tmp_path / "job-x1.json"
    box = Path(box_of(record, 0))
    box.mkdir()
    os.chflags(box, stat.UF_IMMUTABLE)
    try:
        assert not remove_boxes(record)
    finally:
        os.chflags(box, 0)
    assert remove_boxes(record)


def test_a_jump_of_the_clock_is_not_a_timeout(
    bench: Bench, monkeypatch: pytest.MonkeyPatch
) -> None:
    """As after a sleep of the computer: an hour passes on the wall, not in the run."""
    looks: list[float] = []

    def wall() -> float:
        looks.append(time.time())
        return looks[-1] + (3600 if len(looks) > 1 else 0)

    clock = SimpleNamespace(time=wall, monotonic=time.monotonic, sleep=time.sleep)
    monkeypatch.setattr(cloud_module, "time", clock)
    run_id = bench.lifecycle().submit(bench.request(), bench.out()).run_id
    seen = bench.cloud.get_execution(job_name(run_id), execution_name(run_id))
    assert seen is not None
    assert seen.state == "succeeded"
