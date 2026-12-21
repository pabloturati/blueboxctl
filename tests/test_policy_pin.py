"""A ledger pinned to the owner's settings: a changed configuration is refused until re-pinned.

Off unless ``init --pin-policy`` was run. The pin holds [policy], [workload] (network,
secrets and their delivery) and the provider settings (project, region, bucket, identities,
image), so switching ``--config`` or ``BLUEBOX_CONFIG`` to a configuration that opens the
network or lists secrets is refused too. It is checked by this version before it reserves,
and by a SQLite trigger for every new run, so a version without the check fails too: its
reservation is aborted, before anything is uploaded. Each pin is a row of an append-only
record in the ledger.
"""

from __future__ import annotations

import io
import json
import sqlite3
import subprocess
import sys
import tarfile
import time
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest
from conftest import RAW_CONFIG, Bench
from test_cli import Terminal

from blueboxctl import cli
from blueboxctl.config import parse_config, policy_version, settings_parts, settings_version
from blueboxctl.ledger import Ledger, create_ledger

RUN = ("run", "task.py", "--timeout", "1m", "--detach")
PIN = ("init", "--new-ledger", "--pin-policy")
REPOSITORY = Path(__file__).resolve().parents[1]
NETWORK = '\n[workload]\nnetwork = "internet"\n'
SECRETS = '\n[workload.secrets]\napi = "projects/example-project/secrets/api-token/versions/3"\n'


