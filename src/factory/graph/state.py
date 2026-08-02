"""Состояние LangGraph-графа фабрики (раздел 1).

Persisted checkpoint: каждый узел атомарен, при падении процесс возобновляется
с последнего успешного чекпоинта. В state лежат все артефакты слоёв:
идеи, план, state.json, результаты, ошибки, эскалации.
"""

from __future__ import annotations

from typing import Annotated, Any

from langgraph.graph import MessagesState
from langgraph.graph.message import add_messages
from pydantic import BaseModel, Field


class FactoryState(MessagesState):
    """Состояние всего графа.

    Наследует MessagesState (массив сообщений агентов через add_messages).
    Остальные поля — Plain (перезапись) или reduce по ключам.
    """

    # ---- идентификация ----
    project_id: str = ""
    thread_id: str = ""

    # ---- IDEATION ----
    ideas: list[dict] = Field(default_factory=list)          # сериализованные Idea
    shortlisted: list[dict] = Field(default_factory=list)    # после RealityFilter
    idea_gate_id: str = ""

    # ---- PLANNING ----
    task_graph: dict | None = None                            # TaskGraph (dict)
    plan_escalated: str = ""                                  # причина эскалации планирования
    notion_ref: str = ""

    # ---- EXECUTION ----
    project_state: dict = Field(default_factory=dict)         # state.json (ProjectState)
    current_task_id: str = ""
    exec_results: list[dict] = Field(default_factory=list)
    workdir: str = ""

    # ---- QA ----
    qa_outcomes: list[dict] = Field(default_factory=list)
    qa_escalated_to_owner: bool = False

    # ---- OPS / GROWTH / REPORT ----
    hosting_upgrade_gate_id: str = ""
    growth_draft: dict | None = None
    latest_report: str = ""
    kill_continue_gate_id: str = ""

    # ---- служебное ----
    errors: list[str] = Field(default_factory=list)
    audit_log: list[str] = Field(default_factory=list)        # аудит-трейл protected-действий
    phase: str = "ideation"                                   # текущая фаза графа


# Reducer для audit_log (append)
def append_audit(current: list[str], update: Any) -> list[str]:
    if update is None:
        return current
    if isinstance(update, list):
        return current + update
    return current + [update]


# Тип сообщений для add_messages (нужен в reduce-полях с сообщениями)
MessageList = Annotated[list[dict], add_messages]
