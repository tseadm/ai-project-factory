"""L70: оплата кредитов — Stripe Checkout, подпись вебхука, идемпотентность.

Проверяется ровно то, что обещает страница тарифов:

1. **без ключей чекаута нет** — `configured()` False, `/pricing` говорит
   «онлайн-оплата не подключена», `POST /api/billing/checkout` отвечает 503 и
   перечисляет, какие переменные задать; кнопки-пустышки в SPA не видно;
2. **сессию создаёт фабрика, платит человек** — форма к Stripe уходит
   form-encoded, с `client_reference_id` аккаунта и `metadata[credits]`;
3. **кредиты начисляет подтверждение, а не нажатие кнопки** — подписанный
   вебхук (`Stripe-Signature` = HMAC-SHA256 по `t.payload`) или сессия,
   перечитанная с сервера Stripe; неподписанный запрос и неоплаченная сессия
   не дают ничего;
4. **одна оплата — одно начисление** — журнал сессий держит идемпотентность
   (вебхук + страница возврата + повторная доставка Stripe).

Сети нет: httpx подменяется двойником, подпись считается тем же HMAC.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

from factory.services import accounts
from factory.services import billing as billing_mod

GOOD = "kate@example.com"
SID = "cs_test_abcdefgh12345678"
SECRET = "sk_test_very_secret_key"
WEBHOOK_SECRET = "whsec_test_secret"
PRICE = "price_1Ptest"
STRIPE_KEYS = {
    "FACTORY_STRIPE_SECRET_KEY": SECRET,
    "FACTORY_STRIPE_PRICE_ID": PRICE,
    "FACTORY_STRIPE_PRICE_CREDITS": "5",
}


def _stripe_settings(**overrides):
    """Настройки чекаута без `.env`: имена полей — как у Settings, не как у env."""
    base = {
        "auth_credits": 3,
        "stripe_secret_key": SECRET,
        "stripe_price_id": PRICE,
        "stripe_price_credits": 5,
        "stripe_webhook_secret": WEBHOOK_SECRET,
    }
    base.update(overrides)
    return SimpleNamespace(**base)


# --------------------------------------------------------------- двойники


class _Resp:
    """Ответ httpx: код, JSON и текст — как у настоящего."""

    def __init__(self, status_code: int = 200, payload=None, text: str = "") -> None:
        self.status_code = status_code
        self._payload = payload
        self.text = text or (json.dumps(payload) if payload is not None else "")

    def json(self):
        if self._payload is None:
            raise ValueError("в ответе нет JSON")
        return self._payload


class _Client:
    """Двойник httpx.Client: пишет запросы и отдаёт заранее заданные ответы."""

    def __init__(self, gets: list, posts: list, calls: list) -> None:
        self._gets = list(gets)
        self._posts = list(posts)
        self._calls = calls

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    @staticmethod
    def _next(queue: list):
        if not queue:
            return _Resp(500, {"error": {"message": "нет заготовленного ответа"}})
        return queue.pop(0) if len(queue) > 1 else queue[0]

    def post(self, url, data=None, headers=None):  # noqa: ANN001, ANN201
        self._calls.append(
            ("POST", url, dict(data or {}), dict(headers or {})),
        )
        return self._next(self._posts)

    def get(self, url, params=None, headers=None):  # noqa: ANN001, ANN201
        self._calls.append(("GET", url, None, dict(headers or {})))
        return self._next(self._gets)


def _install(monkeypatch, *, gets=(), posts=()) -> list:
    """Подменить httpx только внутри billing: остальной процесс не трогаем."""
    calls: list = []
    fake = SimpleNamespace(Client=lambda *a, **kw: _Client(list(gets), list(posts), calls))
    monkeypatch.setattr(billing_mod, "httpx", fake)
    return calls


def _sign(secret: str, payload: bytes, *, at: int | None = None) -> str:
    """Заголовок `Stripe-Signature`: `t=<метка>,v1=<HMAC-SHA256 по t.payload>`."""
    stamp = int(time.time()) if at is None else int(at)
    digest = hmac.new(
        secret.encode("utf-8"), f"{stamp}.".encode() + payload, hashlib.sha256,
    ).hexdigest()
    return f"t={stamp},v1={digest}"


def _session(
    sid: str = SID,
    *,
    slug: str = "kate-abcdef",
    credits: int = 5,
    status: str = "paid",
    total: int = 990,
) -> dict:
    """Объект сессии Stripe в том виде, в каком он приходит в вебхуке."""
    return {
        "id": sid,
        "object": "checkout.session",
        "payment_status": status,
        "client_reference_id": slug,
        "metadata": {"account": slug, "credits": str(credits)},
        "amount_total": total,
    }


def _event(session: dict, etype: str = "checkout.session.completed") -> dict:
    return {"id": "evt_test_1", "type": etype, "data": {"object": session}}


def _account(store, email: str = GOOD, credits: int = 0):
    """Аккаунт с ключом и нужным остатком: возвращаем его запись."""
    acc = store.ensure(email, credits=credits)
    assert acc is not None
    return acc


@pytest.fixture()
def store(tmp_path):
    return accounts.AccountStore(tmp_path / "accounts.json", auth_credits=0)


@pytest.fixture()
def ledger(tmp_path):
    return billing_mod.BillingLedger(tmp_path / "billing.json")


# --------------------------------------------------- 1. настройки и честность


class TestCheckoutSettings:
    """Без ключей чекаута нет — и это видно до нажатия любой кнопки."""

    @pytest.fixture()
    def settings_env(self, tmp_path, monkeypatch):
        from factory.config import Settings

        monkeypatch.chdir(tmp_path)

        def _make(**env: str):
            for name in (
                "FACTORY_STRIPE_SECRET_KEY", "FACTORY_STRIPE_PRICE_ID",
                "FACTORY_STRIPE_PRICE_CREDITS", "FACTORY_STRIPE_WEBHOOK_SECRET",
            ):
                monkeypatch.delenv(name, raising=False)
            for name, value in env.items():
                monkeypatch.setenv(name, value)
            return Settings()

        return _make

    def test_checkout_is_off_by_default(self, settings_env):
        s = settings_env()
        assert billing_mod.configured(s) is False
        assert billing_mod.missing(s) == [
            "FACTORY_STRIPE_SECRET_KEY", "FACTORY_STRIPE_PRICE_ID",
        ]

    def test_checkout_needs_key_and_price(self, settings_env):
        only_key = settings_env(FACTORY_STRIPE_SECRET_KEY=SECRET)
        assert billing_mod.configured(only_key) is False
        assert billing_mod.missing(only_key) == ["FACTORY_STRIPE_PRICE_ID"]
        both = settings_env(FACTORY_STRIPE_SECRET_KEY=SECRET, FACTORY_STRIPE_PRICE_ID=PRICE)
        assert billing_mod.configured(both) is True
        assert billing_mod.missing(both) == []

    def test_credits_default_to_ten(self, settings_env):
        s = settings_env(FACTORY_STRIPE_SECRET_KEY=SECRET, FACTORY_STRIPE_PRICE_ID=PRICE)
        assert billing_mod.credits_of(s) == 10

    def test_zero_credits_is_not_configured(self):
        stub = SimpleNamespace(
            stripe_secret_key=SECRET, stripe_price_id=PRICE, stripe_price_credits=0,
        )
        assert billing_mod.configured(stub) is False
        assert "FACTORY_STRIPE_PRICE_CREDITS" in billing_mod.missing(stub)

    def test_credits_are_capped(self):
        stub = SimpleNamespace(stripe_price_credits=10**9)
        assert billing_mod.credits_of(stub) == billing_mod.MAX_CREDITS_PER_PAYMENT

    def test_webhook_flag_reflects_secret(self, settings_env):
        off = settings_env(FACTORY_STRIPE_SECRET_KEY=SECRET, FACTORY_STRIPE_PRICE_ID=PRICE)
        assert billing_mod.webhook_configured(off) is False
        on = settings_env(
            FACTORY_STRIPE_SECRET_KEY=SECRET, FACTORY_STRIPE_PRICE_ID=PRICE,
            FACTORY_STRIPE_WEBHOOK_SECRET=WEBHOOK_SECRET,
        )
        assert billing_mod.webhook_configured(on) is True

    def test_status_has_no_secrets(self, settings_env):
        s = settings_env(
            FACTORY_STRIPE_SECRET_KEY=SECRET, FACTORY_STRIPE_PRICE_ID=PRICE,
            FACTORY_STRIPE_WEBHOOK_SECRET=WEBHOOK_SECRET,
        )
        payload = billing_mod.status(s)
        assert set(payload) == {"configured", "missing", "credits", "webhook"}
        blob = json.dumps(payload)
        assert SECRET not in blob
        assert WEBHOOK_SECRET not in blob
        assert PRICE not in blob


# ------------------------------------------------------------- 2. подпись


class TestWebhookSignature:
    """Вебхук — единственный способ начислить кредиты без человека; подпись свята."""

    def test_valid_signature_passes(self):
        body = b'{"type":"checkout.session.completed"}'
        assert billing_mod.verify_signature(WEBHOOK_SECRET, _sign(WEBHOOK_SECRET, body), body)

    def test_tampered_body_is_rejected(self):
        body = b'{"type":"checkout.session.completed","amount":1}'
        header = _sign(WEBHOOK_SECRET, b'{"type":"checkout.session.completed"}')
        assert not billing_mod.verify_signature(WEBHOOK_SECRET, header, body)

    def test_foreign_secret_is_rejected(self):
        body = b"{}"
        header = _sign("whsec_other", body)
        assert not billing_mod.verify_signature(WEBHOOK_SECRET, header, body)

    @pytest.mark.parametrize(
        "header",
        ["", "v1=", "t=", "t=abc,v1=deadbeef", "v1=deadbeef", "t=0,v1=deadbeef", "мусор"],
    )
    def test_broken_header_is_rejected(self, header):
        assert not billing_mod.verify_signature(WEBHOOK_SECRET, header, b"{}")

    def test_empty_secret_is_rejected(self):
        body = b"{}"
        assert not billing_mod.verify_signature("", _sign(WEBHOOK_SECRET, body), body)

    def test_stale_timestamp_is_rejected(self):
        body = b"{}"
        old = int(time.time()) - billing_mod.WEBHOOK_TOLERANCE_SECONDS - 60
        header = _sign(WEBHOOK_SECRET, body, at=old)
        assert not billing_mod.verify_signature(WEBHOOK_SECRET, header, body)

    def test_fresh_timestamp_within_tolerance_passes(self):
        body = b"{}"
        near = int(time.time()) - billing_mod.WEBHOOK_TOLERANCE_SECONDS + 30
        header = _sign(WEBHOOK_SECRET, body, at=near)
        assert billing_mod.verify_signature(WEBHOOK_SECRET, header, body)

    def test_several_v1_signatures_are_accepted(self):
        """При ротации ключа Stripe присылает несколько v1 — годится любая."""
        body = b"{}"
        stamp = int(time.time())
        good = _sign(WEBHOOK_SECRET, body, at=stamp).split("v1=")[1]
        header = f"t={stamp},v1=deadbeef,v1={good}"
        assert billing_mod.verify_signature(WEBHOOK_SECRET, header, body)

    def test_parse_signature_returns_stamp_and_list(self):
        stamp, signatures = billing_mod.parse_signature("t=1700000000,v1=aa,v1=bb")
        assert stamp == 1700000000
        assert signatures == ["aa", "bb"]

    def test_str_and_bytes_payload_are_equivalent(self):
        body = '{"a":1}'
        header = _sign(WEBHOOK_SECRET, body.encode("utf-8"))
        assert billing_mod.verify_signature(WEBHOOK_SECRET, header, body)
        assert billing_mod.verify_signature(WEBHOOK_SECRET, header, body.encode("utf-8"))


# ------------------------------------------------------- 3. сессия оплаты


class TestCreateCheckout:
    """`create_checkout` — один POST к Stripe; отказ читаем, а не глотаем."""

    def test_checkout_posts_form_to_stripe(self, monkeypatch):
        calls = _install(
            monkeypatch,
            posts=[_Resp(200, {"id": SID, "url": "https://checkout.stripe.com/c/pay/x"})],
        )
        res = billing_mod.create_checkout(
            _stripe_settings(),
            slug="kate-abcdef",
            email=GOOD,
            success_url="https://f.example.com/billing/done?session_id={CHECKOUT_SESSION_ID}",
            cancel_url="https://f.example.com/pricing",
        )
        assert res.ok is True
        assert res.url == "https://checkout.stripe.com/c/pay/x"
        assert res.session_id == SID
        assert res.credits == 5
        method, url, data, headers = calls[0]
        assert method == "POST"
        assert url == f"{billing_mod.STRIPE_API_BASE}/checkout/sessions"
        assert data["mode"] == "payment"
        assert data["line_items[0][price]"] == PRICE
        assert data["line_items[0][quantity]"] == "1"
        assert data["client_reference_id"] == "kate-abcdef"
        assert data["metadata[account]"] == "kate-abcdef"
        assert data["metadata[credits]"] == "5"
        assert data["customer_email"] == GOOD
        assert "{CHECKOUT_SESSION_ID}" in data["success_url"]
        assert data["cancel_url"] == "https://f.example.com/pricing"
        assert headers["Authorization"] == f"Bearer {SECRET}"

    def test_checkout_refuses_without_keys(self, monkeypatch):
        calls = _install(monkeypatch)
        res = billing_mod.create_checkout(SimpleNamespace(auth_credits=3), slug="kate-abcdef")
        assert res.ok is False
        assert "FACTORY_STRIPE_SECRET_KEY" in res.detail
        assert "FACTORY_STRIPE_PRICE_ID" in res.detail
        assert calls == []

    def test_stripe_refusal_is_reported(self, monkeypatch):
        _install(
            monkeypatch,
            posts=[_Resp(400, {"error": {"message": "No such price: price_1Ptest"}})],
        )
        res = billing_mod.create_checkout(_stripe_settings(), slug="kate-abcdef")
        assert res.ok is False
        assert "No such price" in res.detail
        assert SECRET not in res.detail

    def test_network_error_is_reported(self, monkeypatch):
        class _Boom:
            def __init__(self, *a, **kw) -> None:
                pass

            def __enter__(self):
                return self

            def __exit__(self, *exc):
                return False

            def post(self, *a, **kw):
                raise RuntimeError("нет сети")

        monkeypatch.setattr(billing_mod, "httpx", SimpleNamespace(Client=_Boom))
        res = billing_mod.create_checkout(_stripe_settings(), slug="kate-abcdef")
        assert res.ok is False
        assert "Stripe недоступен" in res.detail

    @pytest.mark.parametrize(
        "payload",
        [
            {"id": SID},
            {"id": "bogus", "url": "https://checkout.stripe.com/c/pay/x"},
            {"url": "https://checkout.stripe.com/c/pay/x"},
            ["не объект"],
        ],
    )
    def test_answer_without_session_is_refused(self, monkeypatch, payload):
        _install(monkeypatch, posts=[_Resp(200, payload)])
        res = billing_mod.create_checkout(_stripe_settings(), slug="kate-abcdef")
        assert res.ok is False
        assert res.url == ""

    def test_non_json_answer_is_refused(self, monkeypatch):
        _install(monkeypatch, posts=[_Resp(200, None, text="<html>oops</html>")])
        res = billing_mod.create_checkout(_stripe_settings(), slug="kate-abcdef")
        assert res.ok is False
        assert "не JSON" in res.detail


class TestFetchSession:
    """Страница возврата верит только тому, что сказал сам Stripe."""

    def test_fetch_reads_the_session(self, monkeypatch):
        calls = _install(monkeypatch, gets=[_Resp(200, _session())])
        session = billing_mod.fetch_session(_stripe_settings(), SID)
        assert session is not None
        assert session["id"] == SID
        assert calls[0][1] == f"{billing_mod.STRIPE_API_BASE}/checkout/sessions/{SID}"

    @pytest.mark.parametrize("sid", ["", "../../etc/passwd", "cs_short", "pi_123456789"])
    def test_bad_session_id_never_reaches_stripe(self, monkeypatch, sid):
        calls = _install(monkeypatch, gets=[_Resp(200, _session())])
        assert billing_mod.fetch_session(_stripe_settings(), sid) is None
        assert calls == []

    def test_unknown_session_returns_none(self, monkeypatch):
        _install(monkeypatch, gets=[_Resp(404, {"error": {"message": "No such session"}})])
        assert billing_mod.fetch_session(_stripe_settings(), SID) is None

    def test_without_secret_key_nothing_is_fetched(self, monkeypatch):
        calls = _install(monkeypatch, gets=[_Resp(200, _session())])
        assert billing_mod.fetch_session(SimpleNamespace(), SID) is None
        assert calls == []


# --------------------------------------------------- 4. журнал и начисление


class TestGrant:
    """Кредиты начисляет подтверждённая оплата и только один раз."""

    def test_paid_session_grants_credits(self, store, ledger):
        acc = _account(store)
        res = billing_mod.grant(
            store, ledger, _stripe_settings(), _session(slug=acc.slug),
        )
        assert res["ok"] is True
        assert res["granted"] == 5
        assert res["already"] is False
        assert res["balance"] == 5
        assert ledger.seen(SID) is True

    def test_second_grant_is_idempotent(self, store, ledger):
        acc = _account(store)
        settings = _stripe_settings()
        billing_mod.grant(store, ledger, settings, _session(slug=acc.slug))
        again = billing_mod.grant(store, ledger, settings, _session(slug=acc.slug))
        assert again["ok"] is True
        assert again["already"] is True
        assert again["granted"] == 0
        assert store.balance(acc.slug) == 5

    def test_unpaid_session_grants_nothing(self, store, ledger):
        acc = _account(store)
        res = billing_mod.grant(
            store, ledger, _stripe_settings(),
            _session(slug=acc.slug, status="unpaid"),
        )
        assert res["ok"] is False
        assert res["paid"] is False
        assert "не подтверждена" in res["detail"]
        assert store.balance(acc.slug) == 0
        assert ledger.seen(SID) is False

    def test_no_payment_required_counts_as_paid(self, store, ledger):
        """Бесплатная сессия (100 % купон) — тоже оплаченная сессия."""
        acc = _account(store)
        res = billing_mod.grant(
            store, ledger, _stripe_settings(),
            _session(slug=acc.slug, status="no_payment_required", total=0),
        )
        assert res["ok"] is True
        assert res["granted"] == 5

    def test_unknown_account_is_not_recorded(self, store, ledger):
        res = billing_mod.grant(
            store, ledger, _stripe_settings(), _session(slug="ghost-123456"),
        )
        assert res["ok"] is False
        assert "не найден" in res["detail"]
        assert ledger.seen(SID) is False

    def test_session_without_account_is_refused(self, store, ledger):
        session = _session()
        session["client_reference_id"] = ""
        session["metadata"] = {}
        res = billing_mod.grant(store, ledger, _stripe_settings(), session)
        assert res["ok"] is False
        assert "нет аккаунта" in res["detail"]

    @pytest.mark.parametrize("sid", ["", "not-a-session", "cs_x", "cs_test_1/../2"])
    def test_bogus_session_id_is_refused(self, store, ledger, sid):
        res = billing_mod.grant(
            store, ledger, _stripe_settings(), _session(sid=sid),
        )
        assert res["ok"] is False
        assert "не похоже на сессию" in res["detail"]

    def test_metadata_credits_win_over_settings(self, store, ledger):
        """Сколько обещали в сессии, столько и начисляем — настройки могли сменить."""
        acc = _account(store)
        settings = SimpleNamespace(
            stripe_secret_key=SECRET, stripe_price_id=PRICE, stripe_price_credits=50,
        )
        res = billing_mod.grant(
            store, ledger, settings, _session(slug=acc.slug, credits=3),
        )
        assert res["granted"] == 3
        assert store.balance(acc.slug) == 3

    def test_credits_are_clamped(self, store, ledger):
        acc = _account(store)
        res = billing_mod.grant(
            store, ledger, _stripe_settings(),
            _session(slug=acc.slug, credits=10**8),
        )
        assert res["granted"] == billing_mod.MAX_CREDITS_PER_PAYMENT

    def test_settings_credits_used_when_metadata_is_empty(self, store, ledger):
        acc = _account(store)
        session = _session(slug=acc.slug)
        session["metadata"] = {"account": acc.slug}
        res = billing_mod.grant(store, ledger, _stripe_settings(), session)
        assert res["granted"] == 5

    def test_disabled_accounts_grant_nothing(self, ledger):
        res = billing_mod.grant(
            None, ledger, _stripe_settings(), _session(),
        )
        assert res["ok"] is False
        assert res["paid"] is True
        assert "FACTORY_ACCOUNTS_ENABLED" in res["detail"]
        assert ledger.seen(SID) is False

    def test_confirm_session_grants_through_stripe(self, store, ledger, monkeypatch):
        acc = _account(store)
        monkeypatch.setattr(
            billing_mod, "fetch_session",
            lambda settings, sid, **kw: _session(slug=acc.slug),
        )
        res = billing_mod.confirm_session(
            _stripe_settings(), store, ledger, SID,
        )
        assert res["ok"] is True
        assert res["granted"] == 5
        assert store.balance(acc.slug) == 5

    def test_confirm_session_refuses_bogus_id(self, store, ledger):
        res = billing_mod.confirm_session(
            _stripe_settings(), store, ledger, "../../etc",
        )
        assert res["ok"] is False
        assert "не похоже на сессию" in res["detail"]

    def test_confirm_session_reads_the_ledger_not_stripe(self, store, ledger, monkeypatch):
        """Вебхук уже начислил — страница возврата отвечает без похода в Stripe."""
        acc = _account(store)
        billing_mod.grant(
            store, ledger, _stripe_settings(), _session(slug=acc.slug),
        )

        def _boom(*a, **kw):
            raise AssertionError("Stripe дёрнули, хотя журнал уже всё знает")

        monkeypatch.setattr(billing_mod, "fetch_session", _boom)
        res = billing_mod.confirm_session(
            _stripe_settings(), store, ledger, SID,
        )
        assert res["ok"] is True
        assert res["already"] is True
        assert res["granted"] == 0
        assert res["slug"] == acc.slug
        assert res["balance"] == 5
        assert store.balance(acc.slug) == 5


class TestLedger:
    """Журнал: атомарная запись, терпимость к мусору, потолок по размеру."""

    def test_record_and_read_back(self, ledger):
        assert ledger.record(SID, slug="kate-abcdef", credits=5, source="webhook", amount_total=990)
        row = ledger.get(SID)
        assert row is not None
        assert row["slug"] == "kate-abcdef"
        assert row["credits"] == 5
        assert row["source"] == "webhook"
        assert row["amount_total"] == 990
        assert row["granted_at"]

    def test_corrupt_file_reads_as_empty(self, tmp_path):
        path = tmp_path / "billing.json"
        path.write_text("{не json", encoding="utf-8")
        ledger = billing_mod.BillingLedger(path)
        assert ledger.list() == {}
        assert ledger.seen(SID) is False
        assert ledger.record(SID, slug="kate-abcdef", credits=1) is True
        assert ledger.seen(SID) is True

    def test_empty_record_is_refused(self, ledger):
        assert ledger.record("", slug="kate-abcdef", credits=5) is False

    def test_ledger_keeps_the_newest_entries(self, tmp_path, monkeypatch):
        monkeypatch.setattr(billing_mod, "MAX_LEDGER_ENTRIES", 2)
        ledger = billing_mod.BillingLedger(tmp_path / "billing.json")
        stamps = iter(["2026-01-01T00:00:01+00:00", "2026-01-01T00:00:02+00:00",
                       "2026-01-01T00:00:03+00:00"])
        monkeypatch.setattr(billing_mod.time, "strftime", lambda fmt, *a: next(stamps))
        for n in range(1, 4):
            ledger.record(f"cs_test_entry{n:04d}", slug="kate-abcdef", credits=n)
        assert len(ledger.list()) == 2
        assert ledger.seen("cs_test_entry0001") is False
        assert ledger.seen("cs_test_entry0003") is True


# ------------------------------------------------------------- 5. HTTP-слой


@pytest.fixture()
def client(tmp_path, monkeypatch):
    monkeypatch.setenv("FACTORY_ENV", "test")
    monkeypatch.setenv("FACTORY_LLM_BACKEND", "mock")
    monkeypatch.setenv("FACTORY_WORKDIR_ROOT", str(tmp_path / "projects"))
    monkeypatch.setenv("FACTORY_CHECKPOINT_DB_PATH", str(tmp_path / "ckpt.sqlite3"))
    monkeypatch.setenv("FACTORY_GATES_DIR", str(tmp_path / "gates"))
    monkeypatch.setenv("FACTORY_ACCOUNTS_ENABLED", "true")
    # Аккаунт стартует с нулём кредитов: иначе не видно, что начислила оплата.
    monkeypatch.setenv("FACTORY_AUTH_CREDITS", "0")
    monkeypatch.chdir(tmp_path)

    from factory.config import clear_settings_cache

    clear_settings_cache()
    from fastapi.testclient import TestClient

    from factory.web.app import app

    with TestClient(app) as tc:
        yield tc
    clear_settings_cache()


@pytest.fixture()
def env(client, monkeypatch):
    """Переключатель окружения: env + сброс кэша настроек."""
    from factory.config import clear_settings_cache

    def _set(**values: str):
        for name, value in values.items():
            monkeypatch.setenv(name, value)
        clear_settings_cache()

    return _set


def _sign_in(client, email: str = GOOD) -> dict:
    """Войти целиком: заявка -> ссылка -> аккаунт с ключом."""
    resp = client.post("/api/auth/login", json={"email": email})
    assert resp.status_code == 202, resp.text
    token = resp.json()["path"].rsplit("/", 1)[-1]
    assert client.get(f"/auth/{token}").status_code == 200
    account = accounts.AccountStore(Path("data") / "accounts.json").by_email(email)
    assert account is not None
    return account.as_dict()


def _balance(slug: str) -> int:
    return accounts.AccountStore(Path("data") / "accounts.json").balance(slug)


class TestCheckoutApi:
    """`POST /api/billing/checkout`: свой аккаунт, честный 503 без ключей."""

    def test_checkout_requires_account_key(self, client):
        resp = client.post("/api/billing/checkout")
        assert resp.status_code == 401
        assert "Bearer" in resp.json()["detail"]

    def test_checkout_without_stripe_keys_is_503(self, client):
        acc = _sign_in(client)
        resp = client.post(
            "/api/billing/checkout", headers={"Authorization": f"Bearer {acc['api_key']}"},
        )
        assert resp.status_code == 503
        detail = resp.json()["detail"]
        assert "FACTORY_STRIPE_SECRET_KEY" in detail
        assert "FACTORY_STRIPE_PRICE_ID" in detail

    def test_checkout_returns_stripe_url(self, client, env, monkeypatch):
        acc = _sign_in(client)
        env(**STRIPE_KEYS)
        calls = _install(
            monkeypatch,
            posts=[_Resp(200, {"id": SID, "url": "https://checkout.stripe.com/c/pay/x"})],
        )
        resp = client.post(
            "/api/billing/checkout", headers={"Authorization": f"Bearer {acc['api_key']}"},
        )
        assert resp.status_code == 202, resp.text
        body = resp.json()
        assert body["ok"] is True
        assert body["url"] == "https://checkout.stripe.com/c/pay/x"
        assert body["session_id"] == SID
        assert body["credits"] == 5
        data = calls[0][2]
        assert data["client_reference_id"] == acc["slug"]
        assert data["metadata[credits]"] == "5"
        assert "/billing/done?session_id={CHECKOUT_SESSION_ID}" in data["success_url"]

    def test_stripe_failure_is_502_without_leaking_the_key(self, client, env, monkeypatch):
        acc = _sign_in(client)
        env(**STRIPE_KEYS)
        _install(monkeypatch, posts=[_Resp(400, {"error": {"message": "Invalid API Key"}})])
        resp = client.post(
            "/api/billing/checkout", headers={"Authorization": f"Bearer {acc['api_key']}"},
        )
        assert resp.status_code == 502
        assert "Invalid API Key" in resp.json()["detail"]
        assert SECRET not in resp.text

    def test_checkout_works_with_account_key_under_require_api_key(self, client, env):
        """Аккаунт из UI — тенант: ключ из браузера проходит ту же проверку."""
        acc = _sign_in(client)
        env(FACTORY_REQUIRE_API_KEY="true", FACTORY_TENANT_API_KEYS="acme:static-key")
        resp = client.post(
            "/api/billing/checkout", headers={"Authorization": f"Bearer {acc['api_key']}"},
        )
        # 503 «нет ключей Stripe», а не 401/403: ключ аккаунта принят.
        assert resp.status_code == 503, resp.text

    def test_checkout_does_not_grant_credits(self, client, env, monkeypatch):
        acc = _sign_in(client)
        env(**STRIPE_KEYS)
        _install(
            monkeypatch,
            posts=[_Resp(200, {"id": SID, "url": "https://checkout.stripe.com/c/pay/x"})],
        )
        client.post(
            "/api/billing/checkout", headers={"Authorization": f"Bearer {acc['api_key']}"},
        )
        assert _balance(acc["slug"]) == 0


class TestWebhookApi:
    """`POST /api/billing/webhook`: подпись, оплата, идемпотентность."""

    def test_webhook_without_secret_is_503(self, client):
        resp = client.post("/api/billing/webhook", content=b"{}")
        assert resp.status_code == 503
        assert "FACTORY_STRIPE_WEBHOOK_SECRET" in resp.json()["detail"]

    def test_webhook_with_bad_signature_is_400(self, client, env):
        env(FACTORY_STRIPE_WEBHOOK_SECRET=WEBHOOK_SECRET)
        body = json.dumps(_event(_session())).encode()
        resp = client.post(
            "/api/billing/webhook", content=body,
            headers={"Stripe-Signature": "t=1,v1=deadbeef"},
        )
        assert resp.status_code == 400
        assert "Подпись вебхука" in resp.json()["detail"]

    def test_webhook_grants_credits(self, client, env):
        acc = _sign_in(client)
        env(FACTORY_STRIPE_WEBHOOK_SECRET=WEBHOOK_SECRET)
        body = json.dumps(_event(_session(slug=acc["slug"]))).encode()
        resp = client.post(
            "/api/billing/webhook", content=body,
            headers={"Stripe-Signature": _sign(WEBHOOK_SECRET, body)},
        )
        assert resp.status_code == 200, resp.text
        assert resp.json()["ok"] is True
        assert resp.json()["granted"] == 5
        assert _balance(acc["slug"]) == 5

    def test_webhook_duplicate_is_idempotent(self, client, env):
        acc = _sign_in(client)
        env(FACTORY_STRIPE_WEBHOOK_SECRET=WEBHOOK_SECRET)
        body = json.dumps(_event(_session(slug=acc["slug"]))).encode()
        headers = {"Stripe-Signature": _sign(WEBHOOK_SECRET, body)}
        first = client.post("/api/billing/webhook", content=body, headers=headers)
        second = client.post("/api/billing/webhook", content=body, headers=headers)
        assert first.json()["granted"] == 5
        assert second.status_code == 200
        assert second.json()["already"] is True
        assert second.json()["granted"] == 0
        assert _balance(acc["slug"]) == 5

    @pytest.mark.parametrize(
        "etype",
        ["payment_intent.created", "checkout.session.expired", "charge.refunded", ""],
    )
    def test_webhook_ignores_other_events(self, client, env, etype):
        acc = _sign_in(client)
        env(FACTORY_STRIPE_WEBHOOK_SECRET=WEBHOOK_SECRET)
        body = json.dumps(_event(_session(slug=acc["slug"]), etype)).encode()
        resp = client.post(
            "/api/billing/webhook", content=body,
            headers={"Stripe-Signature": _sign(WEBHOOK_SECRET, body)},
        )
        assert resp.status_code == 200
        assert resp.json()["granted"] == 0
        assert _balance(acc["slug"]) == 0

    def test_webhook_unpaid_session_is_not_granted(self, client, env):
        acc = _sign_in(client)
        env(FACTORY_STRIPE_WEBHOOK_SECRET=WEBHOOK_SECRET)
        body = json.dumps(_event(_session(slug=acc["slug"], status="unpaid"))).encode()
        resp = client.post(
            "/api/billing/webhook", content=body,
            headers={"Stripe-Signature": _sign(WEBHOOK_SECRET, body)},
        )
        assert resp.status_code == 200
        assert resp.json()["ok"] is False
        assert "не подтверждена" in resp.json()["detail"]
        assert _balance(acc["slug"]) == 0

    def test_async_payment_event_grants(self, client, env):
        acc = _sign_in(client)
        env(FACTORY_STRIPE_WEBHOOK_SECRET=WEBHOOK_SECRET)
        body = json.dumps(
            _event(_session(slug=acc["slug"]), "checkout.session.async_payment_succeeded"),
        ).encode()
        resp = client.post(
            "/api/billing/webhook", content=body,
            headers={"Stripe-Signature": _sign(WEBHOOK_SECRET, body)},
        )
        assert resp.json()["granted"] == 5

    def test_webhook_body_must_be_json(self, client, env):
        env(FACTORY_STRIPE_WEBHOOK_SECRET=WEBHOOK_SECRET)
        body = b"not json at all"
        resp = client.post(
            "/api/billing/webhook", content=body,
            headers={"Stripe-Signature": _sign(WEBHOOK_SECRET, body)},
        )
        assert resp.status_code == 400
        assert "не JSON" in resp.json()["detail"]

    def test_webhook_event_without_object_is_400(self, client, env):
        env(FACTORY_STRIPE_WEBHOOK_SECRET=WEBHOOK_SECRET)
        body = json.dumps({"type": "checkout.session.completed"}).encode()
        resp = client.post(
            "/api/billing/webhook", content=body,
            headers={"Stripe-Signature": _sign(WEBHOOK_SECRET, body)},
        )
        assert resp.status_code == 400

    def test_webhook_is_reachable_with_api_keys_on(self, client, env):
        """Платёжный сервер ключей тенантов не знает: подпись — его credential."""
        acc = _sign_in(client)
        env(
            FACTORY_STRIPE_WEBHOOK_SECRET=WEBHOOK_SECRET,
            FACTORY_REQUIRE_API_KEY="true",
            FACTORY_TENANT_API_KEYS="acme:static-key",
        )
        body = json.dumps(_event(_session(slug=acc["slug"]))).encode()
        resp = client.post(
            "/api/billing/webhook", content=body,
            headers={"Stripe-Signature": _sign(WEBHOOK_SECRET, body)},
        )
        assert resp.status_code == 200, resp.text
        assert resp.json()["granted"] == 5

    def test_webhook_does_not_log_the_secret_or_signature(self, client, env, caplog):
        acc = _sign_in(client)
        env(FACTORY_STRIPE_WEBHOOK_SECRET=WEBHOOK_SECRET)
        body = json.dumps(_event(_session(slug=acc["slug"]))).encode()
        with caplog.at_level("DEBUG"):
            client.post(
                "/api/billing/webhook", content=body,
                headers={"Stripe-Signature": _sign(WEBHOOK_SECRET, body)},
            )
        assert WEBHOOK_SECRET not in caplog.text


class TestBillingDonePage:
    """`GET /billing/done`: сессия перечитывается у Stripe, а не верится на слово."""

    def test_done_page_without_keys_explains(self, client):
        resp = client.get(f"/billing/done?session_id={SID}")
        assert resp.status_code == 200
        assert "Оплата не подключена" in resp.text
        assert "FACTORY_STRIPE_SECRET_KEY" in resp.text

    def test_done_page_confirms_paid_session(self, client, env, monkeypatch):
        acc = _sign_in(client)
        env(**STRIPE_KEYS)
        monkeypatch.setattr(
            billing_mod, "fetch_session",
            lambda settings, sid, **kw: _session(slug=acc["slug"], credits=5),
        )
        resp = client.get(f"/billing/done?session_id={SID}")
        assert resp.status_code == 200, resp.text
        assert "Оплата получена" in resp.text
        assert "5" in resp.text
        assert _balance(acc["slug"]) == 5

    def test_done_page_is_idempotent_after_webhook(self, client, env, monkeypatch):
        acc = _sign_in(client)
        env(**STRIPE_KEYS, FACTORY_STRIPE_WEBHOOK_SECRET=WEBHOOK_SECRET)
        body = json.dumps(_event(_session(slug=acc["slug"]))).encode()
        client.post(
            "/api/billing/webhook", content=body,
            headers={"Stripe-Signature": _sign(WEBHOOK_SECRET, body)},
        )
        monkeypatch.setattr(
            billing_mod, "fetch_session",
            lambda settings, sid, **kw: _session(slug=acc["slug"]),
        )
        resp = client.get(f"/billing/done?session_id={SID}")
        assert resp.status_code == 200
        assert "уже начислены" in resp.text
        assert _balance(acc["slug"]) == 5

    def test_done_page_does_not_need_stripe_after_webhook(self, client, env, monkeypatch):
        """Оплату начислил вебхук — страница возврата живёт без сети."""
        acc = _sign_in(client)
        env(**STRIPE_KEYS, FACTORY_STRIPE_WEBHOOK_SECRET=WEBHOOK_SECRET)
        body = json.dumps(_event(_session(slug=acc["slug"]))).encode()
        client.post(
            "/api/billing/webhook", content=body,
            headers={"Stripe-Signature": _sign(WEBHOOK_SECRET, body)},
        )

        def _boom(*a, **kw):
            raise AssertionError("Stripe дёрнули после начисления вебхуком")

        monkeypatch.setattr(billing_mod, "fetch_session", _boom)
        resp = client.get(f"/billing/done?session_id={SID}")
        assert resp.status_code == 200
        assert "уже начислены" in resp.text
        assert _balance(acc["slug"]) == 5

    def test_done_page_reports_unpaid_session(self, client, env, monkeypatch):
        acc = _sign_in(client)
        env(**STRIPE_KEYS)
        monkeypatch.setattr(
            billing_mod, "fetch_session",
            lambda settings, sid, **kw: _session(slug=acc["slug"], status="unpaid"),
        )
        resp = client.get(f"/billing/done?session_id={SID}")
        assert resp.status_code == 402
        assert "не подтверждена" in resp.text
        assert _balance(acc["slug"]) == 0

    def test_done_page_survives_stripe_outage(self, client, env, monkeypatch):
        _sign_in(client)
        env(**STRIPE_KEYS)
        monkeypatch.setattr(
            billing_mod, "fetch_session", lambda settings, sid, **kw: None,
        )
        resp = client.get(f"/billing/done?session_id={SID}")
        assert resp.status_code == 402
        assert "Stripe не подтвердил сессию" in resp.text

    def test_done_page_refuses_bogus_session_id(self, client, env, monkeypatch):
        _sign_in(client)
        env(**STRIPE_KEYS)
        monkeypatch.setattr(
            billing_mod, "fetch_session",
            lambda settings, sid, **kw: _session(),
        )
        resp = client.get("/billing/done?session_id=../../etc/passwd")
        assert resp.status_code == 402
        assert "не похоже на сессию" in resp.text

    def test_done_page_without_session_id_is_honest(self, client, env):
        _sign_in(client)
        env(**STRIPE_KEYS)
        resp = client.get("/billing/done")
        assert resp.status_code == 402
        assert "не похоже на сессию" in resp.text


class TestAccountBillingView:
    """Кабинет узнаёт про чекаут из `/api/account` — без секретов."""

    def test_account_view_reports_billing_off(self, client):
        acc = _sign_in(client)
        resp = client.get("/api/account", headers={"Authorization": f"Bearer {acc['api_key']}"})
        assert resp.status_code == 200
        billing = resp.json()["billing"]
        assert billing["configured"] is False
        assert "FACTORY_STRIPE_SECRET_KEY" in billing["missing"]

    def test_account_view_reports_billing_on(self, client, env):
        acc = _sign_in(client)
        env(FACTORY_STRIPE_WEBHOOK_SECRET=WEBHOOK_SECRET, **STRIPE_KEYS)
        resp = client.get("/api/account", headers={"Authorization": f"Bearer {acc['api_key']}"})
        billing = resp.json()["billing"]
        assert billing["configured"] is True
        assert billing["credits"] == 5
        assert billing["webhook"] is True
        assert SECRET not in resp.text


# ------------------------------------------------- 6. тарифы, страница, SPA


def _spa() -> str:
    """Текст SPA: путь от пакета, а не от cwd (тесты меняют каталог)."""
    from factory.web import app as app_mod

    return (Path(app_mod.__file__).parent / "static" / "index.html").read_text(
        encoding="utf-8",
    )


class TestPricingAndSpa:
    """Страница тарифов и кабинет не обещают того, чего нет."""

    def test_pricing_without_keys_says_no_checkout(self):
        from factory.services import pricing

        page = pricing.render_pricing(SimpleNamespace(auth_credits=3))
        assert "Онлайн-оплата не подключена" in page
        assert "FACTORY_STRIPE_SECRET_KEY" in page
        assert "<form" not in page

    def test_pricing_with_keys_shows_what_payment_gives(self):
        from factory.services import pricing

        settings = SimpleNamespace(
            auth_credits=3, stripe_secret_key=SECRET, stripe_price_id=PRICE,
            stripe_price_credits=7,
        )
        page = pricing.render_pricing(settings)
        assert "Пополнить кредиты" in page
        assert "7 забегов" in page
        assert "Онлайн-оплата не подключена" not in page
        assert "<form" not in page
        assert SECRET not in page
        assert PRICE not in page

    def test_grant_plan_changes_with_checkout(self):
        from factory.services import pricing

        off = {
            p.key: p for p in pricing.plans(SimpleNamespace(auth_credits=3))
        }["grant"]
        on = {
            p.key: p
            for p in pricing.plans(
                SimpleNamespace(
                    auth_credits=3, stripe_secret_key=SECRET, stripe_price_id=PRICE,
                    stripe_price_credits=7,
                )
            )
        }["grant"]
        assert off.price == "по договорённости"
        assert on.price == "оплата картой"
        assert "7 забегов" in on.credits
        assert "Stripe Checkout" in " ".join(on.lines)

    def test_pricing_page_served_by_app_keeps_the_promise(self, client):
        page = client.get("/pricing").text
        assert "Онлайн-оплата не подключена" in page

    def test_spa_has_the_buy_button_but_hidden_by_default(self):
        page = _spa()
        assert 'data-action="buy-credits"' in page
        assert 'id="acc-buy"' in page
        assert 'style="display:none"' in page
        assert "function renderBilling(" in page
        assert 'buy.style.display = b.configured ? "" : "none"' in page
        assert 'api("/api/billing/checkout"' in page

    def test_spa_says_who_grants_credits(self):
        page = _spa()
        assert "Credits arrive when Stripe confirms the payment" in page
        assert "credits are granted by the owner" in page
