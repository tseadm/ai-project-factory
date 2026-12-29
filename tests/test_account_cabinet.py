"""L67: кабинет аккаунта — экран в SPA, мостик входа, письмо со ссылкой, тарифы.

Шесть дыр, которые закрывает L67:

1. кредиты, реферальная ссылка и ключ жили только в API и на SSR-странице
   `/auth/<токен>` — в дашборде не было ни одного упоминания аккаунта;
2. после входа ключ показывался текстом и его копировали руками в «Настройки»:
   мостика «вошёл → сразу в кабинете» не было, как и кнопки «выйти»;
3. ссылку входа нельзя было получить письмом — она печаталась прямо на `/login`;
4. аккаунты по умолчанию выключены (`FACTORY_ACCOUNTS_ENABLED=false`), и было
   непонятно, что включить, чтобы вход при этом не отдавал ключ по чужому адресу;
5. у фабрики не было страницы тарифов и баланса — кредиты начислял владелец;
6. абсолютные адреса в письмах и редиректах были только при `FACTORY_PUBLIC_URL`.

Проверяется и то, что чекаута страница НЕ обещает: платёжного провайдера нет,
и страница не рисует кнопку «Оплатить».
"""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

import pytest

from factory.services import accounts, pricing

GOOD = "kate@example.com"
SMTP = {
    "FACTORY_PUBLISH_EMAIL_SMTP_HOST": "smtp.example.com",
    "FACTORY_PUBLISH_EMAIL_FROM": "robot@example.com",
}


# --------------------------------------------------- настройки: авто-включение


@pytest.fixture()
def settings_env(tmp_path, monkeypatch):
    """Настройки из окружения без `.env` проекта: иначе локальный файл решает исход."""
    from factory.config import Settings

    monkeypatch.chdir(tmp_path)

    def _make(**env: str):
        for name, value in env.items():
            monkeypatch.setenv(name, value)
        return Settings()

    return _make


def test_accounts_stay_off_without_mail(settings_env):
    """Почты нет — аккаунты выключены: иначе ключ доставался бы по чужому адресу."""
    s = settings_env(FACTORY_AUTH_EMAIL_LINK="false")
    assert s.accounts_enabled is False


def test_accounts_are_auto_enabled_when_mail_is_ready(settings_env):
    """`FACTORY_AUTH_EMAIL_LINK=true` + SMTP -> вход включается сам, без третьего флага."""
    s = settings_env(FACTORY_AUTH_EMAIL_LINK="true", **SMTP)
    assert s.accounts_enabled is True


def test_email_link_without_smtp_keeps_accounts_off(settings_env):
    """Обещанное письмо некому отправить -> аккаунты остаются выключены."""
    s = settings_env(FACTORY_AUTH_EMAIL_LINK="true")
    assert s.accounts_enabled is False


def test_explicit_false_is_respected(settings_env):
    """Явное `FACTORY_ACCOUNTS_ENABLED=false` сильнее авто-включения."""
    s = settings_env(
        FACTORY_ACCOUNTS_ENABLED="false", FACTORY_AUTH_EMAIL_LINK="true", **SMTP
    )
    assert s.accounts_enabled is False


def test_show_link_defaults_to_true(settings_env):
    """Локально ссылка печатается в ответе; письмо её и так прячет."""
    s = settings_env()
    assert s.auth_show_link is True
    assert s.auth_email_link is False


# ------------------------------------------------------- тарифы: только сервис


@pytest.mark.parametrize(
    ("n", "word"),
    [(1, "забег"), (2, "забега"), (3, "забега"), (4, "забега"), (5, "забегов"),
     (11, "забегов"), (12, "забегов"), (14, "забегов"), (21, "забег"),
     (22, "забега"), (25, "забегов"), (0, "забегов")],
)
def test_plural_helper_speaks_russian(n, word):
    """«1 забег / 2 забега / 5 забегов» — не «1 забегов»."""
    assert pricing._one(n) == f"{n} {word}"


def test_plans_take_numbers_from_settings():
    """Цифры на странице — из настроек, а не вписаны в текст."""
    plans = pricing.plans(SimpleNamespace(auth_credits=5, referral_reward=2))
    by_key = {p.key: p for p in plans}
    assert by_key["start"].credits == "5 забегов"
    assert by_key["invite"].credits == "+2 забега за приглашённого"
    assert by_key["start"].price == "0 ₽"


