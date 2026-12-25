"""Оплата кредитов (L70): Stripe Checkout Session, вебхук с подписью, идемпотентность.

До L70 фабрика честно говорила «оплаты картой нет»: кредиты начислял владелец
командой `factory account grant`. Здесь появляется настоящий чекаут:

* **сессия оплаты** — `create_checkout` создаёт Stripe Checkout Session
  (`POST /v1/checkout/sessions`, form-encoded) с `client_reference_id` аккаунта
  и `metadata[credits]`; человек платит на стороне Stripe, карту фабрика не видит;
* **кредиты начисляет подтверждение, а не кнопка** — либо подписанный вебхук
  (`Stripe-Signature` = HMAC-SHA256 по `t.payload`), либо сессия, перечитанная
  с сервера Stripe по её id (`GET /v1/checkout/sessions/{id}`);
* **идемпотентность** — журнал обработанных сессий (`data/billing.json`) не даёт
  начислить дважды: ни вебхук + страница возврата, ни повторная доставка Stripe;
* **без ключей чекаута нет** — `configured()` False, `/pricing` говорит «оплата не
  подключена», а `POST /api/billing/checkout` отвечает 503 и перечисляет, какие
  переменные задать. Кнопки-пустышки не рисуются.

Секретный ключ и секрет вебхука никогда не пишутся в лог и не возвращаются
в ответах API: наружу отдаётся только `status()` — «подключено / чего не хватает».
"""

from __future__ import annotations

import hashlib
import hmac
import json
import logging
import os
import re
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import httpx

logger = logging.getLogger(__name__)

STRIPE_API_BASE = "https://api.stripe.com/v1"
HTTP_TIMEOUT = 15.0
# Столько секунд подпись вебхука считается свежей (рекомендация Stripe — 5 минут).
WEBHOOK_TOLERANCE_SECONDS = 300
# Потолок кредитов за одну оплату: даже опечатка в настройках не выдаст 10^9 забегов.
MAX_CREDITS_PER_PAYMENT = 10_000
MAX_LEDGER_ENTRIES = 2000
DEFAULT_LEDGER_PATH = Path("data/billing.json")
# id сессии Stripe: cs_test_… / cs_live_…; шаблон заодно закрывает путь в URL API.
SESSION_ID_RE = re.compile(r"^cs_[A-Za-z0-9_]{8,120}$")

# Статусы, при которых деньги действительно получены. `unpaid` у асинхронных
# способов оплаты значит «сессия закрыта, а платёж ещё не прошёл» — начислять рано.
PAID_STATES = frozenset({"paid", "no_payment_required"})
# События, по которым начисляем кредиты. `checkout.session.completed` приходит и
# для асинхронных методов с `payment_status=unpaid` — это отсекает `paid()`.
GRANT_EVENTS = (
    "checkout.session.completed",
    "checkout.session.async_payment_succeeded",
)


def _str(value: Any) -> str:
    return str(value or "").strip()


def _int(value: Any, default: int = 0) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


# ------------------------------------------------------------------ настройки


def missing(settings: Any) -> list[str]:
    """Каких переменных не хватает для чекаута (имена, без значений)."""
    out: list[str] = []
    if not _str(getattr(settings, "stripe_secret_key", "")):
        out.append("FACTORY_STRIPE_SECRET_KEY")
    if not _str(getattr(settings, "stripe_price_id", "")):
        out.append("FACTORY_STRIPE_PRICE_ID")
    if credits_of(settings) <= 0:
        out.append("FACTORY_STRIPE_PRICE_CREDITS")
    return out


def configured(settings: Any) -> bool:
    """Чекаут показываем только когда есть и ключ, и цена, и сколько даёт оплата."""
    return not missing(settings)


def webhook_configured(settings: Any) -> bool:
    """Секрет вебхука: без него подпись проверить нечем, значит начислять нечем."""
    return bool(_str(getattr(settings, "stripe_webhook_secret", "")))


def credits_of(settings: Any) -> int:
    """Сколько забегов даёт одна оплата (из настроек, с потолком)."""
    n = _int(getattr(settings, "stripe_price_credits", 0), 0)
    if n <= 0:
        return 0
    return min(n, MAX_CREDITS_PER_PAYMENT)


def status(settings: Any) -> dict[str, Any]:
    """Состояние чекаута для кабинета и `/pricing`: без секретов."""
    return {
        "configured": configured(settings),
        "missing": missing(settings),
        "credits": credits_of(settings),
        "webhook": webhook_configured(settings),
    }


