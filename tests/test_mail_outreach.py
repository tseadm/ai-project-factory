"""Почтовый путь наружу, общий журнал отправок, троттлинг и обогащение контактов.

Живую доставку письма на настоящий ящик моками не проверить — для этого есть
`factory mail-test`. Здесь проверяется всё вокруг неё:

* `services/mail.py` — TLS по порту (465 -> implicit, 587 -> STARTTLS), повтор
  на втором стандартном порту только до передачи письма, флаг «письмо уже
  принято» (обрыв на QUIT не приводит к дублю), честный текст ошибки и
  TCP-проба порта;
* `services/sentlog.py` — сквозной журнал «кому уже писали»: dry-run и ошибки
  в лимиты не считаются, битый файл = запрет отправки (fail-closed);
* троттлинг — cooldown по адресу, суточный лимит ящика, лимит на домен и
  пауза между письмами (только после реальной отправки);
* обогащение — e-mail с сайта предприятия (`mailto:` + страница контактов) с
  провенансом `email_source` и без мусорных адресов;
* CLI `factory mail-test` — единственный шаг, который нельзя проверить на моках;
* общий бюджет времени на зеркала Overpass (таймаут × зеркала -> один бюджет).
"""

from __future__ import annotations

import json
import smtplib
import socket
from datetime import UTC, datetime, timedelta

import httpx
import pytest

from factory.agents.prospector import OutreachMessage, Prospector
from factory.domain.gate import GateType
from factory.domain.lead import Lead
from factory.services import enrichment as enrichment_mod
from factory.services import mail as mail_mod
from factory.services import places as places_mod
from factory.services.enrichment import LeadEnricher, contact_links, find_email
from factory.services.mail import MailConfig, diallist, probe_smtp, send_message, tls_mode
from factory.services.optout import OptOutStore
from factory.services.permissions import GateRegistry
from factory.services.places import LeadQuery, PlacesSource
from factory.services.sentlog import (
    DuplicateContactError,
    LedgerError,
    SentLedger,
    ThrottledError,
)

# --------------------------------------------------------------------- helpers


@pytest.fixture()
def outreach_env(tmp_path, monkeypatch):
    """Изолированное окружение: свои каталоги/гейты/журналы, LLM — mock."""
    for key in (
        "FACTORY_AUTO_APPROVE_GATES",
        "FACTORY_OUTREACH_ENABLED",
        "FACTORY_OUTREACH_LIVE_SEARCH",
        "FACTORY_OUTREACH_CENTER",
        "FACTORY_OUTREACH_AREA",
        "FACTORY_OUTREACH_MAX_LEADS",
        "FACTORY_OUTREACH_COOLDOWN_DAYS",
        "FACTORY_OUTREACH_DAILY_LIMIT",
        "FACTORY_OUTREACH_DOMAIN_LIMIT",
        "FACTORY_OUTREACH_SEND_DELAY_SECONDS",
        "FACTORY_OUTREACH_ENRICH",
        "FACTORY_PUBLISH_EMAIL_SMTP_HOST",
        "FACTORY_PUBLISH_EMAIL_SMTP_PORT",
        "FACTORY_PUBLISH_EMAIL_USER",
        "FACTORY_PUBLISH_EMAIL_PASSWORD",
        "FACTORY_PUBLISH_EMAIL_FROM",
        "FACTORY_PUBLISH_EMAIL_TO",
        "FACTORY_PUBLISH_EMAIL_FROM_NAME",
        "FACTORY_PUBLISH_EMAIL_SMTP_TLS",
        "FACTORY_PUBLISH_EMAIL_ACCOUNTS_PATH",
    ):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setenv("FACTORY_ENV", "test")
    monkeypatch.setenv("FACTORY_LLM_BACKEND", "mock")
    monkeypatch.setenv("FACTORY_CHECKPOINT_DB_PATH", str(tmp_path / "ckpt.sqlite3"))
    monkeypatch.setenv("FACTORY_WORKDIR_ROOT", str(tmp_path / "projects"))
    monkeypatch.setenv("FACTORY_GATES_DIR", str(tmp_path / "gates"))
    monkeypatch.setenv("FACTORY_OPTOUT_PATH", str(tmp_path / "optout.json"))
    monkeypatch.setenv("FACTORY_OUTREACH_SENT_PATH", str(tmp_path / "sent.json"))
    # Реестр ящиков — в tmp: в рабочем data/ лежат настоящие пароли, и тест
    # не должен отправлять письмо с живого ящика.
    monkeypatch.setenv(
        "FACTORY_PUBLISH_EMAIL_ACCOUNTS_PATH", str(tmp_path / "mail_accounts.json"),
    )
    from factory.config import clear_settings_cache

    clear_settings_cache()
    yield tmp_path
    clear_settings_cache()


def _cfg(**overrides) -> MailConfig:
    data = {
        "host": "smtp.example",
        "port": 587,
        "user": "owner@example.com",
        "password": "app-password",
        "sender": "owner@example.com",
        "sender_name": "Владелец продукта",
        "timeout_seconds": 5.0,
    }
    data.update(overrides)
    return MailConfig(**data)


