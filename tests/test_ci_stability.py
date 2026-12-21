"""L35: вердикт CI не зависит от остаточного состояния рабочего каталога.

Живой прогон real-11: `salon.db` переживал прогоны CI — тесты создавали в нём
таблицы через lifespan приложения и не убирали за собой, поэтому один и тот же
код получал то «49 passed», то шесть падений `tests/test_analytics.py`
(`no such table: appointments`). Фабрика объявляла это регрессией задачи и
сожгла шесть задач-фиксов CI (T19/T22/T25/T28/T34/T37) впустую.

Лечим с трёх сторон:
  * CI идёт по ЗАКОММИЧЕННОМУ дереву — остаточные SQLite-артефакты рабочего
    каталога на время прогона уносятся в сторону;
  * красный pytest подтверждается повтором: «красно → зелёный» = плавающие
    тесты (`flaky`), а не блокирующая находка;
  * исполнителю явно сказано писать изолированные тесты.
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
from factory.services import project_check
from factory.services.budget_router import BudgetRouter
from factory.services.git_service import GitService
from factory.services.project_check import ProjectCheckResult, run_project_checks


class _StubLLM:
    """LLM не нужен: проверяем детерминированные проверки."""

    def complete_json(self, *args, **kwargs):  # pragma: no cover - не вызывается
        raise AssertionError("LLM не должен вызываться в этих тестах")


# ------------------------------------ CI судит закоммиченное дерево (часть A)


def _repo(tmp_path: Path, test_body: str) -> Path:
    """Мини-проект под git: тест зависит от остаточного файла `state.db`."""
    root = tmp_path / "proj"
    (root / "tests").mkdir(parents=True)
    (root / "app.py").write_text("VALUE = 1\n", encoding="utf-8")
    (root / "tests" / "test_app.py").write_text(test_body, encoding="utf-8")
    git = GitService(root)
    git.init()
    git.commit_all("init")
    return root


_DEPENDS_ON_LEFTOVER = (
    "from pathlib import Path\n\n\n"
    "def test_value():\n"
    "    assert not Path('state.db').exists(), 'остаточный файл БД'\n"
)


def test_leftover_state_artifact_does_not_change_ci_verdict(tmp_path):
    """Недокоммиченная локальная БД не должна краснить (или зеленить) CI."""
    root = _repo(tmp_path, _DEPENDS_ON_LEFTOVER)
    assert run_project_checks(root).ok

    (root / "state.db").write_bytes(b"junk")  # остаток от чужого прогона
    fresh = run_project_checks(root)

    assert fresh.kind == "pytest"
    assert fresh.ok, f"остаточный файл БД изменил вердикт CI: {fresh.detail}"
    assert (root / "state.db").read_bytes() == b"junk", "артефакт возвращается на место"


def test_artifact_created_by_tests_does_not_pollute_workdir(tmp_path):
    """То, что насоздавали тесты, в рабочую копию не попадает."""
    root = _repo(
        tmp_path,
        "from pathlib import Path\n\n\n"
        "def test_value():\n"
        "    Path('state.db').write_text('создано тестом', encoding='utf-8')\n",
    )
    (root / "state.db").write_text("исходный", encoding="utf-8")

    run_project_checks(root)

    assert (root / "state.db").read_text(encoding="utf-8") == "исходный"


def test_tracked_database_file_is_not_hidden(tmp_path):
    """Закоммиченная БД — часть продукта: её трогать нельзя."""
    root = tmp_path / "proj"
    (root / "tests").mkdir(parents=True)
    (root / "state.db").write_bytes(b"committed")
    (root / "tests" / "test_app.py").write_text(
        "from pathlib import Path\n\n\n"
        "def test_value():\n"
        "    assert Path('state.db').read_bytes() == b'committed'\n",
        encoding="utf-8",
    )
    git = GitService(root)
    git.init()
    git.commit_all("init")

    assert project_check._untracked_state_files(root) == []
    assert run_project_checks(root).ok


# ------------------------------------------- плавающие тесты (часть B, CI)


def _flaky_monkeypatch(monkeypatch, *results: ProjectCheckResult) -> list[str]:
    calls: list[str] = []

    def fake(workdir, timeout, command):  # noqa: ANN001, ANN202
        calls.append(command)
        return results[min(len(calls) - 1, len(results) - 1)]

    monkeypatch.setattr(project_check, "_run_pytest_once", fake)
    return calls


def _red(detail: str, failed: tuple[str, ...]) -> ProjectCheckResult:
    return ProjectCheckResult(
        ok=False, kind="pytest", command="pytest -q", returncode=1,
        detail=detail, failed=failed,
    )


def test_red_then_green_is_flaky_and_not_blocking(monkeypatch, tmp_path):
    """real-11: один и тот же код — то 6 падений, то 49 passed."""
    calls = _flaky_monkeypatch(
        monkeypatch,
        _red(
            "FAILED tests/test_analytics.py::test_summary - OperationalError",
            ("tests/test_analytics.py::test_summary",),
        ),
        ProjectCheckResult(ok=True, kind="pytest", command="pytest -q", detail="49 passed"),
    )

    result = project_check._check_pytest(tmp_path, 10.0)

    assert len(calls) == 2, "красный CI перепроверяется один раз"
    assert result.ok, "плавающие тесты — не регрессия задачи"
    assert result.flaky
    assert "плавают" in result.detail


def test_confirmed_red_stays_blocking(monkeypatch, tmp_path):
    failed = ("tests/test_analytics.py::test_summary",)
    calls = _flaky_monkeypatch(
        monkeypatch,
        _red("FAILED tests/test_analytics.py::test_summary", failed),
        _red("FAILED tests/test_analytics.py::test_summary", failed),
    )

    result = project_check._check_pytest(tmp_path, 10.0)

    assert len(calls) == 2
    assert not result.ok and not result.flaky
    assert result.failed == failed


def test_unstable_failure_set_is_marked_flaky_but_still_red(monkeypatch, tmp_path):
    calls = _flaky_monkeypatch(
        monkeypatch,
        _red("FAILED tests/test_a.py::test_one", ("tests/test_a.py::test_one",)),
        _red("FAILED tests/test_b.py::test_two", ("tests/test_b.py::test_two",)),
    )

    result = project_check._check_pytest(tmp_path, 10.0)

    assert len(calls) == 2
    assert not result.ok, "тесты падают — находка блокирующая"
    assert result.flaky, "но набор падений не воспроизводится"


def test_transient_env_failure_still_retried_once(monkeypatch, tmp_path):
    calls = _flaky_monkeypatch(
        monkeypatch,
        ProjectCheckResult(
            ok=False, kind="pytest", command="pytest -q", returncode=1,
            detail="sqlite3.OperationalError: disk I/O error",
        ),
        ProjectCheckResult(ok=True, kind="pytest", command="pytest -q", detail="29 passed"),
    )

    result = project_check._check_pytest(tmp_path, 10.0)

    assert len(calls) == 2
    assert result.ok


# ------------------------------------------- плавающий CI в верификаторе


def test_verifier_flaky_ci_is_warning_not_critical(monkeypatch, tmp_path):
    verifier = IndependentVerifier(_StubLLM(), workdir=tmp_path)
    log = (
        "FAILED tests/test_analytics.py::test_analytics_summary_endpoint - "
        "sqlalchemy.exc.OperationalError: no such table: appointments\n"
    )
    runs = iter([(1, log), (0, "49 passed")])
    monkeypatch.setattr(verifier, "_run_tests", lambda command="": next(runs))

    report = VerificationReport(project_id="p1", verdict="passed")
    verifier._check_functional(report, None, None)

    titles = [(f.severity, f.title) for f in report.findings]
    assert ("warning", "CI нестабилен (плавающие тесты)") in titles
    assert ("critical", "CI-тесты падают") not in titles, "не регрессия задачи"
    assert "pytest:flaky" in report.checks_run


def test_verifier_confirmed_red_ci_is_still_critical(monkeypatch, tmp_path):
    verifier = IndependentVerifier(_StubLLM(), workdir=tmp_path)
    log = "FAILED tests/test_analytics.py::test_analytics_summary_endpoint\n"
    monkeypatch.setattr(verifier, "_run_tests", lambda command="": (1, log))

    report = VerificationReport(project_id="p1", verdict="passed")
    verifier._check_functional(report, None, None)

    assert ("critical", "CI-тесты падают") in [
        (f.severity, f.title) for f in report.findings
    ]
    assert "pytest:flaky" not in report.checks_run


# ------------------------------------------- правило изоляции в промпте


def test_executor_prompt_requires_test_isolation(tmp_path):
    root = tmp_path / "proj"
    root.mkdir()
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
    executor = TaskExecutor(
        llm, git, BudgetRouter(llm, mock_fallback=True),
        ProjectState.from_tasks("p1", {"T1": TaskRunState(status="pending")}),
    )
    task = Task(
        task_id="T1",
        title="Эндпоинт аналитики",
        description="d",
        acceptance_criteria=["файл app.py существует"],
        test_spec="test -f app.py",
        estimated_minutes=30,
    )

    prompt = executor._build_prompt(task)

    assert "with TestClient(app) as client" in prompt, "без него lifespan не поднимется"
    assert "tmp_path" in prompt
    assert "drop_all" in prompt
