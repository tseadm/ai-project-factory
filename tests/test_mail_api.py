"""Почтовый API по HTTPS: второй транспорт отправки писем (L104).

Зачем он: у Vercel, Render и прочего serverless исходящие порты SMTP
(25/465/587) закрыты хостингом, и «правильно заполненный» ящик молчит —
переменные окружения здоровые, а письмо не уходит. HTTPS на 443 открыт
всегда, поэтому у фабрики появился второй путь: ключ + POST-запрос.

Здесь проверяется всё, что можно проверить без сети:

* выбор провайдера по префиксу ключа (`re_` — Resend, `xkeysib-` — Brevo,
  пара key + secret — Mailjet) и главенство явного `FACTORY_MAIL_API_PROVIDER`;
* что ключ API главнее SMTP-хоста: задан ключ — письмо уходит запросом,
  а не через `_deliver`;
* что тело и заголовки запроса у каждого провайдера свои (Bearer / `api-key`
  / Basic, `to` списком у Resend, `textContent` у Brevo, `Messages` у Mailjet);
* что отказ провайдера в теле ответа с кодом 200 (ловушка Mailjet) — это
  провал, а не «письмо отправлено»;
* что ключ не утекает в текст ошибки и в лог;
* что проба (`probe_transport`), `check_login`, реестр ящиков, авто-включение
  аккаунтов и `factory mail-test` знают про API и не говорят «SMTP не настроен»
  про рабочий ящик.
"""

from __future__ import annotations

import base64
import json

import pytest

from factory.services import mail as mail_mod
from factory.services.mail import (
    API_ENDPOINTS,
    MailApiError,
    MailConfig,
    api_provider_of,
    check_login,
    load_accounts,
    probe_transport,
    send_message,
    transport_of,
)

# --------------------------------------------------------------- окружение


@pytest.fixture()
def mail_env(tmp_path, monkeypatch):
    """Изолированные настройки: ни ящика, ни ключа, ни базы — только своё."""
    for key in (
        "FACTORY_PUBLISH_EMAIL_SMTP_HOST",
        "FACTORY_PUBLISH_EMAIL_SMTP_PORT",
        "FACTORY_PUBLISH_EMAIL_USER",
        "FACTORY_PUBLISH_EMAIL_PASSWORD",
        "FACTORY_PUBLISH_EMAIL_FROM",
        "FACTORY_PUBLISH_EMAIL_TO",
        "FACTORY_PUBLISH_EMAIL_FROM_NAME",
        "FACTORY_PUBLISH_EMAIL_SMTP_TLS",
        "FACTORY_PUBLISH_EMAIL_ACCOUNTS_PATH",
        "FACTORY_MAIL_API_KEY",
        "FACTORY_MAIL_API_SECRET",
        "FACTORY_MAIL_API_PROVIDER",
        "FACTORY_AUTH_EMAIL_LINK",
        "FACTORY_ACCOUNTS_ENABLED",
        "FACTORY_DATABASE_URL",
    ):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setenv("FACTORY_ENV", "test")
    monkeypatch.setenv("FACTORY_LLM_BACKEND", "mock")
    monkeypatch.setenv("FACTORY_CHECKPOINT_DB_PATH", str(tmp_path / "ckpt.sqlite3"))
    monkeypatch.setenv("FACTORY_WORKDIR_ROOT", str(tmp_path / "projects"))
    monkeypatch.setenv("FACTORY_GATES_DIR", str(tmp_path / "gates"))
    monkeypatch.setenv(
        "FACTORY_PUBLISH_EMAIL_ACCOUNTS_PATH", str(tmp_path / "mail_accounts.json"),
    )
    from factory.config import clear_settings_cache

    clear_settings_cache()
    yield tmp_path
    clear_settings_cache()


def _api_cfg(**overrides) -> MailConfig:
    """Ящик, у которого нет ни хоста, ни порта — только ключ и отправитель."""
    data = {
        "sender": "noreply@my-domain.dev",
        "sender_name": "AI Project Factory",
        "api_key": "re_key_1234567890",
        "timeout_seconds": 5.0,
    }
    data.update(overrides)
    return MailConfig(**data)


