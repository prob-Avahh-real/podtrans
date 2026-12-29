"""Execute one DAG shard using the existing Pipeline steps.

Each task is idempotent: outputs are written to deterministic artifact
paths, and a content-addressed cache short-circuits duplicate work.
Writes land on fencing-token staging paths (`*.f{token}`) and are
published only after the lease store accepts that token.
"""
from __future__ import annotations

import hashlib
import shutil
from pathlib import Path
from typing import Any

from podtrans.cluster.artifacts import LocalArtifactStore
from podtrans.cluster.obs import METRICS, log_event
from podtrans.cluster.rate_limit import CircuitOpen, GuardSet
from podtrans.cluster.sqlite_store import SqliteClusterStore
from podtrans.cluster.types import Lease
from podtrans.config import Config
from podtrans.core.audio import (
    AudioError,
    concat_wavs,
    cut_audio,
    encode_mp3,
    make_silence_wav,
    probe_duration,
    to_wav,
)
from podtrans.core.models import Segment, Transcript
from podtrans.core.srt import SrtCue, parse_srt, write_srt
from podtrans.core.windows import Window, keep_segment, plan_windows, renumber_segments
from podtrans.pipeline import Pipeline


class TaskError(Exception):
    def __init__(self, reason: str, retryable: bool = True):
        self.reason = reason
        self.retryable = retryable
        super().__init__(reason)


def _sha256_file(path: str) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def _window_from_payload(raw: dict[str, Any]) -> Window:
    return Window(
        index=int(raw["index"]),
        start=float(raw["start"]),
        length=float(raw["length"]),
        keep_min=float(raw["keep_min"]),
        keep_max=float(raw["keep_max"]),
    )


def _transcript_to_json(tr: Transcript) -> dict[str, Any]:
    return {
        "language": tr.language,
        "duration": tr.duration,
        "silent": len(tr.segments) == 0,
        "segments": [
            {
                "idx": s.idx,
                "start": s.start,
                "end": s.end,
                "text": s.text,
                "translation": s.translation,
            }
            for s in tr.segments
        ],
    }


def _transcript_from_json(data: dict[str, Any]) -> Transcript:
    segs = [
        Segment(
            idx=int(s["idx"]),
            start=float(s["start"]),
            end=float(s["end"]),
            text=s["text"],
            translation=s.get("translation", ""),
        )
        for s in data.get("segments") or []
    ]
    return Transcript(
        language=data.get("language", "zh"),
        duration=float(data.get("duration") or 0.0),
        segments=segs,
    )


