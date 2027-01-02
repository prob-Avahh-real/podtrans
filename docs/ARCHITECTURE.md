# podtrans architecture

Engineering constraints and design decisions (supplement to the README).

## English overview

podtrans is a layered pipeline. Upper layers depend on contracts, never on private backend details. `core/` is I/O-light and unit-tested without network.

```
cli.py / server.py
  ├─ rss.py / publish.py / feed.py / youtube.py   watch, draft gate, RSS, packs
  ├─ pipeline.py          deterministic path (no LLM)
  ├─ agent/loop.py        LLM tool loop; degrade to pipeline on failure
  │    tools.py           ToolSession + TOOL_SCHEMAS + filter_arguments
  │    brain.py           OpenAI-compatible chat client
  │    verify.py          artifact / duration / SRT checks
  ├─ backends/            registry + lazy adapters
  └─ core/                models, chunks, align, srt, cache, windows, audio
```

**Data flow (deterministic):** probe → WAV → ASR segments → chunked translation (glossary + neighbour context) → per-segment TTS → place on the original timeline (speed-up capped by `rate_cap`) → assemble WAV → MP3 + SRT + transcript.

**Agent fallback:** if the brain cannot be reached, a mid-run chat fails, audio probe fails, or duration exceeds `window_auto_min_sec`, `run_agent` executes the deterministic pipeline and returns `degraded=True` with the reason. Failures are never rewritten as a successful agent run.

**Cache:** translation and TTS caches are shared across `--out` directories. Keys are SHA-256 hex; non-hex keys are rejected so a cache lookup cannot become a path traversal. Writes are atomic (`tmp` + replace).

**HTTP jobs:** each job is a directory with `state.json`. Uploads are size-capped and must be non-empty. Interrupted `queued`/`running` jobs are re-queued on startup when `input.bin` is still present; otherwise they are marked `failed` with `interrupted by server restart`. Artifact paths are resolved and must stay inside the job directory.

**RSS watch / publish gate:** `rss-watch` and `POST /rss/poll` parse RSS 2.0 with the stdlib, download http/https enclosures into new jobs, and persist seen `(feed_url, guid)` pairs in `rss_state.json`. Finished jobs default to `publish_state=draft` (orthogonal to `status`). Approve/publish require `status=done` (HTTP 409 otherwise). Live `feeds/feed.<lang>.xml` is rewritten atomically and includes only `published` jobs. Unpublish removes the episode from the feed and keeps artifacts. YouTube packs (`youtube/<lang>/` + zip) are built with ffmpeg; there is no YouTube OAuth upload.

**Windowing:** `plan_windows` stops after the covering window so MP3 encoder padding cannot emit a 0-frame tail cut. `probe_duration` falls back to the WAV header when ffprobe prints `N/A`.

**Tests:** CI runs unit tests plus `tests/test_offline_e2e.py` (mocked ASR/LLM/TTS, real ffmpeg). Live E2E remains marked `e2e` and is skipped without `DEEPSEEK_API_KEY`.

---

## 分层与依赖方向

```
cli.py ──────────────── argparse 入口,exit 0|1|2
  │
  ├─ pipeline.py       确定性流程(收集→分类→变换→应用;无 LLM)
  │
  ├─ agent/            LLM 驱动工具循环
  │    loop.py         循环:chat→dispatch→observe,finalize 即停,agent_max_iter=20
  │    tools.py        ToolSession(状态)+ TOOL_SCHEMAS + filter_arguments + 系统提示词
  │    brain.py        OpenAI 兼容 LLM 封装(JSON mode)
  │    verify.py       输出验证(音频/字幕/时长/单调性)
  │
  ├─ backends/         契约 + 注册表 + 适配器(重依赖 lazy import)
  │    asr_whisper.py  whisper_local (faster-whisper)
  │    translate_deepseek.py  deepseek (OpenAI 兼容)
  │    tts_edge.py     edge (edge-tts)
  │
  └─ core/             纯逻辑,无 I/O,可单测
       models.py       Segment/Transcript/Placement/StepResult
       chunks.py       chunk_segments/context_for
       align.py        compute_placements/rate_cap
       srt.py          SrtCue/write_srt/parse_srt
       textnorm.py     normalize
       audio.py        probe_duration/to_wav/assemble_timeline/encode_mp3
```

