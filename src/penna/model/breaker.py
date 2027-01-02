"""Circuit breaker state machine and failover error classification for model nodes."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass

import httpx

from penna.config.defaults import float_constant, int_constant
from penna.model.client import ModelContentError, ModelHTTPError


class _UnsetToken:
    """Sentinel distinguishing administrative zero-argument calls from explicit tickets."""


_UNSET = _UnsetToken()


@dataclass(frozen=True, slots=True)
class BreakerTicket:
    """Seqcount ticket issued by `CircuitBreaker.begin()` for one request attempt."""

    generation: int
    is_trial: bool
    admitted: bool


def is_failover_error(exc: BaseException) -> bool:
    """Return True when `exc` represents a transient endpoint error eligible for failover."""
    if isinstance(exc, ModelContentError):
        return False
    status = getattr(exc, "status_code", None)
    if status in (500, 502, 503, 504, 529):
        return True
    if isinstance(exc, ModelHTTPError) and status == 0:
        return True
    if isinstance(exc, (httpx.RemoteProtocolError, httpx.ReadError)):
        return True
    name = type(exc).__name__.lower()
    if any(k in name for k in ("connect", "timeout", "unreachable")):
        return True
    msg = str(exc).lower()
    return any(k in msg for k in ("connection error", "connection refused", "timed out", "service unavailable"))


class CircuitBreaker:
    """Per-node circuit breaker with seqcount generation tickets for state transitions."""

    def __init__(self, clock: Callable[[], float]) -> None:
        self.clock = clock
        self.failures = 0
        self.opened_at: float | None = None
        self.generation = 0
        self._trial_gen: int | None = None

    @property
    def trial_in_flight(self) -> bool:
        """Whether a half-open trial probe currently holds the breaker's trial slot."""
        return self._trial_gen is not None

    def state(self) -> str:
        """Return `'closed'`, `'open'`, or `'half-open'` according to `clock`."""
        if self.opened_at is None:
            return "closed"
        return "open" if self.clock() - self.opened_at < float_constant("MODEL_BREAKER_COOLDOWN_S") else "half-open"

    def retry_in(self) -> float:
        """Seconds remaining until an open breaker transitions to half-open."""
        if self.opened_at is None:
            return 0.0
        return max(0.0, float_constant("MODEL_BREAKER_COOLDOWN_S") - (self.clock() - self.opened_at))

    def usable(self) -> bool:
        """Return True when requests may be sent to this node without contending for an active trial."""
        state = self.state()
        return state == "closed" or (state == "half-open" and self._trial_gen is None)

    def begin(self, *, allow_open: bool = False) -> BreakerTicket:
        """Issue a seqcount ticket for one request attempt.

        - In `closed`, admits at the current generation (`is_trial=False`).
        - In `half-open`, admits only the first caller as the single trial (`is_trial=True`).
        - In `open`, returns `admitted=False` unless `allow_open=True` (all-open forced fallback).
        """
        st = self.state()
        if st == "closed":
            return BreakerTicket(generation=self.generation, is_trial=False, admitted=True)
        if st == "half-open":
            if self._trial_gen is not None:
                return BreakerTicket(generation=self.generation, is_trial=False, admitted=False)
            self.generation += 1
            self._trial_gen = self.generation
            return BreakerTicket(generation=self.generation, is_trial=True, admitted=True)
        # state == "open"
        if allow_open and self._trial_gen is None:
            return BreakerTicket(generation=self.generation, is_trial=False, admitted=True)
        return BreakerTicket(generation=self.generation, is_trial=False, admitted=False)

    def _accepts(self, ticket: BreakerTicket | _UnsetToken) -> bool:
        if isinstance(ticket, _UnsetToken):
            return True
        if not ticket.admitted or ticket.generation != self.generation:
            return False
        if ticket.is_trial:
            return self._trial_gen == ticket.generation
        return self._trial_gen is None

    def release(self, ticket: BreakerTicket | _UnsetToken = _UNSET) -> None:
        """Release the half-open trial slot without altering breaker failure state."""
        if isinstance(ticket, _UnsetToken):
            self._trial_gen = None
            self.generation += 1
            return
        if ticket.admitted and ticket.is_trial and self._trial_gen == ticket.generation:
            self._trial_gen = None
            self.generation += 1

    def success(self, ticket: BreakerTicket | _UnsetToken = _UNSET) -> bool:
        """Record a successful response; return True when recovering from open or half-open."""
        if not self._accepts(ticket):
            return False
        recovered = self.opened_at is not None
        self.failures = 0
        self.opened_at = None
        self._trial_gen = None
        self.generation += 1
        return recovered

    def failure(self, ticket: BreakerTicket | _UnsetToken = _UNSET) -> bool:
        """Record a failover-eligible failure; return True when newly opening the breaker."""
        if not self._accepts(ticket):
            return False
        was_open = self.opened_at is not None
        is_admin = isinstance(ticket, _UnsetToken)
        is_trial = isinstance(ticket, BreakerTicket) and ticket.is_trial
        self._trial_gen = None
        self.failures += 1
        if was_open:
            self.opened_at = self.clock()
            self.generation += 1
            return False
        if self.failures >= int_constant("MODEL_BREAKER_FAILURES"):
            self.opened_at = self.clock()
            self.generation += 1
            return True
        if is_admin or is_trial:
            self.generation += 1
        return False
