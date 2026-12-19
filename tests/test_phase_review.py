"""Сверка развития проекта со стадиями pre_seed → seed → A → B → C.

Проверяется, что фабрика после запуска не просто считает метрики, а отвечает:
на какой стадии проект, выполнен ли KPI стадии, можно ли переходить дальше —
и делает это детерминированно (без «оптимизма» LLM).
"""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from factory.domain.idea import PhasePlan
from factory.domain.phase_review import PhaseCheck, PhaseReview, check_phase, review_phases
from factory.domain.strategy import StrategyReport


def _phases(*items: tuple[str, str]) -> list[PhasePlan]:
    return [PhasePlan(phase=p, goal=f"цель {p}", kpi=k, must_do=["x"]) for p, k in items]


SEED_A = _phases(("seed", "$200 MRR"), ("a", "$10k MRR"))


class TestCheckPhase:
    def test_mrr_target_met(self):
        check = check_phase(PhasePlan(phase="seed", kpi="$200 MRR"), {"mrr": 250})
        assert check.metric == "mrr"
        assert check.target == 200
        assert check.kpi_met is True

    def test_mrr_target_not_met(self):
        check = check_phase(PhasePlan(phase="seed", kpi="$200 MRR"), {"mrr": 100})
        assert check.kpi_met is False
        assert "100" in check.evidence

    def test_k_prefix(self):
        check = check_phase(PhasePlan(phase="a", kpi="$10k MRR"), {"mrr": 12000})
        assert check.target == 10000
        assert check.kpi_met is True

    def test_percent_conversion(self):
        check = check_phase(PhasePlan(phase="seed", kpi="5% conversion"), {"conversion": 0.06})
        assert check.target == pytest.approx(0.05)
        assert check.kpi_met is True

    def test_user_metric_words(self):
        check = check_phase(PhasePlan(phase="a", kpi="1000 пользователей"), {"dau": 1200})
        assert check.metric == "dau"
        assert check.kpi_met is True

    def test_unmapped_kpi_is_not_success(self):
        check = check_phase(PhasePlan(phase="pre_seed", kpi="10 интервью"), {"mrr": 999})
        assert check.kpi_met is False
        assert "не сопоставлен" in check.evidence

    def test_missing_metric_is_not_success(self):
        check = check_phase(PhasePlan(phase="seed", kpi="$200 MRR"), {})
        assert check.kpi_met is False
        assert "не собрана" in check.evidence


class TestReviewPhases:
    def test_no_phases(self):
        review = review_phases([], {"mrr": 100})
        assert review.verdict == "no_phases"
        assert review.current_phase == ""

    def test_seed_done_ready_to_advance(self):
        review = review_phases(SEED_A, {"mrr": 250})
        assert review.current_phase == "seed"
        assert review.next_phase == "a"
        assert review.verdict == "ready_to_advance"

    def test_on_track_when_kpi_not_met(self):
        review = review_phases(SEED_A, {"mrr": 50})
        assert review.current_phase == "seed"
        assert review.next_phase == "a"
        assert review.verdict == "on_track"

    def test_behind_without_data(self):
        review = review_phases(SEED_A, {})
        assert review.verdict == "behind"
        assert "нет данных" in review.rationale

    def test_behind_on_negative_sentiment(self):
        review = review_phases(SEED_A, {"mrr": 50}, sentiment=-0.5)
        assert review.verdict == "behind"
        assert "sentiment" in review.rationale

    def test_completed_when_all_kpi_met(self):
        review = review_phases(SEED_A, {"mrr": 20000})
        assert review.verdict == "completed"
        assert review.next_phase == ""

    def test_stage_order_is_respected(self):
        phases = _phases(("c", "$1m MRR"), ("pre_seed", "10 интервью"), ("seed", "$200 MRR"))
        review = review_phases(phases, {"mrr": 300})
        assert [c.phase for c in review.checks] == ["pre_seed", "seed", "c"]
        # pre_seed не подтверждён — «перескочить» в seed нельзя
        assert review.current_phase == "pre_seed"
        assert review.verdict == "behind"

    def test_line_is_human_readable(self):
        line = review_phases(SEED_A, {"mrr": 250}).as_line()
        assert "seed" in line and "a" in line


class TestStrategyIntegration:
    def test_strategy_report_has_phase_review(self):
        report = StrategyReport(project_id="p")
        assert report.phase_review is None
        report.phase_review = review_phases(SEED_A, {"mrr": 250})
        assert report.to_gate_context()["phase_review"]["verdict"] == "ready_to_advance"

    def test_strategy_node_sets_phase_review(self, tmp_path):
        from factory.config import Settings
        from factory.graph.nodes import strategy_node
        from factory.llm import LLMClient
        from factory.services.metrics import MetricsAggregator

        settings = Settings(
            env="test",
            llm_backend="mock",
            gates_dir=str(tmp_path / "gates"),
            workdir_root=str(tmp_path / "projects"),
            checkpoint_db_path=str(tmp_path / "ckpt.sqlite3"),
        )
        settings.ensure_dirs()
        deps = SimpleNamespace(
            llm=LLMClient(settings),
            metrics=MetricsAggregator(str(tmp_path / "projects")),
            workdir_root=str(tmp_path / "projects"),
            strategy_enabled=True,
            swarm_enabled=False,
        )
        state = {
            "project_id": "phase",
            "pitch": {"phases": [p.model_dump() for p in SEED_A]},
            "market_analyses": [],
        }
        ret = strategy_node(state, deps)
        assert ret["phase_review"]["current_phase"] == "seed"
        assert ret["strategy"]["phase_review"]["verdict"] == ret["phase_review"]["verdict"]


class TestReportingIntegration:
    def test_reporting_report_mentions_stage(self, tmp_path):
        from factory.config import Settings
        from factory.graph.nodes import reporting_node
        from factory.llm import LLMClient
        from factory.services.metrics import MetricsAggregator
        from factory.services.notifier import Notifier
        from factory.services.permissions import GateRegistry

        settings = Settings(
            env="test",
            llm_backend="mock",
            gates_dir=str(tmp_path / "gates"),
            workdir_root=str(tmp_path / "projects"),
            checkpoint_db_path=str(tmp_path / "ckpt.sqlite3"),
        )
        settings.ensure_dirs()
        deps = SimpleNamespace(
            llm=LLMClient(settings),
            metrics=MetricsAggregator(str(tmp_path / "projects")),
            gates=GateRegistry(settings),
            notify=Notifier(),
            workdir_root=str(tmp_path / "projects"),
        )
        state = {"project_id": "report", "pitch": {"phases": [p.model_dump() for p in SEED_A]}}
        ret = reporting_node(state, deps)
        assert "Стадии развития" in ret["latest_report"]
        assert ret["phase_review"]["next_phase"] == "a"


def test_phase_check_defaults():
    check = PhaseCheck(phase="seed")
    assert check.kpi_met is False
    assert PhaseReview().verdict == "no_phases"
