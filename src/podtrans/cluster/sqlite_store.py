"""Zero-dependency SQLite (WAL) metadata, lease, cache, and DLQ store.

Safe for local multi-process clusters: WAL + BEGIN IMMEDIATE serialize
claim/complete so two workers never own the same lease. Completions are
fenced by a monotonic token; a zombie with a stale token cannot overwrite
newer state.
"""
from __future__ import annotations

import json
import sqlite3
import threading
import time
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from podtrans.cluster.types import (
    DEFAULT_MAX_ATTEMPTS,
    DlqEntry,
    Job,
    Lease,
    Task,
    WorkerInfo,
)

_SCHEMA = """
CREATE TABLE IF NOT EXISTS jobs (
    job_id TEXT PRIMARY KEY,
    status TEXT NOT NULL,
    source_name TEXT NOT NULL,
    langs_json TEXT NOT NULL,
    spec_json TEXT NOT NULL,
    reason TEXT,
    artifacts_json TEXT NOT NULL,
    created_at TEXT NOT NULL,
    finished_at TEXT,
    idempotency_key TEXT UNIQUE
);
CREATE TABLE IF NOT EXISTS tasks (
    task_id TEXT PRIMARY KEY,
    job_id TEXT NOT NULL,
    kind TEXT NOT NULL,
    shard TEXT NOT NULL,
    deps_json TEXT NOT NULL,
    status TEXT NOT NULL,
    attempt INTEGER NOT NULL,
    max_attempts INTEGER NOT NULL,
    fencing_token INTEGER NOT NULL,
    lease_owner TEXT,
    lease_expires_at REAL,
    not_before REAL NOT NULL,
    payload_json TEXT NOT NULL,
    result_json TEXT,
    error TEXT,
    cache_key TEXT NOT NULL,
    updated_at REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_tasks_ready ON tasks(status, not_before);
CREATE INDEX IF NOT EXISTS idx_tasks_job ON tasks(job_id);
CREATE TABLE IF NOT EXISTS workers (
    worker_id TEXT PRIMARY KEY,
    last_heartbeat REAL NOT NULL,
    status TEXT NOT NULL,
    meta_json TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS dlq (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    task_id TEXT NOT NULL,
    job_id TEXT NOT NULL,
    kind TEXT NOT NULL,
    shard TEXT NOT NULL,
    attempts INTEGER NOT NULL,
    error TEXT NOT NULL,
    payload_json TEXT NOT NULL,
    created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS cache (
    cache_key TEXT PRIMARY KEY,
    value_json TEXT NOT NULL,
    created_at REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS idempotency (
    key TEXT PRIMARY KEY,
    job_id TEXT NOT NULL,
    created_at REAL NOT NULL
);
"""


def _now_iso() -> str:
    return datetime.now(UTC).isoformat(timespec="seconds")