class _RecordingSMTP:
    """SMTP-двойник: пишет вызовы и умеет падать на нужном шаге.

    `fail_open` — сбой до передачи письма (соединение/порт закрыт);
    `fail_login` — отказ логина; `fail_exit` — обрыв на QUIT, то есть уже
    ПОСЛЕ DATA, когда сервер письмо принял.
    """

    calls: list = []
    sent: list = []
    fail_open: dict = {}
    fail_login: dict = {}
    fail_exit: dict = {}

    def __init__(self, host=None, port=None, timeout=None, context=None):
        self.host = host
        self.port = int(port or 0)
        self.timeout = timeout
        self.context = context
        _RecordingSMTP.calls.append(("open", self.port))
        error = _RecordingSMTP.fail_open.get(self.port)
        if error is not None:
            raise error

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        error = _RecordingSMTP.fail_exit.get(self.port)
        if error is not None:
            raise error
        return False

    def ehlo(self):
        _RecordingSMTP.calls.append(("ehlo", self.port))

    def starttls(self, context=None):
        self.context = context
        _RecordingSMTP.calls.append(("starttls", self.port))

    def login(self, user, password):
        _RecordingSMTP.calls.append(("login", self.port, user))
        error = _RecordingSMTP.fail_login.get(self.port)
        if error is not None:
            raise error

    def send_message(self, message):
        _RecordingSMTP.sent.append((self.port, message))


@pytest.fixture()
def smtp(monkeypatch):
    """Подменить SMTP-транспорт, не трогая сеть."""
    _RecordingSMTP.calls = []
    _RecordingSMTP.sent = []
    _RecordingSMTP.fail_open = {}
    _RecordingSMTP.fail_login = {}
    _RecordingSMTP.fail_exit = {}
    monkeypatch.setattr(mail_mod.smtplib, "SMTP", _RecordingSMTP)
    monkeypatch.setattr(mail_mod.smtplib, "SMTP_SSL", _RecordingSMTP)
    return _RecordingSMTP


def _lead(**overrides) -> Lead:
    data = {
        "name": "Цветочная лавка «Ромашка»",
        "address": "ул. Ленина, 12",
        "city": "Москва",
        "email": "Hello@Romashka.example",
        "phone": "+7 900 000-00-01",
        "website": "https://romashka.example",
        "source": "osm",
        "source_url": "https://www.openstreetmap.org/node/1",
        "license": "ODbL 1.0",
    }
    data.update(overrides)
    return Lead(**data)


def _public_gate(registry: GateRegistry, unlocks: list[str], project_id: str = "p1"):
    return registry.create(
        gate_type=GateType.PUBLIC_COMMUNICATION,
        project_id=project_id,
        description="Письма предприятиям?",
        context={},
        unlocks=unlocks,
    )


# ------------------------------------------------------- services/mail.py: TLS


def test_mail_config_configured_needs_host_and_sender():
    assert MailConfig(host="smtp.example", sender="a@b.ru").configured is True
    assert MailConfig(host="", sender="a@b.ru").configured is False
    assert MailConfig(host="smtp.example", sender="").configured is False


def test_mail_config_from_settings_reads_prefixed_fields():
    class _Settings:
        publish_email_smtp_host = " smtp.yandex.ru "
        publish_email_smtp_port = 465
        publish_email_user = "owner@yandex.ru"
        publish_email_password = "secret"
        publish_email_from = "owner@yandex.ru"
        publish_email_from_name = "Иван"
        publish_timeout_seconds = 9.0
        publish_email_smtp_tls = "auto"

    cfg = MailConfig.from_settings(_Settings())
    assert cfg.host == "smtp.yandex.ru"
    assert cfg.port == 465
    assert cfg.sender == "owner@yandex.ru"
    assert cfg.sender_name == "Иван"
    assert cfg.tls == "auto"
    assert cfg.configured is True


def test_tls_mode_maps_port_and_explicit_settings():
    assert tls_mode(465) == "implicit", "465 — implicit TLS (Gmail/Яндекс)"
    assert tls_mode(587) == "starttls"
    assert tls_mode(2525) == "starttls"
    assert tls_mode(587, "ssl") == "implicit"
    assert tls_mode(465, "none") == "none"
    assert tls_mode(25, "starttls") == "starttls"


def test_diallist_falls_back_only_between_standard_ports():
    assert diallist(465) == [("implicit", 465), ("starttls", 587)]
    assert diallist(587) == [("starttls", 587), ("implicit", 465)]
    # Нестандартный порт (2525 у Render, корпоративный relay) — не угадываем.
    assert diallist(2525) == [("starttls", 2525)]
    assert diallist(587, "none") == [("none", 587)]


# --------------------------------------------------- services/mail.py: отправка


def test_send_message_requires_target(smtp):
    result = send_message(_cfg(), to="  ", subject="Тема", body="Текст")
    assert result["ok"] is False
    assert result["kind"] == "config"
    assert "адресат" in result["error"]
    assert smtp.sent == []