class TaskExecutor:
    def __init__(
        self,
        cfg: Config,
        store: SqliteClusterStore,
        artifacts: LocalArtifactStore,
        guards: GuardSet | None = None,
        worker_id: str = "",
    ):
        self.cfg = cfg
        self.store = store
        self.artifacts = artifacts
        self.guards = guards or GuardSet()
        self.worker_id = worker_id

    def execute(self, lease: Lease) -> dict[str, Any]:
        task = lease.task
        cached = self.store.get(task.cache_key) if task.cache_key else None
        if cached and cached.get("ok"):
            METRICS.inc("podtrans_cache_hits_total", kind=task.kind)
            log_event(
                "info",
                "shard cache seen; re-staging under current fencing token",
                job_id=task.job_id,
                task_id=task.task_id,
                worker_id=self.worker_id,
                attempt=task.attempt,
                fencing_token=lease.fencing_token,
            )
        else:
            METRICS.inc("podtrans_cache_misses_total", kind=task.kind)
        handler = {
            "split": self._split,
            "asr": self._asr,
            "translate": self._translate,
            "tts": self._tts,
            "assemble": self._assemble,
            "finalize": self._finalize,
        }.get(task.kind)
        if handler is None:
            raise TaskError(f"unknown task kind {task.kind}", retryable=False)
        result = handler(lease)
        result["ok"] = True
        result["_fence_token"] = lease.fencing_token
        result["_publish"] = self._publish_list(lease, result)
        if task.cache_key:
            self.store.put(task.cache_key, result)
        return result

    def publish(self, lease: Lease, result: dict[str, Any]) -> None:
        token = int(result.get("_fence_token") or lease.fencing_token)
        for rel in result.get("_publish") or []:
            self.artifacts.promote(lease.task.job_id, rel, token)

    def _publish_list(self, lease: Lease, result: dict[str, Any]) -> list[str]:
        kind = lease.task.kind
        if kind == "split":
            rels = ["source.wav", "windows.json"]
            for win in result.get("windows") or []:
                rels.append(win.get("wav") or f"windows/win_{int(win['index']):03d}.wav")
            return rels
        if kind == "asr":
            win = int(lease.task.payload["window"]["index"])
            return [f"shards/asr_{win:03d}.json"]
        if kind == "translate":
            win = int(lease.task.payload["window"]["index"])
            lang = lease.task.payload["lang"]
            return [f"shards/tr_{win:03d}_{lang}.json"]
        if kind == "tts":
            win = int(lease.task.payload["window"]["index"])
            lang = lease.task.payload["lang"]
            return [
                f"shards/tts_{win:03d}_{lang}.wav",
                f"shards/tts_{win:03d}_{lang}.srt",
                f"shards/tts_{win:03d}_{lang}.json",
            ]
        if kind == "assemble":
            lang = lease.task.payload["lang"]
            return [
                f"{lang}/full.wav",
                f"{lang}/podcast.{lang}.mp3",
                f"{lang}/podcast.{lang}.srt",
                f"{lang}/transcript.{lang}.md",
            ]
        return []

    def _stage(self, job_id: str, rel: str, token: int) -> str:
        return self.artifacts.local_path(job_id, self.artifacts.fenced(rel, token))

    def _stage_json(self, job_id: str, rel: str, token: int, value: Any) -> None:
        self.artifacts.write_json(job_id, self.artifacts.fenced(rel, token), value)

    def _cfg_for(self, payload: dict[str, Any], langs: list[str] | None = None) -> Config:
        import copy

        cfg = copy.deepcopy(self.cfg)
        if langs:
            cfg.with_langs(langs)
        if payload.get("window_sec"):
            cfg.window_sec = float(payload["window_sec"])
            cfg.window_force = True
        if payload.get("window_overlap_sec") is not None:
            cfg.window_overlap_sec = float(payload["window_overlap_sec"])
        if payload.get("window_force"):
            cfg.window_force = True
        return cfg

    def _pipeline(self, job_id: str, cfg: Config) -> Pipeline:
        work = self.artifacts.job_dir(job_id)
        return Pipeline(cfg, work)

    def _split(self, lease: Lease) -> dict[str, Any]:
        task = lease.task
        job_id = task.job_id
        src = self.artifacts.local_path(job_id, "input.bin")
        if not Path(src).is_file():
            raise TaskError("input audio missing", retryable=False)
        token = lease.fencing_token
        wav = self._stage(job_id, "source.wav", token)
        try:
            to_wav(src, wav, self.cfg.sample_rate)
            duration = probe_duration(wav)
        except Exception as e:  # noqa: BLE001 — audited: wrapped in StepResult/BackendError
            raise TaskError(f"cannot read audio: {e}", retryable=False) from e
        if duration <= 0:
            raise TaskError("audio has zero duration", retryable=False)

        spec = task.payload
        window_force = bool(spec.get("window_force"))
        window_sec = float(spec.get("window_sec") or self.cfg.window_sec)
        overlap = float(spec.get("window_overlap_sec") or self.cfg.window_overlap_sec)
        auto_min = float(spec.get("window_auto_min_sec") or self.cfg.window_auto_min_sec)
        use_windows = window_force or duration > auto_min
        try:
            if use_windows:
                wins = plan_windows(duration, window_sec, overlap)
            else:
                wins = plan_windows(duration, max(duration, 0.01), 0.0)
        except ValueError as e:
            raise TaskError(f"window config invalid: {e}", retryable=False) from e

        windows_out = []
        for win in wins:
            rel = f"windows/win_{win.index:03d}.wav"
            dst = self._stage(job_id, rel, token)
            try:
                cut_audio(wav, dst, win.start, win.length, self.cfg.sample_rate)
            except AudioError as e:
                raise TaskError(f"window {win.index} cut failed: {e.reason}") from e
            windows_out.append(
                {
                    "index": win.index,
                    "start": win.start,
                    "length": win.length,
                    "keep_min": win.keep_min,
                    "keep_max": win.keep_max,
                    "wav": rel,
                    "digest": _sha256_file(dst),
                }
            )
        plan = {
            "duration": duration,
            "windowed": use_windows and len(wins) > 1,
            "windows": windows_out,
        }
        self._stage_json(job_id, "windows.json", token, plan)
        return plan

    def _asr(self, lease: Lease) -> dict[str, Any]:
        task = lease.task
        job_id = task.job_id
        win = _window_from_payload(task.payload["window"])
        wav = self.artifacts.local_path(job_id, task.payload["window_wav"])
        digest = _sha256_file(wav)
        cache_key = hashlib.sha256(
            f"asr|{digest}|{self.cfg.asr_backend}|{self.cfg.asr_model}".encode()
        ).hexdigest()
        hit = self.store.get(cache_key)
        if hit:
            self._stage_json(
                job_id, f"shards/asr_{win.index:03d}.json", lease.fencing_token, hit
            )
            return hit

        cfg = self._cfg_for(task.payload)
        pipe = self._pipeline(job_id, cfg)
        try:
            with self.guards.for_kind("asr").slot():
                res, tr = pipe.transcribe(wav)
        except CircuitOpen as e:
            raise TaskError(e.args[0]) from e
        if not res.ok:
            if res.data.get("empty"):
                tr = Transcript(language="zh", duration=win.length, segments=[])
            else:
                raise TaskError(res.reason)
        assert tr is not None
        kept = [s for s in tr.segments if keep_segment(s, win)]
        if not kept:
            out = {
                "language": tr.language,
                "duration": win.length,
                "silent": True,
                "segments": [],
                "window": win.index,
            }
        else:
            tr.segments = renumber_segments(kept)
            tr.duration = win.length
            out = _transcript_to_json(tr)
            out["silent"] = False
            out["window"] = win.index
        self._stage_json(job_id, f"shards/asr_{win.index:03d}.json", lease.fencing_token, out)
        self.store.put(cache_key, out)
        return out

    def _translate(self, lease: Lease) -> dict[str, Any]:
        task = lease.task
        job_id = task.job_id
        lang = task.payload["lang"]
        win = _window_from_payload(task.payload["window"])
        data = self.artifacts.read_json(job_id, task.payload["transcript"])
        rel = f"shards/tr_{win.index:03d}_{lang}.json"
        if data.get("silent") or not data.get("segments"):
            out = {"silent": True, "lang": lang, "window": win.index, "segments": []}
            self._stage_json(job_id, rel, lease.fencing_token, out)
            return out
        tr = _transcript_from_json(data)
        cfg = self._cfg_for(task.payload, langs=[lang])
        spec = cfg.langs[0]
        pipe = self._pipeline(job_id, cfg)
        try:
            with self.guards.for_kind("translate").slot():
                res, translated = pipe.translate_lang(tr, spec)
        except CircuitOpen as e:
            raise TaskError(e.args[0]) from e
        if not res.ok or translated is None:
            raise TaskError(res.reason)
        for seg, text in zip(tr.segments, translated):
            seg.translation = text
        out = _transcript_to_json(tr)
        out["silent"] = False
        out["lang"] = lang
        out["window"] = win.index
        self._stage_json(job_id, rel, lease.fencing_token, out)
        return out

    def _tts(self, lease: Lease) -> dict[str, Any]:
        task = lease.task
        job_id = task.job_id
        lang = task.payload["lang"]
        win = _window_from_payload(task.payload["window"])
        data = self.artifacts.read_json(job_id, task.payload["translated"])
        lang_dir = Path(self.artifacts.job_dir(job_id)) / f"w{win.index}" / lang
        lang_dir.mkdir(parents=True, exist_ok=True)
        wav_rel = f"shards/tts_{win.index:03d}_{lang}.wav"
        srt_rel = f"shards/tts_{win.index:03d}_{lang}.srt"
        rows_rel = f"shards/tts_{win.index:03d}_{lang}.json"

        if data.get("silent") or not data.get("segments"):
            sil = self._stage(job_id, wav_rel, lease.fencing_token)
            try:
                make_silence_wav(sil, win.keep_max, self.cfg.sample_rate)
            except AudioError as e:
                raise TaskError(f"window {win.index} silence failed: {e.reason}") from e
            write_srt([], self._stage(job_id, srt_rel, lease.fencing_token))
            out = {
                "silent": True,
                "lang": lang,
                "window": win.index,
                "wav": wav_rel,
                "srt": srt_rel,
                "rows": [],
            }
            self._stage_json(job_id, rows_rel, lease.fencing_token, out)
            return out

        tr = _transcript_from_json(data)
        cfg = self._cfg_for(task.payload, langs=[lang])
        spec = cfg.langs[0]
        pipe = self._pipeline(job_id, cfg)
        try:
            with self.guards.for_kind("tts").slot():
                res, durations, seg_wavs = pipe.synthesize_lang(
                    spec, tr.segments, lang_dir
                )
        except CircuitOpen as e:
            raise TaskError(e.args[0]) from e
        if not res.ok or durations is None or seg_wavs is None:
            raise TaskError(res.reason)
        plan = self.artifacts.read_json(job_id, "windows.json")
        windowed = bool(plan.get("windowed"))
        res, art = pipe.assemble_lang(
            spec,
            tr,
            durations,
            seg_wavs,
            lang_dir,
            total=win.keep_max if windowed else tr.duration,
            encode=False,
            tail_sec=0.0 if windowed else 1.0,
        )
        if not res.ok or art is None:
            raise TaskError(res.reason)
        self.artifacts.put_file(job_id, self.artifacts.fenced(wav_rel, lease.fencing_token), art.audio)
        self.artifacts.put_file(job_id, self.artifacts.fenced(srt_rel, lease.fencing_token), art.srt)
        rows = [
            {
                "start": round(s.start + (win.start if windowed else 0.0), 3),
                "end": round(s.end + (win.start if windowed else 0.0), 3),
                "text": s.text,
                "translation": s.translation,
            }
            for s in tr.segments
        ]
        out = {
            "silent": False,
            "lang": lang,
            "window": win.index,
            "wav": wav_rel,
            "srt": srt_rel,
            "rows": rows,
            "windowed": windowed,
        }
        self._stage_json(job_id, rows_rel, lease.fencing_token, out)
        return out

    def _assemble(self, lease: Lease) -> dict[str, Any]:
        task = lease.task
        job_id = task.job_id
        lang = task.payload["lang"]
        n = int(task.payload["windows"])
        plan = self.artifacts.read_json(job_id, "windows.json")
        windowed = bool(plan.get("windowed"))
        wavs: list[str] = []
        cues: list[SrtCue] = []
        rows: list[dict[str, Any]] = []
        for wi in range(n):
            meta = self.artifacts.read_json(job_id, f"shards/tts_{wi:03d}_{lang}.json")
            wavs.append(self.artifacts.local_path(job_id, meta["wav"]))
            win = plan["windows"][wi]
            offset = float(win["start"]) if windowed else 0.0
            parsed = parse_srt(self.artifacts.local_path(job_id, meta["srt"]))
            cues.extend(
                SrtCue(
                    start=round(c.start + offset, 3),
                    end=round(c.end + offset, 3),
                    text=c.text,
                )
                for c in parsed
            )
            rows.extend(meta.get("rows") or [])

        token = lease.fencing_token
        final_dir = Path(self.artifacts.job_dir(job_id)) / lang
        final_dir.mkdir(parents=True, exist_ok=True)
        full_wav = self._stage(job_id, f"{lang}/full.wav", token)
        mp3_path = self._stage(job_id, f"{lang}/podcast.{lang}.mp3", token)
        srt_path = self._stage(job_id, f"{lang}/podcast.{lang}.srt", token)
        md_path = self._stage(job_id, f"{lang}/transcript.{lang}.md", token)
        try:
            if len(wavs) == 1:
                shutil.copyfile(wavs[0], full_wav)
            else:
                concat_wavs(wavs, full_wav, self.cfg.sample_rate)
            mp3 = encode_mp3(full_wav, mp3_path, self.cfg.mp3_bitrate)
        except (AudioError, OSError) as e:
            raise TaskError(f"concat ({lang}): {e}") from e
        write_srt(sorted(cues, key=lambda c: c.start), srt_path)
        self._write_transcript(md_path, lang, float(plan["duration"]), rows, windowed)
        artifacts = {
            "audio": f"{lang}/podcast.{lang}.mp3",
            "srt": f"{lang}/podcast.{lang}.srt",
            "transcript": f"{lang}/transcript.{lang}.md",
        }
        return {"lang": lang, "artifacts": artifacts, "cues": len(cues), "mp3": mp3}

    def _finalize(self, lease: Lease) -> dict[str, Any]:
        job = self.store.get_job(lease.task.job_id)
        if job is None:
            raise TaskError("job missing", retryable=False)
        artifacts: dict[str, dict[str, str]] = {}
        for lang in job.langs:
            task = self.store.get_task(f"{job.job_id}:assemble:{lang}")
            if task is None or not task.result:
                raise TaskError(f"assemble result missing for {lang}")
            artifacts[lang] = task.result["artifacts"]
        return {"artifacts": artifacts}

    def _write_transcript(
        self,
        path: str,
        lang: str,
        duration: float,
        rows: list[dict[str, Any]],
        windowed: bool,
    ) -> None:
        from podtrans.config import LANG_NAMES

        name = LANG_NAMES.get(lang, lang)
        lines = [
            f"# Transcript — {name} ({lang})",
            "",
            (
                f"duration: {duration:.1f}s (windowed)"
                if windowed
                else f"Source language: zh  |  duration: {duration:.1f}s"
            ),
            "",
            "| # | time | original (zh) | translation |",
            "|---|------|---------------|-------------|",
        ]
        esc = "\\|"
        ordered = sorted(rows, key=lambda r: r["start"])
        for i, row in enumerate(ordered):
            text = str(row.get("text", "")).replace("|", esc)
            trans = str(row.get("translation", "")).replace("|", esc)
            lines.append(
                f"| {i} | {float(row['start']):.1f}-{float(row['end']):.1f}s | {text} | {trans} |"
            )
        Path(path).write_text("\n".join(lines), encoding="utf-8")
