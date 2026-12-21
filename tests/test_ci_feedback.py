"""L36 + L37: обратная связь CI с исполнителем.

Живой посев задачи-фикса на real-11 показал два дефекта подряд:

  * **L36** — деталь находки «CI-тесты падают» (и текст ошибки задачи) собирались
    как ХВОСТ лога. Полный вывод pytest — 96 812 символов, последние 1500 —
    обрывок SQL-запроса и строки `FAILED`. Настоящей причины
    (`sqlite3.OperationalError: no such table: appointments`) модель не видела и
    чинила придуманное («поле называется start_time»), ломая рабочие тесты.
  * **L37** — задача-фикс либо принималась «вхолостую» (тот же набор падений =
    «не регрессия», так закрылись шесть задач T19/T22/T25/T28/T34/T37 при
    красном CI), либо её частичный прогресс (6 → 2 → 1 падений) выбрасывался
    откатом как «регрессия».

Решение: деталь CI = сигнальные строки (исключение + список `FAILED`), а для
задачи-фикса (`task.fixes`) число падений — потенциальная функция: меньше
падений — принимаем, столько же или больше — провал.
"""

from __future__ import annotations

from pathlib import Path

from factory.agents.executor import TaskExecutor
from factory.agents.verifier import IndependentVerifier
from factory.config import Settings
from factory.domain.state import ProjectState, TaskRunState
from factory.domain.task import Task
from factory.domain.verification import VerificationReport
from factory.llm import LLMClient
from factory.services.budget_router import BudgetRouter
from factory.services.git_service import GitService
from factory.services.project_check import (
    ProjectCheckResult,
    log_detail,
    run_project_checks,
    signal_lines,
)


class _StubLLM:
    """LLM не нужен: проверяем детерминированные проверки."""

    def complete_json(self, *args, **kwargs):  # pragma: no cover - не вызывается
        raise AssertionError("LLM не должен вызываться в этих тестах")


# --------------------------------------- L36: сигнальные строки лога pytest

_REAL_LOG = (
    "tests/test_analytics.py::test_analytics_summary_endpoint\n"
    "______________________ test_analytics_summary_endpoint ______________________\n"
    "    def test_analytics_summary_endpoint():\n"
    ">       response = client.get('/api/analytics/summary')\n"
    "E       sqlite3.OperationalError: no such table: appointments\n"
    "E       [SQL: SELECT count(*) AS count_1 FROM (SELECT appointments.id AS "
    "appointments_id, appointments.master_id AS appointments_master_id "
    + "x" * 3000
    + ")]\n"
    "E       (Background on this error at: https://sqlalche.me/e/20/e3q8)\n"
    "=========================== short test summary info ============================\n"
    "FAILED tests/test_analytics.py::test_analytics_summary_endpoint - sqlalchemy....\n"
    "FAILED tests/test_analytics.py::test_analytics_upcoming_endpoint - sqlalchemy...\n"
)


def test_signal_lines_keeps_exception_and_failed():
    """Причина падения и список FAILED — в детали; SQL-полотно — нет."""
    out = signal_lines(_REAL_LOG)

    assert "sqlite3.OperationalError: no such table: appointments" in out
    assert "FAILED tests/test_analytics.py::test_analytics_summary_endpoint" in out
    assert "FAILED tests/test_analytics.py::test_analytics_upcoming_endpoint" in out
    assert "[SQL:" not in out
    assert "appointments_master_id" not in out, "SQL-тело выброшено"
    assert len(out) < 1500


def test_signal_lines_keeps_assertion_failures():
    out = signal_lines("E   assert 1 == 2\nE   assert 'a' in 'b'\n")

    assert "assert 1 == 2" in out
    assert "assert 'a' in 'b'" in out


def test_signal_lines_of_non_pytest_log_is_empty():
    """Не-pytest лог не превращается в мусор: сигналов нет — берётся хвост."""
    assert signal_lines("просто текст\nбез ошибок\n") == ""
    tail = log_detail("просто текст\nбез ошибок", 20)
    assert len(tail) <= 20
    assert tail.endswith("без ошибок")


def test_log_detail_prefers_signals_and_respects_limit():
    detail = log_detail(_REAL_LOG, 120)

    assert detail.startswith("E       sqlite3.OperationalError")
    assert len(detail) <= 120


def test_ci_check_detail_carries_real_error(tmp_path):
    """Реальный прогон pytest: причина в детали, а не за границей 1500 символов."""
    root = tmp_path / "proj"
    (root / "tests").mkdir(parents=True)
    (root / "tests" / "test_sql.py").write_text(
        "def test_query():\n"
        "    print('SELECT ' + 'x' * 5000)\n"
        "    raise RuntimeError('no such table: appointments')\n",
        encoding="utf-8",
    )

    result = run_project_checks(root, timeout=180)

    assert not result.ok
    assert "no such table: appointments" in result.detail
    assert "FAILED tests/test_sql.py::test_query" in result.detail


def test_verifier_ci_finding_detail_carries_real_error(monkeypatch, tmp_path):
    """Находка «CI-тесты падают» несёт текст исключения, а не хвост лога."""
    verifier = IndependentVerifier(_StubLLM(), workdir=tmp_path)
    monkeypatch.setattr(verifier, "_run_tests", lambda command="": (1, _REAL_LOG))

    report = VerificationReport(project_id="p1", verdict="passed")
    verifier._check_functional(report, None, None)

    finding = next(f for f in report.findings if f.title == "CI-тесты падают")
    assert "no such table: appointments" in finding.detail
    assert "FAILED tests/test_analytics.py::test_analytics_summary_endpoint" in (
        finding.detail
    )
    assert len(finding.detail) < 1500


