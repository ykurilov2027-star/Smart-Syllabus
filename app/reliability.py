from collections import deque
from dataclasses import dataclass
import random
import threading
import time

from app.telemetry import log_event


@dataclass
class RateLimitResult:
    allowed: bool
    retry_after_s: int


class ClientRateLimiter:
    _MAX_TRACKED_OWNERS = 1000

    def __init__(self, limit: int, window_s: float) -> None:
        self.limit = limit
        self.window_s = window_s
        self._hits: dict[str, deque[float]] = {}
        self._lock = threading.Lock()

    def check(self, owner: str) -> RateLimitResult:
        now = time.monotonic()
        with self._lock:
            cutoff = now - self.window_s
            if len(self._hits) > self._MAX_TRACKED_OWNERS:
                stale = [
                    key
                    for key, timestamps in self._hits.items()
                    if not timestamps or timestamps[-1] <= cutoff
                ]
                for key in stale:
                    del self._hits[key]
            hits = self._hits.setdefault(owner, deque())
            while hits and hits[0] <= cutoff:
                hits.popleft()
            if len(hits) >= self.limit:
                retry_after = max(1, int(hits[0] + self.window_s - now))
                return RateLimitResult(False, retry_after)
            hits.append(now)
            return RateLimitResult(True, 0)


class ProviderSemaphore:
    def __init__(self, max_concurrency: int, acquire_timeout_s: float) -> None:
        self._semaphore = threading.BoundedSemaphore(max_concurrency)
        self.acquire_timeout_s = acquire_timeout_s

    def acquire(self) -> bool:
        return self._semaphore.acquire(timeout=self.acquire_timeout_s)

    def release(self) -> None:
        self._semaphore.release()


class CircuitBreaker:
    def __init__(
        self,
        threshold: int,
        window_s: float,
        recovery_s: float,
        log_request_id: str = "system",
    ) -> None:
        self.threshold = threshold
        self.window_s = window_s
        self.recovery_s = recovery_s
        self.log_request_id = log_request_id
        self.state = "closed"
        self._failures: deque[float] = deque()
        self._opened_at = 0.0
        self._half_open_in_flight = False
        self._lock = threading.Lock()

    def allow_request(self) -> bool:
        now = time.monotonic()
        with self._lock:
            if self.state == "open":
                if now - self._opened_at >= self.recovery_s:
                    self._transition("half_open")
                    self._half_open_in_flight = True
                    return True
                return False
            if self.state == "half_open":
                if self._half_open_in_flight:
                    return False
                self._half_open_in_flight = True
                return True
            return True

    def record_success(self) -> None:
        with self._lock:
            if self.state == "half_open":
                self._half_open_in_flight = False
                self._failures.clear()
                self._transition("closed")
            elif self.state == "closed":
                cutoff = time.monotonic() - self.window_s
                while self._failures and self._failures[0] <= cutoff:
                    self._failures.popleft()

    def record_failure(self, kind: str) -> None:
        if kind not in {"timeout", "unavailable", "rate_limit"}:
            return
        now = time.monotonic()
        with self._lock:
            if self.state == "half_open":
                self._half_open_in_flight = False
                self._opened_at = now
                self._transition("open")
                return
            cutoff = now - self.window_s
            while self._failures and self._failures[0] <= cutoff:
                self._failures.popleft()
            self._failures.append(now)
            if len(self._failures) >= self.threshold:
                self._opened_at = now
                self._transition("open")

    def snapshot(self) -> str:
        with self._lock:
            return self.state

    def _transition(self, state: str) -> None:
        previous = self.state
        self.state = state
        if previous != state:
            log_event(
                self.log_request_id,
                "circuit_breaker",
                "Circuit breaker state changed",
                status="warning",
                kind=f"{previous}_to_{state}",
            )


def retry_delay_seconds(
    retry_index: int,
    retry_after_s: int | None,
    base_s: float = 0.25,
    maximum_s: float = 8.0,
) -> float:
    if retry_after_s is not None:
        return float(min(maximum_s, max(0, retry_after_s)))
    exponential = min(maximum_s, base_s * (2 ** max(0, retry_index)))
    return exponential * (0.75 + random.random() * 0.5)
