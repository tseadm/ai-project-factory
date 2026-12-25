"""Асинхронные API-задания (Фаза 8).

`POST /api/threads/run-async` возвращает `202 + job_id`, работа выполняется
в отдельном потоке, статус доступен через polling/SSE, по завершении можно
получить webhook. Состояние in-memory: переживает запросы, но не рестарт
процесса (чекпоинты LangGraph при этом на диске — resume возможен).
"""

from __future__ import annotations

import ipaddress
import json
import logging
import threading
import uuid
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any
from urllib.parse import urlparse

logger = logging.getLogger("factory.api.jobs")


@dataclass
class Job:
    job_id: str
    thread_id: str
    status: str = "queued"  # queued|running|done|error
    created_at: str = field(default_factory=lambda: datetime.now(UTC).isoformat())
    finished_at: str = ""
    result: dict | None = None
    error: str = ""
    webhook_status: str = ""

    def as_dict(self) -> dict:
        return {
            "job_id": self.job_id,
            "thread_id": self.thread_id,
            "status": self.status,
            "created_at": self.created_at,
            "finished_at": self.finished_at,
            "error": self.error,
            "webhook_status": self.webhook_status,
            "result": self.result,
        }


class JobStore:
    def __init__(self, max_jobs: int = 500) -> None:
        self._lock = threading.Lock()
        self._jobs: dict[str, Job] = {}
        self._max = max_jobs

    def create(self, thread_id: str) -> Job:
        job = Job(job_id=f"job-{uuid.uuid4().hex[:12]}", thread_id=thread_id)
        with self._lock:
            if len(self._jobs) >= self._max:
                oldest = next(iter(self._jobs))
                self._jobs.pop(oldest, None)
            self._jobs[job.job_id] = job
        return job

    def get(self, job_id: str) -> Job | None:
        with self._lock:
            job = self._jobs.get(job_id)
            return job

    def update(self, job_id: str, **fields: Any) -> None:
        with self._lock:
            job = self._jobs.get(job_id)
            if job is None:
                return
            for key, value in fields.items():
                setattr(job, key, value)

    def start(
        self,
        job: Job,
        fn: Callable[[], dict],
        webhook_url: str = "",
    ) -> None:
        def _runner() -> None:
            self.update(job.job_id, status="running")
            try:
                result = fn()
                self.update(
                    job.job_id,
                    status="done",
                    result=result,
                    finished_at=datetime.now(UTC).isoformat(),
                )
            except Exception as exc:  # noqa: BLE001 — ошибка задания не роняет API
                logger.exception("Job %s упал", job.job_id)
                self.update(
                    job.job_id,
                    status="error",
                    error=str(exc)[:1000],
                    finished_at=datetime.now(UTC).isoformat(),
                )
            if webhook_url:
                status = _post_webhook(webhook_url, self.get(job.job_id))
                self.update(job.job_id, webhook_status=status)

        threading.Thread(target=_runner, name=f"api-{job.job_id}", daemon=True).start()


def webhook_allowed(url: str) -> tuple[bool, str]:
    """Базовая SSRF-защита: http(s) и не приватный хост."""
    try:
        parsed = urlparse(url)
    except ValueError:
        return False, "невалидный URL"
    if parsed.scheme not in ("http", "https") or not parsed.hostname:
        return False, "разрешены только http(s) URL с хостом"
    host = parsed.hostname.lower()
    if host in ("localhost", "localhost.localdomain") or host.endswith(".local"):
        return False, "localhost запрещён"
    try:
        ip = ipaddress.ip_address(host)
    except ValueError:
        return True, ""  # доменное имя: дополнительная проверка — на ingress-прокси
    if ip.is_private or ip.is_loopback or ip.is_link_local or ip.is_reserved:
        return False, "приватные/локальные адреса запрещены"
    return True, ""


def deliver_webhook(url: str, payload: dict) -> str:
    """Доставить вебхук по адресу. Никогда не бросает, возвращает итог строкой.

    Тот же SSRF-фильтр, что у заданий, — уходит только на внешний http(s).
    Нужна очереди забегов (L75): забег выполняет воркер, а вебхук заказал
    веб-процесс, поэтому доставка живёт отдельно от `JobStore`.
    """
    ok, reason = webhook_allowed(url)
    if not ok:
        return f"rejected: {reason}"
    try:
        import httpx

        resp = httpx.post(url, json=payload, timeout=5.0)
        return f"http {resp.status_code}"
    except Exception as exc:  # noqa: BLE001
        logger.warning("Webhook %s не доставлен: %s", url, exc)
        return f"error: {str(exc)[:200]}"


def _post_webhook(url: str, job: Job | None) -> str:
    ok, reason = webhook_allowed(url)
    if not ok:
        return f"rejected: {reason}"
    if job is None:
        return "skipped: job not found"
    return deliver_webhook(url, {k: v for k, v in job.as_dict().items() if k != "result"})


def sse_payload(payload: dict) -> str:
    """SSE-кадр из готового словаря (задание из памяти или забег из очереди L75)."""
    return f"data: {json.dumps(payload, ensure_ascii=False)}\n\n"


def sse_event(job: Job | None) -> str:
    payload: dict = job.as_dict() if job else {"status": "not_found"}
    payload.pop("result", None)
    return sse_payload(payload)