class SqliteClusterStore:
    """MetadataStore + LeaseStore + SharedCache on one SQLite file."""

    def __init__(
        self,
        path: str | Path,
        clock: Callable[[], float] | None = None,
    ):
        self.path = str(path)
        Path(self.path).parent.mkdir(parents=True, exist_ok=True)
        self.clock = clock or time.time
        self._local = threading.local()
        conn = self._conn()
        conn.executescript(_SCHEMA)
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA busy_timeout=5000")
        conn.execute("PRAGMA synchronous=NORMAL")

    def _conn(self) -> sqlite3.Connection:
        conn = getattr(self._local, "conn", None)
        if conn is None:
            conn = sqlite3.connect(
                self.path, timeout=30.0, isolation_level=None, check_same_thread=False
            )
            conn.row_factory = sqlite3.Row
            conn.execute("PRAGMA journal_mode=WAL")
            conn.execute("PRAGMA busy_timeout=5000")
            conn.execute("PRAGMA foreign_keys=ON")
            self._local.conn = conn
        return conn

    def close(self) -> None:
        conn = getattr(self._local, "conn", None)
        if conn is not None:
            conn.close()
            self._local.conn = None

    # -- jobs / metadata -------------------------------------------------
    def create_job(self, job: Job, tasks: list[Task]) -> Job:
        conn = self._conn()
        conn.execute("BEGIN IMMEDIATE")
        try:
            if job.idempotency_key:
                row = conn.execute(
                    "SELECT job_id FROM idempotency WHERE key=?",
                    (job.idempotency_key,),
                ).fetchone()
                if row:
                    conn.execute("COMMIT")
                    existing = self.get_job(row["job_id"])
                    assert existing is not None
                    return existing
            conn.execute(
                """INSERT INTO jobs(job_id, status, source_name, langs_json, spec_json,
                   reason, artifacts_json, created_at, finished_at, idempotency_key)
                   VALUES (?,?,?,?,?,?,?,?,?,?)""",
                (
                    job.job_id,
                    job.status,
                    job.source_name,
                    json.dumps(job.langs),
                    json.dumps(job.spec, ensure_ascii=False),
                    job.reason,
                    json.dumps(job.artifacts, ensure_ascii=False),
                    job.created_at or _now_iso(),
                    job.finished_at,
                    job.idempotency_key,
                ),
            )
            if job.idempotency_key:
                conn.execute(
                    "INSERT INTO idempotency(key, job_id, created_at) VALUES (?,?,?)",
                    (job.idempotency_key, job.job_id, self.clock()),
                )
            for task in tasks:
                self._insert_task(conn, task)
            conn.execute("COMMIT")
        except Exception:
            conn.execute("ROLLBACK")
            raise
        stored = self.get_job(job.job_id)
        assert stored is not None
        return stored

    def get_job(self, job_id: str) -> Job | None:
        row = self._conn().execute(
            "SELECT * FROM jobs WHERE job_id=?", (job_id,)
        ).fetchone()
        return _job_from_row(row) if row else None

    def update_job(self, job: Job) -> None:
        self._conn().execute(
            """UPDATE jobs SET status=?, reason=?, artifacts_json=?, finished_at=?,
               spec_json=? WHERE job_id=?""",
            (
                job.status,
                job.reason,
                json.dumps(job.artifacts, ensure_ascii=False),
                job.finished_at,
                json.dumps(job.spec, ensure_ascii=False),
                job.job_id,
            ),
        )

    def list_jobs(self) -> list[Job]:
        rows = self._conn().execute("SELECT * FROM jobs ORDER BY created_at").fetchall()
        return [_job_from_row(r) for r in rows]

    def lookup_idempotency(self, key: str) -> str | None:
        row = self._conn().execute(
            "SELECT job_id FROM idempotency WHERE key=?", (key,)
        ).fetchone()
        return row["job_id"] if row else None

    def bind_idempotency(self, key: str, job_id: str) -> str:
        conn = self._conn()
        conn.execute("BEGIN IMMEDIATE")
        try:
            row = conn.execute(
                "SELECT job_id FROM idempotency WHERE key=?", (key,)
            ).fetchone()
            if row:
                conn.execute("COMMIT")
                return row["job_id"]
            conn.execute(
                "INSERT INTO idempotency(key, job_id, created_at) VALUES (?,?,?)",
                (key, job_id, self.clock()),
            )
            conn.execute("COMMIT")
            return job_id
        except Exception:
            conn.execute("ROLLBACK")
            raise

    def put_tasks(self, tasks: list[Task]) -> None:
        conn = self._conn()
        conn.execute("BEGIN IMMEDIATE")
        try:
            for task in tasks:
                existing = conn.execute(
                    "SELECT task_id FROM tasks WHERE task_id=?", (task.task_id,)
                ).fetchone()
                if existing:
                    continue  # idempotent expand
                self._insert_task(conn, task)
            conn.execute("COMMIT")
        except Exception:
            conn.execute("ROLLBACK")
            raise

    def get_task(self, task_id: str) -> Task | None:
        row = self._conn().execute(
            "SELECT * FROM tasks WHERE task_id=?", (task_id,)
        ).fetchone()
        return _task_from_row(row) if row else None

    def list_tasks(self, job_id: str) -> list[Task]:
        rows = self._conn().execute(
            "SELECT * FROM tasks WHERE job_id=? ORDER BY task_id", (job_id,)
        ).fetchall()
        return [_task_from_row(r) for r in rows]

    def _insert_task(self, conn: sqlite3.Connection, task: Task) -> None:
        conn.execute(
            """INSERT INTO tasks(task_id, job_id, kind, shard, deps_json, status,
               attempt, max_attempts, fencing_token, lease_owner, lease_expires_at,
               not_before, payload_json, result_json, error, cache_key, updated_at)
               VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            (
                task.task_id,
                task.job_id,
                task.kind,
                task.shard,
                json.dumps(task.deps),
                task.status,
                task.attempt,
                task.max_attempts or DEFAULT_MAX_ATTEMPTS,
                task.fencing_token,
                task.lease_owner,
                task.lease_expires_at,
                task.not_before,
                json.dumps(task.payload, ensure_ascii=False),
                json.dumps(task.result, ensure_ascii=False) if task.result else None,
                task.error,
                task.cache_key,
                self.clock(),
            ),
        )

    # -- leases ----------------------------------------------------------
    def claim(self, worker_id: str, ttl_sec: float) -> Lease | None:
        now = self.clock()
        conn = self._conn()
        conn.execute("BEGIN IMMEDIATE")
        try:
            row = conn.execute(
                """SELECT * FROM tasks
                   WHERE status='ready' AND not_before<=?
                   ORDER BY updated_at ASC LIMIT 1""",
                (now,),
            ).fetchone()
            if row is None:
                conn.execute("COMMIT")
                return None
            token = int(row["fencing_token"]) + 1
            expires = now + ttl_sec
            cur = conn.execute(
                """UPDATE tasks SET status='leased', lease_owner=?, lease_expires_at=?,
                   fencing_token=?, attempt=attempt+1, updated_at=?
                   WHERE task_id=? AND status='ready'""",
                (worker_id, expires, token, now, row["task_id"]),
            )
            if cur.rowcount != 1:
                conn.execute("COMMIT")
                return None
            conn.execute("COMMIT")
        except Exception:
            conn.execute("ROLLBACK")
            raise
        task = self.get_task(row["task_id"])
        assert task is not None
        return Lease(
            task=task, worker_id=worker_id, fencing_token=token, expires_at=expires
        )

    def heartbeat_task(
        self, task_id: str, worker_id: str, fencing_token: int, ttl_sec: float
    ) -> bool:
        now = self.clock()
        cur = self._conn().execute(
            """UPDATE tasks SET lease_expires_at=?, updated_at=?
               WHERE task_id=? AND lease_owner=? AND fencing_token=? AND status='leased'""",
            (now + ttl_sec, now, task_id, worker_id, fencing_token),
        )
        return cur.rowcount == 1

    def complete(
        self,
        task_id: str,
        worker_id: str,
        fencing_token: int,
        result: dict[str, Any],
    ) -> bool:
        now = self.clock()
        cur = self._conn().execute(
            """UPDATE tasks SET status='done', result_json=?, error=NULL,
               lease_owner=NULL, lease_expires_at=NULL, updated_at=?
               WHERE task_id=? AND lease_owner=? AND fencing_token=? AND status='leased'""",
            (
                json.dumps(result, ensure_ascii=False),
                now,
                task_id,
                worker_id,
                fencing_token,
            ),
        )
        return cur.rowcount == 1

    def fail(
        self,
        task_id: str,
        worker_id: str,
        fencing_token: int,
        error: str,
        retry_at: float,
    ) -> str:
        """Return 'retry', 'dlq', or 'rejected' (stale fencing token)."""
        now = self.clock()
        conn = self._conn()
        conn.execute("BEGIN IMMEDIATE")
        try:
            row = conn.execute(
                """SELECT * FROM tasks WHERE task_id=? AND lease_owner=?
                   AND fencing_token=? AND status='leased'""",
                (task_id, worker_id, fencing_token),
            ).fetchone()
            if row is None:
                conn.execute("COMMIT")
                return "rejected"
            attempt = int(row["attempt"])
            max_attempts = int(row["max_attempts"])
            if attempt >= max_attempts:
                conn.execute(
                    """UPDATE tasks SET status='dlq', error=?, lease_owner=NULL,
                       lease_expires_at=NULL, updated_at=? WHERE task_id=?""",
                    (error, now, task_id),
                )
                conn.execute(
                    """INSERT INTO dlq(task_id, job_id, kind, shard, attempts, error,
                       payload_json, created_at) VALUES (?,?,?,?,?,?,?,?)""",
                    (
                        task_id,
                        row["job_id"],
                        row["kind"],
                        row["shard"],
                        attempt,
                        error,
                        row["payload_json"],
                        _now_iso(),
                    ),
                )
                conn.execute("COMMIT")
                return "dlq"
            conn.execute(
                """UPDATE tasks SET status='ready', error=?, lease_owner=NULL,
                   lease_expires_at=NULL, not_before=?, updated_at=? WHERE task_id=?""",
                (error, retry_at, now, task_id),
            )
            conn.execute("COMMIT")
            return "retry"
        except Exception:
            conn.execute("ROLLBACK")
            raise

    def reclaim_expired(self) -> list[str]:
        now = self.clock()
        conn = self._conn()
        conn.execute("BEGIN IMMEDIATE")
        try:
            rows = conn.execute(
                """SELECT task_id FROM tasks
                   WHERE status='leased' AND lease_expires_at IS NOT NULL
                   AND lease_expires_at < ?""",
                (now,),
            ).fetchall()
            ids = [r["task_id"] for r in rows]
            if ids:
                conn.execute(
                    f"""UPDATE tasks SET status='ready', lease_owner=NULL,
                        lease_expires_at=NULL, updated_at=?
                        WHERE status='leased' AND lease_expires_at IS NOT NULL
                        AND lease_expires_at < ?""",
                    (now, now),
                )
            conn.execute("COMMIT")
            return ids
        except Exception:
            conn.execute("ROLLBACK")
            raise

    def promote_ready(self) -> list[str]:
        """Move pending tasks whose deps are all done into ready."""
        conn = self._conn()
        conn.execute("BEGIN IMMEDIATE")
        promoted: list[str] = []
        try:
            pending = conn.execute(
                "SELECT * FROM tasks WHERE status='pending'"
            ).fetchall()
            done_ids = {
                r["task_id"]
                for r in conn.execute(
                    "SELECT task_id FROM tasks WHERE status='done'"
                ).fetchall()
            }
            now = self.clock()
            for row in pending:
                deps = json.loads(row["deps_json"])
                if all(d in done_ids for d in deps):
                    conn.execute(
                        """UPDATE tasks SET status='ready', updated_at=?
                           WHERE task_id=? AND status='pending'""",
                        (now, row["task_id"]),
                    )
                    promoted.append(row["task_id"])
            conn.execute("COMMIT")
            return promoted
        except Exception:
            conn.execute("ROLLBACK")
            raise

    def heartbeat_worker(
        self, worker_id: str, meta: dict[str, Any] | None = None
    ) -> None:
        now = self.clock()
        self._conn().execute(
            """INSERT INTO workers(worker_id, last_heartbeat, status, meta_json)
               VALUES (?,?,?,?)
               ON CONFLICT(worker_id) DO UPDATE SET
                 last_heartbeat=excluded.last_heartbeat,
                 status=excluded.status,
                 meta_json=excluded.meta_json""",
            (worker_id, now, "alive", json.dumps(meta or {}, ensure_ascii=False)),
        )

    def list_workers(self, stale_after: float) -> list[WorkerInfo]:
        now = self.clock()
        rows = self._conn().execute("SELECT * FROM workers").fetchall()
        out = []
        for r in rows:
            age = now - float(r["last_heartbeat"])
            status = "alive" if age <= stale_after else "stale"
            out.append(
                WorkerInfo(
                    worker_id=r["worker_id"],
                    last_heartbeat=float(r["last_heartbeat"]),
                    status=status,
                    meta=json.loads(r["meta_json"] or "{}"),
                )
            )
        return out

    def list_dlq(self, job_id: str | None = None) -> list[DlqEntry]:
        if job_id:
            rows = self._conn().execute(
                "SELECT * FROM dlq WHERE job_id=? ORDER BY id", (job_id,)
            ).fetchall()
        else:
            rows = self._conn().execute("SELECT * FROM dlq ORDER BY id").fetchall()
        return [
            DlqEntry(
                task_id=r["task_id"],
                job_id=r["job_id"],
                kind=r["kind"],
                shard=r["shard"],
                attempts=int(r["attempts"]),
                error=r["error"],
                payload=json.loads(r["payload_json"] or "{}"),
                created_at=r["created_at"],
            )
            for r in rows
        ]

    # -- cache -----------------------------------------------------------
    def get(self, key: str) -> dict[str, Any] | None:
        row = self._conn().execute(
            "SELECT value_json FROM cache WHERE cache_key=?", (key,)
        ).fetchone()
        if not row:
            return None
        return json.loads(row["value_json"])

    def put(self, key: str, value: dict[str, Any]) -> None:
        self._conn().execute(
            """INSERT INTO cache(cache_key, value_json, created_at) VALUES (?,?,?)
               ON CONFLICT(cache_key) DO UPDATE SET value_json=excluded.value_json""",
            (key, json.dumps(value, ensure_ascii=False), self.clock()),
        )


def _job_from_row(row: sqlite3.Row) -> Job:
    return Job(
        job_id=row["job_id"],
        status=row["status"],
        source_name=row["source_name"],
        langs=json.loads(row["langs_json"]),
        spec=json.loads(row["spec_json"] or "{}"),
        reason=row["reason"],
        artifacts=json.loads(row["artifacts_json"] or "{}"),
        created_at=row["created_at"],
        finished_at=row["finished_at"],
        idempotency_key=row["idempotency_key"],
    )


def _task_from_row(row: sqlite3.Row) -> Task:
    result = json.loads(row["result_json"]) if row["result_json"] else None
    return Task(
        task_id=row["task_id"],
        job_id=row["job_id"],
        kind=row["kind"],
        shard=row["shard"],
        deps=json.loads(row["deps_json"] or "[]"),
        status=row["status"],
        attempt=int(row["attempt"]),
        max_attempts=int(row["max_attempts"]),
        fencing_token=int(row["fencing_token"]),
        lease_owner=row["lease_owner"],
        lease_expires_at=row["lease_expires_at"],
        not_before=float(row["not_before"] or 0.0),
        payload=json.loads(row["payload_json"] or "{}"),
        result=result,
        error=row["error"],
        cache_key=row["cache_key"] or "",
    )
