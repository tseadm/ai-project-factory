"""Сверка развития проекта со стадиями pre_seed → seed → A → B → C.

После запуска фабрика не просто собирает метрики: она обязана ответить, на какой
стадии проект находится, выполнен ли KPI текущей стадии и можно ли переходить к
следующей. Всё считается детерминированно по метрикам (`dau`, `conversion`,
`mrr`, `retention`) и KPI-строкам фаз из нишевого тезиса — LLM не может
объявить стадию «пройденной» вопреки цифрам.
"""

from __future__ import annotations

import re

from pydantic import Field

from . import FactoryModel
from .idea import PHASE_ORDER, PhasePlan

# Ключевые слова KPI-строки -> метрика снимка метрик.
KPI_METRICS: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("mrr", ("mrr", "arr", "revenue", "выручк", "доход")),
    ("dau", ("dau", "wau", "users", "user", "пользовател", "аудитори")),
    ("conversion", ("conversion", "конверси", "cr", "cr%")),
    ("retention", ("retention", "удержан", "возвращаемост")),
)

_NUMBER = re.compile(r"(\d+(?:[.,]\d+)?)\s*([kкmм])?")


class PhaseCheck(FactoryModel):
    """Сверка одной стадии: цель, KPI, факт и вердикт."""

    phase: str
    goal: str = ""
    kpi: str = ""
    metric: str = ""
    target: float | None = None
    current: float | None = None
    kpi_met: bool = False
    evidence: str = ""


class PhaseReview(FactoryModel):
    """Итог сверки со стадиями: где мы, что не выполнено, можно ли двигаться."""

    project_id: str = ""
    current_phase: str = ""
    next_phase: str = ""
    verdict: str = Field(
        default="no_phases",
        pattern="^(no_phases|behind|on_track|ready_to_advance|completed)$",
    )
    checks: list[PhaseCheck] = Field(default_factory=list)
    rationale: str = Field(default="", max_length=800)
    metrics: dict = Field(default_factory=dict)

    def as_line(self) -> str:
        """Короткая строка для отчёта/аудита."""
        if self.verdict == "no_phases":
            return "Стадии развития не заданы в нишевом тезисе."
        tail = f" → {self.next_phase}" if self.next_phase else ""
        return f"Стадия {self.current_phase or '?'}: {self.verdict}{tail}. {self.rationale}"


def _extract_target(kpi: str, metric: str) -> float | None:
    """Число цели из KPI-строки ("$200 MRR", "1.5k users", "5%")."""
    match = _NUMBER.search(kpi or "")
    if not match:
        return None
    value = float(match.group(1).replace(",", "."))
    suffix = (match.group(2) or "").lower()
    if suffix in ("k", "к"):
        value *= 1_000
    elif suffix in ("m", "м"):
        value *= 1_000_000
    if metric == "conversion" and value > 1:
        value /= 100  # "5%" -> 0.05
    return round(value, 4)


def _metric_for(kpi: str) -> str:
    low = (kpi or "").lower()
    for metric, words in KPI_METRICS:
        if any(w in low for w in words):
            return metric
    return ""


def check_phase(phase: PhasePlan, metrics: dict) -> PhaseCheck:
    """Сверить одну стадию с фактическими метриками (без выдумок)."""
    metric = _metric_for(phase.kpi)
    target = _extract_target(phase.kpi, metric) if metric else None
    current = metrics.get(metric) if metric else None
    check = PhaseCheck(
        phase=phase.phase,
        goal=phase.goal,
        kpi=phase.kpi,
        metric=metric,
        target=target,
        current=float(current) if isinstance(current, int | float) else None,
    )
    if not phase.kpi:
        check.evidence = "KPI стадии не задан — сверять нечего"
        return check
    if not metric or target is None:
        check.evidence = f"KPI '{phase.kpi}' не сопоставлен с метрикой"
        return check
    if check.current is None:
        check.evidence = f"метрика '{metric}' не собрана"
        return check
    check.kpi_met = check.current >= target
    sign = ">=" if check.kpi_met else "<"
    check.evidence = f"{metric}={check.current:.4g} {sign} {target:.4g}"
    return check


def review_phases(
    phases: list[PhasePlan],
    metrics: dict,
    *,
    project_id: str = "",
    sentiment: float = 0.0,
) -> PhaseReview:
    """Сверка со стадиями: текущая фаза, выполнение KPI, готовность к переходу.

    Правила (детерминированные):
      * нет стадий -> `no_phases`;
      * KPI текущей стадии достигнут и есть следующая -> `ready_to_advance`;
      * KPI не достигнут -> `on_track`, а при отсутствии метрик или негативе
        отзывов (sentiment <= -0.3) -> `behind`;
      * все стадии пройдены -> `completed`.
    """
    if not phases:
        return PhaseReview(project_id=project_id, metrics=dict(metrics))

    ordered = sorted(
        phases, key=lambda p: PHASE_ORDER.index(p.phase) if p.phase in PHASE_ORDER else 99
    )
    checks = [check_phase(p, metrics) for p in ordered]

    review = PhaseReview(project_id=project_id, checks=checks, metrics=dict(metrics))

    # Индекс последней ПРОЙДЕННОЙ стадии (KPI выполнен). -1 — не пройдено ничего:
    # тогда проект находится на первой стадии и копит доказательства KPI.
    passed = -1
    for i, check in enumerate(checks):
        if not check.kpi_met:
            break
        passed = i
    # Стадии идут по порядку: непройденная более ранняя не даёт «перескочить» вперёд.

    if passed >= 0:
        review.current_phase = checks[passed].phase
        next_index = passed + 1
    else:
        next_index = 1
    has_next = next_index < len(checks)
    review.next_phase = checks[next_index].phase if has_next else ""
    if passed < 0:
        review.current_phase = checks[0].phase

    if passed == len(checks) - 1:
        review.verdict = "completed"
        review.rationale = "все стадии выполнены — продукт вышел на целевые KPI"
        return review
    if passed >= 0 and has_next:
        review.verdict = "ready_to_advance"
        review.rationale = (
            f"KPI стадии {checks[passed].phase} выполнен — можно переходить "
            f"к {review.next_phase}"
        )
        return review

    blocking = checks[0]
    if blocking.current is None or sentiment <= -0.3:
        review.verdict = "behind"
        if sentiment <= -0.3:
            review.rationale = (
                f"негативные отзывы (sentiment={sentiment:.2f}) при невыполненном KPI"
            )
        elif not blocking.metric:
            review.rationale = (
                f"KPI стадии {blocking.phase} ('{blocking.kpi}') не сопоставлен "
                "с метриками — нужны ручные данные"
            )
        else:
            review.rationale = f"нет данных для сверки стадии {blocking.phase}"
    else:
        review.verdict = "on_track"
        review.rationale = f"KPI стадии {blocking.phase} не выполнен: {blocking.evidence}"
    return review
