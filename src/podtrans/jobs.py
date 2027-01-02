"""On-disk job store shared by the HTTP API and CLI watch/publish commands."""
from __future__ import annotations

import json
import re
import uuid
from datetime import UTC, datetime
from pathlib import Path

JOB_ID_RE = re.compile(r"^[a-f0-9]{12}$")
MAX_SOURCE_NAME_LEN = 255
_CREATE_ATTEMPTS = 8


def now_iso() -> str:
    return datetime.now(UTC).isoformat(timespec="seconds")


class JobStore:
    """Per-job directories under a root; each holds state.json + artifacts."""

    def __init__(self, root: str | Path):
        self.root = Path(root)
        self.root.mkdir(parents=True, exist_ok=True)

    def create(self, source_name: str) -> str:
        last_err: Exception | None = None
        for _ in range(_CREATE_ATTEMPTS):
            job_id = uuid.uuid4().hex[:12]
            job_dir = self.root / job_id
            try:
                job_dir.mkdir(parents=False, exist_ok=False)
            except FileExistsError as e:
                last_err = e
                continue
            self.write(
                job_id,
                {
                    "status": "queued",
                    "source_name": source_name[:MAX_SOURCE_NAME_LEN],
                    "created_at": now_iso(),
                    "reason": None,
                    "artifacts": {},
                    "langs": [],
                    "publish_state": "draft",
                },
            )
            return job_id
        raise RuntimeError(f"could not allocate a unique job id: {last_err}")

    def dir(self, job_id: str) -> Path:
        return self.root / job_id

    def write(self, job_id: str, state: dict) -> None:
        path = self.dir(job_id) / "state.json"
        tmp = path.with_suffix(".tmp")
        tmp.write_text(
            json.dumps(state, ensure_ascii=False, indent=2), encoding="utf-8"
        )
        tmp.replace(path)

    def read(self, job_id: str) -> dict | None:
        path = self.dir(job_id) / "state.json"
        if not path.exists():
            return None
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return None
        return data if isinstance(data, dict) else None

    def iter_ids(self) -> list[str]:
        if not self.root.exists():
            return []
        return [
            child.name
            for child in self.root.iterdir()
            if child.is_dir() and JOB_ID_RE.match(child.name)
        ]
