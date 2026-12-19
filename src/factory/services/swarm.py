"""Детерминированная агрегация роя (Фаза 7, swarm-lite).

Рой даёт несколько независимых мнений, но решение принимает **код**, а не
голосование моделей:
  * числовые оценки → медиана (устойчива к выбросу одного агента);
  * конкуренты/рвы/гипотезы → объединение без дублей;
  * вердикт → большинство; ничья → «watch» (консервативно);
  * персона → самый уверенный агент.

Это исключает «консенсусную галлюцинацию»: если все агенты ошиблись одинаково,
медиана не станет правдой, но детерминированный `market_score` и гейт владельца
всё равно останутся арбитром.
"""

from __future__ import annotations

import statistics
from collections import Counter

from factory.domain.market import (
    BlueOcean,
    Competitor,
    DemandHypothesis,
    MarketAnalysis,
    Persona,
)
from factory.domain.verification import Finding, VerificationReport

_SEVERITY_RANK = {"info": 0, "warning": 1, "error": 2, "critical": 3}


def _median(values: list[float], default: float = 0.0) -> float:
    return round(statistics.median(values), 4) if values else default


def _majority(values: list[str], default: str = "") -> str:
    clean = [v for v in values if v]
    if not clean:
        return default
    counts = Counter(clean)
    top, n = counts.most_common(1)[0]
    # Ничья -> консервативное значение по умолчанию
    if list(counts.values()).count(n) > 1:
        return default
    return top


def _best_persona(analyses: list[MarketAnalysis]) -> Persona:
    best = max(analyses, key=lambda a: (a.confidence, a.target_user.name))
    return best.target_user


def aggregate_market_analyses(analyses: list[MarketAnalysis]) -> MarketAnalysis:
    """Свести мнения роя в один MarketAnalysis детерминированно."""
    if not analyses:
        raise ValueError("aggregate_market_analyses: нужен хотя бы один анализ")
    if len(analyses) == 1:
        return analyses[0]

    competitors: dict[str, Competitor] = {}
    for a in analyses:
        for c in a.competitors:
            key = c.name.strip().casefold()
            prev = competitors.get(key)
            if prev is None or c.moat_depth > prev.moat_depth:
                competitors[key] = c

    moats: list[str] = []
    seen_moats: set[str] = set()
    for a in analyses:
        for m in a.moats:
            key = m.strip().casefold()
            if key and key not in seen_moats:
                seen_moats.add(key)
                moats.append(m)

    hypotheses: dict[str, DemandHypothesis] = {}
    for a in analyses:
        for h in a.hypotheses:
            key = h.statement.strip().casefold()
            prev = hypotheses.get(key)
            if prev is None or h.confidence > prev.confidence:
                hypotheses[key] = h

    blue = [a.blue_ocean for a in analyses if a.blue_ocean is not None]
    blue_ocean: BlueOcean | None = None
    if blue:
        def _union(attr: str) -> list[str]:
            out: list[str] = []
            seen: set[str] = set()
            for item in blue:
                for value in getattr(item, attr):
                    key = value.strip().casefold()
                    if key and key not in seen:
                        seen.add(key)
                        out.append(value)
            return out

        blue_ocean = BlueOcean(
            eliminate=_union("eliminate"),
            reduce=_union("reduce"),
            raise_factors=_union("raise_factors"),
            create=_union("create"),
            is_blue_ocean=any(b.qualifies() for b in blue),
            why=next((b.why for b in blue if b.why), ""),
        )

    return MarketAnalysis(
        idea_id=analyses[0].idea_id,
        title=analyses[0].title,
        target_user=_best_persona(analyses),
        market_width=_majority([a.market_width for a in analyses]),
        market_depth=_majority([a.market_depth for a in analyses]),
        tam_usd=_median([a.tam_usd for a in analyses]),
        sam_usd=_median([a.sam_usd for a in analyses]),
        som_usd=_median([a.som_usd for a in analyses]),
        demand_score=_median([a.demand_score for a in analyses]),
        urgency_score=_median([a.urgency_score for a in analyses]),
        competition_score=_median([a.competition_score for a in analyses]),
        competitors=list(competitors.values()),
        moats=moats,
        moat_score=_median([a.moat_score for a in analyses]),
        investment_potential_usd=_median([a.investment_potential_usd for a in analyses]),
        payback_months=int(_median([float(a.payback_months) for a in analyses])),
        hypotheses=list(hypotheses.values()),
        blue_ocean=blue_ocean,
        verdict=_majority([a.verdict for a in analyses], default="watch"),
        confidence=_median([a.confidence for a in analyses]),
        rationale="Ансамбль MarketAnalyst: медиана числовых оценок, объединение "
                  "конкурентов/рвов/гипотез; вердикт — большинство.",
        source_agent="market_analyst_swarm",
    )


def aggregate_verification_reports(
    reports: list[VerificationReport],
    executor_model: str = "",
) -> VerificationReport:
    """Кворум верификаторов: finding принимается только большинством.

    Детерминированные проверки (CI, acceptance, test_spec) присутствуют во всех
    отчётах и остаются; расхождения LLM-аудита по идее требуют кворума.
    Вердикт пересчитывается детерминированно (`compute_verdict`).
    """
    if not reports:
        raise ValueError("aggregate_verification_reports: нужен хотя бы один отчёт")
    if len(reports) == 1:
        return reports[0]

    need = len(reports) // 2 + 1
    buckets: dict[tuple[str, str, str], list[Finding]] = {}
    for report in reports:
        seen: set[tuple[str, str, str]] = set()
        for finding in report.findings:
            key = (finding.area, finding.task_id, finding.title.strip().casefold())
            if key in seen:
                continue
            seen.add(key)
            buckets.setdefault(key, []).append(finding)

    merged: list[Finding] = []
    for findings in buckets.values():
        if len(findings) >= need:
            merged.append(max(findings, key=lambda f: _SEVERITY_RANK[f.severity]))

    checks: list[str] = []
    for report in reports:
        for check in report.checks_run:
            if check not in checks:
                checks.append(check)

    out = VerificationReport(
        project_id=reports[0].project_id,
        verifier_model=f"quorum:{len(reports)}",
        executor_model=executor_model or reports[0].executor_model,
        findings=merged,
        checks_run=checks,
        test_log=next((r.test_log for r in reports if r.test_log), ""),
        design_conformance_pct=round(
            sum(r.design_conformance_pct for r in reports) / len(reports), 1
        ),
        attempts=max(r.attempts for r in reports),
    )
    out.compute_verdict()
    return out


def swarm_spread(analyses: list[MarketAnalysis]) -> dict:
    """Разброс мнений — индикатор нестабильности рынка (для аудита)."""
    def spread(values: list[float]) -> float:
        return round(max(values) - min(values), 4) if values else 0.0

    return {
        "members": len(analyses),
        "demand_spread": spread([a.demand_score for a in analyses]),
        "competition_spread": spread([a.competition_score for a in analyses]),
        "investment_spread": spread([a.investment_potential_usd for a in analyses]),
        "tam_spread": spread([a.tam_usd for a in analyses]),
    }
