"""Stateless worker: claim a lease, execute a shard, complete or fail.

Heartbeats renew the lease while a task runs. Completions carry the
fencing token issued at claim; a stale token is rejected by the store.
"""
from __future__ import annotations

import threading
import time
import uuid
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from podtrans.cluster.artifacts import LocalArtifactStore
from podtrans.cluster.executor import TaskError, TaskExecutor
from podtrans.cluster.obs import METRICS, log_event
from podtrans.cluster.rate_limit import GuardSet
from podtrans.cluster.retry import backoff_seconds
from podtrans.cluster.sqlite_store import SqliteClusterStore
from podtrans.cluster.types import DEFAULT_HEARTBEAT_SEC, DEFAULT_LEASE_TTL_SEC, Lease
from podtrans.config import Config


class CrashInjected(Exception):
    """Raised by fault-injection hooks to simulate a worker crash."""


@dataclass
class WorkerHooks:
    after_claim: Callable[[Lease], None] | None = None
    before_complete: Callable[[Lease, dict[str, Any]], None] | None = None
    crash_on_kind: str | None = None
    crash_once: bool = True


class Worker:
    def __init__(
        self,
        store: SqliteClusterStore,
        artifacts: LocalArtifactStore,
        cfg: Config,
        worker_id: str | None = None,
        lease_ttl: float = DEFAULT_LEASE_TTL_SEC,
        heartbeat_sec: float = DEFAULT_HEARTBEAT_SEC,
        hooks: WorkerHooks | None = None,
        guards: GuardSet | None = None,
        poll_sec: float = 0.05,
    ):
        self.store = store
        self.artifacts = artifacts
        self.cfg = cfg
        self.worker_id = worker_id or f"worker-{uuid.uuid4().hex[:8]}"
        self.lease_ttl = lease_ttl
        self.heartbeat_sec = heartbeat_sec
        self.hooks = hooks or WorkerHooks()
        self.guards = guards or GuardSet()
        self.poll_sec = poll_sec
        self.executor = TaskExecutor(
            cfg, store, artifacts, guards=self.guards, worker_id=self.worker_id
        )
        self._stop = threading.Event()
        self._crashed_kinds: set[str] = set()
        self.completed = 0
        self.failed = 0

    def stop(self) -> None:
        self._stop.set()

    def run_forever(self) -> None:
        self.store.heartbeat_worker(self.worker_id, {"role": "worker"})
        while not self._stop.is_set():
            did = self.run_once()
            if not did:
                self._stop.wait(self.poll_sec)

    def run_once(self) -> bool:
        self.store.heartbeat_worker(self.worker_id, {"role": "worker"})
        lease = self.store.claim(self.worker_id, self.lease_ttl)
        if lease is None:
            return False
        METRICS.inc("podtrans_tasks_claimed_total", kind=lease.task.kind)
        log_event(
            "info",
            "task claimed",
            job_id=lease.task.job_id,
            task_id=lease.task.task_id,
            worker_id=self.worker_id,
            attempt=lease.task.attempt,
            fencing_token=lease.fencing_token,
        )
        if self.hooks.after_claim:
            self.hooks.after_claim(lease)
        if self._should_crash(lease):
            log_event(
                "error",
                "injected crash",
                job_id=lease.task.job_id,
                task_id=lease.task.task_id,
                worker_id=self.worker_id,
                fencing_token=lease.fencing_token,
            )
            raise CrashInjected(lease.task.task_id)

        stop_hb = threading.Event()
        hb = threading.Thread(
            target=self._heartbeat_loop, args=(lease, stop_hb), daemon=True
        )
        hb.start()
        try:
            result = self.executor.execute(lease)
            if self.hooks.before_complete:
                self.hooks.before_complete(lease, result)
            public = {k: v for k, v in result.items() if not str(k).startswith("_")}
            ok = self.store.complete(
                lease.task.task_id,
                self.worker_id,
                lease.fencing_token,
                public,
            )
            if ok:
                self.executor.publish(lease, result)
            if not ok:
                METRICS.inc("podtrans_fencing_rejects_total")
                log_event(
                    "warning",
                    "stale fencing token rejected",
                    job_id=lease.task.job_id,
                    task_id=lease.task.task_id,
                    worker_id=self.worker_id,
                    fencing_token=lease.fencing_token,
                )
                return True
            self.completed += 1
            METRICS.inc("podtrans_tasks_total", kind=lease.task.kind, status="done")
            return True
        except CrashInjected:
            raise
        except TaskError as e:
            self._fail(lease, e.reason)
            return True
        except Exception as e:  # noqa: BLE001 — audited: wrapped in StepResult/BackendError
            self._fail(lease, f"{type(e).__name__}: {e}")
            return True
        finally:
            stop_hb.set()
            hb.join(timeout=1.0)

    def _should_crash(self, lease: Lease) -> bool:
        kind = self.hooks.crash_on_kind
        if not kind or lease.task.kind != kind:
            return False
        if self.hooks.crash_once and kind in self._crashed_kinds:
            return False
        self._crashed_kinds.add(kind)
        return True

    def _fail(self, lease: Lease, reason: str) -> None:
        delay = backoff_seconds(lease.task.attempt)
        outcome = self.store.fail(
            lease.task.task_id,
            self.worker_id,
            lease.fencing_token,
            reason,
            retry_at=time.time() + delay,
        )
        self.failed += 1
        METRICS.inc("podtrans_tasks_total", kind=lease.task.kind, status=outcome)
        log_event(
            "error",
            "task failed",
            job_id=lease.task.job_id,
            task_id=lease.task.task_id,
            worker_id=self.worker_id,
            attempt=lease.task.attempt,
            fencing_token=lease.fencing_token,
            outcome=outcome,
            reason=reason,
        )

    def _heartbeat_loop(self, lease: Lease, stop: threading.Event) -> None:
        while not stop.wait(self.heartbeat_sec):
            ok = self.store.heartbeat_task(
                lease.task.task_id,
                self.worker_id,
                lease.fencing_token,
                self.lease_ttl,
            )
            self.store.heartbeat_worker(self.worker_id, {"role": "worker"})
            if not ok:
                return
