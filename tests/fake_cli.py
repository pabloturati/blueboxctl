"""The real command line against the folder-based fake. For tests and demonstrations.

Usage: BLUEBOX_FAKE=folder python tests/fake_cli.py run task.py
"""

import os
import sys
from pathlib import Path

from blueboxctl.cli import main
from blueboxctl.simulator.cloud import FakeCloud

if __name__ == "__main__":
    root = Path(os.environ["BLUEBOX_FAKE"])
    print("blueboxctl: FAKE CLOUD, local processes only", file=sys.stderr)
    sys.exit(main(factory=lambda config: FakeCloud(root, mode="spawn")))
