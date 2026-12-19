"""Market Analyst (Фаза A): анализ рынка до выбора идеи.

Агент обязан вернуть строгий JSON `MarketAnalysis`, а не эссе: персона,
ширина/глубина рынка, TAM/SAM/SOM, конкуренты и рвы, спрос/востребованность,
инвестиционный потенциал и проверяемые гипотезы.

Один упавший анализ не ломает пайплайн: идея остаётся в шорт-листе без
market-контекста, а ошибка пишется в лог (fail-open на уровне анализа,
fail-closed на уровне решения владельца).
"""

from __future__ import annotations

import logging

from factory.agents.base import Agent
from factory.domain.idea import Idea
from factory.domain.market import MarketAnalysis
from factory.llm import LLMClient

logger = logging.getLogger("factory.agents.market")


class MarketAnalyst(Agent):
    """Оценивает идею как рынок: спрос, конкуренцию, рвы, инвестиции."""

    name = "market_analyst"

    def __init__(self, llm: LLMClient, provider: str | None = None):
        super().__init__(llm)
        self.provider = provider

    _FOCUS = (
        "",
        "Фокус этого анализа: конкуренты, их силы/слабости и наши рвы.",
        "Фокус этого анализа: потенциальный пользователь, боли и спрос.",
        "Фокус этого анализа: инвестиционный потенциал и срок окупаемости.",
    )

    def analyze(self, idea: Idea, signals_text: str = "", variant: int = 0) -> MarketAnalysis:
        """Вернуть анализ рынка по идее (строгий JSON).

        `variant` задаёт фокус члена роя, чтобы мнения не были копией друг друга;
        агрегация выполняется детерминированно в services/swarm.py.
        """
        prompt = (
            "Ты — аналитик рынка и венчурный скаут. Проведи тщательный анализ "
            "рынка для продуктовой идеи. Не пиши эссе, верни строго JSON "
            "по схеме MarketAnalysis.\n"
            f"Идея: {idea.title}\n"
            f"Описание: {idea.description}\n"
            f"Целевой рынок: {idea.target_market}\n"
        )
        focus = self._FOCUS[variant % len(self._FOCUS)]
        if focus:
            prompt += focus + "\n"
        if signals_text:
            prompt += f"Живые сигналы трендов (используй как фактуру):\n{signals_text}\n"
        prompt += (
            "Обязательно заполни:\n"
            " - target_user (Persona): сегмент, потребности, боли, "
            "готовность платить, где искать;\n"
            " - market_width (сколько сегментов/каналов) и market_depth (частота использования);\n"
            " - tam_usd, sam_usd, som_usd — оценки в USD (числа, не строки);\n"
            " - demand_score и urgency_score (0..1);\n"
            " - competition_score (0..1), competitors (имя, ссылка, силы, слабости, moat_depth);\n"
            " - moats (наши рвы: данные, сеть, бренд, цена входа) и moat_score (0..1);\n"
            " - investment_potential_usd и payback_months;\n"
            " - blue_ocean (ERRC): ответь на 4 вопроса по стратегии голубого океана —\n"
            "   * eliminate: от чего в отрасли можно полностью отказаться (привычка, "
            "ненужная клиенту);\n"
            "   * reduce: какие показатели снизить ниже отраслевого стандарта;\n"
            "   * raise_factors: какие показатели поднять выше стандарта;\n"
            "   * create: что предложить такого, чего в отрасли ещё не было;\n"
            "   * is_blue_ocean: true только если все 4 блока заполнены и создаётся "
            "новое рыночное пространство; why — краткое обоснование.\n"
            "   Идеи с голубым океаном получают приоритет — не заявляй его без "
            "конкретики;\n"
            " - hypotheses: 3+ проверяемых гипотезы спроса (statement, evidence, "
            "confidence, test_plan);\n"
            " - verdict: go|watch|no_go, confidence (0..1), rationale.\n"
            "Числа должны быть согласованы: tam >= sam >= som."
        )
        analysis = self.llm.complete_json(prompt, schema=MarketAnalysis, provider=self.provider)
        analysis.idea_id = idea.idea_id
        if not analysis.title:
            analysis.title = idea.title
        self.log(
            "рынок: score=%.3f verdict=%s (%s)",
            analysis.market_score(), analysis.verdict, analysis.deterministic_verdict(),
        )
        return analysis

    def analyze_many(
        self,
        ideas: list[Idea],
        limit: int = 3,
        signals_text: str = "",
    ) -> list[MarketAnalysis]:
        """Проанализировать top-N идей; упавшие пропускаются с логом."""
        out: list[MarketAnalysis] = []
        for idea in ideas[: max(1, limit)]:
            try:
                out.append(self.analyze(idea, signals_text=signals_text))
            except Exception as exc:  # noqa: BLE001 — анализ вторичен для запуска идеи
                logger.warning("Анализ рынка для '%s' не выполнен: %s", idea.title, exc)
        return out