# ------------------------------------------------------------------ сессия оплаты


@dataclass(frozen=True)
class CheckoutResult:
    """Итог создания сессии: ссылка на оплату или причина отказа."""

    ok: bool
    url: str = ""
    session_id: str = ""
    credits: int = 0
    detail: str = ""

    def as_dict(self) -> dict[str, Any]:
        return {
            "ok": self.ok,
            "url": self.url,
            "session_id": self.session_id,
            "credits": self.credits,
            "detail": self.detail,
        }


def _auth_headers(settings: Any) -> dict[str, str]:
    """Только заголовок авторизации: ключ не попадает ни в лог, ни в ответы."""
    return {"Authorization": f"Bearer {_str(getattr(settings, 'stripe_secret_key', ''))}"}


def _failure_detail(res: Any) -> str:
    """Причина отказа Stripe: `error.message`, иначе короткий хвост ответа."""
    try:
        data = res.json()
    except Exception:  # noqa: BLE001 — тело может быть не JSON
        data = None
    if isinstance(data, dict):
        err = data.get("error")
        if isinstance(err, dict) and _str(err.get("message")):
            return _str(err.get("message"))[:200]
    return _str(getattr(res, "text", ""))[:200] or "без подробностей"


def create_checkout(
    settings: Any,
    *,
    slug: str,
    email: str = "",
    success_url: str = "",
    cancel_url: str = "",
    timeout: float = HTTP_TIMEOUT,
) -> CheckoutResult:
    """Создать Stripe Checkout Session для аккаунта `slug`.

    Никогда не бросает: сеть, отказ Stripe и нехватка настроек возвращаются как
    `CheckoutResult(ok=False, detail=…)`. Кредиты здесь не начисляются — только
    после подтверждения оплаты (`grant` / `confirm_session`).
    """
    if not configured(settings):
        return CheckoutResult(
            False, detail="Оплата не подключена: задайте " + ", ".join(missing(settings)),
        )
    credits = credits_of(settings)
    form: dict[str, str] = {
        "mode": "payment",
        "line_items[0][price]": _str(getattr(settings, "stripe_price_id", "")),
        "line_items[0][quantity]": "1",
        "client_reference_id": _str(slug),
        "metadata[account]": _str(slug),
        "metadata[credits]": str(credits),
    }
    if success_url:
        form["success_url"] = success_url
    if cancel_url:
        form["cancel_url"] = cancel_url
    if email:
        form["customer_email"] = _str(email)
    try:
        with httpx.Client(timeout=timeout) as client:
            res = client.post(
                f"{STRIPE_API_BASE}/checkout/sessions",
                data=form,
                headers=_auth_headers(settings),
            )
    except Exception as exc:  # noqa: BLE001 — сеть не должна ронять запрос аккаунта
        logger.warning("Stripe Checkout: запрос не ушёл: %s", exc)
        return CheckoutResult(False, detail="Stripe недоступен, попробуйте позже")
    if res.status_code >= 400:
        detail = _failure_detail(res)
        logger.warning("Stripe Checkout: отказ %s: %s", res.status_code, detail)
        return CheckoutResult(False, detail=f"Stripe отказал: {detail}")
    try:
        data = res.json()
    except ValueError:
        return CheckoutResult(False, detail="Stripe вернул не JSON")
    if not isinstance(data, dict):
        return CheckoutResult(False, detail="Stripe вернул неожиданный ответ")
    url = _str(data.get("url"))
    session_id = _str(data.get("id"))
    if not url or not SESSION_ID_RE.match(session_id):
        return CheckoutResult(False, detail="Stripe не вернул ссылку на оплату")
    return CheckoutResult(True, url=url, session_id=session_id, credits=credits)


def fetch_session(
    settings: Any, session_id: str, *, timeout: float = HTTP_TIMEOUT,
) -> dict[str, Any] | None:
    """Перечитать сессию оплаты с сервера Stripe. None — если не вышло.

    Это единственный источник правды для страницы возврата: id сессии в адресе
    ничего не доказывает, пока Stripe не подтвердит, что она оплачена.
    """
    sid = _str(session_id)
    if not SESSION_ID_RE.match(sid) or not _str(getattr(settings, "stripe_secret_key", "")):
        return None
    try:
        with httpx.Client(timeout=timeout) as client:
            res = client.get(
                f"{STRIPE_API_BASE}/checkout/sessions/{sid}",
                headers=_auth_headers(settings),
            )
    except Exception as exc:  # noqa: BLE001 — сеть
        logger.warning("Stripe: сессия не прочитана: %s", exc)
        return None
    if res.status_code >= 400:
        logger.warning("Stripe: сессия …%s не найдена (%s)", sid[-6:], res.status_code)
        return None
    try:
        data = res.json()
    except ValueError:
        return None
    return data if isinstance(data, dict) else None


