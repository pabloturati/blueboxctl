"""Configuration, policy and request validation. Nothing here talks to a network."""

from __future__ import annotations

import hashlib
import json
import os
import re
import tomllib
from collections.abc import Sequence
from dataclasses import asdict, dataclass, fields
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Any

from .errors import InvalidInput, PolicyRefused

# Fixed limits. A policy file can raise a default, but never above these.
HARD_MAX_CPU = 4
HARD_MAX_TASKS = 32  # the default policy stops at 4; more needs an explicit configuration
HARD_MAX_TIMEOUT_S = 3600
HARD_MAX_MEMORY_MIB = 16 * 1024
# Limits on estimates, not on a bill. The daily one counts one ledger only.
HARD_MAX_RUN_USD = Decimal(5)
HARD_MAX_DAY_USD = Decimal(20)

MIB = 1024 * 1024
RUNNER_MARGIN_S = 30  # the provider limit is this much above the script limit
SHUTDOWN_S = 10  # SIGTERM to SIGKILL, documented and billed
# It was 60 s until the first live runs saw 18.5 to 89.7 s from execution creation to task
# start; the first 50 study jobs saw 11 to 97 s. Runs report their own start-up apart.
STARTUP_ALLOWANCE_S = 120
STARTUP_NOTE = (
    "a conservative planning assumption informed by measurements, "
    "not an observed maximum or a proven billing duration"
)
START_WINDOW_S = 900  # the runner refuses to start the script after this

# The script runs in a sandbox container whose only folders are two in-memory volumes.
# They share the task's memory, so a request must leave room for the script itself.
ISOLATION = "sandbox-template-1"
VOLUME_SLACK_MIB = 16
SCRIPT_MEMORY_MIB = 256

# vCPU -> (min MiB, max MiB), from the Cloud Run jobs CPU page, 2026-12-16.
CPU_MEMORY = {1: (512, 4096), 2: (512, 8192), 4: (2048, 16384)}

_PROJECT = re.compile(r"[a-z][a-z0-9-]{4,28}[a-z0-9]")
_REGION = re.compile(r"[a-z]+-[a-z]+[0-9]+")
_BUCKET = re.compile(r"[a-z0-9][a-z0-9_-]{1,61}[a-z0-9]")
_IDENTITY = re.compile(r"[a-z][a-z0-9-]{4,28}[a-z0-9]@[a-z][a-z0-9-]+\.iam\.gserviceaccount\.com")
_IMAGE = re.compile(r"[a-z0-9][a-z0-9._/-]*(:[A-Za-z0-9._-]+)?@sha256:[0-9a-f]{64}")
_FILENAME = re.compile(r"[A-Za-z0-9_][A-Za-z0-9._-]{0,99}")
_KEY = re.compile(r"[A-Za-z0-9._:-]{1,128}")
_DURATION = re.compile(r"([0-9]{1,9})(s|m|h)")
_MEMORY = re.compile(r"([0-9]{1,9})(Mi|Gi)")

# Opt-in access for the workload. Both are off unless the configuration turns them on.
# "none" is the sandbox's default: no outbound traffic at all. "internet" lets the script
# open connections; the runner still refuses to start it if the metadata server or the
# Google API address answers. See docs/threat-model.md.
NETWORKS = ("none", "internet")
# How a secret reaches the script. "script-user", the default: the sandbox's own part moves
# each value into a private folder (0700, files 0400) of the user that runs the script, and
# removes the shared copy before the script starts. "any-sandbox-user": the value stays in a
# file that every user in the sandbox can read (0444); meant only for a first live check with
# a made-up value, while the sandbox's users are not known. See docs/threat-model.md.
SECRET_DELIVERIES = ("script-user", "any-sandbox-user")
SCRIPT_USER, ANY_SANDBOX_USER = SECRET_DELIVERIES
# Secrets are named in the configuration, by reference, and requested by that name. A value
# is never accepted from a request, and never written by this tool.
MAX_SECRETS = 8
MAX_SECRET_BYTES = 64 * 1024  # Secret Manager's own limit for one version
SECRET_NAME = re.compile(r"[a-z]([a-z0-9-]{0,38}[a-z0-9])?")  # also part of a volume name
SECRET_ID = re.compile(r"[A-Za-z0-9_-]{1,255}")
# The caller's own labels, put on the job and kept in the ledger. Stricter than Google's
# rules: lowercase ASCII only. Names that this tool uses, or Google reserves, are refused.
MAX_LABELS = 8
LABEL_KEY = re.compile(r"[a-z][a-z0-9_-]{0,62}")
LABEL_VALUE = re.compile(r"[a-z0-9_-]{0,63}")
RESERVED_LABELS = ("bluebox", "managed-by", "goog", "run.googleapis", "cloud.googleapis")
# A pinned version, never "latest": the plan and the record must say which value it is.
_SECRET_REF = re.compile(r"projects/([^/]{1,64})/secrets/([^/]{1,255})/versions/([1-9][0-9]{0,9})")


