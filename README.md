# podtrans — 中文播客多语言翻译 agent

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

`core`(纯逻辑、可单测)← `backends`(契约 + 注册表 + 适配器)← `pipeline`(确定性流程)/ `agent`(LLM 驱动工具循环)← `cli`。详见 [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md)。

**扩展点**:新增翻译后端 / TTS 引擎 / ASR 引擎 = 加一个适配器文件 + 注册表一行,核心循环不动。

## 测试

```bash
.venv/bin/python -m pytest tests/ -m "not e2e" -q   # 单测(ffmpeg fake 后端,无网络)
DEEPSEEK_API_KEY=... .venv/bin/python -m pytest tests/test_e2e.py -m e2e -s   # 全链路(真实 whisper+DeepSeek+edge-tts)
```

## Target 平台(用途适合性判定)

本工程是**服务端计算密集型管线**(whisper + LLM + TTS + ffmpeg 组装,内存/算力远超手机/手表),移动端与智能硬件端标记 **na/optional**:不做本地 APK/穿戴端。可选落地形态是暴露 HTTP API 供移动端调用(见 MILESTONES.md M2)。

## 与相邻工程的区别

- `active/ai/TTS`:TTS 引擎库(Edge/Piper/Kokoro 工厂封装,单引擎调用)。podtrans 的 edge-tts 后端未来可接它做第二 TTS 引擎。
- 本工程定位:端到端「音频进、多语言音频出」的翻译流水线 + agent 编排。
