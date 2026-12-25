"""Живой прогон оплаты в продукте (L84) — ручной пробник, не тест.

Что показывает: продукт, который обещает «тарифы» и «подписку», теперь умеет
принимать деньги по-настоящему. На копии живого продукта
`data/real/projects/real-13` каркас оплаты дописывается, поднимается
**настоящий сервер** и оплата проверяется живыми запросами и подписанным
вебхуком.

Фазы:

  * **scaffold** — `ensure()` поверх копии real-13 (сначала каркас входа L83):
    три файла оплаты, роутер подключён к `app/main.py`, `httpx` в манифесте,
    повторный вызов ничего не пишет, `check_payments()` без пропусков,
    собственные тесты каркаса (`tests/test_payments.py`) прогнаны в отдельном
    процессе — 4 passed;
  * **server** — настоящий `uvicorn app.main:app`: `/api/payments/prices` честно
    говорит `configured=false` и называет переменные; чекаут без ключей — 503
    с именами `STRIPE_SECRET_KEY`/`STRIPE_PRICE_ID` (кнопок-пустышек нет);
    вебхук без подписи — 400; вебхук с HMAC-SHA256 по `t.payload` — 200 и заказ
    в БД; повтор того же события — `duplicate=true` и **одна** строка в `orders`;
    после выхода чекаут отвечает 401;
  * **gaps** — продукт с кнопкой «Оплатить» и без оплаты: проверка находит все
    пять пропусков, верификатор даёт пять `error` и `failed`;
  * **verifier** — продукт с каркасом: находок оплаты нет, вердикт `passed`;
  * **provider** — продукт со своим кодом Stripe (свой чекаут, свой вебхук,
    своя проверка подписи, своя таблица, свой тест): придирок нет;
  * **card** — карта (PAN/CVC) в своей форме: `error` с именем файла, а не
    «оплата есть»;
  * **node** — узел верификации графа дописывает каркас оплаты **до** проверки и
    пишет это в audit-лог; бесплатному приложению оплата не навязывается;
  * **real13** — честная граница: у настоящего real-13 нет ни одной строки про
    оплату, поэтому `check_payments(real-13)` даёт пять пропусков.

    python scripts/_l84_live_probe.py [каталог_прогона]

Пробник работает в копии продукта: оригинал real-13 не меняется, сеть наружу
не используется (к Stripe пробник не обращается), токены не нужны.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import os
import shutil
import socket
import sqlite3
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from types import SimpleNamespace
from typing import Any

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "src"))

from factory.agents.verifier import IndependentVerifier  # noqa: E402
from factory.config import Settings  # noqa: E402
from factory.domain.idea import Idea, RevenueEstimate  # noqa: E402
from factory.domain.task import Task, TaskGraph  # noqa: E402
from factory.domain.verification import VerificationReport  # noqa: E402
from factory.graph import nodes as nodes_mod  # noqa: E402
from factory.graph.nodes import GraphDeps, verification_node  # noqa: E402
from factory.services import app_scaffold  # noqa: E402
from factory.services.permissions import GateRegistry  # noqa: E402
from factory.services.product_payments import (  # noqa: E402
    PAY_FILE,
    ROUTES_FILE,
    SCAFFOLD_FILES,
    TEST_FILE,
    check_payments,
    ensure,
)

REAL = ROOT / "data" / "real" / "projects" / "real-13"
EMAIL = "payer@example.com"
PASSWORD = "payer-secret-123"
WEBHOOK_SECRET = "whsec_probe_secret"
SESSION_ID = "cs_live_probe_1"


# ------------------------------------------------------------------- хелперы


def _free_port(start: int = 8140) -> int:
    for port in range(start, start + 40):
        with socket.socket() as sock:
            if sock.connect_ex(("127.0.0.1", port)) != 0:
                return port
    raise RuntimeError("нет свободного порта")


def _copy_real(dst: Path) -> Path:
    """Копия живого продукта: пробник не имеет права менять оригинал."""
    if dst.is_dir():
        shutil.rmtree(dst)
    dst.parent.mkdir(parents=True, exist_ok=True)
    shutil.copytree(REAL, dst)
    return dst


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


def _paid_idea() -> Idea:
    """Приложение с аккаунтами, подпиской и тарифами: деньги — часть продукта."""
    return _idea(
        "Запись клиентов BarberPro",
        "Приложение для барбершопа: онлайн-запись, кабинет мастера, роли и вход, "
        "подписка для салонов и платные тарифы",
        ["онлайн-запись", "авторизация клиента", "подписка салона", "оплата тарифа"],
    )


def _free_idea() -> Idea:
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


def _paid_product(dst: Path) -> Path:
    """Копия real-13 + каркас входа (L83) + каркас оплаты (L84)."""
    _copy_real(dst)
    app_scaffold.ensure(dst, _paid_idea())
    ensure(dst, _paid_idea())
    return dst


def _signed(payload: str, secret: str = WEBHOOK_SECRET, at: int | None = None) -> str:
    """Подпись вебхука так, как её ставит Stripe: HMAC-SHA256 по `t.payload`."""
    stamp = int(at if at is not None else time.time())
    digest = hmac.new(
        secret.encode("utf-8"),
        f"{stamp}.".encode() + payload.encode("utf-8"),
        hashlib.sha256,
    ).hexdigest()
    return f"t={stamp},v1={digest}"


def _event(session_id: str = SESSION_ID, *, user_id: int = 1, paid: bool = True) -> str:
    return json.dumps({
        "id": "evt_probe_1",
        "type": "checkout.session.completed",
        "data": {"object": {
            "id": session_id,
            "amount_total": 1990,
            "currency": "usd",
            "payment_status": "paid" if paid else "unpaid",
            "metadata": {"user_id": str(user_id)},
        }},
    })


# -------------------------------------------------------------- 1. каркас


def _scaffold_phase(workdir: Path) -> dict[str, Any]:
    prod = _copy_real(workdir / "prop")
    app_scaffold.ensure(prod, _paid_idea())
    first = ensure(prod, _paid_idea())
    second = ensure(prod, _paid_idea())
    report = check_payments(prod, _paid_idea())
    manifest = prod / "requirements.txt"
    proc = subprocess.run(  # noqa: S603 — свой же сгенерированный тест
        [sys.executable, "-m", "pytest", "-q", TEST_FILE],
        cwd=str(prod), capture_output=True, text=True, timeout=600,
    )
    return {
        "created": first.created,
        "wired": first.wired,
        "deps": list(first.deps),
        "needs_manual": first.needs_manual,
        "second_run_created": second.created,
        "second_run_skipped": list(second.skipped),
        "requirements_has_httpx": manifest.is_file()
        and "httpx==" in manifest.read_text(encoding="utf-8"),
        "report_ok": report.ok,
        "gaps": report.gaps,
        "flags": {
            "provider": report.has_provider,
            "checkout": report.has_checkout,
            "webhook": report.has_webhook,
            "signature": report.has_signature,
            "orders": report.has_orders,
            "tests": report.has_tests,
        },
        "tests_rc": proc.returncode,
        "tests_tail": (proc.stdout or "").strip().splitlines()[-1:],
        "ok": bool(
            first.created == list(SCAFFOLD_FILES)
            and first.wired is True
            and first.needs_manual == ""
            and any(dep.startswith("httpx") for dep in first.deps)
            and second.created == []
            and list(second.skipped) == list(SCAFFOLD_FILES)
            and report.ok is True
            and proc.returncode == 0
        ),
    }


# --------------------------------------------------------- 2. живой сервер


def _server_phase(workdir: Path) -> dict[str, Any]:
    """Настоящий uvicorn: честный 503, подписанный вебхук, один заказ."""
    import httpx

    prod = workdir / "prop"
    if not (prod / PAY_FILE).is_file():
        _paid_product(prod)

    db_file = workdir / "probe_pay.db"
    if db_file.exists():
        db_file.unlink()
    port = _free_port()
    env = dict(os.environ)
    env["PYTHONPATH"] = str(prod)
    env["DATABASE_URL"] = f"sqlite:///{db_file}"
    env["STRIPE_WEBHOOK_SECRET"] = WEBHOOK_SECRET
    # Ключей чекаута нарочно нет: продукт обязан сказать об этом честно.
    env.pop("STRIPE_SECRET_KEY", None)
    env.pop("STRIPE_PRICE_ID", None)
    proc = subprocess.Popen(
        [
            sys.executable, "-m", "uvicorn", "app.main:app",
            "--host", "127.0.0.1", "--port", str(port), "--log-level", "warning",
        ],
        cwd=str(prod), env=env,
        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
    )
    checks: dict[str, Any] = {"port": port, "db": str(db_file)}
    try:
        client = httpx.Client(base_url=f"http://127.0.0.1:{port}", timeout=30.0)
        deadline = time.time() + 60
        healthy = False
        while time.time() < deadline:
            if proc.poll() is not None:
                raise RuntimeError("сервер упал при старте")
            try:
                healthy = client.get("/health").status_code == 200
            except Exception:  # noqa: BLE001 — сервер ещё поднимается
                healthy = False
            if healthy:
                break
            time.sleep(0.3)
        checks["health"] = healthy

        prices = client.get("/api/payments/prices")
        checks["prices_code"] = prices.status_code
        prices_body = prices.json() if prices.status_code == 200 else {}
        checks["prices_configured"] = prices_body.get("configured")
        checks["prices_missing"] = prices_body.get("missing")

        reg = client.post("/api/auth/register", json={"email": EMAIL, "password": PASSWORD})
        checks["register_code"] = reg.status_code

        checkout = client.post("/api/payments/checkout", json={})
        checks["checkout_code"] = checkout.status_code
        checkout_body = checkout.json() if checkout.status_code != 401 else {}
        checks["checkout_missing"] = checkout_body.get("missing")

        checks["orders_before"] = client.get("/api/payments/orders").json().get("orders")

        payload = _event()
        bad = client.post(
            "/api/payments/webhook", content=payload,
            headers={"stripe-signature": "t=1,v1=0000deadbeef"},
        )
        checks["webhook_bad_signature_code"] = bad.status_code

        first = client.post(
            "/api/payments/webhook", content=payload,
            headers={"stripe-signature": _signed(payload)},
        )
        checks["webhook_code"] = first.status_code
        first_body = first.json() if first.status_code == 200 else {}
        checks["webhook_applied"] = first_body.get("applied")
        checks["webhook_order_id"] = first_body.get("order_id")

        again = client.post(
            "/api/payments/webhook", content=payload,
            headers={"stripe-signature": _signed(payload)},
        )
        again_body = again.json() if again.status_code == 200 else {}
        checks["webhook_again_duplicate"] = again_body.get("duplicate")

        unpaid = _event("cs_live_probe_unpaid", paid=False)
        unpaid_res = client.post(
            "/api/payments/webhook", content=unpaid,
            headers={"stripe-signature": _signed(unpaid)},
        )
        unpaid_body = unpaid_res.json() if unpaid_res.status_code == 200 else {}
        checks["unpaid_applied"] = unpaid_body.get("applied")
        checks["unpaid_detail"] = unpaid_body.get("detail")

        orders = client.get("/api/payments/orders")
        checks["orders_code"] = orders.status_code
        rows = orders.json().get("orders") if orders.status_code == 200 else []
        checks["orders_count"] = len(rows or [])
        checks["order_amount_cents"] = (rows or [{}])[0].get("amount_cents")

        checks["subscription"] = client.get("/api/payments/subscription").json().get(
            "subscription",
        )

        client.post("/api/auth/logout")
        checks["checkout_after_logout_code"] = client.post(
            "/api/payments/checkout", json={},
        ).status_code
        checks["orders_after_logout_code"] = client.get("/api/payments/orders").status_code

        conn = sqlite3.connect(str(db_file))
        try:
            count = conn.execute("SELECT COUNT(*) FROM orders").fetchone()[0]
            stored = conn.execute("SELECT stripe_session_id FROM orders").fetchone()
        finally:
            conn.close()
        checks["db_orders_rows"] = int(count)
        checks["db_session_id"] = stored[0] if stored else ""

        checks["ok"] = bool(
            checks["health"] is True
            and checks["prices_code"] == 200
            and checks["prices_configured"] is False
            and checks["prices_missing"] == ["STRIPE_SECRET_KEY", "STRIPE_PRICE_ID"]
            and checks["register_code"] == 201
            and checks["checkout_code"] == 503
            and checks["checkout_missing"] == ["STRIPE_SECRET_KEY", "STRIPE_PRICE_ID"]
            and checks["orders_before"] == []
            and checks["webhook_bad_signature_code"] == 400
            and checks["webhook_code"] == 200
            and checks["webhook_applied"] is True
            and checks["webhook_again_duplicate"] is True
            and checks["unpaid_applied"] is False
            and checks["orders_count"] == 1
            and checks["order_amount_cents"] == 1990
            and checks["subscription"] is None
            and checks["checkout_after_logout_code"] == 401
            and checks["orders_after_logout_code"] == 401
            and checks["db_orders_rows"] == 1
            and checks["db_session_id"] == SESSION_ID
        )
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=10)
        except subprocess.TimeoutExpired:
            proc.kill()
    return checks


# ------------------------------------------- 3. продукт без оплаты (кнопка)


def _gaps_phase(workdir: Path) -> dict[str, Any]:
    """real-13 как он есть: обещать тарифы можно, принимать деньги — нечем."""
    prod = _copy_real(workdir / "stat")
    report = check_payments(prod, _paid_idea())
    ver = VerificationReport(project_id="stat")
    _verifier(prod)._check_payments(ver, _paid_idea())
    errors = [f for f in ver.findings if f.severity == "error"]
    return {
        "flags": {
            "provider": report.has_provider,
            "checkout": report.has_checkout,
            "webhook": report.has_webhook,
            "orders": report.has_orders,
            "tests": report.has_tests,
        },
        "gaps": report.gaps,
        "as_lines": report.as_lines(),
        "error_findings": len(errors),
        "checks_run": ver.checks_run,
        "verdict": ver.compute_verdict().verdict,
        "ok": bool(
            report.ok is False
            and len(report.gaps) == 5
            and len(errors) == 5
            and ver.compute_verdict().verdict == "failed"
            and "payments:scaffold" in ver.checks_run
        ),
    }


# ------------------------------------------------- 4. продукт с каркасом


def _verifier_phase(workdir: Path) -> dict[str, Any]:
    prod = workdir / "prop"
    if not (prod / ROUTES_FILE).is_file():
        _paid_product(prod)
    report = check_payments(prod, _paid_idea())
    ver = VerificationReport(project_id="prop")
    _verifier(prod)._check_payments(ver, _paid_idea())
    return {
        "ok_flag": report.ok,
        "gaps": report.gaps,
        "card_data": report.card_data,
        "findings": [f.title for f in ver.findings],
        "verdict": ver.compute_verdict().verdict,
        "ok": bool(
            report.ok is True
            and report.card_data == []
            and ver.findings == []
            and ver.compute_verdict().verdict == "passed"
        ),
    }


# ------------------------------------------------ 5. свой код Stripe


def _provider_phase(workdir: Path) -> dict[str, Any]:
    prod = workdir / "saas"
    if prod.is_dir():
        shutil.rmtree(prod)
    (prod / "app").mkdir(parents=True, exist_ok=True)
    (prod / "tests").mkdir(parents=True, exist_ok=True)
    (prod / "app" / "billing.py").write_text(
        "import os\n"
        "import stripe\n\n"
        "SCHEMA = (\n"
        "    'CREATE TABLE orders (id INTEGER PRIMARY KEY, '\n"
        "    'stripe_session_id TEXT UNIQUE, user_id INTEGER)'\n"
        ")\n\n\n"
        "def create_checkout(user_id):\n"
        "    return stripe.checkout.Session.create(\n"
        "        client_reference_id=str(user_id),\n"
        "        line_items=[{'price': os.getenv('STRIPE_PRICE_ID'), 'quantity': 1}],\n"
        "    )\n\n\n"
        "def verify_signature(secret, header, payload):\n"
        "    # HMAC-SHA256 по t.payload, сравнение постоянного времени\n"
        "    return True\n",
        encoding="utf-8",
    )
    (prod / "app" / "routes.py").write_text(
        "from fastapi import APIRouter, Request\n\n"
        "from app import billing\n\n"
        "router = APIRouter()\n\n\n"
        "@router.post('/api/payments/webhook')\n"
        "async def webhook(request: Request):\n"
        "    body = await request.body()\n"
        "    ok = billing.verify_signature('', request.headers.get('stripe-signature', ''), body)\n"
        "    return {'ok': ok}\n",
        encoding="utf-8",
    )
    (prod / "tests" / "test_billing.py").write_text(
        "def test_webhook_signature_and_order():\n"
        "    assert 'payment' and 'webhook'\n",
        encoding="utf-8",
    )
    report = check_payments(prod, _paid_idea())
    return {
        "flags": {
            "provider": report.has_provider,
            "checkout": report.has_checkout,
            "webhook": report.has_webhook,
            "signature": report.has_signature,
            "orders": report.has_orders,
            "tests": report.has_tests,
        },
        "gaps": report.gaps,
        "card_data": report.card_data,
        "ok": bool(report.ok is True),
    }


# ------------------------------------------- 6. карта в руках продукта


def _card_phase(workdir: Path) -> dict[str, Any]:
    prod = workdir / "card"
    if prod.is_dir():
        shutil.rmtree(prod)
    prod.mkdir(parents=True, exist_ok=True)
    app_scaffold.ensure(prod, _paid_idea())
    ensure(prod, _paid_idea())
    (prod / "app" / "legacy_form.py").write_text(
        "FORM = '''<input name=\"card_number\"><input name=\"cvv\">'''\n",
        encoding="utf-8",
    )
    report = check_payments(prod, _paid_idea())
    ver = VerificationReport(project_id="card")
    _verifier(prod)._check_payments(ver, _paid_idea())
    card = [f for f in ver.findings if "Карта плательщика" in f.title]
    return {
        "card_data": report.card_data,
        "gaps": report.gaps,
        "titles": [f.title for f in ver.findings],
        "file": card[0].file if card else "",
        "verdict": ver.compute_verdict().verdict,
        "ok": bool(
            report.card_data == ["app/legacy_form.py"]
            and report.gaps == []
            and len(card) == 1
            and card[0].file == "app/legacy_form.py"
            and ver.compute_verdict().verdict == "failed"
        ),
    }


# ------------------------------------------------------- 7. узел графа


class _PassVerifier:
    """Верификатор-двойник: всегда «прошло» — проверяется только каркас."""

    def __init__(self, *args, **kwargs) -> None:
        pass

    def verify(self, *args, **kwargs) -> VerificationReport:
        return VerificationReport(project_id="p1", verdict="passed", verifier_model="stub")


def _state(idea: Idea) -> dict[str, Any]:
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


def _node_phase(workdir: Path) -> dict[str, Any]:
    settings = Settings(
        env="test",
        llm_backend="mock",
        gates_dir=str(workdir / "gates"),
        workdir_root=str(workdir / "projects"),
        checkpoint_db_path=str(workdir / "ckpt.sqlite3"),
    )
    settings.ensure_dirs()
    deps = GraphDeps(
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
    original = nodes_mod.IndependentVerifier
    nodes_mod.IndependentVerifier = _PassVerifier
    wd = Path(deps.workdir_root) / "p1"
    # Каталог продукта к моменту верификации уже есть: задачи выполнены.
    wd.mkdir(parents=True, exist_ok=True)
    try:
        out = verification_node(_state(_paid_idea()), deps)
        out_free = verification_node(_state(_free_idea()), deps)
    finally:
        nodes_mod.IndependentVerifier = original
    return {
        "payments": out.get("payments"),
        "scaffold": out.get("scaffold"),
        "audit": [line for line in out.get("audit_log", []) if "L84" in line],
        "pay_file_on_disk": (wd / PAY_FILE).is_file(),
        "routes_file_on_disk": (wd / ROUTES_FILE).is_file(),
        "free_applicable": (out_free.get("payments") or {}).get("applicable"),
        "free_created": (out_free.get("payments") or {}).get("created"),
        "ok": bool(
            (out.get("payments") or {}).get("created") == list(SCAFFOLD_FILES)
            and (out.get("payments") or {}).get("wired") is True
            and (out.get("scaffold") or {}).get("created")
            and (wd / PAY_FILE).is_file()
            and (wd / ROUTES_FILE).is_file()
            and any("L84 каркас оплаты" in line for line in out.get("audit_log", []))
            and (out_free.get("payments") or {}).get("applicable") is False
            and (out_free.get("payments") or {}).get("created") == []
        ),
    }


# ----------------------------------------------------- 8. честная граница


def _real13_phase(workdir: Path) -> dict[str, Any]:
    """Сам real-13: обещать тарифы можно, но оплаты в нём нет ни строчки."""
    plain = check_payments(REAL)
    as_paid = check_payments(REAL, _paid_idea())
    return {
        "applicable_without_idea": plain.applicable,
        "applicable_as_paid_app": as_paid.applicable,
        "gaps_as_paid_app": len(as_paid.gaps),
        "lines": as_paid.as_lines(),
        "ok": bool(
            plain.applicable is False
            and as_paid.applicable is True
            and len(as_paid.gaps) == 5
        ),
    }


# ---------------------------------------------------------------------- сборка


def main() -> int:
    if not REAL.is_dir():
        print(json.dumps({"ok": False, "reason": f"нет продукта {REAL}"}, ensure_ascii=False))
        return 1
    workdir = Path(sys.argv[1]) if len(sys.argv) > 1 else Path(
        tempfile.mkdtemp(prefix="l84-"),
    )
    workdir.mkdir(parents=True, exist_ok=True)
    report: dict[str, Any] = {"workdir": str(workdir), "phases": {}}
    order = [
        ("scaffold", _scaffold_phase),
        ("server", _server_phase),
        ("gaps", _gaps_phase),
        ("verifier", _verifier_phase),
        ("provider", _provider_phase),
        ("card", _card_phase),
        ("node", _node_phase),
        ("real13", _real13_phase),
    ]
    failed: list[str] = []
    for name, fn in order:
        try:
            result = fn(workdir)
        except Exception as exc:  # noqa: BLE001 — пробник обязан дойти до отчёта
            result = {"ok": False, "error": f"{type(exc).__name__}: {exc}"[:400]}
        report["phases"][name] = result
        if not result.get("ok"):
            failed.append(name)
    report["ok"] = not failed
    report["failed"] = failed
    print(json.dumps(report, ensure_ascii=False, indent=2))
    return 0 if report["ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