@dataclass(frozen=True)
class Policy:
    max_cpu: int = 2
    max_memory_gib: int = 8
    max_tasks: int = 4
    max_active_runs: int = 2
    max_timeout_minutes: int = 60
    max_input_mib: int = 10
    max_output_mib: int = 50  # per task
    # Totals over the tasks of one run. The defaults are exactly what the limits above
    # allow together (4 tasks), so they only matter once a configuration raises something.
    max_total_vcpu: int = 8
    max_total_memory_gib: int = 32
    max_total_task_seconds: int = 4 * (HARD_MAX_TIMEOUT_S + RUNNER_MARGIN_S)
    max_total_output_mib: int = 200
    max_estimated_cost_per_run_usd: Decimal = Decimal("0.50")
    max_estimated_cost_per_day_usd: Decimal = Decimal("2.00")
    price_max_age_days: int = 30


_POLICY_CEILING: dict[str, int | Decimal] = {
    "max_cpu": HARD_MAX_CPU,
    "max_memory_gib": HARD_MAX_MEMORY_MIB // 1024,
    "max_tasks": HARD_MAX_TASKS,
    "max_active_runs": 10,
    "max_timeout_minutes": HARD_MAX_TIMEOUT_S // 60,
    "max_input_mib": 100,
    "max_output_mib": 200,
    "max_total_vcpu": 32,
    "max_total_memory_gib": 64,
    "max_total_task_seconds": 20_000,
    "max_total_output_mib": 800,
    "price_max_age_days": 30,
    "max_estimated_cost_per_run_usd": HARD_MAX_RUN_USD,
    "max_estimated_cost_per_day_usd": HARD_MAX_DAY_USD,
}


@dataclass(frozen=True)
class SecretRef:
    """A secret that the owner allows a request to name. A reference, never a value."""

    name: str  # what a request asks for, and the file name that the script reads
    project: str
    secret: str  # the secret's ID in Secret Manager
    version: str  # a pinned version number

    @property
    def reference(self) -> str:
        return f"projects/{self.project}/secrets/{self.secret}/versions/{self.version}"


@dataclass(frozen=True)
class Workload:
    """What the script may reach beyond its own files. The defaults reach nothing."""

    network: str = "none"
    secrets: tuple[SecretRef, ...] = ()
    secret_delivery: str = SCRIPT_USER

    def allowed(self, name: str) -> SecretRef | None:
        return next((item for item in self.secrets if item.name == name), None)


@dataclass(frozen=True)
class Config:
    project: str
    region: str
    bucket: str
    worker_identity: str
    image: str
    submitter_identity: str | None = None
    policy: Policy = Policy()
    workload: Workload = Workload()
    # Live commands refuse a missing ledger or a relative state folder, instead of starting
    # a new, empty budget. Also turned on by BLUEBOX_STRICT_STATE=1, which older versions
    # ignore; this key they refuse.
    strict_state: bool = False
    # Only with strict_state: the one state folder (absolute) and the one ledger (its install
    # ID) that this configuration may use. Not part of the pinned settings.
    state_path: str | None = None
    ledger_id: str | None = None
    simulated: bool = False  # never read from a file; see simulator/__init__.py


