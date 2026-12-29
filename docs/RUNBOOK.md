# 本地多节点运行手册

依赖：与单机相同（Python 3.11+、ffmpeg）。HTTP 协调者需要 `pip install 'podtrans[server]'`。

## 单机对照（不变）

```bash
.venv/bin/python -m podtrans pipe tests/data/sample_zh.mp3 --langs en --out demo_out
.venv/bin/python -m podtrans serve --port 8100 --jobs-dir .podtrans-jobs
```

## 本机多进程集群（SQLite WAL + 共享目录）

三个终端，同一 `--cluster-dir`：

```bash
# 终端 1：控制面
.venv/bin/python -m podtrans coordinator --host 127.0.0.1 --port 8100 \
  --cluster-dir .podtrans-cluster --lease-ttl 15

# 终端 2 / 3：数据面（可再开更多）
.venv/bin/python -m podtrans worker --coordinator http://127.0.0.1:8100 \
  --cluster-dir .podtrans-cluster --worker-id worker-a
.venv/bin/python -m podtrans worker --coordinator http://127.0.0.1:8100 \
  --cluster-dir .podtrans-cluster --worker-id worker-b
```

提交与观察：

```bash
curl -X POST http://127.0.0.1:8100/jobs \
  -H "Idempotency-Key: demo-1" \
  -F "file=@tests/data/sample_zh.mp3" -F "langs=en,es" \
  -F "window_sec=5" -F "window_overlap_sec=1"

curl http://127.0.0.1:8100/jobs/<job_id>
curl http://127.0.0.1:8100/jobs/<job_id>/dag
curl http://127.0.0.1:8100/cluster/workers
curl http://127.0.0.1:8100/healthz
curl http://127.0.0.1:8100/readyz
curl http://127.0.0.1:8100/metrics
```

同一 `Idempotency-Key` 再 POST 一次，应返回相同 `job_id` 且 `deduplicated: true`。

Worker 也可以不走 HTTP、直接抢 SQLite 租约（协调者仍必须在跑，负责 expand / 回收）：

```bash
.venv/bin/python -m podtrans worker --cluster-dir .podtrans-cluster --worker-id local-1
```

## 故障演练

1. 提交一个多窗作业。
2. `kill` 其中一个 worker。
3. 等待 `--lease-ttl`（默认 15s）。协调者回收租约，其余 worker 接手。
4. `GET /jobs/{id}/dag` 中对应任务 `attempt` / `fencing_token` 应增加，作业最终 `done`。

毒任务（后端持续失败）在 `max_attempts`（默认 5）后进入 DLQ，`GET /jobs/{id}` 的 `reason` 含 `dead-letter:` 与错误文本。

## Docker Compose（可选）

```bash
docker compose up --build --scale worker=2
```

协调者与 worker 共享 `cluster-data` 卷。默认仍绑定在 compose 网络内；不要把无认证的 8100 端口暴露到公网（见 SECURITY.md）。

## 测试

```bash
.venv/bin/python -m pytest tests/ -m "not e2e" -q
```

集群测试使用 fake ASR/翻译/TTS + ffmpeg 静音，无网络。覆盖：多 worker 扇出/扇入、崩溃后租约回收、过期 fencing 拒绝、Idempotency-Key、DLQ。