# ------------------------------------------- L37: приёмка задачи-фикса по CI


def _executor(tmp_path: Path) -> TaskExecutor:
    root = tmp_path / "proj"
    root.mkdir(exist_ok=True)
    (root / "app.py").write_text("VALUE = 1\n", encoding="utf-8")
    git = GitService(root)
    git.init()
    git.commit_all("init")
    settings = Settings(
        env="test",
        llm_backend="mock",
        gates_dir=str(tmp_path / "gates"),
        workdir_root=str(tmp_path / "projects"),
        checkpoint_db_path=str(tmp_path / "ckpt.sqlite3"),
    )
    settings.ensure_dirs()
    llm = LLMClient(settings)
    return TaskExecutor(
        llm, git, BudgetRouter(llm, mock_fallback=True),
        ProjectState.from_tasks("p1", {"T40": TaskRunState(status="pending")}),
    )


def _ci(failed: tuple[str, ...], detail: str = "лог прогона") -> ProjectCheckResult:
    return ProjectCheckResult(
        ok=not failed, kind="pytest", command="pytest -q",
        returncode=1 if failed else 0, detail=detail, failed=failed,
    )


def _task(*, fixes: str = "") -> Task:
    return Task(
        task_id="T40",
        title="Авто-фикс (раунд 3): CI-тесты падают",
        description="d",
        acceptance_criteria=["готово"],
        test_spec="test -d .",
        estimated_minutes=30,
        fixes=fixes,
    )


def _six() -> tuple[str, ...]:
    return tuple(f"tests/test_analytics.py::test_{i}" for i in range(6))


def test_fix_task_accepts_partial_progress(monkeypatch, tmp_path):
    """Фикс сократил падения 6 → 4 (те же тесты) — правка принимается."""
    executor = _executor(tmp_path)
    monkeypatch.setattr(executor, "_project_checks", lambda: _ci(_six()[:4]))

    failure, notes = executor._verify_written(_task(fixes="T1"), _ci(_six()))

    assert failure == ""
    assert any("частичный прогресс: падений 6 -> 4" in n for n in notes)


def test_fix_task_new_failures_but_fewer_is_accepted(monkeypatch, tmp_path):
    """6 → 2 падений: счётчик — потенциальная функция, принимаем с заметкой."""
    executor = _executor(tmp_path)
    after = ("tests/test_appointments_api.py::test_idempotency", "tests/test_models.py::x")
    monkeypatch.setattr(executor, "_project_checks", lambda: _ci(after))

    failure, notes = executor._verify_written(_task(fixes="T1"), _ci(_six()))

    assert failure == ""
    assert any("падений 6 -> 2" in n for n in notes)
    assert any("задето зелёное" in n for n in notes)


def test_fix_task_without_progress_is_rejected(monkeypatch, tmp_path):
    """Тот же набор падений — «фикс» ничего не сдвинул, это провал."""
    executor = _executor(tmp_path)
    monkeypatch.setattr(executor, "_project_checks", lambda: _ci(_six()))

    failure, notes = executor._verify_written(_task(fixes="T1"), _ci(_six()))

    assert failure.startswith("фикс не сдвинул CI")
    assert "те же 6 падений" in failure
    assert notes == ["test_spec: ok"], "CI-заметок об успехе быть не должно"


def test_fix_task_with_more_failures_is_rejected(monkeypatch, tmp_path):
    executor = _executor(tmp_path)
    after = _six() + ("tests/test_new.py::test_broken",)
    monkeypatch.setattr(executor, "_project_checks", lambda: _ci(after))

    failure, notes = executor._verify_written(_task(fixes="T1"), _ci(_six()))

    assert failure.startswith("падений не меньше, чем было (6 -> 7)")
    assert notes == ["test_spec: ok"], "CI-заметок об успехе быть не должно"


def test_fix_task_that_broke_green_ci_is_rejected(monkeypatch, tmp_path):
    executor = _executor(tmp_path)
    monkeypatch.setattr(executor, "_project_checks", lambda: _ci(_six()[:1]))

    failure, _notes = executor._verify_written(_task(fixes="T1"), _ci(()))

    assert failure.startswith("CI проекта красный")
    assert "no such table" not in failure  # детали не выдумываем


def test_regular_task_with_same_failures_is_not_a_regression(monkeypatch, tmp_path):
    """Обычная задача за чужие падения не отвечает — поведение сохранено."""
    executor = _executor(tmp_path)
    monkeypatch.setattr(executor, "_project_checks", lambda: _ci(_six()))

    failure, notes = executor._verify_written(_task(), _ci(_six()))

    assert failure == ""
    assert any("был красным до задачи" in n for n in notes)


def test_regular_task_with_new_failure_is_a_regression(monkeypatch, tmp_path):
    executor = _executor(tmp_path)
    after = _six() + ("tests/test_new.py::test_broken",)
    monkeypatch.setattr(executor, "_project_checks", lambda: _ci(after))

    failure, _notes = executor._verify_written(_task(), _ci(_six()))

    assert failure.startswith("CI проекта красный")


def test_ci_error_text_carries_signal_lines_not_tail(monkeypatch, tmp_path):
    """В текст ошибки задачи (уходит в промпт ретрая) попадает текст исключения."""
    executor = _executor(tmp_path)
    detail = log_detail(_REAL_LOG, 1500)
    monster = tuple(f"tests/test_analytics.py::test_{i}" for i in range(6)) + (
        "tests/test_z.py::test_new",
    )
    monkeypatch.setattr(executor, "_project_checks", lambda: _ci(monster, detail))

    failure, _notes = executor._verify_written(_task(), _ci(_six()))

    assert "no such table: appointments" in failure
    assert "[SQL:" not in failure