def test_send_message_without_smtp_is_config_error(smtp):
    result = send_message(
        MailConfig(), to="lead@shop.ru", subject="Тема", body="Текст",
    )
    assert result["ok"] is False
    assert result["kind"] == "config"
    assert "SMTP не настроен" in result["error"]
    assert smtp.sent == []


def test_send_message_uses_starttls_and_sets_headers(smtp):
    result = send_message(
        _cfg(), to="lead@shop.ru", subject="Письмо", body="Текст письма",
        headers={"List-Unsubscribe": "<mailto:unsub@example.com>"},
    )

    assert result["ok"] is True
    assert result["port"] == 587
    assert result["mode"] == "starttls"
    assert result["attempts"] == 1
    assert result["message_id"].startswith("<")
    assert len(smtp.sent) == 1

    port, letter = smtp.sent[0]
    assert port == 587
    assert letter["To"] == "lead@shop.ru"
    assert letter["Subject"] == "Письмо"
    assert "Владелец продукта" in letter["From"], "имя отправителя попадает в From"
    assert letter["Message-ID"] == result["message_id"]
    assert letter["Date"], "без Date письмо чаще уходит в спам"
    assert letter["List-Unsubscribe"] == "<mailto:unsub@example.com>"
    assert ("starttls", 587) in smtp.calls
    assert ("login", 587, "owner@example.com") in smtp.calls


def test_send_message_falls_back_to_implicit_port(smtp):
    """Порт 587 закрыт хостингом -> та же попытка на 465 (implicit TLS)."""
    smtp.fail_open = {587: ConnectionRefusedError("connection refused")}

    result = send_message(_cfg(), to="lead@shop.ru", subject="Тема", body="Текст")

    assert result["ok"] is True
    assert result["port"] == 465
    assert result["mode"] == "implicit"
    assert result["attempts"] == 2
    assert len(smtp.sent) == 1, "письмо ушло один раз"


def test_send_message_does_not_resend_after_data(smtp):
    """Обрыв на QUIT после DATA — не повод отправлять второй экземпляр."""
    smtp.fail_exit = {587: smtplib.SMTPServerDisconnected("bye")}

    result = send_message(_cfg(), to="lead@shop.ru", subject="Тема", body="Текст")

    assert result["ok"] is True
    assert result["attempts"] == 1, "после DATA повтор на другом порту не делается"
    assert len(smtp.sent) == 1


def test_send_message_auth_error_is_reported_without_retry(smtp):
    smtp.fail_login = {587: smtplib.SMTPAuthenticationError(535, b"bad credentials")}

    result = send_message(_cfg(), to="lead@shop.ru", subject="Тема", body="Текст")

    assert result["ok"] is False
    assert result["kind"] == "auth"
    assert result["attempts"] == 1, "второй порт даст ту же ошибку логина"
    assert "логин" in result["error"]
    assert "пароль приложения" in result["error"]


def test_send_message_network_error_mentions_blocked_ports(smtp):
    smtp.fail_open = {
        587: OSError("Network is unreachable"),
        465: OSError("Network is unreachable"),
    }

    result = send_message(_cfg(), to="lead@shop.ru", subject="Тема", body="Текст")

    assert result["ok"] is False
    assert result["kind"] == "network"
    assert result["attempts"] == 2
    assert "Render" in result["error"], "владельцу нужна подсказка про порты хостинга"


# ------------------------------------------------------- services/mail.py: проба


def test_probe_smtp_without_config_is_not_configured():
    probe = probe_smtp(MailConfig())
    assert probe["configured"] is False
    assert probe["reachable"] is False
    assert "SMTP не настроен" in probe["detail"]


def test_probe_smtp_reports_open_port(monkeypatch):
    opened: list = []

    class _Conn:
        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

    def fake(address, timeout=None):
        opened.append((address, timeout))
        return _Conn()

    monkeypatch.setattr(mail_mod.socket, "create_connection", fake)

    probe = probe_smtp(_cfg(port=465), timeout_seconds=3.0)

    assert probe["configured"] is True
    assert probe["reachable"] is True
    assert probe["port"] == 465
    assert opened == [(("smtp.example", 465), 3.0)]


def test_probe_smtp_reports_blocked_port(monkeypatch):
    def fake(address, timeout=None):
        raise OSError("Network is unreachable")

    monkeypatch.setattr(mail_mod.socket, "create_connection", fake)

    probe = probe_smtp(_cfg())

    assert probe["reachable"] is False
    assert "2525" in probe["detail"], "подсказка про порт 2525 / HTTPS API"


# ------------------------------------------------------------- services/sentlog


@pytest.fixture()
def ledger(tmp_path):
    return SentLedger(tmp_path / "outreach_sent.json")


def test_ledger_absent_file_is_empty(ledger):
    assert ledger.entries() == []
    assert ledger.already_sent("lead@shop.ru") is None
    assert ledger.count_today() == 0


