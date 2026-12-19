"""Strategy Agent (Фаза 6C): KPI, A/B-эксперименты и решения на цифрах.

Модель предлагает KPI/эксперименты/решения, но:
- `metrics_snapshot` и `market_score` берутся из реальных источников;
- `next_action` (scale/iterate/pivot/stop) пересчитывается детерминированно
  по прогрессу KPI, lift экспериментов и sentiment обратной связи.
"""

from __future__ import annotations

import logging
from datetime import UTC, datetime

from factory.agents.base import Agent
from factory.domain.strategy import KPI, Experiment, StrategyReport
from factory.llm import LLMClient

logger = logging.getLogger("factory.agents.strategy")


class StrategyAgent(Agent):
    name = "strategy_agent"

    def __init__(self, llm: LLMClient, provider: str | None = None):
        super().__init__(llm)
        self.provider = provider

    def build(
        self,
        project_id: str,
        metrics: dict,
        feedback_report: dict | None = None,
        market_score: float = 0.0,
        previous: StrategyReport | None = None,
        cycle: int = 1,
    ) -> StrategyReport:
        sentiment = float((feedback_report or {}).get("sentiment_avg") or 0.0)
        prompt = (
            "Ты — стратег продукта. На основе РЕАЛЬНЫХ метрик и обратной связи "
            "предложи KPI, A/B-эксперименты и решения. Верни строго JSON "
            "по схеме StrategyReport.\n"
            f"Проект: {project_id}, цикл: {cycle}\n"
            f"Метрики: {metrics}\n"
            f"Sentiment обратной связи: {sentiment}\n"
            f"Отчёт по фидбеку: {feedback_report or 'нет данных'}\n"
            "Заполни: north_star_metric, kpis (name, baseline, target, current, "
            "direction up|down), experiments (hypothesis, metric, variant_a, "
            "variant_b, status, winner, lift_pct, sample_size), decisions "
            "(decision, rationale, based_on), rationale. Не выдумывай чисел, "
            "которых нет в метриках: если данных нет — ставь 0 и цель."
        )
        report = self.llm.complete_json(prompt, schema=StrategyReport, provider=self.provider)

        # Детерминированные поля — из источников, не из ответа модели.
        report.project_id = project_id
        report.cycle = cycle
        report.metrics_snapshot = dict(metrics)
        report.market_score = round(max(0.0, min(1.0, market_score)), 4)
        if feedback_report:
            report.feedback_summary = str(feedback_report.get("summary") or "")[:800]
        report.next_action = report.compute_next_action(sentiment)
        now = datetime.now(UTC).isoformat()
        report.period_start = previous.updated_at if previous else ""
        report.period_end = now
        report.updated_at = now

        # Пустые KPI/эксперименты — валидный, но бесполезный снимок; добиваем базой.
        if not report.kpis:
            report.kpis = [
                KPI(name="dau", baseline=0, target=100,
                    current=float(metrics.get("dau") or 0)),
            ]
        if not report.experiments and report.next_action == "iterate":
            report.experiments = [Experiment(
                hypothesis="изменение из фидбека улучшит конверсию",
                metric="conversion",
                status="proposed",
            )]
        self.log(
            "стратегия: cycle=%d action=%s kpi_avg=%.2f lift=%.1f",
            report.cycle, report.next_action, report.kpi_progress_avg(),
            report.best_experiment_lift(),
        )
        return report
