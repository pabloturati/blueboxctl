"""Built-in example: works for two minutes. Cancel it, or give it a short --timeout."""

import time

for second in range(120):
    print(f"still working after {second} s", flush=True)
    time.sleep(1)
