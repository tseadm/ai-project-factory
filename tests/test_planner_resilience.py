"""Устойчивость планировщика: лучший черновик не затирается худшим раундом.

Инцидент real-10: раунд 1 дал годный продуктовый план (API задач, распознавание
речи, напоминания, CRM, API-ключи, дашборд — 4 из 5 функций идеи закрыты), а
раунды 2-3, куда архитектор уходил «править по критике», переписали план с нуля
и потеряли ВСЕ функции идеи. Совет вернул эскалацию, хотя годный черновик уже
был написан. Здесь фиксируем два свойства:

  * худший раунд не затирает лучший (план возвращается по лучшему черновику);
  * успешный план сбрасывает `plan_escalated`, иначе resume после эскалации
    навсегда упирается в `end`.
"""

from __future__ import annotations

import os
from types import SimpleNamespace

import pytest

from factory.agents.planner import PlanningCouncil
from factory.domain.idea import Idea, RevenueEstimate
from factory.domain.task import Task, TaskGraph
from factory.services.plan_contracts import contract_feedback, repair_dependencies

FEATURE_VOICE = "Запись задачи голосом с распознаванием"
FEATURE_REMIND = "Напоминания и уведомления в Telegram"


def _idea(features: list[str]) -> Idea:
    return Idea(
        title="VoiceOps API",
        description="Голосовые команды превращаются в задачи, напоминания и записи CRM",
        target_market="Малый бизнес",
        revenue_estimate_monthly_usd=RevenueEstimate(low=100, mid=500, high=2000),
        effort_estimate_days=10,
        competition_score=0.3,
        confidence=0.7,
        core_features=features,
    )


def _graph(tag: str, tasks: list[tuple[str, str, list[str], str]]) -> TaskGraph:
    """tasks: (title, description, criteria, test_spec) — tag в конец title."""
    return TaskGraph(
        architecture_summary="FastAPI + SQLite",
        tech_stack=["python"],
        tasks=[
            Task(
                task_id=f"T{i}",
                title=f"{title} [{tag}]",
                description=description,
                acceptance_criteria=criteria,
                test_spec=spec,
                estimated_minutes=30,
            )
            for i, (title, description, criteria, spec) in enumerate(tasks, start=1)
        ],
    )


def _good_plan() -> TaskGraph:
    """Покрывает обе функции идеи, но с прозаичным test_spec — критик не молчит.

    L48: идея «VoiceOps API» — приложение, поэтому годный план обязан нести не
    только продуктовые задачи, но и структуру приложения: точку входа, манифест
    зависимостей и тест поведения (иначе совет обязан эскалировать).
    """
    return _graph(
        "GOOD",
        [
            (
                "Приём голосовой команды",
                "Запись задачи голосом с распознаванием речи и разбором сущностей",
                ["POST /api/voice/command -> 201"],
                "Проверить, что файл app/voice.py создан",
            ),
            (
                "Напоминания в Telegram",
                "Напоминания и уведомления в Telegram по расписанию",
                ["POST /api/reminders -> 201"],
                "Проверить, что роут напоминаний подключён",
            ),
            (
                "Каркас приложения",
                "Точка входа app/main.py: app = FastAPI(), init_db(), подключение роутеров",
                ["GET /health -> 200"],
                "test -f app/main.py",
            ),
            (
                "Манифест зависимостей",
                "requirements.txt с точными версиями fastapi, uvicorn, sqlalchemy",
                ["requirements.txt существует"],
                "test -f requirements.txt",
            ),
            (
                "Тесты поведения",
                "tests/test_voice.py: POST /api/voice/command -> 201 и напоминания в Telegram",
                ["pytest зелёный"],
                "python3 -m pytest -q tests/test_voice.py",
            ),
        ],
    )


def _gutted_plan() -> TaskGraph:
    """«Улучшенный» план: каркас фабрики вместо продукта (инцидент real-10)."""
    return _graph(
        "GUTTED",
        [
            (
                "Каркас оркестратора",
                "Модели TaskGraph и Scheduler для внутренних нужд конвейера",
                ["TaskGraph импортируется"],
                "test -f app/core.py",
            ),
        ],
    )


class _SeqLLM:
    """LLM-двойник: отдаёт черновики по очереди (последний — на все вызовы)."""

    def __init__(self, drafts: list[TaskGraph]):
        self.drafts = list(drafts)
        self.prompts: list[str] = []
        self.settings = SimpleNamespace(llm_backend="mock")

    def complete_json(self, prompt: str, schema=None, **kwargs):  # noqa: ANN001
        self.prompts.append(prompt)
        idx = min(max(len(self.prompts) - 1, 0), len(self.drafts) - 1)
        return self.drafts[idx].model_copy(deep=True)


