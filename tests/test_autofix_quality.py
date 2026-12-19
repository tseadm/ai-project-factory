"""Авто-фикс провала верификации и оценка качества результата.

Два дефекта, которые эти тесты фиксируют:
  * провал независимой верификации сразу поднимал HUMAN_ESCALATION, хотя
    находки конкретны и чинимы — поток останавливался, владелец получал
    «нужен человек» вместо задач для исполнителя (services.autofix);
  * отчёт фабрики рассказывал про DAU/MRR и молчал о том, качественный ли
    получился продукт (services.quality_score, reporting_node).
"""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

from factory.config import Settings
from factory.domain.idea import Idea, RevenueEstimate
from factory.domain.task import Task, TaskGraph
from factory.domain.verification import Finding, VerificationReport
from factory.graph import nodes as nodes_mod
from factory.graph.builder import FactoryGraph
from factory.graph.nodes import GraphDeps, reporting_node, verification_node
from factory.services.autofix import MAX_FIX_TASKS, fix_tasks_from_report, spec_for_finding
from factory.services.permissions import GateRegistry
from factory.services.quality_score import compute_quality_score
from factory.services.test_spec import is_executable_spec

# ------------------------------------------------------------------ авто-фикс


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


def _report(*findings: Finding, verdict: str = "failed") -> VerificationReport:
    return VerificationReport(project_id="p1", verdict=verdict, findings=list(findings))


def test_no_blocking_findings_means_no_fix_tasks():
    report = _report(Finding(area="functional", severity="warning", title="мелочь"))
    assert fix_tasks_from_report(_graph(), report) == []


def test_blocking_finding_becomes_task_with_executable_spec():
    report = _report(
        Finding(
            area="functional", severity="critical",
            title="CI проекта красный (syntax)", detail="app/x.py:1: expected ':'",
            file="app/x.py",
        ),
    )
    tasks = fix_tasks_from_report(_graph(_task("T1"), _task("T2", "test -f b.py")), report)
    assert len(tasks) == 1
    fix = tasks[0]
    assert fix.task_id == "T3"  # нумерация продолжает план, а не ломает его
    assert fix.depends_on == []
    assert is_executable_spec(fix.test_spec), fix.test_spec
    assert "app/x.py" in fix.test_spec
    assert any("CI проекта красный" in c for c in fix.acceptance_criteria)
    assert "app/x.py" in fix.description


def test_max_fix_tasks_caps_one_round():
    findings = [
        Finding(severity="error", title=f"поломка {i}", file=f"f{i}.py") for i in range(5)
    ]
    assert len(fix_tasks_from_report(_graph(), _report(*findings))) == MAX_FIX_TASKS


def test_duplicate_findings_make_one_task():
    same = Finding(severity="error", title="CI проекта красный", file="app/x.py")
    assert len(fix_tasks_from_report(_graph(), _report(same, same, same))) == 1


def test_file_with_shell_metacharacters_gives_neutral_spec():
    finding = Finding(severity="error", title="поломка", file="app/x.py; rm -rf /")
    assert spec_for_finding(finding) == "test -d ."


def test_path_traversal_is_stripped_from_spec():
    finding = Finding(severity="error", title="поломка", file="../../etc/passwd")
    assert ".." not in spec_for_finding(finding)


# ------------------------------------------------------- узел верификации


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