规则:上层依赖下层契约,不依赖私有细节;core 永不反向 import。

## 数据流(确定性管线)

```
音频 → probe → to_wav → whisper(转写 Segment 列表)
     → chunk_segments(max_chars=1200,带前后邻居上下文)
     → translate_batch(每 chunk;glossary;JSON mode;重试)
     → 每段 edge-tts 合成 mp3 → to_wav(24kHz mono PCM)
     → compute_placements(放回原 start,超槽加速,rate_cap=1.30)
     → assemble_timeline(单 WAV 精确放置 → encode_mp3)
     → write_srt + transcript.<lang>.md
```

## Agent 模式关键设计

1. **全参数可选 + 状态化自动前进**(harness 编码工作流,模型做判断):
   - `path` 缺省 = 会话音频路径;若模型传入其它路径,工具拒绝(防止越权读文件)
   - `chunk_index` / `lang` 缺省 = 下一个未完成的 chunk / 语言
   - 理由:真实 DeepSeek 常发空 arguments 工具调用;必填参数会让循环死在 TypeError 上。循环属于模型,机制属于 harness。
2. **filter_arguments**:执行前按 TOOL_SCHEMAS 过滤 SDK 注入键(`_raw`、`arguments`)、强转类型、缺必填抛 TypeError → loop 转 `{"ok": False, "reason": "bad arguments: ..."}` 喂回模型。
3. **多语言状态按语言隔离**:`ToolSession.translated: dict[lang, dict[seg_idx, str]]`。禁止用共享的 `Segment.translation`(后翻译的语言会覆盖先翻译的)。
4. **失败可观测**:工具返回 `{ok, reason, ...}`;verify 逐项 `[ok]/[fail]` 检查;LLM 不可达时回退确定性管线并 `degraded=True`,绝不把失败伪装成成功。
5. **finalize 即停**:`finalized` 标志,防止 finalize 后空转。
6. **Agent 路径也走缓存**:与确定性管线共用 translate/TTS 缓存,命中不重复计费。

## HTTP 任务恢复

`podtrans serve` 把每个 job 的状态写到 `jobs_root/<id>/state.json`。进程重启后,若上传文件仍在且 `langs` 已记录,则重新入队;否则标记 `failed` / `interrupted by server restart`。并发上限 `MAX_ACTIVE_JOBS`,超出返回 429。

## 扩展点(如何新增一种后端/语言/工具)

- 新增 ASR/翻译/TTS 后端:写 `backends/<name>.py`(实现 `AsrBackend`/`TranslateBackend`/`TtsBackend` 契约)+ `registry.py` 注册一行。核心循环不动。
- 新增目标语言:`config.py` 的 `LANG_NAMES` + `DEFAULT_VOICES` 加条目即可。
- 新增工具:`TOOL_SCHEMAS` 加 schema + `ToolSession.t_<name>` 加方法;`filter_arguments` 自动生效。

## 关键默认值与坑

- 采样 24 kHz mono;翻译分块 `max_chars=1200`;加速上限 `rate_cap=1.30`
- **PyAV 必须钉在有 wheel 的版本**:faster-whisper 1.2.1 传 `av.open(metadata_errors=...)`,av 15+ 已移除该参数(`pyproject.toml` 钉 `av==14.2.0`)
- edge-tts 经代理访问 speech.platform.bing.com 可能失败 → 合成时直连不走代理
- ctranslate2 在 Apple Silicon 上支持 `device="mps"`(实验性);config 里 `asr_device` 可配
- MP3 时长常比名义长度多几十毫秒;`plan_windows` 在覆盖终点后停止,避免切出 0 帧尾窗
- 测试:fake 后端用 ffmpeg `anullsrc` 生成静音,不依赖网络;CI 跑 mock E2E;live e2e 用 `-m e2e` 手动跑(需 `DEEPSEEK_API_KEY`)
- 环境:统一 `.venv/bin/python -m ...`,不要裸跑系统 python

## Target 平台判定

移动端(iOS/Android APK)与智能硬件(手表/穿戴):**na/optional**。管线是服务端计算密集型(whisper + LLM + TTS + ffmpeg),本地设备跑不动也不合理;用途适合性不满足,故不硬加。可选落地 = HTTP API 供移动端调用。
