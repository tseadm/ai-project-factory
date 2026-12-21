"""L39: подсказки в первом промпте исполнителя — обязательные файлы и импорты.

Живой прогон real-11 (T8): задача требовала `tests/test_integrations.py`, которого
не было, а код импортировал `IdempotencyKey` из `app.models`, где такого класса
тоже не было. Модель узнавала об этом только из текста провала на последней
попытке и трижды не успевала. Обе подсказки теперь идут в первый промпт.
"""

from __future__ import annotations

from pathlib import Path

from factory.agents.executor import TaskExecutor
from factory.config import Settings
from factory.domain.state import ProjectState, TaskRunState
from factory.domain.task import Task
from factory.llm import LLMClient
from factory.services.budget_router import BudgetRouter
from factory.services.git_service import GitService
from factory.services.import_audit import (
    import_gaps_block,
    missing_imports,
    top_level_names,
)


def _write(root: Path, files: dict[str, str]) -> None:
    for rel, content in files.items():
        path = root / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding="utf-8")


# --- статический аудит импортов -------------------------------------------------


def test_missing_import_name_is_reported(tmp_path):
    _write(
        tmp_path,
        {
            "app/__init__.py": "",
            "app/models.py": "class Appointment:\n    pass\n",
            "app/routers/__init__.py": "",
            "app/routers/appointments.py": (
                "from app.models import Appointment, IdempotencyKey\n"
            ),
        },
    )

    gaps = missing_imports(tmp_path)

    assert gaps == ["app/routers/appointments.py -> IdempotencyKey (нет в app.models)"]


def test_existing_names_are_not_flagged(tmp_path):
    _write(
        tmp_path,
        {
            "app/__init__.py": "",
            "app/models.py": "class IdempotencyKey:\n    pass\n\n\ndef helper():\n    pass\n",
            "app/routers/__init__.py": "",
            "app/routers/appointments.py": (
                "from app.models import IdempotencyKey, helper\n"
            ),
        },
    )

    assert missing_imports(tmp_path) == []


def test_star_import_module_is_skipped(tmp_path):
    """`from x import *` — про такой модуль ничего утверждать нельзя."""
    _write(
        tmp_path,
        {
            "app/__init__.py": "",
            "app/models.py": "from os.path import *\n",
            "app/routers/__init__.py": "",
            "app/routers/appointments.py": "from app.models import IdempotencyKey\n",
        },
    )

    assert missing_imports(tmp_path) == []


def test_external_package_is_not_flagged(tmp_path):
    _write(tmp_path, {"app.py": "from fastapi import FastAPI\nfrom sqlalchemy import text\n"})

    assert missing_imports(tmp_path) == []


def test_relative_import_is_not_flagged(tmp_path):
    _write(
        tmp_path,
        {
            "app/__init__.py": "",
            "app/models.py": "X = 1\n",
            "app/routers/__init__.py": "",
            "app/routers/appointments.py": "from .models import Ghost\n",
        },
    )

    assert missing_imports(tmp_path) == []


def test_submodule_import_is_not_flagged(tmp_path):
    """`from app import routers` — это подмодуль, а не пропавшее имя."""
    _write(
        tmp_path,
        {
            "app/__init__.py": "",
            "app/routers/__init__.py": "router = object()\n",
            "app/main.py": "from app import routers\n",
        },
    )

    assert missing_imports(tmp_path) == []


def test_conditional_imports_are_skipped(tmp_path):
    """`try/except ImportError` и `if TYPE_CHECKING:` — опциональные импорты."""
    _write(
        tmp_path,
        {
            "app/__init__.py": "",
            "app/models.py": "X = 1\n",
            "app/main.py": (
                "from typing import TYPE_CHECKING\n\n"
                "try:\n    from app.models import Ghost1\n"
                "except ImportError:\n    Ghost1 = None\n\n"
                "if TYPE_CHECKING:\n    from app.models import Ghost2\n"
            ),
        },
    )

    assert missing_imports(tmp_path) == []


def test_vendored_and_data_dirs_are_skipped(tmp_path):
    _write(
        tmp_path,
        {
            "app/__init__.py": "",
            "app/models.py": "X = 1\n",
            "node_modules/pkg/index.py": "from app.models import Ghost\n",
            "data/seed.py": "from app.models import Ghost\n",
        },
    )

    assert missing_imports(tmp_path) == []


def test_broken_file_does_not_raise(tmp_path):
    _write(
        tmp_path,
        {
            "app/__init__.py": "",
            "app/models.py": "class A:\n    pass\n",
            "app/other.py": "def broken(:\n",
            "app/main.py": "from app.models import Missing\n",
        },
    )

    assert missing_imports(tmp_path) == ["app/main.py -> Missing (нет в app.models)"]


def test_missing_module_is_not_a_gap(tmp_path):
    """Импорт несуществующего локального модуля — другая болезнь, не наше дело."""
    _write(tmp_path, {"app.py": "from app.nope import Ghost\n"})

    assert missing_imports(tmp_path) == []


def test_non_python_workdir_is_empty(tmp_path):
    assert missing_imports(tmp_path / "нет-такого-каталога") == []
    assert import_gaps_block(tmp_path) == ""


