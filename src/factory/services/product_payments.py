"""Оплата в продукте: заказ, подписка, подписанный вебхук (L84).

L70 научила фабрику продавать свои кредиты, L83 дала продукту настоящих
пользователей. Но продукт, который просит «подписка» или «тарифы», выезжал в
свет с кнопкой «Оплатить» без оплаты: деньги принимать нечем, заказ записать
некуда, а вебхук провайдера некому проверить.

Здесь оплата — часть забега, а не надежда на модель:

* **требование к плану** — `plan_line(idea)` говорит планировщику, какие таблицы
  (`orders`, `subscriptions`), какой провайдер (Stripe Checkout через REST),
  какие переменные окружения и какая подпись вебхука обязательны;
* **каркас, который фабрика пишет сама** — `ensure()` кладёт `app/payments.py`
  (сессия оплаты, проверка `Stripe-Signature`, идемпотентная запись заказа),
  `app/payment_routes.py` (`/api/payments/*`) и `tests/test_payments.py`, а к
  готовому `app/main.py` подключает роутер оплаты. Написанное моделью не
  перетирается;
* **проверка** — `check_payments()` детерминированно отвечает, есть ли в продукте
  провайдер, создание чекаута, вебхук с проверкой подписи, таблицы заказов и
  тест на оплату, и не проходит ли карта через сам продукт; пропуски становятся
  `error` в верификаторе;
* **честная граница** — каркас даёт один провайдер (Stripe) и один сценарий
  «сессия оплаты + подписанный вебхук». Возвраты, счета, налоги, несколько
  тарифов и подписки со сложным периодом — по-прежнему дело продукта.
"""

from __future__ import annotations

import logging
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from factory.domain.idea import Idea
from factory.services import deps_manifest
from factory.services.app_scaffold import needs_auth
from factory.services.product_kind import idea_text

logger = logging.getLogger(__name__)

# Таблицы и роуты, которые каркас считает обязательными для оплаты.
ORDERS_TABLE = "orders"
SUBSCRIPTIONS_TABLE = "subscriptions"
PAYMENT_ROUTES = (
    "POST /api/payments/checkout",
    "POST /api/payments/webhook",
    "GET /api/payments/orders",
    "GET /api/payments/subscription",
)
# Файлы каркаса оплаты: путь в продукте -> содержимое (см. ниже).
PAY_FILE = "app/payments.py"
ROUTES_FILE = "app/payment_routes.py"
TEST_FILE = "tests/test_payments.py"
SCAFFOLD_FILES = (PAY_FILE, ROUTES_FILE, TEST_FILE)

# Признаки того, что продукт уже умеет принимать деньги.
_PAY_RE = re.compile(
    r"оплат|подписк|плат[её]ж|тариф|монетизац|платн(?:ая|ый|ое)\b|"
    r"checkout|billing|payment|subscription|pricing|stripe",
    re.I,
)
# Кто-то уже реализует оплату: провайдер, чекаут, вебхук, таблица заказов.
_PROVIDER_RE = re.compile(
    r"stripe|lemonsqueezy|paddle|yookassa|юkassa|cloudpayments|robokassa",
    re.I,
)
_CHECKOUT_RE = re.compile(
    r"checkout/sessions|checkout\.create|create_checkout|paymentintent|payment_intent",
    re.I,
)
_WEBHOOK_RE = re.compile(r"webhook", re.I)
_SIGNATURE_RE = re.compile(r"stripe-signature|verify_signature|hmac|signature", re.I)
_ORDERS_RE = re.compile(r"orders|subscriptions|payments", re.I)
_APP_TABLES_RE = re.compile(r"create\s+table[^;]*(orders|subscriptions)", re.I)
_TEST_RE = re.compile(r"оплат|payment|checkout|webhook|subscribe", re.I)
# Карта в руках продукта: поля PAN/CVC в своей форме — это PCI, а не «оплата».
# Границы слова обязательны: иначе `pan` ловится внутри `lifespan` FastAPI.
_CARD_RE = re.compile(
    r"card[_-]?number|card[_-]?pan|pan[_-]?number|\bcvv\b|\bcvc\b|"
    r"срок\s+действия\s+карты",
    re.I,
)
_ENTRY_RE = re.compile(r"^\s*app\s*=\s*(?:FastAPI|Flask)\s*\(", re.M)
_WIRED_RE = re.compile(r"payment_routes|/api/payments|include_router\s*\(\s*_?l84", re.I)
# Какие записи входа нужны роутам оплаты (контракт L83).
_AUTH_API_RE = re.compile(r"def\s+user_by_token\s*\(", re.M)
_SKIP_DIRS = frozenset({
    ".git", "node_modules", ".venv", "venv", "__pycache__", "dist", "build", ".next",
})

