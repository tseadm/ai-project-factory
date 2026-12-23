"""L50: живой замер бюджета промптов — files-режим против пофайлового.

Ничего не пишет в репозиторий продукта: только читает файлы real-11 и считает
длину промптов. Нужен, чтобы в README стояли измеренные числа, а не оценка.
"""

from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, "src")

from factory.agents.executor import TaskExecutor  # noqa: E402
from factory.config import Settings  # noqa: E402
from factory.domain.state import ProjectState, TaskRunState  # noqa: E402
from factory.domain.task import Task  # noqa: E402
from factory.llm import LLMClient  # noqa: E402
from factory.services.budget_router import BudgetRouter  # noqa: E402
from factory.services.file_plan import (  # noqa: E402
    FilePlanItem,
    one_file_prompt,
    plan_files_prompt,
)
from factory.services.git_service import GitService  # noqa: E402

ROOT = Path("data/real/projects/real-11")
FILES = ["app/config.py", "app/db.py", "app/models.py", "requirements.txt"]


def main() -> None:
    settings = Settings(
        env="test",
        llm_backend="mock",
        gates_dir="/tmp/g50/gates",
        workdir_root="/tmp/g50/projects",
        checkpoint_db_path="/tmp/g50/ckpt.sqlite3",
    )
    settings.ensure_dirs()
    llm = LLMClient(settings)
    router = BudgetRouter(llm, mock_fallback=True)
    state = ProjectState.from_tasks("real-11", {"T1": TaskRunState(status="pending")})
    git = GitService(ROOT)
    executor = TaskExecutor(llm, git, router, state)

    task = Task(
        task_id="T1",
        title="Модели и БД",
        description=(
            "Создать SQLAlchemy-модели клиента, услуги и записи, подключение к БД "
            "и тесты на модели"
        ),
        acceptance_criteria=["модели описаны", "тест на модели зелёный"],
        test_spec="python -m pytest -q tests/test_models.py",
        estimated_minutes=30,
    )

    full = executor._build_prompt(task, write_mode="files")
    task_text = executor._task_text(task)
    rules = executor._per_file_rules()
    required = executor._required_paths(task.test_spec)
    plan_prompt = plan_files_prompt(
        task_text, required=required, existing=sorted(git.ls_files()),
    )
    items = [FilePlanItem(path=p, purpose="файл задачи") for p in FILES]
    written: dict[str, str] = {}
    per_file: list[int] = []
    for index, item in enumerate(items, start=1):
        prompt = one_file_prompt(
            task_text, item, plan=items, written=written,
            current=executor._current_file_head(item.path), rules=rules,
            index=index, total=len(items),
        )
        per_file.append(len(prompt))
        # сколько «весит» уже написанный файл: в следующий промпт уходят имена,
        # а не текст (текст чужого файла в пофайловом режиме не передаётся)
        written[item.path] = "x" * 4000

    print("files-режим: один промпт", len(full), "символов")
    print("per_file: план", len(plan_prompt), "правила", len(rules))
    print("per_file: файлы", per_file)
    print("per_file: сумма промптов", len(plan_prompt) + sum(per_file))
    print("вызовов модели: files 1, per_file", 1 + len(items))


if __name__ == "__main__":
    main()
