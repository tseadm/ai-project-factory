"""Анализ рынка до выбора идеи (Фаза A).

Требование: перед одобрением идеи система обязана описать потенциального
пользователя, ширину/глубину рынка, рвы перед конкурентами, спрос,
востребованность и инвестиционный потенциал, а также гипотезы спроса.

Числа здесь — оценки (LLM/эвристика), поэтому итоговый вердикт считается
детерминированно (`deterministic_verdict`), а не «объявляется» моделью.
"""

from __future__ import annotations

from datetime import UTC, datetime

from pydantic import Field, field_validator

from . import FactoryModel


class Persona(FactoryModel):
    """Потенциальный пользователь: кто, зачем и сколько готов платить."""

    name: str = Field(min_length=1, max_length=120)
    segment: str = Field(default="", max_length=200)
    needs: list[str] = Field(default_factory=list)
    pains: list[str] = Field(default_factory=list)
    willingness_to_pay_usd: float = Field(default=0.0, ge=0.0)
    where_to_find: list[str] = Field(default_factory=list)


class Competitor(FactoryModel):
    """Конкурент и глубина его рва."""

    name: str = Field(min_length=1, max_length=120)
    url: str = ""
    strengths: str = Field(default="", max_length=300)
    weakness: str = Field(default="", max_length=300)
    moat_depth: float = Field(default=0.0, ge=0.0, le=1.0)

    @field_validator("moat_depth", mode="after")
    @classmethod
    def _clamp(cls, v: float) -> float:
        return round(max(0.0, min(1.0, v)), 4)


class BlueOcean(FactoryModel):
    """Стратегия голубого океана: ERRC (Eliminate/Reduce/Raise/Create).

    Приоритет получают идеи, которые не конкурируют в красном океане, а
    создают новое рыночное пространство. Оценка детерминированная: LLM не
    может «объявить» голубой океан без четырёх проработанных блоков.
    """

    eliminate: list[str] = Field(default_factory=list)
    reduce: list[str] = Field(default_factory=list)
    raise_factors: list[str] = Field(default_factory=list)
    create: list[str] = Field(default_factory=list)
    why: str = Field(default="", max_length=600)
    is_blue_ocean: bool = False

    def score(self) -> float:
        """0..1: полнота ERRC (60%) + новизна Create (40%)."""
        groups = [self.eliminate, self.reduce, self.raise_factors, self.create]
        coverage = sum(1 for g in groups if g) / 4.0
        novelty = min(1.0, len(self.create) / 3.0)
        return round(0.6 * coverage + 0.4 * novelty, 4)

    def qualifies(self) -> bool:
        """Голубой океан только при заявке + полном ERRC + реальном Create."""
        return (
            self.is_blue_ocean
            and self.score() >= 0.6
            and bool(self.eliminate)
            and bool(self.reduce)
            and bool(self.raise_factors)
            and bool(self.create)
        )


class DemandHypothesis(FactoryModel):
    """Проверяемая гипотеза спроса (что и как будем измерять)."""

    statement: str = Field(min_length=1, max_length=300)
    evidence: str = Field(default="", max_length=500)
    confidence: float = Field(default=0.0, ge=0.0, le=1.0)
    test_plan: str = Field(default="", max_length=300)

    @field_validator("confidence", mode="after")
    @classmethod
    def _clamp(cls, v: float) -> float:
        return round(max(0.0, min(1.0, v)), 4)


