# podtrans 架构

工程约束与设计决策(README 的补充)。根 AGENTS.md 是受保护文件,约束写在这里。

## 分层与依赖方向

```
cli.py ──────────────── argparse 入口,exit 0|1|2
  │
  ├─ pipeline.py       确定性流程(收集→分类→变换→应用;无 LLM)
  │
  ├─ cluster/          分布式控制面/数据面(coordinator + worker)
  │    coordinator.py  HTTP API + DAG 调度 + 租约/心跳
  │    worker.py       无状态 shard 执行
  │    sqlite_store.py SQLite WAL 元数据/租约/缓存/DLQ
  │    dag.py          确定性任务图
  │    executor.py     复用 Pipeline 步骤执行单个 shard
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
`pipe` / `serve` 不经过 cluster;集群 worker 复用 Pipeline 步骤,不改单机语义。
分布式状态机、fencing 与故障模式见 [DISTRIBUTED.md](DISTRIBUTED.md)。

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
   - `path` 缺省 = 会话音频路径
   - `chunk_index` 缺省 = 下一个未翻译 chunk;全部完成返回 `already_done`
   - `lang` 缺省 = 下一个就绪语言(已全译未合成 / 已合成未组装)
   - 理由:真实 DeepSeek 常发空 arguments 工具调用;必填参数会让循环死在 TypeError 上。循环属于模型,机制属于 harness。
2. **filter_arguments**:执行前按 TOOL_SCHEMAS 过滤 SD K注入键(`_raw`、`arguments`)、强转类型、缺必填抛 TypeError → loop 转 `{"ok": False, "reason": "bad arguments: ..."}` 喂回模型。
3. **多语言状态按语言隔离**:`ToolSession.translated: dict[lang, dict[seg_idx, str]]`。禁止用共享的 `Segment.translation`(后翻译的语言会覆盖先翻译的,已踩过)。
4. **失败可观测**:工具返回 `{ok, reason, ...}`;verify 逐项 `[ok]/[fail]` 检查;LLM 不可达时回退确定性管线并 `degraded=True`,绝不把失败伪装成成功。
5. **finalize 即停**:`finalized` 标志,防止 finalize 后空转。

## 扩展点(如何新增一种后端/语言/工具)

- 新增 ASR/翻译/TTS 后端:写 `backends/<name>.py`(实现 `AsrBackend`/`TranslateBackend`/`TtsBackend` 契约)+ `registry.py` 注册一行。核心循环不动。
- 新增目标语言:`config.py` 的 `LANG_NAMES` + `DEFAULT_VOICES` 加条目即可。
- 新增工具:`TOOL_SCHEMAS` 加 schema + `ToolSession.t_<name>` 加方法;`filter_arguments` 自动生效。

## 关键默认值与坑

- 采样 24 kHz mono;翻译分块 `max_chars=1200`;加速上限 `rate_cap=1.30`
- **PyAV 必须 `<15`**:faster-whisper 1.2.1 传 `av.open(metadata_errors=...)`,av 15+ 已移除该参数(pyproject.toml 已注释固化)
- edge-tts 经代理(127.0.0.1:7897)访问 speech.platform.bing.com 返回 400 → 合成时直连不走代理
- ctranslate2 在 Apple Silicon 上支持 `device="mps"`(~2x 加速,实验性);config 里 `asr_device` 可配
- 测试:fake 后端用 ffmpeg `anullsrc` 生成静音,不依赖网络;e2e 用 `-m e2e` 手动跑(需 DEEPSEEK_API_KEY)
- 环境:统一 `.venv/bin/python -m ...`,不要裸跑系统 python

## Target 平台判定

移动端(iOS/Android APK)与智能硬件(手表/穿戴):**na/optional**。管线是服务端计算密集型(whisper + LLM + TTS + ffmpeg),本地设备跑不动也不合理;用途适合性不满足,故不硬加。可选落地 = M2 的 HTTP API 供移动端调用。
