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

    def log(self, msg: str, **ctx: object) -> None:
        logger.info("[%s] %s", self.name, msg, extra=ctx if ctx else None)