# --------------------------------------------------------------------- тексты
# Каркас — обычный код продукта: его читают и правят как своё. Поэтому здесь
# нет ни ссылок на фабрику, ни магии: только stdlib + FastAPI + httpx.

_PAY_CODE = '''"""Оплата продукта: Stripe Checkout, вебхук с подписью и свои заказы (L84).

Карту продукт не видит: человек платит на стороне Stripe, а продукт создаёт
ссылку на оплату и подтверждает платёж подписанным вебхуком.

* ключи и цены — только из окружения: `STRIPE_SECRET_KEY`, `STRIPE_PRICE_ID`,
  `STRIPE_WEBHOOK_SECRET`. Нет ключей — `missing()` называет переменные, а
  `/api/payments/checkout` честно отвечает 503: кнопок-пустышек не бывает;
* `verify_signature()` проверяет `Stripe-Signature` (HMAC-SHA256 по `t.payload`)
  и отвергает старую метку — иначе перехваченное тело можно досылать вечно;
* идемпотентность — уникальный `stripe_session_id`: повторная доставка вебхука
  не создаёт второй заказ.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import os
import time

import httpx

from app import db

STRIPE_API = "https://api.stripe.com/v1"
HTTP_TIMEOUT = 15.0
WEBHOOK_TOLERANCE = 300  # 5 минут — рекомендация Stripe
PAID_STATUSES = ("paid", "no_payment_required")
SCHEMA = """
CREATE TABLE IF NOT EXISTS orders (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id INTEGER NOT NULL,
    stripe_session_id TEXT NOT NULL UNIQUE,
    amount_cents INTEGER NOT NULL DEFAULT 0,
    currency TEXT NOT NULL DEFAULT 'usd',
    status TEXT NOT NULL DEFAULT 'paid',
    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
);
CREATE TABLE IF NOT EXISTS subscriptions (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id INTEGER NOT NULL,
    stripe_subscription_id TEXT NOT NULL UNIQUE,
    status TEXT NOT NULL DEFAULT 'active',
    current_period_end TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
);
"""


class PaymentError(RuntimeError):
    """Оплата не создана. Причина — в тексте, ключи в текст не попадают."""


def secret_key() -> str:
    """Секретный ключ провайдера. Наружу не отдаётся ни в ответах, ни в логах."""
    return (os.getenv("STRIPE_SECRET_KEY") or "").strip()


def webhook_secret() -> str:
    """Секрет подписи вебхука: им проверяется, что событие пришло от Stripe."""
    return (os.getenv("STRIPE_WEBHOOK_SECRET") or "").strip()


def price_id() -> str:
    """Идентификатор цены по умолчанию. Цены в коде не хардкодятся."""
    return (os.getenv("STRIPE_PRICE_ID") or "").strip()


def missing() -> list[str]:
    """Каких переменных не хватает для оплаты (имена, без значений)."""
    out: list[str] = []
    if not secret_key():
        out.append("STRIPE_SECRET_KEY")
    if not price_id():
        out.append("STRIPE_PRICE_ID")
    return out


def configured() -> bool:
    """Можно ли принимать оплату: и ключ, и цена на месте."""
    return not missing()


def ensure_tables() -> None:
    """Создать таблицы заказов и подписок. Повторный вызов безопасен."""
    conn = db.connect()
    try:
        conn.executescript(SCHEMA)
        conn.commit()
    finally:
        conn.close()


def parse_signature(header: str) -> tuple[int, list[str]]:
    """Разобрать `Stripe-Signature` (`t=…,v1=…[,v1=…]`): `(метка, подписи)`."""
    timestamp = 0
    signatures: list[str] = []
    for part in str(header or "").split(","):
        key, _, value = part.strip().partition("=")
        if key == "t":
            try:
                timestamp = int(value)
            except ValueError:
                timestamp = 0
        elif key == "v1" and value.strip():
            signatures.append(value.strip())
    return timestamp, signatures


def verify_signature(
    secret: str,
    header: str,
    payload: bytes | str,
    *,
    tolerance: int = WEBHOOK_TOLERANCE,
    now: float | None = None,
) -> bool:
    """Проверить подпись вебхука: HMAC-SHA256 по `t.payload`.

    Пустой секрет, чужая подпись и старая метка отвергаются. Сравнение —
    постоянного времени: по времени ответа подпись не подобрать.
    """
    key = str(secret or "").strip()
    if not key or not header:
        return False
    timestamp, signatures = parse_signature(header)
    if timestamp <= 0 or not signatures:
        return False
    moment = time.time() if now is None else float(now)
    if tolerance > 0 and abs(moment - timestamp) > tolerance:
        return False
    body = payload.encode("utf-8") if isinstance(payload, str) else bytes(payload)
    expected = hmac.new(
        key.encode("utf-8"), f"{timestamp}.".encode() + body, hashlib.sha256,
    ).hexdigest()
    return any(hmac.compare_digest(expected, value) for value in signatures)


def _failure_detail(res) -> str:
    """Причина отказа Stripe: `error.message`, иначе короткий хвост ответа."""
    try:
        data = res.json()
    except Exception:  # noqa: BLE001 — тело может быть не JSON
        data = None
    if isinstance(data, dict):
        err = data.get("error")
        if isinstance(err, dict) and str(err.get("message") or "").strip():
            return str(err.get("message")).strip()[:200]
    return (str(getattr(res, "text", "")) or "")[:200] or "без подробностей"


def create_checkout(
    user_id: int,
    price: str | None = None,
    *,
    mode: str = "payment",
    success_url: str = "",
    cancel_url: str = "",
    client=None,
) -> dict:
    """Создать сессию оплаты и вернуть ссылку. Карту продукт не видит.

    `client` — httpx-совместимый клиент (нужен тестам: сеть в тестах запрещена).
    """
    price_now = str(price or price_id() or "").strip()
    absent = missing()
    if not secret_key() or not price_now:
        raise PaymentError(
            "оплата не подключена: задайте "
            + ", ".join(absent or ["STRIPE_PRICE_ID"])
        )
    form = {
        "mode": "subscription" if mode == "subscription" else "payment",
        "line_items[0][price]": price_now,
        "line_items[0][quantity]": "1",
        "client_reference_id": str(int(user_id)),
        "metadata[user_id]": str(int(user_id)),
    }
    if success_url:
        form["success_url"] = str(success_url)
    if cancel_url:
        form["cancel_url"] = str(cancel_url)
    headers = {"Authorization": f"Bearer {secret_key()}"}
    http = client or httpx.Client(timeout=HTTP_TIMEOUT)
    try:
        res = http.post(f"{STRIPE_API}/checkout/sessions", data=form, headers=headers)
    except Exception as exc:  # noqa: BLE001 — сеть не должна ронять продукт
        raise PaymentError(f"Stripe недоступен: {type(exc).__name__}") from exc
    finally:
        if client is None:
            http.close()
    if res.status_code >= 400:
        raise PaymentError(f"Stripe отказал: {_failure_detail(res)}")
    try:
        data = res.json()
    except ValueError:
        raise PaymentError("Stripe вернул не JSON") from None
    if not isinstance(data, dict):
        raise PaymentError("Stripe вернул неожиданный ответ")
    url = str(data.get("url") or "").strip()
    if not url:
        raise PaymentError("Stripe не вернул ссылку на оплату")
    return {"url": url, "session_id": str(data.get("id") or "")}


def record_event(event: dict, *, now: float | None = None) -> dict:
    """Записать событие провайдера в свои таблицы.

    Повтор того же события не создаёт второй заказ: `stripe_session_id`
    уникален, а неоплаченная сессия заказом не считается.
    """
    ensure_tables()
    kind = str(event.get("type") or "")
    obj = (event.get("data") or {}).get("object") or {}
    if not isinstance(obj, dict):
        return {"applied": False, "duplicate": False, "detail": "событие без объекта"}
    if kind in ("checkout.session.completed", "checkout.session.async_payment_succeeded"):
        session_id = str(obj.get("id") or "").strip()
        if not session_id:
            return {"applied": False, "duplicate": False, "detail": "в событии нет id сессии"}
        status = str(obj.get("payment_status") or "").strip()
        if status not in PAID_STATUSES:
            return {
                "applied": False, "duplicate": False,
                "detail": f"платёж ещё не прошёл (payment_status={status or '—'})",
            }
        rows = db.query("SELECT id FROM orders WHERE stripe_session_id = ?", (session_id,))
        if rows:
            return {"applied": False, "duplicate": True, "order_id": int(rows[0]["id"])}
        meta = obj.get("metadata") or {}
        try:
            user_id = int(str(meta.get("user_id") or 0))
        except (TypeError, ValueError):
            user_id = 0
        order_id = db.execute(
            "INSERT INTO orders (user_id, stripe_session_id, amount_cents, currency, status) "
            "VALUES (?, ?, ?, ?, ?)",
            (
                user_id,
                session_id,
                int(obj.get("amount_total") or 0),
                str(obj.get("currency") or "usd")[:8],
                "paid",
            ),
        )
        return {"applied": True, "duplicate": False, "order_id": order_id}
    if kind in ("customer.subscription.created", "customer.subscription.updated",
                "customer.subscription.deleted"):
        sub_id = str(obj.get("id") or "").strip()
        if not sub_id:
            return {"applied": False, "duplicate": False, "detail": "в событии нет id подписки"}
        meta = obj.get("metadata") or {}
        try:
            user_id = int(str(meta.get("user_id") or 0))
        except (TypeError, ValueError):
            user_id = 0
        status = "canceled" if kind.endswith(".deleted") else str(obj.get("status") or "active")
        period_end = str(obj.get("current_period_end") or "")
        rows = db.query(
            "SELECT id, status FROM subscriptions WHERE stripe_subscription_id = ?",
            (sub_id,),
        )
        if rows:
            db.execute(
                "UPDATE subscriptions SET status = ?, current_period_end = ? WHERE id = ?",
                (status[:32], period_end[:32], int(rows[0]["id"])),
            )
            return {"applied": True, "duplicate": False,
                    "subscription_id": int(rows[0]["id"])}
        sub_row = db.execute(
            "INSERT INTO subscriptions (user_id, stripe_subscription_id, status, "
            "current_period_end) VALUES (?, ?, ?, ?)",
            (user_id, sub_id, status[:32], period_end[:32]),
        )
        return {"applied": True, "duplicate": False, "subscription_id": sub_row}
    return {"applied": False, "duplicate": False,
            "detail": f"событие {kind or '—'} не про оплату"}


def handle_webhook(payload: bytes | str, signature: str, *, now: float | None = None) -> dict:
    """Принять вебхук: сначала подпись, потом запись. Подпись не сошлась — отказ."""
    secret = webhook_secret()
    if not secret:
        return {"ok": False, "detail": "STRIPE_WEBHOOK_SECRET не задан — подпись проверить нечем"}
    if not verify_signature(secret, signature, payload, now=now):
        return {"ok": False, "detail": "подпись вебхука не сошлась"}
    body = payload.decode("utf-8", "replace") if isinstance(payload, bytes) else str(payload)
    try:
        event = json.loads(body)
    except ValueError:
        return {"ok": False, "detail": "тело вебхука не JSON"}
    if not isinstance(event, dict):
        return {"ok": False, "detail": "вебхук без события"}
    result = record_event(event, now=now)
    result["ok"] = True
    result["event"] = str(event.get("type") or "")
    return result


def orders_of(user_id: int) -> list[dict]:
    """Заказы пользователя: что и когда он оплатил."""
    ensure_tables()
    return db.query(
        "SELECT id, amount_cents, currency, status, created_at FROM orders "
        "WHERE user_id = ? ORDER BY id DESC",
        (int(user_id),),
    )


def subscription_of(user_id: int) -> dict | None:
    """Последняя подписка пользователя или None."""
    ensure_tables()
    rows = db.query(
        "SELECT stripe_subscription_id, status, current_period_end FROM subscriptions "
        "WHERE user_id = ? ORDER BY id DESC LIMIT 1",
        (int(user_id),),
    )
    return rows[0] if rows else None
'''

