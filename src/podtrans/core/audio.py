"""Audio primitives: ffprobe/ffmpeg wrappers + timeline assembly.

Assembly strategy: every segment is decoded to 24 kHz mono PCM and placed at
its computed offset in a single WAV (exact sample placement, no filter graphs,
no per-episode ffmpeg filter limits), then the WAV is encoded to MP3.
"""
from __future__ import annotations

import subprocess
import wave
from pathlib import Path

from .models import Placement


class AudioError(Exception):
    def __init__(self, reason: str):
        self.reason = reason
        super().__init__(reason)


def probe_duration(path: str) -> float:
    try:
        out = subprocess.run(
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
    try:
        return float(out.stdout.strip())
    except ValueError as e:
        raise AudioError(f"ffprobe output unparseable for {path}") from e


def _run_ffmpeg(args: list[str], reason: str) -> None:
    try:
        out = subprocess.run(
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
) -> str:
    """Place each segment WAV at its offset; silence everywhere else."""
    if len(placements) != len(seg_wavs):
        raise AudioError(
            f"placements ({len(placements)}) != segment files ({len(seg_wavs)})"
        )
    n_frames = int(total * sample_rate) + sample_rate  # +1 s tail silence
    out = wave.open(out_wav, "wb")
    out.setnchannels(1)
    outsampwidth = None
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
        end = min(offset + len(frames), len(buf))
        buf[offset:end] = frames[: end - offset]
    out.writeframes(bytes(buf))
    out.close()
    return out_wav


def encode_mp3(src_wav: str, dst: str, bitrate: str = "64k") -> str:
    _run_ffmpeg(
        ["-i", src_wav, "-codec:a", "libmp3lame", "-b:a", bitrate, dst],
        f"mp3 encode failed: {src_wav}",
    )
    return dst


def make_silence_wav(path: str, seconds: float, sample_rate: int = 24000) -> str:
    _run_ffmpeg(
        ["-f", "lavfi", "-i", "anullsrc=r=%d:cl=mono" % sample_rate,
         "-t", str(seconds), "-f", "wav", path],
        f"silence generation failed: {path}",
    )
    return path
