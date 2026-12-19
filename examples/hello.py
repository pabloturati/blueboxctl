"""A tiny synthetic demo task. Standard library only.

It reads numbers from an optional input file (numbers.json, a JSON list), adds them up,
and writes one result file per task. Try it:

    blueboxctl plan examples/hello.py --input examples/numbers.json --timeout 1m
"""

import json
import os
import platform
from pathlib import Path

inputs = Path(os.environ["BLUEBOX_INPUT_DIR"])
outputs = Path(os.environ["BLUEBOX_OUTPUT_DIR"])
index = int(os.environ["BLUEBOX_TASK_INDEX"])
count = int(os.environ["BLUEBOX_TASK_COUNT"])

source = inputs / "numbers.json"
numbers = json.loads(source.read_text()) if source.exists() else list(range(10))
mine = numbers[index::count]  # each task takes every count-th number

result = {"task": index, "of": count, "numbers": len(mine), "sum": sum(mine)}
(outputs / "result.json").write_text(json.dumps(result, sort_keys=True) + "\n")
print(f"task {index} of {count} on {platform.machine()}: sum {result['sum']}")