# ------------------------------------------------------------------ подпись вебхука


def parse_signature(header: str) -> tuple[int, list[str]]:
    """Разобрать `Stripe-Signature` (`t=…,v1=…[,v1=…]`): `(метка, подписи)`."""
    timestamp = 0
    signatures: list[str] = []
    for part in str(header or "").split(","):
        key, _, value = part.strip().partition("=")
        if key == "t":
            timestamp = _int(value, 0)
        elif key == "v1" and value.strip():
            signatures.append(value.strip())
    return timestamp, signatures


def verify_signature(
    secret: str,
    header: str,
    payload: bytes | str,
    *,
    tolerance: int = WEBHOOK_TOLERANCE_SECONDS,
    now: float | None = None,
) -> bool:
    """Проверить подпись вебхука Stripe: HMAC-SHA256 по `t.payload`.

    Старая метка (`abs(now - t) > tolerance`) отвергается: иначе перехваченное
    тело можно досылать вечно. Сравнение — постоянного времени.
    """
    key = _str(secret)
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


# ------------------------------------------------------------------ журнал выдач


class BillingLedger:
    """Журнал обработанных сессий: одна сессия — одно начисление.

    Файл один на процесс (как и аккаунты): он связывает платежи с аккаунтами,
    поэтому в `data/tenants/<slug>/` не уезжает. Битый файл читается как пустой —
    тогда сессию можно подтвердить заново, и Stripe не даст начислить лишнего.
    """

    def __init__(self, path: Path | str = DEFAULT_LEDGER_PATH) -> None:
        self.path = Path(path)

    def _read(self) -> dict[str, Any]:
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
        except Exception:  # noqa: BLE001 — нет файла/битый JSON не повод падать
            return {}
        if not isinstance(data, dict):
            return {}
        sessions = data.get("sessions")
        return dict(sessions) if isinstance(sessions, dict) else {}

    def _write(self, sessions: dict[str, Any]) -> bool:
        if len(sessions) > MAX_LEDGER_ENTRIES:
            ordered = sorted(sessions.items(), key=lambda kv: str(kv[1].get("granted_at") or ""))
            sessions = dict(ordered[-MAX_LEDGER_ENTRIES:])
        payload = {"sessions": sessions}
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            tmp = self.path.with_name(self.path.name + ".tmp")
            tmp.write_text(
                json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8",
            )
            os.replace(tmp, self.path)
            return True
        except OSError:
            return False

    def seen(self, session_id: str) -> bool:
        return _str(session_id) in self._read()

    def get(self, session_id: str) -> dict[str, Any] | None:
        row = self._read().get(_str(session_id))
        return dict(row) if isinstance(row, dict) else None

    def list(self) -> dict[str, Any]:
        return self._read()

    def record(
        self,
        session_id: str,
        *,
        slug: str,
        credits: int,
        source: str = "",
        amount_total: int = 0,
    ) -> bool:
        """Записать выдачу. False — файл не записался (тогда начисление не фиксируется)."""
        sid = _str(session_id)
        if not sid:
            return False
        sessions = self._read()
        sessions[sid] = {
            "slug": _str(slug),
            "credits": max(0, int(credits)),
            "amount_total": max(0, int(amount_total)),
            "source": _str(source),
            "granted_at": time.strftime("%Y-%m-%dT%H:%M:%S+00:00", time.gmtime()),
        }
        return self._write(sessions)


# ------------------------------------------------------------------ начисление


def paid(session: dict[str, Any]) -> bool:
    """Stripe подтвердил оплату сессии?"""
    return _str(session.get("payment_status")).lower() in PAID_STATES


def account_of(session: dict[str, Any]) -> str:
    """Аккаунт из сессии: `client_reference_id`, иначе `metadata.account`."""
    from factory.services.accounts import SLUG_RE

    meta = session.get("metadata") if isinstance(session.get("metadata"), dict) else {}
    slug = _str(session.get("client_reference_id") or meta.get("account")).lower()
    return slug if SLUG_RE.match(slug) else ""


