"""L84: оплата в продукте — заказ, подписка, подписанный вебхук.

Что проверяется:

* что именно считается «продукт продаёт» (`needs_payments`) и что план получает
  требование (orders/subscriptions, Stripe Checkout, подпись вебхука, честный 503);
* что `ensure()` дописывает каркас оплаты, ничего не перетирая, подключает роутер
  к готовому `app/main.py` модели и добавляет зависимость в манифест;
* что сгенерированный каркас **правда работает**: его собственные тесты (подпись
  вебхука, запись заказа один раз, честный 503 без ключей) прогоняются здесь же,
  в отдельном процессе;
* что `check_payments()` видит пропуски (нет провайдера, нет чекаута, нет вебхука,
  вебхук без подписи, нет таблиц заказов, нет теста) и ловит карту в руках продукта;
* что верификатор превращает пропуски в `error` и валит вердикт, а узел
  верификации графа дописывает каркас оплаты до проверки.
"""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

from factory.agents.planner import PlanningCouncil
from factory.agents.verifier import IndependentVerifier
from factory.config import Settings
from factory.domain.idea import Idea, RevenueEstimate
from factory.domain.task import Task, TaskGraph
from factory.domain.verification import VerificationReport
from factory.graph import nodes as nodes_mod
from factory.graph.nodes import GraphDeps, verification_node
from factory.services import app_scaffold
from factory.services.app_scaffold import SCAFFOLD_FILES as AUTH_FILES
from factory.services.permissions import GateRegistry
from factory.services.product_payments import (
    FILES,
    MAIN_TAIL,
    ORDERS_TABLE,
    PAY_FILE,
    PAYMENT_ROUTES,
    ROUTES_FILE,
    SCAFFOLD_FILES,
    SUBSCRIPTIONS_TABLE,
    TEST_FILE,
    check_payments,
    ensure,
    needs_payments,
    plan_line,
    requirements,
)

# ------------------------------------------------------------------- helpers


def _project(tmp_path: Path, name: str = "payprod") -> Path:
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


def _paid_app_idea() -> Idea:
    """Приложение с аккаунтами, подпиской и тарифами: деньги — часть продукта."""
    return _idea(
        "Запись клиентов BarberPro",
        "Приложение для барбершопа: онлайн-запись, кабинет мастера, роли и вход, "
        "подписка для салонов и платные тарифы",
        ["онлайн-запись", "авторизация клиента", "подписка салона", "оплата тарифа"],
    )


def _free_app_idea() -> Idea:
    """Приложение с аккаунтами, но бесплатное: продавать нечего."""
    return _idea(
        "Каталог запчастей",
        "Приложение с поиском по артикулу, личный кабинет и вход, база данных деталей",
        ["поиск по артикулу", "авторизация", "база данных"],
    )


def _landing_idea() -> Idea:
    return _idea(
        "Лендинг кофейни «Утро»",
        "Одностраничная витрина: меню, часы работы и карта проезда",
        ["меню", "часы работы", "карта проезда"],
    )


def _verifier(workdir: Path) -> IndependentVerifier:
    return IndependentVerifier(llm=None, workdir=workdir)


def _scaffolded(tmp_path: Path) -> Path:
    """Продукт с каркасом входа (L83) и каркасом оплаты (L84)."""
    wd = _project(tmp_path)
    app_scaffold.ensure(wd, _paid_app_idea())
    ensure(wd, _paid_app_idea())
    return wd


# ------------------------------------------------------------ что нужно продукту


def test_a_landing_needs_no_payments():
    assert needs_payments(_landing_idea()) is False
    assert needs_payments(None) is False


def test_a_free_app_with_accounts_needs_no_payments():
    assert needs_payments(_free_app_idea()) is False


def test_a_paid_app_needs_payments():
    assert needs_payments(_paid_app_idea()) is True


def test_a_paid_landing_needs_no_payments_because_nobody_pays_it():
    idea = _idea(
        "Лендинг курса",
        "Одностраничная витрина с ценами и кнопкой «купить», без аккаунтов",
        ["цены", "кнопка купить", "часы работы"],
    )
    assert needs_payments(idea) is False


def test_plan_line_names_tables_provider_and_the_signature():
    line = plan_line(_paid_app_idea())

    assert f"таблица {ORDERS_TABLE}" in line
    assert SUBSCRIPTIONS_TABLE in line
    assert "Stripe Checkout" in line
    assert "Stripe-Signature" in line
    assert "HMAC-SHA256" in line
    assert "503" in line
    assert "STRIPE_SECRET_KEY" in line


