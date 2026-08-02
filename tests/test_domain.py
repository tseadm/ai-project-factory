"""Тесты доменных моделей: Idea, TaskGraph, ProjectState."""

from __future__ import annotations

import pytest
from pydantic import ValidationError

from factory.domain.idea import Idea
from factory.domain.state import ProjectState, TaskRunState
from factory.domain.task import Task, TaskGraph


def _idea(**kw) -> Idea:
    base = dict(
        title="Тестовая идея",
        description="Описание продукта длиной до 500 символов." * 3,
        target_market="Рынок",
        revenue_estimate_monthly_usd={"low": 100, "mid": 500, "high": 2000},
        effort_estimate_days=10,
        competition_score=0.5,
        confidence=0.8,
    )
    base.update(kw)
    return Idea(**base)


class TestIdea:
    def test_rank_score_formula(self):
        idea = _idea(revenue_estimate_monthly_usd={"low": 100, "mid": 1000, "high": 5000},
                     effort_estimate_days=10, competition_score=0.5)
        # score = 1000 / (10 * 1.5) = 66.667
        assert idea.rank_score() == pytest.approx(66.6667, abs=1e-3)

    def test_mid_le_high_enforced(self):
        with pytest.raises(ValidationError):
            _idea(revenue_estimate_monthly_usd={"low": 100, "mid": 2000, "high": 500})

    def test_description_max_500(self):
        with pytest.raises(ValidationError):
            _idea(description="x" * 501)

    def test_requires_legal_review_flag(self):
        idea = _idea(title="Финансовое приложение для банков")
        assert idea.requires_legal_review is False  # флаг ставит RealityFilter, не модель
        # проверим, что модель хранит флаг
        idea.requires_legal_review = True
        assert idea.is_regulated()


class TestTaskGraph:
    def _graph(self) -> TaskGraph:
        return TaskGraph(
            project_id="p1",
            architecture_summary="Лендинг",
            tech_stack=["html"],
            tasks=[
                Task(task_id="T1", title="База", description="d", acceptance_criteria=["a"],
                     test_spec="test -f index.html", estimated_minutes=30, assigned_tier="free"),
                Task(task_id="T2", title="Форма", description="d", depends_on=["T1"],
                     acceptance_criteria=["a"], test_spec="grep form", estimated_minutes=30,
                     assigned_tier="free"),
            ],
        )

    def test_valid_dag(self):
        g = self._graph()
        assert g.validate_dependencies() == []

    def test_cycle_detected(self):
        g = self._graph()
        g.tasks[1].depends_on = ["T1"]
        g.tasks[0].depends_on = ["T2"]
        errors = g.validate_dependencies()
        assert any("цикл" in e for e in errors)

    def test_missing_dependency(self):
        g = self._graph()
        g.tasks[1].depends_on = ["T99"]
        errors = g.validate_dependencies()
        assert any("не существует" in e for e in errors)

    def test_ready_tasks_only_when_deps_done(self):
        g = self._graph()
        ready = g.ready_tasks(done_ids=set())
        assert [t.task_id for t in ready] == ["T1"]
        ready = g.ready_tasks(done_ids={"T1"})
        assert [t.task_id for t in ready] == ["T2"]

    def test_task_estimate_bounds(self):
        with pytest.raises(ValidationError):
            Task(task_id="T1", title="t", description="d", acceptance_criteria=["a"],
                 test_spec="x", estimated_minutes=5)  # < 15


class TestProjectState:
    def test_progress_pct(self):
        state = ProjectState(
            project_id="p1",
            tasks={
                "T1": TaskRunState(status="done"),
                "T2": TaskRunState(status="failed"),
                "T3": TaskRunState(status="pending"),
            },
        )
        state.compute_progress()
        assert state.overall_progress_pct == pytest.approx(33.3, abs=0.1)

    def test_roundtrip_json(self, tmp_path):
        state = ProjectState(
            project_id="p1",
            tasks={"T1": TaskRunState(status="done", test_result="pass", commit="abc123")},
        )
        state.compute_progress()
        path = tmp_path / "state.json"
        state.save(path)
        loaded = ProjectState.load(path)
        assert loaded.project_id == "p1"
        assert loaded.tasks["T1"].commit == "abc123"
