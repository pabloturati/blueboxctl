"""Command line: arguments in, text or one JSON document out, stable exit codes."""

from __future__ import annotations

import argparse
import json
import os
import re
import secrets
import shlex
import sys
from collections import Counter
from collections.abc import Callable
from dataclasses import replace
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any, NoReturn

from . import __version__, simulator
from .config import (
    HARD_MAX_TASKS,
    MIB,
    RUNNER_MARGIN_S,
    SHUTDOWN_S,
    STARTUP_ALLOWANCE_S,
    STARTUP_NOTE,
    Config,
    Policy,
    Request,
    build_request,
    load_config,
    policy_version,
    settings_parts,
    settings_version,
)
from .errors import (
    EXIT_CLEANUP,
    EXIT_INTERNAL,
    EXIT_INVALID,
    EXIT_OK,
    EXIT_PRICE,
    EXIT_REFUSED,
    EXIT_UNCERTAIN,
    BlueBoxError,
    Cancelled,
    InvalidInput,
    JobNotCreated,
    NotSubmitted,
    ProviderAmbiguous,
    ProviderAuthError,
    ProviderError,
    Uncertain,
)
from .estimate import packaged_table
from .ledger import (
    LEDGER_FILE,
    Custody,
    Ledger,
    Pin,
    Record,
    create_ledger,
    custody_refused,
    missing_ledger,
    read_only,
    utc_day,
)
from .lifecycle import (
    NO_ACCESS,
    Clock,
    Lifecycle,
    access_warnings,
    exit_code,
    is_simulated,
    make_run_id,
    not_submitted,
    report,
)
from .owner_setup import setup_text
from .provider import MAX_LOG_LINES, Provider, execution_name, job_name
from .runstate import (
    SLOT_STATES,
    cleanup_failed,
    compute_state,
    holds_slot,
    holds_slot_until,
    may_compute,
    nothing_sent,
    phase,
    start_refused_since,
)

ProviderFactory = Callable[[Config], Provider]
# Errors with these exit codes are raised before any create call is sent.
_NOTHING_SENT = (EXIT_INVALID, EXIT_REFUSED, EXIT_PRICE)
_CONTROL = re.compile(
    r"\x1b\[[0-?]*[ -/]*[@-~]|\x1b\][^\x07\x1b]*(?:\x07|\x1b\\)|[\x00-\x08\x0b-\x1f\x7f-\x9f]"
    r"|[\u061c\u200e\u200f\u202a-\u202e\u2066-\u2069]"  # these change the reading direction
)


def clean_text(text: str) -> str:
    """Remove terminal control sequences from text the cloud sent back."""
    return _CONTROL.sub("", text)


def google(config: Config) -> Provider:
    if config.simulated:  # the mode check comes first; this is the second lock
        raise InvalidInput("simulated_run", "a simulated run never uses a cloud client")
    try:
        from .gcp import connect
    except ImportError:
        raise InvalidInput(
            "client_missing", "install the Google clients: pip install 'blueboxctl[gcp]'"
        ) from None
    return connect(config)


class Parser(argparse.ArgumentParser):
    """Options must be written in full: an abbreviation could hide ``--json`` or a deletion."""

    def __init__(self, **options: Any) -> None:
        super().__init__(allow_abbrev=False, **options)

    def error(self, message: str) -> NoReturn:
        raise InvalidInput("usage", message)


def _request_options(parser: argparse.ArgumentParser) -> None:
    parser.add_argument(
        "script",
        type=Path,
        metavar="TASK.py",
        help="a self-contained, standard-library script; or, offline only, a built-in one: "
        + ", ".join(simulator.EXAMPLE + name for name in simulator.EXAMPLES),
    )
    parser.add_argument(
        "--timeout",
        default="10m",
        metavar="DURATION",
        help="the script's time limit, such as 90s, 10m or 1h (default: 10m). The runner "
        f"stops the script at this limit; the provider stops the whole task {RUNNER_MARGIN_S} s "
        "later, even if this computer is off. The estimate also counts "
        f"{SHUTDOWN_S} s of shutdown and a {STARTUP_ALLOWANCE_S} s start-up allowance, "
        f"which is {STARTUP_NOTE}",
    )
    parser.add_argument("--cpu", type=int, default=1, help="vCPUs per task: 1, 2 or 4 (default: 1)")
    parser.add_argument("--memory", default="2Gi", help="memory per task, e.g. 4Gi (default: 2Gi)")
    parser.add_argument(
        "--tasks",
        type=int,
        default=1,
        help=f"parallel copies of the script (default: 1; at most {Policy.max_tasks}, unless the "
        f"configuration's [policy] raises max_tasks; never above {HARD_MAX_TASKS})",
    )
    parser.add_argument(
        "--input",
        type=Path,
        action="append",
        default=[],
        metavar="FILE",
        help="an input file for the script; repeat for more",
    )
    parser.add_argument(
        "--max-estimated-cost",
        metavar="USD",
        help="refuse the run before anything is created if its upper estimate is above this "
        "amount. A refusal threshold, not a bill cap: the bill is not limited by it. It can "
        "only be lower than the policy's per-run limit",
    )
    parser.add_argument(
        "--secret",
        action="append",
        default=[],
        metavar="NAME",
        help="give the script one secret that the configuration's [workload.secrets] lists, "
        "by its name there; repeat for more. The script reads it as a file in "
        "$BLUEBOX_SECRETS_DIR, and so can everything it starts. A value is never accepted here",
    )
    parser.add_argument(
        "--label",
        action="append",
        default=[],
        metavar="KEY=VALUE",
        help="a label of your own, put on the job and kept in the ledger; repeat for up to 8. "
        "Lowercase letters, digits, '_' and '-' only. Part of the request: the same "
        "--idempotency-key with other labels is refused",
    )
    # Test-only: see experiment E13. It removes the runner's limit, never the provider's.
    parser.add_argument("--provider-stop-test", action="store_true", help=argparse.SUPPRESS)


def _simulate_option(parser: Any, text: str) -> None:
    parser.add_argument("--simulate", action="store_true", help=text)


