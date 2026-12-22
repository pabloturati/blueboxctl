"""What a run's ledger record says about it, read from the record alone.

Admission, ``budget``, ``list`` and the run report all use these rules, so that a caller never
has to combine the record's fields itself. Nothing here asks the provider or writes anything.
"""

from __future__ import annotations

from datetime import UTC, datetime
from typing import TYPE_CHECKING

from .config import SHUTDOWN_S

if TYPE_CHECKING:
    from .ledger import Record

# States in which compute might exist or still be created.
SLOT_STATES = ("prepared", "submitting", "submit_unknown", "pending", "running", "cancelling")
DONE_STATES = ("closed", "voided")

WATCH_SLACK_S = 120  # beyond the provider limit, before calling the state uncertain

_FINAL = ("succeeded", "failed", "cancelled")


def watch_limit(record: Record) -> float | None:
    """After this, the provider must have ended the run, even if it started late.

    A runner refuses to start the script after ``not_after``, and the provider stops a task at
    its own time limit, so no script of this run can run past this time. None if the record
    does not say (then nothing may be assumed).
    """
    not_after, timeout = record.data.get("not_after_unix"), record.data.get("provider_timeout_s")
    if not isinstance(not_after, int | float) or not isinstance(timeout, int | float):
        return None
    return float(not_after + timeout + SHUTDOWN_S + WATCH_SLACK_S)


def start_refused_since(record: Record) -> float | None:
    """When this tool first saw the provider report that the run's execution cannot start.

    None unless the last look still showed it so.
    """
    seen = (record.data.get("observed") or {}).get("start_refused_since")
    try:
        return datetime.fromisoformat(seen).timestamp() if isinstance(seen, str) else None
    except ValueError:
        return None


def nothing_sent(record: Record | None) -> bool:
    """True only if no upload and no create call for this run can have reached the provider.

    ``uploads`` is set to "possible" before the first upload. A record without it, from an
    older version, proves nothing.
    """
    if record is None:
        return True
    return record.state in ("prepared", "voided") and record.data.get("uploads") == "none"


def withdrawn(record: Record) -> bool:
    """Recorded as never started. `_withdraw` writes this only once the job was seen gone."""
    return bool((record.data.get("workload") or {}).get("category") == "start_refused")


def outlived(record: Record) -> bool:
    """Recorded as never started, yet its cleanup then found the execution still there."""
    return (
        withdrawn(record)
        and record.state in ("cleaning", "cleanup_failed")
        and record.data.get("cleanup", {}).get("reason") == "still_active"
    )


def cleanup_failed(record: Record) -> bool:
    return bool(record.data.get("cleanup", {}).get("status") == "failed")


def compute_state(record: Record) -> str:
    """Whether cloud compute may still exist for this run, from the ledger alone.

    ``not_started``: nothing was sent, or the provider never started the execution and its
    job was then deleted. ``unknown``: a create call may have reached the provider.
    ``may_be_active``: submitted and not yet seen to end; the provider still stops it at its
    own time limit, unless it reports that it cannot start it. ``ended``: the execution was
    seen to end (the job or files may remain until cleanup is verified). A provider's final
    state never changes, so an old observation of one is still true.

    This says nothing about the workload's result or the cleanup; both are reported apart.
    """
    data = record.data
    reason = data.get("cleanup", {}).get("reason")
    if reason == "still_active":
        return "may_be_active"
    if reason == "leftovers_found":
        return "unknown"
    workload, warnings = data.get("workload") or {}, data.get("warnings") or []
    if workload.get("category") == "never_confirmed":
        return "unknown"
    if workload.get("category") == "start_refused":
        return "not_started"  # written only once its job was seen to be gone
    if "provider_status_missing" in warnings and workload.get("category") != "launch_failed":
        seen = (data.get("observed") or {}).get("provider_state")
        return "ended" if seen in _FINAL else "unknown"
    if record.state in ("prepared", "voided"):
        return "not_started"
    if record.state in ("submitting", "submit_unknown"):
        return "unknown"
    seen = (data.get("observed") or {}).get("provider_state")
    if record.state in ("pending", "running", "cancelling"):
        return "ended" if seen in _FINAL else "may_be_active"
    # Later states are reached after the end, unless something was seen active again.
    return "ended" if seen is None or seen in _FINAL else "may_be_active"


def may_compute(record: Record) -> bool:
    """Whether a cancellation could still have something to stop."""
    return compute_state(record) in ("unknown", "may_be_active")


def held_until_settled(record: Record) -> bool:
    """Its cleanup found the execution still there: only a command that settles it frees it.

    Such an execution was seen active after the run was thought finished, and one that the
    provider never started may never end by itself, so no time limit applies.
    """
    reason = record.data.get("cleanup", {}).get("reason")
    return record.state not in DONE_STATES and reason == "still_active"


def holds_slot(record: Record, now: float) -> bool:
    """Whether the run counts against ``max_active_runs``. Admission and reports agree.

    Every run in a slot state does. So does every other run whose end was never seen
    (``compute_state`` ``unknown`` or ``may_be_active``), finished or not: for example a run
    held after its job was reported missing, or closed afterwards by an explicit discard, or a
    submission closed as never confirmed. One or a few "not found" answers do not prove that
    nothing runs. Such a run keeps its place until the provider's own time limit must have
    ended any script of it (``watch_limit``, by this computer's clock). A run whose cleanup
    found its execution still there keeps its place until a command settles it.

    A run seen to end, or for which no job was created, holds none.
    """
    if record.state in SLOT_STATES:
        return True
    if not may_compute(record):
        return False
    if held_until_settled(record):
        return True
    limit = watch_limit(record)
    return limit is None or now <= limit


def holds_slot_until(record: Record, now: float) -> str | None:
    """When a run that holds its place only for want of evidence stops holding it.

    None while it is in a slot state or held until settled, and once it holds no place.
    """
    if record.state in SLOT_STATES or held_until_settled(record) or not holds_slot(record, now):
        return None
    limit = watch_limit(record)
    return None if limit is None else datetime.fromtimestamp(limit, UTC).isoformat()


def phase(record: Record) -> str:
    """One word for what the run is and what a caller does next. Derived, never stored.

    ``compute_state`` stays beside it: ``phase`` never hides that compute is unknown.
    """
    state = record.state
    if state == "prepared":
        return "preparing"
    if state in ("submitting", "submit_unknown"):
        return "submission_unknown"
    if state == "voided":
        if cleanup_failed(record):
            return "cleanup_failed"
        cancelled = (record.data.get("workload") or {}).get("status") == "cancelled"
        return "closed" if cancelled else "not_submitted"
    if state in ("pending", "running", "cancelling"):
        return "start_refused" if start_refused_since(record) else "active"
    if outlived(record):
        return "start_refused"
    if state == "held":
        return "held"
    if state in ("collected", "cleaning"):
        return "cleaning"
    if state == "cleanup_failed":
        return "cleanup_failed"
    return "closed"


def settle_after(record: Record) -> str | None:
    """For a run whose start the provider refused: from when `cancel` may settle it."""
    if phase(record) != "start_refused":
        return None
    until = record.data.get("not_after_unix")
    if not isinstance(until, int | float):
        return None
    return datetime.fromtimestamp(until, UTC).isoformat()
