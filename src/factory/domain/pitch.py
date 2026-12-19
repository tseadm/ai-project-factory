"""Pitch-документ по оформленной идее (презентация для владельца/инвестора).

Создаётся ПОСЛЕ гейта идеи и ДО дизайна/разработки: он фиксирует, что именно
строим, для кого, на чём защищаемся и по каким фазам (pre_seed -> seed -> A -> B
-> C) это делается. Все поля с дефолтами — частичный ответ модели не ломает
пайплайн, недостающее детерминированно добирается из `Idea`/`NicheThesis`.
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime

from pydantic import Field

from . import FactoryModel
from .idea import PhasePlan


class Slide(FactoryModel):
    """Один слайд: заголовок + тезисы."""

    title: str = Field(default="", max_length=120)
    bullets: list[str] = Field(default_factory=list)


class PitchDeck(FactoryModel):
    """Презентация идеи: проблема, решение, рынок, рвы, фазы, запрос."""

    deck_id: str = Field(default_factory=lambda: f"pitch-{uuid.uuid4().hex[:8]}")
    idea_id: str = ""
    product_name: str = Field(default="", max_length=120)
    one_liner: str = Field(default="", max_length=200)
    problem: str = Field(default="", max_length=600)
    solution: str = Field(default="", max_length=600)
    target_audience: str = Field(default="", max_length=300)
    audience_size_users: int = Field(default=0, ge=0)
    market_size: str = Field(default="", max_length=300)
    moats: list[str] = Field(default_factory=list)
    business_model: str = Field(default="", max_length=300)
    go_to_market: str = Field(default="", max_length=400)
    phases: list[PhasePlan] = Field(default_factory=list)
    ask_usd: float = Field(default=0.0, ge=0.0)
    use_of_funds: list[str] = Field(default_factory=list)
    risks: list[str] = Field(default_factory=list)
    slides: list[Slide] = Field(default_factory=list)
    md_path: str = ""
    created_at: str = Field(default_factory=lambda: datetime.now(UTC).isoformat())

    def total_capital_usd(self) -> float:
        """Сколько капитала требует весь план фаз."""
        return round(sum(p.capital_usd for p in self.phases), 2)

    def phases_missing(self) -> list[str]:
        """Какие фазы из pre_seed..C не описаны."""
        from .idea import PHASE_ORDER

        described = {p.phase for p in self.phases if p.must_do or p.goal}
        return [p for p in PHASE_ORDER if p not in described]
