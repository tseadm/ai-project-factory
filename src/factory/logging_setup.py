"""Логирование фабрики (структурированные записи, поддержка JSON-в-log для аудита)."""

from __future__ import annotations

import json
import logging
import sys
from datetime import UTC, datetime

_LOG_FORMAT = "%(asctime)s | %(levelname)-8s | %(name)s | %(message)s"


class AuditLogger(logging.LoggerAdapter):
    """Логгер с дополнительным полем audit — для аудит-трейла (раздел 10.2).

    Каждое protected-действие (гейт, трата денег, публикация) пишется отдельной
    записью с полем audit: true, чтобы можно было построить полный трейл.
    """

    def __init__(self, logger: logging.Logger, extra: dict | None = None):
        super().__init__(logger, extra or {})

    def audit(self, msg: str, **ctx: object) -> None:
        self.info(msg, extra={"audit": True, **ctx})


def setup_logging(level: str = "INFO") -> AuditLogger:
    root = logging.getLogger("factory")
    root.setLevel(level.upper())
    root.handlers.clear()
    handler = logging.StreamHandler(sys.stdout)
    handler.setFormatter(logging.Formatter(_LOG_FORMAT))
    root.addHandler(handler)

    class _AuditFilter(logging.Filter):
        def filter(self, record: logging.LogRecord) -> bool:
            return True

    root.addFilter(_AuditFilter())
    return AuditLogger(root)


def audit_json(event: str, **ctx: object) -> str:
    """Компактная JSON-запись для аудит-трейла."""
    return json.dumps(
        {"ts": datetime.now(UTC).isoformat(), "event": event, **ctx},
        ensure_ascii=False,
        default=str,
    )
