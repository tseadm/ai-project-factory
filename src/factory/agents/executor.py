"""Исполнитель задачи (раздел 4.3).

Контракт: получает одну задачу + state.json (единый источник правды),
возвращает diff/patch кода + обновление state.json.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, field

from pydantic import BaseModel

from factory.agents.base import Agent
from factory.domain.state import ProjectState, TaskRunState
from factory.domain.task import Task
from factory.llm import LLMClient
from factory.services.budget_router import Assignment, BudgetRouter
from factory.services.git_service import GitError, GitService

logger = logging.getLogger("factory.agents.executor")


class DiffSchema(BaseModel):
    """Строгий контракт ответа исполнителя: только unified diff."""

    diff: str


@dataclass
class ExecutorResult:
    task: Task
    ok: bool
    run_state: TaskRunState
    message: str
    files_changed: list[str] = field(default_factory=list)


class TaskExecutor(Agent):
    """Выполняет одну задачу: маршрутизация через Budget Router + LLM + git."""

    def __init__(self, llm: LLMClient, git: GitService, router: BudgetRouter, state: ProjectState):
        super().__init__(llm)
        self.git = git
        self.router = router
        self.state = state

    def execute(self, task: Task) -> ExecutorResult:
        assignment: Assignment = self.router.assign(task.assigned_tier, task_id=task.task_id)
        run = TaskRunState(status="assigned")
        task.assigned_model = assignment.provider
        self.log(f"Начинаю {task.task_id} -> {assignment.provider} ({assignment.tier})")
        if assignment.needs_approval:
            # Денежный шаг: требует гейта SPEND_APPROVAL (раздел 0/6).
            # В реальном пайплайне здесь узел графа создаёт гейт и останавливается.
            run.status = "blocked"
            run.notes = f"нужен гейт SPEND_APPROVAL: {assignment.reason}"
            return ExecutorResult(task, ok=False, run_state=run, message=run.notes)

        prompt = self._build_prompt(task)
        try:
            response = self.llm.complete_json(prompt, schema=DiffSchema, provider=assignment.provider)
            self.git.apply_patch(response.diff)
            commit = self.git.commit_all(f"{task.task_id}: {task.title}")
            run.status = "done"
            run.commit = commit
            run.notes = f"применён diff, коммит {commit[:8]}"
            return ExecutorResult(task, ok=True, run_state=run, message="готово")

        except GitError as exc:
            run.status = "failed"
            run.error_log = f"git/patch: {exc}"
            return ExecutorResult(task, ok=False, run_state=run, message=str(exc))
        except Exception as exc:  # noqa: BLE001 — LLM/JSON ошибки
            run.status = "failed"
            run.error_log = f"llm: {exc}"
            return ExecutorResult(task, ok=False, run_state=run, message=str(exc))

    def _build_prompt(self, task: Task) -> str:
        snapshot = ""
        try:
            snapshot = self.git.snapshot(max_files=40, per_file=80)
        except Exception as exc:  # noqa: BLE001 — снапшот вторичен, не должен ронять задачу
            logger.warning("Не удалось построить снапшот репозитория: %s", exc)
            snapshot = "<снапшот недоступен>"
        return (
            f"Задача {task.task_id}: {task.title}\n{task.description}\n"
            f"Критерии приёмки: {'; '.join(task.acceptance_criteria)}\n"
            f"Тест-спека: {task.test_spec}\n"
            f"Состояние проекта (state.json):\n{self.state.to_json()}\n"
            f"=== ТЕКУЩЕЕ СОДЕРЖИМОЕ РЕПОЗИТОРИЯ (для точного diff) ===\n{snapshot}\n"
            "Верни JSON-диф (unified diff) для файлов репозитория. "
            "Изменяй ТОЛЬКО существующие файлы из списка выше либо создавай новые с 'new file mode'. "
            "Только patch для git apply."
        )
