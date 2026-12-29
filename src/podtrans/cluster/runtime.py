"""In-process local cluster: coordinator scheduler + N worker threads.

Used by hermetic tests and as a convenience runtime. Production CLI
starts coordinator and workers as separate processes.
"""
from __future__ import annotations

import threading
import time
from pathlib import Path

from podtrans.cluster.artifacts import LocalArtifactStore
from podtrans.cluster.coordinator import Coordinator
from podtrans.cluster.sqlite_store import SqliteClusterStore
from podtrans.cluster.types import DEFAULT_MAX_ATTEMPTS, Job
from podtrans.cluster.worker import CrashInjected, Worker, WorkerHooks
from podtrans.config import Config


class LocalCluster:
    def __init__(
        self,
        root: str | Path,
        cfg: Config,
        n_workers: int = 2,
        lease_ttl: float = 1.0,
        heartbeat_sec: float = 0.2,
        max_attempts: int = DEFAULT_MAX_ATTEMPTS,
        hooks_by_worker: dict[int, WorkerHooks] | None = None,
    ):
        self.root = Path(root)
        self.root.mkdir(parents=True, exist_ok=True)
        self.cfg = cfg
        self.n_workers = n_workers
        self.lease_ttl = lease_ttl
        self.heartbeat_sec = heartbeat_sec
        self.max_attempts = max_attempts
        self.coord = Coordinator(
            self.root,
            cfg,
            lease_ttl=lease_ttl,
            max_attempts=max_attempts,
            tick_sec=0.05,
        )
        self.store: SqliteClusterStore = self.coord.store
        self.artifacts: LocalArtifactStore = self.coord.artifacts
        self.hooks_by_worker = hooks_by_worker or {}
        self.workers: list[Worker] = []
        self._threads: list[threading.Thread] = []
        self._started = False

    def start(self) -> None:
        if self._started:
            return
        self.coord.start()
        for i in range(self.n_workers):
            worker = Worker(
                self.store,
                self.artifacts,
                self.cfg,
                worker_id=f"worker-{i}",
                lease_ttl=self.lease_ttl,
                heartbeat_sec=self.heartbeat_sec,
                hooks=self.hooks_by_worker.get(i),
            )
            self.workers.append(worker)
            t = threading.Thread(
                target=self._run_worker, args=(worker,), name=worker.worker_id, daemon=True
            )
            self._threads.append(t)
            t.start()
        self._started = True

    def _run_worker(self, worker: Worker) -> None:
        while not worker._stop.is_set():
            try:
                did = worker.run_once()
            except CrashInjected:
                # Simulated crash: stop heartbeating this worker; the lease
                # expires and the scheduler reclaims the task.
                worker.stop()
                return
            if not did:
                worker._stop.wait(0.05)

    def stop(self) -> None:
        for w in self.workers:
            w.stop()
        self.coord.stop()
        for t in self._threads:
            t.join(timeout=2.0)
        self._started = False

    def submit_file(
        self,
        audio_path: str,
        langs: list[str],
        spec: dict | None = None,
        idempotency_key: str | None = None,
        source_name: str | None = None,
    ) -> Job:
        data = Path(audio_path).read_bytes()
        job_spec = {
            "window_sec": self.cfg.window_sec,
            "window_overlap_sec": self.cfg.window_overlap_sec,
            "window_force": self.cfg.window_force,
            "window_auto_min_sec": self.cfg.window_auto_min_sec,
            "sample_rate": self.cfg.sample_rate,
            "asr_backend": self.cfg.asr_backend,
            "translate_backend": self.cfg.translate_backend,
            "tts_backend": self.cfg.tts_backend,
            "max_chunk_chars": self.cfg.max_chunk_chars,
        }
        if spec:
            job_spec.update(spec)
        job, _ = self.coord.submit(
            source_name or Path(audio_path).name,
            data,
            langs,
            job_spec,
            idempotency_key=idempotency_key,
        )
        return job

    def wait(self, job_id: str, timeout: float = 30.0) -> Job:
        deadline = time.time() + timeout
        while time.time() < deadline:
            job = self.store.get_job(job_id)
            if job and job.status in ("done", "failed"):
                return job
            time.sleep(0.05)
        job = self.store.get_job(job_id)
        raise TimeoutError(
            f"job {job_id} did not finish within {timeout}s "
            f"(status={None if job is None else job.status})"
        )
