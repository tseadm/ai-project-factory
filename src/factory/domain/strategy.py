"""Стратегия и аналитика (Фаза 6C).

Слой отвечает на вопрос «что делать дальше» на основе реальных метрик,
обратной связи и экспериментов. Решение (`next_action`) считается
детерминированно по KPI/экспериментам/sentiment — LLM предлагает KPI и
эксперименты, но не может объявить «всё отлично» вопреки цифрам.
"""

from __future__ import annotations

from datetime import UTC, datetime

from pydantic import Field, model_validator

from . import FactoryModel
from .phase_review import PhaseReview


class KPI(FactoryModel):
    """Метрика с базой, целью и текущим значением."""

    name: str = Field(min_length=1, max_length=120)
    unit: str = Field(default="", max_length=30)
    baseline: float = 0.0
    target: float = 0.0
    current: float = 0.0
    direction: str = Field(default="up", pattern="^(up|down)$")

    def progress(self) -> float:
        """Прогресс к цели 0..1 (для direction=down цель меньше базы).

        Нулевая цель/база — это отсутствие измеримой цели, а не её достижение:
        иначе KPI `target=0, current=0` давал 100% и стратегия ошибочно
        выбирала `scale` без единой метрики.
        """
        span = self.target - self.baseline
        if abs(span) < 1e-9:
            return 0.0
        raw = (self.current - self.baseline) / span
        return round(max(0.0, min(1.0, raw)), 4)

    def is_met(self) -> bool:
        return self.progress() >= 1.0


class Experiment(FactoryModel):
    """A/B-эксперимент: гипотеза, варианты, метрика, решение."""

    experiment_id: str = Field(default="E1", max_length=20)
    hypothesis: str = Field(min_length=1, max_length=300)
    metric: str = Field(default="conversion", max_length=120)
    variant_a: str = Field(default="control", max_length=200)
    variant_b: str = Field(default="treatment", max_length=200)
    status: str = Field(default="proposed", pattern="^(proposed|running|decided)$")
    winner: str = Field(default="none", pattern="^(a|b|none)$")
    lift_pct: float = 0.0
    sample_size: int = Field(default=0, ge=0)
    decision: str = Field(default="", max_length=300)

    @model_validator(mode="after")
    def _decided_has_winner(self) -> Experiment:
        if self.status == "decided" and self.winner == "none":
            # Решённый эксперимент без победителя — это «без эффекта», фиксируем явно.
            self.decision = self.decision or "эффект не обнаружен"
        return self


class StrategyDecision(FactoryModel):
    """Решение по стратегии с обоснованием на цифрах."""

    decision: str = Field(min_length=1, max_length=300)
    rationale: str = Field(default="", max_length=800)
    based_on: list[str] = Field(default_factory=list)


class StrategyReport(FactoryModel):
    """Снимок стратегии за период (хранится в history)."""

    project_id: str = ""
    cycle: int = Field(default=1, ge=1)
    period_start: str = ""
    period_end: str = ""

    north_star_metric: str = Field(default="", max_length=120)
    north_star_value: float = 0.0
    kpis: list[KPI] = Field(default_factory=list)
    experiments: list[Experiment] = Field(default_factory=list)
    decisions: list[StrategyDecision] = Field(default_factory=list)

    next_action: str = Field(default="iterate", pattern="^(scale|iterate|pivot|stop)$")
    rationale: str = Field(default="", max_length=1500)

    # Сверка со стадиями pre_seed..C (детерминированно, см. domain/phase_review.py)
    phase_review: PhaseReview | None = None
    metrics_snapshot: dict = Field(default_factory=dict)
    feedback_summary: str = Field(default="", max_length=800)
    market_score: float = Field(default=0.0, ge=0.0, le=1.0)
    source_agent: str = "strategy_agent"
    updated_at: str = Field(default_factory=lambda: datetime.now(UTC).isoformat())

    def kpi_progress_avg(self) -> float:
        if not self.kpis:
            return 0.0
        return round(sum(k.progress() for k in self.kpis) / len(self.kpis), 4)

    def best_experiment_lift(self) -> float:
        decided = [e for e in self.experiments if e.status == "decided" and e.winner != "none"]
        if not decided:
            return 0.0
        best = max(decided, key=lambda e: e.lift_pct)
        return best.lift_pct if best.winner == "b" else -best.lift_pct

    def compute_next_action(self, sentiment: float = 0.0) -> str:
        """Детерминированное решение scale/iterate/pivot/stop."""
        if self.market_score < 0.3 and self.kpi_progress_avg() < 0.2:
            return "stop"
        if sentiment <= -0.3 and self.kpi_progress_avg() < 0.3:
            return "pivot"
        if self.kpi_progress_avg() >= 0.8 and sentiment >= -0.1:
            return "scale"
        if self.best_experiment_lift() > 5.0:
            return "iterate"
        return "iterate"

    def to_gate_context(self) -> dict:
        return {
            "cycle": self.cycle,
            "phase_review": (
                self.phase_review.model_dump() if self.phase_review else None
            ),
            "north_star_metric": self.north_star_metric,
            "north_star_value": self.north_star_value,
            "kpi_progress_avg": self.kpi_progress_avg(),
            "next_action": self.next_action,
            "rationale": self.rationale,
            "metrics_snapshot": self.metrics_snapshot,
        }

    @classmethod
    def fallback(
        cls,
        project_id: str,
        metrics: dict,
        sentiment: float = 0.0,
        cycle: int = 1,
    ) -> StrategyReport:
        """Детерминированный снимок без LLM (если модель недоступна)."""
        report = cls(
            project_id=project_id,
            cycle=cycle,
            north_star_metric="dau",
            north_star_value=float(metrics.get("dau") or 0),
            metrics_snapshot=dict(metrics),
            feedback_summary=f"sentiment={sentiment}",
            kpis=[
                KPI(name="dau", baseline=0, target=100, current=float(metrics.get("dau") or 0)),
                KPI(name="conversion", baseline=0, target=0.05,
                    current=float(metrics.get("conversion") or 0)),
                KPI(name="mrr", baseline=0, target=1000,
                    current=float(metrics.get("mrr") or 0)),
            ],
            decisions=[StrategyDecision(
                decision="собрать данные",
                rationale="недостаточно сигнала для смены стратегии",
                based_on=["metrics"],
            )],
        )
        report.next_action = report.compute_next_action(sentiment)
        return report
