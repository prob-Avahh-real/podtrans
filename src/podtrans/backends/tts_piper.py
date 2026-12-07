"""Piper local TTS backend: onnx inference, no network, no API key.

Model: a Piper voice pair (.onnx + .json sidecar) e.g. en_US-lessac-medium.
Download one with `podtrans piper-voice <name>` (HuggingFace rhasspy/piper-voices).
Output: piper emits 22050 Hz mono WAV; we encode to MP3 at the contract's
out_path so the pipeline's decode step handles the sample-rate conversion.
"""
from __future__ import annotations

import subprocess
from pathlib import Path
from typing import Any

from podtrans.backends.base import BackendError, TtsBackend
from podtrans.core.audio import probe_duration


class PiperTtsBackend(TtsBackend):
    kind = "tts"

    def __init__(self, cfg):
        self.cfg = cfg
        self._voice: Any | None = None

    def _load_voice(self) -> Any:
        model = getattr(self.cfg, "piper_model_path", "") or ""
        if not model or not Path(model).exists():
            raise BackendError(
                "piper_model_path not set or file missing; "
                "download a voice with `podtrans piper-voice en_US-lessac-medium` "
                "and point piper_model_path at the .onnx file"
            )
        try:
            from piper import PiperVoice  # type: ignore[import-not-found]
        except ImportError as e:
            raise BackendError(f"piper not installed ({e}); pip install piper-tts") from e
        try:
            self._voice = PiperVoice.load(model)
        except Exception as e:
            raise BackendError(f"failed to load piper model {model}: {e}") from e
        return self._voice

    def synthesize(self, text: str, voice: str, rate: float, out_path: str) -> float:
        # `voice` is the edge-tts style name; piper ignores it (voice == model).
        if not text.strip():
            raise BackendError("refusing to synthesize empty text")
        voice_obj = self._voice or self._load_voice()
        try:
            # length_scale 1/rate: rate>1 -> faster speech
            import wave
            from io import BytesIO

            from piper.config import SynthesisConfig  # type: ignore[import-not-found]

            length_scale = 1.0 / max(rate, 0.5)
            syn_cfg = SynthesisConfig(length_scale=length_scale)
            buf = BytesIO()
            with wave.open(buf, "wb") as w:
                voice_obj.synthesize_wav(text, w, syn_config=syn_cfg)
            wav_bytes = buf.getvalue()
        except Exception as e:
            raise BackendError(f"piper synthesis failed: {e}") from e
        tmp_wav = Path(out_path).with_suffix(".wav")
        tmp_wav.write_bytes(wav_bytes)
        try:
            proc = subprocess.run(  # noqa: PLW1510 — audited: wrapped in StepResult/BackendError
                ["ffmpeg", "-y", "-v", "error", "-i", str(tmp_wav), out_path],
                capture_output=True, text=True, timeout=120,
            )
        except (FileNotFoundError, subprocess.TimeoutExpired) as e:
            raise BackendError(f"ffmpeg failed: {e}") from e
        finally:
            tmp_wav.unlink(missing_ok=True)
        if proc.returncode != 0:
            raise BackendError(
                f"mp3 encode of piper output failed: {proc.stderr.strip()[:200]}"
            )
        try:
            return probe_duration(out_path)
        except Exception as e:
            raise BackendError(f"synthesized file missing/unreadable: {out_path} ({e})") from e
