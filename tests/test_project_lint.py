"""Линт как часть приёмки (L24): ruff включается без конфига проекта + авто-фикс.

Инцидент real-10: в сгенерированном проекте накопилось 111 замечаний линта, но
`_ruff_enabled()` требовал ruff.toml/.ruff.toml/[tool.ruff] — конфига у проекта
нет, поэтому линт молча пропускался и в проектном CI, и в DoD верификатора.
Теперь линт включается по наличию ruff в окружении, а рутинные замечания
(I001/F401/F541/F811/F841) чинит `ruff --fix` до коммита, без участия LLM.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from factory.agents.executor import TaskExecutor
from factory.config import Settings
from factory.domain.state import ProjectState, TaskRunState
from factory.domain.task import Task
from factory.llm import LLMClient
from factory.services import project_check
from factory.services.budget_router import BudgetRouter
from factory.services.git_service import GitService
from factory.services.project_check import (
    autofix_ruff,
    detect_checks,
    run_project_checks,
)

_NEEDS_RUFF = pytest.mark.skipif(
    project_check._ruff_argv() is None, reason="ruff не установлен",
)


def _project(tmp_path: Path) -> Path:
    root = tmp_path / "proj"
    root.mkdir()
    return root


def _executor(workdir: Path, tmp_path: Path) -> TaskExecutor:
    settings = Settings(
        env="test",
        llm_backend="mock",
        gates_dir=str(tmp_path / "gates"),
        workdir_root=str(tmp_path / "projects"),
        checkpoint_db_path=str(tmp_path / "ckpt.sqlite3"),
    )
    settings.ensure_dirs()
    llm = LLMClient(settings)
    router = BudgetRouter(llm, mock_fallback=True)
    state = ProjectState.from_tasks("p1", {"T1": TaskRunState(status="pending")})
    return TaskExecutor(llm, GitService(workdir), router, state)


def _task(spec: str = "") -> Task:
    return Task(
        task_id="T1",
        title="Задача",
        description="d",
        acceptance_criteria=["готово"],
        test_spec=spec,
        estimated_minutes=30,
    )


# ---------------------------------------------------------------- включение линта


@_NEEDS_RUFF
def test_lint_is_enabled_without_project_config(tmp_path):
    """У сгенерированного проекта нет ruff-конфига — линт всё равно обязан работать."""
    root = _project(tmp_path)
    (root / "app.py").write_text("x = 1\n", encoding="utf-8")
    assert not (root / "ruff.toml").exists()
    assert not (root / "pyproject.toml").exists()

    assert "ruff" in detect_checks(root)


def test_without_ruff_lint_is_skipped_not_failed(tmp_path, monkeypatch):
    """Нет ruff в окружении — проверка не применима (пропуск, а не красный CI)."""
    root = _project(tmp_path)
    (root / "app.py").write_text("import os\n\nVALUE = 1\n", encoding="utf-8")
    monkeypatch.setattr(project_check, "_ruff_argv", lambda: None)

    assert "ruff" not in detect_checks(root)


@_NEEDS_RUFF
def test_undefined_name_fails_lint(tmp_path):
    """F821 (undefined name) — настоящая поломка: линт обязан быть красным."""
    root = _project(tmp_path)
    (root / "app.py").write_text(
        "def value():\n    return undefined_thing\n", encoding="utf-8",
    )

    res = run_project_checks(root, kinds=["ruff"])

    assert not res.ok
    assert res.kind == "ruff"
    assert "F821" in res.detail


@_NEEDS_RUFF
def test_unused_import_is_not_a_ci_regression(tmp_path):
    """F401 вне жёсткого набора CI: его чинит авто-фикс, а не блокировка задачи."""
    root = _project(tmp_path)
    (root / "app.py").write_text("import os\n\nVALUE = 1\n", encoding="utf-8")

    res = run_project_checks(root, kinds=["ruff"])

    assert res.ok, res.detail


# ---------------------------------------------------------------- авто-фикс


@_NEEDS_RUFF
def test_autofix_removes_unused_import_and_sorts_imports(tmp_path):
    root = _project(tmp_path)
    (root / "app.py").write_text(
        "import sys\nimport os\n\n\nVALUE = sys.version\n", encoding="utf-8",
    )

    res = autofix_ruff(root)

    assert res.ok
    assert not res.env_issue
    assert res.fixed >= 2  # I001 (порядок импортов) + F401 (лишний импорт)
    text = (root / "app.py").read_text(encoding="utf-8")
    assert "import os" not in text
    assert "import sys" in text
    assert run_project_checks(root, kinds=["ruff"]).ok


@_NEEDS_RUFF
def test_autofix_does_not_touch_unsafe_findings(tmp_path):
    """Авто-фикс чинит только белый список правил: F821 остаётся человеку/CI."""
    root = _project(tmp_path)
    broken = "VALUE = missing_name\n"
    (root / "app.py").write_text(broken, encoding="utf-8")

    res = autofix_ruff(root)

    assert res.fixed == 0
    assert (root / "app.py").read_text(encoding="utf-8") == broken


def test_autofix_without_ruff_is_env_issue(tmp_path, monkeypatch):
    root = _project(tmp_path)
    (root / "app.py").write_text("import os\n\nVALUE = 1\n", encoding="utf-8")
    monkeypatch.setattr(project_check, "_ruff_argv", lambda: None)

    res = autofix_ruff(root)

    assert res.env_issue
    assert res.ok  # авто-фикс никогда не роняет задачу
    assert "import os" in (root / "app.py").read_text(encoding="utf-8")


# ---------------------------------------------------------------- исполнитель


@_NEEDS_RUFF
def test_verify_written_autofixes_lint_before_ci(tmp_path):
    """`_verify_written` чинит рутину линта и пишет об этом в заметки задачи."""
    root = _project(tmp_path)
    (root / "app.py").write_text("VALUE = 1\n", encoding="utf-8")
    git = GitService(root)
    git.init()
    executor = _executor(root, tmp_path)
    baseline = executor._project_checks()

    git.write_files({"app.py": "import os\n\nVALUE = 1\n"})
    failure, notes = executor._verify_written(_task("test -f app.py"), baseline)

    assert failure == ""
    assert any("ruff --fix" in n for n in notes)
    assert "import os" not in (root / "app.py").read_text(encoding="utf-8")


@_NEEDS_RUFF
def test_autofix_of_foreign_module_lands_in_commit(tmp_path):
    """Фикс в чужом модуле (не из `written`) обязан попасть в коммит задачи."""
    root = _project(tmp_path)
    (root / "lib.py").write_text("import os\n\nVALUE = 1\n", encoding="utf-8")
    (root / "app.py").write_text("from lib import VALUE\n", encoding="utf-8")
    git = GitService(root)
    git.init()
    executor = _executor(root, tmp_path)
    baseline = executor._project_checks()

    written = git.write_files({"app.py": "from lib import VALUE\n\nANSWER = VALUE\n"})
    failure, _notes = executor._verify_written(_task("test -f app.py"), baseline)
    assert failure == ""

    commit_paths = list(dict.fromkeys([*written, *git.changed_paths()]))
    assert "lib.py" in commit_paths
    git.commit_all("T1: задача", paths=commit_paths)

    assert git.changed_paths() == []
    assert "import os" not in git._run("show", "HEAD:lib.py")


def test_changed_paths_ignores_untracked(tmp_path):
    root = _project(tmp_path)
    (root / "app.py").write_text("VALUE = 1\n", encoding="utf-8")
    git = GitService(root)
    git.init()
    assert git.changed_paths() == []

    (root / "app.py").write_text("VALUE = 2\n", encoding="utf-8")
    (root / "new.py").write_text("X = 1\n", encoding="utf-8")

    assert git.changed_paths() == ["app.py"]
