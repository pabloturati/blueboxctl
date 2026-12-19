"""E13 fixture: ignores the stop signal, stays idle, and ends by itself.

It sleeps instead of computing, makes no network calls, writes no files, and prints
one short line every 5 seconds. The heartbeats show when the provider really ended
the container. If the provider never does, the script still exits after 300 seconds.
"""

import signal
import time

LIFETIME_S = 300
HEARTBEAT_S = 5

signal.signal(signal.SIGTERM, signal.SIG_IGN)
began = time.monotonic()
while (elapsed := time.monotonic() - began) < LIFETIME_S:
    print(f"heartbeat {elapsed:.0f} s at unix {time.time():.0f}", flush=True)
    time.sleep(HEARTBEAT_S)
print("self-limit reached: the provider did not stop this container", flush=True)