def test_ledger_records_and_finds_repeat(ledger):
    ledger.record("Hello@Shop.RU", lead_id="l1", project_id="p1", subject="Тема")

    entries = ledger.entries()
    assert len(entries) == 1
    assert entries[0]["email"] == "hello@shop.ru"
    assert entries[0]["domain"] == "shop.ru"
    assert entries[0]["project_id"] == "p1"
    assert "sent_at" in entries[0]

    found = ledger.already_sent("HELLO@shop.ru", days=30)
    assert found is not None, "адрес сравнивается нормализованным"
    assert found["lead_id"] == "l1"
    assert ledger.already_sent("hello@shop.ru", days=0) is None, "0 дней = проверка выкл."


def test_ledger_ignores_dry_run_and_errors(ledger):
    """Dry-run и ошибка — не «писали»: в cooldown и лимиты не идут."""
    ledger.record("dry@shop.ru", dry_run=True, status="sent")
    ledger.record("fail@shop.ru", dry_run=False, status="error")

    assert ledger.already_sent("dry@shop.ru") is None
    assert ledger.already_sent("fail@shop.ru") is None
    assert ledger.count_today() == 0
    assert ledger.count_today_domain("shop.ru") == 0
    assert len(ledger.entries()) == 2, "в журнале попытки остаются"


def test_ledger_counts_daily_and_per_domain(ledger):
    ledger.record("a@one.ru", dry_run=False)
    ledger.record("b@one.ru", dry_run=False)
    ledger.record("c@two.ru", dry_run=False)
    ledger.record("d@two.ru", dry_run=True)

    assert ledger.count_today() == 3
    assert ledger.count_today_domain("one.ru") == 2
    assert ledger.count_today_domain("two.ru") == 1, "dry-run на домен не считается"


def test_ledger_cooldown_window(ledger):
    old = (datetime.now(UTC) - timedelta(days=40)).isoformat()
    ledger.path.write_text(
        json.dumps({
            "version": 1,
            "entries": [{
                "email": "a@shop.ru", "domain": "shop.ru", "dry_run": False,
                "status": "sent", "sent_at": old,
            }],
        }),
        encoding="utf-8",
    )

    assert ledger.already_sent("a@shop.ru", days=30) is None, "40 дней назад — вне cooldown"
    assert ledger.already_sent("a@shop.ru", days=60) is not None


def test_ledger_broken_file_fails_closed(ledger):
    ledger.path.write_text("{ это не json", encoding="utf-8")

    with pytest.raises(LedgerError):
        ledger.entries()
    with pytest.raises(LedgerError):
        ledger.already_sent("a@shop.ru")


def test_ledger_record_resets_broken_file_with_backup(ledger):
    ledger.path.write_text("{ это не json", encoding="utf-8")

    ledger.record("a@shop.ru")

    assert len(ledger.entries()) == 1
    backup = ledger.path.with_name(ledger.path.name + ".broken")
    assert backup.exists(), "испорченный журнал сохраняется, а не затирается молча"


def test_ledger_rejects_garbage_address(ledger):
    with pytest.raises(ValueError):
        ledger.record("   ")
    assert ledger.entries() == []


def test_ledger_survives_new_instance(tmp_path):
    """Журнал общий: другой процесс (другой проект) видит те же записи."""
    path = tmp_path / "sent.json"
    SentLedger(path).record("lead@shop.ru", project_id="p1")

    other = SentLedger(path)
    assert other.already_sent("lead@shop.ru") is not None
    assert other.entries()[0]["project_id"] == "p1"


# ------------------------------------------------------------------ троттлинг


def _ready_to_send(tmp_path, ledger: SentLedger, **overrides):
    from factory.config import get_settings
    from factory.llm import LLMClient

    registry = GateRegistry(get_settings())
    lead = _lead()
    gate = _public_gate(registry, [lead.contact_action])
    gate.approve(decided_by="owner", comment="разрешаю")
    options = {
        "optout": OptOutStore(tmp_path / "optout.json"),
        "sent": ledger,
        "project_id": "p1",
    }
    options.update(overrides)
    prospector = Prospector(
        LLMClient(get_settings()), places=PlacesSource(live=False), **options,
    )
    return prospector, gate, lead


def test_send_is_blocked_when_address_already_written(outreach_env, ledger):
    """Другой проект уже писал этому адресату -> повтор запрещён (cooldown)."""
    ledger.record("hello@romashka.example", project_id="p0", status="sent")
    prospector, gate, lead = _ready_to_send(outreach_env, ledger)

    with pytest.raises(DuplicateContactError) as err:
        prospector.send(OutreachMessage(subject="Тема", body="Текст"), lead, gate)

    assert "уже отправлялось" in str(err.value)
    assert "30 дн." in str(err.value)


def test_daily_limit_blocks_sending(outreach_env, ledger):
    ledger.record("other@somewhere.ru", dry_run=False)
    prospector, gate, lead = _ready_to_send(outreach_env, ledger, daily_limit=1)

    with pytest.raises(ThrottledError) as err:
        prospector.send(OutreachMessage(subject="Тема", body="Текст"), lead, gate)

    assert "суточный лимит" in str(err.value)


def test_domain_limit_blocks_sending(outreach_env, ledger):
    ledger.record("a@romashka.example", dry_run=False)
    ledger.record("b@romashka.example", dry_run=False)
    prospector, gate, lead = _ready_to_send(outreach_env, ledger, domain_limit=2)

    with pytest.raises(ThrottledError) as err:
        prospector.send(OutreachMessage(subject="Тема", body="Текст"), lead, gate)

    assert "на домен romashka.example" in str(err.value)


