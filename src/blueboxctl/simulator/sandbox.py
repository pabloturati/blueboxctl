"""Plays the provider's sandbox launcher, following its public CLI reference.

It accepts only documented flags, and copies the documented exit codes: 0, or 1 for any
error. IT DOES NOT ISOLATE ANYTHING. "Blocked" network and "hidden" folders are simulated
by replacing the two check functions, so tests built on it say nothing about Google.

``FAKE_SANDBOX_FAULT`` breaks one thing at a time. With ``--allow-egress``, the simulated
"internet" answers and nothing else does, unless a fault says so. That is what the tool
expects from the provider, not what the provider has been seen to do.
"""

import json
import os
import shutil
import signal
import subprocess
import sys
import time
from pathlib import Path

from .container import load

INSIDE_INPUT = "/sandbox/input"
INSIDE_WORK = "/sandbox/work"


def processes(columns: str, fields: int) -> list[list[str]]:
    table = subprocess.run(
        ["/bin/ps", "-axww", "-o", columns],
        capture_output=True,
        text=True,
        check=True,
        env={"LC_ALL": "C"},
    )
    rows = [line.split(None, fields - 1) for line in table.stdout.splitlines()]
    return [row for row in rows if len(row) == fields]


def started() -> dict[int, str]:
    """When each process started. With the number, this names one process for good."""
    return {int(number): time for number, time in processes("pid=,lstart=", 2)}


def process_tree(*roots: int, naming: str | None = None) -> list[int]:
    """These processes, any whose command line holds ``naming``, and every descendant."""
    children: dict[int, list[int]] = {}
    found = list(roots)
    for number, parent, command in processes("pid=,ppid=,command=", 3):
        children.setdefault(int(parent), []).append(int(number))
        if naming is not None and naming in command and int(number) != os.getpid():
            found.append(int(number))
    for pid in found:
        found.extend(child for child in children.get(pid, []) if child not in found)
    return found


def kill_tree(*roots: int, naming: str | None = None) -> None:
    # This process comes last, if it ends its own tree.
    for pid in sorted(process_tree(*roots, naming=naming), key=lambda pid: pid == os.getpid()):
        try:
            os.kill(pid, signal.SIGKILL)
        except (ProcessLookupError, PermissionError):
            continue


def kill_seen(seen: dict[str, str]) -> None:
    """End these processes and their children. A number that was given away again is spared."""
    times = started()
    if roots := [int(pid) for pid, start in seen.items() if times.get(int(pid)) == start]:
        kill_tree(*roots)


def split(arguments: list[str]) -> tuple[dict[str, list[str]], list[str], list[str]]:
    """Flags, positional arguments, and the command after ``--``."""
    cut = arguments.index("--") if "--" in arguments else len(arguments)
    flags: dict[str, list[str]] = {}
    names = []
    for item in arguments[:cut]:
        if item.startswith("--"):
            key, _, value = item.partition("=")
            flags.setdefault(key, []).append(value)
        else:
            names.append(item)
    return flags, names, arguments[cut + 1 :]


class Launcher:
    def __init__(self) -> None:
        self.box = Path(os.environ["FAKE_BOX"])
        self.fault = os.environ.get("FAKE_SANDBOX_FAULT", "")
        self.sessions = self.box / "sessions"
        self.sessions.mkdir(exist_ok=True)

    def run(self, arguments: list[str]) -> int:
        with (self.box / "launches.log").open("a") as log:  # for the tests: what was asked
            log.write(json.dumps(arguments) + "\n")
        flags, (name,), command = split(arguments)
        allowed = {"--detach", "--template", "--write", "--workdir", "--mount", "--allow-egress"}
        assert set(flags) <= allowed
        assert flags.get("--allow-egress", [""]) == [""], "a flag without a value"
        # Seen live on 2026-12-17: without a command the template session accepts no `exec`,
        # although `run` returned 0 and `delete` later finds the session.
        assert command in ([], ["/usr/bin/sleep", "7200"])
        if self.fault == "run_fails":
            return 1
        if self.fault == "run_hangs":
            time.sleep(30)
        mounts: dict[str, str] = {}
        for text in flags["--mount"]:
            fields = dict(part.partition("=")[::2] for part in text.split(","))
            assert fields["type"] == "volume", "template mode has no bind mounts"
            folder = self.box / fields["src"]
            assert folder.is_dir(), "unknown volume"
            if "readonly" in fields and self.fault != "writable_input":
                # Without real mounts, a write-protected copy has to do.
                folder = folder.rename(self.box / f"{fields['src']}.host")
                copy = self.box / f"{fields['src']}.readonly"
                shutil.copytree(folder, copy)
                subprocess.run(["/bin/chmod", "-R", "a-w", copy], check=True)
                folder = copy
            mounts[fields["dst"]] = str(folder)
        session = {"mounts": mounts, "running": bool(command), "egress": "--allow-egress" in flags}
        (self.sessions / name).write_text(json.dumps(session))
        return 0

    def exec(self, arguments: list[str]) -> int:
        flags, (name,), command = split(arguments)
        assert set(flags) <= {"--stdin", "--workdir"}
        path = self.sessions / name
        session = json.loads(path.read_text())
        assert command[:3] == ["/usr/local/bin/python3", "-I", "-u"]
        assert command[4:] == ["--inside"]
        if not session["running"]:
            print("FetchSpec failed: loading container: file does not exist", flush=True)
            return 1
        if self.fault == "exec_fails":
            return 1
        process = subprocess.Popen(
            [
                sys.executable,
                "-I",
                "-m",
                "blueboxctl.simulator.sandbox",
                "inside",
                json.dumps(session["mounts"]),
            ],
            env={
                "PATH": os.environ["PATH"],
                "FAKE_BOX": str(self.box),
                "FAULT": self.fault,
                "EGRESS": "1" if session.get("egress") else "",
            },
            start_new_session=True,
        )
        # Note every process the script starts, so that one it leaves behind can be ended too.
        # One that has detached itself before a look sees it under its parent is missed.
        seen: dict[str, str] = {}
        delay = 0.1
        while True:
            times = started()
            for pid in process_tree(process.pid):
                if pid in times:
                    seen.setdefault(str(pid), times[pid])
            side = path.with_name(f"{name}.tmp")
            side.write_text(json.dumps(session | {"seen": seen}))
            if not path.exists():  # deleted meanwhile
                kill_seen(seen)
                side.unlink()
                return 1
            side.replace(path)
            try:
                return 1 if process.wait(delay) else 0
            except subprocess.TimeoutExpired:
                delay = min(1.0, delay * 1.5)

    def delete(self, arguments: list[str]) -> int:
        flags, (name,), _ = split(arguments)
        assert set(flags) == {"--force"}
        path = self.sessions / name
        if self.fault == "delete_hangs":
            time.sleep(30)
        if self.fault == "delete_fails" or not path.exists():
            return 1
        kill_seen(json.loads(path.read_text()).get("seen", {}))
        path.unlink()
        return 0


