"""Audio primitives: ffprobe/ffmpeg wrappers + timeline assembly.

Assembly strategy: every segment is decoded to 24 kHz mono PCM and placed at
its computed offset in a single WAV (exact sample placement, no filter graphs,
no per-episode ffmpeg filter limits), then the WAV is encoded to MP3.
"""
from __future__ import annotations

import subprocess
import wave

from .models import Placement


class AudioError(Exception):
    def __init__(self, reason: str):
        self.reason = reason
        super().__init__(reason)


def _wav_duration(path: str) -> float | None:
    """Duration from a PCM WAV header. None if the file is not a readable WAV."""
    try:
        with wave.open(path, "rb") as wav:
            rate = wav.getframerate()
            if rate <= 0:
                return None
            return wav.getnframes() / float(rate)
    except (wave.Error, EOFError, OSError):
        return None


def probe_duration(path: str) -> float:
    try:
        out = subprocess.run(  # noqa: PLW1510 — audited: wrapped in StepResult/BackendError
            [
                "ffprobe", "-v", "error", "-show_entries", "format=duration",
                "-of", "default=noprint_wrappers=1:nokey=1", path,
            ],
            capture_output=True, text=True, timeout=60,
        )
    except (FileNotFoundError, subprocess.TimeoutExpired) as e:
        raise AudioError(f"ffprobe failed: {e}") from e
    if out.returncode != 0:
        raise AudioError(f"ffprobe failed on {path}: {out.stderr.strip()[:200]}")
    raw = out.stdout.strip()
    try:
        dur = float(raw)
    except ValueError:
        dur = None
    # Empty / sliver WAVs (0 frames) make ffprobe print "N/A". Fall back to
    # the WAV header so callers see 0.0 instead of crashing.
    if dur is None or raw in {"N/A", "nan", "NaN"}:
        wav_dur = _wav_duration(path)
        if wav_dur is not None:
            return wav_dur
        raise AudioError(f"ffprobe output unparseable for {path}")
    return dur


def _run_ffmpeg(args: list[str], reason: str) -> None:
    try:
        out = subprocess.run(  # noqa: PLW1510 — audited: wrapped in StepResult/BackendError
            ["ffmpeg", "-y", "-v", "error", *args],
            capture_output=True, text=True, timeout=600,
        )
    except (FileNotFoundError, subprocess.TimeoutExpired) as e:
        raise AudioError(f"ffmpeg failed: {e}") from e
    if out.returncode != 0:
        raise AudioError(f"{reason}: {out.stderr.strip()[:300]}")


def to_wav(src: str, dst: str, sample_rate: int = 24000) -> str:
    """Decode any ffmpeg-readable audio to mono PCM WAV at sample_rate Hz."""
    _run_ffmpeg(
        ["-i", src, "-ar", str(sample_rate), "-ac", "1", "-f", "wav", dst],
        f"decode failed: {src}",
    )
    return dst


def assemble_timeline(
    placements: list[Placement],
    seg_wavs: list[str],
    total: float,
    out_wav: str,
    sample_rate: int = 24000,
    tail_sec: float = 1.0,
) -> str:
    """Place each segment WAV at its offset; silence everywhere else.

    tail_sec: trailing silence appended to the timeline (single-pass runs
    keep 1s; windowed runs pass 0 so concatenated windows stay exact)."""
    if len(placements) != len(seg_wavs):
        raise AudioError(
            f"placements ({len(placements)}) != segment files ({len(seg_wavs)})"
        )
    n_frames = int((total + tail_sec) * sample_rate)
    with wave.open(out_wav, "wb") as out:
        out.setnchannels(1)
        out.setsampwidth(2)
        out.setframerate(sample_rate)
        buf = bytearray(n_frames * 2)
        for p, wav_path in zip(placements, seg_wavs):
            with wave.open(wav_path, "rb") as seg:
                if seg.getframerate() != sample_rate or seg.getnchannels() != 1:
                    raise AudioError(
                        f"segment {wav_path} is {seg.getnchannels()}ch/"
                        f"{seg.getframerate()}Hz; expected 1ch/{sample_rate}Hz"
                    )
                frames = seg.readframes(seg.getnframes())
            offset = int(p.start * sample_rate) * 2
            if offset < 0 or offset >= len(buf):
                raise AudioError(
                    f"placement {p.start}s is outside the timeline "
                    f"(0..{total:.1f}s); refusing to shift audio"
                )
            end = min(offset + len(frames), len(buf))
            buf[offset:end] = frames[: end - offset]
        out.writeframes(bytes(buf))
    return out_wav


def encode_mp3(src_wav: str, dst: str, bitrate: str = "64k") -> str:
    _run_ffmpeg(
        ["-i", src_wav, "-codec:a", "libmp3lame", "-b:a", bitrate, dst],
        f"mp3 encode failed: {src_wav}",
    )
    return dst


def make_silence_wav(path: str, seconds: float, sample_rate: int = 24000) -> str:
    _run_ffmpeg(
        ["-f", "lavfi", "-i", f"anullsrc=r={sample_rate}:cl=mono",
         "-t", str(seconds), "-f", "wav", path],
        f"silence generation failed: {path}",
    )
    return path


def cut_audio(
    src: str, dst: str, start: float, length: float, sample_rate: int = 24000
) -> str:
    """Cut [start, start+length) from a long file to mono PCM WAV.

    -ss before -i seeks fast (keyframe-ish) but re-encodes, so the cut is
    sample-accurate at the requested timestamps.
    """
    _run_ffmpeg(
        ["-ss", str(start), "-t", str(length), "-i", src,
         "-ar", str(sample_rate), "-ac", "1", "-f", "wav", dst],
        f"cut failed: {src}",
    )
    return dst


def concat_wavs(wav_paths: list[str], out_wav: str, sample_rate: int = 24000) -> str:
    """Concatenate same-format PCM WAVs (1ch/16-bit/sample_rate) back to back.

    Pure-wave concatenation (no ffmpeg), since window outputs are always the
    exact format we assemble ourselves."""
    if not wav_paths:
        raise AudioError("concat_wavs: no inputs")
    with wave.open(out_wav, "wb") as out:
        out.setnchannels(1)
        out.setsampwidth(2)
        out.setframerate(sample_rate)
        for path in wav_paths:
            with wave.open(path, "rb") as w:
                if (
                    w.getframerate() != sample_rate
                    or w.getnchannels() != 1
                    or w.getsampwidth() != 2
                ):
                    raise AudioError(
                        f"concat: {path} is {w.getnchannels()}ch/"
                        f"{w.getframerate()}Hz/{w.getsampwidth()}B; "
                        f"expected 1ch/{sample_rate}Hz/2B"
                    )
                out.writeframes(w.readframes(w.getnframes()))
    return out_wav