def test_plans_with_zero_credits_do_not_promise_anything():
    plans = pricing.plans(SimpleNamespace(auth_credits=0, referral_reward=0))
    by_key = {p.key: p for p in plans}
    assert by_key["start"].credits == "без бесплатных забегов"
    assert by_key["invite"].credits == "начисление выключено"


def test_plans_survive_broken_settings():
    """Заглушка без полей не должна ронять публичную страницу."""
    plans = pricing.plans(SimpleNamespace())
    assert [p.key for p in plans] == ["start", "invite", "grant"]


def test_grant_plan_says_there_is_no_checkout():
    """Честность: кнопки «Оплатить» нет, кредиты начисляет владелец."""
    grant = {p.key: p for p in pricing.plans(SimpleNamespace(auth_credits=3))}["grant"]
    text = " ".join(grant.lines)
    assert "factory account grant" in text
    assert "Онлайн-оплаты картой пока нет" in text


def test_plan_as_dict_and_line():
    plan = pricing.Plan(key="start", title="Старт", price="0 ₽", credits="3 забега")
    assert plan.as_line() == "Старт · 0 ₽ · 3 забега"
    assert plan.as_dict()["lines"] == []


@pytest.fixture()
def client(tmp_path, monkeypatch):
    monkeypatch.setenv("FACTORY_ENV", "test")
    monkeypatch.setenv("FACTORY_LLM_BACKEND", "mock")
    monkeypatch.setenv("FACTORY_WORKDIR_ROOT", str(tmp_path / "projects"))
    monkeypatch.setenv("FACTORY_CHECKPOINT_DB_PATH", str(tmp_path / "ckpt.sqlite3"))
    monkeypatch.setenv("FACTORY_GATES_DIR", str(tmp_path / "gates"))
    monkeypatch.setenv("FACTORY_ACCOUNTS_ENABLED", "true")
    monkeypatch.chdir(tmp_path)

    from factory.config import clear_settings_cache

    clear_settings_cache()
    from fastapi.testclient import TestClient

    from factory.web.app import _rate_limiter, app

    # L107: потолок писем живёт в общем лимитере процесса — без сброса один
    # тест тратил бы суточную квоту другого.
    _rate_limiter.reset()
    with TestClient(app) as tc:
        yield tc
    _rate_limiter.reset()
    clear_settings_cache()


@pytest.fixture()
def mail_env(client, monkeypatch):
    """Включить доставку ссылки входа письмом и вернуть переключатель настроек."""
    from factory.config import clear_settings_cache

    def _set(**env: str):
        for name, value in env.items():
            monkeypatch.setenv(name, value)
        clear_settings_cache()

    return _set


def _sign_in(client, email: str = GOOD) -> dict:
    """Пройти вход целиком: заявка -> ссылка -> аккаунт с ключом."""
    resp = client.post("/api/auth/login", json={"email": email})
    assert resp.status_code == 202, resp.text
    token = resp.json()["path"].rsplit("/", 1)[-1]
    assert client.get(f"/auth/{token}").status_code == 200
    account = accounts.AccountStore(Path("data") / "accounts.json").by_email(email)
    assert account is not None
    return account.as_dict()


# --------------------------------------------------------------- вход: письмо


def test_login_page_disabled_explains_the_mail_switch(client, monkeypatch):
    """403 объясняет не только флаг, но и как включить вход без дыры в ключах."""
    from factory.config import clear_settings_cache

    monkeypatch.setenv("FACTORY_ACCOUNTS_ENABLED", "false")
    monkeypatch.delenv("FACTORY_AUTH_EMAIL_LINK", raising=False)
    clear_settings_cache()
    resp = client.get("/login")
    assert resp.status_code == 403
    assert "FACTORY_ACCOUNTS_ENABLED" in resp.text
    assert "FACTORY_AUTH_EMAIL_LINK" in resp.text
    assert "/pricing" in resp.text


def test_login_page_always_leads_to_pricing(client):
    assert "/pricing" in client.get("/login").text


def test_login_page_promises_a_letter_when_email_link_is_on(client, mail_env):
    mail_env(FACTORY_AUTH_EMAIL_LINK="true", FACTORY_AUTH_SHOW_LINK="false", **SMTP)
    page = client.get("/login").text
    assert "Ссылка придёт письмом" in page
    assert "Письмо не отправляется" not in page


def test_login_page_says_no_letter_without_email_link(client):
    page = client.get("/login").text
    assert "Письмо не отправляется" in page


