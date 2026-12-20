"""Дедуп операционных гейтов и чистка устаревших ошибок (L20 + L21).

Инцидент real-10 (resume11): `data/real/gates` дорос до 93 файлов — reporting_node
создавал новый KILL_CONTINUE каждый цикл отчёта (7 штук на один проект), а в
state['errors'] висел «T3: CI проекта красный (pytest)…» рядом с 21/21 done и
вердиктом passed.
"""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

import pytest

from factory.config import Settings
from factory.domain.gate import GateStatus, GateType
from factory.domain.idea import Idea, RevenueEstimate
from factory.domain.task import Task, TaskGraph
from factory.domain.verification import VerificationReport
from factory.graph.nodes import (
    _prune_task_errors,
    growth_node,
    reporting_node,
)
from factory.services.permissions import GateRegistry

# --------------------------------------------------------------------------- helpers


def _settings(tmp_path: Path) -> Settings:
    settings = Settings(
        env="test",
        llm_backend="mock",
        gates_dir=str(tmp_path / "gates"),
        workdir_root=str(tmp_path / "projects"),
        checkpoint_db_path=str(tmp_path / "ckpt.sqlite3"),
        feedback_enabled=False,
    )
    settings.ensure_dirs()
    return settings


def _deps(settings: Settings):
    from factory.graph.nodes import GraphDeps
    from factory.llm import LLMClient
    from factory.services.metrics import MetricsAggregator

    return GraphDeps(
        gates=GateRegistry(settings),
        llm=LLMClient(settings),
        router=None,
        reality=None,
        notion=None,
        notify=SimpleNamespace(notify_gate=lambda *a, **k: None),
        workdir_root=str(settings.workdir_root),
        metrics=MetricsAggregator(settings.workdir_root),
    )


def _idea(features: list[str]) -> Idea:
    return Idea(
        title="VoiceOps API",
        description="Голосовые заявки в CRM",
        target_market="малый бизнес",
        revenue_estimate_monthly_usd=RevenueEstimate(low=100, mid=500, high=2000),
        effort_estimate_days=10,
        competition_score=0.3,
        confidence=0.7,
        core_features=features,
    )


def _graph(*tasks: Task) -> TaskGraph:
    return TaskGraph(
        architecture_summary="FastAPI + SQLite",
        tech_stack=["python"],
        tasks=list(tasks or (_task(),)),
    )


def _task(tid: str = "T1", title: str = "API") -> Task:
    return Task(
        task_id=tid,
        title=title,
        description="Принимает голосовые заявки и сохраняет их",
        acceptance_criteria=["POST /notes -> 201"],
        test_spec="test -f app.py",
        estimated_minutes=30,
    )


def _report(verdict: str = "passed") -> VerificationReport:
    return VerificationReport(project_id="p1", verdict=verdict)


def _reporting_state(*, errors: list[str] | None = None) -> dict:
    return {
        "project_id": "p1",
        "shortlisted": [_idea(["голосовые заявки"]).model_dump()],
        "task_graph": _graph(_task()).model_dump(),
        "project_state": {"tasks": {"T1": {"status": "done"}}},
        "verification_report": _report().model_dump(),
        "deploy_result": {"ok": True},
        "errors": list(errors or []),
    }


# --------------------------------------------------------------------------- L20


def test_reporting_node_reuses_pending_kill_continue_gate(tmp_path):
    """Два цикла отчёта подряд -> один файл гейта, а не два."""
    settings = _settings(tmp_path)
    deps = _deps(settings)

    first = reporting_node(_reporting_state(), deps)
    second = reporting_node(_reporting_state(), deps)

    assert first["kill_continue_gate_id"] == second["kill_continue_gate_id"]
    gates = deps.gates.list_gates(project_id="p1")
    assert [g.gate_type for g in gates] == [GateType.KILL_CONTINUE]
    assert len(list((tmp_path / "gates").glob("*.json"))) == 1
    assert gates[0].status == GateStatus.PENDING


