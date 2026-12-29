"""Deterministic DAG construction for a translation job.

Shape (fan-out / fan-in):

    split
      -> asr[w]                         (parallel windows)
           -> translate[w, lang]        (parallel windows x languages)
                -> tts[w, lang]
      -> assemble[lang]                 (barrier over all windows)
    finalize                            (barrier over languages)
"""
from __future__ import annotations

import hashlib
import json
from typing import Any

from podtrans.cluster.types import DEFAULT_MAX_ATTEMPTS, Task


def task_id(job_id: str, kind: str, shard: str) -> str:
    return f"{job_id}:{kind}:{shard}"


def content_key(kind: str, payload: dict[str, Any]) -> str:
    blob = json.dumps({"kind": kind, "payload": payload}, sort_keys=True, ensure_ascii=False)
    return hashlib.sha256(blob.encode("utf-8")).hexdigest()


def initial_tasks(job_id: str, spec: dict[str, Any], max_attempts: int = DEFAULT_MAX_ATTEMPTS) -> list[Task]:
    payload = {"job_id": job_id, **spec}
    return [
        Task(
            task_id=task_id(job_id, "split", "root"),
            job_id=job_id,
            kind="split",
            shard="root",
            deps=[],
            status="ready",
            max_attempts=max_attempts,
            payload=payload,
            cache_key=content_key("split", payload),
        )
    ]


def expand_after_split(
    job_id: str,
    windows: list[dict[str, Any]],
    langs: list[str],
    spec: dict[str, Any],
    max_attempts: int = DEFAULT_MAX_ATTEMPTS,
) -> list[Task]:
    """Create the rest of the DAG once window planning is known."""
    split_id = task_id(job_id, "split", "root")
    tasks: list[Task] = []
    tts_ids_by_lang: dict[str, list[str]] = {lang: [] for lang in langs}

    for win in windows:
        wi = int(win["index"])
        shard_w = f"w{wi:03d}"
        asr_id = task_id(job_id, "asr", shard_w)
        asr_payload = {
            "job_id": job_id,
            "window": win,
            "window_wav": f"windows/win_{wi:03d}.wav",
            **_spec_keys(spec),
        }
        tasks.append(
            Task(
                task_id=asr_id,
                job_id=job_id,
                kind="asr",
                shard=shard_w,
                deps=[split_id],
                status="pending",
                max_attempts=max_attempts,
                payload=asr_payload,
                cache_key=content_key("asr", asr_payload),
            )
        )
        for lang in langs:
            shard = f"{shard_w}:{lang}"
            tr_id = task_id(job_id, "translate", shard)
            tts_id = task_id(job_id, "tts", shard)
            tr_payload = {
                "job_id": job_id,
                "window": win,
                "lang": lang,
                "transcript": f"shards/asr_{wi:03d}.json",
                **_spec_keys(spec),
            }
            tts_payload = {
                "job_id": job_id,
                "window": win,
                "lang": lang,
                "translated": f"shards/tr_{wi:03d}_{lang}.json",
                **_spec_keys(spec),
            }
            tasks.append(
                Task(
                    task_id=tr_id,
                    job_id=job_id,
                    kind="translate",
                    shard=shard,
                    deps=[asr_id],
                    status="pending",
                    max_attempts=max_attempts,
                    payload=tr_payload,
                    cache_key=content_key("translate", tr_payload),
                )
            )
            tasks.append(
                Task(
                    task_id=tts_id,
                    job_id=job_id,
                    kind="tts",
                    shard=shard,
                    deps=[tr_id],
                    status="pending",
                    max_attempts=max_attempts,
                    payload=tts_payload,
                    cache_key=content_key("tts", tts_payload),
                )
            )
            tts_ids_by_lang[lang].append(tts_id)

    assemble_ids: list[str] = []
    n_windows = len(windows)
    for lang in langs:
        asm_id = task_id(job_id, "assemble", lang)
        assemble_ids.append(asm_id)
        payload = {
            "job_id": job_id,
            "lang": lang,
            "windows": n_windows,
            **_spec_keys(spec),
        }
        tasks.append(
            Task(
                task_id=asm_id,
                job_id=job_id,
                kind="assemble",
                shard=lang,
                deps=list(tts_ids_by_lang[lang]),
                status="pending",
                max_attempts=max_attempts,
                payload=payload,
                cache_key=content_key("assemble", payload),
            )
        )

    fin_payload = {"job_id": job_id, "langs": langs}
    tasks.append(
        Task(
            task_id=task_id(job_id, "finalize", "root"),
            job_id=job_id,
            kind="finalize",
            shard="root",
            deps=assemble_ids,
            status="pending",
            max_attempts=max_attempts,
            payload=fin_payload,
            cache_key=content_key("finalize", fin_payload),
        )
    )
    return tasks


def _spec_keys(spec: dict[str, Any]) -> dict[str, Any]:
    keys = (
        "window_sec",
        "window_overlap_sec",
        "window_force",
        "sample_rate",
        "asr_backend",
        "translate_backend",
        "tts_backend",
        "max_chunk_chars",
    )
    return {k: spec[k] for k in keys if k in spec}
