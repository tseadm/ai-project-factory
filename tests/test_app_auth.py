"""L83: каркас приложения — настоящие БД и вход вместо localStorage.

Что проверяется:

* что именно считается «нужен вход» (`needs_auth`/`needs_db`) и что план
  продукта получает требование (таблицы, хеш пароля, роуты, сессия);
* что `ensure()` дописывает каркас, ничего не перетирая, подключает роутер к
  готовому `app/main.py` модели и добавляет зависимость в манифест;
* что сгенерированный каркас **правда работает**: его собственные тесты
  (регистрация → вход → «кто я» → выход) прогоняются здесь же, в отдельном
  процессе, на временной БД;
* что `check_scaffold()` видит пропуски (нет БД, нет роутов, нет хеша, нет
  сессии, нет теста), ловит пароль открытым текстом и не придирается к
  продукту на готовом провайдере входа;
* что верификатор превращает пропуски в `error` и валит вердикт, а узел
  верификации графа дописывает каркас до проверки.
"""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

from factory.agents.verifier import IndependentVerifier
from factory.config import Settings
from factory.domain.idea import Idea, RevenueEstimate
from factory.domain.task import Task, TaskGraph
from factory.domain.verification import VerificationReport
from factory.graph import nodes as nodes_mod
from factory.graph.nodes import GraphDeps, verification_node
from factory.services import app_scaffold
from factory.services.app_scaffold import (
    AUTH_FILE,
    AUTH_ROUTES,
    DB_FILE,
    MAIN_FILE,
    ROUTES_FILE,
    SCAFFOLD_FILES,
    TEST_FILE,
    check_scaffold,
    ensure,
    needs_auth,
    needs_db,
    plan_line,
    requirements,
)
from factory.services.permissions import GateRegistry

# ------------------------------------------------------------------- helpers


def _project(tmp_path: Path, name: str = "appprod") -> Path:
    wd = tmp_path / name
    wd.mkdir(parents=True, exist_ok=True)
    return wd


def _write(wd: Path, rel: str, text: str) -> Path:
    path = wd / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return path


def _idea(title: str, description: str, features: list[str]) -> Idea:
    return Idea(
        title=title,
        description=description,
        target_market="Малый бизнес",
        revenue_estimate_monthly_usd=RevenueEstimate(low=100, mid=500, high=2000),
        effort_estimate_days=10,
        competition_score=0.3,
        confidence=0.7,
        core_features=features,
    )


def _app_idea() -> Idea:
    """Приложение с аккаунтами: запись клиентов, роли, вход."""
    return _idea(
        "Запись клиентов BarberPro",
        "Приложение для барбершопа: онлайн-запись, кабинет мастера, роли и вход",
        ["онлайн-запись", "авторизация клиента", "роли мастеров", "база клиентов"],
    )


def _app_idea_without_access() -> Idea:
    """Приложение с базой, но без слов про вход и аккаунты."""
    return _idea(
        "Каталог запчастей",
        "Каталог с поиском по артикулу и фильтрами, база данных деталей",
        ["поиск по артикулу", "фильтры", "база данных"],
    )


def _landing_idea() -> Idea:
    return _idea(
        "Лендинг кофейни «Утро»",
        "Одностраничная витрина: меню, часы работы и карта проезда",
        ["меню", "часы работы", "карта проезда"],
    )


def _mobile_idea() -> Idea:
    return _idea(
        "Мобильное приложение тренировок",
        "Мобильное приложение для iOS и Android: тренировки, push-уведомления, офлайн-режим",
        ["тренировки", "push-уведомления", "офлайн-режим"],
    )


def _verifier(workdir: Path) -> IndependentVerifier:
    return IndependentVerifier(llm=None, workdir=workdir)


# ------------------------------------------------------------ что нужно продукту


def test_a_landing_needs_neither_db_nor_auth():
    idea = _landing_idea()
    assert needs_db(idea) is False
    assert needs_auth(idea) is False


def test_an_app_with_accounts_needs_auth_and_db():
    idea = _app_idea()
    assert needs_db(idea) is True
    assert needs_auth(idea) is True


