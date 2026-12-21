"""Plays one task's container: the uploaded runner, with the provider's paths replaced.

Usage: python -m blueboxctl.simulator.container RUNNER INPUT_DIR OUTPUT_DIR
(the variable FAKE_BOX names a private folder)

The shipped runner has no setting for these paths, so no option can weaken it. Only this
program changes them. It does not isolate anything: see sandbox.py.
"""

import importlib.util
import os
import sys
import threading
from pathlib import Path
from typing import Any


def load(path: Path) -> Any:
    """The uploaded file itself, not the installed module. A module, whose names can be set."""
    spec = importlib.util.spec_from_file_location("uploaded_runner", path)
    assert spec is not None
    assert spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


if __name__ == "__main__":
    from .sandbox import kill_tree  # it imports this file, so not at the top

    # Ends the processes if whatever started this was killed and cannot.
    limit = threading.Timer(float(os.environ.get("FAKE_LIFE_S", "180")), kill_tree, [os.getpid()])
    limit.daemon = True
    limit.start()
    runner = load(Path(sys.argv[1]))
    box = Path(os.environ["FAKE_BOX"])
    for name in (runner.INPUT_VOLUME, runner.WORK_VOLUME):
        (box / name).mkdir(parents=True)
    runner.HOST_INPUT = str(box / runner.INPUT_VOLUME)
    runner.HOST_WORK = str(box / runner.WORK_VOLUME)
    runner.SECRETS_HOST = str(box / "secrets")  # the provider mounts them there
    runner.LAUNCHER = [sys.executable, "-I", "-m", "blueboxctl.simulator.sandbox"]
    # The 5-second limit is for the provider's launcher. This one is a new Python process
    # that lists every process on the machine, and with many tasks at once on a busy machine
    # that alone can take longer. The faults below still test the limit, with 1 second.
    runner.DELETE_LIMIT_S = 30.0
    if os.environ.get("FAKE_SANDBOX_FAULT") == "no_launcher":
        runner.LAUNCHER = ["/nonexistent/sandbox"]
    if os.environ.get("FAKE_SANDBOX_FAULT") in ("run_hangs", "delete_hangs"):
        runner.LAUNCH_LIMIT_S = runner.DELETE_LIMIT_S = 1.0
    sys.exit(runner.main(sys.argv[2:]))