def test_plan_line_is_empty_for_a_free_app():
    assert plan_line(_free_app_idea()) == ""
    assert plan_line(_landing_idea()) == ""


def test_plan_line_goes_into_the_architect_prompt():
    council = PlanningCouncil(llm=None)  # type: ignore[arg-type]
    prompt = council._architect_prompt(_paid_app_idea(), None, "", None)

    assert "ОПЛАТА (L84)" in prompt
    assert "Stripe-Signature" in prompt


def test_the_architect_prompt_of_a_free_app_says_nothing_about_payments():
    council = PlanningCouncil(llm=None)  # type: ignore[arg-type]
    prompt = council._architect_prompt(_free_app_idea(), None, "", None)

    assert "ОПЛАТА (L84)" not in prompt


def test_requirements_lists_the_mandatory_things():
    items = requirements(_paid_app_idea())

    # Три смысловых пункта, по строке на каждый роут и тест.
    assert len(items) == 3 + len(PAYMENT_ROUTES) + 1
    joined = "\n".join(items)
    assert ORDERS_TABLE in joined and SUBSCRIPTIONS_TABLE in joined
    assert "Stripe-Signature" in joined
    assert "POST /api/payments/checkout" in joined
    assert "POST /api/payments/webhook" in joined
    assert TEST_FILE in joined


def test_requirements_are_empty_for_a_free_app():
    assert requirements(_free_app_idea()) == []


# -------------------------------------------------------------------- каркас


def test_ensure_writes_the_whole_skeleton(tmp_path):
    wd = _project(tmp_path)
    app_scaffold.ensure(wd, _paid_app_idea())

    result = ensure(wd, _paid_app_idea())

    assert result.applicable is True
    assert result.created == list(SCAFFOLD_FILES)
    for rel in SCAFFOLD_FILES:
        assert (wd / rel).is_file()


def test_ensure_does_not_overwrite_what_the_model_wrote(tmp_path):
    wd = _project(tmp_path)
    app_scaffold.ensure(wd, _paid_app_idea())
    own = "# мой собственный биллинг\nSTRIPE_KEY = 'свой'\n"
    _write(wd, PAY_FILE, own)

    result = ensure(wd, _paid_app_idea())

    assert PAY_FILE in result.skipped
    assert PAY_FILE not in result.created
    assert (wd / PAY_FILE).read_text(encoding="utf-8") == own


def test_ensure_wires_the_router_into_the_models_main(tmp_path):
    wd = _project(tmp_path)
    app_scaffold.ensure(wd, _paid_app_idea())

    result = ensure(wd, _paid_app_idea())

    assert result.wired is True
    assert result.needs_manual == ""
    body = (wd / "app/main.py").read_text(encoding="utf-8")
    assert "payment_routes" in body
    assert "include_router" in body


def test_ensure_is_idempotent(tmp_path):
    wd = _scaffolded(tmp_path)
    body_after_first = (wd / "app/main.py").read_text(encoding="utf-8")

    again = ensure(wd, _paid_app_idea())

    assert again.created == []
    assert list(again.skipped) == list(SCAFFOLD_FILES)
    assert again.wired is True
    assert (wd / "app/main.py").read_text(encoding="utf-8") == body_after_first


def test_ensure_declares_httpx_in_the_manifest(tmp_path):
    wd = _project(tmp_path)
    app_scaffold.ensure(wd, _paid_app_idea())

    result = ensure(wd, _paid_app_idea())

    assert any(dep.startswith("httpx") for dep in result.deps)
    manifest = (wd / "requirements.txt").read_text(encoding="utf-8")
    assert "httpx" in manifest


def test_ensure_reports_a_main_that_is_not_fastapi(tmp_path):
    wd = _project(tmp_path)
    _write(wd, "app/main.py", "print('я просто скрипт')\n")

    result = ensure(wd, _paid_app_idea())

    assert result.wired is False
    assert "не похож на приложение" in result.needs_manual


def test_ensure_reports_a_login_that_is_not_the_l83_contract(tmp_path):
    wd = _project(tmp_path)
    _write(wd, "app/main.py", "from fastapi import FastAPI\n\napp = FastAPI()\n")
    _write(wd, "app/legacy.py", "def кто_я(кука):\n    return None\n")

    result = ensure(wd, _paid_app_idea())

    assert result.wired is False
    assert "L83" in result.needs_manual
    assert "user_by_token" in result.needs_manual


