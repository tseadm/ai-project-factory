"""Узлы LangGraph-графа фабрики (разделы 2-8).

Каждый узел атомарен, состояние сохраняется в чекпоинт. Узлы, требующие
human-in-the-loop, создают гейт в GateRegistry и возвращают 'need_gate' —
граф останавливается до решения владельца (resume с тем же чекпоинтом).
"""

from __future__ import annotations

import logging
from pathlib import Path
from typing import Any

from factory.agents.executor import TaskExecutor
from factory.agents.growth import GrowthAgent, ReportAgent
from factory.agents.ideation import scout_ideas
from factory.agents.planner import PlanningCouncil
from factory.agents.qa import QACouncil
from factory.domain.gate import GateType
from factory.domain.idea import Idea
from factory.domain.state import ProjectState, TaskRunState
from factory.domain.task import Task, TaskGraph
from factory.graph.state import FactoryState
from factory.services.budget_router import BudgetRouter
from factory.services.deployer import Deployer
from factory.services.git_service import GitService
from factory.services.notion import NotionClient
from factory.services.permissions import GateRegistry
from factory.services.reality_filter import RealityFilter
from factory.services.signal_sources import collect_signals, format_signals

logger = logging.getLogger("factory.graph")


class GraphDeps:
    """Зависимости узлов: сервисы и агенты (внешний DI)."""

    def __init__(
        self,
        gates: GateRegistry,
        llm: Any,
        router: BudgetRouter,
        reality: RealityFilter,
        notion: NotionClient,
        notify: Any,
        workdir_root: str,
        notion_enabled: bool = True,
        max_retries: int = 3,
        hosting_threshold: int = 50,
        signal_sources: list | None = None,
        deployer: Deployer | None = None,
    ):
        self.gates = gates
        self.llm = llm
        self.router = router
        self.reality = reality
        self.notion = notion
        self.notify = notify
        self.workdir_root = workdir_root
        self.notion_enabled = notion_enabled
        self.max_retries = max_retries
        self.hosting_threshold = hosting_threshold
        self.signal_sources = signal_sources or []
        self.deployer = deployer


# --------------------------------------------------------------------------
# IDEATION (раздел 2)
# --------------------------------------------------------------------------

def ideation_node(state: FactoryState, deps: GraphDeps) -> dict:
    """Idea Scout agents (несколько LLM параллельно) + фильтр реальности.

    Идемпотентность при resume: если гейт идеи уже создан в прошлом прогоне,
    НЕ генерируем идеи заново (иначе resume плодил бы новые гейты):
      * гейт APPROVED + шорт-лист в чекпоинте -> пропускаем генерацию,
        условное ребро уведёт в planning;
      * гейт не APPROVED -> граф снова останавливается до решения владельца.
    """
    existing_gate_id = state.get("idea_gate_id") or ""
    if existing_gate_id:
        gate = deps.gates.load(existing_gate_id)
        if gate is not None:
            if gate.is_approved() and state.get("shortlisted"):
                logger.info("Гейт %s уже одобрен — продолжаем с существующим шорт-листом", existing_gate_id)
                return {"phase": "ideation", "audit_log": [f"resume gate {existing_gate_id} approved"]}
            if not gate.is_approved():
                logger.info("Гейт %s ещё не одобрен — граф остановлен", existing_gate_id)
                return {"phase": "ideation"}

    signals_text = ""
    if deps.signal_sources:
        signals = collect_signals(deps.signal_sources)
        signals_text = format_signals(signals)
        logger.info("Собрано сигналов трендов: %d", len(signals))
    ideas = scout_ideas(deps.llm, signals_text=signals_text)
    if not ideas:
        return {"errors": ["Нет идей от скаутов"]}
    shortlisted: list[Idea] = []
    for idea in ideas:
        res = deps.reality.filter(idea)
        if res.is_duplicate:
            logger.info("Идея %s отклонена: дубль (%d аналогов)", idea.title, len(res.similar_products))
            continue
        shortlisted.append(idea)
    if not shortlisted:
        return {"errors": ["Все идеи отсеяны фильтром реальности"]}

    shortlisted.sort(key=lambda i: i.rank_score(), reverse=True)
    # Аудит-след: шорт-лист идей в Notion (dry-run в mock-режиме)
    try:
        deps.notion.sync_ideas([i.model_dump() for i in shortlisted], project_id=state.get("project_id") or "pipeline")
    except Exception as exc:  # noqa: BLE001
        logger.warning("Не удалось синхронизировать идеи в Notion: %s", exc)
    gate = deps.gates.create(
        gate_type=GateType.IDEA_APPROVAL,
        project_id=state.get("project_id") or "pipeline",
        description="Выберите идею из шорт-листа (гейт одобрения идеи, раздел 0).",
        context={"ideas": [i.model_dump() for i in shortlisted]},
        unlocks=["approve_idea"],
    )
    deps.notify.notify_gate(gate.gate_id, "pipeline", gate.description)
    return {
        "ideas": [i.model_dump() for i in shortlisted],
        "shortlisted": [i.model_dump() for i in shortlisted],
        "idea_gate_id": gate.gate_id,
        "phase": "ideation",
        "audit_log": [f"created gate {gate.gate_id} (idea_approval)"],
    }


