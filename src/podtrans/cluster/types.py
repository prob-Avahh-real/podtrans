"""Cluster domain types: jobs, DAG tasks, leases. Plain data, no I/O."""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

JOB_STATUSES = ("queued", "running", "done", "failed")
TASK_STATUSES = ("pending", "ready", "leased", "done", "failed", "dlq")
TASK_KINDS = ("split", "asr", "translate", "tts", "assemble", "finalize")

DEFAULT_LEASE_TTL_SEC = 15.0
DEFAULT_HEARTBEAT_SEC = 3.0
DEFAULT_MAX_ATTEMPTS = 5
DEFAULT_SCHEDULER_TICK_SEC = 0.05
WORKER_STALE_SEC = 20.0


@dataclass
class Job:
    job_id: str
    status: str
    source_name: str
    langs: list[str]
    spec: dict[str, Any] = field(default_factory=dict)
    reason: str | None = None
    artifacts: dict[str, dict[str, str]] = field(default_factory=dict)
    created_at: str = ""
    finished_at: str | None = None
    idempotency_key: str | None = None

    def to_state(self) -> dict[str, Any]:
        """Public GET /jobs/{id} shape, compatible with the single-node API."""
        return {
            "status": self.status,
            "source_name": self.source_name,
            "created_at": self.created_at,
            "reason": self.reason,
            "artifacts": self.artifacts,
            "finished_at": self.finished_at,
            "langs": self.langs,
        }


@dataclass
class Task:
    task_id: str
    job_id: str
    kind: str
    shard: str
    deps: list[str] = field(default_factory=list)
    status: str = "pending"
    attempt: int = 0
    max_attempts: int = DEFAULT_MAX_ATTEMPTS
    fencing_token: int = 0
    lease_owner: str | None = None
    lease_expires_at: float | None = None
    not_before: float = 0.0
    payload: dict[str, Any] = field(default_factory=dict)
    result: dict[str, Any] | None = None
    error: str | None = None
    cache_key: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "task_id": self.task_id,
            "job_id": self.job_id,
            "kind": self.kind,
            "shard": self.shard,
            "deps": list(self.deps),
            "status": self.status,
            "attempt": self.attempt,
            "max_attempts": self.max_attempts,
            "fencing_token": self.fencing_token,
            "lease_owner": self.lease_owner,
            "lease_expires_at": self.lease_expires_at,
            "not_before": self.not_before,
            "payload": self.payload,
            "result": self.result,
            "error": self.error,
            "cache_key": self.cache_key,
        }


@dataclass
class Lease:
    task: Task
    worker_id: str
    fencing_token: int
    expires_at: float


@dataclass
class WorkerInfo:
    worker_id: str
    last_heartbeat: float
    status: str = "alive"
    meta: dict[str, Any] = field(default_factory=dict)


@dataclass
class DlqEntry:
    task_id: str
    job_id: str
    kind: str
    shard: str
    attempts: int
    error: str
    payload: dict[str, Any]
    created_at: str
