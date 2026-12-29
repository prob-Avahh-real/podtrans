"""Configuration: defaults + YAML overlay.

All knobs (voices, thresholds, model sizes, backends) live here as overridable
defaults. Nothing site- or file-specific is hardcoded in the pipeline.
"""
from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path

import yaml

# ---------------------------------------------------------------------------
# Language registry: which target languages exist, prompt names, default voices.
# Adding a language = adding one entry here (plus a config override if the
# default voice does not fit). No core code change.
# ---------------------------------------------------------------------------
LANG_NAMES = {
    "en": "English",
    "es": "Spanish",
    "ja": "Japanese",
    "fr": "French",
    "ko": "Korean",
    "de": "German",
    "pt": "Portuguese",
    "ru": "Russian",
    "it": "Italian",
    "id": "Indonesian",
    "vi": "Vietnamese",
    "th": "Thai",
    "ar": "Arabic",
}

DEFAULT_VOICES = {
    "en": "en-US-ChristopherNeural",
    "es": "es-ES-AlvaroNeural",
    "ja": "ja-JP-KeitaNeural",
    "fr": "fr-FR-HenriNeural",
    "ko": "ko-KR-InJoonNeural",
    "de": "de-DE-ConradNeural",
    "pt": "pt-BR-AntonioNeural",
    "ru": "ru-RU-DmitryNeural",
    "it": "it-IT-DiegoNeural",
    "id": "id-ID-ArdiNeural",
    "vi": "vi-VN-NamMinhNeural",
    "th": "th-TH-NiwatNeural",
    "ar": "ar-SA-HamedNeural",
}


@dataclass
class LangSpec:
    code: str
    name: str
    voice: str


@dataclass
class LLMConfig:
    base_url: str = "https://api.deepseek.com"
    api_key: str = ""          # empty -> read $DEEPSEEK_API_KEY
    model: str = "deepseek-chat"
    temperature: float = 0.2


