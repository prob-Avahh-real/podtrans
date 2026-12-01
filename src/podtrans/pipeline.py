"""Deterministic pipeline: the reliable path that the agent (and CLI default)
drives step by step. Every step returns StepResult(ok, reason); a failed step
propagates its reason instead of being silently swallowed.

Lifecycle: collect (inspect) -> classify (backend selection) -> transform
(ASR/translate/TTS) -> apply (align/assemble/export).
"""
from __future__ import annotations

import json
import os
from dataclasses import dataclass, field
from pathlib import Path

from podtrans.backends import registry
from podtrans.backends.base import BackendError
from podtrans.config import Config, LangSpec
from podtrans.core.align import compute_placements
from podtrans.core.audio import (
    assemble_timeline,
    encode_mp3,
    probe_duration,
    to_wav,
)
from podtrans.core.chunks import chunk_segments, context_for
from podtrans.core.models import Segment, StepResult, Transcript
from podtrans.core.srt import SrtCue, write_srt
from podtrans.core.textnorm import normalize


@dataclass
class LangArtifacts:
    lang: str
    audio: str = ""            # final mp3
    srt: str = ""
    transcript: str = ""
    segment_wavs: list[str] = field(default_factory=list)
    placements: list = field(default_factory=list)


@dataclass
class PipelineResult:
    ok: bool
    reason: str = ""
    artifacts: dict[str, LangArtifacts] = field(default_factory=dict)
    steps: list[StepResult] = field(default_factory=list)
    source_duration: float = 0.0

    def step(self, name: str, res: StepResult) -> StepResult:
        self.steps.append(res)
        if not res.ok:
            res.data["step"] = name
        return res


