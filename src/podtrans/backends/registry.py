"""Backend registry: kind -> class, selected by config.

Adding a backend = one adapter file + one REGISTRY entry. Core code never
touches backend classes directly; it goes through `create_backend`.
"""
from __future__ import annotations

from .base import AsrBackend, BackendError, TranslateBackend, TtsBackend

# Lazy imports: heavy deps (faster-whisper, edge-tts) load only on use.
ASR_REGISTRY: dict[str, type] = {}
TRANSLATE_REGISTRY: dict[str, type] = {}
TTS_REGISTRY: dict[str, type] = {}


def _register() -> None:
    if ASR_REGISTRY:
        return
    from podtrans.backends.asr_whisper import WhisperLocalBackend
    from podtrans.backends.asr_openai import OpenAIAsrBackend
    from podtrans.backends.translate_deepseek import DeepseekBackend
    from podtrans.backends.tts_edge import EdgeTtsBackend
    from podtrans.backends.tts_piper import PiperTtsBackend

    ASR_REGISTRY["whisper_local"] = WhisperLocalBackend
    ASR_REGISTRY["openai"] = OpenAIAsrBackend
    TRANSLATE_REGISTRY["deepseek"] = DeepseekBackend
    TTS_REGISTRY["edge"] = EdgeTtsBackend
    TTS_REGISTRY["piper"] = PiperTtsBackend


def create_asr(kind: str, cfg) -> AsrBackend:
    _register()
    cls = ASR_REGISTRY.get(kind)
    if cls is None:
        raise BackendError(
            f"unknown asr_backend '{kind}'; available: {sorted(ASR_REGISTRY)}"
        )
    return cls(cfg)


def create_translate(kind: str, cfg) -> TranslateBackend:
    _register()
    cls = TRANSLATE_REGISTRY.get(kind)
    if cls is None:
        raise BackendError(
            f"unknown translate_backend '{kind}'; available: {sorted(TRANSLATE_REGISTRY)}"
        )
    return cls(cfg)


def create_tts(kind: str, cfg) -> TtsBackend:
    _register()
    cls = TTS_REGISTRY.get(kind)
    if cls is None:
        raise BackendError(
            f"unknown tts_backend '{kind}'; available: {sorted(TTS_REGISTRY)}"
        )
    return cls(cfg)
