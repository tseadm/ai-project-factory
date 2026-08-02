"""Сборка LangGraph-графа с checkpointing (раздел 1).

Каждый узел атомарен; состояние сохраняется в SQLite-чекпоинт. Если процесс
упал на слое EXECUTION — перезапуск начинается с последнего успешного
чекпоинта, а не с нуля. Human-in-the-loop гейты останавливают граф до
решения владельца.
"""

from __future__ import annotations

import logging
import sqlite3
from pathlib import Path

from langgraph.checkpoint.sqlite import SqliteSaver
from langgraph.graph import END, StateGraph

from factory.config import Settings, get_settings
from factory.domain.gate import GateType
from factory.domain.task import TaskGraph
from factory.graph.nodes import (
    execution_node,
    growth_node,
    ideation_node,
    ops_node,
    planning_node,
    qa_node,
    reporting_node,
)
from factory.graph.state import FactoryState
from factory.llm import LLMClient
from factory.services.budget_router import BudgetRouter
from factory.services.deployer import Deployer
from factory.services.notifier import Notifier
from factory.services.notion import NotionClient
from factory.services.permissions import GateRegistry
from factory.services.reality_filter import RealityFilter
from factory.services.signal_sources import build_signal_sources

logger = logging.getLogger("factory.graph")


class FactoryGraph:
    """Оркестратор: граф + checkpointing + зависимости."""

    def __init__(self, settings: Settings | None = None):
        self.settings = settings or get_settings()
        self.settings.ensure_dirs()

        # --- инфраструктура ---
        self.llm = LLMClient(self.settings)
        self.gates = GateRegistry(self.settings)
        self.router = BudgetRouter(
            self.llm,
            daily_spend_limit_usd=self.settings.daily_llm_spend_limit_usd,
            mock_fallback=(self.settings.llm_backend == "mock"),
        )
        self.reality = RealityFilter(dup_threshold=self.settings.dup_threshold)
        self.notifier = Notifier(
            bot_token=self.settings.telegram.get("bot_token", ""),
            chat_id=self.settings.telegram.get("chat_id", ""),
        )
        self.notion = NotionClient(
            api_key=self.settings.notion.get("api_key", ""),
            ideas_db=self.settings.notion.get("ideas_db_id", ""),
            projects_db=self.settings.notion.get("projects_db_id", ""),
            tasks_db=self.settings.notion.get("tasks_db_id", ""),
        )

        # --- реальные источники сигналов (HackerNews/GitHub; PH при токене) ---
        self.signal_sources = build_signal_sources(
            mock=(self.settings.llm_backend == "mock"),
            producthunt_token=self.settings.producthunt_token,
        )
        # --- деплой на free-tier хостинг (Netlify/Vercel) ---
        self.deployer = Deployer(
            workdir_root=str(self.settings.workdir_root),
            netlify_token=self.settings.netlify_token,
            vercel_token=self.settings.vercel_token,
        )

        # --- зависимости узлов ---
        from factory.graph.nodes import GraphDeps

        self.deps = GraphDeps(
            gates=self.gates,
            llm=self.llm,
            router=self.router,
            reality=self.reality,
            notion=self.notion,
            notify=self.notifier,
            workdir_root=str(self.settings.workdir_root),
            max_retries=self.settings.max_task_retries,
            hosting_threshold=self.settings.traffic_upgrade_threshold_daily_users,
            signal_sources=self.signal_sources,
            deployer=self.deployer,
        )

        # --- checkpointing (SQLite) ---
        # from_conn_string — это @contextmanager (закрывает соединение при выходе из with),
        # поэтому для долгоживущего графа открываем соединение сами и держим открытым
        # на время жизни FactoryGraph (resume с того же чекпоинта).
        self.settings.checkpoint_db_path.parent.mkdir(parents=True, exist_ok=True)
        self._ckpt_conn = sqlite3.connect(
            str(self.settings.checkpoint_db_path),
            check_same_thread=False,
        )
        self.checkpointer = SqliteSaver(self._ckpt_conn)

        self.graph = self._build()

    # ------------------------------------------------------------------

    def _build(self):
        g = StateGraph(FactoryState)

        # узлы слоёв
        g.add_node("ideation", lambda s: ideation_node(s, self.deps))
        g.add_node("planning", lambda s: planning_node(s, self.deps))
        g.add_node("execution", lambda s: execution_node(s, self.deps))
        g.add_node("qa", lambda s: qa_node(s, self.deps))
        g.add_node("ops", lambda s: ops_node(s, self.deps))
        g.add_node("growth", lambda s: growth_node(s, self.deps))
        g.add_node("reporting", lambda s: reporting_node(s, self.deps))

        # потоки
        g.set_entry_point("ideation")
        g.add_conditional_edges("ideation", self._route_after_ideation, {"planning": "planning", "end": END})
        g.add_edge("planning", "execution")
        # Цикл исполнения: пока есть готовые задачи -> снова execution; иначе -> QA
        g.add_conditional_edges(
            "execution",
            self._route_after_execution,
            {"execution": "execution", "qa": "qa"},
        )
        g.add_edge("qa", "ops")
        g.add_edge("ops", "growth")
        g.add_edge("growth", "reporting")
        g.add_edge("reporting", END)

        return g.compile(checkpointer=self.checkpointer)

    # ------------------------------------------------------------------

    def _route_after_ideation(self, state: FactoryState) -> str:
        """Гейт одобрения идеи (раздел 0): без APPROVED — стоп до решения владельца."""
        gate_id = state.get("idea_gate_id", "")
        if not gate_id:
            return "end"
        gate = self.gates.load(gate_id)
        if gate and gate.is_approved():
            return "planning"
        logger.info("Гейт %s (idea_approval) не одобрен — граф остановлен до решения владельца", gate_id)
        return "end"

    # ------------------------------------------------------------------

    def _route_after_execution(self, state: FactoryState) -> str:
        """Цикл исполнения (execution -> execution) с предохранителями.

        Продолжаем исполнять, пока есть готовые задачи. Уходим в QA если:
          - готовых задач не осталось (все done) — переходим к валидации CI;
          - любая задача в статусе failed/blocked — QA-цикл/гейт вместо
            бесконечного повтора (детерминированная защита, раздел 4).
        """
        if not state.get("task_graph"):
            return "qa"
        tasks = state.get("project_state", {}).get("tasks", {})
        if any(r.get("status") in ("failed", "blocked") for r in tasks.values()):
            return "qa"
        graph = TaskGraph.model_validate(state["task_graph"])
        done_ids = {tid for tid, r in tasks.items() if r.get("status") == "done"}
        ready = graph.ready_tasks(done_ids)
        return "execution" if ready else "qa"

    # ------------------------------------------------------------------

    def run(self, thread_id: str, initial: dict | None = None) -> dict:
        """Запустить/продолжить поток. Возвращает итоговое состояние."""
        config = {"configurable": {"thread_id": thread_id}}
        out = self.graph.invoke(initial or {}, config=config)
        return out

    def get_state(self, thread_id: str) -> dict:
        config = {"configurable": {"thread_id": thread_id}}
        snapshot = self.graph.get_state(config)
        return snapshot.values if snapshot else {}

    def close(self) -> None:
        self.llm.close()
        self._ckpt_conn.close()


def create_factory_graph() -> FactoryGraph:
    return FactoryGraph(get_settings())