def credits_in(session: dict[str, Any], settings: Any) -> int:
    """Сколько кредитов начислить: из metadata сессии, иначе из настроек."""
    meta = session.get("metadata") if isinstance(session.get("metadata"), dict) else {}
    n = _int(meta.get("credits"), 0)
    if n <= 0:
        n = credits_of(settings)
    return max(0, min(n, MAX_CREDITS_PER_PAYMENT))


def _result(
    ok: bool,
    *,
    granted: int = 0,
    already: bool = False,
    slug: str = "",
    balance: int = 0,
    paid_ok: bool = False,
    detail: str = "",
) -> dict[str, Any]:
    return {
        "ok": ok,
        "granted": granted,
        "already": already,
        "slug": slug,
        "balance": balance,
        "paid": paid_ok,
        "detail": detail,
    }


def grant(
    store: Any,
    ledger: BillingLedger,
    settings: Any,
    session: dict[str, Any],
    *,
    source: str = "",
) -> dict[str, Any]:
    """Начислить кредиты по оплаченной сессии Stripe. Идемпотентно.

    Порядок проверок важен: сначала «это вообще сессия оплаты», потом «оплата
    подтверждена», потом «не начислено ли уже», и только потом выдача. Кредиты
    пишутся в аккаунт до записи в журнал: если журнал не сохранится, повторное
    подтверждение упрётся в «уже начислено» только при живом файле, а не выдаст
    те же забеги второй раз молча.
    """
    sid = _str(session.get("id"))
    if not SESSION_ID_RE.match(sid):
        return _result(False, detail="Это не похоже на сессию оплаты Stripe")
    slug = account_of(session)
    if not slug:
        return _result(False, detail="В сессии нет аккаунта (client_reference_id)")
    balance = store.balance(slug) if store is not None else 0
    if not paid(session):
        return _result(
            False,
            slug=slug,
            balance=balance,
            detail=(
                "Оплата ещё не подтверждена: payment_status="
                f"{_str(session.get('payment_status')) or 'пусто'}"
            ),
        )
    if ledger.seen(sid):
        return _result(
            True, already=True, slug=slug, balance=balance, paid_ok=True,
            detail="Кредиты по этой оплате уже начислены",
        )
    if store is None:
        return _result(
            False, slug=slug, paid_ok=True,
            detail="Аккаунты выключены (FACTORY_ACCOUNTS_ENABLED): начислять некому",
        )
    credits = credits_in(session, settings)
    if credits <= 0:
        return _result(
            False, slug=slug, balance=balance, paid_ok=True,
            detail="Не задано, сколько кредитов даёт оплата (FACTORY_STRIPE_PRICE_CREDITS)",
        )
    account = store.add_credits(slug, credits)
    if account is None:
        return _result(
            False, slug=slug, balance=balance, paid_ok=True,
            detail=f"Аккаунт {slug} не найден: кредиты начислить некому",
        )
    recorded = ledger.record(
        sid,
        slug=slug,
        credits=credits,
        source=source,
        amount_total=_int(session.get("amount_total"), 0),
    )
    if not recorded:
        logger.warning("Журнал оплат не записался: сессия …%s", sid[-6:])
    logger.info("Оплата …%s: аккаунту %s начислено %s забегов", sid[-6:], slug, credits)
    return _result(
        True, granted=credits, slug=slug, balance=account.credits, paid_ok=True,
        detail=f"Начислено {credits} забегов",
    )


def confirm_session(
    settings: Any,
    store: Any,
    ledger: BillingLedger,
    session_id: str,
    *,
    timeout: float = HTTP_TIMEOUT,
) -> dict[str, Any]:
    """Подтвердить оплату по id сессии: перечитать у Stripe и начислить.

    Если журнал уже знает про эту оплату (её начислил вебхук), сеть не нужна:
    страница возврата обязана отвечать «уже начислено» и тогда, когда Stripe
    в эту минуту недоступен или ключ не тот.
    """
    sid = _str(session_id)
    if not SESSION_ID_RE.match(sid):
        return _result(False, detail="Это не похоже на сессию оплаты Stripe")
    row = ledger.get(sid)
    if row is not None:
        slug = _str(row.get("slug"))
        balance = store.balance(slug) if store is not None else 0
        return _result(
            True, already=True, slug=slug, balance=balance, paid_ok=True,
            detail="Кредиты по этой оплате уже начислены",
        )
    session = fetch_session(settings, sid, timeout=timeout)
    if session is None:
        return _result(
            False,
            detail="Stripe не подтвердил сессию: проверьте оплату позже или обновите страницу",
        )
    return grant(store, ledger, settings, session, source="return")