def test_login_request_sends_the_link_by_mail(client, mail_env, monkeypatch):
    """Ссылка уходит письмом, а в ответе её нет — ключ получает только ящик."""
    from factory.services import mail as mail_mod

    sent: list[dict] = []

    def fake(cfg, **kw):
        sent.append({"cfg": cfg, **kw})
        return {"ok": True, "message_id": "m1"}

    monkeypatch.setattr(mail_mod, "send_message", fake)
    mail_env(FACTORY_AUTH_EMAIL_LINK="true", FACTORY_AUTH_SHOW_LINK="false", **SMTP)
    body = client.post(
        "/api/auth/login", json={"email": GOOD, "consent": True}
    ).json()
    assert body["emailed"] is True
    assert body["url"] == ""
    assert "Письмо" in body["detail"]
    assert len(sent) == 1
    assert sent[0]["to"] == GOOD
    assert sent[0]["subject"] == "Вход в AI Project Factory"
    assert f"http://testserver{body['path']}" in sent[0]["body"]
    assert sent[0]["headers"]["Auto-Submitted"] == "auto-generated"


def test_login_letter_needs_the_consent_checkbox(client, mail_env, monkeypatch):
    """L106: без отдельной галочки согласия письмо не уходит — и ссылка не родится."""
    from factory.services import mail as mail_mod

    sent: list[dict] = []
    monkeypatch.setattr(
        mail_mod, "send_message", lambda *a, **kw: sent.append(kw) or {"ok": True}
    )
    mail_env(FACTORY_AUTH_EMAIL_LINK="true", FACTORY_AUTH_SHOW_LINK="false", **SMTP)
    resp = client.post("/api/auth/login", json={"email": GOOD})
    assert resp.status_code == 400
    assert "согласие" in resp.json()["detail"]
    assert sent == []

    ok = client.post("/api/auth/login", json={"email": GOOD, "consent": True})
    assert ok.status_code == 202
    assert ok.json()["emailed"] is True
    assert len(sent) == 1


def test_login_letters_have_a_daily_cap_per_visitor(client, mail_env, monkeypatch):
    """L107: ручка открыта людям, а письмо уходит с нашего ящика — потолок на посетителя."""
    from factory.services import mail as mail_mod
    from factory.web.app import LOGIN_MAIL_PER_IP_DAY

    sent: list[dict] = []
    monkeypatch.setattr(
        mail_mod, "send_message", lambda *a, **kw: sent.append(kw) or {"ok": True}
    )
    mail_env(FACTORY_AUTH_EMAIL_LINK="true", FACTORY_AUTH_SHOW_LINK="false", **SMTP)
    headers = {"x-forwarded-for": "203.0.113.7"}
    codes = [
        client.post(
            "/api/auth/login",
            json={"email": GOOD, "consent": True},
            headers=headers,
        ).status_code
        for _ in range(LOGIN_MAIL_PER_IP_DAY + 1)
    ]
    assert codes[:-1] == [202] * LOGIN_MAIL_PER_IP_DAY
    assert codes[-1] == 429
    assert len(sent) == LOGIN_MAIL_PER_IP_DAY


def test_login_letters_cap_is_per_visitor(client, mail_env, monkeypatch):
    """Исчерпанный потолок одного посетителя не запирает вход остальным."""
    from factory.services import mail as mail_mod
    from factory.web.app import LOGIN_MAIL_PER_IP_DAY

    monkeypatch.setattr(mail_mod, "send_message", lambda *a, **kw: {"ok": True})
    mail_env(FACTORY_AUTH_EMAIL_LINK="true", FACTORY_AUTH_SHOW_LINK="false", **SMTP)
    noisy = {"x-forwarded-for": "203.0.113.7"}
    for _ in range(LOGIN_MAIL_PER_IP_DAY + 1):
        client.post(
            "/api/auth/login",
            json={"email": GOOD, "consent": True},
            headers=noisy,
        )
    other = client.post(
        "/api/auth/login",
        json={"email": GOOD, "consent": True},
        headers={"x-forwarded-for": "198.51.100.9"},
    )
    assert other.status_code == 202
    assert other.json()["emailed"] is True


def test_login_page_has_an_unchecked_consent_box(client):
    """Галочка согласия — своя и пустая по умолчанию (требование почтовых AUP)."""
    page = client.get("/login").text
    idx = page.index('name="consent"')
    tag = page[page.rindex("<input", 0, idx) : page.index(">", idx) + 1]
    assert 'type="checkbox"' in tag
    assert "checked" not in tag
    assert "/privacy" in page