def _council(llm: _SeqLLM) -> PlanningCouncil:
    council = PlanningCouncil(llm)  # type: ignore[arg-type]
    # Финализатор — тот же LLM: возвращаем входной черновик, чтобы тест
    # смотрел именно на выбор лучшего раунда, а не на ответ финализатора.
    council._finalize = lambda agent, idea, draft: draft  # type: ignore[method-assign]
    return council


def test_worse_round_does_not_erase_better_draft():
    """Раунды 2-3 «улучшили» план до потери продукта — совет берёт лучший черновик."""
    llm = _SeqLLM([_good_plan(), _gutted_plan(), _gutted_plan()])
    council = _council(llm)

    graph, note = council.plan(_idea([FEATURE_VOICE, FEATURE_REMIND]))

    assert graph is not None, f"годный черновик раунда 1 потерян: {note}"
    titles = [t.title for t in graph.tasks]
    assert all(t.endswith("[GOOD]") for t in titles), titles
    assert len(graph.tasks) == len(_good_plan().tasks), "в плане остались все задачи черновика"


def test_beats_escalation_when_best_draft_covers_product():
    """Блокеров нет → условный консенсус (а не эскалация) даже без «OK» от критика."""
    llm = _SeqLLM([_good_plan(), _gutted_plan()])
    council = _council(llm)

    graph, note = council.plan(_idea([FEATURE_VOICE, FEATURE_REMIND]))

    assert graph is not None
    assert "консенсус" in note


def test_escalates_when_every_round_lost_product():
    """Покрытия нет ни в одном раунде — эскалация с перечнем непокрытых функций."""
    llm = _SeqLLM([_gutted_plan(), _gutted_plan(), _gutted_plan()])
    council = _council(llm)

    graph, note = council.plan(_idea([FEATURE_VOICE, FEATURE_REMIND]))

    assert graph is None
    assert "НЕ ПОКРЫТЫ" in note
    assert FEATURE_VOICE in note


def test_repair_prompt_forbids_full_rewrite():
    """Правка по критике — минимальная: удаление задачи = потеря функции продукта."""
    council = PlanningCouncil(llm=SimpleNamespace())  # type: ignore[arg-type]
    first = council._architect_prompt(_idea([FEATURE_VOICE]), None, "", None)
    repair = council._architect_prompt(_idea([FEATURE_VOICE]), _good_plan(), "дыры", None)

    assert "ПРАВИЛО ПРАВКИ" not in first
    assert "ПРАВИЛО ПРАВКИ" in repair
    assert "не удаляй задачи" in repair


@pytest.fixture()
def graph_env(tmp_path):
    """Граф в mock-режиме: нужен planning_node с реальными зависимостями."""
    os.environ["FACTORY_ENV"] = "test"
    os.environ["FACTORY_LLM_BACKEND"] = "mock"
    os.environ["FACTORY_AUTO_APPROVE_GATES"] = "true"
    os.environ["FACTORY_CHECKPOINT_DB_PATH"] = str(tmp_path / "ckpt.sqlite3")
    os.environ["FACTORY_WORKDIR_ROOT"] = str(tmp_path / "projects")
    os.environ["FACTORY_GATES_DIR"] = str(tmp_path / "gates")

    from factory.config import get_settings

    get_settings.cache_clear()
    yield tmp_path
    for key in (
        "FACTORY_ENV", "FACTORY_LLM_BACKEND", "FACTORY_AUTO_APPROVE_GATES",
        "FACTORY_CHECKPOINT_DB_PATH", "FACTORY_WORKDIR_ROOT", "FACTORY_GATES_DIR",
    ):
        os.environ.pop(key, None)
    get_settings.cache_clear()


def test_planner_repairs_missing_dependencies():
    """Забытый depends_on достраивается по факту «кто создал файл первым»."""
    graph = _graph(
        "X",
        [
            (
                "Каркас приложения",
                "Создаёт точку входа app/main.py",
                ["app/main.py существует"],
                "test -f app/main.py",
            ),
            (
                "Роут напоминаний",
                "Подключает роутер напоминаний в app/main.py",
                ["роутер подключён"],
                "grep -q reminders app/main.py",
            ),
        ],
    )

    fixed, added = repair_dependencies(graph)

    assert added == ["T2 <- T1 (app/main.py)"]
    assert fixed is not None
    assert fixed.tasks[1].depends_on == ["T1"]
    assert contract_feedback(fixed) == ""
    assert graph.tasks[1].depends_on == [], "исходный черновик не мутируется"


