# podtrans — 中文播客多语言翻译 agent

**Live Demo**: [https://prob-Avahh-real.github.io/podtrans/](https://prob-Avahh-real.github.io/podtrans/)

把一段中文播客音频翻译成多语言版本:转写 → 翻译 → 合成语音 → 对齐时间轴 → 导出 MP3 + SRT 字幕 + 对照文稿。

两条使用路径:

| 路径 | 命令 | 适用 |
|------|------|------|
| 确定性管线 | `podtrans pipe in.mp3 --langs en,es` | 批量、无人值守 |
| Agent 模式 | `podtrans pipe in.mp3 --langs en,es --mode agent` | LLM 编排、失败自动重试、可给指令 |

## 安装

```bash
/opt/miniconda3/bin/python3 -m venv .venv
.venv/bin/python -m pip install -e ".[dev]"
# 环境变量(翻译后端)
export DEEPSEEK_API_KEY=...   # 或 config.yaml 里配 llm.api_key
```

依赖 `ffmpeg`(解码/编码/组装)。

可选后端(按需装,核心不含 copyleft 依赖,见 THIRD_PARTY_NOTICES.md):

- `.[piper]` 本地 Piper 音色;`.[separate]` Demucs 分离/伴奏保留
- `.[edge]` Edge 免费在线音色 —— **edge-tts 是 LGPL-3.0/MIT 双许可**,
  刻意放在可选 extra 里,Apache-2.0 核心默认不引入;介意许可证组合就别装
  (默认音色走的也是 edge 后端,装了这个 extra 才有默认音色)。

## 使用

```bash
# 确定性管线:中文播客 → 英/西两版音频+字幕
.venv/bin/python -m podtrans pipe tests/data/sample_zh.mp3 --langs en,es --out demo_out

# Agent 模式:DeepSeek 按工具循环编排,失败自动重试,结尾给总结
.venv/bin/python -m podtrans pipe tests/data/sample_zh.mp3 --langs en,es --mode agent --out demo_agent

# 自定义配置(模型、音色、术语表、阈值)
.venv/bin/python -m podtrans pipe in.mp3 --langs en,es,ja --config config.yaml
```

可选 `--asr-model tiny|base|small|medium`(默认 small)、`--asr-device cpu|mps`。

### 缓存(M3):跨 run 复用、不重复计费

译文缓存与 TTS 缓存默认开启,键不含上下文(只含源文本+目标语言+术语表+模型 / 文本+音色+速率),跨 run、跨 `--out` 目录复用;命中时不调用后端(不再重复计费),每次 run 在步骤输出里带 `hits/misses` 可观测。

```bash
.venv/bin/python -m podtrans pipe in.mp3 --langs en,es --out run1
.venv/bin/python -m podtrans pipe in.mp3 --langs en,es --out run2   # 全部命中,不再计费
```

缓存根目录可配置(`cache_dir`,默认 OS 缓存目录),可整体禁用(`cache_enabled: false`,不读不写)。

### 本地 TTS:Piper(离线、无密钥)

不联网的本地神经 TTS,适合敏感内容或断网环境:

```bash
.venv/bin/python -m pip install -e ".[piper]"
.venv/bin/python -m podtrans piper-voice en_US-lessac-medium --proxy http://127.0.0.1:7897  # 下载模型
# config.yaml:
#   tts_backend: piper
#   piper_model_path: ~/.local/share/podtrans/models/en_US-lessac-medium.onnx
```

`piper-voice` 从 `rhasspy/piper-voices` 按 `{lang}_{region}-{speaker}-{quality}` 下载 `.onnx` 模型,默认存 `~/.local/share/podtrans/models`;音色由本地模型决定(edge 风格 `voice` 名被忽略),`rate` 通过 `length_scale=1/rate` 实现。

### OpenAI 兼容 ASR(任意兼容端点)

```yaml
# config.yaml:
asr_backend: openai
asr_openai_base_url: https://api.deepseek.com   # 留空回退 llm.base_url
asr_openai_model: deepseek-chat                  # 留空回退 asr_model
```

调用标准 `POST /audio/transcriptions`(`verbose_json` 分段),OpenAI/Groq/DeepSeek 及自建 vLLM 等兼容服务均可;每段单独请求,段级失败不拖垮整次 run。

### 说话人分离 / 音乐保留(Demucs,可选重依赖)

```bash
.venv/bin/python -m pip install -e ".[separate]"   # demucs + torchaudio + torchcodec
# config.yaml:
#   separate: true          # 人声轨进 ASR,原伴奏保留
#   demucs_model: htdemucs  # htdemucs | htdemucs_ft | mdx_extra
#   demucs_device: cpu      # cpu | mps
#   accompaniment_gain: 0.4 # 合成语音下回混伴奏的音量(0=纯语音)
```

开启后:人声轨(去除背景音乐/噪声)送 ASR,翻译合成后把原始伴奏按 0.4 倍音量回混到语段下方,无语音窗口保留伴奏,最终音频与源等长。分离失败是**显式 run 失败**(reason 说明),不静默降级到未分离路径;依赖未装同样明确报错。

### 长音频窗口化

> `window_auto_min_sec`(默认 1200s)的音频自动开窗批处理:相邻窗口重叠(默认 30s),段级去重,合成时长精确等于源长;无语音窗口自动用等长静音占位,不失败。可显式强制:

```bash
.venv/bin/python -m podtrans pipe long.mp3 --langs en --window-sec 600 --window-overlap 30
```

Agent 模式遇到长音频自动回退到窗口管线并在结果中标注 `degraded=True`。

### 术语表

翻译时按术语表做词汇级替换(配置 `glossary_path` 指向 YAML):

```bash
.venv/bin/python -m podtrans config-init                  # 生成 config.yaml,填 glossary_path
.venv/bin/python -m podtrans glossary init --out glossary.yaml
.venv/bin/python -m podtrans glossary set 人工智能 en "AI" --config config.yaml
.venv/bin/python -m podtrans glossary list --config config.yaml
```

### 分布式集群(coordinator / worker)

单机 `pipe` / `serve` 不变。要把长音频、多语言作业扇出到多进程:

```bash
.venv/bin/python -m pip install -e ".[server]"
.venv/bin/python -m podtrans coordinator --port 8100 --cluster-dir .podtrans-cluster
.venv/bin/python -m podtrans worker --coordinator http://127.0.0.1:8100 --cluster-dir .podtrans-cluster
```

作业 DAG:切窗 → 并行 ASR shard → 并行翻译/TTS shard → 按语言 assemble 屏障。租约 + 心跳 + 单调 fencing token;过期自动回收;重试耗尽进 DLQ。`POST /jobs` 支持 `Idempotency-Key`。详见 [docs/DISTRIBUTED.md](docs/DISTRIBUTED.md) 与 [docs/RUNBOOK.md](docs/RUNBOOK.md)。

| 方法 | 路径 | 说明 |
|------|------|------|
| GET | `/healthz` `/readyz` `/metrics` | 存活、就绪、Prometheus 指标 |
| GET | `/cluster/workers` | worker 心跳 |
| GET | `/jobs/{id}/dag` | DAG 任务状态与 DLQ |

### HTTP API(M2)

```bash
.venv/bin/python -m pip install -e ".[server]"
.venv/bin/python -m podtrans serve --port 8100 --jobs-dir .podtrans-jobs
```

| 方法 | 路径 | 说明 |
|------|------|------|
| POST | `/jobs` | multipart 上传 `file` + `langs=en,es`(可选 `window_sec`/`window_overlap_sec`)→ 202 `{job_id, status}` |
| GET | `/jobs/{id}` | 状态:queued/running/done/failed(+`reason`);状态落盘,服务重启后可恢复 |
| GET | `/jobs/{id}/artifacts/{lang}/{kind}` | 下载产物,kind ∈ `audio`/`srt`/`transcript` |
| GET / PUT | `/glossary` | 读取 / 合并写入术语表(`{term: {lang: text}}`,幂等 upsert) |

job id、语言、产物类型全部白名单校验,路径穿越一律 404。

```bash
curl -X POST http://127.0.0.1:8100/jobs -F "file=@in.mp3" -F "langs=en"
curl http://127.0.0.1:8100/jobs/07dc09be43f4
curl -o en.mp3 http://127.0.0.1:8100/jobs/07dc09be43f4/artifacts/en/audio
```

输出目录结构(每个语言一个子目录):

```
out/
├── en/
│   ├── podcast.en.mp3      # 对齐到原时间轴的合成音频
│   ├── podcast.en.srt      # 字幕
│   └── transcript.en.md    # 中英对照文稿
└── es/
    └── ...
```

## 架构

`core`(纯逻辑、可单测)← `backends`(契约 + 注册表 + 适配器)← `pipeline`(确定性流程)/ `agent`(LLM 驱动工具循环)← `cli`。集群模式在其上增加 `cluster`(coordinator 控制面 + worker 数据面)。详见 [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md) 与 [docs/DISTRIBUTED.md](docs/DISTRIBUTED.md)。

**扩展点**:新增翻译后端 / TTS 引擎 / ASR 引擎 = 加一个适配器文件 + 注册表一行,核心循环不动。

## 测试

```bash
.venv/bin/python -m pytest tests/ -m "not e2e" -q   # 单测(ffmpeg fake 后端,无网络)
.venv/bin/python -m pip install -e ".[separate]"     # 可选:解锁真实 demucs 分离测试(未装自动 skip)
DEEPSEEK_API_KEY=... .venv/bin/python -m pytest tests/test_e2e.py -m e2e -s   # 全链路(真实 whisper+DeepSeek+edge-tts)
```

## Target 平台(用途适合性判定)

本工程是**服务端计算密集型管线**(whisper + LLM + TTS + ffmpeg 组装,内存/算力远超手机/手表),移动端与智能硬件端标记 **na/optional**:不做本地 APK/穿戴端。移动端/硬件端可通过 M2 的 HTTP API(见上文)远程调用。

## 与相邻工程的区别

- `active/ai/TTS`:TTS 引擎库(Edge/Piper/Kokoro 工厂封装,单引擎调用)。podtrans 的 edge-tts 后端未来可接它做第二 TTS 引擎。
- 本工程定位:端到端「音频进、多语言音频出」的翻译流水线 + agent 编排。

## 许可与完整性验证

- **License**:Apache-2.0(见 LICENSE、NOTICE)。核心依赖全为
  MIT/BSD-3/Apache-2.0 兼容许可;copyleft 组件(edge-tts LGPL-3.0/MIT、
  piper-tts GPL-3.0)只在可选 extra 里,详见 THIRD_PARTY_NOTICES.md。
- **安全**:漏洞上报与安全模型见 SECURITY.md;依赖用 pip-audit 审计。
- **签名**:release tag 与 dist 产物用 SSH(Ed25519)签名:

```bash
tools/sign-release.sh v0.1.0     # 构建 dist → SHA256SUMS → SSH 签名 → 签名 tag
tools/verify-release.sh v0.1.0   # 校验全部签名 + 校验和 + tag 签名
```

签名 principal:`272769682+prob-Avahh-real@users.noreply.github.com`
(白名单 docs/allowed_signers)。