def _deps(tmp_path: Path, *, autofix_rounds: int = 1) -> GraphDeps:
    settings = Settings(
        env="test",
        llm_backend="mock",
        gates_dir=str(tmp_path / "gates"),
        workdir_root=str(tmp_path / "projects"),
        checkpoint_db_path=str(tmp_path / "ckpt.sqlite3"),
    )
    settings.ensure_dirs()
    gates = GateRegistry(settings)
    return GraphDeps(
        gates=gates,
        llm=SimpleNamespace(settings=SimpleNamespace(provider_names=lambda: [])),
        router=None,
        reality=None,
        notion=None,
        notify=SimpleNamespace(notify_gate=lambda *a, **k: None),
        workdir_root=str(settings.workdir_root),
        verification_enabled=True,
        verifier_max_attempts=1,
        autofix_max_rounds=autofix_rounds,
        verifier_agents=1,
        swarm_enabled=False,
        swarm_budget_calls=0,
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


def test_verification_failure_creates_fix_tasks_not_escalation(tmp_path, monkeypatch):
    monkeypatch.setattr(nodes_mod, "IndependentVerifier", _StubVerifier)
    deps = _deps(tmp_path)
    out = verification_node(_state(), deps)

    assert "verification_gate_id" not in out  # человека пока не зовём
    graph = TaskGraph.model_validate(out["task_graph"])
    assert [t.task_id for t in graph.tasks] == ["T1", "T2"]
    assert out["autofix_rounds"] == 1
    assert out["verification_attempts"] == 0  # свежий бюджет попыток на раунд фикса
    assert out["project_state"]["tasks"]["T2"]["status"] == "pending"
    assert deps.gates.list_gates() == []


def test_escalation_only_after_autofix_rounds_exhausted(tmp_path, monkeypatch):
    monkeypatch.setattr(nodes_mod, "IndependentVerifier", _StubVerifier)
    deps = _deps(tmp_path, autofix_rounds=1)
    out = verification_node(_state({"autofix_rounds": 1}), deps)

    assert out.get("verification_gate_id")
    assert out["verification_report"]["verdict"] == "escalated"
    gates = deps.gates.list_gates()
    assert [g.gate_type.value for g in gates] == ["human_escalation"]


def test_router_returns_to_execution_while_gate_is_absent():
    route = FactoryGraph._route_after_verification  # noqa: SLF001 — чистый роутер
    assert route(SimpleNamespace(), {"verification_passed": False}) == "execution"
    assert route(SimpleNamespace(), {"verification_passed": True}) == "ops"
    assert route(
        SimpleNamespace(), {"verification_passed": False, "verification_gate_id": "g1"}
    ) == "end"


# ---------------------------------------------------------- оценка качества


def _idea(features: list[str]) -> Idea:
    return Idea(
        title="VoiceOps",
        description="Голосовые заметки в план задач",
        target_market="Малый бизнес",
        revenue_estimate_monthly_usd=RevenueEstimate(low=100, mid=500, high=2000),
        effort_estimate_days=10,
        competition_score=0.3,
        confidence=0.7,
        core_features=features,
    )


def _covered_graph() -> TaskGraph:
    return _graph(
        _task("T1", "test -f app.py"),
    )


def _covered_idea() -> Idea:
    return _idea(["Голосовые заметки"])


def _covered_task() -> Task:
    return Task(
        task_id="T1",
        title="API голосовых заметок",
        description="Принимает голосовые заметки и сохраняет их",
        acceptance_criteria=["POST /notes -> 201"],
        test_spec="test -f app.py",
        estimated_minutes=30,
    )


def test_complete_green_result_scores_100():
    score = compute_quality_score(
        idea=_covered_idea(),
        graph=_graph(_covered_task()),
        task_runs={"T1": {"status": "done"}},
        report=_report(verdict="passed"),
        deploy_ok=True,
    )
    assert score.total == 100.0
    assert score.grade == "A"
    assert score.penalties == []


def test_unfinished_task_lowers_the_score():
    score = compute_quality_score(
        idea=_covered_idea(),
        graph=_graph(_covered_task()),
        task_runs={"T1": {"status": "pending"}},
        report=_report(verdict="passed"),
    )
    assert score.components["tasks_done"] == 0.0
    assert score.total < 100.0


def test_blocking_findings_are_penalised():
    report = VerificationReport(
        project_id="p1", verdict="failed",
        findings=[
            Finding(severity="critical", title="CI красный"),
            Finding(severity="error", title="контракт не реализован"),
        ],
    )
    score = compute_quality_score(
        idea=_covered_idea(),
        graph=_graph(_covered_task()),
        task_runs={"T1": {"status": "done"}},
        report=report,
        deploy_ok=True,
    )
    assert score.components["verification"] == 0.0
    assert any("блокирующих находок 2" in p for p in score.penalties)


def test_deploy_failure_and_escalation_subtract():
    kwargs = {
        "idea": _covered_idea(),
        "graph": _graph(_covered_task()),
        "task_runs": {"T1": {"status": "done"}},
        "report": _report(verdict="passed"),
    }
    clean = compute_quality_score(**kwargs)
    dirty = compute_quality_score(**kwargs, deploy_ok=False, escalated=True)
    assert dirty.total == clean.total - 20.0
    assert any("деплой" in p for p in dirty.penalties)
    assert any("эскалация" in p for p in dirty.penalties)


def test_contract_gaps_are_a_note_not_a_phantom_penalty():
    """real-10: «разрывов контрактов (-4)» печаталось в штрафах, но не вычиталось.

    Разрыв уже уменьшает компонент `contracts` (вес 0.15), поэтому объявлять
    его отдельным штрафом нельзя: отчёт врал про арифметику.
    """
    owner = Task(
        task_id="T1",
        title="Схема БД",
        description="часть продукта",
        acceptance_criteria=["готово"],
        test_spec="test -f app/db.py",
        estimated_minutes=30,
    )
    consumer = owner.model_copy(update={"task_id": "T2", "title": "API"})
    score = compute_quality_score(
        idea=_covered_idea(),
        graph=_graph(owner, consumer),
        task_runs={"T1": {"status": "done"}, "T2": {"status": "done"}},
        report=_report(verdict="passed"),
    )
    assert score.components["contracts"] == 0.5
    assert not any("разрывов контрактов" in p for p in score.penalties)
    assert any("разрывов контрактов 1" in n for n in score.notes)


def test_uncovered_idea_feature_is_named_in_notes():
    score = compute_quality_score(
        idea=_idea(["Голосовые заметки", "Напоминания по расписанию"]),
        graph=_graph(_covered_task()),
        task_runs={"T1": {"status": "done"}},
        report=_report(verdict="passed"),
    )
    assert score.components["coverage"] == 0.5
    assert any("Напоминания по расписанию" in n for n in score.notes)


def test_no_data_scores_without_raising():
    score = compute_quality_score()
    assert 0.0 <= score.total <= 100.0
    assert score.grade in {"A", "B", "C", "D"}
    assert "задачи" in score.as_line()


def test_broken_state_dicts_do_not_raise():
    score = compute_quality_score(idea={"nope": 1}, graph="??", task_runs=None, report=[])
    assert score.grade in {"A", "B", "C", "D"}


def test_reporting_node_puts_quality_score_in_state(tmp_path):
    settings = Settings(
        env="test",
        llm_backend="mock",
        gates_dir=str(tmp_path / "gates"),
        workdir_root=str(tmp_path / "projects"),
        checkpoint_db_path=str(tmp_path / "ckpt.sqlite3"),
        feedback_enabled=False,
    )
    settings.ensure_dirs()
    from factory.llm import LLMClient
    from factory.services.metrics import MetricsAggregator

    llm = LLMClient(settings)
    deps = GraphDeps(
        gates=GateRegistry(settings),
        llm=llm,
        router=None,
        reality=None,
        notion=None,
        notify=SimpleNamespace(notify_gate=lambda *a, **k: None),
        workdir_root=str(settings.workdir_root),
        metrics=MetricsAggregator(settings.workdir_root),
    )
    state = {
        "project_id": "p1",
        "shortlisted": [_covered_idea().model_dump()],
        "task_graph": _graph(_covered_task()).model_dump(),
        "project_state": {"tasks": {"T1": {"status": "done"}}},
        "verification_report": _report(verdict="passed").model_dump(),
        "deploy_result": {"ok": True},
    }
    out = reporting_node(state, deps)

    assert out["quality_score"]["total"] >= 85.0
    assert out["quality_score"]["grade"] == "A"
    assert "Качество результата" in out["latest_report"]
