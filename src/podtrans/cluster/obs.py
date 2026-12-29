"""Structured JSON logging and Prometheus-format metrics."""
from __future__ import annotations

import json
import sys
import threading
import time
from typing import Any


_CORR_KEYS = ("job_id", "task_id", "worker_id", "attempt", "fencing_token")


def log_event(level: str, msg: str, **fields: Any) -> None:
    rec = {
        "ts": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "level": level,
        "msg": msg,
    }
    for k in _CORR_KEYS:
        if k in fields and fields[k] is not None:
            rec[k] = fields.pop(k)
    rec.update({k: v for k, v in fields.items() if v is not None})
    sys.stderr.write(json.dumps(rec, ensure_ascii=False) + "\n")


class Metrics:
    """In-process counters/gauges rendered as Prometheus text."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self.counters: dict[tuple[str, tuple[tuple[str, str], ...]], float] = {}
        self.gauges: dict[tuple[str, tuple[tuple[str, str], ...]], float] = {}

    def inc(self, name: str, value: float = 1.0, **labels: str) -> None:
        key = (name, tuple(sorted(labels.items())))
        with self._lock:
            self.counters[key] = self.counters.get(key, 0.0) + value

    def set(self, name: str, value: float, **labels: str) -> None:
        key = (name, tuple(sorted(labels.items())))
        with self._lock:
            self.gauges[key] = value

    def render(self) -> str:
        lines: list[str] = []
        with self._lock:
            items = list(self.counters.items()) + list(self.gauges.items())
        seen: set[str] = set()
        for (name, labels), value in items:
            if name not in seen:
                kind = "gauge" if (name, labels) in self.gauges else "counter"
                # mixed names: counters take precedence if both exist
                if any(n == name for (n, _), _ in self.counters.items()):
                    kind = "counter"
                elif any(n == name for (n, _), _ in self.gauges.items()):
                    kind = "gauge"
                lines.append(f"# TYPE {name} {kind}")
                seen.add(name)
            label_s = ""
            if labels:
                inner = ",".join(f'{k}="{v}"' for k, v in labels)
                label_s = "{" + inner + "}"
            lines.append(f"{name}{label_s} {value}")
        return "\n".join(lines) + ("\n" if lines else "")


METRICS = Metrics()
