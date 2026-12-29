"""Optional S3-compatible artifact store (`pip install podtrans[s3]`).

Lazy-imports boto3 (Apache-2.0). LocalArtifactStore remains the default.
"""
from __future__ import annotations

import json
from pathlib import Path
from typing import Any


class S3ArtifactStore:
    def __init__(
        self,
        bucket: str,
        prefix: str = "podtrans",
        endpoint_url: str | None = None,
        cache_dir: str | Path = ".podtrans-s3-cache",
    ):
        try:
            import boto3
        except ImportError as e:
            raise ImportError(
                "S3 adapter needs extra deps: pip install 'podtrans[s3]'"
            ) from e
        self.bucket = bucket
        self.prefix = prefix.strip("/")
        self.cache_dir = Path(cache_dir)
        self.cache_dir.mkdir(parents=True, exist_ok=True)
        self.client = boto3.client("s3", endpoint_url=endpoint_url)

    def _key(self, job_id: str, rel: str) -> str:
        rel = rel.lstrip("/")
        if ".." in Path(rel).parts:
            raise ValueError(f"artifact path escapes job dir: {rel}")
        return f"{self.prefix}/{job_id}/{rel}"

    def job_dir(self, job_id: str) -> str:
        d = self.cache_dir / job_id
        d.mkdir(parents=True, exist_ok=True)
        return str(d)

    def local_path(self, job_id: str, rel: str) -> str:
        path = Path(self.job_dir(job_id)) / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        return str(path)

    def put_bytes(self, job_id: str, rel: str, data: bytes) -> str:
        self.client.put_object(Bucket=self.bucket, Key=self._key(job_id, rel), Body=data)
        path = Path(self.local_path(job_id, rel))
        path.write_bytes(data)
        return str(path)

    def put_file(self, job_id: str, rel: str, src_path: str) -> str:
        data = Path(src_path).read_bytes()
        return self.put_bytes(job_id, rel, data)

    def get_file(self, job_id: str, rel: str, dst_path: str) -> str:
        Path(dst_path).parent.mkdir(parents=True, exist_ok=True)
        self.client.download_file(self.bucket, self._key(job_id, rel), dst_path)
        return dst_path

    def exists(self, job_id: str, rel: str) -> bool:
        try:
            self.client.head_object(Bucket=self.bucket, Key=self._key(job_id, rel))
            return True
        except Exception:  # noqa: BLE001 — audited: wrapped in StepResult/BackendError
            return False

    def read_json(self, job_id: str, rel: str) -> Any:
        obj = self.client.get_object(Bucket=self.bucket, Key=self._key(job_id, rel))
        return json.loads(obj["Body"].read().decode("utf-8"))

    def write_json(self, job_id: str, rel: str, value: Any) -> str:
        data = json.dumps(value, ensure_ascii=False, indent=2).encode("utf-8")
        return self.put_bytes(job_id, rel, data)