_ROUTES_CODE = '''"""Роуты оплаты продукта (L84): /api/payments/*.

Деньги идут через провайдера: продукт создаёт ссылку на оплату и принимает
подписанный вебхук. Без ключей чекаут честно отвечает 503 и называет
переменные окружения — кнопок-пустышек не бывает.
"""

from __future__ import annotations

from fastapi import APIRouter, Body, HTTPException, Request
from fastapi.responses import JSONResponse

from app import auth, payments
from app.auth_routes import SESSION_COOKIE

router = APIRouter(prefix="/api/payments", tags=["payments"])


def _user(request: Request) -> dict:
    """Кто платит: только вошедший пользователь (иначе 401)."""
    user = auth.user_by_token(request.cookies.get(SESSION_COOKIE, ""))
    if user is None:
        raise HTTPException(status_code=401, detail="нужен вход")
    return user


@router.get("/prices")
def prices() -> dict:
    """Что можно купить и настроена ли оплата (без ключей — честно)."""
    return {
        "configured": payments.configured(),
        "missing": payments.missing(),
        "price_id": payments.price_id(),
        "statuses": list(payments.PAID_STATUSES),
    }


@router.post("/checkout")
def checkout(
    request: Request,
    price: str = Body("", embed=True),
    mode: str = Body("payment", embed=True),
) -> JSONResponse:
    """Создать ссылку на оплату. Нет ключей — 503 и имена переменных."""
    user = _user(request)
    absent = payments.missing()
    if absent or (not price and not payments.price_id()):
        return JSONResponse(
            status_code=503,
            content={
                "detail": "оплата не подключена",
                "missing": absent or ["STRIPE_PRICE_ID"],
            },
        )
    try:
        session = payments.create_checkout(user["id"], price or None, mode=mode)
    except payments.PaymentError as exc:
        return JSONResponse(status_code=502, content={"detail": str(exc)})
    return JSONResponse(content={
        "checkout_url": session["url"],
        "session_id": session["session_id"],
    })


@router.post("/webhook")
async def webhook(request: Request) -> JSONResponse:
    """Вебхук провайдера: без верной подписи — 400, иначе заказ записан."""
    body = await request.body()
    result = payments.handle_webhook(body, request.headers.get("stripe-signature", ""))
    return JSONResponse(status_code=200 if result.get("ok") else 400, content=result)


@router.get("/orders")
def orders(request: Request) -> dict:
    """Заказы вошедшего пользователя."""
    user = _user(request)
    return {"orders": payments.orders_of(user["id"])}


@router.get("/subscription")
def subscription(request: Request) -> dict:
    """Подписка вошедшего пользователя (или None)."""
    user = _user(request)
    return {"subscription": payments.subscription_of(user["id"])}
'''

