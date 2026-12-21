"""L40: провал `test_spec` показывается модели без шума DeprecationWarning.

Живой замер L39 на real-11 (T8) показал: `python -m pytest -q
tests/test_integrations.py` печатал сотни строк `DeprecationWarning`
(`on_event is deprecated`, `datetime.utcnow()`), и текст ошибки задачи собирался
как ХВОСТ вывода последние 1200 символов. Вся квота досталась предупреждениям, а
настоящие `E   assert True is False` / `E   TypeError: 'client' object is not
callable` остались выше и до модели не дошли. Фильтры L33/L34 уже есть в
[`project_check.py`](src/factory/services/project_check.py) и применяются к
проектному CI и находкам верификатора, но путь `test_spec` исполнителя их не
использовал.
"""

from __future__ import annotations

import subprocess
from pathlib import Path

from factory.agents.executor import TEST_SPEC_DETAIL_CHARS, TaskExecutor
from factory.config import Settings
from factory.domain.state import ProjectState, TaskRunState
from factory.domain.task import Task
from factory.llm import LLMClient
from factory.services.budget_router import BudgetRouter
from factory.services.git_service import GitService

_NOISE_BLOCK = (
    "app/routers/payments.py:42\n"
    "  /projects/real-11/app/routers/payments.py:42: DeprecationWarning: "
    "on_event is deprecated, use lifespan event handlers instead.\n"
    '    @app.on_event("startup")\n'
    "\n"
    "app/models.py:120\n"
    "  /projects/real-11/app/models.py:120: DeprecationWarning: "
    "datetime.datetime.utcnow() is deprecated and scheduled for removal.\n"
    "    created_at = datetime.utcnow()\n"
    "\n"
)

# Так выглядел реальный провал T8: причины падений — в начале, шум — в конце.
_NOISY = (
    "=================================== FAILURES ===================================\n"
    "____________________ test_sync_appointment_without_token _______________________\n"
    "\n"
    "    def test_sync_appointment_without_token(tmp_path):\n"
    ">       ok = sync_appointment(1)\n"
    "E       assert True is False\n"
    "E       +  where True = sync_appointment(1)\n"
    "\n"
    "tests/test_integrations.py:41: AssertionError\n"
    "_______________________ test_callback_idempotent _______________________________\n"
    "\n"
    "    def test_callback_idempotent(tmp_path):\n"
    ">       result = handle_callback({'id': 'x'})\n"
    "E       TypeError: 'client' object is not callable\n"
    "\n"
    "tests/test_integrations.py:60: TypeError\n"
    "=============================== warnings summary ================================\n"
    + _NOISE_BLOCK * 40
    + "-- Docs: https://docs.pytest.org/en/stable/how-to/capture-warnings.html\n"
    "=========================== short test summary info =============================\n"
    "FAILED tests/test_integrations.py::test_sync_appointment_without_token "
    "- assert True is False\n"
    "FAILED tests/test_integrations.py::test_callback_success_sets_deposit_paid "
    "- TypeError: 'client' object is not callable\n"
    "FAILED tests/test_integrations.py::test_callback_idempotent "
    "- TypeError: 'client' object is not callable\n"
    "3 failed, 1 passed, 12 warnings in 1.42s\n"
)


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


def _task(spec: str) -> Task:
    return Task(
        task_id="T8",
        title="Тесты интеграции платежей",
        description="d",
        acceptance_criteria=["тесты зелёные"],
        test_spec=spec,
        estimated_minutes=30,
    )


class _Proc:
    def __init__(self, returncode: int, out: str) -> None:
        self.returncode = returncode
        self.stdout = out
        self.stderr = ""


# ------------------------------------ выжимка из вывода (детерминированно)


def test_detail_keeps_assert_and_failed_lines_without_warning_noise():
    detail = TaskExecutor._spec_detail(_NOISY)

    assert "E       assert True is False" in detail
    assert "TypeError: 'client' object is not callable" in detail
    assert "FAILED tests/test_integrations.py::test_callback_idempotent" in detail
    assert "DeprecationWarning" not in detail
    assert "datetime.utcnow()" not in detail
    assert len(detail) <= TEST_SPEC_DETAIL_CHARS


def test_noise_is_stripped_before_truncation():
    """Без фильтра шум в хвосте съедал всю квоту (реальный провал T8).

    Проверяем именно порядок операций: если сначала обрезать лог, а потом
    фильтровать, заголовок `warnings summary` срезается и шум остаётся.
    """
    noisy_tail = _NOISY[-TEST_SPEC_DETAIL_CHARS:]
    assert "E       assert True is False" not in noisy_tail
    assert "DeprecationWarning" in noisy_tail

    detail = TaskExecutor._spec_detail(_NOISY)
    assert "E       assert True is False" in detail


def test_detail_budget_is_respected():
    huge = _NOISY + "\n".join(
        f"E       RuntimeError: повтор ошибки номер {i}" for i in range(400)
    )

    detail = TaskExecutor._spec_detail(huge)

    assert len(detail) <= TEST_SPEC_DETAIL_CHARS


def test_detail_falls_back_to_tail_for_plain_shell_output():
    """Не pytest: сигнальных строк нет — остаётся хвост очищенного вывода."""
    out = "shell: pattern 'VALUE' not found in app.py\n" * 5

    detail = TaskExecutor._spec_detail(out, 120)

    assert "not found in app.py" in detail
    assert len(detail) <= 120


def test_detail_of_empty_output_is_empty():
    assert TaskExecutor._spec_detail("") == ""


# ------------------------------------ провал test_spec и текст ошибки задачи


def _failing_spec_run(monkeypatch, out: _NOISY) -> None:
    real_run = subprocess.run

    def fake_run(cmd, *args, **kwargs):  # noqa: ANN001, ANN002, ANN003, ANN202
        if isinstance(cmd, str) and "tests/test_integrations.py" in cmd:
            return _Proc(1, out)
        return real_run(cmd, *args, **kwargs)

    monkeypatch.setattr(subprocess, "run", fake_run)


def test_failed_test_spec_error_text_carries_real_reason(monkeypatch, tmp_path):
    root = tmp_path / "proj"
    root.mkdir()
    (root / "app.py").write_text("VALUE = 1\n", encoding="utf-8")
    git = GitService(root)
    git.init()
    executor = _executor(root, tmp_path)
    _failing_spec_run(monkeypatch, _NOISY)

    failure, _notes = executor._verify_written(
        _task("python -m pytest -q tests/test_integrations.py"),
        executor._project_checks(),
    )

    assert failure.startswith("test_spec не проходит")
    assert "assert True is False" in failure
    assert "TypeError: 'client' object is not callable" in failure
    assert "DeprecationWarning" not in failure


def test_retry_prompt_carries_real_reason_not_warnings(monkeypatch, tmp_path):
    """Повторная попытка модели видит причину падения, а не предупреждения."""
    root = tmp_path / "proj"
    root.mkdir()
    (root / "app.py").write_text("VALUE = 1\n", encoding="utf-8")
    git = GitService(root)
    git.init()
    executor = _executor(root, tmp_path)
    _failing_spec_run(monkeypatch, _NOISY)
    task = _task("python -m pytest -q tests/test_integrations.py")

    rc, out = executor._run_test_spec(task.test_spec)
    assert rc == 1
    failure, _notes = executor._verify_written(task, executor._project_checks())
    prompt = executor._retry_prompt("=== ЗАДАЧА ===", out)

    assert "assert True is False" in prompt
    assert "DeprecationWarning" not in prompt
    assert failure.count("DeprecationWarning") == 0