def test_ensure_reports_a_missing_main_without_writing_a_foreign_one(tmp_path):
    wd = _project(tmp_path)

    result = ensure(wd, _paid_app_idea())

    assert result.created == list(SCAFFOLD_FILES)
    assert "app/main.py нет" in result.needs_manual
    assert not (wd / "app/main.py").exists()


def test_ensure_does_nothing_for_a_landing(tmp_path):
    wd = _project(tmp_path)

    result = ensure(wd, _landing_idea())

    assert result.applicable is False
    assert result.created == []
    assert not (wd / PAY_FILE).exists()


def test_ensure_on_a_missing_directory_is_quiet(tmp_path):
    result = ensure(tmp_path / "нет-такого", _paid_app_idea())

    assert result.applicable is False
    assert result.created == []


def test_note_names_the_files_and_the_wiring(tmp_path):
    wd = _project(tmp_path)
    app_scaffold.ensure(wd, _paid_app_idea())

    note = ensure(wd, _paid_app_idea()).note()

    assert "создано:" in note
    assert "роутер оплаты подключён" in note
    assert "requirements.txt" in note


def test_note_is_empty_when_payments_are_not_needed(tmp_path):
    assert ensure(_project(tmp_path), _landing_idea()).note() == ""


# ------------------------------------------ сгенерированный каркас правда работает


def test_the_generated_payments_pass_their_own_tests(tmp_path):
    """Главная проверка L84: каркас не «нарисован», а работает.

    Запускаем его собственные тесты в отдельном процессе: подпись вебхука,
    запись заказа ровно один раз, неоплаченная сессия заказом не считается,
    честный 503 без ключей и 401 без входа.
    """
    pytest.importorskip("fastapi")
    wd = _scaffolded(tmp_path)

    run = subprocess.run(
        [sys.executable, "-m", "pytest", "-q", TEST_FILE],
        cwd=str(wd), capture_output=True, text=True, timeout=300,
    )

    assert run.returncode == 0, run.stdout[-2000:] + run.stderr[-2000:]
    assert "passed" in run.stdout


def test_the_generated_webhook_checks_the_signature_safely():
    pay_code = FILES[PAY_FILE]

    assert "compare_digest" in pay_code
    assert "hmac.new" in pay_code
    assert "sha256" in pay_code
    assert "WEBHOOK_TOLERANCE" in pay_code


def test_the_generated_order_is_unique_by_stripe_session():
    pay_code = FILES[PAY_FILE]

    assert "stripe_session_id" in pay_code
    assert "UNIQUE" in pay_code
    assert "PAID_STATUSES" in pay_code
    assert "duplicate" in pay_code


def test_the_generated_code_never_keeps_keys_in_the_source():
    # В тесте каркаса ключ-рыба есть (`whsec_test_secret`) — это фикстура.
    # В самом коде продукта ключей быть не должно: только os.getenv.
    code = FILES[PAY_FILE] + FILES[ROUTES_FILE]

    assert "sk_live" not in code
    assert "sk_test" not in code
    assert "whsec_" not in code
    assert "os.getenv" in FILES[PAY_FILE]


def test_the_generated_routes_are_the_four_payment_routes():
    routes = FILES[ROUTES_FILE]

    assert '/api/payments' in routes
    for _verb, path in (item.split(" ", 1) for item in PAYMENT_ROUTES):
        assert path.split("/api/payments", 1)[1] in routes, path


def test_the_generated_tail_wires_the_router():
    assert "payment_routes" in MAIN_TAIL
    assert "include_router" in MAIN_TAIL


# ------------------------------------------------------------------ проверка


def test_check_payments_is_not_applicable_for_a_landing(tmp_path):
    wd = _project(tmp_path)
    report = check_payments(wd, _landing_idea())
    assert report.applicable is False
    assert report.ok is True
    assert report.as_lines() == ["оплата не требуется (продукт ничего не продаёт)"]


def test_check_payments_on_the_scaffolds_own_product_is_clean(tmp_path):
    wd = _scaffolded(tmp_path)

    report = check_payments(wd, _paid_app_idea())

    assert report.ok is True
    assert report.gaps == []
    assert report.card_data == []
    assert report.has_provider and report.has_checkout
    assert report.has_webhook and report.has_signature
    assert report.has_orders and report.has_tests