_TEST_CODE = '''"""Оплата продукта (L84): подпись вебхука, заказ, повтор, честный 503.

Тест изолирован: своя временная БД на прогон, сеть не нужна.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from fastapi.testclient import TestClient  # noqa: E402

from app import payments  # noqa: E402
from app.main import app  # noqa: E402

SECRET = "whsec_test_secret"
EMAIL = "payer@example.com"
PASSWORD = "payer-secret-123"


def _signed(payload: str, secret: str = SECRET, at: int | None = None) -> str:
    """Подпись вебхука так, как её ставит Stripe: HMAC-SHA256 по `t.payload`."""
    stamp = int(at if at is not None else time.time())
    digest = hmac.new(
        secret.encode("utf-8"), f"{stamp}.".encode() + payload.encode("utf-8"), hashlib.sha256,
    ).hexdigest()
    return f"t={stamp},v1={digest}"


def _event(session_id: str = "cs_test_a1b2c3d4", *, user_id: int = 1, paid: bool = True) -> str:
    return json.dumps({
        "id": "evt_1",
        "type": "checkout.session.completed",
        "data": {"object": {
            "id": session_id,
            "amount_total": 1990,
            "currency": "usd",
            "payment_status": "paid" if paid else "unpaid",
            "metadata": {"user_id": str(user_id)},
        }},
    })


def test_signature_is_checked_and_old_stamp_is_refused():
    payload = _event()
    now = time.time()
    header = _signed(payload, at=int(now))
    assert payments.verify_signature(SECRET, header, payload, now=now) is True
    assert payments.verify_signature(SECRET, header, payload + " ", now=now) is False
    assert payments.verify_signature("другой_секрет", header, payload, now=now) is False
    assert payments.verify_signature(SECRET, header, payload, now=now + 3600) is False
    assert payments.verify_signature("", header, payload, now=now) is False
    assert payments.verify_signature(SECRET, "", payload, now=now) is False


def test_webhook_records_the_order_once(tmp_path, monkeypatch):
    monkeypatch.setenv("DATABASE_URL", f"sqlite:///{tmp_path / 'pay.db'}")
    monkeypatch.setenv("STRIPE_WEBHOOK_SECRET", SECRET)
    payload = _event()
    with TestClient(app) as client:
        first = client.post(
            "/api/payments/webhook", content=payload,
            headers={"stripe-signature": _signed(payload)},
        )
        assert first.status_code == 200
        assert first.json()["applied"] is True
        again = client.post(
            "/api/payments/webhook", content=payload,
            headers={"stripe-signature": _signed(payload)},
        )
        assert again.status_code == 200
        assert again.json()["duplicate"] is True
        bad = client.post(
            "/api/payments/webhook", content=payload,
            headers={"stripe-signature": "t=1,v1=0000deadbeef"},
        )
        assert bad.status_code == 400
    rows = payments.orders_of(1)
    assert len(rows) == 1
    assert rows[0]["amount_cents"] == 1990
    assert rows[0]["status"] == "paid"


def test_unpaid_session_is_not_an_order(tmp_path, monkeypatch):
    monkeypatch.setenv("DATABASE_URL", f"sqlite:///{tmp_path / 'pay.db'}")
    monkeypatch.setenv("STRIPE_WEBHOOK_SECRET", SECRET)
    payload = _event("cs_test_unpaid1", paid=False)
    result = payments.handle_webhook(payload, _signed(payload))
    assert result["ok"] is True
    assert result["applied"] is False
    assert payments.orders_of(1) == []


def test_checkout_needs_login_and_is_honest_without_keys(tmp_path, monkeypatch):
    monkeypatch.setenv("DATABASE_URL", f"sqlite:///{tmp_path / 'pay.db'}")
    monkeypatch.delenv("STRIPE_SECRET_KEY", raising=False)
    monkeypatch.delenv("STRIPE_PRICE_ID", raising=False)
    with TestClient(app) as client:
        assert client.post("/api/payments/checkout", json={}).status_code == 401
        created = client.post(
            "/api/auth/register", json={"email": EMAIL, "password": PASSWORD},
        )
        assert created.status_code == 201
        res = client.post("/api/payments/checkout", json={})
        assert res.status_code == 503
        assert "STRIPE_SECRET_KEY" in res.json()["missing"]
        assert client.get("/api/payments/orders").json()["orders"] == []
        assert client.get("/api/payments/subscription").json()["subscription"] is None
'''

