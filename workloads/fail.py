"""E07 fixture: writes one small file, prints one line, exits with code 7."""

import os
import sys
from pathlib import Path

(Path(os.environ["BLUEBOX_OUTPUT_DIR"]) / "before-failure.txt").write_text("written before exit\n")
print("failing on purpose with exit code 7")
sys.exit(7)