def test_an_app_without_access_words_needs_only_a_db():
    assert needs_db(_app_idea_without_access()) is True
    assert needs_auth(_app_idea_without_access()) is False


def test_a_mobile_product_is_not_an_app_with_a_db():
    assert needs_db(_mobile_idea()) is False
    assert needs_auth(_mobile_idea()) is False


def test_no_idea_means_nothing_is_needed():
    assert needs_db(None) is False
    assert needs_auth(None) is False


def test_plan_line_names_tables_routes_and_the_password_hash():
    line = plan_line(_app_idea())
    for needle in ("users", "sessions", "password_hash", "pbkdf2", "/api/auth/register",
                   "/api/auth/login", "HttpOnly", "DATABASE_URL", "L83"):
        assert needle in line, needle


def test_plan_line_is_empty_for_a_landing():
    assert plan_line(_landing_idea()) == ""


def test_requirements_lists_the_five_mandatory_things():
    items = requirements(_app_idea())
    # Пять смысловых пунктов: таблицы, хеш, сессия, роуты (по строке каждый) и тест.
    assert len(items) == 3 + len(AUTH_ROUTES) + 1
    assert any("users" in item and "sessions" in item for item in items)
    assert any("хеш" in item for item in items)
    assert any("HttpOnly" in item for item in items)
    assert any("test_auth.py" in item for item in items)
    assert all(route in " ".join(items) for route in AUTH_ROUTES)
    assert requirements(_landing_idea()) == []


# --------------------------------------------------------------------- каркас


def test_ensure_writes_the_whole_skeleton(tmp_path):
    wd = _project(tmp_path)
    result = ensure(wd, _app_idea())

    assert result.applicable is True
    assert result.created == list(SCAFFOLD_FILES)
    assert result.skipped == []
    for rel in SCAFFOLD_FILES:
        assert (wd / rel).is_file(), rel
    assert "pbkdf2_hmac" in (wd / AUTH_FILE).read_text(encoding="utf-8")
    assert "/api/auth/register" in (wd / ROUTES_FILE).read_text(encoding="utf-8")
    assert "include_router" in (wd / MAIN_FILE).read_text(encoding="utf-8")


def test_ensure_does_not_overwrite_what_the_model_wrote(tmp_path):
    wd = _project(tmp_path)
    own = '"""Свой db.py модели."""\nDATABASE_URL = "sqlite:///own.db"\n'
    _write(wd, DB_FILE, own)

    result = ensure(wd, _app_idea())

    assert DB_FILE in result.skipped
    assert (wd / DB_FILE).read_text(encoding="utf-8") == own
    assert DB_FILE not in result.created


def test_ensure_wires_the_router_into_the_models_main(tmp_path):
    wd = _project(tmp_path)
    own_main = (
        "from fastapi import FastAPI\n\n"
        "app = FastAPI()\n\n"
        "@app.get('/health')\n"
        "def health():\n"
        "    return {'ok': True}\n"
    )
    _write(wd, MAIN_FILE, own_main)

    result = ensure(wd, _app_idea())

    assert result.wired is True
    assert result.needs_manual == ""
    body = (wd / MAIN_FILE).read_text(encoding="utf-8")
    assert body.startswith("from fastapi import FastAPI")
    assert "app.include_router(_l83_auth_router)" in body
    assert MAIN_FILE in result.skipped  # сам файл модели не перезаписан


def test_ensure_is_idempotent(tmp_path):
    wd = _project(tmp_path)
    ensure(wd, _app_idea())

    second = ensure(wd, _app_idea())

    assert second.created == []
    assert second.skipped == list(SCAFFOLD_FILES)
    assert second.wired is True


def test_ensure_declares_fastapi_in_the_manifest(tmp_path):
    wd = _project(tmp_path)
    result = ensure(wd, _app_idea())

    manifest = (wd / "requirements.txt").read_text(encoding="utf-8")
    assert any(dep.startswith("fastapi==") for dep in result.deps)
    assert "fastapi==" in manifest