# Что дописывается к существующему `app/main.py` модели: подключение роутера оплаты.
MAIN_TAIL = '''

# --- L84: оплата продукта (дописано фабрикой; правьте как обычный код) ---
from app.payment_routes import router as _l84_payments_router  # noqa: E402

app.include_router(_l84_payments_router)
'''

FILES: dict[str, str] = {
    PAY_FILE: _PAY_CODE,
    ROUTES_FILE: _ROUTES_CODE,
    TEST_FILE: _TEST_CODE,
}


# ---------------------------------------------------------- что нужно продукту


def needs_payments(idea: Idea | None) -> bool:
    """Нужна ли продукту оплата.

    Платящий продукт — всегда с аккаунтами: кто-то должен быть плательщиком.
    Поэтому оплату требуем только у приложения со входом (L83) и только если в
    идее есть деньги: «оплата», «подписка», «тариф», «монетизация».
    """
    if not needs_auth(idea):
        return False
    return bool(_PAY_RE.search(idea_text(idea).lower()))


def plan_line(idea: Idea | None) -> str:
    """Строка для промпта планировщика (L84): что обязательно для оплаты.

    Пустая, если продукту оплата не нужна: витрине и «бесплатному» приложению
    таблицы заказов и вебхук ни к чему, и путать план незачем.
    """
    if not needs_payments(idea):
        return ""
    return (
        "ОПЛАТА (L84): продукт принимает деньги через провайдера (Stripe Checkout), "
        "карта через продукт не проходит. Обязательно в плане и в коде: таблица "
        "orders (id, user_id, stripe_session_id UNIQUE, amount_cents, currency, "
        "status, created_at) и таблица subscriptions (id, user_id, "
        "stripe_subscription_id UNIQUE, status, current_period_end, created_at); "
        "создание сессии оплаты POST /api/payments/checkout (только для вошедшего "
        "пользователя); вебхук POST /api/payments/webhook с проверкой заголовка "
        "Stripe-Signature (HMAC-SHA256 по t.payload, старая метка отвергается); "
        "идемпотентность — уникальный stripe_session_id, повторная доставка не "
        "создаёт второй заказ, неоплаченная сессия заказом не считается; ключи и "
        "цены только из окружения (STRIPE_SECRET_KEY, STRIPE_PRICE_ID, "
        "STRIPE_WEBHOOK_SECRET), в коде и в логах их нет; без ключей чекаут честно "
        "отвечает 503 и называет переменные — кнопок-пустышек не бывает. Файлы "
        "каркаса (app/payments.py, app/payment_routes.py, tests/test_payments.py) "
        "фабрика дописывает сама, если модель их не создала, — но план обязан на "
        "них опираться.\n"
    )


