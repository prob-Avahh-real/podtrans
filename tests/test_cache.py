"""Cache key stability + hit/miss behaviour, no real backends involved."""
from __future__ import annotations

import wave
from pathlib import Path

from podtrans.core.cache import (
    Cache,
    default_cache_root,
    make_translate_key,
    make_tts_key,
)


def _make_wav(path: Path, seconds: float = 0.5) -> str:
    with wave.open(str(path), "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(24000)
        w.writeframes(b"\x00\x00" * int(24000 * seconds))
    return str(path)


def test_translate_key_components():
    base = make_translate_key("你好", "en", {"你好": "hello"}, "deepseek-chat")
    assert len(base) == 64
    assert base != make_translate_key("你好!", "en", {"你好": "hello"}, "deepseek-chat")
    assert base != make_translate_key("你好", "es", {"你好": "hello"}, "deepseek-chat")
    assert base != make_translate_key("你好", "en", {}, "deepseek-chat")
    assert base != make_translate_key("你好", "en", {"你好": "hello"}, "gpt-x")
    # glossary dict order must not matter
    same = make_translate_key("你好", "en", {"你": "you", "好": "good"}, "m")
    same2 = make_translate_key("你好", "en", {"好": "good", "你": "you"}, "m")
    assert same == same2


def test_tts_key_components():
    base = make_tts_key("hello", "en-GB-SoniaNeural", 1.0)
    assert len(base) == 64
    assert base != make_tts_key("hello!", "en-GB-SoniaNeural", 1.0)
    assert base != make_tts_key("hello", "en-US-AriaNeural", 1.0)
    assert base != make_tts_key("hello", "en-GB-SoniaNeural", 1.2)
    # rate rounding: 1.2999 == 1.3 key
    assert make_tts_key("x", "v", 1.29999) == make_tts_key("x", "v", 1.3)


def test_text_cache_roundtrip_and_stats(tmp_path):
    key = make_translate_key("你好", "en", {}, "m")
    c = Cache(tmp_path, "translate")
    assert c.get_text(key) is None
    c.put_text(key, "译文")
    assert c.get_text(key) == "译文"
    assert c.stats() == {"hits": 1, "misses": 1, "saves": 1}
    # second Cache instance on the same root sees the same data (cross-run)
    c2 = Cache(tmp_path, "translate")
    assert c2.get_text(key) == "译文"
    assert c2.stats()["hits"] == 1


def test_audio_cache_roundtrip_and_sidecar(tmp_path):
    key = make_tts_key("hello", "en-GB-SoniaNeural", 1.0)
    c = Cache(tmp_path, "tts")
    src = _make_wav(tmp_path / "src.wav")
    assert c.get_audio(key) is None
    c.put_audio(key, src, 0.5)
    hit = c.get_audio(key)
    assert hit is not None
    path, dur = hit
    assert Path(path).exists() and Path(path) != Path(src)
    assert abs(dur - 0.5) < 1e-6
    # corrupt sidecar -> miss (observable, not a crash)
    (tmp_path / "tts" / key[:2] / f"{key}.dur").write_text("garbage")
    assert c.get_audio(key) is None


def test_disabled_cache_is_noop(tmp_path):
    key = make_translate_key("x", "en", {}, "m")
    c = Cache(None, "translate")
    assert c.get_text(key) is None
    c.put_text(key, "v")
    assert c.get_text(key) is None
    assert c.stats() == {"hits": 0, "misses": 2, "saves": 0}
    a = Cache(None, "tts")
    assert a.get_audio(make_tts_key("x", "v", 1.0)) is None


def test_rejects_non_hex_keys(tmp_path):
    c = Cache(tmp_path, "translate")
    assert c.get_text("../etc/passwd") is None
    c.put_text("../etc/passwd", "nope")
    assert not (tmp_path / "translate").exists()
    a = Cache(tmp_path, "tts")
    assert a.get_audio("a1") is None


def test_default_cache_root_absolute():
    root = default_cache_root()
    assert root.is_absolute()
    assert root.name == "podtrans"