def inside(mounts: dict[str, str]) -> int:
    """Run the staged runner's inner part with the mount points replaced."""
    runner = load(Path(mounts[INSIDE_INPUT]) / "runner.py")
    runner.INSIDE_INPUT, runner.INSIDE_WORK = mounts[INSIDE_INPUT], mounts[INSIDE_WORK]
    scratch = Path(os.environ["FAKE_BOX"]) / "tmp"
    scratch.mkdir()
    runner.SCRATCH = str(scratch)
    fault = os.environ["FAULT"]
    runner.path_visible = lambda path: fault == "host_visible"
    internet = runner.CLOSED[runner.INTERNET]
    egress = os.environ["EGRESS"] == "1"

    def probe(address: tuple[str, int], timeout: float = 1.0) -> str:
        if fault in ("network_open", f"open {address[0]}") or (egress and address == internet):
            return "connected"
        if fault == f"slow {address[0]}":  # a timeout first, then an answer on the retry
            return "connected" if timeout > 1.0 else "timeout"
        return "timeout" if fault == "probes_time_out" else "unreachable"

    runner.probe = probe
    # As seen live: the provider sets these two, and no other, in a template sandbox.
    os.environ["CLOUD_RUN_TASK_INDEX"] = "x" if fault == "odd_counter" else "0"
    os.environ["CLOUD_RUN_TASK_ATTEMPT"] = "0"
    if fault == "environment_inherited":
        os.environ["CLOUD_RUN_JOB"] = "x"
    if fault == "marker_inherited":
        os.environ[runner.MARKER] = "1"
    if fault == "secret_unreadable":  # as if the sandbox's user could not read them
        shared = Path(mounts[INSIDE_INPUT], runner.SECRETS).glob("*")
        handed = Path(mounts[INSIDE_WORK], runner.HANDOFF).glob("*")
        for path in [*shared, *handed]:
            path.chmod(0)
    if fault == "handoff_stuck":  # as if the sandbox's user could not remove the shared copy
        Path(mounts[INSIDE_WORK], runner.HANDOFF).chmod(0o555)
    if fault == "handoff_linked":  # as if something had given a hand-off copy a second name
        for path in Path(mounts[INSIDE_WORK], runner.HANDOFF).glob("*"):
            os.link(path, Path(mounts[INSIDE_WORK], f"kept-{path.name}"))
    if fault == "handoff_symlink":  # as if a hand-off copy had been swapped for a link
        for path in Path(mounts[INSIDE_WORK], runner.HANDOFF).glob("*"):
            decoy = Path(mounts[INSIDE_WORK], f"decoy-{path.name}")
            decoy.write_bytes(b"not the value")
            path.unlink()
            path.symlink_to(decoy)
    if fault == "killed_inside":
        real = runner.write_status

        def write_and_die(value: dict[str, object]) -> None:
            real(value)
            os.kill(os.getpid(), signal.SIGKILL)

        runner.write_status = write_and_die
    return int(runner.main(["--inside"]))


if __name__ == "__main__":
    verb, *rest = sys.argv[1:]
    if verb == "inside":
        sys.exit(inside(json.loads(rest[0])))
    sys.exit(
        {"run": Launcher().run, "exec": Launcher().exec, "delete": Launcher().delete}[verb](rest)
    )