def test_login_request_hides_the_link_on_request(client, mail_env):
    """`FACTORY_AUTH_SHOW_LINK=false` убирает ссылку из ответа и без почты."""
    mail_env(FACTORY_AUTH_SHOW_LINK="false")
    body = client.post("/api/auth/login", json={"email": GOOD}).json()
    assert body["path"].startswith("/auth/")
    assert body["url"] == ""
    assert body["emailed"] is False


def test_login_request_shows_the_link_by_default(client):
    body = client.post("/api/auth/login", json={"email": GOOD}).json()
    assert body["url"] == f"http://testserver{body['path']}"


def test_login_request_survives_a_dead_mailbox(client, mail_env, monkeypatch):
    """Почта упала -> вход не ломается, ссылка остаётся на странице входа."""
    from factory.services import mail as mail_mod

    def boom(*a, **kw):
        raise RuntimeError("SMTP лежит")

    monkeypatch.setattr(mail_mod, "send_message", boom)
    mail_env(FACTORY_AUTH_EMAIL_LINK="true", **SMTP)
    resp = client.post("/api/auth/login", json={"email": GOOD, "consent": True})
    assert resp.status_code == 202
    body = resp.json()
    assert body["emailed"] is False
    assert body["url"] == f"http://testserver{body['path']}"


def test_login_request_survives_a_refused_send(client, mail_env, monkeypatch):
    from factory.services import mail as mail_mod

    monkeypatch.setattr(
        mail_mod, "send_message", lambda *a, **kw: {"ok": False, "error": "535"}
    )
    mail_env(FACTORY_AUTH_EMAIL_LINK="true", **SMTP)
    body = client.post(
        "/api/auth/login", json={"email": GOOD, "consent": True}
    ).json()
    assert body["emailed"] is False
    assert body["url"].endswith(body["path"])


def test_login_request_never_writes_the_link_to_the_log(
    client, mail_env, monkeypatch, caplog
):
    """По ссылке входят, поэтому в лог она не попадает — только факт отправки."""
    from factory.services import mail as mail_mod

    monkeypatch.setattr(mail_mod, "send_message", lambda *a, **kw: {"ok": True})
    mail_env(FACTORY_AUTH_EMAIL_LINK="true", **SMTP)
    with caplog.at_level("INFO"):
        body = client.post(
            "/api/auth/login", json={"email": GOOD, "consent": True}
        ).json()
    token = body["path"].rsplit("/", 1)[-1]
    assert token not in caplog.text
    assert GOOD not in caplog.text


# ------------------------------------------- мостик: вошёл -> сразу в кабинете


def test_auth_page_bridges_into_the_cabinet(client):
    """Страница входа отдаёт ссылку с тенантом и ключом во фрагменте адреса."""
    body = client.post("/api/auth/login", json={"email": GOOD}).json()
    token = body["path"].rsplit("/", 1)[-1]
    page = client.get(f"/auth/{token}").text
    account = accounts.AccountStore(Path("data") / "accounts.json").by_email(GOOD)
    assert account is not None
    # Тенант и ключ едут во фрагменте адреса (`&` в href экранирован — так и надо).
    assert f'href="/#acct={account.slug}' in page
    assert f"key={account.api_key}" in page
    assert "Открыть кабинет" in page
    assert "location.replace('/'+a.hash)" in page
    assert "/pricing" in page


def test_auth_page_keeps_the_no_js_fallback(client):
    """Без JS вход тоже работает: ключ, тенант и curl видны текстом."""
    body = client.post("/api/auth/login", json={"email": GOOD}).json()
    token = body["path"].rsplit("/", 1)[-1]
    page = client.get(f"/auth/{token}").text
    account = accounts.AccountStore(Path("data") / "accounts.json").by_email(GOOD)
    assert account is not None
    assert account.api_key in page
    assert "X-Tenant-Id" in page
    assert "кредитов забегов: 3" in page


# ------------------------------------------------------- абсолютные адреса (п.6)


def test_account_view_referral_url_is_absolute_without_public_url(client, monkeypatch):
    """Без FACTORY_PUBLIC_URL реферальная ссылка всё равно абсолютная (из запроса)."""
    monkeypatch.delenv("FACTORY_PUBLIC_URL", raising=False)
    from factory.config import clear_settings_cache

    clear_settings_cache()
    account = _sign_in(client)
    body = client.get(
        "/api/account", headers={"Authorization": f"Bearer {account['api_key']}"}
    ).json()
    ref = body["referral"]
    assert ref["url"].startswith("http://testserver/login?ref=")
    assert ref["url"].endswith(ref["path"])