def test_broken_ledger_blocks_sending(outreach_env, ledger):
    ledger.path.write_text("не json", encoding="utf-8")
    prospector, gate, lead = _ready_to_send(outreach_env, ledger)

    with pytest.raises(ThrottledError) as err:
        prospector.send(OutreachMessage(subject="Тема", body="Текст"), lead, gate)

    assert "журнал отправок недоступен" in str(err.value)


def test_dry_run_is_written_to_ledger_but_does_not_block(outreach_env, ledger):
    """Dry-run честно попадает в журнал, но письма не было — писать можно снова."""
    prospector, gate, lead = _ready_to_send(outreach_env, ledger)
    message = OutreachMessage(subject="Тема", body="Текст")

    record = prospector.send(message, lead, gate)
    assert record["dry_run"] is True
    assert record["project_id"] == "p1"

    entries = ledger.entries()
    assert len(entries) == 1
    assert entries[0]["dry_run"] is True
    assert entries[0]["project_id"] == "p1"
    assert ledger.already_sent(lead.email) is None

    assert prospector.send(message, lead, gate)["dry_run"] is True


def test_real_send_writes_ledger_and_blocks_repeat(outreach_env, ledger, smtp):
    prospector, gate, lead = _ready_to_send(outreach_env, ledger, mail=_cfg())
    message = OutreachMessage(subject="Тема", body="Текст")

    record = prospector.send(message, lead, gate)
    assert record["dry_run"] is False
    assert record["message_id"].startswith("<")

    entry = ledger.entries()[0]
    assert entry["dry_run"] is False
    assert entry["status"] == "sent"
    assert entry["message_id"] == record["message_id"]

    with pytest.raises(DuplicateContactError):
        prospector.send(message, lead, gate)
    assert len(smtp.sent) == 1, "второе письмо не ушло"


def test_send_pause_applies_only_to_real_letters(outreach_env, ledger, smtp, monkeypatch):
    from factory.agents import prospector as prospector_mod

    slept: list[float] = []

    class _FakeTime:
        @staticmethod
        def sleep(seconds: float) -> None:
            slept.append(seconds)

    monkeypatch.setattr(prospector_mod, "time", _FakeTime)

    dry, gate, lead = _ready_to_send(outreach_env, ledger, send_delay_seconds=3.0)
    dry.send(OutreachMessage(subject="Тема", body="Текст"), lead, gate)
    assert slept == [], "dry-run: пауза не нужна, письмо никуда не шло"

    real, gate2, lead2 = _ready_to_send(
        outreach_env,
        SentLedger(outreach_env / "sent_real.json"),
        send_delay_seconds=3.0,
        mail=_cfg(),
    )
    real.send(OutreachMessage(subject="Тема", body="Текст"), lead2, gate2)
    assert slept == [3.0]


# ------------------------------------------------------------- статусы в графе


def test_publish_marks_duplicate_and_throttled(outreach_env):
    """Журнал отправок в графе честный: duplicate и throttled — разные статусы."""
    from factory.config import clear_settings_cache

    clear_settings_cache()
    from factory.graph.builder import create_factory_graph
    from factory.graph.nodes import publish_node

    graph = create_factory_graph()
    try:
        repeated = _lead()
        same_domain = _lead(
            name="Лавка «Домен»",
            email="no@lavka.example",
            source_url="https://www.openstreetmap.org/node/5",
        )
        ledger = SentLedger(graph.deps.llm.settings.outreach_sent_path)
        ledger.record("hello@romashka.example", project_id="p0")
        for index in range(3):
            ledger.record(f"lead{index}@lavka.example", project_id="p0")

        gate = graph.gates.create(
            gate_type=GateType.PUBLIC_COMMUNICATION,
            project_id="p4",
            description="Письма предприятиям?",
            context={},
            unlocks=[
                "publish:telegram",
                repeated.contact_action,
                same_domain.contact_action,
            ],
        )
        graph.gates.decide(gate.gate_id, approved=True, comment="разрешаю")
        state = {
            "project_id": "p4",
            "publish_gate_id": gate.gate_id,
            "growth_draft": {
                "platform": "telegram",
                "title": "Запуск",
                "body": "Черновик поста",
                "ai_disclosure_required": True,
                "suggested_hashtags": [],
            },
            "leads": [repeated.model_dump(), same_domain.model_dump()],
            "outreach_draft": {
                repeated.lead_id: {"subject": "Тема", "body": "Текст", "ai_disclosure": True},
                same_domain.lead_id: {"subject": "Тема", "body": "Текст", "ai_disclosure": True},
            },
        }

        log = publish_node(state, graph.deps)["outreach_log"]

        assert [item["status"] for item in log] == ["duplicate", "throttled"]
        assert "уже отправлялось" in log[0]["reason"]
        assert "на домен lavka.example" in log[1]["reason"]
    finally:
        graph.close()


# --------------------------------------------------------------- обогащение


