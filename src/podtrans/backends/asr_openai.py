"""OpenAI-compatible ASR backend: any endpoint implementing the OpenAI
`POST /audio/transcriptions` contract (openai, vllm, local-ai, ...).

Configure with:
  asr_backend: openai
  asr_openai_base_url: https://your-endpoint/v1   (defaults to llm.base_url)
  asr_openai_model: whisper-1                     (defaults to asr_model)
Requires verbose_json response format (segment-level timestamps).
"""
from __future__ import annotations

from podtrans.backends.base import AsrBackend, BackendError
from podtrans.core.audio import probe_duration
from podtrans.core.models import Segment, Transcript


def _get(obj, name, default=None):
    if isinstance(obj, dict):
        return obj.get(name, default)
    return getattr(obj, name, default)


class OpenAIAsrBackend(AsrBackend):
    kind = "asr"

    def __init__(self, cfg):
        self.cfg = cfg
        self._client = None

    def _load(self):
        if self._client is None:
            import os

            try:
                from openai import OpenAI
            except ImportError as e:
                raise BackendError(f"openai package not installed ({e})") from e
            base_url = getattr(self.cfg, "asr_openai_base_url", "") or self.cfg.llm.base_url
            key = self.cfg.llm.api_key or os.environ.get("DEEPSEEK_API_KEY", "")
            self._client = OpenAI(base_url=base_url, api_key=key or "no-key", timeout=300)
        return self._client

    def transcribe(self, audio_path: str) -> Transcript:
        client = self._load()
        model = getattr(self.cfg, "asr_openai_model", "") or self.cfg.asr_model
        try:
            with open(audio_path, "rb") as f:
                resp = client.audio.transcriptions.create(
                    model=model,
                    file=f,
                    response_format="verbose_json",
                )
        except Exception as e:
            raise BackendError(
                f"openai ASR failed (endpoint={self.cfg.llm.base_url}, model={model}): {e}"
            ) from e
        raw_segments = _get(resp, "segments") or []
        segments = [
            Segment(
                idx=i,
                start=float(_get(s, "start", 0.0)),
                end=float(_get(s, "end", 0.0)),
                text=str(_get(s, "text", "")).strip(),
            )
            for i, s in enumerate(raw_segments)
        ]
        if not segments:
            raise BackendError(
                f"openai ASR produced no segments for {audio_path} (reason: empty output)",
                empty=True,
            )
        language = str(_get(resp, "language", "zh"))
        return Transcript(
            language=language,
            duration=probe_duration(audio_path),
            segments=segments,
        )
