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

## M3 Release(已完成 2026-12-02)
验收标准(可机器/清单判定):
- [x] **缓存(不重复计费)**:译文缓存(键=源文本+目标语言+术语表+模型,上下文不进键)与 TTS 缓存(键=文本+音色+速率)跨 run 复用;命中不调后端;step 输出 hits/misses 可观测;缓存目录可配置、可禁用 — 单测 test_cache.py(键稳定性/disabled)+ test_pipeline_cache.py(CountingBackend 二次 run 不再调后端)实测命中不重复计费
- [x] **本地 TTS 后端**:Piper(本地 onnx 推理,无网络无密钥);`tts_backend: piper` + `piper_model_path` 配置;实测合成可解码且时长>0 — 真实 en_US-lessac-medium 模型实测:2.84s 文本合成 1.83s wall(实时率 1.55x),rate=1.3 加速生效;CLI `piper-voice` 一键下载模型;CI 无模型自动 skip
- [x] **OpenAI-compatible ASR**:`asr_backend: openai`(任意 OpenAI 兼容 `/audio/transcriptions`,verbose_json 分段);fake client 单测;失败可观测 — test_asr_openai.py 4 例(verbose_json 分段映射/模型覆盖/dict 响应兼容/空输出 empty 标记/API 失败含端点信息)
- [x] **说话人分离/音乐保留**:可选人声轨分离(Demucs)+ 伴奏回混;依赖未装时明确报错不静默;实测小样本输出与源等长 — 真实 htdemucs 实测 5s 样本 vocals/accomp 与源等长(±0.01s);分离失败使 run 失败(不静默降级);窗口化下伴奏按窗口切片混入,静音窗保留伴奏
- [x] 测试:缓存/新后端单测,全量绿 — 79 passed(非 e2e,含 piper 5 + openai asr 4 + separate 6 + cache 8;e2e 1 默认 skip)

## M4 分布式集群(已完成)
验收标准(可机器/清单判定):
- [x] **控制面/数据面**:`podtrans coordinator` + `podtrans worker`;`pipe`/`serve` 保持兼容
- [x] **DAG 扇出/扇入**:切窗 → 并行 ASR → 并行翻译/TTS → 按语言 assemble 屏障
- [x] **租约/心跳/fencing/DLQ/Idempotency-Key**:SQLite WAL 默认实现;过期回收;过期 token 拒绝
- [x] **可观测性**:JSON 日志关联 ID、`/healthz` `/readyz` `/metrics`、`/cluster/workers`、`/jobs/{id}/dag`
- [x] **测试**:多 worker 集成 + 崩溃 failover + 僵尸 fencing + 幂等提交 + DLQ;非 e2e 全绿
