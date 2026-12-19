"""Граф задач (plan) — формат из спецификации раздел 3.1.

Выход Planning-совета — это граф задач, не текст. Каждая задача — 15-60
минут работы модели-исполнителя, с машинно-проверяемым acceptance criteria
и test_spec.
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime

from pydantic import Field, field_validator

from . import FactoryModel

TASK_TIERS = ("free", "paid")
TASK_STATUSES = ("pending", "assigned", "in_progress", "done", "failed", "blocked")


class Task(FactoryModel):
    """Отдельная задача в графе (спецификация 3.1)."""

    task_id: str = Field(pattern=r"^T\d+$", description="T1, T2, ...")
    title: str = Field(min_length=1, max_length=200)
    description: str = Field(min_length=1, max_length=4000)
    depends_on: list[str] = Field(default_factory=list, description="task_id-ы предшественников")
    acceptance_criteria: list[str] = Field(min_length=1, description="Машинно-проверяемые критерии")
    test_spec: str = Field(
        min_length=1,
        max_length=4000,
        description="Описание теста, который должен пройти",
    )
    estimated_minutes: int = Field(ge=15, le=60, description="15-60 минут работы исполнителя")
    assigned_tier: str = Field(default="free", pattern=r"^(free|paid)$")
    # Задача-авто-фикс (создана по находке верификатора, а не планом):
    # task_id задачи, которую она чинит. Пусто = задача плана.
    fixes: str = ""

    # Поля состояния исполнения (заполняются Executor / QA)
    status: str = Field(
        default="pending",
        pattern=r"^(pending|assigned|in_progress|done|failed|blocked)$",
    )
    assigned_model: str = ""
    test_result: str = ""  # "pass" | "fail" | "skip"
    error_log: str = ""
    attempts: int = Field(default=0, ge=0)
    commit: str = ""

    @field_validator("depends_on")
    @classmethod
    def _dedup_deps(cls, v: list[str]) -> list[str]:
        return list(dict.fromkeys(v))

    def is_ready(self, done_task_ids: set[str]) -> bool:
        """Задача готова к исполнению, если все её зависимости в статусе done."""
        return set(self.depends_on) <= done_task_ids


class TaskGraph(FactoryModel):
    """Полный план проекта (спецификация 3.1) — граф задач."""

    project_id: str = Field(default_factory=lambda: str(uuid.uuid4()))
    architecture_summary: str = Field(min_length=1, max_length=8000)
    tech_stack: list[str] = Field(default_factory=list)
    # Общие контракты задач: «app/db.py — get_session() -> Session»,
    # «POST /api/plans -> 201 {plan_id}». Один источник правды для имён,
    # путей и типов, чтобы задачи не изобретали разные названия.
    contracts: list[str] = Field(default_factory=list)
    tasks: list[Task] = Field(default_factory=list)
    created_at: str = Field(default_factory=lambda: datetime.now(UTC).isoformat())
    plan_status: str = Field(
        default="draft",
        pattern=r"^(draft|approved|rejected|executing|done|failed)$",
    )

    def task_map(self) -> dict[str, Task]:
        return {t.task_id: t for t in self.tasks}

    def validate_dependencies(self) -> list[str]:
        """Возвращает список ошибок в графе зависимостей (детерминированная проверка)."""
        errors: list[str] = []
        ids = set(self.task_map())
        for t in self.tasks:
            for dep in t.depends_on:
                if dep not in ids:
                    errors.append(f"{t.task_id} -> {dep}: зависимость не существует")
                if dep == t.task_id:
                    errors.append(f"{t.task_id}: цикл сам на себя")
        # Простая проверка ацикличности (DFS). Несуществующие узлы пропускаем.
        visiting: set[str] = set()
        visited: set[str] = set()

        def dfs(tid: str) -> bool:
            if tid not in ids or tid in visited:
                return False
            if tid in visiting:
                return True  # цикл
            visiting.add(tid)
            for d in self.task_map()[tid].depends_on:
                if dfs(d):
                    return True
            visiting.discard(tid)
            visited.add(tid)
            return False

        for t in self.tasks:
            if dfs(t.task_id):
                errors.append(f"цикл в зависимостях вокруг {t.task_id}")
                break
        return errors

    def ready_tasks(self, done_ids: set[str]) -> list[Task]:
        """Задачи, чьи зависимости выполнены, ещё не завершены и не в done_ids."""
        return [
            t
            for t in self.tasks
            if t.status == "pending"
            and t.task_id not in done_ids
            and t.is_ready(done_ids)
        ]
