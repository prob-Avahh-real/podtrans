# Third-Party Notices

podtrans declares its dependencies via `pyproject.toml`; none are vendored
in this repository. This file lists the runtime-relevant dependencies and
their licenses (as recorded in PyPI metadata at the time of writing). The
podtrans core itself is Apache-2.0.

## Core dependencies (always installed)

| Package | License |
|---|---|
| faster-whisper | MIT |
| av | BSD-3-Clause |
| openai | Apache-2.0 |
| PyYAML | MIT |

## Server extra (`podtrans[server]`)

| Package | License |
|---|---|
| fastapi | MIT |
| uvicorn | BSD-3-Clause |
| httpx | BSD-3-Clause |
| python-multipart | Apache-2.0 |

## Cluster extras (`podtrans[redis]` / `podtrans[s3]` / `podtrans[cluster]`)

Default cluster mode uses only the Python stdlib (SQLite WAL + local files).
These extras are optional production adapters and are lazy-imported.

| Extra | Package | License |
|---|---|---|
| `redis` | redis | MIT |
| `s3` | boto3 | Apache-2.0 |

## Optional extras

| Extra | Package | License | Note |
|---|---|---|---|
| `edge` | edge-tts | LGPL-3.0-only OR MIT | Copyleft component — kept out of core deps on purpose; install only if you accept the combination |
| `piper` | piper-tts | GPL-3.0-or-later | Local TTS engine, optional; same rationale |
| `piper` | onnxruntime | MIT | |
| `separate` | demucs | MIT | |
| `separate` | torch / torchaudio / torchcodec | BSD-style (BSD-2/3-Clause, MIT, Apache-2.0, LLVM-exception) | PyTorch distribution's combined license |

## Development

| Package | License |
|---|---|
| pytest | MIT |
| pip-audit | Apache-2.0 |

## Policy

- The Apache-2.0 core never imports copyleft (LGPL/GPL) code at module load
  time. Optional backends lazy-import their engines only when selected, and
  their engines live in extras the user installs explicitly.
- To refresh this list: `pip install <extras> && python -c "import importlib.metadata as m; print(m.metadata('<pkg>').get('License-Expression'))"`.