@dataclass
class Config:
    # ASR
    asr_backend: str = "whisper_local"   # whisper_local | openai
    asr_model: str = "small"
    asr_compute: str = "int8"
    asr_device: str = "cpu"
    asr_threads: int = 4
    # OpenAI-compatible ASR (asr_backend: openai)
    asr_openai_base_url: str = ""        # "" -> llm.base_url
    asr_openai_model: str = ""           # "" -> asr_model
    # Translation
    translate_backend: str = "deepseek"
    max_chunk_chars: int = 1200
    glossary_path: str = ""
    # TTS / assembly
    tts_backend: str = "edge"
    rate_cap: float = 1.30          # max speed-up factor for overflowing segments
    sample_rate: int = 24000
    mp3_bitrate: str = "64k"
    # Caching (cross-run reuse; see core/cache.py for key design)
    cache_enabled: bool = True      # False disables both caches
    cache_dir: str = ""             # "" -> OS default (~/Library/Caches/podtrans)
    # Local TTS (piper)
    piper_model_path: str = ""      # path to a piper .onnx voice model
    # Source separation (demucs; optional)
    separate: bool = False          # split vocals for ASR + keep accompaniment
    demucs_model: str = "htdemucs"
    demucs_device: str = "cpu"
    accompaniment_gain: float = 0.4  # background music level in the mix
    # QC
    dur_min_ratio: float = 0.5      # audio shorter than this vs original -> fail
    dur_max_ratio: float = 2.0      # audio longer than this vs original -> fail
    spotcheck_n: int = 2            # translated segments sampled for LLM spot-check
    # Agent loop
    agent_max_iter: int = 20
    llm: LLMConfig = field(default_factory=LLMConfig)
    # Windowed processing (long audio)
    window_sec: float = 600.0        # window length for long inputs
    window_overlap_sec: float = 30.0  # overlap between consecutive windows
    window_auto_min_sec: float = 1200.0  # auto-window inputs longer than this
    window_force: bool = False       # window even short inputs (tests/CLI)
    # Output
    out_dir: str = "out"

    @property
    def langs(self) -> list[LangSpec]:
        specs = []
        for code, voice in self._langs.items():
            if code not in LANG_NAMES:
                raise ValueError(f"unsupported language '{code}'; supported: {sorted(LANG_NAMES)}")
            specs.append(LangSpec(code=code, name=LANG_NAMES[code], voice=voice))
        return specs

    def with_langs(self, codes: list[str], voices: dict[str, str] | None = None) -> Config:
        for c in codes:
            if c not in LANG_NAMES:
                raise ValueError(f"unsupported language '{c}'; supported: {sorted(LANG_NAMES)}")
        self._langs = {c: (voices or {}).get(c, DEFAULT_VOICES[c]) for c in codes}
        return self

    def glossary(self) -> dict[str, dict[str, str]]:
        """Glossary: {zh_term: {lang_code: translation}}. Empty when unset."""
        if not self.glossary_path or not os.path.exists(self.glossary_path):
            return {}
        with open(self.glossary_path, encoding="utf-8") as f:
            raw = yaml.safe_load(f) or {}
        if not isinstance(raw, dict):
            return {}
        clean: dict[str, dict[str, str]] = {}
        for term, per_lang in raw.items():
            if not isinstance(term, str) or not isinstance(per_lang, dict):
                continue
            clean[term] = {
                str(k): str(v) for k, v in per_lang.items() if isinstance(k, str)
            }
        return clean

    def save_glossary(self, data: dict[str, dict[str, str]]) -> None:
        """Persist the whole glossary to glossary_path (create if needed)."""
        if not self.glossary_path:
            raise ValueError("glossary_path not set; set it in config.yaml first")
        path = Path(self.glossary_path)
        tmp = path.with_suffix(path.suffix + ".tmp")
        tmp.write_text(
            yaml.safe_dump(data, allow_unicode=True, sort_keys=False),
            encoding="utf-8",
        )
        tmp.replace(path)


def default_glossary_text() -> str:
    return (
        "# 术语表示例 — 播客领域词，翻译时按目标语言查表\n"
        "人工智能:\n"
        "  en: AI\n"
        "  es: IA\n"
        "智能体:\n"
        "  en: AI agent\n"
        "  es: agente de IA\n"
        "播客:\n"
        "  en: podcast\n"
        "  es: podcast\n"
    )


