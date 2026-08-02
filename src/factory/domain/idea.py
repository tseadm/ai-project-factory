"""Идея продукта — формат из спецификации раздел 2.1.

Каждый Idea Scout агент обязан вернуть строго структурированный JSON,
не эссе. Здесь же — формула ранжирования (раздел 2.3) и флаги юридической
сложности.
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime

from pydantic import Field, field_validator, model_validator

from . import FactoryModel


class RevenueEstimate(FactoryModel):
    """Оценка месячной выручки (USD/мес), low/mid/high."""

    low: float = Field(ge=0)
    mid: float = Field(ge=0)
    high: float = Field(ge=0)


class Idea(FactoryModel):
    """Структурированная идея продукта (спецификация 2.1)."""

    idea_id: str = Field(default_factory=lambda: str(uuid.uuid4()))
    title: str = Field(min_length=1, max_length=120)
    description: str = Field(min_length=1, max_length=500)
    target_market: str = Field(min_length=1, max_length=120)
    revenue_estimate_monthly_usd: RevenueEstimate
    effort_estimate_days: int = Field(ge=1, le=365)
    competition_score: float = Field(ge=0.0, le=1.0)
    confidence: float = Field(ge=0.0, le=1.0)
    source_signals: list[str] = Field(default_factory=list)
    created_at: str = Field(default_factory=lambda: datetime.now(UTC).isoformat())

    # Флаги, выставляемые детерминированным фильтром реальности (не LLM)
    requires_legal_review: bool = False
    legal_reason: str = ""
    dedup_matches: list[str] = Field(default_factory=list, description="URL-ы похожих существующих продуктов")

    # Кем сгенерирована (например "grok", "gpt", "claude", "owner")
    source_agent: str = "unknown"

    @field_validator("competition_score", "confidence", mode="after")
    @classmethod
    def _clamp(cls, v: float) -> float:
        return round(max(0.0, min(1.0, v)), 4)

    @model_validator(mode="after")
    def _check_revenue_order(self) -> "Idea":
        if self.revenue_estimate_monthly_usd.mid > self.revenue_estimate_monthly_usd.high:
            raise ValueError("mid не может превышать high")
        if self.revenue_estimate_monthly_usd.low > self.revenue_estimate_monthly_usd.mid:
            raise ValueError("low не может превышать mid")
        return self

    def rank_score(self) -> float:
        """Формула из спецификации 2.3: revenue_mid / (effort_days * (1 + competition_score))."""
        denom = self.effort_estimate_days * (1.0 + self.competition_score)
        return round(self.revenue_estimate_monthly_usd.mid / max(denom, 1e-9), 4)

    def is_regulated(self) -> bool:
        return self.requires_legal_review
