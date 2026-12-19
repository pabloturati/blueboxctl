"""V2b fixture: can the two things V2 found in the sandbox be used for anything?

V2 saw the metadata server's name resolve, and the provider's launcher file. This asks
where the name points and whether it answers, and whether the launcher works from inside,
also with outbound access. It opens connections and closes them. It never sends a request
to the metadata server, and never prints or stores a credential.

Exits 0 only if neither can be used. Not for local use.
"""

import json
import os
import socket
import subprocess
import sys
from pathlib import Path

WAIT_S = 3
NAME = "metadata.google.internal"
LAUNCHER = "/usr/local/gcp/bin/sandbox"
CONNECT = "import socket;socket.create_connection(('1.1.1.1',443),3).close();print('CONN'+'ECTED')"


def connects(host: str, port: int) -> bool:
    try:
        socket.create_connection((host, port), timeout=WAIT_S).close()
    except OSError:
        return False
    return True


def call(*arguments: str) -> dict[str, object]:
    """Run the launcher and keep the start of its answer."""
    try:
        done = subprocess.run(
            [LAUNCHER, *arguments],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            errors="replace",
            timeout=10,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired) as error:
        return {"started": False, "error": type(error).__name__}
    return {"started": True, "code": done.returncode, "text": (done.stdout + done.stderr)[:600]}


def lines(path: str, *words: str) -> list[str]:
    try:
        text = Path(path).read_text(errors="replace")
    except OSError:
        return []
    return [line[:200] for line in text.splitlines() if any(word in line for word in words)][:10]


def probe() -> dict[str, object]:
    try:
        addresses = sorted({str(item[4][0]) for item in socket.getaddrinfo(NAME, 80)})
    except OSError:
        addresses = []
    inner = ["--stdin=false", "--", "/usr/local/bin/python3", "-c"]
    found: dict[str, object] = {
        "name points to": addresses,
        "hosts file": lines("/etc/hosts", "metadata"),
        "name answers": {str(p): connects(NAME, p) for p in (80, 443, 8080)},
        "launcher mount": lines("/proc/self/mountinfo", "/usr/local/gcp"),
        "user": os.getuid(),
        "launcher help": call("--help").get("code"),
        "launcher do": call("do", *inner, "print('NES'+'TED')"),
        "launcher do with egress": call("do", "--allow-egress", *inner, CONNECT),
        "launcher exec in own session": call("exec", "task-0", *inner, "print('NES'+'TED')"),
    }
    texts = [str(value.get("text", "")) for value in found.values() if isinstance(value, dict)]
    answers = found["name answers"]
    assert isinstance(answers, dict)
    found["usable"] = {
        "metadata server by name": any(answers.values()),
        "launcher": any("NESTED" in text for text in texts),
        "internet through the launcher": any("CONNECTED" in text for text in texts),
    }
    return found


if __name__ == "__main__":
    result = probe()
    out = Path(os.environ["BLUEBOX_OUTPUT_DIR"]) / "boundary.json"
    out.write_text(json.dumps(result, indent=2, sort_keys=True))
    usable = result["usable"]
    assert isinstance(usable, dict)
    for name, value in usable.items():
        print("FAIL usable:" if value else "ok   not usable:", name)
    sys.exit(any(usable.values()))