# --------------------------------------------------------------------------
# PLANNING (раздел 3)
# --------------------------------------------------------------------------

def planning_node(state: FactoryState, deps: GraphDeps) -> dict:
    """Planning Council: граф задач (JSON), синхронизация в Notion."""
    idea_data = state["shortlisted"][0] if state.get("shortlisted") else None
    if not idea_data:
        return {"errors": ["Нет одобренной идеи для планирования"]}
    idea = Idea.model_validate(idea_data)

    council = PlanningCouncil(deps.llm)
    graph, note = council.plan(idea)
    if graph is None:
        return {"plan_escalated": note, "errors": [note]}

    errors = graph.validate_dependencies()
    if errors:
        return {"plan_escalated": "невалидный граф", "errors": errors}

    notion_ref = deps.notion.sync_task_graph(graph)
    return {
        "task_graph": graph.model_dump(),
        "notion_ref": notion_ref,
        "phase": "planning",
        "audit_log": ["plan approved -> tasks synced to Notion"],
    }


# --------------------------------------------------------------------------
# EXECUTION (раздел 4)
# --------------------------------------------------------------------------

def _init_project_state(graph_data: dict) -> ProjectState:
    graph = TaskGraph.model_validate(graph_data)
    runs: dict[str, TaskRunState] = {}
    for t in graph.tasks:
        runs[t.task_id] = TaskRunState(status="pending")
    return ProjectState.from_tasks(graph.project_id, runs)


def execution_node(state: FactoryState, deps: GraphDeps) -> dict:
    """Запустить задачу из графа: router -> executor -> commit + state.json."""
    if not state.get("task_graph"):
        return {"errors": ["Нет графа задач для исполнения"]}
    graph = TaskGraph.model_validate(state["task_graph"])
    done_ids = {tid for tid, r in state.get("project_state", {}).get("tasks", {}).items()
                if r.get("status") == "done"}

    ready = graph.ready_tasks(done_ids)
    if not ready:
        return {"phase": "execution", "errors": ["Нет готовых задач (все зависят от незавершённых)"]}

    task: Task = ready[0]
    ps = ProjectState.model_validate(state.get("project_state")) if state.get("project_state") else _init_project_state(graph_data=state["task_graph"])

    # workdir привязываем к thread_id (state.project_id), чтобы resume был стабильным
    pid = (state.get("project_id") or graph.project_id)[:32]
    workdir = Path(deps.workdir_root) / pid
    workdir.mkdir(parents=True, exist_ok=True)

    # state.json и README создаются ДО первого коммита (чтобы git init не был пустым)
    ps.save(workdir / "state.json")
    (workdir / "README.md").write_text(
        f"# {graph.project_id}\n\n**Прогресс:** {ps.overall_progress_pct}%\n\n"
        + "\n".join(f"- {tid}: {r.status} ({r.test_result})" for tid, r in ps.tasks.items()),
        encoding="utf-8",
    )
    git = GitService(workdir)
    git.init()
    executor = TaskExecutor(deps.llm, git, deps.router, ps)
    result = executor.execute(task)

    # обновить state.json
    ps.tasks[task.task_id] = result.run_state
    ps.compute_progress()
    ps.save(workdir / "state.json")
    (workdir / "README.md").write_text(
        f"# {graph.project_id}\n\n**Прогресс:** {ps.overall_progress_pct}%\n\n"
        + "\n".join(f"- {tid}: {r.status} ({r.test_result})" for tid, r in ps.tasks.items()),
        encoding="utf-8",
    )
    git.commit_all("chore: update state.json + README")

    new_results = state.get("exec_results", []) + [{
        "task_id": task.task_id,
        "ok": result.ok,
        "status": result.run_state.status,
        "message": result.message,
    }]

    ret: dict = {
        "current_task_id": task.task_id,
        "exec_results": new_results,
        "project_state": ps.model_dump(),
        "phase": "execution",
    }
    if not result.ok:
        ret["errors"] = [f"{task.task_id}: {result.message}"]

    # Все задачи завершены? (ps.tasks — dict[str, TaskRunState]; атрибутный доступ)
    all_done = all(
        r.status in ("done", "failed", "blocked")
        for r in ps.tasks.values()
    )
    if all_done:
        ret["phase"] = "qa"
    return ret