def _is_int(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def parse_usd(text: Any, name: str) -> Decimal:
    """A finite amount above zero. Rejects nan, infinity, signs and exponents."""
    if isinstance(text, bool) or not isinstance(text, str | int | float):
        raise InvalidInput("invalid_amount", f"{name} must be an amount in US dollars")
    raw = str(text)
    if not re.fullmatch(r"[0-9]+(\.[0-9]+)?", raw):
        raise InvalidInput("invalid_amount", f"{name} must be a plain positive amount, got {raw!r}")
    try:
        value = Decimal(raw)
    except InvalidOperation:  # pragma: no cover - the pattern above prevents it
        raise InvalidInput("invalid_amount", f"{name} is not a number") from None
    if value <= 0:
        raise InvalidInput("invalid_amount", f"{name} must be above zero")
    return value


def _policy(raw: Any) -> Policy:
    if not isinstance(raw, dict):
        raise InvalidInput("config_invalid", "[policy] must be a table")
    known = {f.name for f in fields(Policy)}
    if unknown := sorted(set(raw) - known):
        raise InvalidInput("config_unknown_key", f"unknown policy key: {', '.join(unknown)}")
    values: dict[str, Any] = {}
    for key, value in raw.items():
        if key.endswith("_usd"):
            value = parse_usd(value, key)
        elif not _is_int(value) or value < 1:
            raise InvalidInput("config_invalid", f"{key} must be a whole number of 1 or more")
        if value > _POLICY_CEILING[key]:
            raise InvalidInput(
                "config_above_fixed_limit", f"{key} cannot be above {_POLICY_CEILING[key]}"
            )
        values[key] = value
    policy = Policy(**values)
    if policy.max_tasks > Policy.max_tasks and policy.max_active_runs != 1:
        raise InvalidInput(
            "config_invalid",
            f"max_tasks above {Policy.max_tasks} needs max_active_runs = 1",
        )
    if policy.max_tasks * policy.max_active_runs > HARD_MAX_TASKS:
        raise InvalidInput(
            "config_above_fixed_limit",
            f"max_tasks x max_active_runs cannot be above {HARD_MAX_TASKS} active tasks",
        )
    return policy


def _secrets(raw: Any, project: str) -> tuple[SecretRef, ...]:
    """References only. No message repeats a value, in case a value was written by mistake."""
    if not isinstance(raw, dict):
        raise InvalidInput("config_invalid", "[workload.secrets] must be a table")
    if len(raw) > MAX_SECRETS:
        raise InvalidInput("config_above_fixed_limit", f"at most {MAX_SECRETS} secrets")
    found = []
    for name, value in sorted(raw.items()):
        if not SECRET_NAME.fullmatch(name):
            raise InvalidInput(
                "config_invalid",
                "a name in [workload.secrets] is not valid: use up to 40 lowercase letters, "
                "digits and hyphens, starting with a letter",
            )
        match = _SECRET_REF.fullmatch(value) if isinstance(value, str) else None
        if match is None or not SECRET_ID.fullmatch(match[2]):
            raise InvalidInput(
                "config_invalid",
                f"workload secret {name} must be a reference such as "
                "projects/PROJECT/secrets/SECRET/versions/3 (a version number, not latest)",
            )
        if match[1] != project:
            raise InvalidInput(
                "config_invalid", f"workload secret {name} must be in the project {project}"
            )
        found.append(SecretRef(name, match[1], match[2], match[3]))
    return tuple(found)


def _workload(raw: Any, project: str) -> Workload:
    """The owner's opt-in access for the script. Every key is refused unless known."""
    if not isinstance(raw, dict):
        raise InvalidInput("config_invalid", "[workload] must be a table")
    if unknown := sorted(set(raw) - {"network", "secrets", "secret_delivery"}):
        raise InvalidInput("config_unknown_key", f"unknown workload key: {', '.join(unknown)}")
    network = raw.get("network", "none")
    if network not in NETWORKS:
        raise InvalidInput(
            "config_invalid", f"workload network must be one of: {', '.join(NETWORKS)}"
        )
    delivery = raw.get("secret_delivery", SCRIPT_USER)
    if delivery not in SECRET_DELIVERIES:
        raise InvalidInput(
            "config_invalid",
            f"workload secret_delivery must be one of: {', '.join(SECRET_DELIVERIES)}",
        )
    return Workload(
        network=network,
        secrets=_secrets(raw.get("secrets", {}), project),
        secret_delivery=delivery,
    )


_INSTALL_ID = re.compile(r"[0-9a-f]{12}")


def _state_binding(raw: dict[str, Any]) -> dict[str, Any]:
    """state_path and ledger_id bind a strict configuration to its own ledger."""
    strict = raw.get("strict_state", False)
    if not isinstance(strict, bool):
        raise InvalidInput("config_invalid", "strict_state must be true or false")
    found: dict[str, Any] = {"strict_state": strict}
    if "state_path" in raw:
        path = raw["state_path"]
        if (
            not isinstance(path, str)
            or not path.startswith("/")
            or os.path.normpath(path) != path
            or not path.isprintable()
        ):
            raise InvalidInput(
                "config_invalid",
                "state_path must be an absolute, plain path to a folder, such as "
                "/srv/bluebox/state (no ~, no .., no trailing /)",
            )
        found["state_path"] = path
    if "ledger_id" in raw:
        if not isinstance(raw["ledger_id"], str) or not _INSTALL_ID.fullmatch(raw["ledger_id"]):
            raise InvalidInput(
                "config_invalid", "ledger_id must be a ledger's install ID: 12 of 0-9 and a-f"
            )
        found["ledger_id"] = raw["ledger_id"]
    if not strict and ("state_path" in found or "ledger_id" in found):
        raise InvalidInput("config_invalid", "state_path and ledger_id need strict_state = true")
    return found


def parse_config(raw: dict[str, Any]) -> Config:
    required = {"project", "region", "bucket", "worker_identity", "image"}
    known = required | {"schema_version", "submitter_identity", "policy", "workload"}
    known |= {"strict_state", "state_path", "ledger_id"}
    if unknown := sorted(set(raw) - known):
        raise InvalidInput("config_unknown_key", f"unknown config key: {', '.join(unknown)}")
    if not _is_int(raw.get("schema_version")) or raw["schema_version"] != 1:
        raise InvalidInput("config_invalid", "schema_version must be 1")
    if missing := sorted(required - set(raw)):
        raise InvalidInput("config_missing_key", f"missing config key: {', '.join(missing)}")
    patterns = {
        "project": _PROJECT,
        "region": _REGION,
        "bucket": _BUCKET,
        "worker_identity": _IDENTITY,
        "submitter_identity": _IDENTITY,
        "image": _IMAGE,
    }
    for key, pattern in patterns.items():
        if key not in raw:
            continue
        if not isinstance(raw[key], str) or not pattern.fullmatch(raw[key]):
            hint = " (pin it by digest: name:tag@sha256:...)" if key == "image" else ""
            raise InvalidInput("config_invalid", f"{key} is not valid{hint}")
    return Config(
        **{key: raw[key] for key in patterns if key in raw},
        policy=_policy(raw.get("policy", {})),
        workload=_workload(raw.get("workload", {}), raw["project"]),
        **_state_binding(raw),
    )


def load_config(path: Path) -> Config:
    try:
        with path.open("rb") as handle:
            raw = tomllib.load(handle)
    except FileNotFoundError:
        raise InvalidInput("config_not_found", f"no configuration at {path}") from None
    except (tomllib.TOMLDecodeError, UnicodeDecodeError) as error:
        raise InvalidInput("config_invalid", f"{path} is not valid TOML: {error}") from None
    except OSError as error:
        raise InvalidInput(
            "config_invalid", f"{path} cannot be read ({type(error).__name__})"
        ) from None
    return parse_config(raw)


def parse_duration(text: str) -> int:
    match = _DURATION.fullmatch(text)
    if not match:
        raise InvalidInput(
            "invalid_timeout", f"use a duration such as 90s or 10m, got {text[:40]!r}"
        )
    seconds = int(match[1]) * {"s": 1, "m": 60, "h": 3600}[match[2]]
    if seconds < 1:
        raise InvalidInput("invalid_timeout", "the timeout must be above zero")
    return seconds


def parse_memory(text: str) -> int:
    match = _MEMORY.fullmatch(text)
    if not match:
        raise InvalidInput("invalid_memory", f"use a size such as 512Mi or 2Gi, got {text[:40]!r}")
    return int(match[1]) * (1024 if match[2] == "Gi" else 1)


@dataclass(frozen=True)
class LocalFile:
    name: str
    data: bytes

    @property
    def sha256(self) -> str:
        return hashlib.sha256(self.data).hexdigest()


def read_local_file(path: Path, limit: int) -> LocalFile:
    """Read one named, regular file. No folders, links or odd names."""
    if path.is_symlink() or not path.is_file():
        raise InvalidInput("invalid_file", f"{path} is not a regular file")
    if not _FILENAME.fullmatch(path.name):
        raise InvalidInput("invalid_file", f"{path.name!r} has characters that are not supported")
    with path.open("rb") as handle:
        data = handle.read(limit + 1)
    if len(data) > limit:
        raise PolicyRefused("input_too_large", f"{path.name} is above the {limit} byte input limit")
    return LocalFile(path.name, data)


@dataclass(frozen=True)
class Request:
    """One validated request. Its hash identifies the work, not the attempt."""

    script: LocalFile
    inputs: tuple[LocalFile, ...]
    cpu: int
    memory_mib: int
    tasks: int
    timeout_s: int
    max_output_bytes: int
    key: str
    cost_limit: Decimal
    # Test-only: the runner stops enforcing its own limit, so the provider must.
    provider_stop_test: bool = False
    network: str = "none"  # from the configuration's [workload], never from the request
    secrets: tuple[SecretRef, ...] = ()  # named by the request, allowed by the configuration
    labels: tuple[tuple[str, str], ...] = ()  # the caller's, sorted; never read by this tool
    # From the configuration's [workload]; only means something with secrets.
    secret_delivery: str = SCRIPT_USER

    @property
    def provider_timeout_s(self) -> int:
        return self.timeout_s + RUNNER_MARGIN_S

    @property
    def input_volume_mib(self) -> int:
        size = len(self.script.data) + sum(len(item.data) for item in self.inputs)
        size += len(self.secrets) * MAX_SECRET_BYTES  # the runner copies them there
        return -(-size // MIB) + VOLUME_SLACK_MIB

    @property
    def work_volume_mib(self) -> int:
        """Slightly above the output limit: the runner reports it first, the volume caps it."""
        return -(-self.max_output_bytes // MIB) + VOLUME_SLACK_MIB

    def spec_hash(self, config: Config) -> str:
        identity = {
            "isolation": ISOLATION,
            "project": config.project,
            "region": config.region,
            "bucket": config.bucket,
            "image": config.image,
            "worker_identity": config.worker_identity,
            "script": [self.script.name, self.script.sha256],
            "inputs": [[item.name, item.sha256] for item in self.inputs],
            "cpu": self.cpu,
            "memory_mib": self.memory_mib,
            "tasks": self.tasks,
            "timeout_s": self.timeout_s,
            "max_output_bytes": self.max_output_bytes,
            "provider_stop_test": self.provider_stop_test,
        }
        # Only when it is not the default, so that the hash of every earlier kind of request
        # stays exactly what it was.
        if self.network != "none":
            identity["network"] = self.network
        if self.secrets:
            identity["secrets"] = [[item.name, item.reference] for item in self.secrets]
            if self.secret_delivery != SCRIPT_USER:
                identity["secret_delivery"] = self.secret_delivery
        if self.labels:  # the same key with other labels is another request
            identity["labels"] = [list(item) for item in self.labels]
        text = json.dumps(identity, sort_keys=True, separators=(",", ":"))
        return hashlib.sha256(text.encode()).hexdigest()


def parse_labels(items: Sequence[str]) -> tuple[tuple[str, str], ...]:
    """``key=value`` pairs for the caller's own bookkeeping. The value may be empty."""
    if len(items) > MAX_LABELS:
        raise InvalidInput("too_many_labels", f"at most {MAX_LABELS} labels")
    found: dict[str, str] = {}
    for item in items:
        key, equals, value = item.partition("=")
        if not equals or not LABEL_KEY.fullmatch(key) or not LABEL_VALUE.fullmatch(value):
            raise InvalidInput(
                "invalid_label",
                "a label is KEY=VALUE: a key of up to 63 lowercase letters, digits, '_' and "
                "'-', starting with a letter, and a value of up to 63 of the same",
            )
        if key.startswith(RESERVED_LABELS):
            raise InvalidInput("reserved_label", f"the label {key} is reserved")
        if key in found:
            raise InvalidInput("duplicate_label", f"the label {key} is given twice")
        found[key] = value
    return tuple(sorted(found.items()))


def choose_secrets(config: Config, names: Sequence[str]) -> tuple[SecretRef, ...]:
    """Only names that the configuration lists. A refusal never repeats what was asked for:
    it could be a value given by mistake."""
    chosen = []
    for name in names:
        found = config.workload.allowed(name)
        if found is None:
            raise PolicyRefused(
                "secret_not_allowed",
                "a requested secret is not named in the configuration's [workload.secrets]; "
                "a request can only name secrets listed there, never give a value",
            )
        chosen.append(found)
    if len({item.name for item in chosen}) != len(chosen):
        raise InvalidInput("duplicate_secret", "the same secret is requested twice")
    return tuple(sorted(chosen, key=lambda item: item.name))


def run_totals(request: Request) -> dict[str, int]:
    """What all tasks of one run may use together. Every task runs at the same time."""
    return {
        "vcpu": request.tasks * request.cpu,
        "memory_mib": request.tasks * request.memory_mib,
        # The provider's limit per task, without the estimate's shutdown and start-up time.
        "task_seconds": request.tasks * request.provider_timeout_s,
        "output_bytes": request.tasks * request.max_output_bytes,
    }


def check_totals(policy: Policy, request: Request) -> None:
    """Refuse a run whose tasks are each allowed but together are too large."""
    totals = run_totals(request)
    for key, value, limit, unit in (
        ("max_total_vcpu", totals["vcpu"], policy.max_total_vcpu, "vCPU"),
        (
            "max_total_memory_gib",
            totals["memory_mib"],
            policy.max_total_memory_gib * 1024,
            "MiB of memory",
        ),
        (
            "max_total_task_seconds",
            totals["task_seconds"],
            policy.max_total_task_seconds,
            "task-seconds",
        ),
        (
            "max_total_output_mib",
            totals["output_bytes"],
            policy.max_total_output_mib * MIB,
            "bytes of output",
        ),
    ):
        if value > limit:
            raise PolicyRefused(
                "above_policy",
                f"{request.tasks} tasks together need {value} {unit}, "
                f"above the limit {limit} ({key})",
            )


def build_request(
    config: Config,
    script: Path | LocalFile,
    *,
    inputs: list[Path],
    timeout: str,
    cpu: int,
    memory: str,
    tasks: int,
    key: str,
    max_estimated_cost: str | None = None,
    provider_stop_test: bool = False,
    secrets: Sequence[str] = (),
    labels: Sequence[str] = (),
) -> Request:
    """Validate everything that can be checked before a price or a provider is needed."""
    policy = config.policy
    timeout_s = parse_duration(timeout)
    memory_mib = parse_memory(memory)
    if not _KEY.fullmatch(key):
        raise InvalidInput("invalid_key", "the idempotency key has unsupported characters")
    if cpu < 1 or tasks < 1:
        raise InvalidInput("invalid_size", "cpu and tasks must be 1 or more")

    cost_limit = policy.max_estimated_cost_per_run_usd
    if max_estimated_cost is not None:
        asked = parse_usd(max_estimated_cost, "--max-estimated-cost")
        if asked > cost_limit:
            raise PolicyRefused(
                "cost_limit_loosened",
                f"--max-estimated-cost ${asked} is above the policy limit ${cost_limit}",
            )
        cost_limit = asked

    for name, value, limit in (
        ("cpu", cpu, policy.max_cpu),
        ("tasks", tasks, policy.max_tasks),
        ("memory (MiB)", memory_mib, policy.max_memory_gib * 1024),
        ("timeout (seconds)", timeout_s, policy.max_timeout_minutes * 60),
    ):
        if value > limit:
            raise PolicyRefused("above_policy", f"{name} {value} is above the limit {limit}")
    if cpu not in CPU_MEMORY:
        raise InvalidInput("invalid_size", f"cpu must be one of {sorted(CPU_MEMORY)}")
    low, high = CPU_MEMORY[cpu]
    if not low <= memory_mib <= high:
        raise InvalidInput(
            "invalid_size", f"{cpu} vCPU needs between {low} and {high} MiB of memory"
        )

    limit = policy.max_input_mib * 1024 * 1024
    script_file = script if isinstance(script, LocalFile) else read_local_file(script, limit)
    input_files = tuple(read_local_file(path, limit) for path in inputs)
    if len({item.name for item in input_files}) != len(input_files):
        raise InvalidInput("duplicate_input", "two inputs have the same file name")
    if len(script_file.data) + sum(len(item.data) for item in input_files) > limit:
        raise PolicyRefused("input_too_large", f"inputs are above {policy.max_input_mib} MiB")

    chosen = choose_secrets(config, secrets)
    request = Request(
        script=script_file,
        inputs=input_files,
        cpu=cpu,
        memory_mib=memory_mib,
        tasks=tasks,
        timeout_s=timeout_s,
        max_output_bytes=policy.max_output_mib * 1024 * 1024,
        key=key,
        cost_limit=cost_limit,
        provider_stop_test=provider_stop_test,
        network=config.workload.network,
        secrets=chosen,
        labels=parse_labels(labels),
        # Without secrets there is nothing to deliver, so the job stays as it was.
        secret_delivery=config.workload.secret_delivery if chosen else SCRIPT_USER,
    )
    check_totals(policy, request)
    needed = request.input_volume_mib + request.work_volume_mib + SCRIPT_MEMORY_MIB
    if needed > memory_mib:
        raise InvalidInput(
            "invalid_size",
            f"inputs and outputs are held in memory; these limits need {needed} MiB or more",
        )
    return request


def policy_version(policy: Policy) -> str:
    text = json.dumps(asdict(policy), sort_keys=True, default=str)
    return hashlib.sha256(text.encode()).hexdigest()[:12]


def _digest(value: Any) -> str:
    text = json.dumps(value, sort_keys=True, separators=(",", ":"), default=str)
    return hashlib.sha256(text.encode()).hexdigest()


def owner_settings(config: Config) -> dict[str, Any]:
    """Everything the owner sets that bounds cost or access, and so what a pin holds still.

    Where the ledger is (strict_state, state_path, ledger_id) is left out: that binds the
    configuration to the ledger, the other way round.
    """
    workload = config.workload
    return {
        "policy": asdict(config.policy),
        "workload": {
            "network": workload.network,
            "secrets": [[item.name, item.reference] for item in workload.secrets],
            "secret_delivery": workload.secret_delivery,
        },
        "provider": {
            "project": config.project,
            "region": config.region,
            "bucket": config.bucket,
            "image": config.image,
            "worker_identity": config.worker_identity,
            "submitter_identity": config.submitter_identity,
        },
    }


def settings_parts(config: Config) -> dict[str, str]:
    """One short version per part, to say which part changed. The [policy] part is the same
    policy_version that runs and reports carry."""
    parts = {name: _digest(value)[:12] for name, value in owner_settings(config).items()}
    return parts | {"policy": policy_version(config.policy)}


def settings_version(config: Config) -> str:
    return _digest(owner_settings(config))
