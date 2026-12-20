"""The price table and the upper estimate. Pure functions; no provider calls.

The result is a planning estimate, not a maximum bill. What it cannot bound is
listed in ``UNBOUNDED`` and shown to the user every time.
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from datetime import date
from decimal import Decimal
from importlib import resources
from typing import Any

from .config import SHUTDOWN_S, STARTUP_ALLOWANCE_S, STARTUP_NOTE, Request
from .errors import PolicyRefused, PriceUnavailable

MIN_BILLED_S = 60
GIB = Decimal(1024**3)
RETENTION_DAYS = 3  # the 2-day lifecycle rule plus a day for asynchronous deletion
CLASS_A_PER_TASK = 200  # planning allowance: uploads, listings and mount traffic
CLASS_B_PER_TASK = 1000

UNBOUNDED = (
    "internet traffic, if the provider's sandbox (Preview) does not block it",
    "log entries: the script's own (at most 10,000 lines and 1 MiB per task), and the lines "
    "the provider writes about the sandbox",
    "use of the project outside this tool",
)
# Replaces the first line above when the configuration lets the script reach the internet.
EGRESS_UNBOUNDED = (
    "internet traffic of the script: this configuration lets it reach the internet, and "
    "nothing limits or counts that traffic"
)
# Added when a request names secrets. Small, but not in the packaged price table.
SECRETS_UNBOUNDED = (
    "Secret Manager: one read of each requested secret per task, and the stored versions"
)


@dataclass(frozen=True)
class Prices:
    as_of: date
    vcpu_second: Decimal
    gib_second: Decimal
    storage_gib_month: Decimal
    class_a_per_1000: Decimal
    class_b_per_1000: Decimal
    internet_out_gib: Decimal


@dataclass(frozen=True)
class Estimate:
    billed_seconds_per_task: int
    compute: Decimal
    storage: Decimal
    operations: Decimal
    download: Decimal
    prices_as_of: date
    not_bounded: tuple[str, ...] = UNBOUNDED

    @property
    def ancillary(self) -> Decimal:
        return self.storage + self.operations + self.download

    @property
    def total(self) -> Decimal:
        return self.compute + self.ancillary

    def to_json(self) -> dict[str, Any]:
        return {
            "compute_upper_usd": str(self.compute),
            "ancillary_usd": str(self.ancillary),
            "total_usd": str(self.total),
            "breakdown_usd": {
                "storage": str(self.storage),
                "operations": str(self.operations),
                "download": str(self.download),
            },
            "billed_seconds_per_task": self.billed_seconds_per_task,
            "prices_as_of": self.prices_as_of.isoformat(),
            "is_maximum_bill": False,
            "not_bounded": list(self.not_bounded),
            "assumptions": [
                f"{STARTUP_ALLOWANCE_S} s start-up allowance per task: {STARTUP_NOTE}",
                f"{SHUTDOWN_S} s provider shutdown",
                "one attempt per task",
                "outputs downloaded once at their size limit",
                "free tier and credits ignored",
            ],
        }


def packaged_table() -> dict[str, Any]:
    text = resources.files("blueboxctl").joinpath("prices.json").read_text("utf-8")
    table: dict[str, Any] = json.loads(text)
    return table


def load_prices(table: dict[str, Any], region: str, today: date, max_age_days: int) -> Prices:
    """Missing, stale, future-dated or malformed prices all block the run."""
    if region not in table.get("regions", {}):
        raise PriceUnavailable("price_missing", f"no price for region {region}")
    try:
        as_of = date.fromisoformat(table["as_of"])
        row = {name: Decimal(value) for name, value in table["regions"][region].items()}
        prices = Prices(as_of=as_of, **row)
        valid = all(value.is_finite() and value > 0 for value in row.values())
    except (KeyError, TypeError, ValueError, ArithmeticError):
        raise PriceUnavailable("price_invalid", "the price table is malformed") from None
    if not valid:
        raise PriceUnavailable("price_invalid", "the price table has an unusable rate")
    age = (today - as_of).days
    if age > max_age_days or age < -1:  # one day of slack for time zones
        raise PriceUnavailable(
            "price_stale", f"prices are dated {as_of}; the limit is {max_age_days} days"
        )
    return prices


def estimate(request: Request, prices: Prices) -> Estimate:
    seconds = max(MIN_BILLED_S, request.provider_timeout_s + SHUTDOWN_S + STARTUP_ALLOWANCE_S)
    tasks = Decimal(request.tasks)
    memory_gib = Decimal(request.memory_mib) / 1024
    rate = request.cpu * prices.vcpu_second + memory_gib * prices.gib_second
    outputs = tasks * request.max_output_bytes / GIB
    inputs = (
        Decimal(len(request.script.data) + sum(len(item.data) for item in request.inputs)) / GIB
    )
    cent_fraction = Decimal("0.000001")
    unbounded: tuple[str, ...] = UNBOUNDED
    if request.network == "internet":
        unbounded = (EGRESS_UNBOUNDED, *UNBOUNDED[1:])
    if request.secrets:
        unbounded = (*unbounded, SECRETS_UNBOUNDED)
    return Estimate(
        billed_seconds_per_task=seconds,
        compute=(tasks * seconds * rate).quantize(cent_fraction),
        storage=((outputs + inputs) * prices.storage_gib_month * RETENTION_DAYS / 30).quantize(
            cent_fraction
        ),
        operations=(
            tasks * CLASS_A_PER_TASK * prices.class_a_per_1000 / 1000
            + tasks * CLASS_B_PER_TASK * prices.class_b_per_1000 / 1000
        ).quantize(cent_fraction),
        download=(outputs * prices.internet_out_gib).quantize(cent_fraction),
        prices_as_of=prices.as_of,
        not_bounded=unbounded,
    )


def check_run_limit(request: Request, result: Estimate) -> None:
    if result.total > request.cost_limit:
        raise PolicyRefused(
            "estimate_above_limit",
            f"the estimate ${result.total} is above the limit ${request.cost_limit}",
        )
