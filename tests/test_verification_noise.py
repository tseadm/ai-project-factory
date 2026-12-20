"""L33: шум предупреждений в CI и дубли находок по незавершённым задачам.

Живой прогон real-11 показал два дефекта контура верификации:

1. Хвост красного CI (последние 1500 символов) целиком занимала секция
   `warnings summary` от SQLAlchemy (`datetime.utcnow() is deprecated`), а
   строки `FAILED tests/...` оставались выше — в ошибку задачи (T30/T32/T33)
   попадали только предупреждения.
2. `test_spec` прогонялся и для задач в статусе `pending`/`failed`, которых
   исполнитель ещё не касался. Спека проверяет результат, которого нет, поэтому
   она заведомо красная: 8 лишних ошибок «test_spec задачи не проходит» поверх
   уже существующей «Задача T… не завершена» и 8 лишних прогонов pytest.
"""

from __future__ import annotations

from pathlib import Path

from factory.agents.verifier import IndependentVerifier
from factory.domain.state import ProjectState, TaskRunState
from factory.domain.task import Task, TaskGraph
from factory.domain.verification import VerificationReport
from factory.services.project_check import run_project_checks, strip_warning_noise


class _StubLLM:
    """LLM не нужен: проверяем детерминированные проверки."""

    def complete_json(self, *args, **kwargs):  # pragma: no cover - не вызывается
        raise AssertionError("LLM не должен вызываться в этих тестах")


def _verifier(workdir: Path) -> IndependentVerifier:
    return IndependentVerifier(_StubLLM(), workdir=workdir)


def _graph(test_spec: str = "test -f nope.txt") -> TaskGraph:
    return TaskGraph(
        project_id="p1",
        architecture_summary="x",
        tech_stack=["python"],
        tasks=[
            Task(
                task_id="T1",
                title="Задача",
                description="d",
                acceptance_criteria=["файл ok.txt существует"],
                test_spec=test_spec,
                estimated_minutes=30,
            )
        ],
    )


# --------------------------------------------------- фильтр предупреждений

_REAL_PYTEST_TAIL = (
    "=========================== short test summary info ============================\n"
    "FAILED tests/test_analytics.py::test_analytics_summary_endpoint - sqlalchemy.exc.\n"
    "=============================== warnings summary ===============================\n"
    "tests/test_models.py::test_appointment_fields_and_token_unique\n"
    "  /Users/x/miniforge3/lib/python3.12/site-packages/sqlalchemy/sql/schema.py:3627: "
    "DeprecationWarning: datetime.datetime.utcnow() is deprecated\n"
    "    return util.wrap_callable(lambda ctx: fn(), fn)\n"
    "-- Docs: https://docs.pytest.org/en/stable/how-to/capture-warnings.html\n"
    "======================== 1 failed, 4 warnings in 2.10s ========================="
)


def test_warning_section_is_removed_and_failed_line_kept():
    clean = strip_warning_noise(_REAL_PYTEST_TAIL)

    assert "FAILED tests/test_analytics.py::test_analytics_summary_endpoint" in clean
    assert "DeprecationWarning" not in clean
    assert "warnings summary" not in clean
    assert "sqlalchemy/sql/schema.py" not in clean
    assert "-- Docs:" not in clean


def test_strip_is_noop_without_warnings():
    text = "FAILED tests/test_x.py::test_y - AssertionError: 4 == 5\n1 failed in 0.1s"

    assert strip_warning_noise(text) == text


def test_strip_handles_empty_text():
    assert strip_warning_noise("") == ""


def test_bare_warning_lines_outside_section_are_dropped():
    text = (
        "tests/test_a.py::test_b\n"
        "  /usr/lib/py3.12/site-packages/x.py:7: FutureWarning: soon\n"
        "FAILED tests/test_a.py::test_b - AssertionError\n"
    )

    clean = strip_warning_noise(text)

    assert "FutureWarning" not in clean
    assert "FAILED tests/test_a.py::test_b" in clean


def test_real_pytest_failure_detail_shows_failed_not_warnings(tmp_path):
    """Живой прогон: провал с предупреждением — в detail видно FAILED."""
    tests = tmp_path / "tests"
    tests.mkdir()
    (tests / "test_a.py").write_text(
        "import warnings\n"
        "def test_warns():\n"
        "    warnings.warn('utcnow deprecated', DeprecationWarning)\n"
        "def test_fails():\n"
        "    assert False\n",
        encoding="utf-8",
    )

    res = run_project_checks(tmp_path, timeout=120, kinds=["pytest"])

    assert res.ok is False
    assert "FAILED tests/test_a.py::test_fails" in res.detail
    assert "DeprecationWarning" not in res.detail
    assert res.failed == ("tests/test_a.py::test_fails",)


def test_verifier_ci_finding_has_no_warning_noise(tmp_path):
    report = VerificationReport(project_id="p1")
    v = _verifier(tmp_path)
    v._run_tests = lambda command="": (1, _REAL_PYTEST_TAIL)  # type: ignore[assignment]
    v._check_functional(report, None, None)

    ci = [f for f in report.findings if f.title == "CI-тесты падают"]
    assert ci, "находка про красный CI обязана быть"
    assert "FAILED tests/test_analytics.py" in ci[0].detail
    assert "DeprecationWarning" not in ci[0].detail
    assert "DeprecationWarning" not in report.test_log


# ----------------------------------------- test_spec незавершённых задач

def _state(status: str) -> ProjectState:
    return ProjectState(project_id="p1", tasks={"T1": TaskRunState(status=status)})


def test_pending_task_test_spec_is_not_run(tmp_path):
    """pending-задача: спека не проверяется, дубля ошибки нет."""
    report = VerificationReport(project_id="p1")
    v = _verifier(tmp_path)
    v._run_tests = lambda command="": (0, "")  # type: ignore[assignment]
    v._check_functional(report, _graph(), _state("pending"))

    assert "test_spec:T1:skipped-not-done" in report.checks_run
    assert not [f for f in report.findings if "test_spec" in f.title]
    # Настоящая находка про незавершённость остаётся.
    assert [f for f in report.findings if f.title == "Задача T1 не завершена"]


def test_failed_task_test_spec_is_not_run(tmp_path):
    report = VerificationReport(project_id="p1")
    v = _verifier(tmp_path)
    v._run_tests = lambda command="": (0, "")  # type: ignore[assignment]
    v._check_functional(report, _graph(), _state("failed"))

    assert "test_spec:T1:skipped-not-done" in report.checks_run
    assert not [f for f in report.findings if "test_spec" in f.title]


def test_done_task_test_spec_is_still_checked(tmp_path):
    """done-задача: красная спека — настоящая регрессия, находка обязана быть."""
    report = VerificationReport(project_id="p1")
    v = _verifier(tmp_path)
    v._run_tests = lambda command="": (0, "")  # type: ignore[assignment]
    v._check_functional(report, _graph(), _state("done"))

    spec_errors = [f for f in report.findings if "test_spec" in f.title]
    assert len(spec_errors) == 1
    assert spec_errors[0].task_id == "T1"
    assert "test_spec:T1:skipped-not-done" not in report.checks_run


def test_task_without_state_is_still_checked(tmp_path):
    """Без project_state проверка не отключается — иначе потеряли бы контроль."""
    report = VerificationReport(project_id="p1")
    v = _verifier(tmp_path)
    v._run_tests = lambda command="": (0, "")  # type: ignore[assignment]
    v._check_functional(report, _graph(), None)

    assert [f for f in report.findings if "test_spec" in f.title]
