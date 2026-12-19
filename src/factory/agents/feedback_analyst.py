"""Feedback Analyst (Фаза 6B): отзывы → гипотезы → изменения продукта.

Ключевые гарантии:
- анализ запускается только при наличии реальных отзывов (вызывающий код
  не зовёт агента на пустом списке) — LLM не выдумывает обратную связь;
- числа (`feedback_count`, `sentiment_avg`, `consumed_feedback_ids`)
  пересчитываются детерминированно после ответа модели;
- предложенные изменения продукта уходят владельцу через гейт
  `PRODUCT_CHANGE`, а не применяются автоматически.
"""

from __future__ import annotations

import logging

from factory.agents.base import Agent
from factory.domain.feedback import FeedbackReport, UserFeedback
from factory.llm import LLMClient

logger = logging.getLogger("factory.agents.feedback")


class FeedbackAnalyst(Agent):
    name = "feedback_analyst"

    def __init__(self, llm: LLMClient, provider: str | None = None):
        super().__init__(llm)
        self.provider = provider

    def analyze(
        self,
        feedback: list[UserFeedback],
        market_analyses: list[dict] | None = None,
        task_graph: dict | None = None,
        project_id: str = "",
    ) -> FeedbackReport:
        """Свести отзывы в отчёт: боли, фичи, вердикты гипотез, изменения."""
        if not feedback:
            return FeedbackReport(project_id=project_id, has_data=False)

        lines = [
            f"- [{f.feedback_id[:8]}] {f.source} rating={f.rating} "
            f"sentiment={f.sentiment}: {f.text[:500]}"
            for f in feedback[:200]
        ]
        hypotheses = []
        for analysis in market_analyses or []:
            for h in analysis.get("hypotheses") or []:
                hypotheses.append(h.get("statement", ""))
        prompt = (
            "Ты — продуктовый аналитик. Проанализируй РЕАЛЬНУЮ обратную связь "
            "пользователей и верни строго JSON по схеме FeedbackReport.\n"
            f"Проект: {project_id}\n"
            f"Отзывы ({len(feedback)}):\n" + "\n".join(lines) + "\n"
        )
        if hypotheses:
            prompt += (
                "Рыночные гипотезы для проверки (status: validated/rejected/"
                "inconclusive + evidence):\n- " + "\n- ".join(hypotheses[:20]) + "\n"
            )
        prompt += (
            "Заполни: sentiment_avg (-1..1), top_pains, requested_features, "
            "hypothesis_updates (statement, status, evidence_count, evidence, decision), "
            "product_changes (change_id C1.., title, description, priority 1..5, "
            "acceptance_criteria, test_spec, estimated_minutes 15..60), "
            "strategy_changes и summary. Не выдумывай отзывы, опирайся только на список."
        )
        report = self.llm.complete_json(prompt, schema=FeedbackReport, provider=self.provider)

        # Детерминированные поля — из фактических данных, не из ответа модели.
        report.project_id = project_id
        report.feedback_count = len(feedback)
        report.has_data = True
        report.sentiment_avg = round(sum(f.sentiment for f in feedback) / len(feedback), 4)
        report.consumed_feedback_ids = [f.feedback_id for f in feedback]
        self.log(
            "отзывов=%d sentiment=%.2f гипотез=%d изменений=%d",
            report.feedback_count, report.sentiment_avg,
            len(report.hypothesis_updates), len(report.product_changes),
        )
        return report