@pytest.fixture
def terminal(
    bench: Bench, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> Terminal:
    monkeypatch.chdir(bench.folder)
    made = Terminal(bench, capsys)
    monkeypatch.setenv("BLUEBOX_CONFIG", str(made.config))
    return made


def loosen(terminal: Terminal) -> None:
    terminal.config.write_text(terminal.config.read_text() + "\n[policy]\nmax_active_runs = 3\n")


def variant(terminal: Terminal, name: str, text: str = "", **changes: str) -> Path:
    """Another configuration file next to the pinned one."""
    raw = RAW_CONFIG | changes
    path = terminal.bench.folder / f"{name}.toml"
    path.write_text("\n".join(f"{k} = {json.dumps(v)}" for k, v in raw.items()) + "\n" + text)
    return path


def refused(terminal: Terminal, *arguments: str) -> tuple[int, str]:
    code, data = terminal.json(*arguments)
    return code, data.get("error", {}).get("code", "")


def reserve(ledger: Ledger, run_id: str, version: str | None, **more: Any) -> None:
    data = {"settings_version": version, "ledger_id": ledger.install_id} | more
    ledger.reserve(run_id, "h" * 64, Decimal("0.01"), 0, data, max_active=9, max_day=Decimal(9))


def pin(ledger: Ledger, version: str, *, change: bool = False) -> bool:
    return ledger.pin_settings(version, {}, change=change, now=0, tool_version="test", reason=None)


def test_without_a_pin_a_changed_policy_is_used_as_before(terminal: Terminal) -> None:
    assert terminal.call(*RUN, "--idempotency-key", "a")[0] == 0
    loosen(terminal)
    assert terminal.call(*RUN, "--idempotency-key", "b")[0] == 0


def test_a_pinned_ledger_refuses_a_changed_policy(terminal: Terminal) -> None:
    code, made = terminal.json(*PIN)
    assert code == 0
    assert made["pinned_settings"] == settings_version(terminal.bench.config)
    assert made["pin_changed"] is True
    assert made["last_pin"]["parts"]["policy"] == policy_version(terminal.bench.config.policy)
    assert terminal.call(*RUN, "--idempotency-key", "a")[0] == 0
    loosen(terminal)
    for arguments in (RUN, ("plan", "task.py")):
        assert refused(terminal, *arguments) == (3, "policy_changed")
    code, _, errors = terminal.call(*RUN)
    assert "init --pin-policy --accept-policy-change" in errors
    assert terminal.connected == 1, "only the first run"


@pytest.mark.parametrize(
    ("name", "text", "changes", "arguments", "expected"),
    [
        ("net", NETWORK, {}, (), "workload_changed"),
        ("sec", SECRETS, {}, ("--secret", "api"), "workload_changed"),
        ("sec", SECRETS, {}, (), "workload_changed"),  # listing them is enough
        ("loose", "\n[policy]\nmax_active_runs = 3\n", {}, (), "policy_changed"),
        ("image", "", {"image": RAW_CONFIG["image"].replace("a" * 64, "b" * 64)}, (), ""),
        ("project", "", {"project": "another-project"}, (), ""),
        ("both", NETWORK + "\n[policy]\nmax_active_runs = 3\n", {}, (), "workload_changed"),
    ],
)
@pytest.mark.parametrize("how", ["option", "environment"])
def test_switching_the_configuration_on_a_pinned_ledger_is_refused(
    terminal: Terminal,
    monkeypatch: pytest.MonkeyPatch,
    name: str,
    text: str,
    changes: dict[str, str],
    arguments: tuple[str, ...],
    expected: str,
    how: str,
) -> None:
    """The reviewer's case: `plan --config net.toml` was accepted with the network open."""
    assert terminal.json(*PIN)[0] == 0
    other = variant(terminal, name, text, **changes)
    if how == "option":
        terminal.config = other
    else:
        monkeypatch.setenv("BLUEBOX_CONFIG", str(other))
        terminal.config = other  # Terminal always names it; the variable points there too
    for command in (("plan", "task.py", *arguments), (*RUN, *arguments)):
        code, found = refused(terminal, *command)
        assert (code, found) == (3, expected or "settings_changed"), command
    assert terminal.connected == 0, "refused before any client"


def test_the_message_names_what_changed(terminal: Terminal) -> None:
    terminal.call(*PIN)
    terminal.config = variant(terminal, "net", NETWORK + "\n[policy]\nmax_active_runs = 3\n")
    message = terminal.json("plan", "task.py")[1]["error"]["message"]
    assert "[workload] and [policy] changed" in message


def test_repinning_needs_a_deliberate_step_and_is_recorded(terminal: Terminal) -> None:
    first = terminal.json(*PIN)[1]
    assert terminal.json("init", "--pin-policy")[1]["pin_changed"] is False
    terminal.config = variant(terminal, "net", NETWORK)
    assert refused(terminal, "init", "--pin-policy") == (3, "workload_changed")
    code, data = terminal.json(
        "init", "--pin-policy", "--accept-policy-change", "--reason", "network for a test"
    )
    assert (code, data["pin_changed"], data["pins"]) == (0, True, 2)
    assert data["last_pin"]["previous"] == first["pinned_settings"]
    assert data["last_pin"]["reason"] == "network for a test"
    assert data["last_pin"]["tool_version"] == "0.2.0"
    assert data["last_pin"]["at"].endswith("Z")
    assert terminal.call(*RUN)[0] == 0
    budget = terminal.json("budget")[1]
    assert (budget["ledger"]["pins"], budget["settings_match_pin"]) == (2, True)


def test_the_record_of_pins_is_append_only(tmp_path: Path) -> None:
    ledger = Ledger(tmp_path)
    pin(ledger, "a" * 64)
    pin(ledger, "b" * 64, change=True)
    for statement in ("UPDATE pins SET version = 'x'", "DELETE FROM pins"):
        with pytest.raises(sqlite3.IntegrityError, match="append-only"):
            ledger.db.execute(statement)
    rows = ledger.db.execute("SELECT version, previous FROM pins ORDER BY seq").fetchall()
    assert rows == [("a" * 64, None), ("b" * 64, "a" * 64)]


@pytest.mark.parametrize(
    "arguments",
    [
        ("init", "--accept-policy-change"),
        ("init", "--reason", "x"),
        ("init", "--pin-policy", "--reason", ""),
        ("init", "--pin-policy", "--reason", "a\nb"),
        ("init", "--pin-policy", "--reason", "x" * 201),
    ],
)
def test_pin_options_are_checked(terminal: Terminal, arguments: tuple[str, ...]) -> None:
    assert refused(terminal, *arguments) == (2, "usage")


def test_pinning_needs_the_real_configuration(
    terminal: Terminal, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("BLUEBOX_CONFIG")
    monkeypatch.setenv("HOME", str(terminal.bench.folder / "empty-home"))
    code = cli.main(["init", "--pin-policy", "--json"], terminal.factory, terminal.bench.clock)
    output = terminal.capsys.readouterr().out
    assert (code, json.loads(output)["error"]["code"]) == (2, "config_not_found")


def test_a_version_without_the_check_is_stopped_by_the_ledger(
    monkeypatch: pytest.MonkeyPatch, bench: Bench
) -> None:
    ledger = Ledger(bench.folder / "pinned")
    pinned = settings_version(bench.config)
    pin(ledger, pinned)
    monkeypatch.setattr(Ledger, "check_settings", lambda self, *args: None)
    reserve(ledger, "same", pinned)
    with pytest.raises(sqlite3.IntegrityError, match="pinned to other settings"):
        reserve(ledger, "other", "0" * 64)
    with pytest.raises(sqlite3.IntegrityError):
        reserve(ledger, "missing", None)
    assert [record.run_id for record in ledger.all()] == ["same"]


def test_budget_shows_the_pin_and_writes_nothing(terminal: Terminal) -> None:
    terminal.call(*PIN, "--reason", "first")
    ledger = terminal.bench.folder / "state" / "ledger.db"
    before = ledger.read_bytes()
    code, data = terminal.json("budget")
    assert code == 0
    assert data["ledger"]["pinned_settings"] == data["settings_version"]
    assert data["settings_match_pin"] is True
    assert data["ledger"]["last_pin"]["reason"] == "first"
    assert data["ledger"]["last_pin"]["parts"] == settings_parts(terminal.bench.config)
    assert ledger.read_bytes() == before
    terminal.config = variant(terminal, "net", NETWORK)
    code, data = terminal.json("budget")
    assert (code, data["settings_match_pin"]) == (0, False)
    assert "DIFFER: runs are refused" in terminal.call("budget")[1]


# --- many processes at once -----------------------------------------------------------------

RACER = """
import sys, time
from decimal import Decimal
from pathlib import Path
from blueboxctl.errors import PolicyRefused
from blueboxctl.ledger import Ledger
folder, name, start, version, older = sys.argv[1:]
ledger = Ledger(Path(folder), create=False)
if older == "1":  # a version without the check, that writes neither field
    ledger.check_settings = lambda *args: None
data = {} if older == "1" else {"settings_version": version, "ledger_id": ledger.install_id}
time.sleep(max(0, float(start) - time.time()))
try:
    ledger.reserve(name, "h", Decimal("0.10"), 1.8e9, data, max_active=3, max_day=Decimal(9))
    print("won")
except PolicyRefused as error:
    print(error.code)
except Exception as error:
    print(type(error).__name__)
"""


def test_24_processes_racing_on_a_pinned_bound_ledger(tmp_path: Path) -> None:
    """Exactly the 3 slots are taken, every one under the pinned settings."""
    ledger = create_ledger(tmp_path, "live", bound=True, tool_version="test", now=0)
    pinned = settings_version(parse_config(RAW_CONFIG))
    pin(ledger, pinned)
    ledger.db.close()
    start = str(time.time() + 2)
    kinds = [(pinned, "0"), ("f" * 64, "0"), (pinned, "1")]
    racers = [
        subprocess.Popen(
            [sys.executable, "-c", RACER, str(tmp_path), f"r{i}", start, *kinds[i % 3]],
            stdout=subprocess.PIPE,
            text=True,
        )
        for i in range(24)
    ]
    results = [racer.communicate(timeout=90)[0].strip() for racer in racers]
    assert results.count("won") == 3
    winners = [i for i, result in enumerate(results) if result == "won"]
    assert all(i % 3 == 0 for i in winners), "only racers with the pinned settings"
    for i, result in enumerate(results):
        if i % 3 == 1:
            assert result == "settings_changed"
        if i % 3 == 2:  # the ledger itself refuses an older version, or the slots are gone
            assert result in ("IntegrityError", "too_many_active")
    records = Ledger(tmp_path, create=False).all()
    assert len(records) == 3
    assert {record.data["settings_version"] for record in records} == {pinned}


# --- the real v0.2.0 ------------------------------------------------------------------------

OLD = """
import json, sqlite3, sys
from datetime import UTC, datetime
from pathlib import Path
sys.path.insert(0, sys.argv[1])
import blueboxctl
assert blueboxctl.__version__ == "0.2.0", blueboxctl.__version__
assert blueboxctl.__file__.startswith(sys.argv[1]), "the old code, not this one"
from blueboxctl.config import build_request, parse_config
from blueboxctl.estimate import packaged_table
from blueboxctl.ledger import Ledger
from blueboxctl.lifecycle import Lifecycle
from blueboxctl.simulator.cloud import FakeCloud
config = parse_config(json.loads(sys.argv[3]))
table = packaged_table()
table["as_of"] = datetime.now(UTC).date().isoformat()
cloud = FakeCloud(Path(sys.argv[4]), mode="manual")
lifecycle = Lifecycle(config, Ledger(Path(sys.argv[2])), table, cloud)
request = build_request(
    config, Path(sys.argv[5]), inputs=[], timeout="20s", cpu=1, memory="2Gi", tasks=1, key="old"
)
try:
    lifecycle.submit(request, Path(sys.argv[6]))
    print("submitted")
except sqlite3.IntegrityError as error:
    print("refused:", error)
print("uploads:", cloud.writes)
"""


@pytest.fixture(scope="module")
def v020(tmp_path_factory: pytest.TempPathFactory) -> Path:
    """The real v0.2.0 source, from this clone's tag. Skipped where the tag is absent."""
    try:
        archive = subprocess.run(
            ["git", "-C", str(REPOSITORY), "archive", "v0.2.0", "src/blueboxctl"],
            capture_output=True,
            check=True,
            timeout=60,
        ).stdout
    except (OSError, subprocess.SubprocessError):
        pytest.skip("the v0.2.0 tag is not in this clone (a shallow checkout)")
    folder = tmp_path_factory.mktemp("v020")
    with tarfile.open(fileobj=io.BytesIO(archive)) as bundle:
        bundle.extractall(folder, filter="data")
    return folder / "src"


def old_run(v020: Path, bench: Bench, state: Path, name: str) -> str:
    done = subprocess.run(
        [
            sys.executable,
            "-I",
            "-c",
            OLD,
            str(v020),
            str(state),
            json.dumps(RAW_CONFIG),
            str(bench.folder / f"cloud-{name}"),
            str(bench.script),
            str(bench.folder / f"out-{name}"),
        ],
        capture_output=True,
        text=True,
        timeout=90,
        env={"PATH": "/usr/bin:/bin", "HOME": str(bench.folder)},
    )
    assert done.returncode == 0, done.stderr
    return done.stdout


def test_the_real_v020_works_on_an_unpinned_ledger(v020: Path, bench: Bench) -> None:
    assert old_run(v020, bench, bench.folder / "plain", "a").splitlines()[0] == "submitted"


def test_the_real_v020_cannot_add_a_run_to_a_pinned_ledger(v020: Path, bench: Bench) -> None:
    """With the very same configuration: it does not say which settings it ran under."""
    state = bench.folder / "pinned"
    ledger = Ledger(state)
    pin(ledger, settings_version(bench.config))
    ledger.db.close()
    output = old_run(v020, bench, state, "b").splitlines()
    assert output == ["refused: blueboxctl: this ledger is pinned to other settings", "uploads: 0"]
    assert Ledger(state).all() == []


def test_the_real_v020_cannot_add_a_run_to_a_bound_ledger(v020: Path, bench: Bench) -> None:
    state = bench.folder / "bound"
    create_ledger(state, "live", bound=True, tool_version="test", now=0).db.close()
    output = old_run(v020, bench, state, "c").splitlines()
    assert output == [
        "refused: blueboxctl: this ledger belongs to one configuration",
        "uploads: 0",
    ]


def test_the_time_of_a_pin_is_recorded(tmp_path: Path) -> None:
    ledger = Ledger(tmp_path)
    now = datetime(2026, 12, 20, tzinfo=UTC).timestamp()
    ledger.pin_settings(
        "a" * 64, {"policy": "p"}, change=False, now=now, tool_version="t", reason="r"
    )
    pinned = ledger.pin
    assert pinned is not None
    assert (pinned.unix, pinned.parts, pinned.tool_version, pinned.reason) == (
        now,
        {"policy": "p"},
        "t",
        "r",
    )