def test_ensure_reports_a_main_that_is_not_fastapi(tmp_path):
    wd = _project(tmp_path)
    _write(wd, MAIN_FILE, '"""Скрипт, а не приложение."""\nprint("hello")\n')

    result = ensure(wd, _app_idea())

    assert result.wired is False
    assert "не похож на приложение FastAPI/Flask" in result.needs_manual
    assert "print(" in (wd / MAIN_FILE).read_text(encoding="utf-8")


def test_ensure_does_nothing_for_a_landing(tmp_path):
    wd = _project(tmp_path)
    result = ensure(wd, _landing_idea())

    assert result.applicable is False
    assert result.created == []
    assert not (wd / DB_FILE).exists()
    assert result.note() == ""


def test_ensure_on_a_missing_directory_is_quiet(tmp_path):
    result = ensure(tmp_path / "нет-такого", _app_idea())
    assert result.created == []
    assert result.applicable is False


def test_note_names_the_files_and_the_wiring(tmp_path):
    wd = _project(tmp_path)
    note = ensure(wd, _app_idea()).note()
    assert "создано:" in note
    assert "роутер входа подключён" in note
    assert "requirements.txt" in note


# ------------------------------------------- сгенерированный каркас правда работает


def test_the_generated_scaffold_passes_its_own_tests(tmp_path):
    """Главная проверка L83: каркас не «нарисован», а работает.

    Запускаем его собственные тесты в отдельном процессе: регистрация → вход →
    «кто я» → выход, отказ второму пользователю с той же почтой и хеш пароля.
    """
    pytest.importorskip("fastapi")
    wd = _project(tmp_path)
    ensure(wd, _app_idea())

    run = subprocess.run(
        [sys.executable, "-m", "pytest", "-q", TEST_FILE],
        cwd=str(wd), capture_output=True, text=True, timeout=300,
    )

    assert run.returncode == 0, run.stdout[-2000:] + run.stderr[-2000:]
    assert "passed" in run.stdout


def test_the_generated_scaffold_never_stores_the_password_as_text():
    auth_code = app_scaffold.FILES[AUTH_FILE]
    assert "pbkdf2_hmac" in auth_code
    assert "compare_digest" in auth_code
    assert "password_hash" in app_scaffold.FILES[DB_FILE]


# ------------------------------------------------------------------ проверка


def test_check_scaffold_is_not_applicable_for_a_landing(tmp_path):
    wd = _project(tmp_path)
    report = check_scaffold(wd, _landing_idea())
    assert report.applicable is False
    assert report.ok is True
    assert report.as_lines() == ["вход и БД не требуются (это не приложение с доступом)"]


def test_check_scaffold_on_the_scaffolds_own_product_is_clean(tmp_path):
    wd = _project(tmp_path)
    ensure(wd, _app_idea())

    report = check_scaffold(wd, _app_idea())

    assert report.ok is True
    assert report.gaps == []
    assert report.plaintext == []
    assert report.has_db and report.has_auth and report.has_hash
    assert report.has_session and report.has_auth_tests


def test_check_scaffold_names_every_gap_for_a_localstorage_product(tmp_path):
    wd = _project(tmp_path)
    _write(wd, "index.html", "<html><body><div id='app'></div></body></html>")
    _write(wd, "app.js", "localStorage.setItem('tasks', JSON.stringify([]));")

    report = check_scaffold(wd, _app_idea())

    assert report.ok is False
    assert len(report.gaps) == 5
    joined = " ".join(report.gaps)
    assert "localStorage" in joined
    assert "/api/auth/register" in joined
    assert "pbkdf2" in joined
    assert "сессии" in joined
    assert "не покрыт тестом" in joined


def test_check_scaffold_does_not_count_the_browser_store_as_a_db(tmp_path):
    wd = _project(tmp_path)
    _write(wd, "app.js", "localStorage.setItem('users', JSON.stringify([{password: 'x'}]));")
    report = check_scaffold(wd, _app_idea())
    assert report.has_db is False


