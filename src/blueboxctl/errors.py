"""Errors and exit codes. Every expected failure carries a stable code."""

from __future__ import annotations

EXIT_OK = 0
EXIT_INTERNAL = 1
EXIT_INVALID = 2
EXIT_REFUSED = 3
EXIT_PRICE = 4
EXIT_NOT_FOUND = 5
EXIT_NOT_SUBMITTED = 6
EXIT_WORKLOAD_FAILED = 10
EXIT_TIMED_OUT = 11
EXIT_CANCELLED = 12
EXIT_UNCERTAIN = 20
EXIT_CLEANUP = 30


class BlueBoxError(Exception):
    """An expected failure: a stable code, an exit code and a plain message."""

    exit_code = EXIT_INTERNAL

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code
        self.message = message


class InvalidInput(BlueBoxError):
    exit_code = EXIT_INVALID


class PolicyRefused(BlueBoxError):
    exit_code = EXIT_REFUSED


class PriceUnavailable(BlueBoxError):
    exit_code = EXIT_PRICE


class RunNotFound(BlueBoxError):
    exit_code = EXIT_NOT_FOUND


class NotSubmitted(BlueBoxError):
    """Nothing was uploaded and no create call was sent, so the request can be repeated."""

    exit_code = EXIT_NOT_SUBMITTED


class Cancelled(BlueBoxError):
    """Cancelled before a job was created."""

    exit_code = EXIT_CANCELLED


class CancelledWithLeftovers(Cancelled):
    """The same, but uploaded files could not be deleted."""

    exit_code = EXIT_CLEANUP


class Uncertain(BlueBoxError):
    """The real state is unknown. Nothing may be re-submitted."""

    exit_code = EXIT_UNCERTAIN


class StartRefused(Uncertain):
    """The provider has not started the run's execution, and says that it cannot.

    The script has not run, and the provider does not end such an execution by itself.
    ``cancel_refused`` is true when the evidence is a cancellation that the provider refused
    because of the execution's state, rather than the execution's own failed condition.
    """

    def __init__(self, code: str, message: str, *, cancel_refused: bool = False) -> None:
        super().__init__(code, message)
        self.cancel_refused = cancel_refused


class ProviderError(BlueBoxError):
    """The provider definitely did not do what was asked."""


class StateRefused(ProviderError):
    """A definite refusal because of the resource's current state (FailedPrecondition).

    The code and message are those of any other refusal; only the type tells them apart.
    """


class ProviderAuthError(ProviderError):
    """The call was refused, or never sent, because of credentials."""

    exit_code = EXIT_UNCERTAIN


class ProviderAmbiguous(ProviderError):
    """Timeout or server error: the request may or may not have been applied."""

    exit_code = EXIT_UNCERTAIN


class JobNotCreated(ProviderError):
    """No job exists for this request, but files may have been uploaded."""

    exit_code = EXIT_UNCERTAIN


class AlreadyExists(ProviderError):
    """The provider already holds a resource with this exact name."""
