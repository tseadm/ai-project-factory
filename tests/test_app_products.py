"""L48: фабрика умеет не только лендинги — приложение (backend/API/БД/тесты).

До L48 промпт архитектора требовал `index.html`/`style.css`/`app.js`,
ограничивал план шестью задачами, а манифест зависимостей не упоминался ни в
планировщике, ни в исполнителе, ни в CI. Здесь фиксируем новый контур:

  * тип продукта определяется детерминированно (витрина vs приложение);
  * план приложения обязан нести каркас, манифест и тесты поведения;
  * исполнитель знает путь `requirements.txt` в test_spec;
  * верификатор не пропускает приложение без тестов.
"""

from __future__ import annotations

from types import SimpleNamespace

from factory.agents.executor import TaskExecutor
from factory.agents.planner import PlanningCouncil
from factory.agents.verifier import IndependentVerifier
from factory.domain.idea import Idea, RevenueEstimate
from factory.domain.task import Task, TaskGraph
from factory.domain.verification import VerificationReport
from factory.services.product_kind import (
    APP,
    LANDING,
    classify,
    detect_product_kind,
    is_app,
)


def _idea(title: str, description: str, features: list[str], target: str = "Малый бизнес") -> Idea:
    return Idea(
        title=title,
        description=description,
        target_market=target,
        revenue_estimate_monthly_usd=RevenueEstimate(low=100, mid=500, high=2000),
        effort_estimate_days=10,
        competition_score=0.3,
        confidence=0.7,
        core_features=features,
    )


def _barberflow_idea() -> Idea:
    """Идея уровня real-11: запись, напоминания, оплата, дашборд."""
    return _idea(
        "BarberFlow AI: автоматизация записи и напоминаний для барбершопов и салонов",
        "SaaS-платформа: онлайн-запись клиентов, напоминания в мессенджерах, "
        "расписание мастеров, учёт клиентов и аналитика для сети салонов",
        [
            "онлайн-запись клиентов",
            "напоминания в WhatsApp и Telegram",
            "интеграция с Google Calendar",
            "оплата депозита через ЮKassa",
            "дашборд загрузки мастеров",
        ],
    )


def _landing_idea() -> Idea:
    return _idea(
        "Лендинг записи в барбершоп",
        "Одностраничный лендинг: секции услуг, отзывы, форма предзаказа на запуск",
        ["секция услуг", "блок отзывов", "форма предзаказа"],
        target="Владельцы барбершопов",
    )


def _graph(tasks: list[tuple[str, str, list[str], str]]) -> TaskGraph:
    return TaskGraph(
        architecture_summary="FastAPI + SQLite",
        tech_stack=["python", "fastapi"],
        tasks=[
            Task(
                task_id=f"T{i}",
                title=title,
                description=description,
                acceptance_criteria=criteria,
                test_spec=spec,
                estimated_minutes=30,
            )
            for i, (title, description, criteria, spec) in enumerate(tasks, start=1)
        ],
    )


def _incomplete_app_plan() -> TaskGraph:
    """План «как для лендинга»: одна продуктовая задача и ни структуры, ни тестов."""
    return _graph([
        (
            "Приём голосовой команды",
            "Записывает задачу голосом и разбирает сущности",
            ["POST /api/voice/command -> 201"],
            "Проверить, что файл app/voice.py создан",
        ),
    ])


def _complete_app_plan() -> TaskGraph:
    return _graph([
        (
            "Каркас приложения",
            "Точка входа app/main.py: app = FastAPI(), init_db(), подключение роутеров",
            ["GET /health -> 200"],
            "test -f app/main.py",
        ),
        (
            "Манифест зависимостей",
            "requirements.txt с точными версиями fastapi, uvicorn, sqlalchemy",
            ["requirements.txt существует"],
            "test -f requirements.txt",
        ),
        (
            "Тесты поведения",
            "tests/test_voice.py: POST /api/voice/command -> 201, напоминания в Telegram",
            ["pytest зелёный"],
            "python3 -m pytest -q tests/test_voice.py",
        ),
    ])


# ------------------------------------------------------------------ тип продукта

def test_barberflow_idea_is_application():
    kind = classify(_barberflow_idea())

    assert kind.kind == APP and kind.is_app
    assert detect_product_kind(_barberflow_idea()) == APP
    assert is_app(_barberflow_idea())
    assert len(kind.app_signals) >= 2, kind.app_signals
    assert "приложение" in kind.reason()


def test_landing_idea_stays_landing():
    kind = classify(_landing_idea())

    assert kind.kind == LANDING
    assert not kind.is_app
    assert not is_app(_landing_idea())
    assert "лендинг" in kind.reason().lower()


def test_missing_idea_is_landing():
    """Без идеи фабрика не выдумывает приложение: поведение по умолчанию прежнее."""
    assert detect_product_kind(None) == LANDING
    assert classify(None).kind == LANDING


# ------------------------------------------------------------------ промпт планировщика

def _architect_prompt(idea: Idea) -> str:
    council = PlanningCouncil(llm=SimpleNamespace())  # type: ignore[arg-type]
    return council._architect_prompt(idea, None, "", None)


def test_app_prompt_requires_backend_tests_and_manifest():
    prompt = _architect_prompt(_barberflow_idea())

    assert "ТИП ПРОДУКТА: ПРИЛОЖЕНИЕ" in prompt
    assert "requirements.txt" in prompt
    assert "app/main.py" in prompt
    assert "python3 -m pytest -q tests/test_" in prompt
    assert "6-12 задач" in prompt
    # прежний лендинговый потолок и Tailwind-запрет приложению не навязываются
    assert "не более 6 задач" not in prompt
    assert "ЗАПРЕЩЕНО требовать классы Tailwind" not in prompt


