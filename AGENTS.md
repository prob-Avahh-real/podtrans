# podtrans

把中文播客做成多语言版本：转写、翻译、合成、对齐，导出 MP3、SRT 和对照稿。

## 用途与 Target 判定

| 平台 | 需要? | 方式 |
|------|-------|------|
| 移动端 | 不适用 | 本地命令行管线，依赖 ffmpeg |
| 智能硬件 | 不适用 | 无穿戴输入 |

## 命令

```bash
python3 -m pytest tests/ -m "not e2e"
python3 -m ruff check src tests
python3 -m mypy src/podtrans
```

## Harness / Loop（助手）

- 遵循根 `/Users/skat/AGENTS.md` Harness + Loop
- Guide = 本文件；Sensor = `python3 -m pytest tests/ -m "not e2e"`
- 同类失误第二次 → 规则或测试（棘轮）

## 验证环 / Done

```bash
python3 -m pytest tests/ -m "not e2e"
python3 -m ruff check src tests
python3 -m mypy src/podtrans
```

**Done 示例**：上面的验证命令通过。目标表里标成可选或未实现的壳可以搁置。
