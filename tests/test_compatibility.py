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
