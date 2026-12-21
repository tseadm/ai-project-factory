"""L38: гейт эскалации принадлежит потоку, а resume при pending-гейте — no-op.

Живой прогон real-11: поток вёл продукт «BarberFlow AI», поэтому
`task_graph.project_id` = slug идеи (`barberflow-ai`), а `project_id` потока —
`real-11`. Эскалация верификации создавалась на slug, и в
`factory gate list -p real-11` её не было видно: владелец не понимал, что поток
стоит и чего он ждёт. Второе следствие: `factory resume` при нерешённом гейте
молча прогонял раунд верификации (191 с, +$0.03) и возвращал тот же
`escalated` — платный no-op.
"""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

from factory.config import Settings
from factory.domain.gate import GateType
from factory.domain.state import ProjectState
from factory.domain.task import Task, TaskGraph
from factory.domain.verification import Finding, VerificationReport
from factory.graph import nodes as nodes_mod
from factory.graph.builder import FactoryGraph
from factory.graph.nodes import GraphDeps, qa_node, verification_node
from factory.services.permissions import GateRegistry

IDEA_SLUG = "barberflow-ai"
STREAM_ID = "real-11"


class _StubVerifier:
    """Верификатор-двойник: всегда провал с блокирующей находкой."""

    def __init__(self, *args, **kwargs):
        pass

    def verify(self, *args, **kwargs) -> VerificationReport:
        return VerificationReport(
            project_id=IDEA_SLUG,
            verdict="failed",
            verifier_model="stub-verifier",
            findings=[
                Finding(
                    area="functional", severity="critical",
                    title="CI проекта красный (syntax)", file="app/x.py",
                ),
            ],
        )


class _StubQA:
    """QA-двойник: сразу сдаётся и зовёт владельца."""

    def __init__(self, *args, **kwargs):
        pass

    def diagnose_and_fix(self, *args, **kwargs):
        return SimpleNamespace(
            passed=False,
            escalated_to_owner=True,
            escalation_reason="QA не починил T1",
            candidates=[],
            winner="",
            log="",
        )


def _task() -> Task:
    return Task(
        task_id="T1",
        title="Аналитика записей",
        description="d",
        acceptance_criteria=["готово"],
        test_spec="test -d .",
        estimated_minutes=30,
    )


def _graph(project_id: str = IDEA_SLUG) -> TaskGraph:
    return TaskGraph(
        project_id=project_id,
        architecture_summary="FastAPI + SQLite",
        tech_stack=["python"],
        tasks=[_task()],
    )


def _settings(tmp_path: Path) -> Settings:
    settings = Settings(
        env="test",
        llm_backend="mock",
        auto_approve_gates=False,
        gates_dir=str(tmp_path / "gates"),
        workdir_root=str(tmp_path / "projects"),
        checkpoint_db_path=str(tmp_path / "ckpt.sqlite3"),
    )
    settings.ensure_dirs()
    return settings


def _deps(tmp_path: Path) -> GraphDeps:
    settings = _settings(tmp_path)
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
        autofix_max_rounds=0,
        verifier_agents=1,
        swarm_enabled=False,
        swarm_budget_calls=0,
    )


def test_verification_escalation_gate_belongs_to_stream(tmp_path, monkeypatch):
    """Гейт эскалации — на поток (`real-11`), а не на slug идеи."""
    monkeypatch.setattr(nodes_mod, "IndependentVerifier", _StubVerifier)
    deps = _deps(tmp_path)
    state = {
        "project_id": STREAM_ID,
        "task_graph": _graph().model_dump(),
        "project_state": {},
        "verification_attempts": 0,
        "autofix_rounds": 0,
    }

    out = verification_node(state, deps)

    gate_id = out["verification_gate_id"]
    gate = deps.gates.load(gate_id)
    assert gate is not None and gate.gate_type == GateType.HUMAN_ESCALATION
    assert gate.project_id == STREAM_ID, "эскалация должна быть видна в gate list потока"
    assert deps.gates.list_gates(project_id=STREAM_ID), "владелец ищет гейты по своему id"
    assert deps.gates.list_gates(project_id=IDEA_SLUG) == [], "в чужом проекте гейта нет"


def test_qa_escalation_gate_belongs_to_stream(tmp_path, monkeypatch):
    """QA-эскалация — тоже на поток, а не на slug идеи."""
    monkeypatch.setattr(nodes_mod, "QACouncil", _StubQA)
    deps = _deps(tmp_path)
    (Path(deps.workdir_root) / STREAM_ID).mkdir(parents=True, exist_ok=True)
    ps = ProjectState(project_id=STREAM_ID, tasks={"T1": {"status": "failed"}})
    state = {
        "project_id": STREAM_ID,
        "task_graph": _graph().model_dump(),
        "project_state": ps.model_dump(),
    }

    qa_node(state, deps)

    gates = deps.gates.list_gates(project_id=STREAM_ID)
    assert [g.gate_type for g in gates] == [GateType.HUMAN_ESCALATION]
    assert deps.gates.list_gates(project_id=IDEA_SLUG) == []


def _graph_with_state(tmp_path: Path) -> tuple[FactoryGraph, dict]:
    g = FactoryGraph(_settings(tmp_path))
    gate = g.gates.create_or_reopen(
        GateType.HUMAN_ESCALATION, STREAM_ID, "верификация не пройдена",
        unlocks=["manual_fix"],
    )
    config = {"configurable": {"thread_id": STREAM_ID}}
    g.graph.update_state(config, {
        "project_id": STREAM_ID,
        "phase": "verification",
        "verification_passed": False,
        "verification_gate_id": gate.gate_id,
        "verification_attempts": 2,
        "autofix_rounds": 2,
    })
    return g, {"config": config, "gate": gate}


def test_resume_is_noop_while_escalation_gate_is_pending(tmp_path):
    """Пока владелец не решил, resume не жжёт раунд верификации."""
    g, env = _graph_with_state(tmp_path)
    config = env["config"]
    steps_before = [s for s in g.graph.get_state_history(config)]

    out = g.run(STREAM_ID)

    steps_after = list(g.graph.get_state_history(config))
    assert len(steps_after) == len(steps_before), "граф не должен был выполняться"
    assert out["verification_gate_id"] == env["gate"].gate_id
    assert out["verification_attempts"] == 2, "попытка верификации не тратится"

    assert g._pending_escalation(out) == env["gate"].gate_id  # noqa: SLF001


def test_approved_escalation_gate_is_not_treated_as_blocking(tmp_path):
    """Одобренный гейт не блокирует resume — решение владельца работает (L30)."""
    g, env = _graph_with_state(tmp_path)
    g.gates.decide(env["gate"].gate_id, approved=True, decided_by="owner")

    st = g.get_state(STREAM_ID)

    assert g._pending_escalation(st) == ""  # noqa: SLF001
