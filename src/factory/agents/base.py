"""Базовый класс агента и утилиты промптов."""

from __future__ import annotations

import logging

from factory.llm import LLMClient

logger = logging.getLogger("factory.agents")


class Agent:
    """Базовый агент: хранит ссылку на LLM-клиент и свой идентификатор."""

    name: str = "agent"

    def __init__(self, llm: LLMClient):
        self.llm = llm

    def log(self, msg: str, *args: object, **ctx: object) -> None:
        # Форматируем текст САМИ: раньше строка лога склеивалась с "%s"-префиксом
        # и уходила в logger как format-string. Любой '%' в сообщении (например
        # вывод `pytest -q`: "tests/test_db.py . [100%]") приводил к
        # "TypeError: not enough arguments for format string" и "--- Logging error ---",
        # из-за чего настоящая ошибка провайдера в логе терялась (инцидент real-9: T11..T15).
        text = msg % args if args else msg
        logger.info("[%s] %s", self.name, text, extra=ctx if ctx else None)
