import pytest

from podtrans.backends import registry
from podtrans.backends.base import (
    AsrBackend,
    BackendError,
    TranslateBackend,
    TtsBackend,
)
from podtrans.config import Config


def test_registry_has_all_kinds():
    for kind in ("asr", "translate", "tts"):
        reg = {
            "asr": registry.ASR_REGISTRY,
            "translate": registry.TRANSLATE_REGISTRY,
            "tts": registry.TTS_REGISTRY,
        }[kind]
        registry._register()
        assert reg, f"{kind} registry is empty"


def test_backends_implement_contracts():
    registry._register()
    for cls in (
        list(registry.ASR_REGISTRY.values())
        + list(registry.TRANSLATE_REGISTRY.values())
        + list(registry.TTS_REGISTRY.values())
    ):
        assert issubclass(cls, (AsrBackend, TranslateBackend, TtsBackend))


def test_unknown_backend_kind_fails_with_reason():
    cfg = Config()
    with pytest.raises(BackendError) as exc:
        registry.create_tts("nonexistent_backend", cfg)
    assert "nonexistent_backend" in exc.value.reason
    assert "edge" in exc.value.reason  # available list is in the reason


def test_factory_returns_instances():
    cfg = Config()
    asr = registry.create_asr(cfg.asr_backend, cfg)
    tr = registry.create_translate(cfg.translate_backend, cfg)
    tts = registry.create_tts(cfg.tts_backend, cfg)
    assert isinstance(asr, AsrBackend)
    assert isinstance(tr, TranslateBackend)
    assert isinstance(tts, TtsBackend)


def test_unsupported_language_raises():
    cfg = Config()
    with pytest.raises(ValueError):
        cfg.with_langs(["klingon"])