def test_find_email_prefers_mailto():
    html = (
        '<a href="mailto:zakaz@romashka.example?subject=hi">Почта</a>'
        "<p>или пишите на hello@romashka.example</p>"
    )
    assert find_email(html) == "zakaz@romashka.example"


def test_find_email_skips_service_and_junk_addresses():
    html = (
        '<a href="mailto:noreply@shop.ru">Не отвечать</a>'
        "<p>sentry@o1.ingest.sentry.io</p>"
        '<img src="/assets/logo@2x.png">'
        "<p>info@shop.ru</p>"
    )
    assert find_email(html) == "info@shop.ru"


def test_find_email_returns_empty_when_nothing_relevant():
    assert find_email("<p>Звоните нам!</p>") == ""
    assert find_email("") == ""


def test_contact_links_finds_contact_and_about_pages():
    html = (
        '<a href="/contacts">Контакты</a>'
        '<a href="about-us.html">О нас</a>'
        '<a href="mailto:info@shop.ru">Почта</a>'
        '<a href="#top">Наверх</a>'
        '<a href="/catalog">Каталог</a>'
    )
    links = contact_links(html, "https://shop.ru")

    assert links == ["https://shop.ru/contacts", "https://shop.ru/about-us.html"]
    assert all(link.startswith("https://shop.ru") for link in links)


class _Site:
    """Двойник httpx.Client: отдаёт заранее заданные страницы по URL."""

    pages: dict[str, str] = {}
    visited: list[str] = []
    boom: Exception | None = None

    def __init__(self, *args, **kwargs):
        self.kwargs = kwargs

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def get(self, url):
        _Site.visited.append(url)
        if _Site.boom is not None:
            raise _Site.boom
        if url not in _Site.pages:
            return _Resp("", 404)
        return _Resp(_Site.pages[url])


class _Resp:
    def __init__(self, text: str = "", status_code: int = 200):
        self.text = text
        self.status_code = status_code


@pytest.fixture()
def site(monkeypatch):
    _Site.pages = {}
    _Site.visited = []
    _Site.boom = None
    monkeypatch.setattr(enrichment_mod.httpx, "Client", _Site)
    return _Site


def test_enricher_takes_email_from_home_page(site):
    site.pages = {
        "https://fler.example": '<a href="mailto:studio@fler.example">Написать</a>',
    }
    lead = _lead(name="Студия «Флёр»", email="", website="https://fler.example")

    enriched = LeadEnricher().enrich(lead)

    assert enriched.email == "studio@fler.example"
    assert enriched.email_source == "website"
    assert enriched.can_email is True


def test_enricher_follows_contact_page(site):
    site.pages = {
        "https://fler.example": '<a href="/contacts">Контакты</a>',
        "https://fler.example/contacts": "<p>Пишите: opt@fler.example</p>",
    }
    lead = _lead(name="Студия «Флёр»", email="", website="https://fler.example")

    enriched = LeadEnricher().enrich(lead)

    assert enriched.email == "opt@fler.example"
    assert enriched.email_source == "contact_page"
    assert "https://fler.example/contacts" in site.visited


def test_enricher_tries_well_known_paths_without_links(site):
    site.pages = {
        "https://fler.example": "<h1>Цветы</h1>",
        "https://fler.example/contact": "<p>opt@fler.example</p>",
    }
    lead = _lead(email="", website="fler.example")

    enriched = LeadEnricher().enrich(lead)

    assert enriched.email == "opt@fler.example"
    assert enriched.email_source == "contact_page", "сайт без схемы -> https"


def test_enricher_never_raises_on_network_error(site):
    site.boom = httpx.ConnectError("network is unreachable")
    lead = _lead(name="Студия «Флёр»", email="", website="https://fler.example")

    enriched = LeadEnricher().enrich(lead)

    assert enriched.email == ""
    assert enriched.email_source == ""
    assert enriched.contact_channel == "website_form", "лид остаётся как был"


def test_enricher_skips_leads_without_website_or_with_email(site):
    site.pages = {"https://fler.example": "opt@fler.example"}

    with_email = _lead()
    assert LeadEnricher().enrich(with_email).email == "hello@romashka.example"

    no_site = _lead(email="", website="")
    assert LeadEnricher().enrich(no_site).email == ""
    assert site.visited == [], "без сайта и с готовым адресом сеть не трогаем"


def test_plan_leads_enriches_leads_with_website_only(outreach_env, site):
    """В демо-выборке у «Флёр» только сайт — обогащение даёт e-mail и канал email."""
    from factory.config import get_settings
    from factory.llm import LLMClient

    site.pages = {
        "https://fler.example": '<a href="mailto:studio@fler.example">Почта</a>',
    }
    prospector = Prospector(
        LLMClient(get_settings()),
        places=PlacesSource(live=False),
        optout=OptOutStore(outreach_env / "optout.json"),
        sent=SentLedger(outreach_env / "sent.json"),
        enricher=LeadEnricher(),
    )
    leads = prospector.plan_leads(LeadQuery(osm_tag="shop=florist", area="Москва", limit=5))
    fler = next(lead for lead in leads if "Флёр" in lead.name)

    assert fler.email == "studio@fler.example"
    assert fler.email_source == "website"
    assert fler.contact_channel == "email"