def test_both_scaffolds_coexist_cleanly(tmp_path):
    """Каркас оплаты не портит каркас входа: продукт с обоими чист по обеим проверкам."""
    wd = _scaffolded(tmp_path)

    auth = app_scaffold.check_scaffold(wd, _paid_app_idea())
    pay = check_payments(wd, _paid_app_idea())

    assert auth.ok is True, auth.gaps
    assert auth.plaintext == []
    assert pay.ok is True, pay.gaps
    assert pay.card_data == []


def test_payments_are_a_gap_when_only_the_login_scaffold_is_present(tmp_path):
    wd = _project(tmp_path)
    app_scaffold.ensure(wd, _paid_app_idea())

    report = check_payments(wd, _paid_app_idea())

    assert report.ok is False
    assert len(report.gaps) == 5


def test_check_payments_names_every_gap_for_a_button_only_product(tmp_path):
    wd = _project(tmp_path)
    _write(wd, "index.html", "<html><body><button id='pay'>Оплатить</button></body></html>")
    _write(wd, "app.js", "document.getElementById('pay').onclick = () => alert('скоро');")

    report = check_payments(wd, _paid_app_idea())

    assert report.ok is False
    assert len(report.gaps) == 5
    joined = " ".join(report.gaps)
    assert "нет провайдера оплаты" in joined
    assert "нет создания чекаута" in joined
    assert "нет вебхука" in joined
    assert "некуда записать оплату" in joined
    assert "не покрыта тестом" in joined


def test_check_payments_treats_a_webhook_without_a_signature_as_a_gap(tmp_path):
    wd = _project(tmp_path)
    _write(
        wd, "app/billing.py",
        "import stripe\n"
        "def create_checkout():\n"
        "    return stripe.checkout.Session.create()\n"
        "CREATE TABLE orders (id INTEGER PRIMARY KEY, stripe_session_id TEXT UNIQUE)\n"
        "@app.post('/api/payments/webhook')\n"
        "def webhook(payload):\n"
        "    return {'ok': True}\n",
    )
    _write(wd, "tests/test_billing.py", "def test_checkout():\n    assert True\n")

    report = check_payments(wd, _paid_app_idea())

    assert report.has_webhook is True
    assert report.has_signature is False
    assert report.gaps == [
        "вебхук без проверки подписи (Stripe-Signature, HMAC-SHA256): любой "
        "желающий может прислать «оплачено» и получить продукт даром"
    ]


def test_check_payments_accepts_a_product_with_its_own_stripe_code(tmp_path):
    wd = _project(tmp_path)
    _write(
        wd, "app/billing.py",
        "import stripe\n"
        "def create_checkout(user):\n"
        "    return stripe.checkout.Session.create(client_reference_id=user)\n"
        "def handle(payload, signature):\n"
        "    # verify_signature: HMAC-SHA256 по t.payload\n"
        "    return verify_signature(signature, payload)\n"
        "@app.post('/api/payments/webhook')\n"
        "def webhook(payload, signature):\n"
        "    return handle(payload, signature)\n"
        "SCHEMA = 'CREATE TABLE orders (id INTEGER PRIMARY KEY, "
        "stripe_session_id TEXT UNIQUE)'\n",
    )
    _write(wd, "tests/test_billing.py", "def test_webhook_signature():\n    assert True\n")

    report = check_payments(wd, _paid_app_idea())

    assert report.ok is True, report.gaps
    assert report.has_provider and report.has_checkout and report.has_signature
    assert report.has_orders and report.has_tests


def test_check_payments_sees_card_fields_in_the_products_own_form(tmp_path):
    wd = _scaffolded(tmp_path)
    _write(
        wd, "app/legacy_pay.py",
        "FORM = '''<input name=\"card_number\"><input name=\"cvv\">'''\n",
    )

    report = check_payments(wd, _paid_app_idea())

    assert report.card_data == ["app/legacy_pay.py"]
    assert report.ok is False
    assert report.gaps == []


def test_check_payments_does_not_confuse_lifespan_with_a_pan_field(tmp_path):
    wd = _project(tmp_path)
    app_scaffold.ensure(wd, _paid_app_idea())

    report = check_payments(wd, _paid_app_idea())

    assert report.card_data == []


def test_check_payments_does_not_walk_into_node_modules(tmp_path):
    wd = _scaffolded(tmp_path)
    _write(
        wd, "node_modules/stripe/index.js",
        "var card_number = '';\nvar cvv = '';\n",
    )

    report = check_payments(wd, _paid_app_idea())

    assert report.card_data == []


