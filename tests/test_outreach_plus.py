"""Проспектинг, часть вторая: справочники, отписка в один клик, шаблоны, пул ящиков.

Четыре вещи, которых не хватало для реальной рассылки:

* **второй источник лидов** — 2GIS Catalog API и Yelp Fusion: в OSM у половины
  предприятий нет ни сайта, ни e-mail (`services/directories.py`). Без ключей
  источник выключен, сеть изолирована, ошибка не роняет граф;
* **отписка в один клик** — подписанный HMAC-токен в `List-Unsubscribe` и
  публичный `/api/unsubscribe`: почтовый клиент дёргает его POST-ом (RFC 8058)
  и адрес сам попадает в `OptOutStore.suppress()`. Подделать ссылку без секрета
  нельзя, а GET-переход по ссылке ничего не меняет;
* **шаблоны по категориям** — цветочной лавке и стоматологии пишут по-разному
  (`services/templates.py`). Шаблон — рамка для LLM и детерминированный фолбэк,
  когда LLM недоступен или вернул полупустой JSON;
* **ротация ящиков** — `MailPool` отдаёт письмо наименее загруженному за сутки
  отправителю по общему журналу `outreach_sent.json`; отправитель пишется в
  запись журнала, поэтому ротация честная и переживает перезапуск.
"""

from __future__ import annotations

import json
import ssl

import httpx
import pytest

from factory.agents.prospector import OutreachMessage, Prospector
from factory.domain.gate import GateType
from factory.domain.lead import Lead
from factory.services import directories as directories_mod
from factory.services import mail as mail_mod
from factory.services.directories import (
    TWO_GIS_LICENSE,
    TWO_GIS_URL,
    YELP_LICENSE,
    YELP_URL,
    DirectorySource,
    _names_match,
    query_terms,
)
from factory.services.mail import MailConfig, MailPool, load_accounts
from factory.services.optout import OptOutStore
from factory.services.permissions import GateRegistry
from factory.services.places import LeadQuery, PlacesSource
from factory.services.sentlog import SentLedger
from factory.services.templates import (
    DEFAULT_TEMPLATE_KEY,
    TEMPLATES,
    template_for,
)
from factory.services.unsubscribe import (
    ONE_CLICK_BODY,
    apply_token,
    one_click_url,
    sign,
    unsubscribe_headers,
    verify,
)

# --------------------------------------------------------------------- helpers


@pytest.fixture()
def outreach_env(tmp_path, monkeypatch):
    """Изолированное окружение: свои каталоги/журналы/почта, LLM — mock."""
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
        "FACTORY_OUTREACH_TWOGIS_API_KEY",
        "FACTORY_OUTREACH_YELP_API_KEY",
        "FACTORY_PUBLISH_EMAIL_SMTP_HOST",
        "FACTORY_PUBLISH_EMAIL_SMTP_PORT",
        "FACTORY_PUBLISH_EMAIL_USER",
        "FACTORY_PUBLISH_EMAIL_PASSWORD",
        "FACTORY_PUBLISH_EMAIL_FROM",
        "FACTORY_PUBLISH_EMAIL_TO",
        "FACTORY_PUBLISH_EMAIL_FROM_NAME",
        "FACTORY_PUBLISH_EMAIL_SMTP_TLS",
        "FACTORY_PUBLISH_EMAIL_ACCOUNTS_PATH",
        "FACTORY_UNSUBSCRIBE_SECRET",
        "FACTORY_UNSUBSCRIBE_BASE_URL",
        "FACTORY_REQUIRE_API_KEY",
        "FACTORY_TENANT_API_KEYS",
        "FACTORY_GATES_DIR",
    ):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setenv("FACTORY_ENV", "test")
    monkeypatch.setenv("FACTORY_LLM_BACKEND", "mock")
    monkeypatch.setenv("FACTORY_CHECKPOINT_DB_PATH", str(tmp_path / "ckpt.sqlite3"))
    monkeypatch.setenv("FACTORY_WORKDIR_ROOT", str(tmp_path / "projects"))
    monkeypatch.setenv("FACTORY_GATES_DIR", str(tmp_path / "gates"))
    monkeypatch.setenv("FACTORY_OPTOUT_PATH", str(tmp_path / "optout.json"))
    monkeypatch.setenv("FACTORY_OUTREACH_SENT_PATH", str(tmp_path / "outreach_sent.json"))
    monkeypatch.setenv(
        "FACTORY_PUBLISH_EMAIL_ACCOUNTS_PATH", str(tmp_path / "mail_accounts.json"),
    )
    from factory.config import clear_settings_cache

    clear_settings_cache()
    yield tmp_path
    clear_settings_cache()