def load_config(path: str | None = None, langs: list[str] | None = None) -> Config:
    cfg = Config()
    if path:
        with open(path, encoding="utf-8") as f:
            data = yaml.safe_load(f) or {}
        cfg.asr_backend = data.get("asr_backend", cfg.asr_backend)
        cfg.asr_model = data.get("asr_model", cfg.asr_model)
        cfg.asr_compute = data.get("asr_compute", cfg.asr_compute)
        cfg.asr_device = data.get("asr_device", cfg.asr_device)
        cfg.asr_threads = data.get("asr_threads", cfg.asr_threads)
        cfg.asr_openai_base_url = data.get("asr_openai_base_url", cfg.asr_openai_base_url)
        cfg.asr_openai_model = data.get("asr_openai_model", cfg.asr_openai_model)
        cfg.translate_backend = data.get("translate_backend", cfg.translate_backend)
        cfg.max_chunk_chars = data.get("max_chunk_chars", cfg.max_chunk_chars)
        cfg.glossary_path = data.get("glossary_path", cfg.glossary_path)
        cfg.tts_backend = data.get("tts_backend", cfg.tts_backend)
        cfg.rate_cap = data.get("rate_cap", cfg.rate_cap)
        cfg.sample_rate = data.get("sample_rate", cfg.sample_rate)
        cfg.mp3_bitrate = data.get("mp3_bitrate", cfg.mp3_bitrate)
        cfg.dur_min_ratio = data.get("dur_min_ratio", cfg.dur_min_ratio)
        cfg.dur_max_ratio = data.get("dur_max_ratio", cfg.dur_max_ratio)
        cfg.spotcheck_n = data.get("spotcheck_n", cfg.spotcheck_n)
        cfg.agent_max_iter = data.get("agent_max_iter", cfg.agent_max_iter)
        cfg.window_sec = data.get("window_sec", cfg.window_sec)
        cfg.window_overlap_sec = data.get("window_overlap_sec", cfg.window_overlap_sec)
        cfg.window_auto_min_sec = data.get("window_auto_min_sec", cfg.window_auto_min_sec)
        cfg.window_force = data.get("window_force", cfg.window_force)
        cfg.cache_enabled = data.get("cache_enabled", cfg.cache_enabled)
        cfg.cache_dir = data.get("cache_dir", cfg.cache_dir)
        cfg.piper_model_path = data.get("piper_model_path", cfg.piper_model_path)
        cfg.separate = data.get("separate", cfg.separate)
        cfg.demucs_model = data.get("demucs_model", cfg.demucs_model)
        cfg.demucs_device = data.get("demucs_device", cfg.demucs_device)
        cfg.accompaniment_gain = data.get("accompaniment_gain", cfg.accompaniment_gain)
        cfg.out_dir = data.get("out_dir", cfg.out_dir)
        if "llm" in data:
            llm = data["llm"]
            cfg.llm.base_url = llm.get("base_url", cfg.llm.base_url)
            cfg.llm.api_key = llm.get("api_key", cfg.llm.api_key)
            cfg.llm.model = llm.get("model", cfg.llm.model)
            cfg.llm.temperature = llm.get("temperature", cfg.llm.temperature)
        langs_data = data.get("langs", {})
        cfg._langs = {
            code: langs_data[code].get("voice", DEFAULT_VOICES.get(code, ""))
            for code in langs_data
        }
        if not cfg._langs:
            cfg._langs = {c: DEFAULT_VOICES[c] for c in ["en", "es"]}
    else:
        cfg._langs = {c: DEFAULT_VOICES[c] for c in (langs or ["en", "es"])}
    return cfg


def default_config_text() -> str:
    return """# podtrans configuration — all fields optional (defaults shown)
asr_backend: whisper_local      # whisper_local | openai (OpenAI-compatible API)
asr_model: small                # tiny/base/small/medium (downloads on first use)
asr_compute: int8
asr_device: cpu
asr_threads: 4
# asr_backend: openai
# asr_openai_base_url: https://your-endpoint/v1   # "" -> llm.base_url
# asr_openai_model: whisper-1                     # "" -> asr_model
translate_backend: deepseek     # LLM provider backend
max_chunk_chars: 1200           # translation chunk size (source chars)
glossary_path: glossary.yml     # optional term table: {term: {en: ..., es: ...}}
tts_backend: edge               # edge | piper (local onnx, piper_model_path)
rate_cap: 1.30                  # max TTS speed-up when speech overflows its slot
# separate: true                # demucs: ASR on vocals + keep music under translation
# accompaniment_gain: 0.4       # background music level in the mix
mp3_bitrate: 64k
dur_min_ratio: 0.5              # QC: output audio length vs original
dur_max_ratio: 2.0
spotcheck_n: 2                  # LLM spot-check sample size
agent_max_iter: 20
window_sec: 600                  # long-audio window length (windowed batch processing)
window_overlap_sec: 30           # overlap between consecutive windows (dedup region)
window_auto_min_sec: 1200        # auto-window inputs longer than this
out_dir: out
langs:                          # target languages + voices (edge-tts voice names)
  en:
    voice: en-US-ChristopherNeural
  es:
    voice: es-ES-AlvaroNeural
llm:
  base_url: https://api.deepseek.com
  model: deepseek-chat
  temperature: 0.2
"""
