"""Обратная связь пользователей и петля изменений продукта (Фаза 6B).

После запуска и продвижения система собирает реальные отзывы, сверяет их
с рыночными гипотезами и предлагает изменения продукта. Все числа
(feedback_count, sentiment_avg) считаются детерминированно по фактическим
записям — LLM не имеет права «дорисовать» отзывы.
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime

from pydantic import Field, field_validator

from . import FactoryModel


class UserFeedback(FactoryModel):
    """Один реальный отзыв/сигнал от пользователя."""

    feedback_id: str = Field(default_factory=lambda: str(uuid.uuid4()))
    source: str = Field(default="api", max_length=60)
    text: str = Field(min_length=1, max_length=4000)
    rating: int | None = Field(default=None, ge=1, le=5)
    sentiment: float = Field(default=0.0, ge=-1.0, le=1.0)
    category: str = Field(default="general", max_length=60)
    created_at: str = Field(default_factory=lambda: datetime.now(UTC).isoformat())


class HypothesisUpdate(FactoryModel):
    """Вердикт по рыночной гипотезе на основании реальных отзывов."""

    statement: str = Field(min_length=1, max_length=300)
    status: str = Field(
        default="inconclusive",
        pattern="^(proposed|validated|rejected|inconclusive)$",
    )
    evidence_count: int = Field(default=0, ge=0)
    evidence: list[str] = Field(default_factory=list)
    decision: str = Field(default="", max_length=500)


class ProductChange(FactoryModel):
    """Изменение продукта, предложенное по обратной связи."""

    change_id: str = Field(default="C1", max_length=20)
    title: str = Field(min_length=1, max_length=200)
    description: str = Field(min_length=1, max_length=2000)
    priority: int = Field(default=3, ge=1, le=5)
    acceptance_criteria: list[str] = Field(default_factory=list)
    test_spec: str = Field(default="", max_length=2000)
    estimated_minutes: int = Field(default=30, ge=15, le=60)

    @field_validator("acceptance_criteria")
    @classmethod
    def _need_criteria(cls, v: list[str]) -> list[str]:
        return v or ["изменение реализовано"]


class FeedbackReport(FactoryModel):
    """Агрегированный результат анализа обратной связи."""

    project_id: str = ""
    feedback_count: int = Field(default=0, ge=0)
    has_data: bool = False
    sentiment_avg: float = Field(default=0.0, ge=-1.0, le=1.0)
    top_pains: list[str] = Field(default_factory=list)
    requested_features: list[str] = Field(default_factory=list)
    hypothesis_updates: list[HypothesisUpdate] = Field(default_factory=list)
    product_changes: list[ProductChange] = Field(default_factory=list)
    strategy_changes: list[str] = Field(default_factory=list)
    summary: str = Field(default="", max_length=1500)
    consumed_feedback_ids: list[str] = Field(default_factory=list)
    source_agent: str = "feedback_analyst"
    analyzed_at: str = Field(default_factory=lambda: datetime.now(UTC).isoformat())

    @field_validator("sentiment_avg", mode="after")
    @classmethod
    def _clamp(cls, v: float) -> float:
        return round(max(-1.0, min(1.0, v)), 4)

    def has_changes(self) -> bool:
        return bool(self.product_changes)

    def to_gate_context(self) -> dict:
        return {
            "feedback_count": self.feedback_count,
            "sentiment_avg": self.sentiment_avg,
            "top_pains": self.top_pains,
            "requested_features": self.requested_features,
            "hypothesis_updates": [h.model_dump() for h in self.hypothesis_updates],
            "product_changes": [c.model_dump() for c in self.product_changes],
            "strategy_changes": self.strategy_changes,
            "summary": self.summary,
        }
