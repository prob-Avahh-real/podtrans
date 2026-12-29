"""HTTP transport so a worker process can talk to a remote coordinator."""
from __future__ import annotations

from typing import Any

import httpx

from podtrans.cluster.types import Lease, Task


class CoordinatorClient:
    def __init__(self, base_url: str, token: str = "", timeout: float = 30.0):
        self.base_url = base_url.rstrip("/")
        self.token = token
        self.timeout = timeout

    def _headers(self) -> dict[str, str]:
        h = {}
        if self.token:
            h["X-Cluster-Token"] = self.token
        return h

    def register(self, worker_id: str, meta: dict[str, Any] | None = None) -> None:
        httpx.post(
            f"{self.base_url}/internal/workers/register",
            json={"worker_id": worker_id, "meta": meta or {}},
            headers=self._headers(),
            timeout=self.timeout,
        ).raise_for_status()

    def claim(self, worker_id: str) -> dict[str, Any] | None:
        r = httpx.post(
            f"{self.base_url}/internal/tasks/claim",
            json={"worker_id": worker_id},
            headers=self._headers(),
            timeout=self.timeout,
        )
        r.raise_for_status()
        data = r.json()
        return data.get("lease")

    def heartbeat_task(
        self, task_id: str, worker_id: str, fencing_token: int
    ) -> bool:
        r = httpx.post(
            f"{self.base_url}/internal/tasks/{task_id}/heartbeat",
            json={"worker_id": worker_id, "fencing_token": fencing_token},
            headers=self._headers(),
            timeout=self.timeout,
        )
        r.raise_for_status()
        return bool(r.json().get("ok"))

    def complete(
        self,
        task_id: str,
        worker_id: str,
        fencing_token: int,
        result: dict[str, Any],
    ) -> bool:
        r = httpx.post(
            f"{self.base_url}/internal/tasks/{task_id}/complete",
            json={
                "worker_id": worker_id,
                "fencing_token": fencing_token,
                "result": result,
            },
            headers=self._headers(),
            timeout=self.timeout,
        )
        r.raise_for_status()
        return bool(r.json().get("ok"))

    def fail(
        self,
        task_id: str,
        worker_id: str,
        fencing_token: int,
        error: str,
    ) -> str:
        r = httpx.post(
            f"{self.base_url}/internal/tasks/{task_id}/fail",
            json={
                "worker_id": worker_id,
                "fencing_token": fencing_token,
                "error": error,
            },
            headers=self._headers(),
            timeout=self.timeout,
        )
        r.raise_for_status()
        return str(r.json().get("outcome"))


def lease_from_payload(payload: dict[str, Any]) -> Lease:
    t = payload["task"]
    task = Task(
        task_id=t["task_id"],
        job_id=t["job_id"],
        kind=t["kind"],
        shard=t["shard"],
        deps=list(t.get("deps") or []),
        status=t.get("status", "leased"),
        attempt=int(t.get("attempt") or 0),
        max_attempts=int(t.get("max_attempts") or 5),
        fencing_token=int(t.get("fencing_token") or 0),
        lease_owner=t.get("lease_owner"),
        lease_expires_at=t.get("lease_expires_at"),
        payload=t.get("payload") or {},
        cache_key=t.get("cache_key") or "",
    )
    return Lease(
        task=task,
        worker_id=payload["worker_id"],
        fencing_token=int(payload["fencing_token"]),
        expires_at=float(payload["expires_at"]),
    )
