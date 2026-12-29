"""DAG scheduler: reclaim expired leases, expand split, promote ready, finish jobs."""
from __future__ import annotations

from datetime import UTC, datetime

from podtrans.cluster.dag import expand_after_split
from podtrans.cluster.obs import METRICS, log_event
from podtrans.cluster.sqlite_store import SqliteClusterStore
from podtrans.cluster.types import DEFAULT_MAX_ATTEMPTS


def _now_iso() -> str:
    return datetime.now(UTC).isoformat(timespec="seconds")


class Scheduler:
    def __init__(
        self,
        store: SqliteClusterStore,
        max_attempts: int = DEFAULT_MAX_ATTEMPTS,
    ):
        self.store = store
        self.max_attempts = max_attempts

    def tick(self) -> dict[str, int]:
        reclaimed = self.store.reclaim_expired()
        if reclaimed:
            METRICS.inc("podtrans_lease_reclaims_total", value=float(len(reclaimed)))
            for tid in reclaimed:
                log_event("warning", "lease reclaimed", task_id=tid)
        expanded = self._expand_splits()
        promoted = self.store.promote_ready()
        finished = self._refresh_jobs()
        METRICS.set("podtrans_tasks_ready", float(self._count_status("ready")))
        METRICS.set("podtrans_tasks_leased", float(self._count_status("leased")))
        return {
            "reclaimed": len(reclaimed),
            "expanded": expanded,
            "promoted": len(promoted),
            "finished": finished,
        }

    def _count_status(self, status: str) -> int:
        n = 0
        for job in self.store.list_jobs():
            n += sum(1 for t in self.store.list_tasks(job.job_id) if t.status == status)
        return n

    def _expand_splits(self) -> int:
        expanded = 0
        for job in self.store.list_jobs():
            if job.status in ("done", "failed"):
                continue
            tasks = self.store.list_tasks(job.job_id)
            split = next((t for t in tasks if t.kind == "split"), None)
            if split is None or split.status != "done" or not split.result:
                continue
            if any(t.kind == "asr" for t in tasks):
                continue
            windows = split.result.get("windows") or []
            new_tasks = expand_after_split(
                job.job_id,
                windows,
                job.langs,
                job.spec,
                max_attempts=self.max_attempts,
            )
            self.store.put_tasks(new_tasks)
            job.spec["duration"] = split.result.get("duration")
            job.spec["windowed"] = split.result.get("windowed")
            job.status = "running"
            self.store.update_job(job)
            expanded += 1
            log_event(
                "info",
                "dag expanded",
                job_id=job.job_id,
                windows=len(windows),
                langs=",".join(job.langs),
            )
        return expanded

    def _refresh_jobs(self) -> int:
        finished = 0
        for job in self.store.list_jobs():
            if job.status in ("done", "failed"):
                continue
            tasks = self.store.list_tasks(job.job_id)
            if not tasks:
                continue
            dlq = [t for t in tasks if t.status == "dlq"]
            if dlq:
                reasons = "; ".join(
                    f"{t.task_id} after {t.attempt} attempts: {t.error}" for t in dlq
                )
                job.status = "failed"
                job.reason = f"dead-letter: {reasons}"
                job.finished_at = _now_iso()
                self.store.update_job(job)
                METRICS.inc("podtrans_jobs_total", status="failed")
                METRICS.inc("podtrans_dlq_total", value=float(len(dlq)))
                log_event("error", "job failed via dlq", job_id=job.job_id, reason=job.reason)
                finished += 1
                continue
            finalize = next((t for t in tasks if t.kind == "finalize"), None)
            if finalize and finalize.status == "done" and finalize.result:
                job.status = "done"
                job.reason = None
                job.artifacts = finalize.result.get("artifacts") or {}
                job.finished_at = _now_iso()
                self.store.update_job(job)
                METRICS.inc("podtrans_jobs_total", status="done")
                log_event("info", "job done", job_id=job.job_id)
                finished += 1
                continue
            if job.status == "queued" and any(t.status in ("leased", "done") for t in tasks):
                job.status = "running"
                self.store.update_job(job)
        return finished
