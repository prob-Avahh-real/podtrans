"""Optional Redis lease/metadata adapter (`pip install podtrans[redis]`).

Lazy-imports the redis client so the Apache-2.0 core never requires it.
This adapter is a production-oriented alternative to SQLite for multi-host
clusters that already operate Redis.
"""
from __future__ import annotations

import json
import time
from typing import Any

from podtrans.cluster.types import Job, Lease, Task, WorkerInfo


class RedisClusterStore:
    """Minimal Redis-backed lease queue. Requires redis>=5 (MIT)."""

    def __init__(self, url: str, prefix: str = "podtrans"):
        try:
            import redis
        except ImportError as e:
            raise ImportError(
                "redis adapter needs extra deps: pip install 'podtrans[redis]'"
            ) from e
        self.r = redis.Redis.from_url(url, decode_responses=True)
        self.prefix = prefix

    def _k(self, *parts: str) -> str:
        return ":".join((self.prefix, *parts))

    def heartbeat_worker(self, worker_id: str, meta: dict[str, Any] | None = None) -> None:
        self.r.hset(
            self._k("workers"),
            worker_id,
            json.dumps({"ts": time.time(), "meta": meta or {}}),
        )

    def list_workers(self, stale_after: float) -> list[WorkerInfo]:
        now = time.time()
        out = []
        for wid, raw in (self.r.hgetall(self._k("workers")) or {}).items():
            data = json.loads(raw)
            ts = float(data.get("ts") or 0)
            out.append(
                WorkerInfo(
                    worker_id=wid,
                    last_heartbeat=ts,
                    status="alive" if now - ts <= stale_after else "stale",
                    meta=data.get("meta") or {},
                )
            )
        return out

    def claim(self, worker_id: str, ttl_sec: float) -> Lease | None:
        """Pop a ready task id and CAS a lease + fencing token."""
        task_id = self.r.lpop(self._k("ready"))
        if not task_id:
            return None
        token = int(self.r.hincrby(self._k("fence"), task_id, 1))
        expires = time.time() + ttl_sec
        pipe = self.r.pipeline()
        pipe.hset(
            self._k("lease", task_id),
            mapping={
                "owner": worker_id,
                "token": token,
                "expires": expires,
            },
        )
        pipe.zadd(self._k("leased"), {task_id: expires})
        pipe.execute()
        raw = self.r.get(self._k("task", task_id))
        if not raw:
            return None
        data = json.loads(raw)
        data["status"] = "leased"
        data["lease_owner"] = worker_id
        data["fencing_token"] = token
        data["attempt"] = int(data.get("attempt") or 0) + 1
        self.r.set(self._k("task", task_id), json.dumps(data))
        task = Task(**{k: data[k] for k in Task.__dataclass_fields__ if k in data})
        return Lease(task=task, worker_id=worker_id, fencing_token=token, expires_at=expires)

    def complete(
        self, task_id: str, worker_id: str, fencing_token: int, result: dict[str, Any]
    ) -> bool:
        lease = self.r.hgetall(self._k("lease", task_id))
        if not lease:
            return False
        if lease.get("owner") != worker_id or int(lease.get("token") or 0) != fencing_token:
            return False
        raw = self.r.get(self._k("task", task_id))
        if not raw:
            return False
        data = json.loads(raw)
        data["status"] = "done"
        data["result"] = result
        data["lease_owner"] = None
        self.r.set(self._k("task", task_id), json.dumps(data))
        self.r.delete(self._k("lease", task_id))
        self.r.zrem(self._k("leased"), task_id)
        return True
