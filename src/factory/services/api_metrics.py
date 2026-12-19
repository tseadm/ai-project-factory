"""Метрики публичного API: латентность и коды ответов по эндпоинтам.

В памяти процесса (bounded deque), без внешних зависимостей. Для продакшена
экспортировать в Prometheus/OTel — задача инфраструктуры, здесь даём
простые `/api/metrics` для диагностики.
"""

from __future__ import annotations

import threading
from collections import deque


class ApiMetrics:
    def __init__(self, window: int = 500) -> None:
        self._lock = threading.Lock()
        self._durations: dict[str, deque[float]] = {}
        self._statuses: dict[str, int] = {}
        self._total = 0
        self._window = window

    def record(self, path: str, method: str, status: int, ms: float) -> None:
        key = f"{method} {path}"
        with self._lock:
            self._total += 1
            self._statuses[f"{status}"] = self._statuses.get(f"{status}", 0) + 1
            bucket = self._durations.setdefault(key, deque(maxlen=self._window))
            bucket.append(round(ms, 2))

    def snapshot(self) -> dict:
        with self._lock:
            paths: dict[str, dict] = {}
            for key, values in self._durations.items():
                if not values:
                    continue
                ordered = sorted(values)
                p95 = ordered[min(len(ordered) - 1, int(len(ordered) * 0.95))]
                paths[key] = {
                    "count": len(values),
                    "avg_ms": round(sum(values) / len(values), 2),
                    "p95_ms": p95,
                    "max_ms": ordered[-1],
                }
            return {
                "total_requests": self._total,
                "statuses": dict(self._statuses),
                "paths": paths,
            }

    def reset(self) -> None:
        with self._lock:
            self._durations.clear()
            self._statuses.clear()
            self._total = 0