def test_top_level_names_collects_public_api():
    import ast

    tree = ast.parse(
        "import os\nfrom json import dumps as d\n\n"
        "CONST = 1\n"
        "class A:\n    def inner(self):\n        local = 2\n"
        "def f():\n    inside = 3\n"
        "if True:\n    GUARDED = 4\n"
    )

    names = top_level_names(tree)

    assert names is not None
    assert {"os", "d", "CONST", "A", "f", "GUARDED"} <= names
    assert "inner" not in names
    assert "inside" not in names
    assert "local" not in names


def test_top_level_names_returns_none_for_star_import():
    import ast

    assert top_level_names(ast.parse("from os.path import *\n")) is None


def test_gaps_block_has_instruction_and_gap(tmp_path):
    _write(
        tmp_path,
        {
            "app/__init__.py": "",
            "app/models.py": "class A:\n    pass\n",
            "app/main.py": "from app.models import IdempotencyKey\n",
        },
    )

    block = import_gaps_block(tmp_path)

    assert "ОТСУТСТВУЮЩИЕ ИМЕНА В ИМПОРТАХ" in block
    assert "IdempotencyKey (нет в app.models)" in block
    assert len(block) <= 700


def test_gaps_block_is_empty_for_clean_project(tmp_path):
    _write(tmp_path, {"app.py": "VALUE = 1\n"})

    assert import_gaps_block(tmp_path) == ""


# --- промпт исполнителя --------------------------------------------------------


def _executor(root: Path, tmp_path: Path) -> TaskExecutor:
    settings = Settings(
        env="test",
        llm_backend="mock",
        gates_dir=str(tmp_path / "gates"),
        workdir_root=str(tmp_path / "projects"),
        checkpoint_db_path=str(tmp_path / "ckpt.sqlite3"),
    )
    settings.ensure_dirs()
    llm = LLMClient(settings)
    executor = TaskExecutor(
        llm, GitService(root), BudgetRouter(llm, mock_fallback=True),
        ProjectState.from_tasks("p1", {"T1": TaskRunState(status="pending")}),
    )
    return executor


def _task(spec: str) -> Task:
    return Task(
        task_id="T1",
        title="Интеграционные тесты",
        description="Покрыть сценарий идемпотентности",
        acceptance_criteria=["тесты зелёные"],
        test_spec=spec,
        estimated_minutes=30,
    )


def test_prompt_lists_missing_required_test_files(tmp_path):
    root = tmp_path / "proj"
    root.mkdir()
    (root / "app.py").write_text("VALUE = 1\n", encoding="utf-8")
    git = GitService(root)
    git.init()
    git.commit_all("init")

    prompt = _executor(root, tmp_path)._build_prompt(
        _task("python -m pytest tests/test_integrations.py")
    )

    assert "ОБЯЗАТЕЛЬНЫЕ ФАЙЛЫ ИЗ test_spec" in prompt
    assert "tests/test_integrations.py" in prompt


def test_prompt_does_not_list_existing_required_files(tmp_path):
    root = tmp_path / "proj"
    root.mkdir()
    (root / "app.py").write_text("VALUE = 1\n", encoding="utf-8")
    (root / "tests").mkdir()
    (root / "tests/test_integrations.py").write_text("def test_x():\n    pass\n", encoding="utf-8")
    git = GitService(root)
    git.init()
    git.commit_all("init")

    prompt = _executor(root, tmp_path)._build_prompt(
        _task("python -m pytest tests/test_integrations.py")
    )

    assert "ОБЯЗАТЕЛЬНЫЕ ФАЙЛЫ ИЗ test_spec" not in prompt


def test_prompt_names_missing_import_symbols(tmp_path):
    root = tmp_path / "proj"
    root.mkdir()
    (root / "app").mkdir()
    (root / "app").joinpath("__init__.py").write_text("", encoding="utf-8")
    (root / "app/models.py").write_text("class Appointment:\n    pass\n", encoding="utf-8")
    (root / "app/routers.py").write_text(
        "from app.models import Appointment, IdempotencyKey\n", encoding="utf-8"
    )
    git = GitService(root)
    git.init()
    git.commit_all("init")

    prompt = _executor(root, tmp_path)._build_prompt(_task("test -f app.py"))

    assert "ОТСУТСТВУЮЩИЕ ИМЕНА В ИМПОРТАХ" in prompt
    assert "IdempotencyKey (нет в app.models)" in prompt


def test_prompt_stays_compact_with_hints(tmp_path):
    root = tmp_path / "proj"
    root.mkdir()
    (root / "app.py").write_text("VALUE = 1\n", encoding="utf-8")
    (root / "app").mkdir()
    (root / "app/models.py").write_text(
        "\n".join(f"def f{i}():\n    return {i}" for i in range(200)), encoding="utf-8"
    )
    (root / "app/use.py").write_text(
        "from app.models import Missing1, Missing2, Missing3, Missing4, Missing5\n",
        encoding="utf-8",
    )
    git = GitService(root)
    git.init()
    git.commit_all("init")

    prompt = _executor(root, tmp_path)._build_prompt(
        _task("test -f tests/test_integrations.py && echo ok")
    )

    assert len(prompt) < 20000
