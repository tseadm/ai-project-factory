"""Идемпотентность гейта idea_approval при resume.

Регрессия с реального прогона: в каталоге гейтов оказались ДВА гейта
idea_approval одного проекта — один approved, второй pending. Причина:
если гейт из state не найден (файл удалён, сменился FACTORY_GATES_DIR),
ideation_node генерировал идеи заново и создавал новый гейт, а роутер
продолжал упираться в end.
"""

from __future__ import annotations

import os

import pytest

from factory.domain.gate import GateType


@pytest.fixture()
def env(tmp_path):
    os.environ["FACTORY_ENV"] = "test"
    os.environ["FACTORY_LLM_BACKEND"] = "mock"
    os.environ["FACTORY_AUTO_APPROVE_GATES"] = "true"
    os.environ["FACTORY_CHECKPOINT_DB_PATH"] = str(tmp_path / "ckpt.sqlite3")
    os.environ["FACTORY_WORKDIR_ROOT"] = str(tmp_path / "projects")
    os.environ["FACTORY_GATES_DIR"] = str(tmp_path / "gates")

    from factory.config import get_settings

    get_settings.cache_clear()
    yield tmp_path
    for k in ("FACTORY_ENV", "FACTORY_LLM_BACKEND", "FACTORY_AUTO_APPROVE_GATES",
              "FACTORY_CHECKPOINT_DB_PATH", "FACTORY_WORKDIR_ROOT", "FACTORY_GATES_DIR"):
        os.environ.pop(k, None)
    get_settings.cache_clear()


def _shortlist() -> list[dict]:
    return [{
        "idea_id": "i1",
        "title": "Test idea",
        "description": "desc",
        "target_market": "smb",
        "revenue_estimate_monthly_usd": {"low": 100.0, "mid": 500.0, "high": 1000.0},
    }]


def test_missing_gate_recreated_from_checkpoint_shortlist(env):
    """Гейт потерян, шорт-лист в state есть -> пересоздаём, идеи заново не генерим."""
    from factory.graph.builder import create_factory_graph

    g = create_factory_graph()
    try:
        deps = g.deps
        state = {
            "project_id": "p1",
            "thread_id": "p1",
            "idea_gate_id": "gate-lost-000000",
            "shortlisted": _shortlist(),
        }
        out = g.deps and __import__(
            "factory.graph.nodes", fromlist=["ideation_node"]
        ).ideation_node(state, deps)

        assert out.get("idea_gate_id"), "Гейт не пересоздан"
        assert out["idea_gate_id"] != "gate-lost-000000"
        assert "ideas" not in out, "Идеи не должны генерироваться заново"
        assert deps.gates.load(out["idea_gate_id"]) is not None
    finally:
        g.close()


def test_router_accepts_approved_gate_of_same_project(env):
    """Гейт из state потерян, но у проекта есть одобренный -> идём в design."""
    from factory.graph.builder import create_factory_graph

    g = create_factory_graph()
    try:
        approved = g.deps.gates.create(
            gate_type=GateType.IDEA_APPROVAL,
            project_id="p2",
            description="ok",
            context={"ideas": _shortlist()},
            unlocks=["approve_idea"],
        )
        g.deps.gates.decide(approved.gate_id, approved=True, decided_by="test")

        route = g._route_after_ideation({
            "project_id": "p2",
            "idea_gate_id": "gate-lost-111111",
        })
        assert route == "design"
    finally:
        g.close()


def test_router_stops_when_no_approved_gate(env):
    from factory.graph.builder import create_factory_graph

    g = create_factory_graph()
    try:
        route = g._route_after_ideation({
            "project_id": "p3",
            "idea_gate_id": "gate-lost-222222",
        })
        assert route == "end"
    finally:
        g.close()


def test_router_does_not_leak_across_projects(env):
    """Одобренный гейт ЧУЖОГО проекта не должен пропускать наш."""
    from factory.graph.builder import create_factory_graph

    g = create_factory_graph()
    try:
        other = g.deps.gates.create(
            gate_type=GateType.IDEA_APPROVAL,
            project_id="other",
            description="ok",
            context={"ideas": _shortlist()},
            unlocks=["approve_idea"],
        )
        g.deps.gates.decide(other.gate_id, approved=True, decided_by="test")

        route = g._route_after_ideation({
            "project_id": "mine",
            "idea_gate_id": "gate-lost-333333",
        })
        assert route == "end"
    finally:
        g.close()
