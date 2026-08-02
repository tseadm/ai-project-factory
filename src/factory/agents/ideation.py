"""Idea Scout agents (раздел 2.1).

Grok / GPT / Claude параллельно ищут тренды в открытых источниках и обязаны
вернуть строго структурированный JSON (Idea). Здесь же функция, которая
собирает идеи от нескольких агентов.
"""

from __future__ import annotations

import logging

from factory.agents.base import Agent
from factory.domain.idea import Idea
from factory.llm import LLMClient

logger = logging.getLogger("factory.agents.scout")


class IdeaScoutAgent(Agent):
    """Один агент-скаут: ищет тренды и возвращает структурированную идею."""

    def __init__(self, llm: LLMClient, source: str = "scout", provider: str | None = None):
        super().__init__(llm)
        self.source = source
        self.provider = provider

    def scout(self, brief: str = "", signals_text: str = "") -> Idea:
        """Вернуть одну структурированную идею (JSON, не эссе).

        signals_text — реальные сигналы трендов (HackerNews/GitHub и т.п.),
        которые модель должна учитывать как отправную точку.
        """
        prompt = (
            "Сгенерируй бизнес-идею цифрового продукта. "
            "Контекст: " + (brief or "нишевый SaaS для малого бизнеса") + ".\n"
        )
        if signals_text:
            prompt += (
                "Живые сигналы трендов (учитывай их, но не копируй буквально):\n"
                f"{signals_text}\n"
            )
        prompt += (
            "Верни строго структурированный JSON по схеме Idea: "
            "idea_id, title (<=120), description (<=500), target_market, "
            "revenue_estimate_monthly_usd {low, mid, high}, effort_estimate_days, "
            "competition_score (0..1), confidence (0..1), source_signals (массив URL)."
        )
        idea = self.llm.complete_json(prompt, schema=Idea, provider=self.provider)
        idea.source_agent = self.source
        return idea


def scout_ideas(llm: LLMClient, sources: list[str] | None = None, brief: str = "", signals_text: str = "") -> list[Idea]:
    """Собрать идеи от всех скаутов (по умолчанию — grok, gpt, claude).

    signals_text передаётся каждому скауту как реальный контекст трендов.
    В mock-режиме дедупликация по title не нужна: все вернут один шаблон.
    """
    sources = sources or ["grok", "gpt", "claude"]
    ideas: list[Idea] = []
    for src in sources:
        try:
            agent = IdeaScoutAgent(llm, source=src, provider=None)  # provider=None -> маршрутизация клиента
            idea = agent.scout(brief, signals_text=signals_text)
            ideas.append(idea)
            logger.info("Скаут %s -> идея: %s (score=%.3f)", src, idea.title, idea.rank_score())
        except Exception as exc:  # noqa: BLE001 — один упавший скаут не ломает весь пайплайн
            logger.warning("Скаут %s не вернул идею: %s", src, exc)
    return ideas