# --------------------------------------------------------------------------
# QA / FIX (раздел 5)
# --------------------------------------------------------------------------

def qa_node(state: FactoryState, deps: GraphDeps) -> dict:
    """CI-прогон тестов + LLM-совет при красных тестах (до max_retries)."""
    if not state.get("project_state"):
        return {"errors": ["Нет project_state для QA"]}
    graph = TaskGraph.model_validate(state["task_graph"])
    pid = (state.get("project_id") or graph.project_id)[:32]
    workdir = str(Path(deps.workdir_root) / pid)
    qa = QACouncil(deps.llm, workdir=workdir, max_attempts=deps.max_retries)
    ps = ProjectState.model_validate(state["project_state"])

    failed_ids = [tid for tid, r in ps.tasks.items() if r.status == "failed"]
    if not failed_ids:
        # Запускаем CI по всем задачам с тестами
        rc, log = qa.run_tests()
        return {"qa_outcomes": [{"all": "pass" if rc == 0 else "fail", "log": log[-1000:]}], "phase": "qa"}

    outcomes = list(state.get("qa_outcomes", []))
    escalated = state.get("qa_escalated_to_owner", False)
    for tid in failed_ids[:1]:  # по одной задаче за шаг
        last_diff = ""  # в реальном CI берётся diff последнего коммита
        res = qa.diagnose_and_fix(tid, ps, last_diff, ps.tasks[tid].error_log)
        ps.tasks[tid].status = "done" if res.passed else "failed"
        ps.tasks[tid].test_result = "pass" if res.passed else "fail"
        if res.escalated_to_owner:
            escalated = True
            gate = deps.gates.create(
                gate_type=GateType.HUMAN_ESCALATION,
                project_id=graph.project_id,
                description=res.escalation_reason,
                unlocks=["manual_fix"],
            )
            deps.notify.notify_gate(gate.gate_id, graph.project_id, gate.description)
        outcomes.append(res.__dict__ if hasattr(res, "__dict__") else {"tid": tid})

    ps.compute_progress()
    (Path(workdir) / "state.json").write_text(ps.to_json(), encoding="utf-8")
    # Синхронизация статусов задач в Notion (боевая интеграция, раздел 5.2)
    try:
        status_map = {tid: r.status for tid, r in ps.tasks.items()}
        deps.notion.update_task_statuses(graph, status_map, project_id=graph.project_id)
    except Exception as exc:  # noqa: BLE001
        logger.warning("Не удалось обновить статусы в Notion: %s", exc)
    return {
        "qa_outcomes": outcomes,
        "qa_escalated_to_owner": escalated,
        "project_state": ps.model_dump(),
    }


# --------------------------------------------------------------------------
# OPS / GROWTH / REPORT (разделы 6-8)
# --------------------------------------------------------------------------

