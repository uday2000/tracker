"""Slow down and then refuse repeated wrong guesses at the recovery key and the bootstrap token (#73).

Both secrets are long and random, so guessing them is hopeless, but nothing used to make a guesser
wait. Each guess that fails is counted twice, once against the caller's address and once against
everyone together (a guesser can change address; the total cannot be spread). After a few free
mistakes each further failure starts a wait that doubles, up to a cap. Until it is over, every
request is refused with `429` and a `Retry-After`, even one carrying the right secret, and the
secret is not checked at all (so a flood cannot also burn CPU on the key-derivation function).
Failures are forgotten after a quiet hour; a correct secret clears the record.

The counters live in memory, in the app object, so they are per process and start again when the
server restarts. `create_app()` holds an exclusive lock on `locks/web.lock` and refuses to start a
second web server or worker on the same data folder, so the limits cannot be split across workers;
the point is to stop online guessing against it, and restarting the server is not something a
guesser can do. The clock is injectable for tests.
"""

from __future__ import annotations

import time
from collections.abc import Callable
from dataclasses import dataclass
from threading import Lock

from fastapi import HTTPException, Request

Clock = Callable[[], float]

# Failures allowed per address before the first wait, and for everyone together.
PER_ADDRESS_FREE_FAILURES = 5
GLOBAL_FREE_FAILURES = 25
FIRST_WAIT_SECONDS = 30.0
MAX_WAIT_SECONDS = 15 * 60.0
FORGET_AFTER_SECONDS = 60 * 60.0
_MAX_TRACKED_ADDRESSES = 10_000
_GLOBAL_KEY = "*"
_MAX_BACKOFF_EXPONENT = 10


@dataclass(slots=True)
class _Record:
    failures: int = 0
    locked_until: float = 0.0
    last_failure: float | None = None


class BackoffLimiter:
    """Failure counts per key with a doubling wait once `free_failures` have been used."""

    def __init__(self, *, free_failures: int, clock: Clock) -> None:
        self.free_failures = free_failures
        self.clock = clock
        self._records: dict[str, _Record] = {}

    def _live(self, key: str, now: float) -> _Record | None:
        rec = self._records.get(key)
        if (
            rec is not None
            and rec.last_failure is not None
            and now - rec.last_failure > FORGET_AFTER_SECONDS
        ):
            del self._records[key]
            return None
        return rec

    def wait_for(self, key: str) -> float:
        """Seconds until `key` may try again; 0 if it may try now."""
        now = self.clock()
        rec = self._live(key, now)
        return max(0.0, rec.locked_until - now) if rec is not None else 0.0

    def record_failure(self, key: str) -> None:
        now = self.clock()
        rec = self._live(key, now)
        if rec is None:
            if len(self._records) >= _MAX_TRACKED_ADDRESSES:
                # Drop the record that has been quiet longest; a flood of fake addresses cannot grow memory.
                oldest = min(
                    self._records,
                    key=lambda k: (
                        self._records[k].last_failure
                        if self._records[k].last_failure is not None
                        else float("-inf")
                    ),
                )
                del self._records[oldest]
            rec = self._records[key] = _Record()
        rec.failures += 1
        rec.last_failure = now
        if rec.failures >= self.free_failures:
            # Cap the exponent too, so the wait calculation itself can never overflow for a long
            # sequence of failures; the wait is capped at MAX_WAIT_SECONDS anyway.
            exponent = min(rec.failures - self.free_failures, _MAX_BACKOFF_EXPONENT)
            wait = min(MAX_WAIT_SECONDS, FIRST_WAIT_SECONDS * 2**exponent)
            rec.locked_until = now + wait

    def clear(self, key: str) -> None:
        self._records.pop(key, None)


class AuthRateLimits:
    """The limits for each guessable secret, kept on `app.state.auth_limits`."""

    RECOVERY = "recovery"
    BOOTSTRAP = "bootstrap"
    LOGIN = "login"

    def __init__(self, clock: Clock = time.monotonic) -> None:
        self._lock = Lock()
        self._per_address: dict[str, BackoffLimiter] = {}
        self._everyone: dict[str, BackoffLimiter] = {}
        self._clock = clock
        for action in (self.RECOVERY, self.BOOTSTRAP, self.LOGIN):
            self._per_address[action] = BackoffLimiter(free_failures=PER_ADDRESS_FREE_FAILURES, clock=self._now)
            self._everyone[action] = BackoffLimiter(free_failures=GLOBAL_FREE_FAILURES, clock=self._now)

    def _now(self) -> float:
        return self._clock()

    def set_clock(self, clock: Clock) -> None:
        """Replace the time source (tests use a fixed, hand-advanced clock)."""
        self._clock = clock

    def retry_after(self, action: str, address: str) -> int:
        """Whole seconds the caller must wait; 0 if it may try now."""
        with self._lock:
            wait = max(
                self._per_address[action].wait_for(address),
                self._everyone[action].wait_for(_GLOBAL_KEY),
            )
        return 0 if wait <= 0 else max(1, int(wait + 0.999))

    def begin_attempt(self, action: str, address: str) -> int:
        """Check the wait and reserve the attempt as a failure in one locked step.

        Returns the number of seconds to wait if the address (or everyone) is locked (0 if the
        attempt may go ahead). Reserved attempts are cleared by `succeeded` on a correct secret, so
        concurrent guesses cannot all pass the check before the first slow verification finishes.
        """
        with self._lock:
            per_address = self._per_address[action]
            everyone = self._everyone[action]
            wait = max(per_address.wait_for(address), everyone.wait_for(_GLOBAL_KEY))
            if wait > 0:
                return max(1, int(wait + 0.999))
            per_address.record_failure(address)
            everyone.record_failure(_GLOBAL_KEY)
            return 0

    def failed(self, action: str, address: str) -> None:
        with self._lock:
            self._per_address[action].record_failure(address)
            self._everyone[action].record_failure(_GLOBAL_KEY)

    def succeeded(self, action: str, address: str) -> None:
        with self._lock:
            self._per_address[action].clear(address)
            self._everyone[action].clear(_GLOBAL_KEY)


def client_address(request: Request) -> str:
    return request.client.host if request.client else "unknown"


def auth_limits(request: Request) -> AuthRateLimits:
    return request.app.state.auth_limits


def _raise_limited(wait: int) -> None:
    raise HTTPException(
        status_code=429,
        detail=f"Too many failed attempts. Try again in {_describe(wait)}.",
        headers={"Retry-After": str(wait)},
    )


def reserve_attempt(request: Request, action: str) -> None:
    """Refuse with `429` if locked, otherwise count this attempt before the slow check runs."""
    wait = auth_limits(request).begin_attempt(action, client_address(request))
    if wait:
        _raise_limited(wait)


def refuse_if_limited(request: Request, action: str) -> None:
    """Raise `429` with `Retry-After` while the caller (or everyone) is in a wait."""
    wait = auth_limits(request).retry_after(action, client_address(request))
    if wait:
        _raise_limited(wait)


def _describe(seconds: int) -> str:
    if seconds < 90:
        return f"{seconds} seconds"
    return f"{(seconds + 59) // 60} minutes"