def _nothing_listening(*args, **kwargs):
    pytest.fail("письмо не должно было уйти этим путём")


# ------------------------------------------------- выбор провайдера и настройки


def test_api_provider_is_detected_by_key_prefix():
    """Владельцу не нужно помнить, чей ключ он вставил: префикс говорит сам."""
    assert api_provider_of("re_abcdef123456") == "resend"
    assert api_provider_of("xkeysib-abcdef123456") == "brevo"
    # Mailjet: API key — просто 32 hex-символа без пометки, его выдаёт secret.
    assert api_provider_of("0123456789abcdef0123456789abcdef", "secret-987") == "mailjet"
    assert api_provider_of("0123456789abcdef0123456789abcdef") == "resend"
    assert api_provider_of("") == ""


def test_explicit_provider_wins_over_prefix():
    """`FACTORY_MAIL_API_PROVIDER` главнее префикса, и опечатку не прячем."""
    assert api_provider_of("re_abcdef123456", explicit="Brevo") == "brevo"
    assert api_provider_of("re_abcdef123456", explicit=" mailjet ") == "mailjet"
    assert api_provider_of("re_abcdef123456", explicit="почта-от-дяди") == "почта-от-дяди"


def test_api_key_is_enough_without_host():
    """Ключ + отправитель — настроенный ящик; хост и порт нужны только SMTP."""
    api = MailConfig(sender="noreply@my-domain.dev", api_key="re_abcdef123456")
    assert api.configured and api.api == "resend"
    assert transport_of(api) == "resend"
    assert transport_of(MailConfig(host="smtp.example", sender="owner@example.com")) == "smtp"
    nothing = MailConfig(sender="owner@example.com")
    assert not nothing.configured and nothing.api == ""
    assert transport_of(nothing) == "none"
    # Отправитель обязателен и здесь: без него письмо не собрать.
    assert not MailConfig(api_key="re_abcdef123456").configured


def test_settings_read_mail_api_fields(mail_env, monkeypatch):
    """`Settings` знает поля ключа API, `from_settings` их не теряет."""
    monkeypatch.setenv("FACTORY_MAIL_API_KEY", "re_env_1234567890")
    monkeypatch.setenv("FACTORY_PUBLISH_EMAIL_FROM", "noreply@my-domain.dev")
    from factory.config import Settings

    settings = Settings(_env_file=None, env="test")
    cfg = MailConfig.from_settings(settings)

    assert settings.mail_api_key == "re_env_1234567890"
    assert cfg.api == "resend"
    assert transport_of(cfg) == "resend"
    assert cfg.configured


# ------------------------------------------------------------- тело запроса


def test_resend_request_goes_to_api_with_bearer(mail_env, monkeypatch):
    """Resend: Bearer-заголовок, `to` списком, доп. заголовки письма — в `headers`."""
    seen: dict = {}

    def fake_post(url, payload, headers, timeout):
        seen.update({"url": url, "payload": payload, "headers": headers, "timeout": timeout})
        return json.dumps({"id": "abc-123"})

    monkeypatch.setattr(mail_mod, "_post_json", fake_post)
    monkeypatch.setattr(mail_mod, "_deliver", _nothing_listening)

    result = send_message(
        _api_cfg(),
        to="owner@shop.ru",
        subject="Тема письма",
        body="Текст письма",
        headers={"List-Unsubscribe": "<https://example.com/u/1>"},
    )

    assert result["ok"] and result["transport"] == "resend"
    assert result["api_id"] == "abc-123"
    assert seen["url"] == API_ENDPOINTS["resend"]
    assert seen["headers"]["Authorization"] == "Bearer re_key_1234567890"
    assert seen["payload"]["to"] == ["owner@shop.ru"]
    assert seen["payload"]["subject"] == "Тема письма"
    assert seen["payload"]["text"] == "Текст письма"
    assert seen["payload"]["headers"]["List-Unsubscribe"] == "<https://example.com/u/1>"
    assert "re_key_1234567890" not in json.dumps(result, ensure_ascii=False)


