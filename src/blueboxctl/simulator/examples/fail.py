"""Built-in example: the last task fails with exit code 3, the others succeed."""

import os
import sys
from pathlib import Path

index = int(os.environ["BLUEBOX_TASK_INDEX"])
count = int(os.environ["BLUEBOX_TASK_COUNT"])
(Path(os.environ["BLUEBOX_OUTPUT_DIR"]) / "note.txt").write_text(f"task {index} was here\n")
if index == count - 1:
    print(f"task {index}: failing on purpose")
    sys.exit(3)
print(f"task {index}: fine")