class Pipeline:
    """Run the full transform for one input file. Backends come from the
    registry; all thresholds from Config."""

    def __init__(self, cfg: Config, work_dir: str):
        self.cfg = cfg
        self.work_dir = Path(work_dir)
        self.work_dir.mkdir(parents=True, exist_ok=True)
        self.asr = registry.create_asr(cfg.asr_backend, cfg)
        self.translate = registry.create_translate(cfg.translate_backend, cfg)
        self.tts = registry.create_tts(cfg.tts_backend, cfg)

    # -- steps -----------------------------------------------------------
    def inspect(self, audio_path: str) -> StepResult:
        try:
            dur = probe_duration(audio_path)
        except Exception as e:
            return StepResult.failure(f"cannot read audio: {e}")
        if dur <= 0:
            return StepResult.failure(f"audio has zero duration: {audio_path}")
        return StepResult.success(duration=round(dur, 3), path=audio_path)

    def transcribe(self, audio_path: str) -> tuple[StepResult, Transcript | None]:
        try:
            tr = self.asr.transcribe(audio_path)
        except BackendError as e:
            return StepResult.failure(e.reason), None
        return StepResult.success(
            language=tr.language, duration=tr.duration, segments=len(tr.segments)
        ), tr

    def translate_lang(
        self, transcript: Transcript, spec: LangSpec
    ) -> tuple[StepResult, list[str] | None]:
        """Translate all segments into one language, chunked with context."""
        glossary = {
            src: per_lang.get(spec.code, "")
            for src, per_lang in self.cfg.glossary().items()
        }
        glossary = {k: v for k, v in glossary.items() if v}
        try:
            chunks = chunk_segments(transcript.segments, self.cfg.max_chunk_chars)
            translated: list[str] = []
            for ci, chunk in enumerate(chunks):
                before, after = context_for(chunks, ci)
                texts = [s.text for s in chunk]
                out = self.translate.translate_batch(
                    texts,
                    target_lang=spec.code,
                    context_before=before,
                    context_after=after,
                    glossary=glossary,
                )
                if len(out) != len(texts):
                    return StepResult.failure(
                        f"translate returned {len(out)} for {len(texts)} segments"
                    ), None
                translated.extend(out)
            for seg, t in zip(transcript.segments, translated):
                seg.translation = t
            return StepResult.success(chunks=len(chunks)), translated
        except BackendError as e:
            return StepResult.failure(e.reason), None

    def synthesize_lang(
        self, spec: LangSpec, segments: list[Segment], lang_dir: Path
    ) -> tuple[StepResult, list[float] | None, list[str] | None]:
        """TTS every segment at natural rate; returns durations."""
        lang_dir.mkdir(parents=True, exist_ok=True)
        durations: list[float] = []
        seg_wavs: list[str] = []
        for i, seg in enumerate(segments):
            text = normalize(seg.translation, spec.code)
            mp3_path = lang_dir / f"seg_{i:04d}.mp3"
            wav_path = lang_dir / f"seg_{i:04d}.wav"
            try:
                dur = self.tts.synthesize(text, spec.voice, 1.0, str(mp3_path))
            except BackendError as e:
                return StepResult.failure(
                    f"TTS failed on segment {i} ({spec.code}): {e.reason}"
                ), None, None
            try:
                to_wav(str(mp3_path), str(wav_path), self.cfg.sample_rate)
            except Exception as e:
                return StepResult.failure(f"decode failed on segment {i}: {e}"), None, None
            durations.append(dur)
            seg_wavs.append(str(wav_path))
        return StepResult.success(segments=len(segments)), durations, seg_wavs

    def assemble_lang(
        self,
        spec: LangSpec,
        transcript: Transcript,
        durations: list[float],
        seg_wavs: list[str],
        lang_dir: Path,
    ) -> tuple[StepResult, LangArtifacts | None]:
        """Align to original timeline, re-synthesize overflow segments faster,
        assemble final audio + SRT + transcript."""
        art = LangArtifacts(lang=spec.code)
        segments = transcript.segments
        try:
            placements = compute_placements(
                segments, durations, self.cfg.rate_cap
            )
            # re-synthesize overflowing segments with the computed rate
            for p in placements:
                if p.rate > 1.01:
                    seg = segments[p.seg_idx]
                    text = normalize(seg.translation, spec.code)
                    mp3_path = lang_dir / f"seg_{p.seg_idx:04d}.mp3"
                    try:
                        dur = self.tts.synthesize(text, spec.voice, p.rate, str(mp3_path))
                    except BackendError as e:
                        return StepResult.failure(
                            f"TTS re-synthesis failed (seg {p.seg_idx}, "
                            f"rate {p.rate}): {e.reason}"
                        ), None
                    to_wav(str(mp3_path), seg_wavs[p.seg_idx], self.cfg.sample_rate)
                    p.dur = round(dur / p.rate, 3)
            total = transcript.duration
            wav_out = lang_dir / "full.wav"
            assemble_timeline(
                placements, seg_wavs, total, str(wav_out), self.cfg.sample_rate
            )
            art.audio = encode_mp3(
                str(wav_out),
                str(lang_dir / f"podcast.{spec.code}.mp3"),
                self.cfg.mp3_bitrate,
            )
            art.segment_wavs = seg_wavs
            art.placements = placements
            # SRT from final placements
            cues = [
                SrtCue(
                    start=round(p.start, 3),
                    end=round(p.start + p.dur, 3),
                    text=normalize(segments[p.seg_idx].translation, spec.code),
                )
                for p in placements
            ]
            art.srt = str(lang_dir / f"podcast.{spec.code}.srt")
            write_srt(cues, art.srt)
            art.transcript = str(lang_dir / f"transcript.{spec.code}.md")
            self._write_transcript(art.transcript, transcript, spec)
        except Exception as e:
            return StepResult.failure(f"assemble failed ({spec.code}): {e}"), None
        return StepResult.success(audio=art.audio, srt=art.srt, transcript=art.transcript), art

    def _write_transcript(self, path: str, transcript: Transcript, spec: LangSpec) -> None:
        lines = [
            f"# Transcript — {spec.name} ({spec.code})",
            "",
            f"Source language: {transcript.language}  |  duration: {transcript.duration:.1f}s",
            "",
            "| # | time | original (zh) | translation |",
            "|---|------|---------------|-------------|",
        ]
        for seg in transcript.segments:
            t = seg.text.replace("|", "\\|")
            tr = seg.translation.replace("|", "\\|")
            lines.append(
                f"| {seg.idx} | {seg.start:.1f}-{seg.end:.1f}s | {t} | {tr} |"
            )
        Path(path).write_text("\n".join(lines), encoding="utf-8")

    # -- orchestration ----------------------------------------------------
    def run(self, audio_path: str, specs: list[LangSpec]) -> PipelineResult:
        result = PipelineResult(ok=True)
        result.step("inspect", self.inspect(audio_path))
        if not result.steps[-1].ok:
            result.ok, result.reason = False, result.steps[-1].reason
            return result
        result.source_duration = result.steps[-1].data["duration"]

        res, transcript = self.transcribe(audio_path)
        result.step("transcribe", res)
        if not res.ok:
            result.ok, result.reason = False, res.reason
            return result
        assert transcript is not None

        for spec in specs:
            lang_dir = self.work_dir / spec.code
            res, translations = self.translate_lang(transcript, spec)
            result.step(f"translate:{spec.code}", res)
            if not res.ok:
                result.ok, result.reason = False, res.reason
                return result
            res = self.synthesize_lang(spec, transcript.segments, lang_dir)
            result.step(f"tts:{spec.code}", res[0])
            if not res[0].ok:
                result.ok, result.reason = False, res[0].reason
                return result
            durations = res[1]
            seg_wavs = res[2]
            if durations is None or seg_wavs is None:
                result.ok, result.reason = False, res[0].reason
                return result
            res, artifacts = self.assemble_lang(
                spec, transcript, durations, seg_wavs, lang_dir
            )
            result.step(f"assemble:{spec.code}", res)
            if not res.ok:
                result.ok, result.reason = False, res.reason
                return result
            assert artifacts is not None
            result.artifacts[spec.code] = artifacts
        return result


def save_meta(result: PipelineResult, work_dir: str, input_path: str) -> str:
    meta = {
        "input": input_path,
        "ok": result.ok,
        "reason": result.reason,
        "source_duration": result.source_duration,
        "steps": [{"ok": s.ok, "reason": s.reason, "data": s.data} for s in result.steps],
        "artifacts": {
            code: {"audio": a.audio, "srt": a.srt, "transcript": a.transcript}
            for code, a in result.artifacts.items()
        },
    }
    path = os.path.join(work_dir, "result.json")
    with open(path, "w", encoding="utf-8") as f:
        json.dump(meta, f, ensure_ascii=False, indent=2)
    return path