def test_brevo_request_uses_api_key_header_and_text_content(mail_env, monkeypatch):
    """Brevo: ключ в заголовке `api-key`, тело — `textContent`, отправитель объектом."""
    seen: dict = {}

    def fake_post(url, payload, headers, timeout):
        seen.update({"url": url, "payload": payload, "headers": headers})
        return json.dumps({"messageId": "<2024@brevo>"})

    monkeypatch.setattr(mail_mod, "_post_json", fake_post)
    monkeypatch.setattr(mail_mod, "_deliver", _nothing_listening)

    cfg = _api_cfg(api_key="xkeysib-abcdef123456")
    result = send_message(cfg, to="owner@shop.ru", subject="Тема", body="Текст")

    assert result["ok"] and result["transport"] == "brevo"
    assert result["api_id"] == "<2024@brevo>"
    assert seen["url"] == API_ENDPOINTS["brevo"]
    assert seen["headers"]["api-key"] == "xkeysib-abcdef123456"
    assert "Authorization" not in seen["headers"]
    assert seen["payload"]["sender"] == {
        "email": "noreply@my-domain.dev", "name": "AI Project Factory",
    }
    assert seen["payload"]["to"] == [{"email": "owner@shop.ru"}]
    assert seen["payload"]["textContent"] == "Текст"
    assert "headers" not in seen["payload"], "пустые доп. заголовки не шлём"


def test_mailjet_request_uses_basic_pair_and_messages(mail_env, monkeypatch):
    """Mailjet: Basic из пары key/secret и своя форма тела `Messages`."""
    seen: dict = {}

    def fake_post(url, payload, headers, timeout):
        seen.update({"url": url, "payload": payload, "headers": headers})
        return json.dumps({"Messages": [{"Status": "success", "MessageID": "575244"}]})

    monkeypatch.setattr(mail_mod, "_post_json", fake_post)
    monkeypatch.setattr(mail_mod, "_deliver", _nothing_listening)

    cfg = _api_cfg(
        api_key="0123456789abcdef0123456789abcdef",
        api_secret="secret-9876543210",
        sender="gafur.adm.main@gmail.com",
    )
    result = send_message(cfg, to="owner@shop.ru", subject="Тема", body="Текст")

    assert result["ok"] and result["transport"] == "mailjet"
    assert result["api_id"] == "575244"
    assert seen["url"] == API_ENDPOINTS["mailjet"]
    pair = base64.b64encode(
        b"0123456789abcdef0123456789abcdef:secret-9876543210",
    ).decode("ascii")
    assert seen["headers"]["Authorization"] == f"Basic {pair}"
    message = seen["payload"]["Messages"][0]
    assert message["From"]["Email"] == "gafur.adm.main@gmail.com"
    assert message["To"] == [{"Email": "owner@shop.ru"}]
    assert message["Subject"] == "Тема"
    assert message["TextPart"] == "Текст"
    assert "secret-9876543210" not in json.dumps(result, ensure_ascii=False)


def test_api_key_wins_over_smtp(mail_env, monkeypatch):
    """Ключ задан — письмо уходит по HTTPS, даже если SMTP-хост заполнен."""
    monkeypatch.setattr(
        mail_mod, "_post_json", lambda *a, **kw: json.dumps({"id": "x-1"}),
    )
    monkeypatch.setattr(mail_mod, "_deliver", _nothing_listening)

    cfg = _api_cfg(host="smtp.example", port=587, user="owner@example.com", password="pw")
    result = send_message(cfg, to="owner@shop.ru", subject="Тема", body="Текст")

    assert result["ok"] and result["transport"] == "resend"


# ----------------------------------------------------------------- отказы