class MarketAnalysis(FactoryModel):
    """Структурированный анализ рынка одной идеи."""

    idea_id: str = ""
    title: str = Field(min_length=1, max_length=120)

    # --- пользователь ---
    target_user: Persona

    # --- ширина и глубина рынка ---
    market_width: str = Field(
        default="", max_length=500, description="сколько сегментов/каналов охватывает"
    )
    market_depth: str = Field(
        default="", max_length=500, description="частота и интенсивность использования"
    )
    tam_usd: float = Field(default=0.0, ge=0.0)
    sam_usd: float = Field(default=0.0, ge=0.0)
    som_usd: float = Field(default=0.0, ge=0.0)

    # --- спрос/востребованность ---
    demand_score: float = Field(default=0.0, ge=0.0, le=1.0)
    urgency_score: float = Field(default=0.0, ge=0.0, le=1.0)

    # --- конкуренция и рвы ---
    competition_score: float = Field(default=0.0, ge=0.0, le=1.0)
    competitors: list[Competitor] = Field(default_factory=list)
    moats: list[str] = Field(
        default_factory=list,
        description="наши рвы: данные, сеть, бренд, цена входа",
    )
    moat_score: float = Field(default=0.0, ge=0.0, le=1.0)

    # --- инвестиции ---
    investment_potential_usd: float = Field(default=0.0, ge=0.0)
    payback_months: int = Field(default=0, ge=0, le=120)

    # --- гипотезы и вывод ---
    hypotheses: list[DemandHypothesis] = Field(default_factory=list)
    blue_ocean: BlueOcean | None = None
    verdict: str = Field(default="watch", pattern="^(go|watch|no_go)$")
    confidence: float = Field(default=0.0, ge=0.0, le=1.0)
    rationale: str = Field(default="", max_length=800)

    source_agent: str = "market_analyst"
    analyzed_at: str = Field(default_factory=lambda: datetime.now(UTC).isoformat())

    @field_validator(
        "demand_score", "urgency_score", "competition_score", "moat_score", "confidence",
        mode="after",
    )
    @classmethod
    def _clamp(cls, v: float) -> float:
        return round(max(0.0, min(1.0, v)), 4)

    def market_score(self) -> float:
        """Детерминированная сводная оценка рынка 0..1.

        Веса: спрос 0.30, востребованность 0.20, рвы 0.20,
        инвестиционный потенциал 0.20 (нормируется к $1M), конкуренция 0.10
        (обратная).
        """
        investment = min(1.0, self.investment_potential_usd / 1_000_000.0)
        score = (
            0.30 * self.demand_score
            + 0.20 * self.urgency_score
            + 0.20 * self.moat_score
            + 0.20 * investment
            + 0.10 * (1.0 - self.competition_score)
        )
        return round(max(0.0, min(1.0, score)), 4)

    def blue_ocean_score(self) -> float:
        return self.blue_ocean.score() if self.blue_ocean else 0.0

    def is_blue_ocean(self) -> bool:
        return bool(self.blue_ocean and self.blue_ocean.qualifies())

    def deterministic_verdict(self) -> str:
        """Вердикт по фиксированным порогам — LLM не решает, идти ли в рынок."""
        score = self.market_score()
        if score >= 0.6:
            return "go"
        if score >= 0.4:
            return "watch"
        return "no_go"

    def to_gate_context(self) -> dict:
        """Компактный срез для владельца на гейте idea_approval."""
        return {
            "idea_id": self.idea_id,
            "title": self.title,
            "target_user": self.target_user.model_dump(),
            "market_width": self.market_width,
            "market_depth": self.market_depth,
            "tam_usd": self.tam_usd,
            "sam_usd": self.sam_usd,
            "som_usd": self.som_usd,
            "demand_score": self.demand_score,
            "urgency_score": self.urgency_score,
            "competition_score": self.competition_score,
            "competitors": [c.model_dump() for c in self.competitors],
            "moats": self.moats,
            "moat_score": self.moat_score,
            "investment_potential_usd": self.investment_potential_usd,
            "payback_months": self.payback_months,
            "hypotheses": [h.model_dump() for h in self.hypotheses],
            "blue_ocean": self.blue_ocean.model_dump() if self.blue_ocean else None,
            "blue_ocean_score": self.blue_ocean_score(),
            "is_blue_ocean": self.is_blue_ocean(),
            "llm_verdict": self.verdict,
            "deterministic_verdict": self.deterministic_verdict(),
            "market_score": self.market_score(),
            "confidence": self.confidence,
            "rationale": self.rationale,
        }


def blue_ocean_priority(rank_score: float, analysis: MarketAnalysis | None) -> tuple:
    """Ключ приоритета идеи: голубой океан > blue_score > рынок > rank.

    Используется в ideation после анализа рынка, чтобы идеи, создающие новое
    рыночное пространство, поднимались в шорт-листе и гейте владельца.
    """
    if analysis is None:
        return (0, 0.0, 0.0, round(rank_score, 4))
    return (
        1 if analysis.is_blue_ocean() else 0,
        analysis.blue_ocean_score(),
        analysis.market_score(),
        round(rank_score, 4),
    )
