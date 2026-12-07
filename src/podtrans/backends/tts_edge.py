"""edge-tts backend (Microsoft Edge voices, free, no API key)."""
from __future__ import annotations

import asyncio

from podtrans.backends.base import BackendError, TtsBackend
from podtrans.core.align import rate_percent
from podtrans.core.audio import probe_duration


class EdgeTtsBackend(TtsBackend):
    kind = "tts"

    def __init__(self, cfg):
        self.cfg = cfg

    def synthesize(self, text: str, voice: str, rate: float, out_path: str) -> float:
        try:
            import edge_tts
        except ImportError as e:
            raise BackendError(
                f"edge-tts not installed ({e}); "
                f"pip install podtrans[edge] (edge-tts is GPL-3.0, optional)"
            ) from e
        if not text.strip():
            raise BackendError("refusing to synthesize empty text")
        rate_str = rate_percent(rate)
        try:
            asyncio.run(self._synth(edge_tts, text, voice, rate_str, out_path))
        except Exception as e:
            raise BackendError(
                f"edge-tts synthesis failed (voice={voice}, rate={rate_str}): {e}"
            ) from e
        try:
            return probe_duration(out_path)
        except Exception as e:
            raise BackendError(f"synthesized file missing/unreadable: {out_path} ({e})") from e

    @staticmethod
    async def _synth(edge_tts, text: str, voice: str, rate: str, out_path: str) -> None:
        communicate = edge_tts.Communicate(text, voice=voice, rate=rate)
        await communicate.save(out_path)
