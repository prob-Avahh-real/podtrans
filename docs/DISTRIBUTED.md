# podtrans 分布式架构

单机 CLI（`podtrans pipe` / `podtrans serve`）保持不变。本文件描述控制面 / 数据面拆分后的集群模式：`podtrans coordinator` + `podtrans worker`。

## 控制面 / 数据面

```
                 POST /jobs  GET /jobs/{id}  GET /jobs/{id}/dag
                 /healthz /readyz /metrics  /cluster/workers
                              │
                    ┌─────────▼─────────┐
                    │   Coordinator     │  控制面
                    │  HTTP API         │
                    │  DAG scheduler    │
                    │  lease / heartbeat│
                    └─────────┬─────────┘
                              │ claim / complete / fail  (fencing token)
              ┌───────────────┼───────────────┐
              ▼               ▼               ▼
         Worker A        Worker B        Worker C     数据面（无状态）
         ASR/translate/TTS/assemble shards
                              │
                    SQLite WAL + 共享产物目录
                    （可选 Redis / S3 extra）
```

- **Coordinator**：接收作业、展开 DAG、发放带 TTL 的租约、回收过期租约、汇总作业状态。不跑 ASR/TTS。
- **Worker**：循环 claim → 执行一个幂等 shard → complete/fail。崩溃后停止心跳，租约到期由调度器回收。
- **`podtrans serve`**：仍是原来的单进程线程池 HTTP API，测试注入 `runner` 的路径不变。

## DAG

长音频 / 多语言作业拆成确定性任务：

```mermaid
flowchart TD
    split[split: 探测时长并切窗]
    split --> asr0[asr w0]
    split --> asr1[asr w1]
    split --> asrN[asr wN]
    asr0 --> tr0en[translate w0/en]
    asr0 --> tr0es[translate w0/es]
    asr1 --> tr1en[translate w1/en]
    asr1 --> tr1es[translate w1/es]
    tr0en --> tts0en[tts w0/en]
    tr0es --> tts0es[tts w0/es]
    tr1en --> tts1en[tts w1/en]
    tr1es --> tts1es[tts w1/es]
    tts0en --> asmEn[assemble en 屏障]
    tts1en --> asmEn
    tts0es --> asmEs[assemble es 屏障]
    tts1es --> asmEs
    asmEn --> fin[finalize]
    asmEs --> fin
```

任务 ID 稳定：`{job_id}:{kind}:{shard}`。重复 expand 是幂等插入。窗口规划复用 `core.windows.plan_windows`；短音频退化为单窗。

## 任务与租约状态机

```mermaid
stateDiagram-v2
    [*] --> pending
    pending --> ready: 全部依赖 done
    ready --> leased: claim 发放 fencing_token
    leased --> leased: heartbeat 续租
    leased --> done: complete 且 token 匹配
    leased --> ready: fail 且 attempt < max / 租约过期回收
    leased --> dlq: fail 且 attempt >= max_attempts
    done --> [*]
    dlq --> [*]
```

作业状态：`queued → running → done|failed`。任一任务进入 DLQ 则作业 `failed`，`reason` 带任务 ID、尝试次数和错误文本。

## 一致性与 fencing

1. **Claim** 使用 SQLite `BEGIN IMMEDIATE`：同一时刻只有一个 worker 拿到某任务。每次 claim 将 `fencing_token` 单调加一。
2. **Complete / fail / heartbeat** 必须同时匹配 `task_id + worker_id + fencing_token + status=leased`。过期后被他人重新 claim 的旧 token 一律拒绝（`podtrans_fencing_rejects_total`）。
3. **产物**：worker 写到 `fence/{token}/...` 暂存路径；只有 store 接受该 token 的 complete 之后才 `promote` 到规范路径。僵尸 worker 即使写完暂存文件，也不能覆盖新 token 的产物。
4. **幂等提交**：`POST /jobs` 识别 `Idempotency-Key`，相同键返回同一 `job_id`（`deduplicated: true`）。
5. **内容寻址缓存**：ASR shard 键 = sha256(窗音频摘要 + 后端 + 模型)；命中则不再调用后端。翻译 / TTS 仍走原有 Pipeline 缓存。

这是单协调者 + 共享存储上的线性一致租约，不是多主共识。SQLite WAL 适合单机多进程；跨主机生产部署可换 Redis extra，并把产物放到共享卷或 S3 extra。

## 故障模式

| 故障 | 行为 |
|------|------|
| Worker 崩溃 / 心跳停止 | TTL 到期 → `reclaim_expired` → 任务回到 `ready` → 其他 worker 领取（token+1） |
| 慢 worker 在过期后才 complete | fencing 拒绝；产物不 promote |
| 瞬时后端错误 | 指数退避 + 抖动后重试 |
| 重试耗尽 / 毒任务 | 进入 DLQ，作业失败且原因可观测 |
| 重复 POST /jobs | Idempotency-Key 去重 |
| 上游 ASR/LLM/TTS 过载 | 每后端并发上限 + 令牌桶 + 熔断，worker 扩容不会打爆供应商 |
| Coordinator 重启 | 状态在 SQLite；`ready`/`leased` 任务仍在，过期租约被回收 |

## 可观测性

结构化 JSON 日志打到 stderr，字段包括 `job_id`、`task_id`、`worker_id`、`attempt`、`fencing_token`。

| 路径 | 含义 |
|------|------|
| `GET /healthz` | 进程活着 |
| `GET /readyz` | 调度循环已启动 |
| `GET /metrics` | Prometheus 文本 |
| `GET /cluster/workers` | worker 心跳与 stale |
| `GET /jobs/{id}/dag` | 任务状态、attempt、token、DLQ |

## 基础设施抽象

`cluster/interfaces.py` 定义 MetadataStore、LeaseStore、SharedCache、ArtifactStore。默认实现是 stdlib SQLite WAL + 本地目录，无第三方依赖。可选 extra：

- `podtrans[redis]`：Redis 租约适配器（MIT）
- `podtrans[s3]`：S3 兼容产物存储（boto3，Apache-2.0）

核心不引入 copyleft 依赖，见 `THIRD_PARTY_NOTICES.md`。

## 兼容性

- `podtrans pipe` / `agent` / `serve` 行为与 0.1.0 相同。
- 集群 HTTP 仍提供 `POST /jobs`、`GET /jobs/{id}`、产物下载、术语表，并新增上述运维端点。
- 作业 ID 仍为 12 位 hex，路径穿越防护与单机 API 相同。
