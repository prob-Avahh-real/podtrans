# podtrans 里程碑

## M0 原型(已完成)
- 确定性管线:zh 音频 → whisper 转写 → DeepSeek 翻译 → edge-tts 合成 → 时间轴对齐组装 → MP3+SRT+MD
- 后端注册表 + lazy import;失败显式 `ok/reason`

## M1 单平台闭环(已完成)
- Agent 模式:LLM 工具循环(inspect/transcribe/translate_chunk/synthesize/assemble/verify/finalize),失败自动重试,降级回确定性管线(`degraded=True`,不伪装成功)
- 全参数可选 + 状态化自动前进(空参数工具调用也能推进——真实 DeepSeek 行为适配)
- 多语言按语言隔离存储(修复 seg.translation 跨语言覆盖 bug)
- 单测 35 个 + e2e(真实后端)全绿;CLI 实测 en/es 双语言输出
- 已登记 PROJECT_TAXONOMY / topic-map.json

## M2 多平台 Beta(未开始)
- HTTP API(供移动端调用;移动/硬件端本地跑标注 na/optional)
- 术语表 UI / 配置文件示例入库
- 长音频分段批处理(>1h,内存友好)

## M3 Release(未开始)
- 说话人分离/音乐保留(人声轨道单独翻译)
- 缓存:同一段落重跑不重复计费(译文缓存、TTS 缓存)
- 更多后端:Piper/Kokoro 本地 TTS、OpenAI-compatible ASR