def test_mailjet_refusal_in_body_is_failure(mail_env, monkeypatch):
    """HTTP 200 у Mailjet ещё не «принято»: отказ лежит в `Messages[0].Status`."""
    monkeypatch.setattr(
        mail_mod, "_post_json",
        lambda *a, **kw: json.dumps(
            {
                "Messages": [
                    {
                        "Status": "error",
                        "Errors": [{"ErrorMessage": "Sender is not validated"}],
                    },
                ],
            }
        ),
    )

    cfg = _api_cfg(api_key="0123456789abcdef0123456789abcdef", api_secret="secret-9876543210")
    result = send_message(cfg, to="owner@shop.ru", subject="Тема", body="Текст")

    assert result["ok"] is False
    assert result["kind"] == "config", "виновата настройка, а не сеть"
    assert "Sender is not validated" in result["error"]


def test_mailjet_without_secret_is_config_error(mail_env, monkeypatch):
    """Пара key + secret обязательна: без секрета запрос даже не уходит."""
    monkeypatch.setattr(mail_mod, "_post_json", _nothing_listening)
    cfg = _api_cfg(
        api_key="0123456789abcdef0123456789abcdef", api_provider="mailjet",
    )

    result = send_message(cfg, to="owner@shop.ru", subject="Тема", body="Текст")

    assert result["ok"] is False and result["kind"] == "config"
    assert "FACTORY_MAIL_API_SECRET" in result["error"]


def test_unknown_provider_is_named_in_error(mail_env, monkeypatch):
    """Опечатку в провайдере видно сразу, а не «письмо не ушло»."""
    monkeypatch.setattr(mail_mod, "_post_json", _nothing_listening)
    cfg = _api_cfg(api_provider="sendgrid")

    result = send_message(cfg, to="owner@shop.ru", subject="Тема", body="Текст")

    assert result["ok"] is False and result["kind"] == "config"
    assert "sendgrid" in result["error"]
    assert "resend" in result["error"] and "brevo" in result["error"]


def test_api_key_never_leaks_into_error(mail_env, monkeypatch):
    """Провайдеры любят отвечать «invalid api key: re_…» — ключ вырезаем."""
    def boom(url, payload, headers, timeout):
        raise MailApiError("HTTP 401: invalid api key re_key_1234567890", 401)

    monkeypatch.setattr(mail_mod, "_post_json", boom)

    result = send_message(_api_cfg(), to="owner@shop.ru", subject="Тема", body="Текст")

    assert result["ok"] is False
    assert result["kind"] == "auth"
    assert "re_key_1234567890" not in result["error"]
    assert "***" in result["error"]
    assert "resend.com/domains" in result["error"], "подсказка под конкретный сервис"


def test_api_network_error_points_at_proxy(mail_env, monkeypatch):
    """Не дошёл запрос — это сеть: подсказываем про прокси, а не про пароль."""
    def boom(url, payload, headers, timeout):
        raise MailApiError("сеть недоступна: [Errno 61] Connection refused")

    monkeypatch.setattr(mail_mod, "_post_json", boom)

    result = send_message(_api_cfg(), to="owner@shop.ru", subject="Тема", body="Текст")

    assert result["ok"] is False and result["kind"] == "network"
    assert "HTTPS_PROXY" in result["error"]


def test_api_rejection_4xx_is_config_error(mail_env, monkeypatch):
    """400/422 — про адрес отправителя и получателя, а не про сеть."""
    def boom(url, payload, headers, timeout):
        raise MailApiError("HTTP 422: from address not verified", 422)

    monkeypatch.setattr(mail_mod, "_post_json", boom)

    result = send_message(_api_cfg(), to="owner@shop.ru", subject="Тема", body="Текст")

    assert result["ok"] is False and result["kind"] == "config"
    assert "from address not verified" in result["error"]


# -------------------------------------------------------- проба и логин


def test_probe_transport_reports_api_without_socket(mail_env, monkeypatch):
    """У API проба сокетом не нужна: 443 не режут, «настроено» = «доходит»."""
    monkeypatch.setattr(mail_mod, "probe_smtp", _nothing_listening)

    probe = probe_transport(_api_cfg())

    assert probe["configured"] and probe["reachable"]
    assert probe["transport"] == "resend"
    assert "443" in probe["detail"]


