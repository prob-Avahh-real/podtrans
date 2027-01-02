# podtrans — Chinese podcast → multilingual audio agent

**Live Demo**: [https://prob-Avahh-real.github.io/podtrans/](https://prob-Avahh-real.github.io/podtrans/)

podtrans turns a Chinese podcast episode into target-language audio, subtitles, and a side-by-side transcript:

**ASR → LLM translation → TTS → timeline alignment → MP3 + SRT + Markdown**.

Two execution paths share the same backends and QC:

| Path | Command | When to use |
|------|---------|-------------|
| Deterministic pipeline | `podtrans pipe in.mp3 --langs en,es` | Batch / unattended runs |
| Agent mode | `podtrans pipe in.mp3 --langs en,es --mode agent` | LLM tool loop with retries; falls back to the pipeline and sets `degraded=True` |

If the LLM is unreachable, the agent degrades to the deterministic pipeline, sets `degraded=True`, and keeps the failure reason observable. Inputs longer than `window_auto_min_sec` skip the single-pass agent and use the windowed pipeline, again with `degraded=True`.

## Architecture (for reviewers)

```
cli / HTTP API
  ├─ pipeline.py     deterministic collect → ASR → translate → TTS → align → export
  ├─ agent/          LLM tool loop (inspect/transcribe/translate/synthesize/assemble/verify/finalize)
  │                  filter_arguments + per-language state + degraded fallback
  ├─ backends/       registry + lazy adapters (Whisper, OpenAI-compatible ASR, DeepSeek, Edge, Piper)
  └─ core/           pure logic: chunks, align, SRT, cache keys, windows, ffmpeg timeline assembly
```

- Translation and TTS results are cached across runs (keys exclude chunk context; hits skip the backend).
- Agent tool calls are confined to the session audio path; hallucinated keys are stripped before dispatch.
- The HTTP API persists job state on disk, recovers interrupted jobs after restart, and rejects path traversal on artifact download.
- CI runs unit tests **and** a zero-network mocked E2E suite (pipeline, agent, windowing, cache, `/jobs`). Live API E2E stays optional.

Details: [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md). Security model: [SECURITY.md](SECURITY.md).

## Install

```bash
python3 -m venv .venv
.venv/bin/python -m pip install -e ".[dev,server]"
export DEEPSEEK_API_KEY=...   # or set llm.api_key in config.yaml
```

Runtime needs `ffmpeg` (decode / encode / assemble).

Optional extras (core stays free of copyleft deps; see [THIRD_PARTY_NOTICES.md](THIRD_PARTY_NOTICES.md)):

- `.[piper]` local Piper voices; `.[separate]` Demucs vocal split / accompaniment remix
- `.[edge]` Edge online voices — **edge-tts is LGPL-3.0/MIT**. It is an extra on purpose so the Apache-2.0 core does not pull it in. The default voice path uses the edge backend, so install this extra if you want that default.

## Usage

```bash
.venv/bin/python -m podtrans pipe tests/data/sample_zh.mp3 --langs en,es --out demo_out
.venv/bin/python -m podtrans pipe tests/data/sample_zh.mp3 --langs en,es --mode agent --out demo_agent
.venv/bin/python -m podtrans pipe in.mp3 --langs en,es,ja --config config.yaml
```

Optional `--asr-model tiny|base|small|medium` (default `small`), `--asr-device cpu|mps`.

### Cache (cross-run reuse)

Translation cache key = source text + target language + glossary + model.  
TTS cache key = normalized text + voice + rate.  
Hits skip the backend. Each step reports `hits/misses`. Disable with `cache_enabled: false`.

```bash
.venv/bin/python -m podtrans pipe in.mp3 --langs en,es --out run1
.venv/bin/python -m podtrans pipe in.mp3 --langs en,es --out run2   # cache hits; backends not called again
```

### Local TTS: Piper (offline, no API key)

```bash
.venv/bin/python -m pip install -e ".[piper]"
.venv/bin/python -m podtrans piper-voice en_US-lessac-medium
# config.yaml:
#   tts_backend: piper
#   piper_model_path: ~/.local/share/podtrans/models/en_US-lessac-medium.onnx
```

### OpenAI-compatible ASR

```yaml
asr_backend: openai
asr_openai_base_url: https://api.deepseek.com   # empty → llm.base_url
asr_openai_model: deepseek-chat                  # empty → asr_model
```

Uses `POST /audio/transcriptions` (`verbose_json` segments). Per-segment failure does not take down the rest of the run.

### Source separation (Demucs, optional)

```bash
.venv/bin/python -m pip install -e ".[separate]"
# config.yaml:
#   separate: true
#   demucs_model: htdemucs
#   accompaniment_gain: 0.4
```

Vocals go to ASR; the original accompaniment is mixed back under the translated speech. Separation failure is an explicit run failure.

### Long audio (windowing)

Inputs longer than `window_auto_min_sec` (default 1200s) are processed in overlapping windows, then stitched. Silent windows become equal-length silence. Force with:

```bash
.venv/bin/python -m podtrans pipe long.mp3 --langs en --window-sec 600 --window-overlap 30
```

### Glossary

```bash
.venv/bin/python -m podtrans config-init
.venv/bin/python -m podtrans glossary init --out glossary.yaml
.venv/bin/python -m podtrans glossary set 人工智能 en "AI" --config config.yaml
```

### HTTP API

```bash
.venv/bin/python -m podtrans serve --port 8100 --jobs-dir .podtrans-jobs
```

| Method | Path | Notes |
|--------|------|-------|
| POST | `/jobs` | multipart `file` + `langs=en,es` → 202 `{job_id, status}` |
| GET | `/jobs/{id}` | `queued/running/done/failed`; state survives restart |
| GET | `/jobs/{id}/artifacts/{lang}/{kind}` | `kind` ∈ `audio` / `srt` / `transcript` |
| GET / PUT | `/glossary` | read / upsert `{term: {lang: text}}` |
| GET | `/jobs` | list jobs; optional `?publish_state=draft\|approved\|published\|unpublished` |
| POST | `/rss/poll` | JSON `{feed_url, langs}` — idempotent RSS ingest |
| PATCH | `/jobs/{id}/draft` | edit per-language `title` / `show_notes` / `chapters`; 409 if published |
| POST | `/jobs/{id}/approve` | `draft` → `approved`; 409 if `status != done` |
| POST | `/jobs/{id}/publish` | optional `{langs, build_youtube, base_url}`; writes live RSS |
| POST | `/jobs/{id}/unpublish` | remove from live RSS; keep local artifacts |
| GET | `/feeds/{lang}.xml` | published-only RSS 2.0 + iTunes (`application/rss+xml`) |
| GET | `/jobs/{id}/artifacts/{lang}/youtube_pack` | YouTube delivery zip |

Job ids, languages, and artifact kinds are allowlisted. Path traversal returns 404. Bind address defaults to `127.0.0.1` and there is no auth — see SECURITY.md.

```bash
curl -X POST http://127.0.0.1:8100/jobs -F "file=@in.mp3" -F "langs=en"
curl http://127.0.0.1:8100/jobs/<job_id>
curl -o en.mp3 http://127.0.0.1:8100/jobs/<job_id>/artifacts/en/audio
```

### RSS watch, draft review, publish

Finished jobs stay `publish_state=draft` and never appear in live feeds until an explicit publish. `status` (`queued/running/done/failed`) is unchanged.

```bash
.venv/bin/python -m podtrans rss-watch https://example.com/feed.xml --langs en,es --once
.venv/bin/python -m podtrans drafts list
.venv/bin/python -m podtrans drafts show <job_id>
.venv/bin/python -m podtrans drafts edit <job_id> --lang en --title "..." --show-notes "..."
.venv/bin/python -m podtrans drafts approve <job_id>
.venv/bin/python -m podtrans drafts publish <job_id> --base-url https://cdn.example
.venv/bin/python -m podtrans youtube-pack <job_id> --lang en
```

`--once` polls a single time (cron/CI). Omit it to loop with `--poll-interval`. Seen episodes persist in `jobs_root/rss_state.json` keyed by `(feed_url, guid)`. Live `feeds/feed.<lang>.xml` contains only `publish_state=published` items. YouTube packs are local files (`youtube/<lang>/` + `youtube-pack.zip`); OAuth upload is out of scope.

Output layout (one directory per language):

```
out/
├── en/
│   ├── podcast.en.mp3
│   ├── podcast.en.srt
│   └── transcript.en.md
└── es/
    └── ...
```

## Tests

```bash
.venv/bin/python -m pytest tests/ -m "not e2e" -q
# unit tests + offline mocked E2E (pipeline, agent, cache, HTTP). No API key.

.venv/bin/ruff check src tests
.venv/bin/mypy src/podtrans
.venv/bin/pip-audit --skip-editable

# optional live E2E (network + DEEPSEEK_API_KEY + whisper download):
DEEPSEEK_API_KEY=... .venv/bin/python -m pytest tests/test_e2e.py -m e2e -s
```

CI installs `ffmpeg`, runs ruff, mypy, pip-audit, and `pytest -m "not e2e"`.

## Target platforms

This is a **server-side, compute-heavy pipeline** (Whisper + LLM + TTS + ffmpeg). Mobile and wearable targets are out of scope; those clients can call the HTTP API.

## License, security, signed releases

- **License**: Apache-2.0 ([LICENSE](LICENSE), [NOTICE](NOTICE)). Copyleft components stay in extras; see [THIRD_PARTY_NOTICES.md](THIRD_PARTY_NOTICES.md).
- **Security**: report via GitHub Security Advisories; model and reporting process in [SECURITY.md](SECURITY.md).
- **Signatures**: release tags and `dist/` artifacts are SSH-signed (Ed25519):

```bash
tools/sign-release.sh v0.1.0
tools/verify-release.sh v0.1.0
```

Signing principal: `272769682+prob-Avahh-real@users.noreply.github.com`  
(allowlist: `docs/allowed_signers`).

---

# podtrans — 中文播客多语言翻译 agent

把一段中文播客音频翻译成多语言版本：转写 → 翻译 → 合成语音 → 对齐时间轴 → 导出 MP3 + SRT 字幕 + 对照文稿。

两条使用路径：确定性管线（批量、无人值守）与 Agent 模式（LLM 编排、失败可重试）。LLM 不可达或音频过长时，Agent **回退确定性/窗口管线**并标记 `degraded=True`，失败原因保持可观测。

安装、命令、缓存、HTTP API、测试与签名流程见上文英文说明；架构细节见 [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md)。

CI 默认跑无网络的 mock E2E（管线、Agent、窗口化、缓存命中、`/jobs` 生命周期与路径穿越拒绝）。真实 DeepSeek + Whisper 的 E2E 需手动提供 `DEEPSEEK_API_KEY`。