def test_check_payments_does_not_count_the_test_file_as_payment_code(tmp_path):
    wd = _project(tmp_path)
    _write(wd, "tests/test_money.py", "def test_stripe_payment():\n    assert True\n")

    report = check_payments(wd, _paid_app_idea())

    assert report.has_tests is True
    assert report.has_provider is False
    assert report.gaps


def test_report_lines_print_the_answers(tmp_path):
    wd = _scaffolded(tmp_path)

    lines = check_payments(wd, _paid_app_idea()).as_lines()

    assert "провайдер оплаты: да" in lines
    assert "проверка подписи вебхука: да" in lines
    assert not any(line.startswith("пропуск:") for line in lines)


def test_report_as_dict_has_the_flags(tmp_path):
    wd = _scaffolded(tmp_path)

    data = check_payments(wd, _paid_app_idea()).as_dict()

    assert data["applicable"] is True
    assert data["ok"] is True
    assert data["has_checkout"] is True
    assert data["gaps"] == []
    assert data["card_data"] == []


# ------------------------------------------------------------------ верификатор


def test_verifier_fails_a_paid_product_without_payments(tmp_path):
    wd = _project(tmp_path)
    _write(wd, "index.html", "<html><body><button>Оплатить</button></body></html>")
    report = VerificationReport(project_id="p1")

    _verifier(wd)._check_payments(report, _paid_app_idea())

    assert "payments:scaffold" in report.checks_run
    errors = [f for f in report.findings if f.severity == "error"]
    assert errors
    assert all("настоящей оплаты" in f.title for f in errors)
    assert report.compute_verdict().verdict == "failed"


def test_verifier_passes_a_paid_product_with_the_scaffold(tmp_path):
    wd = _scaffolded(tmp_path)
    report = VerificationReport(project_id="p1")

    _verifier(wd)._check_payments(report, _paid_app_idea())

    assert "payments:scaffold" in report.checks_run
    assert report.findings == []


def test_verifier_skips_payments_for_a_free_app(tmp_path):
    wd = _project(tmp_path)
    report = VerificationReport(project_id="p1")

    _verifier(wd)._check_payments(report, _free_app_idea())

    assert "payments:scaffold" not in report.checks_run
    assert report.findings == []


def test_verifier_reports_a_card_in_the_product_as_an_error(tmp_path):
    wd = _scaffolded(tmp_path)
    _write(wd, "app/own_form.py", "CARD_NUMBER = '4242'\nCVV = ''\n")
    report = VerificationReport(project_id="p1")

    _verifier(wd)._check_payments(report, _paid_app_idea())

    card = [f for f in report.findings if "Карта плательщика" in f.title]
    assert len(card) == 1
    assert card[0].severity == "error"
    assert card[0].file == "app/own_form.py"
    assert not [f for f in report.findings if "настоящей оплаты" in f.title]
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


def test_verification_node_scaffolds_payments_before_checking(tmp_path, monkeypatch):
    monkeypatch.setattr(nodes_mod, "IndependentVerifier", _PassVerifier)
    deps = _deps(tmp_path)
    wd = Path(deps.workdir_root) / "p1"
    wd.mkdir(parents=True, exist_ok=True)

    out = verification_node(_state(_paid_app_idea()), deps)

    assert out["payments"]["created"] == list(SCAFFOLD_FILES)
    assert out["payments"]["wired"] is True
    assert (wd / PAY_FILE).is_file()
    assert (wd / ROUTES_FILE).is_file()
    assert (wd / "app/main.py").is_file()
    assert out["scaffold"]["created"] == list(AUTH_FILES)
    assert out["verification_passed"] is True
    assert any("L84 каркас оплаты" in line for line in out["audit_log"])


def test_verification_node_skips_payments_for_a_free_app(tmp_path, monkeypatch):
    monkeypatch.setattr(nodes_mod, "IndependentVerifier", _PassVerifier)
    deps = _deps(tmp_path)
    wd = Path(deps.workdir_root) / "p1"
    wd.mkdir(parents=True, exist_ok=True)

    out = verification_node(_state(_free_app_idea()), deps)

    assert out["payments"]["applicable"] is False
    assert out["payments"]["created"] == []
    assert not (wd / PAY_FILE).exists()
    assert not any("L84 каркас оплаты" in line for line in out["audit_log"])