def test_probe_transport_keeps_smtp_probe(mail_env, monkeypatch):
    """Ящик без ключа проверяется как раньше — TCP-пробой порта."""
    monkeypatch.setattr(
        mail_mod, "probe_smtp",
        lambda cfg, timeout_seconds=5.0: {
            "configured": True, "reachable": False, "host": cfg.host,
            "port": cfg.port, "detail": "порт закрыт",
        },
    )

    probe = probe_transport(MailConfig(host="smtp.example", sender="owner@example.com"))

    assert probe["transport"] == "smtp"
    assert probe["reachable"] is False
    assert probe["detail"] == "порт закрыт"


def test_check_login_api_does_not_pretend_to_check_key(mail_env):
    """У API нет AUTH: честно говорим «вход по ключу», а не выдумываем «ок»."""
    good = check_login(_api_cfg())
    assert good["ok"] and good["kind"] == "api" and good["transport"] == "resend"
    assert "AUTH" in good["detail"]

    empty = check_login(MailConfig(sender="owner@example.com"))
    assert empty["ok"] is False and empty["kind"] == "config"
    assert "SMTP не настроен" in empty["error"]
    assert "FACTORY_MAIL_API_KEY" in empty["error"], "подсказка про второй путь"


# ------------------------------------------------- реестр, аккаунты, демо