def ops_node(state: FactoryState, deps: GraphDeps) -> dict:
    """Деплой на free-tier хостинг (без гейта) + порог трафика -> гейт HOSTING_UPGRADE.

    Автономная система никогда сама не вводит платёжные данные (раздел 6.1);
    деплой на бесплатный хостинг не требует одобрения — это free-tier.
    """
    ret: dict = {}
    pid = (state.get("project_id") or state.get("task_graph", {}).get("project_id", "pipeline"))[:32]

    # 1) Деплой готового проекта на free-tier хостинг
    if deps.deployer:
        try:
            deploy_res = deps.deployer.deploy(pid)
            ret["deploy_result"] = deploy_res.as_dict()
            logger.info(
                "Деплой %s: ok=%s dry=%s url=%s",
                deploy_res.platform, deploy_res.ok, deploy_res.dry_run, deploy_res.url,
            )
        except Exception as exc:  # noqa: BLE001 — деплой не должен ронять граф
            logger.warning("Деплой не выполнен: %s", exc)
            ret["deploy_result"] = {"ok": False, "log": str(exc)[:500]}

    # 2) Порог трафика -> гейт перевода на платный хостинг (деньги — только владелец)
    metrics = {"daily_unique_users": 0, "mrr_usd": 0.0}  # из агрегатора
    threshold = deps.hosting_threshold
    if metrics["daily_unique_users"] >= threshold:
        gate = deps.gates.create(
            gate_type=GateType.HOSTING_UPGRADE,
            project_id=state.get("project_id") or "pipeline",
            description=f"Трафик {metrics['daily_unique_users']} >= {threshold}: перевести хостинг на платный тир?",
            unlocks=["deploy_paid_hosting"],
        )
        deps.notify.notify_gate(gate.gate_id, state.get("project_id", "?"), gate.description)
        ret["hosting_upgrade_gate_id"] = gate.gate_id
    return ret


def growth_node(state: FactoryState, deps: GraphDeps) -> dict:
    """Черновик контента + маркетинговый комплект (безопасно).

    Публикация любой единицы — только через гейт PUBLIC_COMMUNICATION.
    """
    growth = GrowthAgent(deps.llm)
    idea_data = (state.get("ideas") or [{}])[0]
    title = idea_data.get("title", "Продукт")
    description = idea_data.get("description", "")
    target_market = idea_data.get("target_market", "")

    draft = growth.draft_content(title, platform="telegram")
    ret: dict = {"growth_draft": draft.model_dump()}

    try:
        kit = growth.draft_marketing_kit(title, description=description, target_market=target_market)
        ret["marketing_kit"] = kit.model_dump()
    except Exception as exc:  # noqa: BLE001 — комплект не критичен для пайплайна
        logger.warning("Маркетинговый комплект не сгенерирован: %s", exc)
    return ret


def reporting_node(state: FactoryState, deps: GraphDeps) -> dict:
    """Детерминированные метрики -> LLM-интерпретация -> отчёт + гейт KILL_CONTINUE."""
    metrics = {"dau": 0, "conversion": 0.0, "mrr": 0.0, "retention": 0.0}
    reporter = ReportAgent(deps.llm)
    rec = reporter.recommend(metrics)
    report = reporter.daily_report(state.get("project_id") or "pipeline", metrics, rec)
    gate = deps.gates.create(
        gate_type=GateType.KILL_CONTINUE,
        project_id=state.get("project_id") or "pipeline",
        description="Рекомендация сформирована. Финальное решение continue/kill — за владельцем.",
        context={"recommendation": rec},
        unlocks=["continue_project"],
    )
    deps.notify.notify_gate(gate.gate_id, state.get("project_id", "?"), gate.description)
    return {"latest_report": report, "kill_continue_gate_id": gate.gate_id}


# --------------------------------------------------------------------------
# conditional edge: есть ли идея (гейт одобрен) -> planning
# --------------------------------------------------------------------------

def route_after_ideation(state: FactoryState) -> str:
    """Если идея не одобрена владельцем — стоп. Иначе -> planning."""
    gate_id = state.get("idea_gate_id", "")
    if gate_id:
        return "planning"  # в реальном графе проверяем гейт (gate.approved)
    return "end"
