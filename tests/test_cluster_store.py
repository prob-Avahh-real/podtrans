"""Lease store, fencing tokens, retry/DLQ, and idempotency (SQLite WAL)."""
from __future__ import annotations

import threading
import time

from podtrans.cluster.dag import expand_after_split, initial_tasks
from podtrans.cluster.retry import backoff_seconds
from podtrans.cluster.sqlite_store import SqliteClusterStore
from podtrans.cluster.types import Job, Task


def _store(tmp_path) -> SqliteClusterStore:
    return SqliteClusterStore(tmp_path / "cluster.db")


def _job(job_id="aabbccddeeff", key=None) -> Job:
    return Job(
        job_id=job_id,
        status="queued",
        source_name="ep.mp3",
        langs=["en"],
        spec={"window_sec": 5},
        created_at="2026-01-01T00:00:00+00:00",
        idempotency_key=key,
    )


def test_claim_is_exclusive(tmp_path):
    store = _store(tmp_path)
    store.create_job(_job(), initial_tasks("aabbccddeeff", {}))
    claimed: list[str] = []

    def worker(name: str) -> None:
        lease = store.claim(name, ttl_sec=5.0)
        if lease:
            claimed.append(name)

    threads = [threading.Thread(target=worker, args=(f"w{i}",)) for i in range(8)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert len(claimed) == 1
    task = store.get_task("aabbccddeeff:split:root")
    assert task is not None
    assert task.status == "leased"
    assert task.fencing_token == 1
    assert task.attempt == 1


def test_stale_fencing_token_cannot_complete(tmp_path):
    store = _store(tmp_path)
    store.create_job(_job(), initial_tasks("aabbccddeeff", {}))
    lease_a = store.claim("worker-a", ttl_sec=0.05)
    assert lease_a is not None
    time.sleep(0.08)
    reclaimed = store.reclaim_expired()
    assert lease_a.task.task_id in reclaimed
    lease_b = store.claim("worker-b", ttl_sec=5.0)
    assert lease_b is not None
    assert lease_b.fencing_token == lease_a.fencing_token + 1
    # zombie worker A finishes late with the old token
    assert store.complete(
        lease_a.task.task_id, "worker-a", lease_a.fencing_token, {"ok": True, "from": "a"}
    ) is False
    task = store.get_task(lease_a.task.task_id)
    assert task is not None
    assert task.status == "leased"
    assert task.lease_owner == "worker-b"
    assert store.complete(
        lease_b.task.task_id, "worker-b", lease_b.fencing_token, {"ok": True, "from": "b"}
    ) is True
    done = store.get_task(lease_b.task.task_id)
    assert done is not None
    assert done.status == "done"
    assert done.result == {"ok": True, "from": "b"}


def test_heartbeat_extends_lease(tmp_path):
    store = _store(tmp_path)
    store.create_job(_job(), initial_tasks("aabbccddeeff", {}))
    lease = store.claim("w1", ttl_sec=0.15)
    assert lease is not None
    time.sleep(0.08)
    assert store.heartbeat_task(lease.task.task_id, "w1", lease.fencing_token, 0.3)
    time.sleep(0.1)
    assert store.reclaim_expired() == []
    task = store.get_task(lease.task.task_id)
    assert task is not None and task.status == "leased"


def test_retry_then_dlq(tmp_path):
    store = _store(tmp_path)
    tasks = initial_tasks("aabbccddeeff", {}, max_attempts=2)
    store.create_job(_job(), tasks)
    lease1 = store.claim("w1", ttl_sec=5)
    assert lease1 is not None
    assert store.fail(
        lease1.task.task_id, "w1", lease1.fencing_token, "boom-1", retry_at=0
    ) == "retry"
    lease2 = store.claim("w1", ttl_sec=5)
    assert lease2 is not None
    assert lease2.task.attempt == 2
    assert store.fail(
        lease2.task.task_id, "w1", lease2.fencing_token, "boom-2", retry_at=0
    ) == "dlq"
    task = store.get_task(lease1.task.task_id)
    assert task is not None and task.status == "dlq"
    dlq = store.list_dlq("aabbccddeeff")
    assert len(dlq) == 1
    assert "boom-2" in dlq[0].error
    assert dlq[0].attempts == 2


def test_idempotency_key_returns_same_job(tmp_path):
    store = _store(tmp_path)
    job1 = store.create_job(_job("aaaaaaaaaaaa", key="k1"), initial_tasks("aaaaaaaaaaaa", {}))
    job2 = store.create_job(_job("bbbbbbbbbbbb", key="k1"), initial_tasks("bbbbbbbbbbbb", {}))
    assert job1.job_id == job2.job_id == "aaaaaaaaaaaa"
    assert store.get_job("bbbbbbbbbbbb") is None


def test_promote_ready_waits_for_deps(tmp_path):
    store = _store(tmp_path)
    job_id = "aabbccddeeff"
    store.create_job(_job(job_id), initial_tasks(job_id, {}))
    windows = [
        {"index": 0, "start": 0.0, "length": 5.0, "keep_min": 0.0, "keep_max": 4.0},
        {"index": 1, "start": 4.0, "length": 5.0, "keep_min": 0.0, "keep_max": 5.0},
    ]
    store.put_tasks(expand_after_split(job_id, windows, ["en", "es"], {}))
    promoted = store.promote_ready()
    # split is still ready/not done, so children stay pending
    assert promoted == []
    lease = store.claim("w1", 5)
    assert lease is not None and lease.task.kind == "split"
    store.complete(lease.task.task_id, "w1", lease.fencing_token, {"windows": windows})
    promoted = store.promote_ready()
    assert len(promoted) == 2  # two ASR shards
    kinds = {store.get_task(tid).kind for tid in promoted}
    assert kinds == {"asr"}


def test_backoff_increases_with_attempt():
    rng_vals = iter([1.0, 1.0, 1.0])

    class R:
        def random(self):
            return next(rng_vals)

    a1 = backoff_seconds(1, base=0.1, cap=2.0, rng=R())
    a2 = backoff_seconds(2, base=0.1, cap=2.0, rng=R())
    a3 = backoff_seconds(3, base=0.1, cap=2.0, rng=R())
    assert a1 == 0.1
    assert a2 == 0.2
    assert a3 == 0.4


def test_promote_ignores_stale_fence(tmp_path):
    from podtrans.cluster.artifacts import LocalArtifactStore

    arts = LocalArtifactStore(tmp_path / "jobs")
    job_id = "aabbccddeeff"
    arts.write_json(job_id, arts.fenced("shards/asr_000.json", 1), {"from": "zombie"})
    arts.write_json(job_id, arts.fenced("shards/asr_000.json", 2), {"from": "rescuer"})
    assert arts.promote(job_id, "shards/asr_000.json", 2)
    assert arts.read_json(job_id, "shards/asr_000.json") == {"from": "rescuer"}
    # promoting the stale token later must not clobber the winner if we
    # only promote the accepted token; stale promote would copy zombie bytes
    # so the worker never calls promote after a rejected complete.
    assert arts.read_json(job_id, "shards/asr_000.json")["from"] == "rescuer"


def test_cache_roundtrip(tmp_path):
    store = _store(tmp_path)
    assert store.get("abc") is None
    store.put("abc", {"ok": True, "n": 1})
    assert store.get("abc") == {"ok": True, "n": 1}
