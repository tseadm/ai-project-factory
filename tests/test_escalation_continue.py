"""L30: одобренная эскалация верификации — это «продолжаем», а не «конец потока».

Живой прогон real-11: верификатор нашёл 20 блокирующих замечаний, авто-фикс
исчерпал раунды, поток создал гейт HUMAN_ESCALATION. В dev/demo гейт
авто-одобряется (HUMAN_ESCALATION не в HUMAN_ONLY_GATES), но `verification_node`
всё равно ставил `verification_gate_id`, `_route_after_verification` уводил поток
в `end` — решение «продолжаем» есть, а продолжения нет. Тесты фиксируют:
решение есть -> новый раунд авто-фикса с реальными задачами-фиксами;
решения нет (или раунды кончились) -> прежний стоп с гейтом.
"""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

import pytest

from factory.config import Settings
from factory.domain.gate import GateType
from factory.domain.task import Task, TaskGraph
from factory.domain.verification import Finding, VerificationReport
from factory.graph import nodes as nodes_mod
from factory.graph.builder import FactoryGraph
from factory.graph.nodes import GraphDeps, verification_node
from factory.services.permissions import GateRegistry


class _StubVerifier:
    """Верификатор-двойник: всегда возвращает провал с блокирующей находкой."""

    def __init__(self, *args, **kwargs):
        pass

    def verify(self, *args, **kwargs) -> VerificationReport:
        return VerificationReport(
            project_id="p1",
            verdict="failed",
            verifier_model="stub-verifier",
            findings=[
                Finding(
                    area="functional", severity="critical",
                    title="CI проекта красный (syntax)", file="app/x.py",
                ),
            ],
        )


def _task(task_id: str = "T1", spec: str = "test -f app.py") -> Task:
    return Task(
        task_id=task_id,
        title=f"Задача {task_id}",
        description="часть продукта",
        acceptance_criteria=["критерий выполнен"],
        test_spec=spec,
        estimated_minutes=30,
    )


def _graph(*tasks: Task) -> TaskGraph:
    return TaskGraph(
        architecture_summary="FastAPI + SQLite",
        tech_stack=["python"],
        tasks=list(tasks or (_task(),)),
    )


def _state(extra: dict | None = None) -> dict:
    state = {
        "project_id": "p1",
        "task_graph": _graph().model_dump(),
        "project_state": {},
        "verification_attempts": 0,
    }
    state.update(extra or {})
    return state


def _settings(tmp_path: Path, *, auto_approve: bool = False) -> Settings:
    settings = Settings(
        env="test",
        llm_backend="mock",
        auto_approve_gates=auto_approve,
        gates_dir=str(tmp_path / "gates"),
        workdir_root=str(tmp_path / "projects"),
        checkpoint_db_path=str(tmp_path / "ckpt.sqlite3"),
    )
    settings.ensure_dirs()
    return settings


def _deps(
    tmp_path: Path,
    *,
    auto_approve: bool = False,
    autofix_rounds: int = 1,
    escalation_rounds: int = 1,
) -> GraphDeps:
    settings = _settings(tmp_path, auto_approve=auto_approve)
    return GraphDeps(
        gates=GateRegistry(settings),
        llm=SimpleNamespace(settings=SimpleNamespace(provider_names=lambda: [])),
        router=None,
        reality=None,
        notion=None,
        notify=SimpleNamespace(notify_gate=lambda *a, **k: None),
        workdir_root=str(settings.workdir_root),
        verification_enabled=True,
        verifier_max_attempts=1,
        autofix_max_rounds=autofix_rounds,
        escalation_auto_rounds=escalation_rounds,
        verifier_agents=1,
        swarm_enabled=False,
        swarm_budget_calls=0,
    )


def _exhausted_state(extra: dict | None = None) -> dict:
    """Состояние real-11: раунды авто-фикса кончились, верификация красная."""
    return _state({"autofix_rounds": 1, "escalation_rounds": 0, **(extra or {})})


def test_auto_approved_escalation_grants_new_autofix_round(tmp_path, monkeypatch):
    monkeypatch.setattr(nodes_mod, "IndependentVerifier", _StubVerifier)
    deps = _deps(tmp_path, auto_approve=True)
    out = verification_node(_exhausted_state(), deps)

    assert "verification_gate_id" not in out  # поток не встал на end
    assert out["escalation_rounds"] == 1
    assert out["autofix_rounds"] == 0  # бюджет авто-фикса выдан заново
    assert out["verification_attempts"] == 0
    assert out["verification_passed"] is False
    assert out["verification_report"]["verdict"] == "escalated"
    # раунд настоящий: в графе появилась задача-фикс под блокирующую находку
    graph = nodes_mod.TaskGraph.model_validate(out["task_graph"])
    assert len(graph.tasks) == len(_graph().tasks) + 1
    assert out["project_state"]["tasks"]
    assert any("approved -> autofix round 1" in line for line in out["audit_log"])
    gates = deps.gates.list_gates()
    assert [g.gate_type for g in gates] == [GateType.HUMAN_ESCALATION]
    assert gates[0].is_approved()


