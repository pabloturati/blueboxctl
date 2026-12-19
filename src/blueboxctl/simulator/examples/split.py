"""Built-in example: split one sum over all tasks. Every task succeeds."""

import json
import os
from pathlib import Path

index = int(os.environ["BLUEBOX_TASK_INDEX"])
count = int(os.environ["BLUEBOX_TASK_COUNT"])
mine = range(1, 1_000_001)[index::count]  # each task takes every count-th number

result = {"task": index, "of": count, "numbers": len(mine), "sum": sum(mine)}
(Path(os.environ["BLUEBOX_OUTPUT_DIR"]) / "result.json").write_text(json.dumps(result) + "\n")
print(f"task {index} of {count}: sum {result['sum']}")