def test_landing_prompt_keeps_landing_rules():
    prompt = _architect_prompt(_landing_idea())

    assert "ТИП ПРОДУКТА: ОДНОСТРАНИЧНАЯ ВИТРИНА" in prompt
    assert "не более 6 задач" in prompt
    assert "ЗАПРЕЩЕНО требовать классы Tailwind" in prompt
    assert "ТИП ПРОДУКТА: ПРИЛОЖЕНИЕ" not in prompt


def test_structure_gate_flags_plan_without_entrypoint_tests_and_manifest():
    feedback = PlanningCouncil.structure_feedback(_barberflow_idea(), _incomplete_app_plan())

    assert "ПЛАН НЕ СОБИРАЕТ ПРИЛОЖЕНИЕ" in feedback
    assert "requirements.txt" in feedback
    assert "tests/test_" in feedback
    assert "app/main.py" in feedback


def test_structure_gate_accepts_complete_app_plan():
    assert PlanningCouncil.structure_feedback(_barberflow_idea(), _complete_app_plan()) == ""


def test_structure_gate_ignores_landing():
    """Лендингу тесты и манифест не нужны — гейт молчит."""
    assert PlanningCouncil.structure_feedback(_landing_idea(), _incomplete_app_plan()) == ""


def test_structure_gaps_are_hard_blockers_and_worse_rank():
    idea = _barberflow_idea()
    council = PlanningCouncil(llm=SimpleNamespace())  # type: ignore[arg-type]

    blockers = council._hard_blockers(idea, _incomplete_app_plan())
    assert "ПЛАН НЕ СОБИРАЕТ ПРИЛОЖЕНИЕ" in blockers

    bad = council._blocker_rank(idea, _incomplete_app_plan())
    good = council._blocker_rank(idea, _complete_app_plan())
    assert len(bad) == len(good) == 3, "ранжирование осталось трёхмерным"
    assert bad[2] > good[2] == 0, "план без структуры приложения обязан быть хуже"


# ------------------------------------------------------------------ исполнитель

def test_required_paths_knows_manifest_and_entrypoint():
    spec = (
        "test -f requirements.txt && test -f app/main.py "
        "&& python3 -m pytest -q tests/test_api.py"
    )

    assert TaskExecutor._required_paths(spec) == {
        "requirements.txt", "app/main.py", "tests/test_api.py",
    }


def test_executor_app_rules_block_only_for_python_project(tmp_path):
    executor = TaskExecutor.__new__(TaskExecutor)
    executor.git = SimpleNamespace(workdir=tmp_path)

    assert executor._app_rules_block() == "", "лендинг: правил приложения нет"

    (tmp_path / "app").mkdir()
    (tmp_path / "app" / "main.py").write_text("import httpx\n", encoding="utf-8")
    block = executor._app_rules_block()

    assert "ПРИЛОЖЕНИЕ: ПРАВИЛА И ЗАВИСИМОСТИ" in block
    assert "requirements.txt" in block
    assert "httpx" in block, "необъявленный импорт назван до провала тестов"


# ------------------------------------------------------------------ верификатор

class _StubLLM:
    def complete_json(self, *args, **kwargs):  # pragma: no cover - не вызывается
        raise AssertionError("LLM не должен вызываться в этих тестах")


def test_verifier_blocks_application_without_tests(tmp_path):
    workdir = tmp_path / "proj"
    workdir.mkdir()
    (workdir / "app.py").write_text("def value():\n    return 1\n", encoding="utf-8")
    verifier = IndependentVerifier(_StubLLM(), workdir=workdir)
    verifier._run_tests = lambda command="": (5, "")  # type: ignore[assignment]
    report = VerificationReport(project_id="p1")

    verifier._check_functional(report, None, None, APP)

    titles = {f.title: f.severity for f in report.findings}
    assert titles.get("У приложения нет автотестов") == "error"


def test_verifier_tolerates_landing_without_tests(tmp_path):
    workdir = tmp_path / "proj"
    workdir.mkdir()
    verifier = IndependentVerifier(_StubLLM(), workdir=workdir)
    verifier._run_tests = lambda command="": (5, "")  # type: ignore[assignment]
    report = VerificationReport(project_id="p1")

    verifier._check_functional(report, None, None, LANDING)

    titles = {f.title: f.severity for f in report.findings}
    assert titles.get("Тесты не обнаружены") == "info"
    assert "У приложения нет автотестов" not in titles


def test_verify_derives_kind_from_idea(tmp_path):
    """Тип продукта в верификаторе берётся из идеи, а не задаётся вызывающим."""
    workdir = tmp_path / "proj"
    workdir.mkdir()
    verifier = IndependentVerifier(_StubLLM(), workdir=workdir)
    verifier._run_tests = lambda command="": (5, "")  # type: ignore[assignment]

    report = verifier.verify(
        idea=_barberflow_idea(), task_graph=None, project_state=None, design=None,
    )

    assert any(
        f.title == "У приложения нет автотестов" for f in report.findings
    ), [f.title for f in report.findings]
    assert report.verdict == "failed"


def test_verify_landing_idea_has_no_app_finding(tmp_path):
    workdir = tmp_path / "proj"
    workdir.mkdir()
    (workdir / "index.html").write_text(
        "<!doctype html><html><body><h1>Запись</h1></body></html>", encoding="utf-8",
    )
    verifier = IndependentVerifier(_StubLLM(), workdir=workdir)
    verifier._run_tests = lambda command="": (5, "")  # type: ignore[assignment]

    report = verifier.verify(
        idea=_landing_idea(), task_graph=None, project_state=None, design=None,
    )

    assert not any(f.title == "У приложения нет автотестов" for f in report.findings)