def requirements(idea: Idea | None) -> list[str]:
    """Короткий список того, что каркас считает обязательным (для отчётов)."""
    if not needs_payments(idea):
        return []
    return [
        f"таблицы {ORDERS_TABLE} и {SUBSCRIPTIONS_TABLE}",
        "провайдер оплаты (Stripe Checkout), карта не через продукт",
        "вебхук с проверкой подписи Stripe-Signature",
        *PAYMENT_ROUTES,
        f"тест на оплату ({TEST_FILE})",
    ]


# ------------------------------------------------------------------- результат


@dataclass
class PaymentsResult:
    """Итог дописывания каркаса оплаты: что создано, что уже было, что подключено."""

    applicable: bool = False
    created: list[str] = field(default_factory=list)
    skipped: list[str] = field(default_factory=list)
    wired: bool = False
    needs_manual: str = ""
    deps: list[str] = field(default_factory=list)

    def as_dict(self) -> dict[str, Any]:
        return {
            "applicable": self.applicable,
            "created": list(self.created),
            "skipped": list(self.skipped),
            "wired": self.wired,
            "needs_manual": self.needs_manual,
            "deps": list(self.deps),
        }

    def note(self) -> str:
        """Строка для журнала: коротко и без пустых частей."""
        if not self.applicable:
            return ""
        parts: list[str] = []
        if self.created:
            parts.append("создано: " + ", ".join(self.created))
        if self.skipped:
            parts.append("оставлено как есть: " + ", ".join(self.skipped))
        if self.wired:
            parts.append("роутер оплаты подключён к app/main.py")
        if self.needs_manual:
            parts.append(self.needs_manual)
        if self.deps:
            parts.append("в requirements.txt: " + ", ".join(self.deps))
        return "; ".join(parts)