def test_check_scaffold_sees_a_plaintext_password(tmp_path):
    wd = _project(tmp_path)
    _write(
        wd, "app/users.py",
        '"""Пользователи."""\n'
        "import sqlite3\n\n"
        "def save(email, password):\n"
        "    conn = sqlite3.connect('app.db')\n"
        "    conn.execute(\n"
        "        'INSERT INTO users (email, password) VALUES (?, ?)', (email, password))\n",
    )

    report = check_scaffold(wd, _app_idea())

    assert report.plaintext == ["app/users.py"]
    assert report.ok is False


def test_check_scaffold_accepts_a_product_on_a_ready_auth_provider(tmp_path):
    wd = _project(tmp_path)
    _write(
        wd, "app/auth_service.py",
        '"""Вход через Supabase."""\n'
        "from fastapi import APIRouter\n"
        "from supabase import create_client\n\n"
        "router = APIRouter()\n"
        "DATABASE_URL = 'postgresql://...'\n\n"
        'def register(email, password):\n'
        '    return create_client().auth.sign_up({"email": email, "password": password})\n\n'
        'def login(email, password):\n'
        '    return create_client().auth.sign_in_with_password({"email": email})\n',
    )
    _write(wd, "tests/test_auth.py", "def test_login():\n    assert sign_in is not None\n")

    report = check_scaffold(wd, _app_idea())

    assert report.external_auth is True
    assert report.gaps == []
    assert "хеш пароля: у провайдера входа" in report.as_lines()


def test_check_scaffold_does_not_walk_into_node_modules(tmp_path):
    wd = _project(tmp_path)
    _write(wd, "node_modules/pkg/auth.py", "pbkdf2 register login APIRouter sessions DATABASE_URL")
    report = check_scaffold(wd, _app_idea())
    assert report.has_db is False
    assert report.has_auth is False


def test_report_lines_print_the_answers(tmp_path):
    wd = _project(tmp_path)
    ensure(wd, _app_idea())
    lines = check_scaffold(wd, _app_idea()).as_lines()

    assert lines[0] == "база: да"
    assert lines[1] == "вход (роуты): да"
    assert lines[2] == "хеш пароля: да"
    assert lines[3] == "сессия: да"
    assert lines[4] == "тест на вход: да"


def test_report_as_dict_has_the_flags(tmp_path):
    wd = _project(tmp_path)
    ensure(wd, _app_idea())
    data = check_scaffold(wd, _app_idea()).as_dict()

    assert data["applicable"] is True
    assert data["ok"] is True
    assert data["has_db"] is True
    assert data["external_auth"] is False
    assert data["gaps"] == []


# ----------------------------------------------------------------- верификатор


def test_verifier_fails_an_app_without_auth(tmp_path):
    wd = _project(tmp_path)
    _write(wd, "index.html", "<html><body><div id='app'></div></body></html>")
    report = VerificationReport(project_id="p")

    _verifier(wd)._check_auth(report, _app_idea())

    assert "auth:scaffold" in report.checks_run
    errors = [f for f in report.findings if f.severity == "error"]
    assert len(errors) == 5
    assert all(f.title == "У приложения нет настоящего входа и БД" for f in errors)
    assert report.compute_verdict().verdict == "failed"


def test_verifier_passes_an_app_with_the_scaffold(tmp_path):
    wd = _project(tmp_path)
    ensure(wd, _app_idea())
    report = VerificationReport(project_id="p")

    _verifier(wd)._check_auth(report, _app_idea())

    assert "auth:scaffold" in report.checks_run
    assert report.findings == []
    assert report.compute_verdict().verdict == "passed"


def test_verifier_skips_auth_for_a_landing(tmp_path):
    wd = _project(tmp_path)
    _write(wd, "index.html", "<html><body>витрина</body></html>")
    report = VerificationReport(project_id="p")

    _verifier(wd)._check_auth(report, _landing_idea())

    assert report.checks_run == []
    assert report.findings == []


