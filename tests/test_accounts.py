"""L63: аккаунты и ключи из UI — magic-link, tenant-ключ, кредиты на забеги.

До L63 доступ выдавался только правкой `.env` (`FACTORY_TENANT_API_KEYS`):
чтобы кто-то получил ключ, владелец вручную придумывал slug и строку ключа.
Здесь проверяется вход из интерфейса: человек оставляет e-mail, получает
одноразовую ссылку `/auth/<токен>`, за ссылкой — аккаунт (он же тенант) со
своим ключом и кредитами на забеги. Ключ аккаунта работает в той же проверке,
что и ключи из `.env`; каждый новый поток списывает один кредит, повторный
запуск существующего — нет; без кредитов API отвечает 402.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from factory.services import accounts

GOOD = "kate@example.com"


@pytest.fixture()
def workdir(tmp_path):
    return tmp_path / "projects"


def _store(tmp_path, **kwargs):
    return accounts.AccountStore(tmp_path / "data" / "accounts.json", **kwargs)


def _login(store, email: str = GOOD):
    """Полный вход: запрос ссылки -> подтверждение -> аккаунт."""
    link = store.request_login(email)
    assert link is not None
    account = store.confirm_login(link.token)
    assert account is not None
    return account


# --------------------------------------------------------------- нормализация


@pytest.mark.parametrize("mail", [GOOD, "  KATE@Example.COM  ", "a.b+c@sub.example.org"])
def test_valid_email_normalizes(mail):
    assert "@" in accounts.valid_email(mail)
    assert accounts.valid_email(mail) == accounts.valid_email(mail).lower()


@pytest.mark.parametrize(
    "bad",
    ["", "   ", "kate", "kate@", "@example.com", "kate@example", "kate @example.com",
     "kate@example.c", "a" * 70 + "@example.com", None],
)
def test_valid_email_rejects_garbage(bad):
    assert accounts.valid_email(bad) == ""


def test_slug_is_deterministic_and_short():
    first = accounts.slug_of(GOOD)
    assert first == accounts.slug_of("  KATE@example.com ")
    assert first.startswith("kate-")
    assert len(first) <= 64
    assert accounts.SLUG_RE.match(first)


def test_different_emails_get_different_slugs():
    assert accounts.slug_of("kate@example.com") != accounts.slug_of("kate@other.com")


def test_slug_of_bad_email_is_empty():
    assert accounts.slug_of("не почта") == ""


def test_slug_of_weird_local_part_is_still_a_slug():
    slug = accounts.slug_of("и.ван+тест@example.com")
    assert accounts.SLUG_RE.match(slug)


def test_new_api_key_is_random_hex():
    a, b = accounts.new_api_key(), accounts.new_api_key()
    assert a != b
    assert len(a) == accounts.KEY_BYTES * 2
    int(a, 16)  # шестнадцатеричная строка


def test_key_hint_hides_the_key():
    key = "0123456789abcdef"
    assert accounts.key_hint(key) == "…cdef"
    assert accounts.key_hint("") == ""


def test_account_public_dict_has_no_key():
    account = accounts.Account(slug="s", email=GOOD, api_key="secret-key-value", credits=2)
    public = account.as_public_dict()
    assert "api_key" not in public
    assert public["key_hint"] == accounts.key_hint("secret-key-value")
    assert public["credits"] == 2
    assert account.as_dict()["api_key"] == "secret-key-value"


def test_account_from_dict_survives_garbage():
    account = accounts.Account.from_dict({"slug": "s", "credits": "abc"})
    assert account.credits == 0
    assert account.email == ""


# --------------------------------------------------------------- ссылка входа


def test_request_login_returns_a_one_time_link(tmp_path):
    store = _store(tmp_path)
    link = store.request_login(GOOD)
    assert link is not None
    assert link.path == f"/auth/{link.token}"
    assert link.expires_at
    assert link.as_dict()["path"] == link.path


def test_request_login_rejects_bad_email(tmp_path):
    assert _store(tmp_path).request_login("не почта") is None


def test_confirm_login_creates_account_with_credits(tmp_path):
    store = _store(tmp_path, auth_credits=4)
    account = _login(store)
    assert account.slug == accounts.slug_of(GOOD)
    assert account.email == GOOD
    assert account.credits == 4
    assert account.api_key
    assert account.created_at and account.last_login_at


def test_confirm_login_default_credits_is_three(tmp_path):
    account = _login(_store(tmp_path))
    assert account.credits == accounts.DEFAULT_CREDITS == 3


def test_confirm_login_honours_explicit_credits(tmp_path):
    store = _store(tmp_path)
    link = store.request_login(GOOD)
    account = store.confirm_login(link.token, credits=9)
    assert account is not None
    assert account.credits == 9


def test_login_link_is_one_time(tmp_path):
    store = _store(tmp_path)
    link = store.request_login(GOOD)
    assert store.confirm_login(link.token) is not None
    assert store.confirm_login(link.token) is None


def test_confirm_login_rejects_unknown_token(tmp_path):
    assert _store(tmp_path).confirm_login("нет-такого") is None
    assert _store(tmp_path).confirm_login("") is None


def test_expired_link_is_refused_and_dropped(tmp_path):
    store = _store(tmp_path)
    link = store.request_login(GOOD)
    data = json.loads(store.path.read_text(encoding="utf-8"))
    data["tokens"][link.token]["expires_at"] = "2000-01-01T00:00:00+00:00"
    store.path.write_text(json.dumps(data), encoding="utf-8")

    assert store.confirm_login(link.token) is None
    left = json.loads(store.path.read_text(encoding="utf-8"))
    assert link.token not in left["tokens"]
    assert left["accounts"] == {}


def test_second_login_keeps_key_and_credits(tmp_path):
    store = _store(tmp_path)
    first = _login(store)
    assert store.spend(first.slug)[0] is True
    second = _login(store)
    assert second.api_key == first.api_key
    assert second.credits == 2  # потраченный кредит не вернулся
    assert second.created_at == first.created_at
    assert second.last_login_at >= first.last_login_at


def test_dead_tokens_are_trimmed_on_new_request(tmp_path):
    store = _store(tmp_path)
    dead = store.request_login(GOOD)
    data = json.loads(store.path.read_text(encoding="utf-8"))
    data["tokens"][dead.token]["expires_at"] = "2000-01-01T00:00:00+00:00"
    store.path.write_text(json.dumps(data), encoding="utf-8")

    store.request_login(GOOD)
    live = json.loads(store.path.read_text(encoding="utf-8"))["tokens"]
    assert dead.token not in live
    assert len(live) == 1


def test_tokens_are_capped(tmp_path, monkeypatch):
    monkeypatch.setattr(accounts, "MAX_TOKENS", 2)
    store = _store(tmp_path)
    for _ in range(4):
        store.request_login(GOOD)
    assert len(json.loads(store.path.read_text(encoding="utf-8"))["tokens"]) == 2


def test_accounts_are_capped(tmp_path, monkeypatch):
    monkeypatch.setattr(accounts, "MAX_ACCOUNTS", 1)
    store = _store(tmp_path)
    _login(store, "one@example.com")
    link = store.request_login("two@example.com")
    assert link is not None
    assert store.confirm_login(link.token) is None


# --------------------------------------------------------------- поиск ключа


def test_by_key_finds_account_and_rejects_others(tmp_path):
    store = _store(tmp_path)
    account = _login(store)
    assert store.by_key(account.api_key).slug == account.slug
    assert store.by_key("чужой-ключ") is None
    assert store.by_key("") is None


def test_get_and_by_email_find_account(tmp_path):
    store = _store(tmp_path)
    account = _login(store)
    assert store.get(account.slug).email == GOOD
    assert store.get("нет-такого") is None
    assert store.by_email("  KATE@example.com ").slug == account.slug
    assert store.by_email("нет@example.com") is None
    assert store.by_email("не почта") is None


def test_balance_is_zero_for_unknown_account(tmp_path):
    assert _store(tmp_path).balance("нет-такого") == 0


def test_store_survives_a_broken_file(tmp_path):
    store = _store(tmp_path)
    store.path.parent.mkdir(parents=True, exist_ok=True)
    store.path.write_text("{не json", encoding="utf-8")
    assert store.list() == []
    account = store.ensure(GOOD, credits=1)
    assert account is not None
    assert store.by_key(account.api_key) is not None


def test_store_survives_unwritable_path(tmp_path):
    blocker = tmp_path / "blocked"
    blocker.write_text("я файл, а не каталог", encoding="utf-8")
    store = accounts.AccountStore(blocker / "accounts.json")
    assert store.list() == []
    assert store.request_login(GOOD) is not None
    assert store.confirm_login("нет") is None
    assert store.ensure(GOOD, credits=1) is not None


def test_broken_rows_are_skipped(tmp_path):
    store = _store(tmp_path)
    store.path.parent.mkdir(parents=True, exist_ok=True)
    store.path.write_text(
        json.dumps({"accounts": {"..плохой": {"email": GOOD}, "no-key": {"email": GOOD}}}),
        encoding="utf-8",
    )
    assert store.list() == []


# --------------------------------------------------------------- кредиты


def test_ensure_creates_once(tmp_path):
    store = _store(tmp_path)
    first = store.ensure(GOOD, credits=2)
    second = store.ensure(GOOD, credits=50)
    assert first is not None and second is not None
    assert second.slug == first.slug
    assert second.credits == 2  # существующему не начисляем повторно
    assert second.api_key == first.api_key


def test_ensure_rejects_bad_email(tmp_path):
    assert _store(tmp_path).ensure("не почта") is None


def test_spend_takes_one_credit(tmp_path):
    store = _store(tmp_path)
    account = _login(store)
    ok, left = store.spend(account.slug)
    assert ok is True
    assert left == account.credits - 1
    assert store.balance(account.slug) == account.credits - 1


def test_spend_refuses_when_empty(tmp_path):
    store = _store(tmp_path, auth_credits=1)
    account = _login(store)
    assert store.spend(account.slug)[0] is True
    assert store.spend(account.slug) == (False, 0)
    assert store.balance(account.slug) == 0


def test_spend_unknown_account_is_refused(tmp_path):
    assert _store(tmp_path).spend("нет-такого") == (False, 0)


def test_grant_adds_credits_and_creates_account(tmp_path):
    store = _store(tmp_path)
    account = store.grant(GOOD, 5)
    assert account is not None
    assert account.credits == 5
    assert account.api_key
    again = store.grant(GOOD, 2)
    assert again is not None
    assert again.credits == 7
    assert again.api_key == account.api_key


def test_grant_rejects_bad_email(tmp_path):
    assert _store(tmp_path).grant("не почта", 5) is None


def test_rotate_key_invalidates_the_old_one(tmp_path):
    store = _store(tmp_path)
    account = _login(store)
    rotated = store.rotate_key(account.slug)
    assert rotated is not None
    assert rotated.api_key != account.api_key
    assert store.by_key(account.api_key) is None
    assert store.by_key(rotated.api_key).slug == account.slug
    assert rotated.credits == account.credits


def test_rotate_key_of_unknown_account(tmp_path):
    assert _store(tmp_path).rotate_key("нет-такого") is None


# --------------------------------------------------------------- настройки


@pytest.fixture()
def env(tmp_path, monkeypatch):
    monkeypatch.setenv("FACTORY_ENV", "test")
    monkeypatch.setenv("FACTORY_LLM_BACKEND", "mock")
    monkeypatch.setenv("FACTORY_CHECKPOINT_DB_PATH", str(tmp_path / "ckpt.sqlite3"))
    monkeypatch.setenv("FACTORY_WORKDIR_ROOT", str(tmp_path / "projects"))
    monkeypatch.setenv("FACTORY_GATES_DIR", str(tmp_path / "gates"))
    from factory.config import clear_settings_cache

    clear_settings_cache()
    yield tmp_path
    clear_settings_cache()


def test_accounts_are_off_by_default(env):
    from factory.config import get_settings

    settings = get_settings()
    assert settings.accounts_enabled is False
    assert settings.auth_credits == 3
    assert Path(settings.accounts_path).name == "accounts.json"


def test_accounts_env_is_read(env, monkeypatch):
    from factory.config import clear_settings_cache, get_settings

    monkeypatch.setenv("FACTORY_ACCOUNTS_ENABLED", "true")
    monkeypatch.setenv("FACTORY_AUTH_CREDITS", "7")
    monkeypatch.setenv("FACTORY_ACCOUNTS_PATH", str(env / "acc" / "accounts.json"))
    clear_settings_cache()
    settings = get_settings()
    assert settings.accounts_enabled is True
    assert settings.auth_credits == 7
    assert Path(settings.accounts_path) == env / "acc" / "accounts.json"


def test_accounts_path_is_not_tenant_isolated(env, monkeypatch):
    """Аккаунты — общий список: по нему тенант и опознаётся."""
    from factory.config import clear_settings_cache, get_settings

    monkeypatch.setenv("FACTORY_TENANT_ID", "beta")
    clear_settings_cache()
    assert Path(get_settings().accounts_path) == Path("data/accounts.json")


# --------------------------------------------------------------- CLI


@pytest.fixture()
def cli(env, monkeypatch, tmp_path):
    monkeypatch.setenv("FACTORY_ACCOUNTS_PATH", str(tmp_path / "cli" / "accounts.json"))
    from factory.config import clear_settings_cache

    clear_settings_cache()
    return tmp_path / "cli" / "accounts.json"


def test_cli_grant_creates_account(cli):
    from typer.testing import CliRunner

    from factory.cli import app

    result = CliRunner().invoke(app, ["account", "grant", GOOD, "7"])
    assert result.exit_code == 0, result.output
    assert "кредитов на забеги 7" in result.output
    store = accounts.AccountStore(cli)
    assert store.by_email(GOOD).credits == 7


def test_cli_grant_rejects_bad_email(cli):
    from typer.testing import CliRunner

    from factory.cli import app

    result = CliRunner().invoke(app, ["account", "grant", "не почта", "3"])
    assert result.exit_code == 2
    assert not cli.exists()


def test_cli_list_says_when_empty(cli):
    from typer.testing import CliRunner

    from factory.cli import app

    result = CliRunner().invoke(app, ["account", "list"])
    assert result.exit_code == 0, result.output
    assert "Аккаунтов нет" in result.output


def test_cli_list_json_hides_the_key(cli):
    from typer.testing import CliRunner

    from factory.cli import app

    accounts.AccountStore(cli).grant(GOOD, 4)
    result = CliRunner().invoke(app, ["account", "list", "--json"])
    assert result.exit_code == 0, result.output
    rows = json.loads(result.stdout)
    assert len(rows) == 1
    assert rows[0]["email"] == GOOD
    assert rows[0]["credits"] == 4
    assert "api_key" not in rows[0]
    assert rows[0]["key_hint"].startswith("…")


def test_cli_rotate_prints_a_new_key(cli):
    from typer.testing import CliRunner

    from factory.cli import app

    store = accounts.AccountStore(cli)
    old = store.grant(GOOD, 1).api_key
    result = CliRunner().invoke(app, ["account", "rotate", GOOD])
    assert result.exit_code == 0, result.output
    fresh = store.by_email(GOOD).api_key
    assert fresh != old
    assert fresh in result.output


def test_cli_rotate_unknown_account_fails(cli):
    from typer.testing import CliRunner

    from factory.cli import app

    result = CliRunner().invoke(app, ["account", "rotate", "nobody@example.com"])
    assert result.exit_code == 1


def test_cli_rotate_rejects_bad_email(cli):
    from typer.testing import CliRunner

    from factory.cli import app

    assert CliRunner().invoke(app, ["account", "rotate", "не почта"]).exit_code == 2


# --------------------------------------------------------------- веб: вход


@pytest.fixture()
def client(tmp_path, monkeypatch, workdir):
    monkeypatch.setenv("FACTORY_ENV", "test")
    monkeypatch.setenv("FACTORY_LLM_BACKEND", "mock")
    monkeypatch.setenv("FACTORY_WORKDIR_ROOT", str(workdir))
    monkeypatch.setenv("FACTORY_CHECKPOINT_DB_PATH", str(tmp_path / "ckpt.sqlite3"))
    monkeypatch.setenv("FACTORY_GATES_DIR", str(tmp_path / "gates"))
    monkeypatch.chdir(tmp_path)

    from factory.config import clear_settings_cache

    clear_settings_cache()
    from fastapi.testclient import TestClient

    from factory.web.app import app

    with TestClient(app) as tc:
        yield tc
    clear_settings_cache()


@pytest.fixture()
def auth(client, monkeypatch):
    """Включить аккаунты и вернуть настройки web-слоя."""
    from factory.config import clear_settings_cache

    monkeypatch.setenv("FACTORY_ACCOUNTS_ENABLED", "true")
    clear_settings_cache()
    return monkeypatch


def _accounts_file() -> Path:
    return Path("data") / "accounts.json"


def _sign_in(client, email: str = GOOD) -> dict:
    """Пройти вход целиком через API: заявка -> ссылка -> аккаунт с ключом."""
    resp = client.post("/api/auth/login", json={"email": email})
    assert resp.status_code == 202, resp.text
    token = resp.json()["path"].rsplit("/", 1)[-1]
    page = client.get(f"/auth/{token}")
    assert page.status_code == 200, page.text
    account = accounts.AccountStore(_accounts_file()).by_email(email)
    assert account is not None
    return account.as_dict()


def test_login_page_is_off_by_default(client):
    resp = client.get("/login")
    assert resp.status_code == 403
    assert "FACTORY_ACCOUNTS_ENABLED" in resp.text


def test_login_page_has_the_form(client, auth):
    resp = client.get("/login")
    assert resp.status_code == 200
    assert "/api/auth/login" in resp.text
    assert 'type="email"' in resp.text
    assert "noindex" in resp.text


def test_login_request_is_forbidden_when_accounts_are_off(client):
    resp = client.post("/api/auth/login", json={"email": GOOD})
    assert resp.status_code == 403
    assert not _accounts_file().exists()


def test_login_request_returns_the_link(client, auth):
    resp = client.post("/api/auth/login", json={"email": GOOD})
    assert resp.status_code == 202
    body = resp.json()
    assert body["requested"] is True
    assert body["path"].startswith("/auth/")
    # L67: адрес абсолютный и без FACTORY_PUBLIC_URL — берётся из самого запроса.
    assert body["url"] == f"http://testserver{body['path']}"
    assert body["expires_at"]
    assert body["emailed"] is False
    assert "не отправляет" in body["detail"]


def test_login_request_uses_public_url(client, auth):
    from factory.config import clear_settings_cache

    auth.setenv("FACTORY_PUBLIC_URL", "https://factory.example.com/")
    clear_settings_cache()
    body = client.post("/api/auth/login", json={"email": GOOD}).json()
    assert body["url"] == f"https://factory.example.com{body['path']}"


def test_login_request_rejects_bad_email(client, auth):
    resp = client.post("/api/auth/login", json={"email": "не почта"})
    assert resp.status_code == 400
    assert not _accounts_file().exists()


def test_auth_link_creates_account_and_shows_the_key(client, auth):
    body = client.post("/api/auth/login", json={"email": GOOD}).json()
    page = client.get(body["path"])
    assert page.status_code == 200
    account = accounts.AccountStore(_accounts_file()).by_email(GOOD)
    assert account is not None
    assert account.api_key in page.text
    assert account.slug in page.text
    assert "кредитов забегов: 3" in page.text
    assert "X-Tenant-Id" in page.text


def test_auth_link_is_one_time(client, auth):
    body = client.post("/api/auth/login", json={"email": GOOD}).json()
    assert client.get(body["path"]).status_code == 200
    assert client.get(body["path"]).status_code == 410


def test_auth_link_unknown_token_is_gone(client, auth):
    assert client.get("/auth/нет-такого").status_code == 410


def test_auth_link_is_off_when_accounts_are_disabled(client):
    assert client.get("/auth/какой-то-токен").status_code == 403


def test_auth_link_is_not_escaped_html(client, auth):
    body = client.post("/api/auth/login", json={"email": GOOD}).json()
    page = client.get(body["path"]).text
    assert "<script>alert" not in page
    assert page.startswith("<!doctype html>")


def test_auth_routes_need_no_api_key(client, auth):
    """Вход — то, через что ключ и получают, поэтому он открыт."""
    from factory.config import clear_settings_cache

    auth.setenv("FACTORY_REQUIRE_API_KEY", "true")
    clear_settings_cache()
    assert client.get("/login").status_code == 200
    resp = client.post("/api/auth/login", json={"email": GOOD})
    assert resp.status_code == 202


# --------------------------------------------------------------- веб: аккаунт


def test_account_view_returns_balance_without_key(client, auth):
    account = _sign_in(client)
    resp = client.get("/api/account", headers={"Authorization": f"Bearer {account['api_key']}"})
    assert resp.status_code == 200
    body = resp.json()
    assert body["slug"] == account["slug"]
    assert body["credits"] == 3
    assert "api_key" not in body
    assert body["key_hint"].startswith("…")


def test_account_view_needs_a_key(client, auth):
    _sign_in(client)
    resp = client.get("/api/account")
    assert resp.status_code == 401
    assert "Bearer" in resp.json()["detail"]


def test_account_view_rejects_a_foreign_key(client, auth):
    _sign_in(client)
    resp = client.get("/api/account", headers={"Authorization": "Bearer foreign-key"})
    assert resp.status_code == 401


def test_account_view_is_404_when_accounts_are_off(client):
    assert client.get("/api/account").status_code == 404


def test_account_key_works_without_tenant_header(client, auth):
    """Ключ аккаунта сам называет тенанта — заголовок не обязателен."""
    from factory.config import clear_settings_cache

    auth.setenv("FACTORY_REQUIRE_API_KEY", "true")
    clear_settings_cache()
    account = _sign_in(client)
    headers = {"Authorization": f"Bearer {account['api_key']}"}
    assert client.get("/api/account", headers=headers).status_code == 200
    assert client.get("/api/threads", headers=headers).status_code == 200


def test_account_key_opens_only_its_own_tenant(client, auth):
    from factory.config import clear_settings_cache

    auth.setenv("FACTORY_REQUIRE_API_KEY", "true")
    clear_settings_cache()
    account = _sign_in(client)
    headers = {"Authorization": f"Bearer {account['api_key']}"}
    client.post("/api/threads/run", json={"thread_id": "own-1"}, headers=headers)
    mine = client.get("/api/threads", headers=headers).json()
    assert any(t["thread_id"] == "own-1" for t in mine["threads"])
    other = client.get(
        "/api/threads",
        headers={
            "X-Tenant-Id": "other-tenant",
            "Authorization": f"Bearer {account['api_key']}",
        },
    )
    assert other.status_code in (401, 403)


def test_api_key_is_still_required_without_any_key(client, auth):
    from factory.config import clear_settings_cache

    auth.setenv("FACTORY_REQUIRE_API_KEY", "true")
    clear_settings_cache()
    _sign_in(client)
    resp = client.get("/api/threads")
    assert resp.status_code == 401
    assert "X-Tenant-Id" in resp.json()["detail"]


def test_env_keys_keep_working_next_to_accounts(client, auth):
    from factory.config import clear_settings_cache

    auth.setenv("FACTORY_TENANT_API_KEYS", "acme:secret1")
    clear_settings_cache()
    resp = client.get(
        "/api/health",
        headers={"X-Tenant-Id": "acme", "Authorization": "Bearer secret1"},
    )
    assert resp.status_code == 200


def test_unknown_tenant_is_forbidden_when_accounts_are_on(client, auth):
    """Аккаунты включены -> X-Tenant-Id без ключа больше не «просто заявление»."""
    _sign_in(client)
    resp = client.get("/api/health", headers={"X-Tenant-Id": "unknown-tenant"})
    assert resp.status_code == 403
    assert "не зарегистрирован" in resp.json()["detail"]


# --------------------------------------------------------------- веб: кредиты


def test_new_thread_spends_a_credit(client, auth):
    account = _sign_in(client)
    headers = {"Authorization": f"Bearer {account['api_key']}"}
    resp = client.post(
        "/api/threads/run", json={"thread_id": "cr-1", "brief": "x"}, headers=headers,
    )
    assert resp.status_code == 200, resp.text
    assert accounts.AccountStore(_accounts_file()).by_email(GOOD).credits == 2


def test_credits_run_out_and_answer_402(client, auth):
    from factory.config import clear_settings_cache

    auth.setenv("FACTORY_AUTH_CREDITS", "1")
    clear_settings_cache()
    account = _sign_in(client)
    headers = {"Authorization": f"Bearer {account['api_key']}"}
    first = client.post("/api/threads/run", json={"thread_id": "cr-2"}, headers=headers)
    assert first.status_code == 200, first.text

    second = client.post("/api/threads/run", json={"thread_id": "cr-3"}, headers=headers)
    assert second.status_code == 402
    detail = second.json()["detail"]
    assert "Кредиты забегов исчерпаны" in detail
    assert "factory account grant" in detail


def test_resume_does_not_spend_a_credit(client, auth):
    from factory.config import clear_settings_cache

    auth.setenv("FACTORY_AUTH_CREDITS", "1")
    clear_settings_cache()
    account = _sign_in(client)
    headers = {"Authorization": f"Bearer {account['api_key']}"}
    assert client.post(
        "/api/threads/run", json={"thread_id": "cr-4"}, headers=headers,
    ).status_code == 200

    again = client.post("/api/threads/run", json={"thread_id": "cr-4"}, headers=headers)
    assert again.status_code == 200, again.text
    assert accounts.AccountStore(_accounts_file()).by_email(GOOD).credits == 0


def test_tenant_without_account_spends_nothing(client, auth):
    """Ключ из `.env` — без аккаунта: кредитов у него нет и не появляется."""
    from factory.config import clear_settings_cache

    auth.setenv("FACTORY_TENANT_API_KEYS", "acme:secret1")
    clear_settings_cache()
    resp = client.post(
        "/api/threads/run",
        json={"thread_id": "cr-5"},
        headers={"X-Tenant-Id": "acme", "Authorization": "Bearer secret1"},
    )
    assert resp.status_code == 200, resp.text
    assert accounts.AccountStore(_accounts_file()).list() == []


def test_granted_credits_let_the_run_through(client, auth):
    account = _sign_in(client)
    headers = {"Authorization": f"Bearer {account['api_key']}"}
    accounts.AccountStore(_accounts_file()).grant(GOOD, 5)
    resp = client.post("/api/threads/run", json={"thread_id": "cr-6"}, headers=headers)
    assert resp.status_code == 200, resp.text
    assert accounts.AccountStore(_accounts_file()).by_email(GOOD).credits == 7


def test_rotate_key_kills_access_immediately(client, auth):
    account = _sign_in(client)
    store = accounts.AccountStore(_accounts_file())
    fresh = store.rotate_key(account["slug"]).api_key
    old = client.get("/api/account", headers={"Authorization": f"Bearer {account['api_key']}"})
    assert old.status_code == 401
    assert client.get(
        "/api/account", headers={"Authorization": f"Bearer {fresh}"},
    ).status_code == 200
