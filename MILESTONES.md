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

## M2 多平台 Beta(已完成 2026-12-02)
验收标准(可机器/清单判定):
- [x] **长音频窗口化**:`pipe` 对 >`window_auto_min_sec` 音频自动开窗批处理(overlap 去重、SRT 单调、时长比在 QC 容差内);`--window-sec` 可显式强制;agent 模式遇长音频回退窗口管线并标 degraded(reason 可观测) — 实测 24.7s 样本 4 窗(10s/2s),7 cues 单调,ratio 1.03;静音尾窗自动占位不失败
- [x] **HTTP API**:POST /jobs(上传)→ GET /jobs/{id}(状态外置落盘,可恢复)→ GET /jobs/{id}/artifacts/{lang}/{kind} 下载三产物;路径穿越防护;GET/PUT /glossary 术语表管理 — 真实后端 e2e 36s 完成,穿越探测全 404
- [x] **术语表**:API CRUD + CLI `glossary list|set|del` + 配置示例入库(glossary.example.yml)
- [x] 测试:新增窗口化/服务层单测(注入 fake runner),CI 安装 server extra;全量绿(57 collected,非 e2e 56 passed,e2e 默认 skip)

## M3 Release(未开始)
- 说话人分离/音乐保留(人声轨道单独翻译)
- 缓存:同一段落重跑不重复计费(译文缓存、TTS 缓存)
- 更多后端:Piper/Kokoro 本地 TTS、OpenAI-compatible ASR
