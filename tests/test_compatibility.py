"""The default is unchanged: a request without the new settings is what v0.2.0 made of it.

Each test runs the real v0.2.0 source, from this clone's tag, in a separate process.
"""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path
from typing import Any

from conftest import RAW_CONFIG
from google.cloud import run_v2

from blueboxctl import __version__
from blueboxctl.config import build_request, parse_config
from blueboxctl.gcp import build_job
from blueboxctl.provider import JobSpec, job_name, labels

RUN = "r" + "a" * 12
FIELDS: dict[str, Any] = {
    "name": job_name(RUN),
    "labels": labels(RUN, "b" * 12, "c" * 64),
    "image": RAW_CONFIG["image"],
    "worker_identity": RAW_CONFIG["worker_identity"],
    "cpu": 1,
    "memory_mib": 2048,
    "tasks": 4,
    "provider_timeout_s": 630,
    "bucket": "example-bucket",
    "prefix": f"runs/{RUN}/",
    "input_volume_mib": 17,
    "work_volume_mib": 66,
}
OLD = """
import json, sys
from pathlib import Path
sys.path.insert(0, sys.argv[1])
import blueboxctl
assert blueboxctl.__version__ == "0.2.0", blueboxctl.__version__
assert blueboxctl.__file__.startswith(sys.argv[1]), "the old code, not this one"
from google.cloud import run_v2
from blueboxctl.config import build_request, parse_config
from blueboxctl.gcp import build_job
from blueboxctl.provider import JobSpec
config = parse_config(json.loads(sys.argv[2]))
request = build_request(
    config, Path(sys.argv[4]), inputs=[], timeout="20s", cpu=1, memory="2Gi", tasks=1, key="k"
)
job = build_job(JobSpec(**json.loads(sys.argv[3])))
wire = run_v2.Job.pb(job).SerializeToString(deterministic=True).hex()
print(json.dumps({"job": wire, "spec_hash": request.spec_hash(config)}))
"""


def test_a_default_job_and_request_are_byte_identical_to_v020(v020: Path, tmp_path: Path) -> None:
    script = tmp_path / "task.py"
    script.write_text("print('hello')\n")
    arguments = [json.dumps(RAW_CONFIG), json.dumps(FIELDS), str(script)]
    done = subprocess.run(
        [sys.executable, "-I", "-c", OLD, str(v020), *arguments],
        capture_output=True,
        text=True,
        timeout=90,
        env={"PATH": "/usr/bin:/bin", "HOME": str(tmp_path)},
    )
    assert done.returncode == 0, done.stderr
    old = json.loads(done.stdout)
    config = parse_config(RAW_CONFIG)
    request = build_request(
        config, script, inputs=[], timeout="20s", cpu=1, memory="2Gi", tasks=1, key="k"
    )
    # The bytes sent to the provider, with map entries (labels) in a fixed order.
    job = run_v2.Job.pb(build_job(JobSpec(**FIELDS)))
    assert job.SerializeToString(deterministic=True).hex() == old["job"]
    assert request.spec_hash(config) == old["spec_hash"]


# --- the JSON a caller of v0.2.0 reads ------------------------------------------------------
#
# The README promises, since v0.2.0: "Fields are added over time, not renamed or removed."
# So a caller of v0.2.0 must find every field it knew, with the same value for the same
# request, and may meet new ones. These tests run both versions side by side and hold the
# new fields to the short list below. Exact key sets elsewhere in the tests pin today's set;
# changing them is a deliberate, documented addition, never a rename or a removal.

