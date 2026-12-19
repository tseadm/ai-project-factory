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


class Moat(FactoryModel):
    """Естественное преимущество (ров): почему нас трудно скопировать."""

    name: str = Field(min_length=1, max_length=160)
    # data | network | brand | cost | regulation | distribution | integration
    kind: str = Field(default="data", max_length=40)
    strength: float = Field(default=0.5, ge=0.0, le=1.0)
    why_durable: str = Field(default="", max_length=300)


class AudienceEstimate(FactoryModel):
    """Прикидка аудитории на этапе идеи (не заменяет анализ рынка)."""

    segment: str = Field(default="", max_length=200)
    size_users: int = Field(default=0, ge=0)
    reachable_channels: list[str] = Field(default_factory=list)
    paying_share: float = Field(default=0.02, ge=0.0, le=1.0)
    notes: str = Field(default="", max_length=300)


class PhasePlan(FactoryModel):
    """Фаза развития продукта: pre_seed -> seed -> A -> B -> C."""

    phase: str = Field(pattern=r"^(pre_seed|seed|a|b|c)$")
    goal: str = Field(default="", max_length=200)
    must_do: list[str] = Field(default_factory=list)
    kpi: str = Field(default="", max_length=200)
    capital_usd: float = Field(default=0.0, ge=0.0)


PHASE_ORDER = ["pre_seed", "seed", "a", "b", "c"]


class NicheThesis(FactoryModel):
    """Нишевая стратегия: занять нишу тремя опорами и стать нижним слоем.

    Три опоры (все обязательны, иначе тезис не проработан):
      1) естественные преимущества/рвы и выдерживают ли они масштабирование;
      2) ширина и глубина рынка;
      3) низкие издержки -> выдавливание конкурентов ценой.
    Плюс платформенный ход: стать слоем, на котором строят смежные продукты.
    Оценка (`niche_score`) — детерминированная, не «мнение» модели.
    """

    moats: list[Moat] = Field(default_factory=list)
    moats_hold_scaling: bool = False
    scaling_barrier: str = Field(default="", max_length=300)
    market_width: str = Field(default="", max_length=200)
    market_depth: str = Field(default="", max_length=200)
    cost_advantage: str = Field(default="", max_length=300)
    # насколько наши издержки ниже отраслевых (0..100 %)
    cost_gap_pct: float = Field(default=0.0, ge=0.0, le=100.0)
    displacement_plan: str = Field(default="", max_length=300)
    platform_layer: str = Field(default="", max_length=200)
    # насколько дорого смежникам уйти с нашего слоя (0..1)
    platform_lock_in: float = Field(default=0.0, ge=0.0, le=1.0)
    audience: AudienceEstimate = Field(default_factory=AudienceEstimate)
    phases: list[PhasePlan] = Field(default_factory=list)

    def moat_strength(self) -> float:
        if not self.moats:
            return 0.0
        return round(sum(m.strength for m in self.moats) / len(self.moats), 4)

    def phases_covered(self) -> float:
        """Доля покрытых фаз pre_seed..C (0..1) — без выдуманных фаз."""
        have = {p.phase for p in self.phases if p.must_do or p.goal}
        return round(len(set(PHASE_ORDER) & have) / len(PHASE_ORDER), 4)

    def niche_score(self) -> float:
        """Детерминированная оценка нишевого тезиса (0..1)."""
        score = 0.30 * self.moat_strength()
        score += 0.10 if self.moats_hold_scaling else 0.0
        score += 0.05 * bool(self.market_width) + 0.05 * bool(self.market_depth)
        score += 0.15 * min(self.cost_gap_pct / 50.0, 1.0)
        score += 0.10 if self.displacement_plan else 0.0
        score += 0.10 if self.platform_layer else 0.0
        score += 0.15 * self.phases_covered()
        return round(min(score, 1.0), 4)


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

    # Нишевая стратегия (рвы, издержки, платформа-нижний слой, аудитория,
    # фазы pre_seed..C). None -> идея без проработанной ниши (штраф в ранжировании).
    niche: NicheThesis | None = None

    # Пользовательские функции MVP: каждая обязана попасть в план (задача,
    # title/description/acceptance_criteria). Проверяется детерминированно
    # (services.plan_coverage), а не «мнением» критика-LLM.
    core_features: list[str] = Field(
        default_factory=list,
        description="Функции MVP, которые план обязан закрыть задачами",
    )

    # Флаги, выставляемые детерминированным фильтром реальности (не LLM)
    requires_legal_review: bool = False
    legal_reason: str = ""
    dedup_matches: list[str] = Field(
        default_factory=list,
        description="URL-ы похожих существующих продуктов",
    )

    # Кем сгенерирована (например "grok", "gpt", "claude", "owner")
    source_agent: str = "unknown"

    @field_validator("competition_score", "confidence", mode="after")
    @classmethod
    def _clamp(cls, v: float) -> float:
        return round(max(0.0, min(1.0, v)), 4)

    @field_validator("core_features", mode="before")
    @classmethod
    def _clean_features(cls, v: object) -> object:
        """Схлопнуть мусор от модели: пустые строки, дубли, хвосты >8 пунктов."""
        if v is None:
            return []
        if isinstance(v, str):
            v = [v]
        if not isinstance(v, list):
            return v
        out: list[str] = []
        seen: set[str] = set()
        for item in v:
            text = str(item or "").strip().strip("-—•*").strip()
            if not text:
                continue
            text = " ".join(text.split())[:120]
            key = text.lower()
            if key in seen:
                continue
            seen.add(key)
            out.append(text)
        return out[:8]

    @model_validator(mode="after")
    def _check_revenue_order(self) -> Idea:
        if self.revenue_estimate_monthly_usd.mid > self.revenue_estimate_monthly_usd.high:
            raise ValueError("mid не может превышать high")
        if self.revenue_estimate_monthly_usd.low > self.revenue_estimate_monthly_usd.mid:
            raise ValueError("low не может превышать mid")
        return self

    def rank_score(self) -> float:
        """Формула из спецификации 2.3: revenue_mid / (effort_days * (1 + competition_score))."""
        denom = self.effort_estimate_days * (1.0 + self.competition_score)
        return round(self.revenue_estimate_monthly_usd.mid / max(denom, 1e-9), 4)

    def niche_score(self) -> float:
        """Оценка нишевого тезиса (0 -> тезис отсутствует)."""
        return self.niche.niche_score() if self.niche else 0.0

    def opportunity_score(self) -> float:
        """rank_score с поправкой на нишу: экономика + защищённость.

        Множитель 0.5..1.5: идея без проработанной ниши теряет половину веса,
        сильный тезис (ниша + рвы + издержки + платформа) получает до +50%.
        """
        return round(self.rank_score() * (0.5 + self.niche_score()), 4)

    def is_regulated(self) -> bool:
        return self.requires_legal_review