def _lead(**overrides) -> Lead:
    data = {
        "name": "Цветочная лавка «Ромашка»",
        "category": "shop=florist",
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


def _public_gate(registry: GateRegistry, unlocks: list[str], project_id: str = "p1"):
    return registry.create(
        gate_type=GateType.PUBLIC_COMMUNICATION,
        project_id=project_id,
        description="Письма предприятиям?",
        context={},
        unlocks=unlocks,
    )


# ------------------------------------------------------ шаблоны по категориям


def test_template_for_maps_osm_tags_and_directory_aliases():
    assert template_for("shop=florist").key == "florist"
    assert template_for("amenity=cafe").key == "cafe"
    assert template_for("shop=hairdresser").key == "beauty"
    assert template_for("healthcare=dentist").key == "clinic"
    assert template_for("leisure=fitness_centre").key == "fitness"
    # алиасы справочников: в Yelp те же бизнесы называются иначе
    assert template_for("florists").key == "florist"
    assert template_for("beautysvc").key == "beauty"
    assert template_for("dentists").key == "clinic"
    # составной тег OSM: shop=florist;organic -> всё равно цветочный магазин
    assert template_for("shop=florist;organic").key == "florist"
    # неизвестная и пустая категория -> общий шаблон, а не исключение
    assert template_for("что-то своё").key == DEFAULT_TEMPLATE_KEY
    assert template_for("").key == DEFAULT_TEMPLATE_KEY
    assert template_for(None).key == DEFAULT_TEMPLATE_KEY


def test_template_render_personalizes_subject_and_body():
    template = template_for("shop=florist")
    subject, body = template.render(
        name="Цветочная лавка «Ромашка»",
        city="Москва",
        product="Витрина с доставкой",
        description="Приём заказов онлайн",
        sender="Гафур",
    )
    assert "«Ромашка»" in subject, "тема письма — про конкретное предприятие"
    assert "Витрина с доставкой" in subject
    assert len(subject) <= 120
    assert "Витрина с доставкой" in body
    assert "Приём заказов онлайн" in body
    assert body.rstrip().endswith("Гафур"), "подпись — в конце письма"
    assert "\n\n" in body, "письмо разбито на абзацы, а не в одну строку"


def test_template_render_handles_empty_card():
    subject, body = TEMPLATES[DEFAULT_TEMPLATE_KEY].render(name="", city="", product="")
    assert subject and body
    assert "наш продукт" in subject
    assert "коллеги" in subject, "пустое название заменяется обращением"


def test_every_template_renders_clean_text():
    """Ни один шаблон не отдаёт «{подстановку}» и не превышает лимиты письма."""
    for template in TEMPLATES.values():
        subject, body = template.render(
            name="Кафе «Утро»",
            city="Москва",
            product="Витрина",
            description="Описание продукта",
            sender="Владелец",
        )
        assert subject and body, template.key
        assert "{" not in subject and "}" not in subject, template.key
        assert "{" not in body and "}" not in body, template.key
        assert len(subject) <= 120, template.key
        assert len(body) <= 1200, template.key


def test_every_category_has_its_own_pitch():
    """Категории не сводятся к одному тексту: у каждой свой довод."""
    pitches = {template.pitch for template in TEMPLATES.values()}
    assert len(pitches) == len(TEMPLATES)


def test_draft_message_uses_category_template_as_fallback(outreach_env):
    """LLM недоступен -> письмо собирается из шаблона категории, а не из «{name}»."""
    from factory.config import get_settings

    class _Boom:
        def complete_json(self, *args, **kwargs):
            raise RuntimeError("нет ключа")

    lead = _lead(category="shop=florist")
    prospector = Prospector(_Boom(), places=PlacesSource(live=False))
    message = prospector.draft_message(lead, "Витрина с доставкой", description="Приём заказов")

    template = template_for(lead.category)
    subject, body = template.render(
        name=lead.name,
        city=lead.city,
        product="Витрина с доставкой",
        description="Приём заказов",
        sender="",
    )
    assert message.subject == subject
    assert message.body == body
    assert message.ai_disclosure is True
    assert get_settings().llm_backend == "mock"


def test_draft_message_differs_between_categories(outreach_env):
    """Цветочной лавке и стоматологии — разные письма, а не один текст."""

    class _Boom:
        def complete_json(self, *args, **kwargs):
            raise RuntimeError("нет ключа")

    florist = _lead(category="shop=florist")
    dentist = _lead(
        name="Стоматология «Улыбка»",
        category="healthcare=dentist",
        email="hello@dent.example",
        website="https://dent.example",
        source_url="https://www.openstreetmap.org/node/2",
    )
    prospector = Prospector(_Boom(), places=PlacesSource(live=False))
    florist_message = prospector.draft_message(florist, "Витрина с доставкой")
    dentist_message = prospector.draft_message(dentist, "Витрина с доставкой")

    assert florist_message.subject != dentist_message.subject
    assert florist_message.body != dentist_message.body


def test_draft_message_tops_up_half_empty_llm_json(outreach_env):
    """LLM вернул только тело — тема берётся из шаблона, тело не выбрасывается."""

    class _Half:
        def complete_json(self, *args, **kwargs):
            return OutreachMessage(subject="", body="Только тело от модели")

    lead = _lead()
    prospector = Prospector(_Half(), places=PlacesSource(live=False))
    message = prospector.draft_message(lead, "Витрина с доставкой")

    assert message.body == "Только тело от модели"
    assert message.subject, "пустая тема недопустима"
    assert lead.name in message.subject


def test_draft_message_prompt_names_category_template(outreach_env):
    """Шаблон — рамка для LLM: в промпт уезжают тип предприятия и каркас."""

    class _Spy:
        def __init__(self):
            self.prompts: list[str] = []

        def complete_json(self, prompt, schema=None, **kwargs):
            self.prompts.append(str(prompt))
            return OutreachMessage(subject="Тема", body="Тело")

    spy = _Spy()
    lead = _lead(category="healthcare=dentist", name="Стоматология «Улыбка»")
    prospector = Prospector(spy, places=PlacesSource(live=False))
    prospector.draft_message(lead, "Витрина с доставкой")

    prompt = spy.prompts[0]
    assert template_for("healthcare=dentist").title in prompt
    assert "Стоматология «Улыбка»" in prompt
    assert "Витрина с доставкой" in prompt


# --------------------------------------------------- отписка в один клик


def test_sign_and_verify_roundtrip():
    token = sign("Hello@Shop.ru", "s3cret")
    assert token.startswith("v1.")
    assert verify(token, "s3cret") == "hello@shop.ru"
    assert verify(token, "другой-секрет") == "", "чужой секрет — недействительная ссылка"
    assert verify("v1.мусор", "s3cret") == ""
    assert verify("", "s3cret") == ""
    assert sign("a@b.ru", "") == "", "без секрета токен не создаётся"
    assert sign("не-адрес", "s3cret") == ""


def test_verify_rejects_tampered_payload():
    """Переклеенный адрес ломает подпись: чужой ящик отписать нельзя."""
    token = sign("owner@shop.ru", "s3cret")
    version, _, sig = token.split(".")
    forged_payload = sign("victim@shop.ru", "s3cret").split(".")[1]
    assert verify(f"{version}.{forged_payload}.{sig}", "s3cret") == ""


def test_unsubscribe_headers_add_one_click_only_with_url():
    mailto = "mailto:unsubscribe@example.com?subject=unsubscribe"
    bare = unsubscribe_headers("owner@shop.ru", mailto=mailto)
    assert bare["List-Unsubscribe"] == f"<{mailto}>"
    assert "List-Unsubscribe-Post" not in bare, "обещать one-click без ссылки нельзя"

    full = unsubscribe_headers(
        "owner@shop.ru", base_url="https://factory.example.com/", secret="s3cret",
        mailto=mailto,
    )
    assert mailto in full["List-Unsubscribe"], "mailto остаётся всегда"
    assert "/api/unsubscribe?t=" in full["List-Unsubscribe"]
    assert full["List-Unsubscribe-Post"] == ONE_CLICK_BODY

    # секрет без публичного адреса фабрики — ссылки нет
    assert one_click_url("owner@shop.ru", "", "s3cret") == ""
    no_url = unsubscribe_headers("owner@shop.ru", secret="s3cret", mailto=mailto)
    assert "List-Unsubscribe-Post" not in no_url


def test_apply_token_suppresses_address(tmp_path):
    from factory.services.optout import SuppressedError

    store = OptOutStore(tmp_path / "optout.json")
    token = sign("owner@shop.ru", "s3cret")

    result = apply_token(token, store, secret="s3cret")

    assert result["ok"] is True
    assert result["email"] == "owner@shop.ru"
    assert store.is_suppressed("owner@shop.ru")
    with pytest.raises(SuppressedError):
        store.check("owner@shop.ru")


def test_apply_token_is_idempotent(tmp_path):
    store = OptOutStore(tmp_path / "optout.json")
    token = sign("owner@shop.ru", "s3cret")
    apply_token(token, store, secret="s3cret")
    apply_token(token, store, secret="s3cret")
    assert len(store.records()) == 1, "повторный клик не плодит записи"


def test_apply_token_rejects_garbage_and_empty_secret(tmp_path):
    store = OptOutStore(tmp_path / "optout.json")

    assert apply_token("мусор", store, secret="s3cret")["ok"] is False
    assert apply_token(sign("a@b.ru", "s3cret"), store, secret="")["ok"] is False
    assert store.records() == [], "по негодной ссылке ничего не меняется"


def test_apply_token_uses_store_secret_when_not_passed(tmp_path):
    store = OptOutStore(tmp_path / "optout.json")
    store.secret = "свой-секрет"  # как в тестах/тенантных настройках
    result = apply_token(sign("owner@shop.ru", "свой-секрет"), store)
    assert result["ok"] is True


def test_apply_token_isolates_store_failure():
    """Публичный эндпоинт не должен отдавать 500 из-за сбоя стора."""

    class _Broken:
        secret = "s3cret"

        def suppress(self, *args, **kwargs):
            raise RuntimeError("диск недоступен")

    result = apply_token(sign("owner@shop.ru", "s3cret"), _Broken())
    assert result["ok"] is False
    assert result["detail"]


@pytest.fixture()
def unsub_client(outreach_env, monkeypatch):
    """TestClient с включённым секретом отписки (и без API-ключей)."""
    from factory.config import clear_settings_cache

    # Относительные пути (data/tenants и пр.) не должны попасть в репозиторий.
    monkeypatch.chdir(outreach_env)
    monkeypatch.setenv("FACTORY_UNSUBSCRIBE_SECRET", "s3cret")
    monkeypatch.setenv("FACTORY_REQUIRE_API_KEY", "false")
    clear_settings_cache()

    from fastapi.testclient import TestClient

    from factory.web.app import app

    with TestClient(app) as tc:
        yield tc
    clear_settings_cache()


def test_unsubscribe_link_shows_confirm_page_and_changes_nothing(unsub_client):
    """GET по ссылке из письма — только подтверждение: случайный переход не отпишет."""
    from factory.config import get_settings

    token = sign("owner@shop.ru", "s3cret")
    resp = unsub_client.get("/api/unsubscribe", params={"t": token})

    assert resp.status_code == 200
    assert "owner@shop.ru" in resp.text
    assert 'method="post"' in resp.text, "человеку нужна кнопка, а не мгновенная отписка"
    assert OptOutStore(get_settings().optout_path).records() == []


def test_unsubscribe_link_rejects_bad_token(unsub_client):
    resp = unsub_client.get("/api/unsubscribe", params={"t": "мусор"})
    assert resp.status_code == 400
    assert "недействительна" in resp.text


def test_unsubscribe_one_click_post_suppresses_address(unsub_client):
    """RFC 8058: почтовый клиент шлёт POST с телом List-Unsubscribe=One-Click."""
    from factory.config import get_settings

    token = sign("owner@shop.ru", "s3cret")
    resp = unsub_client.post(
        "/api/unsubscribe",
        params={"t": token},
        content=ONE_CLICK_BODY,
        headers={"Content-Type": "application/x-www-form-urlencoded"},
    )

    assert resp.status_code == 200
    assert resp.json()["ok"] is True
    assert OptOutStore(get_settings().optout_path).is_suppressed("owner@shop.ru")


def test_unsubscribe_post_accepts_token_from_form(unsub_client):
    from factory.config import get_settings

    token = sign("form@shop.ru", "s3cret")
    resp = unsub_client.post("/api/unsubscribe", data={"t": token})

    assert resp.status_code == 200
    assert OptOutStore(get_settings().optout_path).is_suppressed("form@shop.ru")


def test_unsubscribe_post_without_token_is_400(unsub_client):
    from factory.config import get_settings

    resp = unsub_client.post("/api/unsubscribe", data={"t": "мусор"})
    assert resp.status_code == 400
    assert resp.json()["ok"] is False
    assert OptOutStore(get_settings().optout_path).records() == []


def test_unsubscribe_is_exempt_from_api_key_guard(outreach_env, monkeypatch):
    """Ссылка публичная: почтовому клиенту неоткуда взять Bearer-ключ."""
    from factory.config import clear_settings_cache

    monkeypatch.chdir(outreach_env)
    monkeypatch.setenv("FACTORY_UNSUBSCRIBE_SECRET", "s3cret")
    monkeypatch.setenv("FACTORY_REQUIRE_API_KEY", "true")
    monkeypatch.setenv("FACTORY_TENANT_API_KEYS", "acme:key1")
    clear_settings_cache()

    from fastapi.testclient import TestClient

    from factory.web.app import app

    with TestClient(app) as tc:
        token = sign("owner@shop.ru", "s3cret")
        resp = tc.post("/api/unsubscribe", params={"t": token})
        assert resp.status_code == 200
        # обычный API при этом по-прежнему закрыт
        closed = tc.get("/api/threads")
        assert closed.status_code == 401
    clear_settings_cache()


# ------------------------------------------------------- пул ящиков и журнал


def test_load_accounts_reads_registry_and_skips_broken(tmp_path):
    path = tmp_path / "mail_accounts.json"
    path.write_text(
        json.dumps([
            {
                "from": "a@yandex.ru", "host": "smtp.yandex.ru", "port": 465,
                "user": "a@yandex.ru", "password": "app-password",
            },
            {"from": "b@gmail.com", "host": "smtp.gmail.com", "port": "не число"},
            {"host": "smtp.gmail.com"},
            "мусор",
        ]),
        encoding="utf-8",
    )

    accounts = load_accounts(path)

    assert [cfg.sender for cfg in accounts] == ["a@yandex.ru", ""]
    assert accounts[0].host == "smtp.yandex.ru"
    assert accounts[0].port == 465
    assert accounts[0].configured is True
    assert accounts[1].configured is False
    # в пул попадают только готовые к отправке ящики
    assert MailPool(accounts).senders == ["a@yandex.ru"]


def test_load_accounts_tolerates_missing_and_broken_file(tmp_path):
    assert load_accounts(tmp_path / "нет-файла.json") == []
    assert load_accounts("") == []
    broken = tmp_path / "broken.json"
    broken.write_text("{не json", encoding="utf-8")
    assert load_accounts(broken) == []


def test_load_accounts_accepts_versioned_payload(tmp_path):
    path = tmp_path / "accounts.json"
    path.write_text(
        json.dumps({"version": 1, "accounts": [
            {"sender": "c@yandex.ru", "host": "smtp.yandex.ru", "port": 465},
        ]}),
        encoding="utf-8",
    )
    accounts = load_accounts(path)
    assert [cfg.sender for cfg in accounts] == ["c@yandex.ru"]


def test_load_accounts_skips_disabled_flag(tmp_path):
    """`enabled: false` выводит ящик из ротации, не удаляя запись из реестра."""
    path = tmp_path / "accounts.json"
    path.write_text(
        json.dumps([
            {
                "from": "off@yandex.ru", "host": "smtp.yandex.ru", "port": 465,
                "user": "off@yandex.ru", "password": "старый", "enabled": False,
            },
            {
                "from": "on@gmail.com", "host": "smtp.gmail.com", "port": 587,
                "user": "on@gmail.com", "password": "app-password", "enabled": True,
            },
        ]),
        encoding="utf-8",
    )

    accounts = load_accounts(path)

    assert [cfg.sender for cfg in accounts] == ["on@gmail.com"]
    assert MailPool(accounts).senders == ["on@gmail.com"]


def test_mail_pool_dedupes_senders_and_skips_unconfigured():
    first = _cfg(sender="a@example.com", host="smtp1.example")
    duplicate = _cfg(sender="A@Example.com", host="smtp2.example")
    unconfigured = MailConfig(host="", sender="c@example.com")

    pool = MailPool([first, duplicate, unconfigured])

    assert len(pool) == 1, "один и тот же ящик не должен попасть в пул дважды"
    assert pool.senders == ["a@example.com"]
    assert pool.configured is True
    assert MailPool().configured is False
    assert MailPool(first).pick() is first, "без журнала берётся первый ящик"


def test_mail_pool_picks_least_used_sender_today(tmp_path):
    ledger = SentLedger(tmp_path / "sent.json")
    first = _cfg(sender="a@yandex.ru", host="smtp.yandex.ru")
    second = _cfg(sender="b@gmail.com", host="smtp.gmail.com")
    pool = MailPool.of(first, second)

    assert pool.pick(ledger).sender == "a@yandex.ru"

    ledger.record("one@shop.ru", sender="a@yandex.ru")
    assert pool.pick(ledger).sender == "b@gmail.com", "первый ящик уже писал сегодня"

    ledger.record("two@shop.ru", sender="b@gmail.com")
    assert pool.pick(ledger).sender == "a@yandex.ru", "счётчики равны -> снова первый"


def test_ledger_counts_sends_per_sender(tmp_path):
    ledger = SentLedger(tmp_path / "sent.json")
    ledger.record("one@shop.ru", sender="a@yandex.ru")
    ledger.record("two@shop.ru", sender="a@yandex.ru")
    ledger.record("three@shop.ru", sender="b@gmail.com")
    ledger.record("four@shop.ru", sender="a@yandex.ru", dry_run=True)
    ledger.record("five@shop.ru", sender="a@yandex.ru", status="error")

    assert ledger.count_today_sender("a@yandex.ru") == 2
    assert ledger.count_today_sender("A@Yandex.ru") == 2, "регистр не важен"
    assert ledger.count_today_sender("b@gmail.com") == 1
    assert ledger.count_today_sender("nobody@example.com") == 0
    assert ledger.count_today_sender("") == 0
    assert ledger.entries()[-1]["sender"] == "a@yandex.ru"


def test_mail_pool_from_settings_reads_env_and_registry(outreach_env, monkeypatch):
    registry = outreach_env / "mail_accounts.json"
    registry.write_text(
        json.dumps([{
            "from": "b@gmail.com", "host": "smtp.gmail.com", "port": 465,
            "user": "b@gmail.com", "password": "app-password",
        }]),
        encoding="utf-8",
    )
    monkeypatch.setenv("FACTORY_PUBLISH_EMAIL_SMTP_HOST", "smtp.example")
    monkeypatch.setenv("FACTORY_PUBLISH_EMAIL_FROM", "owner@example.com")
    from factory.config import clear_settings_cache, get_settings

    clear_settings_cache()

    pool = MailPool.from_settings(get_settings())

    assert pool.senders == ["owner@example.com", "b@gmail.com"]
    assert len(pool) == 2


# ------------------------------------------- отправка через пул и заголовки


def test_send_rotates_mailboxes_and_records_sender(outreach_env, monkeypatch):
    """Два письма подряд уходят с разных ящиков; отправитель виден в журнале."""
    from factory.agents import prospector as prospector_mod
    from factory.config import get_settings
    from factory.llm import LLMClient

    settings = get_settings()
    registry = GateRegistry(settings)
    ledger = SentLedger(outreach_env / "outreach_sent.json")
    pool = MailPool.of(
        _cfg(sender="a@yandex.ru", host="smtp.yandex.ru"),
        _cfg(sender="b@gmail.com", host="smtp.gmail.com"),
    )
    calls: list[dict] = []

    def fake_send(cfg, *, to, subject, body, headers=None):
        calls.append({"cfg": cfg, "to": to, "headers": dict(headers or {})})
        return {"ok": True, "message_id": "<id@smtp>", "port": 465, "mode": "implicit"}

    monkeypatch.setattr(prospector_mod, "send_mail", fake_send)

    first_lead = _lead()
    second_lead = _lead(
        name="Магазин «Букет»",
        email="shop@buket.example",
        source_url="https://www.openstreetmap.org/node/2",
    )
    gate = _public_gate(registry, [first_lead.contact_action, second_lead.contact_action])
    gate.approve(decided_by="owner", comment="разрешаю")
    prospector = Prospector(
        LLMClient(settings),
        places=PlacesSource(live=False),
        optout=OptOutStore(settings.optout_path),
        sent=ledger,
        mail_pool=pool,
        project_id="p1",
    )
    message = OutreachMessage(subject="Тема", body="Текст")

    first = prospector.send(message, first_lead, gate)
    second = prospector.send(message, second_lead, gate)

    assert first["dry_run"] is False and second["dry_run"] is False
    assert first["sender"] == "a@yandex.ru"
    assert second["sender"] == "b@gmail.com", "ротация: первый ящик уже писал сегодня"
    assert [call["cfg"].host for call in calls] == ["smtp.yandex.ru", "smtp.gmail.com"]
    assert [entry["sender"] for entry in ledger.entries()] == ["a@yandex.ru", "b@gmail.com"]
    assert ledger.count_today_sender("a@yandex.ru") == 1


def test_send_carries_one_click_unsubscribe_headers(outreach_env, monkeypatch):
    from factory.agents import prospector as prospector_mod
    from factory.config import get_settings
    from factory.llm import LLMClient

    settings = get_settings()
    registry = GateRegistry(settings)
    lead = _lead()
    gate = _public_gate(registry, [lead.contact_action])
    gate.approve(decided_by="owner")
    captured: dict = {}

    def fake_send(cfg, *, to, subject, body, headers=None):
        captured.update(headers or {})
        return {"ok": True, "message_id": "<id@smtp>", "port": 465, "mode": "implicit"}

    monkeypatch.setattr(prospector_mod, "send_mail", fake_send)
    prospector = Prospector(
        LLMClient(settings),
        places=PlacesSource(live=False),
        optout=OptOutStore(settings.optout_path),
        sent=SentLedger(outreach_env / "outreach_sent.json"),
        mail_pool=MailPool.of(_cfg()),
        project_id="p1",
        unsubscribe_secret="s3cret",
        unsubscribe_base_url="https://factory.example.com",
    )
    prospector.send(OutreachMessage(subject="Тема", body="Текст"), lead, gate)

    assert captured["List-Unsubscribe-Post"] == ONE_CLICK_BODY
    assert "/api/unsubscribe?t=" in captured["List-Unsubscribe"]
    assert "mailto:" in captured["List-Unsubscribe"]


def test_send_without_secret_keeps_only_mailto_header(outreach_env, monkeypatch):
    from factory.agents import prospector as prospector_mod
    from factory.config import get_settings
    from factory.llm import LLMClient

    settings = get_settings()
    registry = GateRegistry(settings)
    lead = _lead()
    gate = _public_gate(registry, [lead.contact_action])
    gate.approve(decided_by="owner")
    captured: dict = {}

    def fake_send(cfg, *, to, subject, body, headers=None):
        captured.update(headers or {})
        return {"ok": True, "message_id": "<id@smtp>", "port": 465, "mode": "implicit"}

    monkeypatch.setattr(prospector_mod, "send_mail", fake_send)
    prospector = Prospector(
        LLMClient(settings),
        places=PlacesSource(live=False),
        optout=OptOutStore(settings.optout_path),
        sent=SentLedger(outreach_env / "outreach_sent.json"),
        mail_pool=MailPool.of(_cfg()),
        project_id="p1",
    )
    prospector.send(OutreachMessage(subject="Тема", body="Текст"), lead, gate)

    assert captured["List-Unsubscribe"].startswith("<mailto:")
    assert "List-Unsubscribe-Post" not in captured


def test_publish_node_rotates_mailboxes_from_settings(outreach_env, monkeypatch):
    """Граф собирает пул из env + data/mail_accounts.json и пишет отправителя в аудит."""
    from factory.agents import prospector as prospector_mod
    from factory.config import clear_settings_cache

    registry = outreach_env / "mail_accounts.json"
    registry.write_text(
        json.dumps([{
            "from": "second@gmail.com", "host": "smtp.gmail.com", "port": 465,
            "user": "second@gmail.com", "password": "app-password",
        }]),
        encoding="utf-8",
    )
    monkeypatch.setenv("FACTORY_PUBLISH_EMAIL_SMTP_HOST", "smtp.example")
    monkeypatch.setenv("FACTORY_PUBLISH_EMAIL_FROM", "first@yandex.ru")
    monkeypatch.setenv("FACTORY_UNSUBSCRIBE_SECRET", "s3cret")
    monkeypatch.setenv("FACTORY_UNSUBSCRIBE_BASE_URL", "https://factory.example.com")
    clear_settings_cache()

    used: list[tuple[str, dict]] = []

    def fake_send(cfg, *, to, subject, body, headers=None):
        used.append((cfg.sender, dict(headers or {})))
        return {"ok": True, "message_id": "<id@smtp>", "port": 465, "mode": "implicit"}

    monkeypatch.setattr(prospector_mod, "send_mail", fake_send)

    from factory.graph.builder import create_factory_graph
    from factory.graph.nodes import publish_node

    graph = create_factory_graph()
    try:
        lead = _lead()
        gate = graph.gates.create(
            gate_type=GateType.PUBLIC_COMMUNICATION,
            project_id="p9",
            description="Письма предприятиям?",
            context={},
            unlocks=["publish:telegram", lead.contact_action],
        )
        graph.gates.decide(gate.gate_id, approved=True, comment="разрешаю")
        state = {
            "project_id": "p9",
            "publish_gate_id": gate.gate_id,
            "growth_draft": {
                "platform": "telegram",
                "title": "Запуск",
                "body": "Черновик поста",
                "ai_disclosure_required": True,
                "suggested_hashtags": [],
            },
            "leads": [lead.model_dump()],
            "outreach_draft": {
                lead.lead_id: {"subject": "Тема", "body": "Текст", "ai_disclosure": True},
            },
        }

        log = publish_node(state, graph.deps)["outreach_log"]

        assert [item["status"] for item in log] == ["sent"]
        assert log[0]["sender"] == "first@yandex.ru"
        assert used[0][0] == "first@yandex.ru"
        assert used[0][1]["List-Unsubscribe-Post"] == ONE_CLICK_BODY
    finally:
        graph.close()


# ------------------------------------------------------- справочники 2GIS/Yelp


class _Resp:
    """Ответ справочника: код и JSON."""

    def __init__(self, payload: dict, status_code: int = 200):
        self._payload = payload
        self.status_code = status_code

    def json(self) -> dict:
        return self._payload


class _Client:
    """Двойник httpx.Client: пишет запросы и отдаёт заранее заданный JSON."""

    calls: list = []
    payloads: dict = {}
    status_code: int = 200

    def __init__(self, *args, **kwargs):
        self.headers = kwargs.get("headers") or {}

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def get(self, url, params=None, headers=None):
        _Client.calls.append({
            "url": url,
            "params": dict(params or {}),
            "headers": {**self.headers, **(headers or {})},
        })
        return _Resp(_Client.payloads.get(url, {}), _Client.status_code)


@pytest.fixture()
def directory(monkeypatch):
    _Client.calls = []
    _Client.payloads = {}
    _Client.status_code = 200
    monkeypatch.setattr(directories_mod.httpx, "Client", _Client)
    return _Client


def test_directories_without_keys_do_not_touch_network(monkeypatch):
    """Без ключей (и в mock-режиме) справочник выключен — сеть не дёргается."""
    monkeypatch.setattr(
        directories_mod.httpx, "Client", lambda *a, **kw: pytest.fail("сеть без ключей"),
    )
    source = DirectorySource()
    lead = _lead()

    assert source.available is False
    assert source.search(LeadQuery(osm_tag="shop=florist", area="Москва")) == []
    assert source.enrich(lead).email == lead.email


def test_query_terms_maps_osm_tag_to_directory_words():
    assert query_terms(LeadQuery(osm_tag="shop=florist")) == ("цветы", "florists")
    assert query_terms(LeadQuery(osm_tag="amenity=cafe")) == ("кафе", "cafes")
    assert query_terms(LeadQuery(osm_tag="craft=bakery")) == ("bakery", "bakery")
    assert query_terms(LeadQuery(osm_tag="")) == ("предприятие", "")


def test_names_match_ignores_legal_junk():
    assert _names_match("Салон «Флёр»", "Флёр")
    assert _names_match("ООО «Ромашка»", "ромашка")
    assert not _names_match("Ромашка", "Василёк")
    assert not _names_match("", "Ромашка")


def test_twogis_search_maps_contacts_and_attribution(directory):
    directory.payloads = {
        TWO_GIS_URL: {"result": {"items": [{
            "id": "70000001020123456",
            "name": "Цветочная лавка «Ромашка»",
            "address_name": "ул. Ленина, 12",
            "point": {"lat": 55.75, "lon": 37.62},
            "contact_groups": [{"contacts": [
                {"type": "phone", "value": "+7 900 000-00-01"},
                {"type": "website", "value": "https://romashka.example"},
                {"type": "email", "value": "hello@romashka.example"},
            ]}],
        }]}},
    }
    source = DirectorySource(twogis_key="gis-key", live=True)

    leads = source.search(LeadQuery(
        osm_tag="shop=florist", area="Москва", center=(55.75, 37.62), limit=5,
    ))

    assert len(leads) == 1
    lead = leads[0]
    assert lead.name == "Цветочная лавка «Ромашка»"
    assert lead.category == "shop=florist"
    assert lead.email == "hello@romashka.example"
    assert lead.email_source == "2gis", "провенанс адреса честный"
    assert lead.website == "https://romashka.example"
    assert lead.phone == "+7 900 000-00-01"
    assert lead.source == "2gis"
    assert "2gis.ru/firm/70000001020123456" in lead.source_url
    assert lead.license == TWO_GIS_LICENSE
    assert lead.contact_channel == "email"

    params = directory.calls[0]["params"]
    assert params["key"] == "gis-key"
    assert "цветы" in params["q"] and "Москва" in params["q"]
    assert params["point"] == "37.620000,55.750000", "в 2GIS порядок lon,lat"
    assert params["radius"] == "5000"


def test_twogis_skips_items_without_name(directory):
    directory.payloads = {TWO_GIS_URL: {"result": {"items": [
        {"id": "1", "contact_groups": []},
        {"id": "2", "name": "Магазин «Букет»", "point": {"lat": 55.7, "lon": 37.6}},
    ]}}}
    source = DirectorySource(twogis_key="gis-key", live=True)

    leads = source.search(LeadQuery(osm_tag="shop=florist", area="Москва"))

    assert [lead.name for lead in leads] == ["Магазин «Букет»"]
    assert leads[0].email == "" and leads[0].email_source == ""


def test_yelp_search_returns_phone_leads(directory):
    """Yelp не отдаёт e-mail — лид «телефонный», и это видно по каналу."""
    directory.payloads = {
        YELP_URL: {"businesses": [{
            "id": "romashka-moscow",
            "name": "Romashka Flowers",
            "phone": "+79161234567",
            "url": "https://www.yelp.com/biz/romashka-moscow",
            "coordinates": {"latitude": 55.75, "longitude": 37.62},
            "location": {"display_address": ["Ленина 12", "Москва"], "city": "Москва"},
            "categories": [{"alias": "florists", "title": "Florists"}],
        }]},
    }
    source = DirectorySource(yelp_key="yelp-key", live=True)

    leads = source.search(LeadQuery(osm_tag="shop=florist", area="Москва", limit=5))

    assert len(leads) == 1
    lead = leads[0]
    assert lead.source == "yelp"
    assert lead.phone == "+79161234567"
    assert lead.email == ""
    assert lead.contact_channel == "phone", "письмо такому лиду не готовится"
    assert lead.license == YELP_LICENSE
    assert "Ленина 12" in lead.address
    call = directory.calls[0]
    assert call["url"] == YELP_URL
    assert call["headers"]["Authorization"] == "Bearer yelp-key"
    assert call["params"]["term"] == "florists"
    assert call["params"]["location"] == "Москва"


def test_yelp_without_location_does_not_call_api(directory):
    source = DirectorySource(yelp_key="yelp-key", live=True)
    assert source.search(LeadQuery(osm_tag="shop=florist", area="", limit=5)) == []
    assert directory.calls == [], "Yelp без города и координат запрос не имеет смысла"


def test_directory_network_error_returns_empty(monkeypatch):
    """Сеть недоступна -> пустой список (граф продвижения не роняется)."""

    class _Down:
        def __init__(self, *args, **kwargs):
            pass

        def __enter__(self):
            raise httpx.ConnectError("нет сети")

        def __exit__(self, *exc):
            return False

    monkeypatch.setattr(directories_mod.httpx, "Client", _Down)
    source = DirectorySource(twogis_key="gis-key", yelp_key="yelp-key", live=True)

    assert source.search(LeadQuery(osm_tag="shop=florist", area="Москва")) == []


def test_directory_http_error_returns_empty(directory):
    directory.status_code = 403
    source = DirectorySource(twogis_key="gis-key", live=True)
    assert source.search(LeadQuery(osm_tag="shop=florist", area="Москва")) == []


def test_directory_enrich_fills_only_empty_fields(directory):
    """Свои данные (из OSM) не перетираются: справочник только дозаполняет."""
    directory.payloads = {TWO_GIS_URL: {"result": {"items": [{
        "id": "42",
        "name": "Цветочная лавка «Ромашка»",
        "point": {"lat": 55.75, "lon": 37.62},
        "contact_groups": [{"contacts": [
            {"type": "email", "value": "sales@romashka.example"},
            {"type": "phone", "value": "+7 900 000-00-99"},
        ]}],
    }]}}}
    source = DirectorySource(twogis_key="gis-key", live=True)
    lead = Lead(
        name="Цветочная лавка «Ромашка»",
        city="Москва",
        website="https://romashka.example",
        source="osm",
        source_url="https://www.openstreetmap.org/node/1",
    )

    enriched = source.enrich(lead)

    assert enriched.website == "https://romashka.example", "сайт из OSM не перетёрт"
    assert enriched.email == "sales@romashka.example"
    assert enriched.email_source == "2gis"
    assert enriched.phone == "+7 900 000-00-99"


def test_directory_enrich_skips_foreign_business(directory):
    directory.payloads = {TWO_GIS_URL: {"result": {"items": [{
        "id": "43",
        "name": "Совсем другой магазин",
        "point": {"lat": 55.75, "lon": 37.62},
        "contact_groups": [{"contacts": [
            {"type": "email", "value": "sales@other.example"},
        ]}],
    }]}}}
    source = DirectorySource(twogis_key="gis-key", live=True)
    lead = Lead(name="Цветочная лавка «Ромашка»", city="Москва", source="osm")

    enriched = source.enrich(lead)

    assert enriched.email == "", "чужой адрес в карточку не попал"


def test_plan_leads_merges_directory_source_and_dedupes(outreach_env):
    """Второй источник добавляет лиды, но дубль по адресу не удваивается."""
    from factory.config import get_settings
    from factory.llm import LLMClient

    class _Directory:
        def search(self, query):
            return [
                _lead(
                    name="Новая лавка из справочника",
                    email="new@shop.example",
                    source="2gis",
                    source_url="https://2gis.ru/firm/1",
                ),
                _lead(
                    name="Дубль из справочника",
                    email="hello@romashka.example",
                    source="2gis",
                    source_url="https://2gis.ru/firm/2",
                ),
            ]

        def enrich(self, lead):
            return lead

    settings = get_settings()
    prospector = Prospector(
        LLMClient(settings),
        places=PlacesSource(live=False),
        optout=OptOutStore(settings.optout_path),
        sent=SentLedger(settings.outreach_sent_path),
        directories=_Directory(),
    )

    leads = prospector.plan_leads(LeadQuery(osm_tag="shop=florist", area="Москва", limit=10))

    emails = [lead.email for lead in leads]
    assert "new@shop.example" in emails, "лид из справочника доехал до списка"
    assert emails.count("hello@romashka.example") == 1, "один адрес — одно письмо"


def test_plan_leads_survives_broken_directory(outreach_env):
    """Сбой справочника не обнуляет лиды из карт."""
    from factory.config import get_settings
    from factory.llm import LLMClient

    class _Broken:
        def search(self, query):
            raise RuntimeError("справочник лёг")

    settings = get_settings()
    prospector = Prospector(
        LLMClient(settings),
        places=PlacesSource(live=False),
        optout=OptOutStore(settings.optout_path),
        sent=SentLedger(settings.outreach_sent_path),
        directories=_Broken(),
    )

    leads = prospector.plan_leads(LeadQuery(osm_tag="shop=florist", area="Москва"))

    assert leads, "лиды из OSM-выборки должны остаться"


# ------------------------------------------------ CLI: mail-test по всему пулу


def test_cli_mail_test_all_probes_every_mailbox(outreach_env, monkeypatch):
    from typer.testing import CliRunner

    from factory.cli import app as cli_app

    registry = outreach_env / "mail_accounts.json"
    registry.write_text(
        json.dumps([{
            "from": "second@gmail.com", "host": "smtp.gmail.com", "port": 465,
            "user": "second@gmail.com", "password": "app-password",
        }]),
        encoding="utf-8",
    )
    monkeypatch.setenv("FACTORY_PUBLISH_EMAIL_SMTP_HOST", "smtp.example")
    monkeypatch.setenv("FACTORY_PUBLISH_EMAIL_FROM", "first@yandex.ru")
    probed: list[str] = []

    def fake_probe(cfg, timeout_seconds=5.0):
        probed.append(cfg.sender)
        return {
            "configured": True, "reachable": True, "host": cfg.host,
            "port": cfg.port, "detail": "ok",
        }

    monkeypatch.setattr(mail_mod, "probe_smtp", fake_probe)
    from factory.config import clear_settings_cache

    clear_settings_cache()

    result = CliRunner().invoke(cli_app, ["mail-test", "--all", "--probe-only", "--json"])

    assert result.exit_code == 0
    payload = json.loads(result.stdout)
    assert [row["from"] for row in payload["accounts"]] == [
        "first@yandex.ru", "second@gmail.com",
    ]
    assert probed == ["first@yandex.ru", "second@gmail.com"]
    assert payload["senders"] == ["first@yandex.ru", "second@gmail.com"]


# ------------------------------- логин-чек: пароль приложения без письма


def test_check_login_accepts_password_on_implicit_tls(monkeypatch):
    """`AUTH` + `NOOP`: ящик пускает, письмо при этом не отправляется."""
    seen: dict = {}

    class _FakeSMTP:
        def __init__(self, host=None, port=None, timeout=None, context=None):
            seen.update({"host": host, "port": port})

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

        def login(self, user, password):
            seen["login"] = (user, password)

        def noop(self):
            return (250, b"2.0.0 OK")

    monkeypatch.setattr(mail_mod.smtplib, "SMTP_SSL", _FakeSMTP)

    result = mail_mod.check_login(_cfg(host="smtp.gmail.com", port=465))

    assert result["ok"] is True
    assert result["mode"] == mail_mod.TLS_IMPLICIT
    assert result["port"] == 465
    assert seen["login"] == ("owner@example.com", "app-password")


def test_check_login_reports_rejected_password(monkeypatch):
    """Обычный пароль вместо пароля приложения — это `auth`, а не «порт закрыт»."""

    class _Denied:
        def __init__(self, host=None, port=None, timeout=None, context=None):
            pass

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

        def login(self, user, password):
            raise mail_mod.smtplib.SMTPAuthenticationError(535, b"5.7.8 Invalid credentials")

        def noop(self):
            return (250, b"OK")

    monkeypatch.setattr(mail_mod.smtplib, "SMTP_SSL", _Denied)

    result = mail_mod.check_login(_cfg(host="smtp.gmail.com", port=465))

    assert result["ok"] is False
    assert result["kind"] == "auth"
    assert "пароль приложения" in result["error"]


def test_check_login_without_config_is_config_error():
    result = mail_mod.check_login(_cfg(host="", sender=""))

    assert result["ok"] is False
    assert result["kind"] == "config"


def test_cli_mail_test_login_only_does_not_send(outreach_env, monkeypatch):
    from typer.testing import CliRunner

    from factory.cli import app as cli_app

    registry = outreach_env / "mail_accounts.json"
    registry.write_text(
        json.dumps([{
            "from": "second@gmail.com", "host": "smtp.gmail.com", "port": 465,
            "user": "second@gmail.com", "password": "app-password",
        }]),
        encoding="utf-8",
    )
    monkeypatch.setenv("FACTORY_PUBLISH_EMAIL_SMTP_HOST", "smtp.example")
    monkeypatch.setenv("FACTORY_PUBLISH_EMAIL_FROM", "first@yandex.ru")
    checked: list[str] = []
    sent: list[str] = []

    def fake_probe(cfg, timeout_seconds=5.0):
        return {
            "configured": True, "reachable": True, "host": cfg.host,
            "port": cfg.port, "detail": "ok",
        }

    def fake_login(cfg, timeout_seconds=15.0):
        checked.append(cfg.sender)
        return {"ok": True, "port": 465, "mode": "implicit", "attempts": 1}

    def fake_send(cfg, **kwargs):
        sent.append(cfg.sender)
        return {"ok": True}

    monkeypatch.setattr(mail_mod, "probe_smtp", fake_probe)
    monkeypatch.setattr(mail_mod, "check_login", fake_login)
    monkeypatch.setattr(mail_mod, "send_message", fake_send)
    from factory.config import clear_settings_cache

    clear_settings_cache()

    result = CliRunner().invoke(
        cli_app, ["mail-test", "--all", "--login-only", "--to", "client@example.com", "--json"],
    )

    assert result.exit_code == 0
    payload = json.loads(result.stdout)
    assert checked == ["first@yandex.ru", "second@gmail.com"]
    assert sent == [], "логин-чек не должен отправлять письма"
    assert [row["login"]["ok"] for row in payload["accounts"]] == [True, True]


# -------------------------------- TLS: корневые сертификаты и подсказка в ошибке


def test_tls_context_has_root_certificates():
    context = mail_mod._tls_context()

    assert context.verify_mode == ssl.CERT_REQUIRED
    assert context.check_hostname is True
    assert context.cert_store_stats().get("x509_ca", 0) > 0


def test_tls_context_falls_back_to_certifi(monkeypatch):
    class _Empty:
        def cert_store_stats(self):
            return {"x509": 0, "crl": 0, "x509_ca": 0}

    calls: list[dict] = []

    def fake_default_context(**kwargs):
        calls.append(kwargs)
        return _Empty() if not kwargs else "context-with-roots"

    monkeypatch.setattr(mail_mod.ssl, "create_default_context", fake_default_context)

    assert mail_mod._tls_context() == "context-with-roots"
    assert calls[0] == {}
    assert "cafile" in calls[1]


def test_format_error_explains_missing_root_certificates():
    detail = mail_mod._format_error(
        ssl.SSLCertVerificationError(
            "certificate verify failed: unable to get local issuer certificate",
        ),
        _cfg(),
    )

    assert "не проверен" in detail
    assert "certifi" in detail


def test_cli_mail_test_all_without_accounts(outreach_env):
    from typer.testing import CliRunner

    from factory.cli import app as cli_app

    result = CliRunner().invoke(cli_app, ["mail-test", "--all", "--json"])

    assert result.exit_code == 1
    payload = json.loads(result.stdout)
    assert payload["accounts"] == []
    assert "нет ни одного настроенного ящика" in payload["error"]


def test_outreach_live_search_flag_is_not_blocked_by_mock_llm(outreach_env, monkeypatch):
    """Mock-LLM сеть не запрещает: живой поиск решает только флаг владельца."""
    from factory.config import clear_settings_cache
    from factory.graph import nodes as nodes_mod
    from factory.graph.builder import create_factory_graph

    seen: dict[str, bool] = {}

    class _Places(nodes_mod.PlacesSource):
        def __init__(self, *args, **kwargs):
            super().__init__(*args, **kwargs)
            seen["places"] = self.live

        def search(self, query):
            return []

    class _Directories(nodes_mod.DirectorySource):
        def __init__(self, *args, **kwargs):
            super().__init__(*args, **kwargs)
            seen["directories"] = self.live

        def search(self, query):
            return []

    monkeypatch.setattr(nodes_mod, "PlacesSource", _Places)
    monkeypatch.setattr(nodes_mod, "DirectorySource", _Directories)

    for flag, expected in (("true", True), ("false", False)):
        monkeypatch.setenv("FACTORY_OUTREACH_LIVE_SEARCH", flag)
        clear_settings_cache()
        seen.clear()
        graph = create_factory_graph()
        try:
            nodes_mod._plan_outreach(graph.deps, "Проект", "Описание", "p-live")
        finally:
            graph.close()
        assert seen == {"places": expected, "directories": expected}, (
            f"FACTORY_OUTREACH_LIVE_SEARCH={flag} при mock-LLM"
        )