def test_reporting_node_reopens_decided_kill_continue_gate(tmp_path):
    """Решение владельца сохранено в history, но новый отчёт снова ждёт решения."""
    settings = _settings(tmp_path)
    deps = _deps(settings)

    first = reporting_node(_reporting_state(), deps)
    gate_id = first["kill_continue_gate_id"]
    deps.gates.decide(gate_id, approved=True, comment="продолжаем")

    second = reporting_node(_reporting_state(), deps)
    gate = deps.gates.load(gate_id)

    assert second["kill_continue_gate_id"] == gate_id
    assert gate is not None
    assert gate.status == GateStatus.PENDING
    assert gate.escalations == 1
    assert [d.decision for d in gate.history] == ["approved"]
    assert len(list((tmp_path / "gates").glob("*.json"))) == 1


def test_growth_node_kill_continue_gates_stay_separate_by_type(tmp_path):
    """Гейт публикации не подменяется гейтом continue/kill (дедуп по типу)."""
    settings = _settings(tmp_path)
    deps = _deps(settings)

    reporting_node(_reporting_state(), deps)
    state = {
        "project_id": "p1",
        "ideas": [_idea(["голосовые заявки"]).model_dump()],
    }
    out = growth_node(state, deps)
    publish_gate = deps.gates.load(out["publish_gate_id"])

    assert publish_gate is not None
    assert publish_gate.gate_type == GateType.PUBLIC_COMMUNICATION
    types = sorted(g.gate_type.value for g in deps.gates.list_gates(project_id="p1"))
    assert types == ["kill_continue", "public_comm"]


def test_growth_node_reuses_pending_publish_gate(tmp_path):
    """Повторный growth без publish_gate_id в state не плодит второй гейт."""
    settings = _settings(tmp_path)
    deps = _deps(settings)
    state = {
        "project_id": "p1",
        "ideas": [_idea(["голосовые заявки"]).model_dump()],
    }

    first = growth_node(state, deps)
    second = growth_node(state, deps)

    assert first["publish_gate_id"] == second["publish_gate_id"]
    publish = [
        g for g in deps.gates.list_gates(project_id="p1")
        if g.gate_type == GateType.PUBLIC_COMMUNICATION
    ]
    assert len(publish) == 1


# --------------------------------------------------------------------------- L21


@pytest.mark.parametrize(
    ("errors", "done_ids", "expected"),
    [
        (
            ["T3: CI проекта красный (pytest): FAILED tests/test_db_init.py"],
            {"T3"},
            [],
        ),
        (
            ["T3: CI проекта красный", "T9: llm: timeout"],
            {"T3"},
            ["T9: llm: timeout"],
        ),
        (
            ["Нет идей от скаутов", "pitch: LLM недоступен"],
            {"T3"},
            ["Нет идей от скаутов", "pitch: LLM недоступен"],
        ),
        (None, {"T3"}, []),
        (["T3: старая ошибка", "T3: ещё одна"], {"T3", "T1"}, []),
    ],
)
def test_prune_task_errors_drops_only_closed_tasks(errors, done_ids, expected):
    assert _prune_task_errors(errors, done_ids) == expected


def test_reporting_node_prunes_stale_task_errors(tmp_path):
    """Отчёт не печатает провал задачи, которая уже done (real-10 resume11)."""
    settings = _settings(tmp_path)
    deps = _deps(settings)
    state = _reporting_state(
        errors=["T1: CI проекта красный (pytest): FAILED tests/test_db_init.py"],
    )

    out = reporting_node(state, deps)

    assert out["errors"] == []


def test_reporting_node_keeps_errors_of_unfinished_tasks(tmp_path):
    """Ошибка по-настоящему незакрытой задачи остаётся видимой владельцу."""
    settings = _settings(tmp_path)
    deps = _deps(settings)
    state = _reporting_state(errors=["T7: llm: timeout"])
    state["project_state"] = {"tasks": {"T1": {"status": "done"}, "T7": {"status": "failed"}}}

    out = reporting_node(state, deps)

    assert out["errors"] == ["T7: llm: timeout"]
