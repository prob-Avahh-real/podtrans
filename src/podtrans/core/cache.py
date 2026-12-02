"""Persistent caches so re-runs of the same material never re-bill the LLM
or re-synthesize audio.

Design:
- Translation key = sha256(source_text + target_lang + glossary + model).
  Chunk context is deliberately NOT part of the key: it only affects wording
  quality, not correctness, so a cached translation is valid across contexts.
- TTS key = sha256(normalized_text + voice + rate); cached value is a WAV
  plus a `.dur` sidecar (probe-free duration lookup on hit).
- Writes are atomic (tmp + replace); cache root is shared across runs so a
  different --out dir still reuses previous work. Set cache_dir="" to disable.
"""
from __future__ import annotations

import hashlib
import json
import os
import shutil
from pathlib import Path


def make_translate_key(
    text: str,
    target_lang: str,
    glossary: dict[str, str],
    model: str,
) -> str:
    payload = json.dumps(
        {
            "text": text,
            "lang": target_lang,
            "glossary": dict(sorted(glossary.items())),
            "model": model,
        },
        ensure_ascii=False,
        sort_keys=True,
    )
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def make_tts_key(text: str, voice: str, rate: float) -> str:
    payload = json.dumps(
        {"text": text, "voice": voice, "rate": round(rate, 3)},
        ensure_ascii=False,
        sort_keys=True,
    )
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def default_cache_root() -> Path:
    if sys_platform_is_macos():
        return Path.home() / "Library" / "Caches" / "podtrans"
    return Path.home() / ".cache" / "podtrans"


def sys_platform_is_macos() -> bool:
    return os.uname().sysname == "Darwin" if hasattr(os, "uname") else False


class Cache:
    """One cache namespace (translations or tts) under a root dir.

    `root=None` => disabled no-op (every get misses, every put is dropped).
    """

    def __init__(self, root: str | Path | None, namespace: str):
        self.root = Path(root) / namespace if root else None
        self.hits = 0
        self.misses = 0
        self.saves = 0

    def _key_dir(self, key: str) -> Path:
        assert self.root is not None
        d = self.root / key[:2]
        d.mkdir(parents=True, exist_ok=True)
        return d

    # -- text values (translations) ------------------------------------
    def get_text(self, key: str) -> str | None:
        if self.root is None:
            self.misses += 1
            return None
        path = self.root / key[:2] / f"{key}.txt"
        if path.exists():
            try:
                value = path.read_text(encoding="utf-8")
            except OSError:
                value = None
            if value is not None:
                self.hits += 1
                return value
        self.misses += 1
        return None

    def put_text(self, key: str, value: str) -> None:
        if self.root is None:
            return
        d = self._key_dir(key)
        tmp = d / f"{key}.tmp"
        tmp.write_text(value, encoding="utf-8")
        tmp.replace(d / f"{key}.txt")
        self.saves += 1

    # -- audio values (tts wav + duration sidecar) ----------------------
    def get_audio(self, key: str) -> tuple[str, float] | None:
        if self.root is None:
            self.misses += 1
            return None
        wav = self.root / key[:2] / f"{key}.wav"
        durf = self.root / key[:2] / f"{key}.dur"
        if wav.exists() and durf.exists():
            try:
                dur = float(durf.read_text(encoding="utf-8").strip())
            except (OSError, ValueError):
                dur = -1.0
            if dur >= 0.0 and wav.stat().st_size > 44:
                self.hits += 1
                return str(wav), dur
        self.misses += 1
        return None

    def put_audio(self, key: str, wav_path: str, dur: float) -> None:
        if self.root is None:
            return
        d = self._key_dir(key)
        shutil.copyfile(wav_path, d / f"{key}.wav")
        (d / f"{key}.dur").write_text(f"{dur:.4f}", encoding="utf-8")
        self.saves += 1

    def stats(self) -> dict[str, int]:
        return {"hits": self.hits, "misses": self.misses, "saves": self.saves}