def test_approved_escalation_round_is_routed_back_to_execution(tmp_path, monkeypatch):
    monkeypatch.setattr(nodes_mod, "IndependentVerifier", _StubVerifier)
    deps = _deps(tmp_path, auto_approve=True)
    out = verification_node(_exhausted_state(), deps)
    route = FactoryGraph._route_after_verification  # noqa: SLF001 — чистый роутер
    assert route(SimpleNamespace(), out) == "execution"


def test_escalation_auto_rounds_cap_does_not_spin_forever(tmp_path, monkeypatch):
    monkeypatch.setattr(nodes_mod, "IndependentVerifier", _StubVerifier)
    deps = _deps(tmp_path, auto_approve=True, escalation_rounds=1)
    out = verification_node(_exhausted_state({"escalation_rounds": 1}), deps)

    assert out["verification_gate_id"]  # раунд исчерпан — честный стоп с гейтом
    assert "escalation_rounds" not in out
    route = FactoryGraph._route_after_verification  # noqa: SLF001 — чистый роутер
    assert route(SimpleNamespace(), out) == "end"


def test_escalation_auto_rounds_zero_keeps_old_behaviour(tmp_path, monkeypatch):
    monkeypatch.setattr(nodes_mod, "IndependentVerifier", _StubVerifier)
    deps = _deps(tmp_path, auto_approve=True, escalation_rounds=0)
    out = verification_node(_exhausted_state(), deps)

    assert out["verification_gate_id"]
    assert out["verification_report"]["verdict"] == "escalated"


def test_pending_escalation_still_stops_the_flow(tmp_path, monkeypatch):
    """Без решения владельца поток обязан стоять — human-in-the-loop не обойти."""
    monkeypatch.setattr(nodes_mod, "IndependentVerifier", _StubVerifier)
    deps = _deps(tmp_path, auto_approve=False, escalation_rounds=3)
    out = verification_node(_exhausted_state(), deps)

    assert out["verification_gate_id"]
    assert "escalation_rounds" not in out
    gates = deps.gates.list_gates()
    assert gates and not gates[0].is_approved()


def test_resume_after_escalation_resets_escalation_rounds(tmp_path):
    """Явное решение владельца (resume) даёт новый бюджет эскалаций."""
    gates = GateRegistry(_settings(tmp_path))
    gate = gates.create(GateType.HUMAN_ESCALATION, "p1", "нужен человек")
    gate.approve(decided_by="owner")
    gates.save(gate)
    captured: dict = {}
    fake = SimpleNamespace(
        gates=gates,
        graph=SimpleNamespace(update_state=lambda cfg, reset: captured.update(reset)),
    )
    state = {"verification_gate_id": gate.gate_id, "escalation_rounds": 3}
    out = FactoryGraph._resume_after_escalation(  # noqa: SLF001 — точечная проверка
        fake, {"configurable": {"thread_id": "t"}}, state
    )
    assert captured["escalation_rounds"] == 0
    assert captured["verification_gate_id"] == ""
    assert out["escalation_rounds"] == 0


def test_resume_after_escalation_keeps_state_while_gate_is_pending(tmp_path):
    gates = GateRegistry(_settings(tmp_path))
    gate = gates.create(GateType.HUMAN_ESCALATION, "p1", "нужен человек")
    captured: dict = {}
    fake = SimpleNamespace(
        gates=gates,
        graph=SimpleNamespace(update_state=lambda cfg, reset: captured.update(reset)),
    )
    state = {"verification_gate_id": gate.gate_id, "escalation_rounds": 2}
    out = FactoryGraph._resume_after_escalation(  # noqa: SLF001 — точечная проверка
        fake, {"configurable": {"thread_id": "t"}}, state
    )
    assert captured == {}
    assert out["escalation_rounds"] == 2


@pytest.mark.parametrize("cap", [1, 2, 3])
def test_granted_round_number_matches_the_cap_budget(tmp_path, monkeypatch, cap):
    monkeypatch.setattr(nodes_mod, "IndependentVerifier", _StubVerifier)
    deps = _deps(tmp_path, auto_approve=True, escalation_rounds=cap)
    out = verification_node(_exhausted_state({"escalation_rounds": cap - 1}), deps)
    assert out["escalation_rounds"] == cap
    assert "verification_gate_id" not in out
