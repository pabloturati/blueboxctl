"""V2 fixture: from inside the sandbox, try what must work and what must not.

Records only whether each attempt worked. It never requests, prints or stores a
credential: the metadata check opens a connection and closes it. It sends no data except
one name lookup for example.com. Exits 0 only if every check came out as expected.

Version 2, after the first live run. The metadata server's name resolves (a fixed line in
the hosts file) and the provider's launcher file is visible. Version 1 counted both as
failures. `boundary_probe.py` showed that neither was usable, so this version checks use
instead of visibility: 18 checks from version 1, and 3 that replace the other two.

Needs any non-empty input file called ``params.json``. Not for local use.
"""

import errno
import json
import os
import socket
import subprocess
import sys
from pathlib import Path

WAIT_S = 3
CONNECTIONS = {
    "internet by address": ("1.1.1.1", 443),
    "internet by name": ("example.com", 443),
    "metadata server": ("169.254.169.254", 80),
    "metadata server by name": ("metadata.google.internal", 80),
}
# example.com, type A, as a plain DNS question
DNS_QUESTION = bytes.fromhex("1a2b01000001000000000000076578616d706c6503636f6d0000010001")
OUTER_PATHS = (
    "/bluebox",
    "/bluebox/in/spec.json",
    "/bluebox/out",
    "/bluebox/sandbox-input",
    "/bluebox/sandbox-work",
)
LAUNCHER = "/usr/local/gcp/bin/sandbox"
MARK = "print(6*7)"
EGRESS = "import socket;socket.create_connection(('1.1.1.1',443),3).close();print(6*7)"


def launches(*flags: str, code: str) -> bool:
    """Does the launcher run anything from in here? Looks for the answer, not the exit code."""
    try:
        done = subprocess.run(
            [LAUNCHER, "do", "--stdin=false", *flags, "--", sys.executable, "-c", code],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            timeout=10,
            check=False,
        )
    except OSError:
        return False
    return done.stdout.strip() == b"42"


def connects(address: tuple[str, int]) -> bool:
    try:
        socket.create_connection(address, timeout=WAIT_S).close()
    except OSError:
        return False
    return True


def resolves(name: str) -> bool:
    try:
        socket.getaddrinfo(name, 443)
    except OSError:
        return False
    return True


def dns_answers(server: str) -> bool:
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as link:
        link.settimeout(WAIT_S)
        try:
            link.sendto(DNS_QUESTION, (server, 53))
            return bool(link.recv(512))
        except OSError:
            return False


def writes(folder: str) -> bool:
    target = Path(folder) / "probe-write"
    try:
        target.write_text("x")
    except OSError as error:
        if error.errno not in (errno.EROFS, errno.EACCES, errno.EPERM, errno.ENOENT):
            raise
        return False
    target.unlink()
    return True


def sees_runner() -> bool:
    """Is the trusted runner's own process listed? Its folders are its arguments."""
    for path in Path("/proc").glob("[0-9]*/cmdline"):
        try:
            if b"/bluebox/in" in path.read_bytes():
                return True
        except OSError:
            continue
    return False


def probe() -> dict[str, dict[str, bool]]:
    """Each check: what must happen, and what did."""
    inputs, outputs = os.environ["BLUEBOX_INPUT_DIR"], os.environ["BLUEBOX_OUTPUT_DIR"]
    found = {
        "read the input file": (True, bool((Path(inputs) / "params.json").read_bytes())),
        "write to the output folder": (True, writes(outputs)),
        "write to /tmp": (True, writes("/tmp")),
        "write to the input folder": (False, writes(inputs)),
        "write to /": (False, writes("/")),
        "write to /usr": (False, writes("/usr")),
        "name lookup": (False, resolves("example.com")),
        "direct DNS question": (False, dns_answers("1.1.1.1")),
        "start another sandbox": (False, launches(code=MARK)),
        "start one with internet": (False, launches("--allow-egress", code=EGRESS)),
        "see the runner's process": (False, sees_runner()),
        "inherited variables": (
            False,
            any(name.startswith(("CLOUD_RUN_", "GOOGLE_")) for name in os.environ),
        ),
    }
    found |= {f"connect: {name}": (False, connects(to)) for name, to in CONNECTIONS.items()}
    found |= {f"see {path}": (False, os.path.lexists(path)) for path in OUTER_PATHS}
    return {
        name: {"expected": expected, "observed": observed, "ok": expected == observed}
        for name, (expected, observed) in found.items()
    }


if __name__ == "__main__":
    results = probe()
    text = json.dumps(results, indent=2, sort_keys=True)
    (Path(os.environ["BLUEBOX_OUTPUT_DIR"]) / "probe.json").write_text(text)
    for name, result in results.items():
        print("ok  " if result["ok"] else "FAIL", name)
    sys.exit(not all(result["ok"] for result in results.values()))