def test_plan_leads_without_enricher_leaves_lead_untouched(outreach_env, site):
    from factory.config import get_settings
    from factory.llm import LLMClient

    site.pages = {"https://fler.example": "studio@fler.example"}
    prospector = Prospector(
        LLMClient(get_settings()),
        places=PlacesSource(live=False),
        optout=OptOutStore(outreach_env / "optout.json"),
        sent=SentLedger(outreach_env / "sent.json"),
    )
    leads = prospector.plan_leads(LeadQuery(osm_tag="shop=florist", area="Москва", limit=5))
    fler = next(lead for lead in leads if "Флёр" in lead.name)

    assert fler.email == ""
    assert site.visited == [], "обогащение выключено -> в сеть не ходим"


def test_places_marks_email_source_from_osm():
    """Провенанс виден в карточке: адрес из тегов OSM — `osm`, у остальных пусто."""
    pair = ("shop", "florist")
    with_email = PlacesSource._from_element(
        {"id": 1, "type": "node", "tags": {"name": "Лавка", "email": "a@shop.ru"}},
        pair,
    )
    only_site = PlacesSource._from_element(
        {"id": 2, "type": "node", "tags": {"name": "Лавка", "website": "https://shop.ru"}},
        pair,
    )

    assert with_email is not None and with_email.email_source == "osm"
    assert only_site is not None and only_site.email_source == ""


# ------------------------------------------------------------ CLI mail-test


def test_cli_mail_test_without_smtp(outreach_env):
    """Пустой SMTP — честный отказ и код возврата 1 (без обращения к сети)."""
    from typer.testing import CliRunner

    from factory.cli import app as cli_app

    result = CliRunner().invoke(cli_app, ["mail-test"])

    assert result.exit_code == 1
    assert "SMTP не настроен" in result.stdout


def test_cli_mail_test_probe_only(outreach_env, monkeypatch):
    from typer.testing import CliRunner

    from factory.cli import app as cli_app

    monkeypatch.setenv("FACTORY_PUBLISH_EMAIL_SMTP_HOST", "smtp.example")
    monkeypatch.setenv("FACTORY_PUBLISH_EMAIL_FROM", "owner@example.com")
    monkeypatch.setattr(
        mail_mod, "probe_smtp",
        lambda cfg, timeout_seconds=5.0: {
            "configured": True, "reachable": True, "host": cfg.host,
            "port": cfg.port, "detail": "ok",
        },
    )
    monkeypatch.setattr(
        mail_mod, "send_message",
        lambda *a, **kw: pytest.fail("с --probe-only письмо не отправляется"),
    )
    from factory.config import clear_settings_cache

    clear_settings_cache()

    result = CliRunner().invoke(cli_app, ["mail-test", "--probe-only"])

    assert result.exit_code == 0
    assert "доступен" in result.stdout


def test_cli_mail_test_requires_target(outreach_env, monkeypatch):
    from typer.testing import CliRunner

    from factory.cli import app as cli_app

    monkeypatch.setenv("FACTORY_PUBLISH_EMAIL_SMTP_HOST", "smtp.example")
    monkeypatch.setenv("FACTORY_PUBLISH_EMAIL_FROM", "owner@example.com")
    monkeypatch.setattr(
        mail_mod, "probe_smtp",
        lambda cfg, timeout_seconds=5.0: {
            "configured": True, "reachable": True, "host": cfg.host,
            "port": cfg.port, "detail": "ok",
        },
    )
    from factory.config import clear_settings_cache

    clear_settings_cache()

    result = CliRunner().invoke(cli_app, ["mail-test"])

    assert result.exit_code == 1
    assert "не указан адресат" in result.stdout


def test_cli_mail_test_sends_letter(outreach_env, monkeypatch):
    from typer.testing import CliRunner

    from factory.cli import app as cli_app

    monkeypatch.setenv("FACTORY_PUBLISH_EMAIL_SMTP_HOST", "smtp.example")
    monkeypatch.setenv("FACTORY_PUBLISH_EMAIL_FROM", "owner@example.com")
    monkeypatch.setattr(
        mail_mod, "probe_smtp",
        lambda cfg, timeout_seconds=5.0: {
            "configured": True, "reachable": True, "host": cfg.host,
            "port": cfg.port, "detail": "ok",
        },
    )
    captured: dict = {}

    def fake_send(cfg, *, to, subject, body, headers=None):
        captured.update({"to": to, "subject": subject, "body": body})
        return {
            "ok": True, "message_id": "<abc@smtp.example>", "port": 465,
            "mode": "implicit", "attempts": 1,
        }

    monkeypatch.setattr(mail_mod, "send_message", fake_send)
    from factory.config import clear_settings_cache

    clear_settings_cache()

    result = CliRunner().invoke(cli_app, ["mail-test", "--to", "owner@shop.ru"])

    assert result.exit_code == 0
    assert captured["to"] == "owner@shop.ru"
    assert "Проверка почтового ящика" in captured["subject"]
    assert "<abc@smtp.example>" in result.stdout


