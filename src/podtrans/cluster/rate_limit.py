"""Per-backend concurrency limits and circuit breaking.

Workers acquire a slot before calling ASR / translate / TTS so horizontal
scale-out cannot stampede an upstream provider. A circuit opens after
consecutive failures and fails fast until a cooldown elapses.
"""
from __future__ import annotations

import threading
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager


class CircuitOpen(Exception):
    def __init__(self, backend: str, retry_after: float):
        self.backend = backend
        self.retry_after = retry_after
        super().__init__(
            f"circuit open for {backend}; retry after {retry_after:.2f}s"
        )


class TokenBucket:
    def __init__(self, rate_per_sec: float, burst: float):
        self.rate = max(rate_per_sec, 0.001)
        self.burst = max(burst, 1.0)
        self.tokens = self.burst
        self.updated = time.monotonic()
        self._lock = threading.Lock()

    def acquire(self, timeout: float = 30.0) -> bool:
        deadline = time.monotonic() + timeout
        while True:
            with self._lock:
                now = time.monotonic()
                elapsed = now - self.updated
                self.tokens = min(self.burst, self.tokens + elapsed * self.rate)
                self.updated = now
                if self.tokens >= 1.0:
                    self.tokens -= 1.0
                    return True
            if time.monotonic() >= deadline:
                return False
            time.sleep(0.01)


class CircuitBreaker:
    def __init__(
        self,
        fail_threshold: int = 5,
        reset_sec: float = 15.0,
        clock: Callable[[], float] | None = None,
    ):
        self.fail_threshold = max(fail_threshold, 1)
        self.reset_sec = reset_sec
        self.clock = clock or time.monotonic
        self.failures = 0
        self.state = "closed"  # closed | open | half_open
        self.opened_at = 0.0
        self._lock = threading.Lock()

    def allow(self) -> bool:
        with self._lock:
            if self.state == "closed":
                return True
            if self.state == "open":
                if self.clock() - self.opened_at >= self.reset_sec:
                    self.state = "half_open"
                    return True
                return False
            return True  # half_open: probe

    def success(self) -> None:
        with self._lock:
            self.failures = 0
            self.state = "closed"

    def failure(self) -> None:
        with self._lock:
            self.failures += 1
            if self.state == "half_open" or self.failures >= self.fail_threshold:
                self.state = "open"
                self.opened_at = self.clock()

    def retry_after(self) -> float:
        with self._lock:
            if self.state != "open":
                return 0.0
            remain = self.reset_sec - (self.clock() - self.opened_at)
            return max(remain, 0.0)


class BackendGuard:
    """Concurrency semaphore + token bucket + circuit breaker per backend."""

    def __init__(
        self,
        name: str,
        concurrency: int = 2,
        rate_per_sec: float = 8.0,
        burst: float = 8.0,
        fail_threshold: int = 5,
        reset_sec: float = 15.0,
    ):
        self.name = name
        self._sem = threading.BoundedSemaphore(max(concurrency, 1))
        self._bucket = TokenBucket(rate_per_sec, burst)
        self.breaker = CircuitBreaker(fail_threshold, reset_sec)

    @contextmanager
    def slot(self, timeout: float = 30.0) -> Iterator[None]:
        if not self.breaker.allow():
            raise CircuitOpen(self.name, self.breaker.retry_after())
        acquired = self._sem.acquire(timeout=timeout)
        if not acquired:
            raise TimeoutError(f"{self.name} concurrency slot timeout")
        try:
            if not self._bucket.acquire(timeout=timeout):
                raise TimeoutError(f"{self.name} rate limit timeout")
            try:
                yield
            except Exception:
                self.breaker.failure()
                raise
            else:
                self.breaker.success()
        finally:
            self._sem.release()


class GuardSet:
    def __init__(self, **overrides: dict):
        defaults = {
            "asr": {"concurrency": 2, "rate_per_sec": 4.0, "burst": 4.0},
            "translate": {"concurrency": 4, "rate_per_sec": 8.0, "burst": 8.0},
            "tts": {"concurrency": 4, "rate_per_sec": 8.0, "burst": 8.0},
        }
        for k, v in overrides.items():
            defaults.setdefault(k, {}).update(v)
        self._guards = {name: BackendGuard(name, **kw) for name, kw in defaults.items()}

    def for_kind(self, kind: str) -> BackendGuard:
        if kind in ("asr",):
            return self._guards["asr"]
        if kind in ("translate",):
            return self._guards["translate"]
        if kind in ("tts", "assemble"):
            return self._guards["tts"]
        return self._guards["asr"]