def test_referral_view_url_is_absolute_without_public_url(client, monkeypatch):
    monkeypatch.delenv("FACTORY_PUBLIC_URL", raising=False)
    from factory.config import clear_settings_cache

    clear_settings_cache()
    account = _sign_in(client)
    body = client.get(
        "/api/referral", headers={"Authorization": f"Bearer {account['api_key']}"}
    ).json()
    assert body["url"].startswith("http://testserver/login?ref=")


# ------------------------------------------------------------ страница тарифов


def test_pricing_page_is_public(client, monkeypatch):
    """Тарифы смотрят до входа: с включённым API-ключом страница всё равно открыта."""
    from factory.config import clear_settings_cache

    monkeypatch.setenv("FACTORY_REQUIRE_API_KEY", "true")
    monkeypatch.setenv("FACTORY_TENANT_API_KEYS", "acme:секрет")
    clear_settings_cache()
    resp = client.get("/pricing")
    assert resp.status_code == 200, resp.text
    assert "Тарифы и кредиты" in resp.text
    # а API под тем же ключом закрыт — свобода только у публичной страницы
    assert client.get("/api/metrics").status_code in (401, 403, 503)


def test_pricing_page_takes_numbers_from_settings(client, monkeypatch):
    from factory.config import clear_settings_cache

    monkeypatch.setenv("FACTORY_AUTH_CREDITS", "7")
    monkeypatch.setenv("FACTORY_REFERRAL_REWARD", "2")
    clear_settings_cache()
    page = client.get("/pricing").text
    assert "7 забегов" in page
    assert "+2 забега" in page


def test_pricing_page_promises_no_checkout(client):
    """Формы оплаты нет — страница не должна рисовать кнопку «Оплатить»."""
    page = client.get("/pricing").text
    assert "<form" not in page
    assert "<button" not in page
    assert "Онлайн-оплаты картой пока нет" in page
    assert "/login" in page


def test_pricing_page_has_canonical_with_public_url(client, monkeypatch):
    from factory.config import clear_settings_cache

    monkeypatch.setenv("FACTORY_PUBLIC_URL", "https://factory.example.com/")
    clear_settings_cache()
    page = client.get("/pricing").text
    assert '<link rel="canonical" href="https://factory.example.com/pricing">' in page


def test_pricing_without_base_has_no_canonical():
    page = pricing.render_pricing(SimpleNamespace(auth_credits=3))
    assert "canonical" not in page


def test_sitemap_lists_pricing(client):
    page = client.get("/sitemap.xml").text
    assert "/pricing" in page


def test_pricing_is_in_the_sitemap_service():
    from factory.services import gallery

    xml = gallery.sitemap(base_url="https://factory.example.com")
    assert "https://factory.example.com/pricing" in xml


# ----------------------------------------------------------------- SPA: аккаунт


def _spa() -> str:
    from factory.web import app as app_mod

    return (Path(app_mod.__file__).parent / "static" / "index.html").read_text(
        encoding="utf-8"
    )


def test_spa_has_the_account_view():
    html = _spa()
    assert 'data-view="account"' in html
    assert 'id="view-account"' in html
    assert 'id="acc-credits"' in html
    assert 'id="acc-key"' in html
    assert 'id="acc-invite"' in html
    assert 'data-action="logout"' in html


def test_spa_account_view_is_wired_into_the_router():
    html = _spa()
    assert 'account: ["Account"' in html
    assert 'if (name === "account") loadAccount();' in html


def test_spa_account_view_reads_the_api_and_hides_the_key():
    html = _spa()
    assert 'api("/api/account")' in html
    assert "a.key_hint" in html
    assert 'type="password"' in html


def test_spa_reads_the_auth_fragment_and_cleans_the_url():
    """Мостик: фрагмент `#acct=&key=` читается в браузере и стирается из адреса."""
    html = _spa()
    assert "function applyAuthHash()" in html
    assert 'h.indexOf("acct=")' in html
    assert "history.replaceState" in html
    assert 'localStorage.setItem("factory.access"' in html
    assert "const fromLogin = applyAuthHash();" in html


def test_spa_logout_clears_the_stored_access():
    html = _spa()
    assert "function logout()" in html
    assert 'localStorage.removeItem("factory.access")' in html
    assert 'toast("Signed out' in html


def test_spa_is_served_with_the_account_view(client):
    """Дашборд отдаётся с экраном аккаунта — не только лежит в репозитории."""
    resp = client.get("/")
    assert resp.status_code == 200
    assert "view-account" in resp.text