def test_repair_does_not_create_cycle():
    """Ребро, замыкающее цикл, не добавляется: лучше замечание, чем битый DAG."""
    graph = _graph(
        "Y",
        [
            ("Схема БД", "Создаёт app/db.py", ["app/db.py есть"], "test -f app/db.py"),
            ("API задач", "Ходит в app/db.py", ["запросы работают"], "grep -q db app/db.py"),
        ],
    )
    graph.tasks[0].depends_on = ["T2"]  # архитектор уже нарисовал ребро T1 <- T2

    fixed, added = repair_dependencies(graph)

    assert added == [], "T2 <- T1 замкнуло бы цикл"
    assert fixed is not None
    assert fixed.validate_dependencies() == []


def _stub_deps(llm: _SeqLLM) -> SimpleNamespace:
    """Минимальные зависимости planning_node: LLM-двойник + заглушки сервисов."""
    return SimpleNamespace(
        llm=llm,
        notion=SimpleNamespace(sync_task_graph=lambda graph: "notion:mock"),
        gates=SimpleNamespace(
            create=lambda **kw: SimpleNamespace(gate_id="gate-1"),
            create_or_reopen=lambda **kw: SimpleNamespace(gate_id="gate-1"),
        ),
        notify=SimpleNamespace(notify_gate=lambda *a, **k: None),
    )


def test_successful_plan_clears_previous_escalation():
    """Resume после эскалации: годный план обязан снять `plan_escalated`."""
    from factory.graph.nodes import planning_node

    llm = _SeqLLM([_good_plan()])
    state = {
        "project_id": "plan1",
        "shortlisted": [_idea([FEATURE_VOICE, FEATURE_REMIND]).model_dump()],
        "plan_escalated": "совет не выдал план, покрывающий продукт",
        "phase": "design",
    }
    out = planning_node(state, _stub_deps(llm))

    assert out.get("task_graph"), "годный план принят советом"
    assert out.get("plan_escalated") == "", (
        "эскалация прошлой попытки осталась в состоянии — маршрут уведёт в end"
    )
    assert not out.get("plan_gate_id"), "новый гейт эскалации не создаётся"


def test_router_leaves_planning_after_cleared_escalation(graph_env):
    """Пустая строка эскалации = поток идёт в execution, а не в end."""
    from factory.graph.builder import create_factory_graph

    g = create_factory_graph()
    try:
        assert g._route_after_planning({"plan_escalated": ""}) == "execution"
        assert g._route_after_planning({"plan_escalated": "совет не выдал план"}) == "end"
    finally:
        g.close()


def test_approved_escalation_restarts_autofix_budget(graph_env):
    """Одобренный HUMAN_ESCALATION снимает гейт и обнуляет раунды авто-фикса.

    Инцидент real-10: владелец одобрил гейт эскалации верификации, а поток всё
    равно уходил в `end` — `verification_gate_id` оставался в состоянии, бюджет
    авто-фикса был исчерпан, и одобрение не давало машине ни одного шанса.
    """
    from factory.graph.builder import create_factory_graph
    from factory.services.permissions import GateType

    g = create_factory_graph()
    try:
        g.gates.auto_approve = False  # гейт эскалации ждёт решения владельца
        gate = g.gates.create(
            gate_type=GateType.HUMAN_ESCALATION,
            project_id="p-esc",
            description="Независимая верификация не пройдена за 2 попытки",
            unlocks=["manual_fix"],
        )
        config = {"configurable": {"thread_id": "t-esc"}}
        g.graph.update_state(config, {
            "verification_gate_id": gate.gate_id,
            "autofix_rounds": 2,
            "verification_attempts": 1,
            "phase": "verification",
        })

        pending = g._resume_after_escalation(config, g.get_state("t-esc"))
        assert pending["verification_gate_id"] == gate.gate_id, "pending-гейт не снимается"

        g.gates.decide(gate.gate_id, approved=True, comment="продолжаем")
        out = g._resume_after_escalation(config, g.get_state("t-esc"))
        assert out["verification_gate_id"] == ""
        assert out["autofix_rounds"] == 0, "новый цикл авто-фикса"
        assert out["verification_attempts"] == 0
        fresh = g.get_state("t-esc")
        assert fresh["verification_gate_id"] == ""
        assert fresh["autofix_rounds"] == 0
    finally:
        g.close()