def build_parser() -> Parser:
    shared = Parser(add_help=False)
    shared.add_argument("--json", action="store_true", help="print one JSON document on stdout")
    shared.add_argument(
        "--config",
        type=Path,
        metavar="PATH",
        help="configuration file (default: $BLUEBOX_CONFIG, else ~/.config/blueboxctl/config.toml)",
    )

    parser = Parser(
        prog="blueboxctl",
        description="Run one bounded Python script on ephemeral cloud compute, "
        "bring the outputs back and confirm the cleanup.",
        epilog=EPILOG,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    parser.add_argument("--version", action="version", version=__version__)
    commands = parser.add_subparsers(dest="command", required=True, parser_class=Parser)

    def add(name: str, text: str) -> argparse.ArgumentParser:
        return commands.add_parser(name, help=text, description=text, parents=[shared])

    _request_options(add("plan", "Validate and estimate. Does not contact the cloud."))
    run = add(
        "run",
        "Submit, wait, collect the outputs and clean up. If this computer sleeps or the "
        "command stops, the cloud run still finishes, at the latest at its time limit; "
        "collect it later with "
        "`blueboxctl fetch RUN`.",
    )
    _request_options(run)
    mode = run.add_mutually_exclusive_group()
    mode.add_argument(
        "--dry-run",
        action="store_true",
        help="only check and estimate, exactly like `blueboxctl plan`; nothing is started",
    )
    _simulate_option(
        mode,
        "run against a simulated cloud on this computer: no account, no network, no cost. "
        "The whole run is played through, but its times say nothing about Google Cloud",
    )
    run.add_argument(
        "--trust-script",
        action="store_true",
        help="with --simulate: run your own script as a normal program on this computer, as "
        "you, with NO isolation. The built-in examples do not need it",
    )
    run.add_argument("--out", type=Path, metavar="DIR", help="new output folder (default: out/RUN)")
    run.add_argument(
        "--idempotency-key",
        metavar="KEY",
        help="the same key with the same request returns the same run instead of a new one",
    )
    run.add_argument(
        "--detach",
        action="store_true",
        help="return after submission; collect later with `blueboxctl fetch RUN`",
    )
    for name, text in (
        ("status", "Refresh one run from the provider."),
        ("logs", "Print a run's log lines."),
        ("fetch", "Wait for a run, collect its outputs and clean up."),
        ("cancel", "Stop a run, then collect and clean up."),
    ):
        command = add(name, text)
        command.add_argument("run", metavar="RUN")
        _simulate_option(command, "the run is a simulated one")
    listing = add("list", "List runs in the local ledger.")
    listing.add_argument("--active", action="store_true", help="only unfinished runs")
    _simulate_option(listing, "list the simulated runs instead")
    reconcile = add("reconcile", "Report leftovers, or settle one named run.")
    reconcile.add_argument("run", nargs="?", metavar="RUN")
    _simulate_option(reconcile, "look at the simulated cloud instead")
    choice = reconcile.add_mutually_exclusive_group()
    choice.add_argument(
        "--discard-outputs",
        action="store_true",
        help="clean up a run that has ended, without collecting its outputs",
    )
    choice.add_argument(
        "--delete-unlisted", action="store_true", help="delete a named run the ledger has lost"
    )
    setup = add("setup", "Print the owner's one-time setup commands. Never runs them.")
    setup.add_argument("--print", action="store_true", required=True)
    init = add(
        "init",
        "Set up the local ledger on purpose. Strict state (strict_state = true, or "
        "BLUEBOX_STRICT_STATE=1) never creates one by itself. Without --new-ledger, this "
        "only looks at the existing ledger, and pins it if asked.",
    )
    _simulate_option(init, "use the simulated ledger instead")
    init.add_argument(
        "--new-ledger",
        action="store_true",
        help="create a NEW, empty ledger, for a new environment: its history and "
        "reservations start from zero. Refused if anything of a ledger is already in the "
        "state folder, even an empty or broken file, or if the configuration names a "
        "ledger_id. Never the way to replace a missing ledger: restore that one instead",
    )
    init.add_argument(
        "--pin-policy",
        action="store_true",
        help="pin the ledger to the configuration's current owner settings: [policy], "
        "[workload], and the project, region, bucket, identities and image. From then on, "
        "no run is reserved under other settings, by this version or an older one",
    )
    init.add_argument(
        "--accept-policy-change",
        action="store_true",
        help="with --pin-policy: replace a pin to other settings, on purpose. Each pin is "
        "kept in an append-only record in the ledger",
    )
    custody = init.add_mutually_exclusive_group()
    custody.add_argument(
        "--freeze",
        action="store_true",
        help="stop this ledger from taking new runs: `plan` and `run` are refused "
        "(ledger_frozen), also for older versions. The runs it holds can still be followed, "
        "cancelled and settled. The first step of moving a ledger",
    )
    custody.add_argument(
        "--activate",
        action="store_true",
        help="let a frozen ledger take new runs again, or start using a copy made by "
        "`blueboxctl backup` where it now is. Never possible for a retired ledger",
    )
    init.add_argument(
        "--reason",
        metavar="TEXT",
        help="with --pin-policy, --freeze or --activate: a short note kept in the ledger's "
        "append-only record",
    )
    backup = add(
        "backup",
        "Copy the ledger to a new file with SQLite's backup API, consistently, while no run "
        "can change. The copy takes no runs until `blueboxctl init --activate` is run where "
        "it is used. Contacts nothing.",
    )
    backup.add_argument("path", type=Path, metavar="PATH", help="the new file; never overwritten")
    backup.add_argument(
        "--retire",
        action="store_true",
        help="hand the ledger over: needs a frozen ledger in which every run is finished, and "
        "retires it for good once the copy is complete. A retired ledger takes no run and "
        "changes no run; only the copy can be activated",
    )
    backup.add_argument(
        "--reason", metavar="TEXT", help="a short note kept in the ledger's append-only record"
    )
    _simulate_option(backup, "copy the simulated ledger instead")
    budget = add(
        "budget",
        "Show the limits, today's reservations and the price table's dates. Reads the "
        "ledger only: contacts nothing, writes nothing, creates nothing.",
    )
    _simulate_option(budget, "show the simulated ledger instead")
    return parser


EPILOG = """\
try it offline, with no account and no cost:
  blueboxctl run example:split --tasks 3 --dry-run     check and estimate only
  blueboxctl run example:split --tasks 3 --simulate    play a whole run on this computer

typical use:
  blueboxctl plan task.py                 check and estimate; nothing is sent
  blueboxctl run task.py --timeout 5m     run, collect the outputs, clean up
  blueboxctl run task.py --detach         submit and return
  blueboxctl fetch RUN                    collect a run later, then clean up
  blueboxctl list --active                runs that are not finished
  blueboxctl reconcile                    report anything this tool left in the project

The estimate is an upper planning figure, not a bill and not a bill cap.
If this computer sleeps or loses the network, the cloud run is not affected:
run `blueboxctl fetch RUN` (or `status`, `cancel`, `reconcile`) when it is back.

exit codes: 0 ok, 1 internal error, 2 invalid, 3 refused, 4 price unavailable,
  5 not found, 6 not submitted (sign-in or network failed first; safe to repeat),
  10 failed, 11 timed out, 12 cancelled, 20 uncertain, 30 cleanup incomplete"""

_COMPUTE = {
    "not_started": "not started; nothing was sent to the cloud",
    "unknown": "UNKNOWN: the submission may have reached the provider (it is never sent again)",
    "may_be_active": "may still be active; the provider stops it at its time limit",
    "ended": "ended",
}
_COMPUTE_NO_JOB = "not started; no job was created, but files may have been uploaded"
_COMPUTE_NO_EVIDENCE = "UNKNOWN: the provider never confirmed that it ended"
_COMPUTE_WITHDRAWN = "never started: the provider did not start it, and its job was deleted"
_COMPUTE_CANNOT_START = (
    "may still be active: the provider has not started it and reports that it cannot; "
    "it may never end by itself"
)
_WARNINGS = {
    "concurrency_unknown": "the provider's times are incomplete, so it is not known how many "
    "tasks ran at the same time",
    "no_submitter_identity": "without submitter_identity in the configuration, the tool acts "
    "with all rights of your own Google sign-in",
    "start_spread_above_60_s": "the tasks did not start together (waves or slow starts)",
    "overlap_below_task_count": "some tasks started only after others had ended",
    "workload_network_internet": "the configuration lets the script reach the internet: the "
    "sandbox's network isolation is off, and that traffic is not bounded by the estimate",
    "workload_secrets": "the script, and every process it starts, can read the requested "
    "secrets; they reach no file, log or record of this tool unless the script puts them there",
    "workload_secrets_any_sandbox_user": "the configuration's secret_delivery lets EVERY user "
    "in the sandbox read the secrets, not only the script's; use it only with made-up values",
    "start_refused": "the provider never started this run, so the script never ran and no "
    "task time was seen: as far as this tool can tell, no compute was billed. Only billing "
    "data shows the real cost",
}
_EXAMPLE_CONFIG = "example_configuration"
_WARNINGS[_EXAMPLE_CONFIG] = (
    "no configuration was found, so this uses made-up names and the default limits; a real "
    "run needs your own configuration"
)
_COMPUTE_UNCOLLECTED = "ended; the outputs are not collected yet"

_HINTS = {
    "estimate_above_limit": "shorten --timeout, or use fewer --tasks or less --memory; "
    "the per-run limit is in the configuration's [policy]",
    "cost_limit_loosened": "--max-estimated-cost can only lower the policy's per-run limit",
    "daily_limit": "the daily total resets at midnight UTC; `blueboxctl list` shows today's runs",
    "too_many_active": "finish or settle a run first: `blueboxctl list --active`",
    "too_many_active_remote": "another machine has runs in the project; `blueboxctl reconcile`",
    "above_policy": "see the [policy] section of the configuration; it cannot go above "
    "the tool's fixed limits",
    "price_stale": "the packaged price table is too old; check current list prices "
    "and update prices.json before running",
    "price_missing": "only regions in the packaged price table can be used",
    "config_not_found": "copy examples/config.example.toml to ~/.config/blueboxctl/config.toml "
    "and edit it, or pass --config. To try the tool without one: "
    "blueboxctl run example:split --simulate",
    "client_missing": "install with the gcp extra, for example: uv tool install '.[gcp]'",
    "auth_failed": "sign in again (gcloud auth application-default login), then repeat "
    "the command; a run already submitted is not affected",
    "auth_failed_before_submit": "sign in (gcloud auth application-default login), then run "
    "the same command again; the same --idempotency-key is safe to reuse",
    "network_failed_before_submit": "run the same command again when the network is back; "
    "the same --idempotency-key is safe to reuse",
    "refused_before_submit": "check that the project and bucket exist, and that the acting "
    "identity has the roles from `blueboxctl setup --print`",
    "provider_unclear": "the network or the provider did not answer. If this computer slept "
    "or went offline, the cloud run is not affected; repeat the command when it is back",
    "start_refused": "fix what the provider names, such as a missing permission, and start a "
    "new run. This one keeps its place among the active runs until it is settled",
    "start_changed": "the next command follows the run as the provider now shows it",
    "job_not_seen": "one lookup did not find the job, which proves nothing; the run keeps "
    "its place among the active runs. Run the same `blueboxctl cancel RUN` again",
    "ledger_missing": "the expected ledger is not there. Restore it from its backup, or find "
    "out where it went, before any run: a new ledger would forget the runs and reservations "
    "it holds. Only a new environment starts with `blueboxctl init --new-ledger`",
    "ledger_corrupt": "keep the file for investigation and restore the ledger from its "
    "backup; a new ledger is never made over it",
    "ledger_unreadable": "check the file's permissions, or wait for the process that holds it",
    "ledger_is_link": "point the state folder at the real ledger, not at a link",
    "ledger_exists": "look at what is there first. A new environment needs a new, empty state "
    "folder; an existing ledger needs no init",
    "ledger_mismatch": "two environments never share a ledger: use the configuration that "
    "belongs to this ledger, or the state folder that holds this configuration's ledger",
    "ledger_id_named": "restore the ledger the configuration names. Only to start a new "
    "environment on purpose: remove ledger_id from the configuration first",
    "state_path_relative": "use an absolute path, so every command uses the same ledger "
    "wherever it starts",
    "state_path_unset": "name the state folder: state_path in the configuration (best), or "
    "BLUEBOX_STATE; strict state never uses the per-user default",
    "state_path_mismatch": "unset BLUEBOX_STATE, or set it to the configuration's state_path",
    "state_path_link": "use the folder's real path, not a link",
    "policy_changed": "undo the change to the configuration, or pin the new settings on "
    "purpose: `blueboxctl init --pin-policy --accept-policy-change`",
    "ledger_frozen": "it was frozen on purpose; `blueboxctl budget` says when and why. Its runs "
    "can still be followed and settled. To take new runs here again: "
    '`blueboxctl init --activate --reason "why"`',
    "ledger_retired": "this copy was retired when the ledger was handed over; use the active "
    "copy where it went. Going back is a new hand-over from that copy, never this file",
    "ledger_not_frozen": 'freeze it first (`blueboxctl init --freeze --reason "why"`), then '
    "settle every run",
    "ledger_busy": "settle every run first: `blueboxctl list --active`, then fetch, cancel or "
    "reconcile each one",
    "backup_exists": "name a new file; a backup never replaces anything",
}
_HINTS["workload_changed"] = _HINTS["settings_changed"] = _HINTS["policy_changed"]


def _simulated(options: argparse.Namespace) -> bool:
    return bool(getattr(options, "simulate", False))


def _mode(arguments: list[str]) -> str:
    """For errors, which may come before the options are understood."""
    if "--simulate" in arguments:
        return "simulated"
    if "--dry-run" in arguments or arguments[:1] == ["plan"]:
        return "dry_run"
    return "live"


def _hint(error: BlueBoxError) -> str | None:
    if isinstance(error, JobNotCreated):
        return "run the same command again; the same --idempotency-key is safe to reuse"
    return _HINTS.get(error.code)


def _config_option(options: argparse.Namespace) -> str:
    """What the next command needs to find the same run: `` --simulate`` and `` --config PATH``.

    The path is quoted, and left out if the next command would read the same file anyway.
    """
    mode = " --simulate" if _simulated(options) else ""
    if options.config is None or options.config.absolute() == _default_config().absolute():
        return mode
    return f"{mode} --config {shlex.quote(str(options.config.absolute()))}"


def _with_options(text: str, options: str) -> str:
    """Complete the commands that a message names in backticks."""
    return re.sub(r"`(blueboxctl [^`]*)`", lambda found: f"`{found[1]}{options}`", text)


def _home(variable: str, fallback: str) -> Path:
    value = os.environ.get(variable)
    return Path(value) if value else Path.home() / fallback


def _utc(unix: float) -> str:
    return datetime.fromtimestamp(unix, UTC).isoformat(timespec="seconds").replace("+00:00", "Z")


def _strict_from_environment() -> bool:
    """BLUEBOX_STRICT_STATE can only turn strict state on. Anything unclear is refused."""
    value = os.environ.get("BLUEBOX_STRICT_STATE", "")
    if value not in ("", "0", "1"):
        raise InvalidInput("usage", "BLUEBOX_STRICT_STATE must be 1, 0 or empty")
    return value == "1"


def _default_config() -> Path:
    return _home("BLUEBOX_CONFIG", ".config/blueboxctl/config.toml")


def _next_steps(record: Record, options: str) -> list[tuple[str, str]]:
    """What to run next, with a few words on what it does. Human output only."""
    run, state = f"{record.run_id}{options}", record.state
    if record.done:
        again = (f"blueboxctl reconcile {run}", "delete the uploaded files that are left")
        return [again] if cleanup_failed(record) else []
    if state in ("pending", "running", "cancelling") and start_refused_since(record):
        return [
            (f"blueboxctl cancel {run}", "delete its job and files and settle it"),
            (f"blueboxctl status {run}", "check once without waiting"),
        ]
    if state in ("pending", "running", "cancelling") and compute_state(record) == "ended":
        return [(f"blueboxctl fetch {run}", "collect the outputs and clean up")]
    if state in ("pending", "running"):
        return [
            (f"blueboxctl fetch {run}", "wait, collect the outputs and clean up"),
            (f"blueboxctl status {run}", "check once without waiting"),
            (f"blueboxctl cancel {run}", "stop it, then collect and clean up"),
        ]
    if state == "cancelling":
        return [(f"blueboxctl fetch {run}", "wait for the stop, collect and clean up")]
    if state == "held" and may_compute(record):
        return [
            (f"blueboxctl fetch {run}", "look again; it is followed if its job is listed again"),
            (
                f"blueboxctl reconcile {run} --discard-outputs",
                "your decision: clean up without the outputs (it stays counted as active "
                "until its time limit)",
            ),
        ]
    if state == "held":
        return [
            (f"blueboxctl reconcile {run} --discard-outputs", "clean up without the outputs"),
            (f"blueboxctl fetch {run}", "try to collect again, once the problem is fixed"),
        ]
    if state in ("submitting", "submit_unknown"):
        return [(f"blueboxctl reconcile {run}", "find out whether it started, then settle it")]
    if state == "prepared":
        return [(f"blueboxctl reconcile {run}", "discard it; it never reached the cloud")]
    if state in ("cleaning", "cleanup_failed"):
        return [(f"blueboxctl reconcile {run}", "retry the cleanup")]
    return [(f"blueboxctl fetch {run}", "finish collecting and clean up")]


def _cpu_models(tasks: list[dict[str, Any]]) -> str | None:
    models = [
        (item["index"], clean_text(str((item.get("environment") or {}).get("cpu", ""))))
        for item in tasks
    ]
    models = [(index, model) for index, model in models if model]
    if not models:
        return None
    counts = Counter(model for _, model in models)
    if len(counts) == 1 or len(models) > 4:  # one line per task would be unreadable
        return "; ".join(
            f"{model} ({count} task{'s' if count > 1 else ''})"
            for model, count in counts.most_common()
        )
    return "; ".join(f"task {index}: {model}" for index, model in models)


def _compute_line(record: Record) -> str:
    state = compute_state(record)
    if (record.data.get("workload") or {}).get("category") == "start_refused":
        return _COMPUTE_WITHDRAWN
    if state == "may_be_active" and start_refused_since(record):
        return _COMPUTE_CANNOT_START
    if state == "ended" and record.state in ("pending", "running", "cancelling"):
        return _COMPUTE_UNCOLLECTED
    if state == "not_started" and not nothing_sent(record):
        return _COMPUTE_NO_JOB
    if state == "unknown" and record.state not in ("submitting", "submit_unknown"):
        return _COMPUTE_NO_EVIDENCE
    return _COMPUTE[state]


def _schedule_lines(observed: dict[str, Any]) -> list[str]:
    """Observed start-up and overlap. Says unknown when the provider's times are missing."""
    seen, startup = observed.get("concurrency"), observed.get("startup_s")
    if not seen:
        return []
    lines = ["Start-up    unknown"]
    if startup:
        first, last = startup["first_task"], startup["last_task"]
        span = f"{first} s" if first == last else f"{first} to {last} s"
        lines = [f"Start-up    {span} from creation to task start, observed"]
    count, overlap, spread = seen["tasks_expected"], seen["max_overlap"], seen["start_spread_s"]
    if count > 1:
        missing = count - seen["tasks_with_times"]
        together = (
            f"unknown: times are missing for {missing} of {count} tasks"
            if overlap is None
            else f"up to {overlap} of {count} tasks ran at the same time"
        )
        starts = "unknown start spread" if spread is None else f"starts spread over {spread} s"
        lines.append(f"Overlap     {together}; {starts}")
    return lines


def _outputs_text(work: dict[str, Any], outputs: dict[str, Any]) -> str:
    count = outputs["files"]
    text = f"{count} file{'s' if count > 1 else ''}" if count else "none collected"
    if outputs.get("problems") or (work["status"] == "unknown" and not outputs["verified"]):
        return f"{text}, NOT verified"
    if count:
        text += ", hashes match"
    expected = work.get("tasks_expected", 0)
    if missing := expected - work.get("tasks_with_valid_result", 0):
        text += f"; {missing} of {expected} task{'s' if expected > 1 else ''} left no result"
    return text


def _human(record: Record, options: str = "", now: float | None = None) -> str:
    data = report(record, now=now)
    work, cleanup, observed = data["workload"], data["cleanup"], data["observed"] or {}
    simulated = data["mode"] == "simulated"
    mark = " (simulated)" if simulated else ""
    lines = ["SIMULATED   on this computer; nothing here is a Google Cloud time or cost"]
    lines = [
        *(lines if simulated else []),
        f"Run         {record.run_id} ({record.state})",
        f"Compute     {_compute_line(record)}",
    ]
    if data["holds_slot"] and record.state not in SLOT_STATES:
        until = data["holds_slot_until"]
        lines.append(
            "Slot        still counted among the active runs, because its end was not seen; "
            + (
                f"new runs may be refused until {until[:19].replace('T', ' ')} UTC"
                if until
                else "new runs may be refused until it is settled"
            )
        )
    if line := _access_line(data["access"]):
        lines.append(line)
    if data["estimate"]:
        lines.append(
            f"Estimate    ${data['estimate']['total_usd']} upper estimate "
            f"(compute ${data['estimate']['compute_upper_usd']}); not a maximum bill"
            + ("; simulated, so nothing is charged" if simulated else "")
        )
    if work["status"]:
        detail = f", exit {work['exit_code']}" if work.get("exit_code") is not None else ""
        detail += f", {work['category']}" if work.get("category") else ""
        lines.append(f"Workload    {work['status']}{detail}")
        if models := _cpu_models(work.get("tasks") or []):
            lines.append(f"CPU         {models}")
        outputs = data["outputs"]
        lines.append(f"Outputs     {_outputs_text(work, outputs)}")
        if outputs.get("directory"):
            lines.append(f"            {outputs['directory']}")
        lines += [f"            {clean_text(item)}" for item in outputs.get("problems", [])]
    lines += [line + mark for line in _schedule_lines(observed)]
    if observed.get("approx_billable_task_seconds") is not None:
        seconds = observed["approx_billable_task_seconds"]
        lines.append(
            f"Usage       about {seconds} billable task-seconds (minimum 60 per task), "
            f"from provider times; not a bill{mark}"
        )
    reason = f" ({cleanup['reason']})" if cleanup.get("reason") else ""
    lines.append(f"Cleanup     {cleanup['status']}{reason}")
    if simulated:
        lines.append("Billing     none: a simulated run costs nothing")
    elif record.state == "closed":
        lines.append("Billing     not known yet; billing data arrives hours later")
    lines += [
        f"Warning     {item}" + (f": {_WARNINGS[item]}" if item in _WARNINGS else "")
        for item in data["warnings"]
    ]
    steps = _next_steps(record, options)
    width = max((len(command) for command, _ in steps), default=0)
    for number, (command, meaning) in enumerate(steps):
        label = "Next" if number == 0 else ""
        lines.append(f"{label:<12}{command:<{width}}  # {meaning}")
    return "\n".join(lines)


def _access_line(access: dict[str, Any]) -> str | None:
    """Only for a run that may reach more than its own files. Secrets by name only."""
    network, secrets = access.get("network", "none"), access.get("secrets") or []
    if network == "none" and not secrets:
        return None
    readers = (
        ", readable by any user in the sandbox"
        if access.get("secret_delivery") == "any-sandbox-user"
        else ""
    )
    parts = [f"network: {network}"] + (
        [f"secrets: {', '.join(secrets)}{readers}"] if secrets else []
    )
    return f"Access      {'; '.join(parts)} (from the configuration's [workload])"


def _identity(config: Config) -> str:
    return config.submitter_identity or "your own Google sign-in (no submitter_identity is set)"


def _human_plan(plan: dict[str, Any], config: Config, request: Request, today: date) -> str:
    cost = plan["estimate"]
    policy = config.policy
    names = ", ".join(f"{item['name']} ({item['bytes']} bytes)" for item in plan["uploads"])
    breakdown = cost["breakdown_usd"]
    age = (today - date.fromisoformat(cost["prices_as_of"])).days
    tasks, totals = plan["tasks"], plan["totals"]
    today_usd = Decimal(plan["reserved_today_usd"])
    reserved = f"${today_usd} reserved today" if today_usd else "nothing reserved today"
    return "\n".join(
        [
            "DRY RUN     checks and estimate only; sign-in, permissions and quota are not checked",
            f"Project     {plan['project']} ({plan['region']})",
            f"Acts as     {_identity(config)}",
            *filter(None, [_access_line(plan["access"])]),
            f"Uploads     {names}",
            f"Size        {tasks} task{'s' if tasks > 1 else ''} x {plan['cpu']} vCPU, "
            f"{plan['memory_mib']} MiB",
            f"Limits      script {plan['script_timeout_s']} s; the provider stops each task at "
            f"{plan['provider_timeout_s']} s; 0 retries",
            f"Together    {totals['vcpu']} vCPU, {totals['memory_mib']} MiB, at most "
            f"{totals['task_seconds']} task-seconds and {totals['output_bytes'] // MIB} MiB "
            "of outputs",
            f"Estimate    ${cost['total_usd']}, an upper estimate; not a maximum bill",
            f"            compute     ${cost['compute_upper_usd']}  {tasks} x "
            f"{cost['billed_seconds_per_task']} s: {plan['provider_timeout_s']} s limit + "
            f"{SHUTDOWN_S} s shutdown + {STARTUP_ALLOWANCE_S} s start-up allowance",
            f"            the start-up allowance is {STARTUP_NOTE}",
            f"            storage     ${breakdown['storage']}",
            f"            operations  ${breakdown['operations']}",
            f"            download    ${breakdown['download']}  outputs at their size limit",
            f"Prices      list prices dated {cost['prices_as_of']}, {age} day"
            f"{'' if age == 1 else 's'} old "
            + (
                f"(refused after {policy.price_max_age_days} days)"
                if policy.price_max_age_days < _ANY_AGE
                else "(a real run refuses old prices; this example does not)"
            ),
            f"Refuses     above ${request.cost_limit} for this run, or above "
            f"${policy.max_estimated_cost_per_day_usd} a day on this computer ({reserved})",
            f"Policy      up to {policy.max_tasks} tasks, {policy.max_cpu} vCPU, "
            f"{policy.max_memory_gib} GiB and {policy.max_timeout_minutes} min per run; "
            f"{policy.max_active_runs} active at a time",
            f"            all tasks together: {policy.max_total_vcpu} vCPU, "
            f"{policy.max_total_memory_gib} GiB, {policy.max_total_task_seconds} task-seconds, "
            f"{policy.max_total_output_mib} MiB of outputs",
            f"Not capped  {cost['not_bounded'][0]}",
            *(f"            {item}" for item in cost["not_bounded"][1:]),
            *(f"Warning     {item}: {_WARNINGS[item]}" for item in plan["warnings"]),
            "Nothing was sent to the cloud.",
        ]
    )


_ANY_AGE = 36_500


def _example_config(config: Config = simulator.CONFIG, *, simulated: bool) -> Config:
    """Made-up names. Old prices are fine here, because nothing can be billed."""
    policy = replace(config.policy, price_max_age_days=_ANY_AGE)
    return replace(simulator.CONFIG, policy=policy, workload=config.workload, simulated=simulated)


class App:
    def __init__(self, options: argparse.Namespace, factory: ProviderFactory, clock: Clock) -> None:
        self.options = options
        self.simulated = _simulated(options)
        self.warnings: list[str] = []
        self.check_mode()
        self.config = self.choose_config()
        self.config_option = _config_option(options)
        self._state: Path | None = None
        if self.simulated:
            factory = self.simulator  # the real factory is dropped here
        self.factory = factory
        self.clock = clock

    @property
    def state(self) -> Path:
        """The state folder, found when a command first needs it."""
        if self._state is None:
            self._state = self.choose_state()
        return self._state

    def choose_state(self) -> Path:
        variable = os.environ.get("BLUEBOX_STATE")
        if self.simulated:
            # A ledger, a budget and a "cloud" of its own.
            return (_home("BLUEBOX_STATE", ".local/state/blueboxctl") / "simulated").resolve()
        if not self.strict:
            return _home("BLUEBOX_STATE", ".local/state/blueboxctl")
        named = self.config.state_path
        if named is not None and variable and os.path.normpath(variable) != named:
            raise InvalidInput(
                "state_path_mismatch",
                f"BLUEBOX_STATE is {variable}, but the configuration's state_path is {named}",
            )
        if named is None and not variable:
            raise InvalidInput(
                "state_path_unset",
                "strict state needs the state folder named, and neither state_path nor "
                "BLUEBOX_STATE is set",
            )
        folder = Path(named or str(variable))
        self.check_state_path(folder)
        if folder.is_symlink():
            raise InvalidInput("state_path_link", f"the state folder {folder} is a link")
        return folder

    def simulator(self, config: Config) -> Provider:
        return simulator.connect(self.state / "cloud")

    def check_mode(self) -> None:
        """Refuse a mix of modes before anything is read or written."""
        options = self.options
        run_id = getattr(options, "run", None)
        if isinstance(run_id, str) and is_simulated(run_id) != self.simulated:
            if self.simulated:
                raise InvalidInput("real_run", "this is not a simulated run; leave out --simulate")
            raise InvalidInput("simulated_run", "this is a simulated run; add --simulate")
        if options.command not in ("plan", "run"):
            return
        offline = self.simulated or options.command == "plan" or options.dry_run
        trusted = getattr(options, "trust_script", False)
        if trusted and not self.simulated:
            raise InvalidInput("usage", "--trust-script only goes with --simulate")
        if str(options.script).startswith(simulator.EXAMPLE):
            if not offline:
                raise InvalidInput(
                    "example_is_offline",
                    "the built-in examples do not run on Google Cloud; add --simulate or --dry-run",
                )
        elif self.simulated and not trusted:
            raise InvalidInput(
                "script_not_trusted",
                "--simulate would run your script as a normal program on this computer, with no "
                "isolation; add --trust-script if you trust it, or use a built-in example",
            )

    def choose_config(self) -> Config:
        options = self.options
        if self.simulated:
            # Only the limits and the [workload] settings are taken from a file, and only from
            # one that was named.
            named = load_config(options.config) if options.config else simulator.CONFIG
            return _example_config(named, simulated=True)
        path = options.config or _default_config()
        offline = options.command == "plan" or getattr(options, "dry_run", False)
        named_elsewhere = options.config or os.environ.get("BLUEBOX_CONFIG")
        pin = getattr(options, "pin_policy", False)
        ledger_only = options.command in ("init", "backup") and not pin
        if ledger_only and not named_elsewhere and not path.exists():
            return _example_config(simulated=False)  # a ledger needs no configuration
        if offline and not named_elsewhere and not path.exists():
            self.warnings.append(_EXAMPLE_CONFIG)
            return _example_config(simulated=False)
        return load_config(path)

    @property
    def strict(self) -> bool:
        """Live only: a simulated ledger is created as before."""
        wanted = self.config.strict_state or _strict_from_environment()
        return wanted and not self.simulated

    @staticmethod
    def check_state_path(folder: Path) -> None:
        if not folder.is_absolute():
            raise InvalidInput(
                "state_path_relative",
                f"the state folder {folder} is a relative path, so its ledger would "
                "depend on the folder this command starts in",
            )

    def check_binding(self, path: Path, install_id: str, bound: bool) -> None:
        """A configuration that names its ledger gets that one; a bound ledger, its own."""
        wanted = self.config.ledger_id
        if wanted is not None and install_id != wanted:
            raise InvalidInput(
                "ledger_mismatch",
                f"the ledger {path} is install {install_id}, but the configuration names "
                f"ledger_id {wanted}",
            )
        if bound and wanted != install_id:
            raise InvalidInput(
                "ledger_mismatch",
                f"the ledger {path} belongs to the configuration that names ledger_id = "
                f'"{install_id}", and this configuration names none',
            )

    def open_ledger(self) -> Ledger:
        if self.strict:
            ledger = Ledger(self.state, self.mode, create=False)
        else:
            self.state.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
            ledger = Ledger(self.state, self.mode)
        try:
            self.check_binding(ledger.path, ledger.install_id, ledger.bound)
            # A retired copy is only looked at. A frozen one still settles its runs.
            custody = ledger.custody
            if custody.state == "retired" and self.options.command != "list":
                raise custody_refused(custody, ledger.path)
        except BlueBoxError:
            ledger.db.close()
            raise
        return ledger

    def lifecycle(self, provider: bool = True) -> Lifecycle:
        ledger = self.open_ledger()  # before any client: strict state refuses here
        return Lifecycle(
            self.config,
            ledger,
            packaged_table(),
            self.factory(self.config) if provider else None,
            self.clock,
            lambda text: print(f"blueboxctl: {text}", file=sys.stderr, flush=True),
        )

    def existing(self) -> tuple[Lifecycle, Record]:
        """Look the run up in the local ledger first. A finished run rarely needs a client."""
        lifecycle = self.lifecycle(provider=False)
        record = lifecycle.known(self.options.run)
        look_again = self.options.command == "reconcile" or (
            self.options.command == "cancel" and may_compute(record)
        )
        return (lifecycle if record.done and not look_again else self.lifecycle()), record

    @property
    def mode(self) -> str:
        return "simulated" if self.simulated else "live"

    def request(self, key: str) -> Request:
        options = self.options
        name = str(options.script)
        builtin = name.startswith(simulator.EXAMPLE)
        return build_request(
            self.config,
            simulator.example(name) if builtin else options.script,
            inputs=options.input,
            timeout=options.timeout,
            cpu=options.cpu,
            memory=options.memory,
            tasks=options.tasks,
            key=key,
            max_estimated_cost=options.max_estimated_cost,
            provider_stop_test=options.provider_stop_test,
            secrets=options.secret,
            labels=options.label,
        )

    def show(self, value: dict[str, Any], text: str) -> None:
        print(json.dumps(value, sort_keys=True) if self.options.json else text)

    def show_run(self, record: Record) -> int:
        self.show_record(record)
        return exit_code(record)

    def show_record(self, record: Record) -> None:
        now, options = self.clock.now(), self.config_option
        self.show(report(record, options, now), _human(record, options, now))

    def follow(self, lifecycle: Lifecycle, run_id: str, action: Callable[[], Record]) -> int:
        """Finish a run. If that fails part-way, still report the run and what to do next."""
        try:
            return self.show_run(action())
        except BlueBoxError as error:
            return self.show_error(lifecycle, run_id, error)

    def show_error(self, lifecycle: Lifecycle, run_id: str, error: BlueBoxError) -> int:
        record = lifecycle.ledger.find(run_id)
        if record is None or record.done:
            raise error
        message = clean_text(error.message)
        options = self.config_option
        now = self.clock.now()
        data = report(record, options, now) | {"error": {"code": error.code, "message": message}}
        problem = _with_options(message, options)
        text = f"{_human(record, options, now)}\nProblem     {error.code}: {problem}"
        if hint := _hint(error):
            text += f"\n            {_with_options(hint, options)}"
        self.show(data, text)
        return error.exit_code

    def plan(self) -> int:
        request = self.request("plan")
        plan = self.lifecycle(provider=False).plan(request)
        plan |= {"mode": "dry_run", "warnings": self.warnings + plan["warnings"]}
        today = datetime.fromtimestamp(self.clock.now(), UTC).date()
        self.show(plan, _human_plan(plan, self.config, request, today))
        return EXIT_OK

    def run(self) -> int:
        if self.options.dry_run:
            return self.plan()
        key = self.options.idempotency_key or secrets.token_hex(16)
        request = self.request(key)
        local = self.lifecycle(provider=False)
        local.price(request)  # refuse before building a client
        run_id = make_run_id(self.config, key)
        known = local.ledger.find(run_id)
        try:
            # A repeated request for a closed run only reads the ledger.
            lifecycle = local if known and known.state == "closed" else self.lifecycle()
        except (ProviderAuthError, ProviderAmbiguous) as error:
            # Another command with this key may have sent something, even just now.
            if nothing_sent(local.ledger.find(run_id)):
                raise not_submitted(error) from error
            return self.show_error(local, run_id, error)
        if self.simulated:
            print(f"blueboxctl: SIMULATED run {run_id}, on this computer only", file=sys.stderr)
            if self.options.trust_script:
                print("blueboxctl: your script runs here with NO isolation", file=sys.stderr)
        else:
            print(f"blueboxctl: run {run_id}, LIVE on Google Cloud", file=sys.stderr)
            print(f"blueboxctl: acting as {_identity(self.config)}", file=sys.stderr)
        if not self.config.submitter_identity:
            print(f"blueboxctl: warning: {_WARNINGS['no_submitter_identity']}", file=sys.stderr)
        for warning in access_warnings(request):
            print(f"blueboxctl: warning: {_WARNINGS[warning]}", file=sys.stderr)
        try:
            record = lifecycle.submit(request, self.options.out)
        except (Uncertain, ProviderError) as error:
            return self.show_error(lifecycle, run_id, error)
        if self.options.detach:
            self.show_record(record)
            return EXIT_OK
        try:
            return self.follow(lifecycle, run_id, lambda: lifecycle.finish(run_id))
        except KeyboardInterrupt:
            print(
                f"\nblueboxctl: stopped watching run {run_id}. Its compute may still be active;\n"
                f"the provider stops it at its time limit.\n"
                f"  resume: blueboxctl fetch {run_id}{self.config_option}\n"
                f"  stop:   blueboxctl cancel {run_id}{self.config_option}",
                file=sys.stderr,
            )
            return EXIT_UNCERTAIN

    def status(self) -> int:
        lifecycle, record = self.existing()
        if not record.done and record.state != "prepared":
            record, _, _ = lifecycle.refresh(record)
        self.show_record(record)
        # A healthy run in progress is not an error for a status query.
        return EXIT_OK if record.state in ("pending", "running") else exit_code(record)

    def logs(self) -> int:
        run_id = self.lifecycle(provider=False).known(self.options.run).run_id
        lifecycle = self.lifecycle()  # logs are always read from the provider
        found = lifecycle.provider.log_entries(job_name(run_id), execution_name(run_id))
        older = len(found) > MAX_LOG_LINES
        if older:
            print(
                f"blueboxctl: earlier lines are missing; these are the newest {MAX_LOG_LINES}",
                file=sys.stderr,
            )
        found = found[-MAX_LOG_LINES:]
        lines = [clean_text(line.text) for line in found]
        # The same lines with what the provider says about each; null where it says nothing.
        entries = [
            {
                "text": text,
                "timestamp": line.timestamp,
                "insert_id": line.insert_id and clean_text(line.insert_id),
                "task_index": line.task_index,
            }
            for text, line in zip(lines, found, strict=True)
        ]
        self.show(
            {
                "schema_version": 1,
                "mode": self.mode,
                "run_id": run_id,
                "lines": lines,
                "entries": entries,
                "truncated": older,
            },
            "\n".join(lines),
        )
        return EXIT_OK

    def fetch(self) -> int:
        lifecycle, run_id = self.existing()[0], self.options.run
        return self.follow(lifecycle, run_id, lambda: lifecycle.finish(run_id))

    def cancel(self) -> int:
        lifecycle, run_id = self.existing()[0], self.options.run
        return self.follow(lifecycle, run_id, lambda: lifecycle.cancel(run_id))

    def list(self) -> int:
        records = self.lifecycle(provider=False).ledger.all()
        now = self.clock.now()
        if self.options.active:  # also a finished run that still holds a place
            records = [r for r in records if not r.done or holds_slot(r, now)]
        rows = [
            {
                "run_id": record.run_id,
                "state": record.state,
                "phase": phase(record),
                "holds_slot": holds_slot(record, now),
                "holds_slot_until": holds_slot_until(record, now),
                "workload": record.data.get("workload", {}).get("status"),
                "reserved_usd": str(record.reserved_usd),
                "created": _utc(record.created_unix),
                # Not recorded before this version: null and {} then.
                "idempotency_key": record.data.get("idempotency_key"),
                "labels": record.data.get("labels", {}),
                "access": record.data.get("access", NO_ACCESS),
            }
            for record in records
        ]
        text = "\n".join(f"{r['run_id']}  {r['state']:<14} {r['workload'] or '-'}" for r in rows)
        self.show({"schema_version": 1, "mode": self.mode, "runs": rows}, text or "no runs")
        return EXIT_OK

    def reconcile(self) -> int:
        options = self.options
        if options.run is None:
            if options.discard_outputs or options.delete_unlisted:
                raise InvalidInput("run_required", "name the run to delete")
            found = self.lifecycle().survey()
            rows = [
                f"{row['run_id']}  ledger={row['ledger_state'] or 'unknown'}  "
                f"job={row['job_exists']}  files={row['files_exist']}"
                + (
                    "  (submitted with another configuration)"
                    if "other_configuration" in row
                    else ""
                )
                for row in found["leftovers"]
            ]
            text = "\n".join(clean_text(row) for row in rows)
            if rows:
                text += "\n" + _with_options(
                    "Next: `blueboxctl reconcile RUN` settles one run this ledger knows",
                    self.config_option,
                )
            self.show({"mode": self.mode} | found, text or "nothing left")
            return EXIT_CLEANUP if rows else EXIT_OK
        if options.delete_unlisted:
            self.lifecycle().remove_unlisted(options.run)  # not in the ledger by definition
            self.show(
                {
                    "schema_version": 1,
                    "mode": self.mode,
                    "run_id": options.run,
                    "deleted": True,
                },
                "deleted",
            )
            return EXIT_OK
        record = self.existing()[0].reconcile(options.run, discard=options.discard_outputs)
        if record.state == "voided":
            self.show_record(record)
            return EXIT_OK
        return self.show_run(record)

    def setup(self) -> int:
        text = setup_text(self.config)
        self.show({"schema_version": 1, "executed": False, "script": text}, text)
        return EXIT_OK

    def init(self) -> int:
        """The one command that creates a ledger, and only with --new-ledger. Also pins."""
        options = self.options
        if options.accept_policy_change and not options.pin_policy:
            raise InvalidInput("usage", "--accept-policy-change only goes with --pin-policy")
        custody = "frozen" if options.freeze else "active" if options.activate else None
        if custody and (options.new_ledger or options.pin_policy):
            raise InvalidInput(
                "usage", "--freeze and --activate go alone, not with --new-ledger or --pin-policy"
            )
        if options.reason is not None and not (options.pin_policy or custody):
            raise InvalidInput(
                "usage", "--reason only goes with --pin-policy, --freeze or --activate"
            )
        reason = _reason(options.reason)
        folder = self.state
        self.check_state_path(folder)
        if options.new_ledger:
            if self.config.ledger_id is not None:
                raise InvalidInput(
                    "ledger_id_named",
                    f"the configuration names ledger_id {self.config.ledger_id}: it expects "
                    "that ledger, and a new one would never be it",
                )
            ledger = create_ledger(
                folder,
                self.mode,
                bound=self.config.strict_state and not self.simulated,
                tool_version=__version__,
                now=self.clock.now(),
            )
        else:
            try:
                ledger = Ledger(folder, self.mode, create=False)
            except InvalidInput as error:
                if error.code == "ledger_missing":
                    error.message += (
                        "; `blueboxctl init --new-ledger` makes one, for a new environment only"
                    )
                raise
            self.check_binding(ledger.path, ledger.install_id, ledger.bound)
        try:
            changed = options.pin_policy and ledger.pin_settings(
                settings_version(self.config),
                settings_parts(self.config),
                change=options.accept_policy_change,
                now=self.clock.now(),
                tool_version=__version__,
                reason=reason,
            )
            moved = custody is not None and ledger.set_custody(
                custody, now=self.clock.now(), tool_version=__version__, reason=reason
            )
        except BlueBoxError:
            ledger.db.close()
            raise
        summary = read_only(folder, self.mode, self.clock.now())
        assert summary is not None  # it was just opened
        data = {
            "schema_version": 1,
            "mode": self.mode,
            "ledger": str(ledger.path),
            "created": bool(options.new_ledger),
            "install_id": ledger.install_id,
            "bound": ledger.bound,
            "pin_changed": changed,
            "custody": _custody_fields(summary.custody),
            "custody_changed": moved,
        } | _pin_fields(summary.pins, summary.pin)
        verb = "Created a NEW, empty ledger" if options.new_ledger else "Ledger"
        lines = [f"{verb}: {ledger.path} (install {ledger.install_id})"]
        if options.new_ledger:
            lines.append("            its history and reservations start from zero")
        if ledger.bound and options.new_ledger:
            lines.append(
                "Bound       only a configuration with this line can use it: "
                f'ledger_id = "{ledger.install_id}"'
            )
        if summary.pin is not None:
            lines.append(
                f"Pinned      settings {summary.pin.version[:12]}"
                + (" (new)" if changed else "")
                + f"; {summary.pins} pin{'s' if summary.pins != 1 else ''} recorded"
            )
        if line := _custody_line(summary.custody, moved):
            lines.append(line)
        self.show(data, "\n".join(lines))
        ledger.db.close()
        return EXIT_OK

    def backup(self) -> int:
        """Copy the ledger consistently; with --retire, hand it over. Never creates a ledger."""
        options = self.options
        reason = _reason(options.reason)
        target = options.path.absolute()
        if not target.parent.is_dir():
            raise InvalidInput("usage", f"{target.parent} is not a folder")
        folder = self.state
        self.check_state_path(folder)
        ledger = Ledger(folder, self.mode, create=False)
        try:
            self.check_binding(ledger.path, ledger.install_id, ledger.bound)
            made = ledger.backup(
                target,
                retire=options.retire,
                now=self.clock.now(),
                tool_version=__version__,
                reason=reason,
            )
        finally:
            ledger.db.close()
        data = {
            "schema_version": 1,
            "mode": self.mode,
            "ledger": str(ledger.path),
            "backup": str(made.path),
            "install_id": made.install_id,
            "handover": made.handover,
            "retired": made.retired,
            "runs": made.runs,
            "content_sha256": made.digest,
            "file_sha256": made.file_sha256,
        }
        lines = [
            f"Backup      {made.path} (install {made.install_id}), a consistent copy of "
            f"{ledger.path}",
            f"            {made.runs} run{'s' if made.runs != 1 else ''}; content sha256 "
            f"{made.digest}; file sha256 {made.file_sha256}",
            f"            hand-over {made.handover}; the copy is frozen and takes no runs until "
            "`blueboxctl init --activate` is run where it is used",
        ]
        if made.retired:
            lines.append(
                f"Retired     {ledger.path}, for good: it takes no run and changes no run. Only "
                "the copy can be activated"
            )
        self.show(data, "\n".join(lines))
        return EXIT_OK

    def budget(self) -> int:
        """Read-only: no client, no lock, no write, and no ledger is created."""
        folder = self.state
        now = self.clock.now()
        found = read_only(folder, self.mode, now)
        if found is None and self.strict:
            raise missing_ledger(folder / LEDGER_FILE)
        if found is not None:
            self.check_binding(folder / LEDGER_FILE, found.install_id, found.bound)
        policy = self.config.policy
        reserved = found.reserved_today if found else Decimal(0)
        left = max(Decimal(0), policy.max_estimated_cost_per_day_usd - reserved)
        as_of = date.fromisoformat(packaged_table()["as_of"])
        today = datetime.fromtimestamp(now, UTC).date()
        until = as_of + timedelta(days=policy.price_max_age_days)
        usable = -1 <= (today - as_of).days <= policy.price_max_age_days
        active = found.active_runs if found else 0
        path = str(folder / LEDGER_FILE)
        limits = {
            name: str(value) if isinstance(value, Decimal) else value
            for name, value in vars(policy).items()
        }
        current = settings_version(self.config)
        pin = found.pin if found else None
        created = found.created_unix if found else None
        data = {
            "schema_version": 1,
            "mode": self.mode,
            "ledger": {
                "path": path,
                "exists": found is not None,
                "install_id": found.install_id if found else None,
                "strict": self.strict,
                "bound": bool(found and found.bound),
                "created": None if created is None else _utc(created),
                "created_by": found.created_by if found else None,
                "custody": _custody_fields(found.custody) if found else None,
                "content_sha256": found.digest if found else None,
            }
            | _pin_fields(found.pins if found else 0, pin),
            "today_utc": utc_day(now),
            "reserved_today_usd": str(reserved),
            "remaining_today_usd": str(left),
            "active_runs": active,
            "limits": limits,
            "policy_version": policy_version(policy),
            "settings_version": current,
            "settings_match_pin": None if pin is None else pin.version == current,
            "prices": {
                "as_of": as_of.isoformat(),
                "max_age_days": policy.price_max_age_days,
                "usable_until": until.isoformat(),
                "usable": usable,
            },
        }
        place = f"{path} (install {found.install_id})" if found else f"{path} (not created yet)"
        pinned = []
        if pin is not None:
            state = "match" if pin.version == current else "DIFFER: runs are refused"
            pinned = [f"Pinned      settings {pin.version[:12]}; this configuration's {state}"]
        line = _custody_line(found.custody) if found else None
        custody = [line] if line else []
        text = "\n".join(
            [
                f"Ledger      {place}{'; strict' if self.strict else ''}"
                + ("; bound" if found and found.bound else ""),
                f"Today       ${reserved} reserved of ${policy.max_estimated_cost_per_day_usd} "
                f"(UTC {utc_day(now)}); ${left} left",
                f"Active      {active} of {policy.max_active_runs} runs",
                f"Per run     at most ${policy.max_estimated_cost_per_run_usd} estimated",
                f"Prices      dated {as_of}, usable until {until}"
                + ("" if usable else " (STALE: runs are refused)"),
                *pinned,
                *custody,
            ]
        )
        self.show(data, text)
        return EXIT_OK


def _reason(reason: str | None) -> str | None:
    if reason is not None and not (0 < len(reason) <= 200 and reason.isprintable()):
        raise InvalidInput("usage", "--reason is up to 200 printable characters")
    return reason


def _custody_fields(custody: Custody) -> dict[str, Any]:
    """Whether this copy takes new runs, and since when and why, from its append-only record."""
    return {
        "state": custody.state,
        "since": None if custody.unix is None else _utc(custody.unix),
        "reason": custody.reason,
        "handover": custody.handover,
        "records": custody.records,
    }


def _custody_line(custody: Custody, changed: bool = False) -> str | None:
    """Only for a ledger that is not plainly active, or that just changed."""
    if custody.state == "active" and not changed:
        return None
    since = "" if custody.unix is None else f" since {_utc(custody.unix)}"
    why = f" ({clean_text(custody.reason)})" if custody.reason else ""
    meaning = {
        "active": ": takes new runs",
        "frozen": ": new runs are refused; its runs can still be settled",
        "retired": f", hand-over {custody.handover}: it takes no run and changes no run",
    }[custody.state]
    return f"Custody     {custody.state.upper()}{since}{why}{meaning}"


def _pin_fields(count: int, pin: Pin | None) -> dict[str, Any]:
    """The pin and how it got there, from the ledger's append-only record."""
    last = None
    if pin is not None:
        last = {
            "version": pin.version,
            "parts": pin.parts,
            "previous": pin.previous,
            "at": _utc(pin.unix),
            "tool_version": pin.tool_version,
            "reason": pin.reason,
        }
    return {"pinned_settings": pin and pin.version, "pins": count, "last_pin": last}


def main(
    arguments: list[str] | None = None,
    factory: ProviderFactory = google,
    clock: Clock | None = None,
) -> int:
    arguments = sys.argv[1:] if arguments is None else arguments
    as_json = "--json" in arguments
    mode = _mode(arguments)
    extra = ""
    try:
        options = build_parser().parse_args(arguments)
        extra = _config_option(options)
        app = App(options, factory, clock or Clock())
        code: int = getattr(app, options.command)()
        return code
    except BlueBoxError as error:
        if as_json:
            body: dict[str, Any] = {"code": error.code, "message": clean_text(error.message)}
            if isinstance(error, NotSubmitted):
                body["submitted"] = False
            if isinstance(error, JobNotCreated | Cancelled):
                body["job_created"] = False
            print(json.dumps({"schema_version": 1, "mode": mode, "error": body}, sort_keys=True))
        else:
            message = _with_options(clean_text(error.message), extra)
            print(f"blueboxctl: {error.code}: {message}", file=sys.stderr)
            if hint := _hint(error):
                print(f"blueboxctl: {_with_options(hint, extra)}", file=sys.stderr)
            command = arguments[0] if arguments else None
            if error.exit_code in _NOTHING_SENT and command in ("plan", "run"):
                print("blueboxctl: no cloud job was created", file=sys.stderr)
        return error.exit_code
    except KeyboardInterrupt:
        if arguments and arguments[0] == "backup":
            print(
                "blueboxctl: interrupted. "
                + _with_options("`blueboxctl budget` says whether the ledger was retired", extra)
                + "; if it was not, it is still the one in use, and a copy may be left at the "
                "path given: delete that copy",
                file=sys.stderr,
            )
            return EXIT_UNCERTAIN
        print(
            "blueboxctl: interrupted. A submitted run may still be active in the cloud; "
            + _with_options("check `blueboxctl list --active`", extra),
            file=sys.stderr,
        )
        return EXIT_UNCERTAIN
    except Exception as error:  # the last resort: a type, never a message or traceback
        text = f"internal error ({type(error).__name__})"
        if as_json:
            body = {"code": "internal_error", "message": text}
            print(json.dumps({"schema_version": 1, "mode": mode, "error": body}, sort_keys=True))
        print(f"blueboxctl: {text}", file=sys.stderr)
        if os.environ.get("BLUEBOX_DEBUG"):
            raise
        return EXIT_INTERNAL


if __name__ == "__main__":
    sys.exit(main())
