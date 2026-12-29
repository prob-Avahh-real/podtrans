"""Worker loop that claims tasks over the coordinator HTTP API.

Artifacts still live on a shared filesystem or object-store mount
(`cluster_dir`); the coordinator is the lease authority.
"""
from __future__ import annotations

import threading
import uuid

from podtrans.cluster.artifacts import LocalArtifactStore
from podtrans.cluster.executor import TaskError, TaskExecutor
from podtrans.cluster.http_worker import CoordinatorClient, lease_from_payload
from podtrans.cluster.obs import log_event
from podtrans.cluster.rate_limit import GuardSet
from podtrans.cluster.sqlite_store import SqliteClusterStore
from podtrans.cluster.types import DEFAULT_HEARTBEAT_SEC, DEFAULT_LEASE_TTL_SEC
from podtrans.cluster.worker import CrashInjected, WorkerHooks
from podtrans.config import Config


class RemoteWorker:
    """HTTP worker. Uses the local SQLite cache table when cluster_dir is shared
    so content-addressed shard hits still work; lease RPCs go to the coordinator.
    """

    def __init__(
        self,
        coordinator_url: str,
        cluster_dir: str,
        cfg: Config,
        worker_id: str | None = None,
        token: str = "",
        lease_ttl: float = DEFAULT_LEASE_TTL_SEC,
        heartbeat_sec: float = DEFAULT_HEARTBEAT_SEC,
        hooks: WorkerHooks | None = None,
    ):
        self.client = CoordinatorClient(coordinator_url, token=token)
        self.cluster_dir = cluster_dir
        self.cfg = cfg
        self.worker_id = worker_id or f"worker-{uuid.uuid4().hex[:8]}"
        self.lease_ttl = lease_ttl
        self.heartbeat_sec = heartbeat_sec
        self.hooks = hooks or WorkerHooks()
        self.store = SqliteClusterStore(f"{cluster_dir}/cluster.db")
        self.artifacts = LocalArtifactStore(f"{cluster_dir}/jobs")
        self.executor = TaskExecutor(
            cfg, self.store, self.artifacts, guards=GuardSet(), worker_id=self.worker_id
        )
        self._stop = threading.Event()

    def stop(self) -> None:
        self._stop.set()

    def run_forever(self) -> None:
        self.client.register(self.worker_id, {"transport": "http"})
        while not self._stop.is_set():
            payload = None
            try:
                payload = self.client.claim(self.worker_id)
            except Exception as e:  # noqa: BLE001 — audited: wrapped in StepResult/BackendError
                log_event("error", "claim failed", worker_id=self.worker_id, reason=str(e))
                self._stop.wait(0.5)
                continue
            if not payload:
                self._stop.wait(0.1)
                continue
            self._run_lease(payload)

    def _run_lease(self, payload: dict) -> None:
        lease = lease_from_payload(payload)
        log_event(
            "info",
            "task claimed",
            job_id=lease.task.job_id,
            task_id=lease.task.task_id,
            worker_id=self.worker_id,
            attempt=lease.task.attempt,
            fencing_token=lease.fencing_token,
        )
        stop_hb = threading.Event()

        def hb() -> None:
            while not stop_hb.wait(self.heartbeat_sec):
                try:
                    ok = self.client.heartbeat_task(
                        lease.task.task_id, self.worker_id, lease.fencing_token
                    )
                except Exception:  # noqa: BLE001 — audited: wrapped in StepResult/BackendError
                    return
                if not ok:
                    return

        t = threading.Thread(target=hb, daemon=True)
        t.start()
        try:
            result = self.executor.execute(lease)
            public = {k: v for k, v in result.items() if not str(k).startswith("_")}
            ok = self.client.complete(
                lease.task.task_id, self.worker_id, lease.fencing_token, public
            )
            if ok:
                self.executor.publish(lease, result)
            if not ok:
                log_event(
                    "warning",
                    "stale fencing token rejected",
                    task_id=lease.task.task_id,
                    worker_id=self.worker_id,
                    fencing_token=lease.fencing_token,
                )
        except TaskError as e:
            self.client.fail(
                lease.task.task_id, self.worker_id, lease.fencing_token, e.reason
            )
        except CrashInjected:
            raise
        except Exception as e:  # noqa: BLE001 — audited: wrapped in StepResult/BackendError
            self.client.fail(
                lease.task.task_id,
                self.worker_id,
                lease.fencing_token,
                f"{type(e).__name__}: {e}",
            )
        finally:
            stop_hb.set()
            t.join(timeout=1.0)