@dataclass
class PaymentsReport:
    """Что нашла проверка оплаты: принимает ли продукт деньги по-настоящему."""

    applicable: bool = False
    has_provider: bool = False
    has_checkout: bool = False
    has_webhook: bool = False
    has_signature: bool = False
    has_orders: bool = False
    has_tests: bool = False
    card_data: list[str] = field(default_factory=list)
    gaps: list[str] = field(default_factory=list)

    @property
    def ok(self) -> bool:
        return not self.gaps and not self.card_data

    def as_dict(self) -> dict[str, Any]:
        return {
            "applicable": self.applicable,
            "ok": self.ok,
            "has_provider": self.has_provider,
            "has_checkout": self.has_checkout,
            "has_webhook": self.has_webhook,
            "has_signature": self.has_signature,
            "has_orders": self.has_orders,
            "has_tests": self.has_tests,
            "card_data": list(self.card_data),
            "gaps": list(self.gaps),
        }

    def as_lines(self) -> list[str]:
        """Строки отчёта: что есть, чего нет и где карта идёт через продукт."""
        if not self.applicable:
            return ["оплата не требуется (продукт ничего не продаёт)"]
        lines = [
            f"провайдер оплаты: {'да' if self.has_provider else 'нет'}",
            f"создание чекаута: {'да' if self.has_checkout else 'нет'}",
            f"вебхук: {'да' if self.has_webhook else 'нет'}",
            f"проверка подписи вебхука: {'да' if self.has_signature else 'нет'}",
            f"таблицы заказов: {'да' if self.has_orders else 'нет'}",
            f"тест на оплату: {'да' if self.has_tests else 'нет'}",
        ]
        for path in self.card_data:
            lines.append(f"карта проходит через продукт: {path}")
        lines.extend(f"пропуск: {gap}" for gap in self.gaps)
        return lines


# -------------------------------------------------------------------- чтение


def _read(path: Path) -> str:
    try:
        return path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return ""


def _py_files(project_dir: Path, *, tests: bool = False) -> list[Path]:
    """Python-файлы продукта (без зависимостей и кэшей); tests=True — только тесты."""
    out: list[Path] = []
    try:
        if not project_dir.is_dir():
            return out
        for path in sorted(project_dir.rglob("*.py")):
            parts = set(path.relative_to(project_dir).parts[:-1])
            if parts & _SKIP_DIRS:
                continue
            in_tests = "tests" in parts or path.name.startswith("test_")
            if in_tests is not tests:
                continue
            out.append(path)
    except OSError:
        return out
    return out


def _rel(project_dir: Path, path: Path) -> str:
    try:
        return path.relative_to(project_dir).as_posix()
    except ValueError:
        return path.name


def _write(path: Path, text: str) -> bool:
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
        return True
    except OSError as exc:
        logger.warning("L84: не удалось записать %s: %s", path, exc)
        return False


# ------------------------------------------------------------------- каркас