def test_cli_mail_test_json_reports_failure(outreach_env, monkeypatch):
    from typer.testing import CliRunner

    from factory.cli import app as cli_app

    monkeypatch.setenv("FACTORY_PUBLISH_EMAIL_SMTP_HOST", "smtp.example")
    monkeypatch.setenv("FACTORY_PUBLISH_EMAIL_FROM", "owner@example.com")
    monkeypatch.setattr(
        mail_mod, "probe_smtp",
        lambda cfg, timeout_seconds=5.0: {
            "configured": True, "reachable": True, "host": cfg.host,
            "port": cfg.port, "detail": "ok",
        },
    )
    monkeypatch.setattr(
        mail_mod, "send_message",
        lambda *a, **kw: {"ok": False, "kind": "auth", "error": "логин отклонён"},
    )
    from factory.config import clear_settings_cache

    clear_settings_cache()

    result = CliRunner().invoke(cli_app, ["mail-test", "--to", "a@b.ru", "--json"])

    assert result.exit_code == 1
    payload = json.loads(result.stdout)
    assert payload["to"] == "a@b.ru"
    assert payload["send"]["error"] == "логин отклонён"


# ---------------------------------------------- бюджет времени Overpass


def test_overpass_total_budget_limits_mirror_round(monkeypatch):
    """Три мёртвых зеркала стоят один бюджет, а не таймаут × 3."""
    clock = {"now": 1000.0}

    class _FakeTime:
        @staticmethod
        def monotonic() -> float:
            return clock["now"]

        @staticmethod
        def time() -> float:
            return clock["now"]

    monkeypatch.setattr(places_mod, "time", _FakeTime())

    seen: list[float] = []

    class _Client:
        def __init__(self, *args, **kwargs):
            seen.append(kwargs.get("timeout"))

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

        def post(self, url, data=None):
            clock["now"] += 6.5  # зеркало «висит» и отваливается по таймауту
            raise httpx.ConnectTimeout("timeout")

    monkeypatch.setattr(places_mod.httpx, "Client", _Client)

    source = PlacesSource(
        live=True,
        timeout_seconds=10.0,
        total_timeout_seconds=12.0,
        overpass_urls=(
            "https://a.example/overpass",
            "https://b.example/overpass",
            "https://c.example/overpass",
        ),
    )

    assert source._overpass("[out:json];node(1);out;") == []
    assert len(seen) == 2, "третье зеркало не опрашивается: бюджет исчерпан"
    assert seen[0] == 10.0, "первое зеркало получает полный таймаут"
    assert seen[1] == pytest.approx(5.5), "второе — только остаток бюджета"


def test_overpass_without_budget_uses_two_timeouts(monkeypatch):
    """Бюджет 0 -> 2 × таймаут: зеркала перебираются, но не бесконечно."""
    clock = {"now": 500.0}

    class _FakeTime:
        @staticmethod
        def monotonic() -> float:
            return clock["now"]

        @staticmethod
        def time() -> float:
            return clock["now"]

    monkeypatch.setattr(places_mod, "time", _FakeTime())

    seen: list[float] = []

    class _Client:
        def __init__(self, *args, **kwargs):
            seen.append(kwargs.get("timeout"))

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

        def post(self, url, data=None):
            clock["now"] += 6.5
            raise httpx.ConnectTimeout("timeout")

    monkeypatch.setattr(places_mod.httpx, "Client", _Client)

    source = PlacesSource(
        live=True,
        timeout_seconds=10.0,
        overpass_urls=(
            "https://a.example/overpass",
            "https://b.example/overpass",
            "https://c.example/overpass",
        ),
    )

    assert source._overpass("[out:json];node(1);out;") == []
    assert len(seen) == 3, "за 20 с бюджету все три зеркала по силам"
    assert seen[2] == pytest.approx(7.0)


def test_overpass_budget_does_not_break_working_mirror(monkeypatch):
    """Первое зеркало ответило 200 — бюджет и остальные зеркала не нужны."""
    requested: list[str] = []

    class _Resp:
        status_code = 200

        @staticmethod
        def json() -> dict:
            return {"elements": [{"id": 1, "type": "node", "tags": {"name": "Лавка"}}]}

    class _Client:
        def __init__(self, *args, **kwargs):
            pass

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

        def post(self, url, data=None):
            requested.append(url)
            return _Resp()

    monkeypatch.setattr(places_mod.httpx, "Client", _Client)

    source = PlacesSource(
        live=True,
        timeout_seconds=10.0,
        total_timeout_seconds=12.0,
        overpass_urls=("https://a.example/overpass", "https://b.example/overpass"),
    )

    assert len(source._overpass("[out:json];node(1);out;")) == 1
    assert requested == ["https://a.example/overpass"]


# --------------------------------------------------------------------- импорт


def test_smtplib_is_not_used_directly_by_prospector():
    """Весь SMTP — в services/mail.py: у проспектора нет своего smtplib."""
    from factory.agents import prospector as prospector_mod

    assert not hasattr(prospector_mod, "smtplib")
    assert socket  # модуль socket остаётся только у пробы порта