def test_verifier_reports_a_plaintext_password_as_an_error(tmp_path):
    wd = _project(tmp_path)
    ensure(wd, _app_idea())
    # Тот, кто «упростил» пароль: пишет его в таблицу как есть.
    _write(
        wd, "app/legacy_users.py",
        "import sqlite3\n\n"
        "def save(email, password):\n"
        "    conn = sqlite3.connect('x.db')\n"
        "    conn.execute(\n"
        "        'INSERT INTO users (email, password) VALUES (?, ?)', (email, password))\n",
    )
    report = VerificationReport(project_id="p")

    _verifier(wd)._check_auth(report, _app_idea())

    plain = [f for f in report.findings if "открытым текстом" in f.title]
    assert len(plain) == 1
    assert plain[0].file == "app/legacy_users.py"
    assert plain[0].severity == "error"
    # Каркас фабрики в том же продукте честный: пропусков входа у него нет.
    assert not [f for f in report.findings if "нет настоящего входа" in f.title]
    assert report.compute_verdict().verdict == "failed"


# ------------------------------------------------------------- узел верификации


def _deps(tmp_path: Path) -> GraphDeps:
    settings = Settings(
        env="test",
        llm_backend="mock",
        gates_dir=str(tmp_path / "gates"),
        workdir_root=str(tmp_path / "projects"),
        checkpoint_db_path=str(tmp_path / "ckpt.sqlite3"),
    )
    settings.ensure_dirs()
    return GraphDeps(
        gates=GateRegistry(settings),
        llm=SimpleNamespace(settings=SimpleNamespace(provider_names=lambda: [])),
        router=None,
        reality=None,
        notion=None,
        notify=SimpleNamespace(notify_gate=lambda *a, **k: None),
        workdir_root=str(settings.workdir_root),
        verification_enabled=True,
        verifier_max_attempts=1,
        autofix_max_rounds=1,
        verifier_agents=1,
        swarm_enabled=False,
        swarm_budget_calls=0,
    )


class _PassVerifier:
    """Верификатор-двойник: всегда «прошло» — проверяем только каркас."""

    def __init__(self, *args, **kwargs):
        pass

    def verify(self, *args, **kwargs) -> VerificationReport:
        return VerificationReport(project_id="p1", verdict="passed", verifier_model="stub")


def _state(idea: Idea) -> dict:
    task = Task(
        task_id="T1",
        title="Каркас приложения",
        description="API продукта",
        acceptance_criteria=["приложение поднимается"],
        test_spec="test -f app/main.py",
        estimated_minutes=30,
    )
    graph = TaskGraph(architecture_summary="FastAPI + SQLite", tech_stack=["python"], tasks=[task])
    return {
        "project_id": "p1",
        "shortlisted": [idea.model_dump()],
        "task_graph": graph.model_dump(),
        "project_state": {"project_id": "p1", "tasks": {"T1": {"status": "done"}}},
        "verification_attempts": 0,
    }


def test_verification_node_scaffolds_before_checking(tmp_path, monkeypatch):
    monkeypatch.setattr(nodes_mod, "IndependentVerifier", _PassVerifier)
    deps = _deps(tmp_path)
    wd = Path(deps.workdir_root) / "p1"
    wd.mkdir(parents=True, exist_ok=True)

    out = verification_node(_state(_app_idea()), deps)

    assert out["scaffold"]["created"] == list(SCAFFOLD_FILES)
    assert (wd / DB_FILE).is_file()
    assert (wd / ROUTES_FILE).is_file()
    assert out["verification_passed"] is True
    assert any("L83 каркас входа" in line for line in out["audit_log"])


def test_verification_node_skips_the_scaffold_for_a_landing(tmp_path, monkeypatch):
    monkeypatch.setattr(nodes_mod, "IndependentVerifier", _PassVerifier)
    deps = _deps(tmp_path)
    wd = Path(deps.workdir_root) / "p1"
    wd.mkdir(parents=True, exist_ok=True)

    out = verification_node(_state(_landing_idea()), deps)

    assert out["scaffold"]["created"] == []
    assert not (wd / DB_FILE).exists()
