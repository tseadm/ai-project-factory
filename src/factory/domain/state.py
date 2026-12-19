"""state.json — единый источник правды (спецификация раздел 4.4).

Все агенты работают со state.json, а не с README. README — человекочитаемая
проекция, генерируется из этого файла. Формат строго соответствует 4.4.
"""

from __future__ import annotations

import json
from datetime import UTC, datetime
from pathlib import Path

from pydantic import Field

from . import FactoryModel


class TaskRunState(FactoryModel):
    """Состояние одной задачи в state.json (спецификация 4.4)."""

    status: str = Field(
        default="pending",
        pattern=r"^(pending|assigned|in_progress|done|failed|blocked)$",
    )
    test_result: str = Field(default="", pattern=r"^(pass|fail|skip|)$")
    commit: str = ""
    notes: str = ""
    error_log: str = ""
    updated_at: str = Field(default_factory=lambda: datetime.now(UTC).isoformat())


class ProjectState(FactoryModel):
    """Содержимое state.json (спецификация 4.4)."""

    project_id: str
    last_updated: str = Field(default_factory=lambda: datetime.now(UTC).isoformat())
    tasks: dict[str, TaskRunState] = Field(default_factory=dict)
    overall_progress_pct: float = Field(default=0.0, ge=0.0, le=100.0)

    @classmethod
    def from_tasks(cls, project_id: str, task_runs: dict[str, TaskRunState]) -> ProjectState:
        total = len(task_runs)
        done = sum(1 for r in task_runs.values() if r.status == "done")
        pct = round((done / total) * 100.0, 1) if total else 0.0
        return cls(
            project_id=project_id,
            last_updated=datetime.now(UTC).isoformat(),
            tasks=task_runs,
            overall_progress_pct=pct,
        )

    def compute_progress(self) -> ProjectState:
        total = len(self.tasks)
        done = sum(1 for r in self.tasks.values() if r.status == "done")
        self.overall_progress_pct = round((done / total) * 100.0, 1) if total else 0.0
        self.last_updated = datetime.now(UTC).isoformat()
        return self

    def to_json(self, indent: int = 2) -> str:
        return json.dumps(self.model_dump(), indent=indent, ensure_ascii=False)

    def save(self, path: Path) -> Path:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(self.to_json(), encoding="utf-8")
        return path

    @classmethod
    def load(cls, path: Path) -> ProjectState:
        return cls.model_validate(json.loads(path.read_text(encoding="utf-8")))