CODE = """
import contextlib, io, json, sys
from datetime import UTC, datetime
from pathlib import Path
sys.path.insert(0, sys.argv[1])
import blueboxctl
assert blueboxctl.__file__.startswith(sys.argv[1]), "the code that was asked for"
what, folder = sys.argv[2], Path(sys.argv[3])
if what == "dry-run":
    from blueboxctl.cli import main
    shown = io.StringIO()
    with contextlib.redirect_stdout(shown):
        code = main(["run", "example:split", "--tasks", "3", "--timeout", "1m", "--dry-run",
                     "--json"])
    assert code == 0, shown.getvalue()
    print(shown.getvalue().strip())
else:
    from blueboxctl.config import build_request, parse_config
    from blueboxctl.estimate import packaged_table
    from blueboxctl.ledger import Ledger
    from blueboxctl.lifecycle import Lifecycle, report
    from blueboxctl.simulator.cloud import FakeCloud
    config = parse_config(json.loads(sys.argv[4]))
    table = packaged_table()
    table["as_of"] = datetime.now(UTC).date().isoformat()
    cloud = FakeCloud(folder / "cloud", mode="manual")
    lifecycle = Lifecycle(config, Ledger(folder / "state"), table, cloud)
    request = build_request(config, Path(sys.argv[5]), inputs=[], timeout="20s", cpu=1,
                            memory="2Gi", tasks=1, key="same")
    print(json.dumps(report(lifecycle.submit(request, folder / "out"))))
"""


def shown(code: Path, what: str, folder: Path, *more: str) -> dict[str, Any]:
    folder.mkdir()
    done = subprocess.run(
        [sys.executable, "-I", "-c", CODE, str(code), what, str(folder), *more],
        capture_output=True,
        text=True,
        timeout=90,
        env={"PATH": "/usr/bin:/bin", "HOME": str(folder), "BLUEBOX_STATE": str(folder / "s")},
    )
    assert done.returncode == 0, done.stderr
    value: dict[str, Any] = json.loads(done.stdout)
    return value


def leaves(value: Any, path: tuple[str, ...] = ()) -> dict[tuple[str, ...], Any]:
    """Every field, by its path; a list of objects by its first item."""
    if isinstance(value, dict) and value:
        found: dict[tuple[str, ...], Any] = {}
        for key, item in value.items():
            found |= leaves(item, (*path, key))
        return found
    if isinstance(value, list) and value and isinstance(value[0], dict):
        return leaves(value[0], (*path, "[0]"))
    return {path: value}


def current() -> Path:
    import blueboxctl

    return Path(blueboxctl.__file__).parents[1]


def test_the_dry_run_json_of_v020_is_all_still_there(v020: Path, tmp_path: Path) -> None:
    old = shown(v020, "dry-run", tmp_path / "old")
    new = shown(current(), "dry-run", tmp_path / "new")
    assert set(new) - set(old) == {"access", "labels"}
    old_fields, new_fields = leaves(old), leaves(new)
    assert {path: new_fields.get(path) for path in old_fields} == old_fields


def test_the_run_report_of_v020_is_all_still_there(v020: Path, tmp_path: Path) -> None:
    """The four exact key checks of v0.2.0's own tests saw these additions: `access`, and the
    derived `phase`, `holds_slot`, `holds_slot_until` and `settle_after`."""
    script = tmp_path / "task.py"
    script.write_text("print('hello')\n")
    more = (json.dumps(RAW_CONFIG), str(script))
    old = shown(v020, "report", tmp_path / "old", *more)
    new = shown(current(), "report", tmp_path / "new", *more)
    assert set(new) - set(old) == {
        "access", "phase", "holds_slot", "holds_slot_until", "settle_after",
    }  # fmt: skip
    assert new["access"] == {"network": "none", "secrets": []}
    # A run just submitted: active, holding its place, nothing to settle.
    assert (new["phase"], new["holds_slot"], new["settle_after"]) == ("active", True, None)
    assert new["holds_slot_until"] is None, "a slot state has no release time"
    old_fields, new_fields = leaves(old), leaves(new)
    assert set(old_fields) <= set(new_fields)
    tool = ("versions", "tool")
    assert (old_fields[tool], new_fields[tool]) == ("0.2.0", __version__)
    for path in old_fields:  # all but the clock's own times and the tool's version are the same
        if path[0] != "timings" and path != tool:
            assert new_fields[path] == old_fields[path], path
