"""Token bucket, circuit breaker, and structured metrics."""
from __future__ import annotations

import time

import pytest

from podtrans.cluster.obs import METRICS, Metrics
from podtrans.cluster.rate_limit import CircuitBreaker, CircuitOpen, GuardSet, TokenBucket


def test_token_bucket_limits_burst():
    bucket = TokenBucket(rate_per_sec=1000, burst=2)
    assert bucket.acquire(timeout=0.1)
    assert bucket.acquire(timeout=0.1)
    # third token needs a refill; with a tiny timeout it should fail
    slow = TokenBucket(rate_per_sec=0.1, burst=1)
    assert slow.acquire(timeout=0.05)
    assert slow.acquire(timeout=0.05) is False


def test_circuit_opens_and_half_opens():
    clock = {"t": 0.0}

    def now():
        return clock["t"]

    br = CircuitBreaker(fail_threshold=2, reset_sec=5.0, clock=now)
    assert br.allow()
    br.failure()
    assert br.allow()
    br.failure()
    assert br.state == "open"
    assert br.allow() is False
    clock["t"] = 5.1
    assert br.allow() is True
    assert br.state == "half_open"
    br.success()
    assert br.state == "closed"


def test_guard_opens_circuit_after_failures():
    guards = GuardSet(asr={"concurrency": 1, "rate_per_sec": 100, "burst": 10})
    g = guards.for_kind("asr")
    g.breaker.fail_threshold = 2
    g.breaker.reset_sec = 30
    for _ in range(2):
        with pytest.raises(RuntimeError):
            with g.slot():
                raise RuntimeError("upstream down")
    with pytest.raises(CircuitOpen):
        with g.slot():
            pass


def test_metrics_render_prometheus():
    m = Metrics()
    m.inc("podtrans_jobs_total", status="done")
    m.set("podtrans_workers_alive", 2)
    text = m.render()
    assert "podtrans_jobs_total" in text
    assert 'status="done"' in text
    METRICS.inc("podtrans_tasks_claimed_total", kind="asr")
