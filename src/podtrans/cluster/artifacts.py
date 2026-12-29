"""Local filesystem artifact store (content written under cluster_dir/jobs)."""
from __future__ import annotations

import json
import shutil
from pathlib import Path
from typing import Any


class LocalArtifactStore:
    def __init__(self, root: str | Path):
        self.root = Path(root)
        self.root.mkdir(parents=True, exist_ok=True)

    def job_dir(self, job_id: str) -> str:
        d = self.root / job_id
        d.mkdir(parents=True, exist_ok=True)
        return str(d)

    def _resolve(self, job_id: str, rel: str) -> Path:
        base = Path(self.job_dir(job_id)).resolve()
        path = (base / rel).resolve()
        if not path.is_relative_to(base):
            raise ValueError(f"artifact path escapes job dir: {rel}")
        return path

    def put_bytes(self, job_id: str, rel: str, data: bytes) -> str:
        path = self._resolve(job_id, rel)
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(path.suffix + ".tmp")
        tmp.write_bytes(data)
        tmp.replace(path)
        return str(path)

    def put_file(self, job_id: str, rel: str, src_path: str) -> str:
        path = self._resolve(job_id, rel)
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(path.suffix + ".tmp")
        shutil.copyfile(src_path, tmp)
        tmp.replace(path)
        return str(path)

    def get_file(self, job_id: str, rel: str, dst_path: str) -> str:
        src = self._resolve(job_id, rel)
        Path(dst_path).parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(src, dst_path)
        return dst_path

    def exists(self, job_id: str, rel: str) -> bool:
        try:
            return self._resolve(job_id, rel).is_file()
        except ValueError:
            return False

    def local_path(self, job_id: str, rel: str) -> str:
        path = self._resolve(job_id, rel)
        path.parent.mkdir(parents=True, exist_ok=True)
        return str(path)

    def read_json(self, job_id: str, rel: str) -> Any:
        return json.loads(self._resolve(job_id, rel).read_text(encoding="utf-8"))

    def write_json(self, job_id: str, rel: str, value: Any) -> str:
        data = json.dumps(value, ensure_ascii=False, indent=2).encode("utf-8")
        return self.put_bytes(job_id, rel, data)

    def fenced(self, rel: str, token: int) -> str:
        # Keep the original suffix so ffmpeg can still infer the container.
        return f"fence/{int(token)}/{rel}"

    def promote(self, job_id: str, rel: str, token: int) -> bool:
        """Publish a fencing-token staging file onto the canonical path.

        A zombie worker writes only `rel.f{old_token}`; promotion happens
        after the lease store accepts the matching token, so stale writers
        cannot overwrite newer artifacts.
        """
        src = self._resolve(job_id, self.fenced(rel, token))
        if not src.is_file():
            return False
        dst = self._resolve(job_id, rel)
        dst.parent.mkdir(parents=True, exist_ok=True)
        tmp = dst.with_name(dst.name + ".tmp")
        shutil.copyfile(src, tmp)
        tmp.replace(dst)
        return True