def test_load_accounts_reads_api_account(mail_env, tmp_path):
    """В реестре рядом со SMTP-ящиками может лежать ящик-ключ API."""
    path = tmp_path / "mail_accounts.json"
    path.write_text(
        json.dumps(
            [
                {
                    "from": "noreply@my-domain.dev",
                    "api_key": "re_abcdef123456",
                    "provider": "resend",
                    "sender_name": "AI Project Factory",
                },
                {
                    "from": "owner@example.com",
                    "host": "smtp.example",
                    "user": "owner@example.com",
                },
            ],
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )

    accounts = load_accounts(path)

    assert [cfg.sender for cfg in accounts] == ["noreply@my-domain.dev", "owner@example.com"]
    assert accounts[0].configured and accounts[0].api == "resend"
    assert transport_of(accounts[0]) == "resend"
    assert accounts[1].api == "" and transport_of(accounts[1]) == "smtp"


def test_accounts_auto_enable_with_api_key_and_email_link(mail_env):
    """Вход по ссылке письмом работает и через API — аккаунты включаются сами."""
    from factory.config import Settings

    base = {
        "_env_file": None,
        "env": "test",
        "auth_email_link": True,
        "publish_email_from": "noreply@my-domain.dev",
    }
    without_key = Settings(**base)
    assert without_key.accounts_enabled is False

    with_key = Settings(**base, mail_api_key="re_abcdef123456")
    assert with_key.accounts_enabled is True


def test_public_demo_strips_mail_api_key(mail_env):
    """Анониму на публичном стенде ключ почты не отдаём — иначе писал бы он."""
    from factory.config import Settings
    from factory.web.app import public_demo_settings

    settings = Settings(
        _env_file=None,
        env="test",
        public_demo=True,
        mail_api_key="re_abcdef123456",
        mail_api_secret="secret-9876543210",
        publish_email_from="noreply@my-domain.dev",
    )

    demo = public_demo_settings(settings, "")

    assert demo.mail_api_key == "" and demo.mail_api_secret == ""
    assert settings.mail_api_key == "re_abcdef123456", "кэш владельца не испорчен"


# -------------------------------------------------------- CLI `mail-test`


def test_cli_mail_test_reports_api_transport(mail_env, monkeypatch):
    """`factory mail-test` с ключом API: не «SMTP не настроен», а живой транспорт."""
    from typer.testing import CliRunner

    from factory.cli import app as cli_app

    monkeypatch.setenv("FACTORY_MAIL_API_KEY", "re_env_abcdef123456")
    monkeypatch.setenv("FACTORY_PUBLISH_EMAIL_FROM", "noreply@my-domain.dev")
    monkeypatch.setattr(
        mail_mod, "_post_json", lambda *a, **kw: json.dumps({"id": "abc-777"}),
    )

    result = CliRunner().invoke(cli_app, ["mail-test", "--to", "owner@shop.ru"])

    assert result.exit_code == 0, result.stdout
    assert "Почтовый API resend (HTTPS) — доступен" in result.stdout
    assert "через resend" in result.stdout
    assert "abc-777" in result.stdout


def test_cli_mail_test_login_only_says_api_has_no_auth(mail_env, monkeypatch):
    """`--login-only` с ключом API: «ключ принят», а не «порт None, режим None»."""
    from typer.testing import CliRunner

    from factory.cli import app as cli_app

    monkeypatch.setenv("FACTORY_MAIL_API_KEY", "re_env_abcdef123456")
    monkeypatch.setenv("FACTORY_PUBLISH_EMAIL_FROM", "noreply@my-domain.dev")

    result = CliRunner().invoke(cli_app, ["mail-test", "--login-only"])

    assert result.exit_code == 0, result.stdout
    assert "Ключ принят" in result.stdout
    assert "None" not in result.stdout


def test_cli_mail_test_json_shows_api_transport(mail_env, monkeypatch):
    """В JSON — тот же транспорт, что и в человеческой строке."""
    from typer.testing import CliRunner

    from factory.cli import app as cli_app

    monkeypatch.setenv("FACTORY_MAIL_API_KEY", "xkeysib-abcdef123456")
    monkeypatch.setenv("FACTORY_PUBLISH_EMAIL_FROM", "noreply@my-domain.dev")
    monkeypatch.setattr(
        mail_mod, "_post_json", lambda *a, **kw: json.dumps({"messageId": "m-1"}),
    )

    result = CliRunner().invoke(cli_app, ["mail-test", "--to", "owner@shop.ru", "--json"])

    assert result.exit_code == 0, result.stdout
    # Лог отправки тоже идёт в stdout — берём сам JSON-объект.
    payload = json.loads(result.stdout[result.stdout.index("{"):])
    assert payload["probe"]["transport"] == "brevo"
    assert payload["send"]["transport"] == "brevo"


# ------------------------------------- политика конфиденциальности (L104)


def test_privacy_page_is_public_and_honest(tmp_path, monkeypatch):
    """Политика конфиденциальности отдаётся без ключа и говорит правду.

    Почтовые провайдеры (Mailjet, Brevo, Resend) не пропускают аккаунт к
    отправке, пока у бизнеса нет публичного URL политики — поэтому страница
    обязана открываться анониму и содержать то, что фабрика делает на самом
    деле: одноразовые ссылки входа, отсутствие рассылок, отписка в один клик.
    """
    from fastapi.testclient import TestClient

    monkeypatch.setenv("FACTORY_ENV", "test")
    monkeypatch.setenv("FACTORY_LLM_BACKEND", "mock")
    monkeypatch.setenv("FACTORY_WORKDIR_ROOT", str(tmp_path / "projects"))
    monkeypatch.setenv("FACTORY_CHECKPOINT_DB_PATH", str(tmp_path / "ckpt.sqlite3"))
    monkeypatch.setenv("FACTORY_GATES_DIR", str(tmp_path / "gates"))
    monkeypatch.chdir(tmp_path)

    from factory.config import clear_settings_cache

    clear_settings_cache()
    from factory.web.app import app

    with TestClient(app) as client:
        resp = client.get("/privacy")

    assert resp.status_code == 200, resp.text
    page = resp.text
    assert "Политика конфиденциальности" in page
    assert "транзакционные" in page, "политика не скрывает: рассылок нет"
    assert "/api/unsubscribe" in page, "отписка в один клик названа адресом"
    assert "<form" not in page, "страница ничего не собирает и не отправляет"
