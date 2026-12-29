"""Deterministic pipeline: the reliable path that the agent (and CLI default)
drives step by step. Every step returns StepResult(ok, reason); a failed step
propagates its reason instead of being silently swallowed.

Lifecycle: collect (inspect) -> classify (backend selection) -> transform
(ASR/translate/TTS) -> apply (align/assemble/export).
"""
from __future__ import annotations

import json
import os
import shutil
from dataclasses import dataclass, field
from pathlib import Path

from podtrans.backends import registry
from podtrans.backends.base import BackendError
from podtrans.config import Config, LangSpec
from podtrans.core.align import compute_placements
from podtrans.core.audio import (
    AudioError,
    assemble_timeline,
    concat_wavs,
    cut_audio,
    encode_mp3,
    make_silence_wav,
    probe_duration,
    to_wav,
)
from podtrans.core.cache import (
    Cache,
    default_cache_root,
    make_translate_key,
    make_tts_key,
)
from podtrans.core.chunks import chunk_segments, context_for
from podtrans.core.models import Segment, StepResult, Transcript
from podtrans.core.separate import mix_with_accompaniment, separate_demucs
from podtrans.core.srt import SrtCue, parse_srt, write_srt
from podtrans.core.textnorm import normalize
from podtrans.core.windows import (
    Window,
    keep_segment,
    plan_windows,
    renumber_segments,
)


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
        cache_root: Path | None = None
        if cfg.cache_enabled:
            cache_root = Path(cfg.cache_dir) if cfg.cache_dir else default_cache_root()
        self.t_cache = Cache(cache_root, "translate")
        self.a_cache = Cache(cache_root, "tts")

    # -- steps -----------------------------------------------------------
    def inspect(self, audio_path: str) -> StepResult:
        try:
            dur = probe_duration(audio_path)
        except Exception as e:  # noqa: BLE001 — audited: wrapped in StepResult/BackendError
            return StepResult.failure(f"cannot read audio: {e}")
        if dur <= 0:
            return StepResult.failure(f"audio has zero duration: {audio_path}")
        return StepResult.success(duration=round(dur, 3), path=audio_path)

    def transcribe(self, audio_path: str) -> tuple[StepResult, Transcript | None]:
        try:
            tr = self.asr.transcribe(audio_path)
        except BackendError as e:
            res = StepResult.failure(e.reason)
            res.data["empty"] = e.empty
            return res, None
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
            model = self.cfg.llm.model
            for ci, chunk in enumerate(chunks):
                before, after = context_for(chunks, ci)
                texts = [s.text for s in chunk]
                keys = [make_translate_key(t, spec.code, glossary, model) for t in texts]
                cached: list[str | None] = [self.t_cache.get_text(k) for k in keys]
                missing_idx = [i for i, c in enumerate(cached) if c is None]
                if missing_idx:
                    out = self.translate.translate_batch(
                        [texts[i] for i in missing_idx],
                        target_lang=spec.code,
                        context_before=before,
                        context_after=after,
                        glossary=glossary,
                    )
                    if len(out) != len(missing_idx):
                        return StepResult.failure(
                            f"translate returned {len(out)} for "
                            f"{len(missing_idx)} segments"
                        ), None
                    for j, i in enumerate(missing_idx):
                        if not isinstance(out[j], str):
                            return StepResult.failure(
                                f"translate returned non-text for segment {i}"
                            ), None
                        self.t_cache.put_text(keys[i], out[j])
                        cached[i] = out[j]
                translated.extend(c for c in cached if c is not None)
            for seg, t in zip(transcript.segments, translated):
                seg.translation = t
            return StepResult.success(
                chunks=len(chunks), **self.t_cache.stats()
            ), translated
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
            key = make_tts_key(text, spec.voice, 1.0)
            hit = self.a_cache.get_audio(key)
            if hit is not None:
                cached_wav, dur = hit
                shutil.copyfile(cached_wav, wav_path)
                durations.append(dur)
                seg_wavs.append(str(wav_path))
                continue
            try:
                dur = self.tts.synthesize(text, spec.voice, 1.0, str(mp3_path))
            except BackendError as e:
                return StepResult.failure(
                    f"TTS failed on segment {i} ({spec.code}): {e.reason}"
                ), None, None
            try:
                to_wav(str(mp3_path), str(wav_path), self.cfg.sample_rate)
            except Exception as e:  # noqa: BLE001 — audited: wrapped in StepResult/BackendError
                return StepResult.failure(f"decode failed on segment {i}: {e}"), None, None
            self.a_cache.put_audio(key, str(wav_path), dur)
            durations.append(dur)
            seg_wavs.append(str(wav_path))
        return StepResult.success(
            segments=len(segments), **self.a_cache.stats()
        ), durations, seg_wavs

    def assemble_lang(
        self,
        spec: LangSpec,
        transcript: Transcript,
        durations: list[float],
        seg_wavs: list[str],
        lang_dir: Path,
        total: float | None = None,
        encode: bool = True,
        tail_sec: float = 1.0,
        accomp: str = "",
    ) -> tuple[StepResult, LangArtifacts | None]:
        """Align to original timeline, re-synthesize overflow segments faster,
        assemble final audio + SRT + transcript.

        total: timeline length (defaults to transcript.duration; windowed runs
        pass the exact window length). encode=False keeps art.audio as WAV.
        accomp: original accompaniment WAV to mix under the translated speech
        (source separation mode only; empty = no mix)."""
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
                    key = make_tts_key(text, spec.voice, p.rate)
                    hit = self.a_cache.get_audio(key)
                    if hit is not None:
                        cached_wav, dur = hit
                        shutil.copyfile(cached_wav, seg_wavs[p.seg_idx])
                        p.dur = round(dur / p.rate, 3)
                        continue
                    try:
                        dur = self.tts.synthesize(text, spec.voice, p.rate, str(mp3_path))
                    except BackendError as e:
                        return StepResult.failure(
                            f"TTS re-synthesis failed (seg {p.seg_idx}, "
                            f"rate {p.rate}): {e.reason}"
                        ), None
                    to_wav(str(mp3_path), seg_wavs[p.seg_idx], self.cfg.sample_rate)
                    self.a_cache.put_audio(key, seg_wavs[p.seg_idx], dur)
                    p.dur = round(dur / p.rate, 3)
            total = transcript.duration if total is None else total
            wav_out = lang_dir / "full.wav"
            assemble_timeline(
                placements, seg_wavs, total, str(wav_out), self.cfg.sample_rate,
                tail_sec=tail_sec,
            )
            if accomp:
                mixed = lang_dir / "full_mixed.wav"
                mix_with_accompaniment(
                    str(wav_out), accomp, str(mixed),
                    self.cfg.sample_rate, self.cfg.accompaniment_gain,
                )
                wav_out = mixed
            if not encode:
                art.audio = str(wav_out)
                art.segment_wavs = seg_wavs
                art.placements = placements
                art.srt = str(lang_dir / f"podcast.{spec.code}.srt")
                write_srt(
                    [
                        SrtCue(
                            start=round(p.start, 3),
                            end=round(p.start + p.dur, 3),
                            text=normalize(segments[p.seg_idx].translation, spec.code),
                        )
                        for p in placements
                    ],
                    art.srt,
                )
                art.transcript = str(lang_dir / f"transcript.{spec.code}.md")
                self._write_transcript(art.transcript, transcript, spec)
                return StepResult.success(wav=art.audio, srt=art.srt), art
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
        except Exception as e:  # noqa: BLE001 — audited: wrapped in StepResult/BackendError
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
    def _maybe_separate(
        self, audio_path: str, result: PipelineResult
    ) -> tuple[str, str]:
        """cfg.separate: demucs split before ASR.

        ASR then runs on the vocal stem (cleaner transcription) and the
        accompaniment is returned for re-mixing. A failed separation is an
        explicit failed step — the pipeline never silently degrades to the
        unmixed path."""
        if not self.cfg.separate:
            return audio_path, ""
        sep = separate_demucs(
            audio_path,
            str(self.work_dir / "separation"),
            self.cfg.demucs_model,
            self.cfg.demucs_device,
        )
        if not sep.ok:
            result.step("separate", StepResult.failure(sep.reason))
            result.ok, result.reason = False, sep.reason
            return audio_path, ""
        result.step(
            "separate",
            StepResult.success(vocals=sep.vocals, accomp=sep.accomp),
        )
        return sep.vocals, sep.accomp

    def run(self, audio_path: str, specs: list[LangSpec]) -> PipelineResult:
        result = PipelineResult(ok=True)
        result.step("inspect", self.inspect(audio_path))
        if not result.steps[-1].ok:
            result.ok, result.reason = False, result.steps[-1].reason
            return result
        result.source_duration = result.steps[-1].data["duration"]

        if self.cfg.window_force or result.source_duration > self.cfg.window_auto_min_sec:
            try:
                wins = plan_windows(
                    result.source_duration,
                    self.cfg.window_sec,
                    self.cfg.window_overlap_sec,
                )
            except ValueError as e:
                result.ok, result.reason = False, f"window config invalid: {e}"
                return result
            if len(wins) > 1:
                return self._run_windowed(audio_path, specs, result)

        asr_src, accomp = self._maybe_separate(audio_path, result)
        if not result.ok:
            return result

        res, transcript = self.transcribe(asr_src)
        result.step("transcribe", res)
        if not res.ok:
            result.ok, result.reason = False, res.reason
            return result
        assert transcript is not None

        for spec in specs:
            lang_dir = self.work_dir / spec.code
            res, _ = self.translate_lang(transcript, spec)
            result.step(f"translate:{spec.code}", res)
            if not res.ok:
                result.ok, result.reason = False, res.reason
                return result
            synth = self.synthesize_lang(spec, transcript.segments, lang_dir)
            result.step(f"tts:{spec.code}", synth[0])
            if not synth[0].ok:
                result.ok, result.reason = False, synth[0].reason
                return result
            durations = synth[1]
            seg_wavs = synth[2]
            if durations is None or seg_wavs is None:
                result.ok, result.reason = False, synth[0].reason
                return result
            res, artifacts = self.assemble_lang(
                spec, transcript, durations, seg_wavs, lang_dir, accomp=accomp,
            )
            result.step(f"assemble:{spec.code}", res)
            if not res.ok:
                result.ok, result.reason = False, res.reason
                return result
            assert artifacts is not None
            result.artifacts[spec.code] = artifacts
        return result

    def _silence_window(
        self, wi: int, win: Window, specs, agg, accomp_path: str = ""
    ) -> str | None:
        """Fill one silent window with exact-length silence per language.

        In separation mode the original accompaniment already carries the
        window's audio, so it is appended directly (music keeps playing
        through speech-free windows). Returns an error reason on failure,
        None on success."""
        for spec in specs:
            if accomp_path:
                agg[spec.code]["wavs"].append(accomp_path)
                continue
            lang_dir = self.work_dir / f"w{wi}" / spec.code
            lang_dir.mkdir(parents=True, exist_ok=True)
            sil = lang_dir / "silence.wav"
            try:
                make_silence_wav(str(sil), win.keep_max, self.cfg.sample_rate)
            except AudioError as e:
                return f"window {wi} silence failed: {e.reason}"
            agg[spec.code]["wavs"].append(str(sil))
        return None

    def _run_windowed(
        self,
        audio_path: str,
        specs: list[LangSpec],
        result: PipelineResult,
    ) -> PipelineResult:
        """Batch a long input window by window, then stitch artifacts back.

        Segments belong to the window containing their start; segments in an
        overlap tail are dropped (the next window covers them), so per-window
        audio can be concatenated seamlessly at segment boundaries. Silent
        windows contribute exact-length silence to keep the total duration.
        """
        wins = plan_windows(
            result.source_duration, self.cfg.window_sec, self.cfg.window_overlap_sec
        )
        result.step(
            "windowed",
            StepResult.success(
                windows=len(wins),
                window_sec=self.cfg.window_sec,
                overlap_sec=self.cfg.window_overlap_sec,
            ),
        )
        agg: dict[str, dict[str, list]] = {
            spec.code: {"wavs": [], "cues": [], "rows": []} for spec in specs
        }
        asr_src, accomp = self._maybe_separate(audio_path, result)
        if not result.ok:
            return result
        for wi, win in enumerate(wins):
            win_wav = self.work_dir / f"win_{wi:03d}.wav"
            try:
                cut_audio(
                    asr_src, str(win_wav), win.start, win.length, self.cfg.sample_rate
                )
            except AudioError as e:
                result.ok, result.reason = False, f"window {wi} cut failed: {e.reason}"
                return result
            win_accomp = ""
            if accomp:
                win_accomp = str(self.work_dir / f"win_{wi:03d}_accomp.wav")
                try:
                    cut_audio(
                        accomp, win_accomp, win.start, win.length,
                        self.cfg.sample_rate,
                    )
                except AudioError as e:
                    result.ok, result.reason = False, (
                        f"window {wi} accompaniment cut failed: {e.reason}"
                    )
                    return result
            res, tr = self.transcribe(str(win_wav))
            if not res.ok and res.data.get("empty"):
                # silent window (e.g. trailing tail shorter than min speech):
                # expected, not an error — timeline stays aligned via silence
                result.step(
                    f"transcribe:w{wi}",
                    StepResult.success(segments=0, silent=True),
                )
                reason = self._silence_window(wi, win, specs, agg, win_accomp)
                if reason:
                    result.ok, result.reason = False, reason
                    return result
                continue
            result.step(f"transcribe:w{wi}", res)
            if not res.ok:
                result.ok, result.reason = False, res.reason
                return result
            assert tr is not None
            kept = [s for s in tr.segments if keep_segment(s, win)]
            if not kept:
                # window with no speech: silence placeholder keeps the
                # concatenated timeline aligned to the source duration
                reason = self._silence_window(wi, win, specs, agg, win_accomp)
                if reason:
                    result.ok, result.reason = False, reason
                    return result
                continue
            tr.segments = renumber_segments(kept)
            for spec in specs:
                lang_dir = self.work_dir / f"w{wi}" / spec.code
                res, _ = self.translate_lang(tr, spec)
                result.step(f"translate:{spec.code}:w{wi}", res)
                if not res.ok:
                    result.ok, result.reason = False, res.reason
                    return result
                synth = self.synthesize_lang(spec, tr.segments, lang_dir)
                result.step(f"tts:{spec.code}:w{wi}", synth[0])
                if not synth[0].ok:
                    result.ok, result.reason = False, synth[0].reason
                    return result
                durations, seg_wavs = synth[1], synth[2]
                if durations is None or seg_wavs is None:
                    result.ok, result.reason = False, synth[0].reason
                    return result
                res, art = self.assemble_lang(
                    spec, tr, durations, seg_wavs, lang_dir,
                    total=win.keep_max, encode=False, tail_sec=0.0,
                    accomp=win_accomp,
                )
                result.step(f"assemble:{spec.code}:w{wi}", res)
                if not res.ok:
                    result.ok, result.reason = False, res.reason
                    return result
                assert art is not None
                agg[spec.code]["wavs"].append(art.audio)
                try:
                    cues = parse_srt(art.srt)
                except Exception as e:  # noqa: BLE001 — audited: wrapped in StepResult/BackendError
                    result.ok, result.reason = False, (
                        f"window {wi} srt parse failed: {e}"
                    )
                    return result
                agg[spec.code]["cues"].extend(
                    SrtCue(
                        start=round(c.start + win.start, 3),
                        end=round(c.end + win.start, 3),
                        text=c.text,
                    )
                    for c in cues
                )
                agg[spec.code]["rows"].extend(
                    (
                        round(s.start + win.start, 1),
                        round(s.end + win.start, 1),
                        s.text,
                        s.translation,
                    )
                    for s in tr.segments
                )
        # -- stitch per language -----------------------------------------
        for spec in specs:
            final_dir = self.work_dir / spec.code
            final_dir.mkdir(parents=True, exist_ok=True)
            try:
                full_wav = concat_wavs(
                    agg[spec.code]["wavs"], str(final_dir / "full.wav"),
                    self.cfg.sample_rate,
                )
                art = LangArtifacts(lang=spec.code)
                art.audio = encode_mp3(
                    full_wav,
                    str(final_dir / f"podcast.{spec.code}.mp3"),
                    self.cfg.mp3_bitrate,
                )
                cues = sorted(agg[spec.code]["cues"], key=lambda c: c.start)
                art.srt = str(final_dir / f"podcast.{spec.code}.srt")
                write_srt(cues, art.srt)
                art.transcript = str(final_dir / f"transcript.{spec.code}.md")
                self._write_transcript_rows(
                    art.transcript, spec, result.source_duration,
                    sorted(agg[spec.code]["rows"], key=lambda r: r[0]),
                )
                # verify_only counts placements; final cue count is the
                # segment count of the stitched transcript
                art.placements = [None] * len(cues)
            except (AudioError, OSError) as e:
                result.ok, result.reason = False, f"concat ({spec.code}): {e}"
                return result
            result.artifacts[spec.code] = art
            result.step(f"assemble:{spec.code}", StepResult.success(cues=len(cues)))
        return result

    def _write_transcript_rows(
        self,
        path: str,
        spec: LangSpec,
        duration: float,
        rows: list[tuple[float, float, str, str]],
    ) -> None:
        lines = [
            f"# Transcript — {spec.name} ({spec.code})",
            "",
            f"duration: {duration:.1f}s (windowed)",
            "",
            "| # | time | original (zh) | translation |",
            "|---|------|---------------|-------------|",
        ]
        esc = "\\|"
        for i, (start, end, text, translation) in enumerate(rows):
            lines.append(
                f"| {i} | {start:.1f}-{end:.1f}s | {text.replace('|', esc)} "
                f"| {translation.replace('|', esc)} |"
            )
        Path(path).write_text("\n".join(lines), encoding="utf-8")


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