def ensure(project_dir: Path | str, idea: Idea | None = None, *,
           need_payments: bool | None = None) -> PaymentsResult:
    """Дописать каркас оплаты в продукт (L84).

    Ничего не перетирает: файл с тем же именем остаётся тем, что написал
    продукт. К существующему `app/main.py` подключается только роутер оплаты —
    и только если он похож на приложение FastAPI/Flask и вход продукта собран
    по контракту L83 (`user_by_token`), иначе роуты оплаты не смогут опознать
    плательщика и честнее сказать `needs_manual`.
    """
    root = Path(project_dir)
    result = PaymentsResult()
    needed = needs_payments(idea) if need_payments is None else bool(need_payments)
    if not root.is_dir():
        return result
    result.applicable = needed
    if not needed:
        return result

    for rel in SCAFFOLD_FILES:
        path = root / rel
        if path.is_file():
            result.skipped.append(rel)
            continue
        if _write(path, FILES[rel]):
            result.created.append(rel)

    main = root / "app" / "main.py"
    body = _read(main)
    if body:
        if _WIRED_RE.search(body):
            result.wired = True
        elif not _ENTRY_RE.search(body):
            result.needs_manual = (
                "app/main.py не похож на приложение FastAPI/Flask — роутер оплаты "
                "подключите сами: app.include_router(app.payment_routes.router)"
            )
        elif not _auth_contract(root):
            result.needs_manual = (
                "вход продукта не по контракту L83 (нет user_by_token) — роуты "
                "оплаты не смогут опознать плательщика, подключите их сами"
            )
        elif _write(main, body.rstrip("\n") + "\n" + MAIN_TAIL):
            result.wired = True
    elif result.created:
        result.needs_manual = "app/main.py нет — подключите роутер оплаты сами"

    if result.created:
        deps = deps_manifest.autofix_requirements(root)
        result.deps = list(deps.added)

    note = result.note()
    if note:
        logger.info("L84 каркас оплаты (%s): %s", root.name, note)
    return result


def _auth_contract(root: Path) -> bool:
    """Есть ли в продукте контракт входа L83: `user_by_token` по токену сессии."""
    return any(_AUTH_API_RE.search(_read(path)) for path in _py_files(root))


# ------------------------------------------------------------------ проверка


def check_payments(
    project_dir: Path | str,
    idea: Idea | None = None,
    *,
    need_payments: bool | None = None,
) -> PaymentsReport:
    """Проверить по файлам продукта, принимает ли он деньги по-настоящему (L84).

    Смотрит смысл, а не имена файлов: годится и каркас фабрики, и свой код
    продукта. Ничего не пишет и не запускает — только читает.
    """
    root = Path(project_dir)
    needed = needs_payments(idea) if need_payments is None else bool(need_payments)
    report = PaymentsReport(applicable=needed)
    if not needed or not root.is_dir():
        return report

    texts = {_rel(root, path): _read(path) for path in _py_files(root)}
    tests = {_rel(root, path): _read(path) for path in _py_files(root, tests=True)}
    joined = "\n".join(texts.values())

    report.has_provider = bool(_PROVIDER_RE.search(joined))
    report.has_checkout = bool(_CHECKOUT_RE.search(joined))
    report.has_webhook = bool(_WEBHOOK_RE.search(joined))
    report.has_signature = bool(_WEBHOOK_RE.search(joined) and _SIGNATURE_RE.search(joined))
    report.has_orders = bool(_APP_TABLES_RE.search(joined)) or any(
        _ORDERS_RE.search(text) and "CREATE TABLE" in text.upper() for text in texts.values()
    )
    report.has_tests = any(_TEST_RE.search(text) for text in tests.values())
    report.card_data = sorted(
        rel for rel, text in texts.items()
        if _CARD_RE.search(text) and not rel.startswith("tests/")
    )

    if not report.has_provider:
        report.gaps.append(
            "нет провайдера оплаты (Stripe/…): принимать деньги нечем — кнопка "
            "«Оплатить» ведёт в никуда"
        )
    if not report.has_checkout:
        report.gaps.append(
            "нет создания чекаута (POST /api/payments/checkout): сессию оплаты "
            "некому выписать"
        )
    if not report.has_webhook:
        report.gaps.append(
            "нет вебхука провайдера (POST /api/payments/webhook): оплату нечем "
            "подтвердить, заказ останется неоплаченным"
        )
    elif not report.has_signature:
        report.gaps.append(
            "вебхук без проверки подписи (Stripe-Signature, HMAC-SHA256): любой "
            "желающий может прислать «оплачено» и получить продукт даром"
        )
    if not report.has_orders:
        report.gaps.append(
            f"нет таблиц заказов: некуда записать оплату — нужны {ORDERS_TABLE} "
            f"(stripe_session_id UNIQUE) и {SUBSCRIPTIONS_TABLE}"
        )
    if not report.has_tests:
        report.gaps.append(
            "оплата не покрыта тестом: нужен хотя бы один тест на подпись вебхука "
            f"и запись заказа ({TEST_FILE} — для каркаса фабрики)"
        )
    return report
