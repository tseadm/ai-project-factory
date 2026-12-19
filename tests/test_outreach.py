"""Проспектинг: карты -> лиды -> письма -> отправка только с разрешения владельца.

Проверяется главный инвариант раздела 0: «ИИ пишет сам» возможно ровно
настолько, насколько разрешил владелец. Гейт `PUBLIC_COMMUNICATION` —
human-only, авто-одобрение на него не действует; отправка конкретному
предприятию требует `send_to_customer:<lead_id>` в `unlocks` одобренного гейта.

Плюс детерминированность и безопасность источника лидов: карта опрашивается
только валидным тегом OSM (никакой инъекции в Overpass QL), сеть изолирована,
в mock-режиме работает демо-выборка без запросов наружу.
"""

from __future__ import annotations

import json
import os
from pathlib import Path

import httpx
import pytest

from factory.agents.prospector import (
    AI_DISCLOSURE_LINE,
    OPT_OUT_LINE,
    OutreachMessage,
    Prospector,
)
from factory.domain.gate import GateType, PermissionDenied
from factory.domain.lead import Lead
from factory.services.optout import OptOutStore, OptOutStoreError, SuppressedError
from factory.services.permissions import GateRegistry, is_public_action
from factory.services.places import LeadQuery, PlacesSource

# --------------------------------------------------------------------- helpers


@pytest.fixture()
def outreach_env(tmp_path):
    """Изолированное окружение фабрики: mock-LLM, свои каталоги и бд."""
    keys = (
        "FACTORY_ENV",
        "FACTORY_LLM_BACKEND",
        "FACTORY_AUTO_APPROVE_GATES",
        "FACTORY_CHECKPOINT_DB_PATH",
        "FACTORY_WORKDIR_ROOT",
        "FACTORY_GATES_DIR",
        "FACTORY_OUTREACH_ENABLED",
        "FACTORY_OUTREACH_LIVE_SEARCH",
        "FACTORY_OUTREACH_CENTER",
        "FACTORY_OUTREACH_AREA",
        "FACTORY_OUTREACH_MAX_LEADS",
        "FACTORY_OUTREACH_SENT_PATH",
        "FACTORY_OUTREACH_SEND_DELAY_SECONDS",
        "FACTORY_OUTREACH_COOLDOWN_DAYS",
        "FACTORY_OUTREACH_DAILY_LIMIT",
        "FACTORY_OUTREACH_DOMAIN_LIMIT",
        "FACTORY_OUTREACH_ENRICH",
        "FACTORY_OPTOUT_PATH",
        "FACTORY_PUBLISH_EMAIL_SMTP_HOST",
        "FACTORY_PUBLISH_EMAIL_SMTP_PORT",
        "FACTORY_PUBLISH_EMAIL_USER",
        "FACTORY_PUBLISH_EMAIL_PASSWORD",
        "FACTORY_PUBLISH_EMAIL_FROM",
        "FACTORY_PUBLISH_EMAIL_FROM_NAME",
        "FACTORY_PUBLISH_EMAIL_SMTP_TLS",
        "FACTORY_PUBLISH_EMAIL_ACCOUNTS_PATH",
        "FACTORY_PRODUCTHUNT_PUBLISH_ENABLED",
    )
    for key in keys:
        os.environ.pop(key, None)
    os.environ["FACTORY_ENV"] = "test"
    os.environ["FACTORY_LLM_BACKEND"] = "mock"
    os.environ["FACTORY_AUTO_APPROVE_GATES"] = "true"
    os.environ["FACTORY_CHECKPOINT_DB_PATH"] = str(tmp_path / "ckpt.sqlite3")
    os.environ["FACTORY_WORKDIR_ROOT"] = str(tmp_path / "projects")
    os.environ["FACTORY_GATES_DIR"] = str(tmp_path / "gates")
    os.environ["FACTORY_OPTOUT_PATH"] = str(tmp_path / "optout.json")
    # Общий журнал отправок — в tmp: иначе тесты писали бы в рабочий data/.
    os.environ["FACTORY_OUTREACH_SENT_PATH"] = str(tmp_path / "outreach_sent.json")
    # Реестр ящиков — тоже в tmp: в рабочем data/ лежат настоящие пароли,
    # и тест не должен случайно отправить письмо с живого ящика.
    os.environ["FACTORY_PUBLISH_EMAIL_ACCOUNTS_PATH"] = str(tmp_path / "mail_accounts.json")
    from factory.config import clear_settings_cache

    clear_settings_cache()
    yield tmp_path
    for key in keys:
        os.environ.pop(key, None)
    clear_settings_cache()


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


class _FakeSMTP:
    """SMTP-двойник: перехватывает письмо, чтобы проверить заголовки и тело."""

    sent: list = []

    def __init__(self, host=None, port=None, timeout=None, context=None):
        self.host = host
        self.port = port

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def ehlo(self):
        return None

    def starttls(self, context=None):
        self.context = context
        return None

    def login(self, user, password):
        return None

    def send_message(self, message):
        _FakeSMTP.sent.append(message)


# ----------------------------------------------------------------- домен Lead


def test_lead_contact_action_is_public_communication():
    """Отправка письма — публичная коммуникация, а не «тихое» действие."""
    lead = _lead()
    assert lead.contact_action == f"send_to_customer:{lead.lead_id}"
    assert is_public_action(lead.contact_action), "действие обязано быть публичным"
    assert lead.email == "hello@romashka.example", "e-mail приводится к нижнему регистру"
    assert lead.contact_channel == "email"
    assert lead.can_email is True


def test_lead_id_is_stable_for_same_place():
    """Стабильный ID: resume не должен «переименовать» адресата в unlocks."""
    first = _lead()
    second = _lead(name="Ромашка")
    assert first.lead_id == second.lead_id
    assert _lead(source_url="https://www.openstreetmap.org/node/2").lead_id != first.lead_id


def test_lead_drops_broken_email_and_picks_next_channel():
    broken = _lead(email="не-адрес")
    assert broken.email == ""
    assert broken.contact_channel == "website_form"
    assert broken.can_email is False
    empty = _lead(email="", website="", phone="")
    assert empty.contact_channel == "none"


# ------------------------------------------------------------ запрос к картам


def test_lead_query_validates_osm_tag():
    """Тег — только key=value: инъекция в Overpass QL не проходит."""
    query = LeadQuery(osm_tag="shop=florist", center=(55.75, 37.62), radius_m=1500)
    assert query.tag_pair == ("shop", "florist")
    ql = query.overpass_ql()
    assert '["shop"="florist"]' in ql
    assert "around:1500,55.750000,37.620000" in ql

    injected = LeadQuery(osm_tag='shop=florist"];out;', center=(55.75, 37.62))
    assert injected.tag_pair is None
    assert injected.overpass_ql() == ""
    # Без центра запрос не строится: искать негде.
    assert LeadQuery(osm_tag="shop=florist").overpass_ql() == ""


# --------------------------------------------------- источник лидов (без сети)


def test_places_mock_returns_only_contactable_leads():
    source = PlacesSource(live=False)
    leads = source.search(LeadQuery(osm_tag="shop=florist", area="Тверь", limit=5))
    assert len(leads) == 3, "лид без канала связи должен быть отброшен"
    names = [lead.name for lead in leads]
    assert "Сарай у дороги" not in names
    assert all(lead.contact_channel != "none" for lead in leads)
    assert leads[0].name == "Цветочная лавка «Ромашка»", "лучший контакт — первым"
    assert all(lead.city == "Тверь" for lead in leads)
    scores = [lead.score for lead in leads]
    assert scores == sorted(scores, reverse=True)


def test_places_mock_respects_limit_and_dedupes():
    source = PlacesSource(live=False)
    assert len(source.search(LeadQuery(osm_tag="amenity=cafe", limit=1))) == 1
    twin = _lead()
    deduped = PlacesSource._finish([twin, _lead(), twin], limit=10)
    assert len(deduped) == 1, "дубли предприятий не должны попадать в работу"


def test_places_finish_dedupes_same_email():
    """Сеть из двух точек с одним e-mail — один адресат, письмо уходит один раз."""
    first = _lead(name="Букет столицы", address="ул. Пушкина, 24", email="buket@example.ru")
    second = _lead(name="Букет столицы", address="", email="Buket@Example.ru")
    kept = PlacesSource._finish([first, second], limit=10)
    assert len(kept) == 1, "один e-mail = один адресат, даже если точек в OSM две"
    assert kept[0].email == "buket@example.ru", "побеждает карточка с адресом (выше score)"


def test_places_live_uses_overpass_and_cache(monkeypatch):
    """Живой режим: OSM-объекты -> лиды, повторный запрос берётся из кэша."""
    from factory.services import places as mod

    calls: list[dict] = []

    class _Resp:
        status_code = 200

        def json(self):
            return {
                "elements": [
                    {
                        "type": "node",
                        "id": 1,
                        "lat": 55.7,
                        "lon": 37.6,
                        "tags": {
                            "name": "Лавка на углу",
                            "shop": "florist",
                            "email": "shop@lavka.example",
                            "addr:street": "ул. Мира",
                            "addr:housenumber": "3",
                            "addr:city": "Москва",
                        },
                    },
                    {
                        "type": "way",
                        "id": 2,
                        "center": {"lat": 55.8, "lon": 37.7},
                        "tags": {
                            "name": "Студия «Флёр»",
                            "contact:phone": "+7 999 000-00-00",
                            "contact:website": "https://fler.example",
                        },
                    },
                    {"type": "node", "id": 3, "lat": 0, "lon": 0, "tags": {"shop": "florist"}},
                ]
            }

    class _Client:
        def __init__(self, *args, **kwargs):
            pass

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

        def post(self, url, data=None):
            calls.append({"url": url, "data": data})
            return _Resp()

        def get(self, url, params=None):
            raise AssertionError("геокодинг не должен вызываться: центр задан явно")

    monkeypatch.setattr(mod.httpx, "Client", _Client)
    source = PlacesSource(live=True, cache_ttl_seconds=3600)
    query = LeadQuery(osm_tag="shop=florist", center=(55.75, 37.62), limit=5)

    leads = source.search(query)
    assert len(leads) == 2, "объект без названия и лид без контакта отбрасываются"
    assert all(lead.source == "osm" for lead in leads)
    assert all(lead.license == "ODbL 1.0" for lead in leads)
    those = {lead.name: lead for lead in leads}
    assert those["Лавка на углу"].source_url == "https://www.openstreetmap.org/node/1"
    assert those["Лавка на углу"].address == "ул. Мира 3"
    assert those["Студия «Флёр»"].phone == "+7 999 000-00-00"

    source.search(query)
    assert len(calls) == 1, "второй запрос с тем же QL должен браться из кэша"
    assert "around:5000" in calls[0]["data"]["data"]


def test_places_live_never_raises_on_network_error(monkeypatch):
    """Сбой сети — это пустой список и запись в лог, а не падение графа."""
    from factory.services import places as mod

    def _boom(*args, **kwargs):
        raise httpx.ConnectError("нет сети")

    monkeypatch.setattr(mod.httpx, "Client", _boom)
    source = PlacesSource(live=True)
    assert source.search(LeadQuery(osm_tag="shop=florist", center=(55.75, 37.62))) == []
    assert source.search(LeadQuery(osm_tag="не тег", center=(55.75, 37.62))) == []


def test_places_live_falls_back_to_next_overpass_mirror(monkeypatch):
    """Основное зеркало ответило 502 — тот же QL уходит на следующее зеркало."""
    from factory.services import places as mod

    seen: list[str] = []

    class _Resp:
        def __init__(self, status: int, payload: dict | None = None):
            self.status_code = status
            self._payload = payload or {}

        def json(self):
            return self._payload

    class _Client:
        def __init__(self, *args, **kwargs):
            pass

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

        def post(self, url, data=None):
            seen.append(url)
            if len(seen) == 1:
                return _Resp(502)
            return _Resp(
                200,
                {
                    "elements": [
                        {
                            "type": "node",
                            "id": 7,
                            "lat": 55.79,
                            "lon": 49.12,
                            "tags": {
                                "name": "Салон «Пион»",
                                "shop": "florist",
                                "email": "pion@salon.example",
                            },
                        }
                    ]
                },
            )

    monkeypatch.setattr(mod.httpx, "Client", _Client)
    source = PlacesSource(
        live=True,
        overpass_urls=("https://a.example/api/interpreter", "https://b.example/api/interpreter"),
    )
    leads = source.search(LeadQuery(osm_tag="shop=florist", center=(55.79, 49.12), limit=5))
    assert seen == [
        "https://a.example/api/interpreter",
        "https://b.example/api/interpreter",
    ], "после 502 запрос должен уйти на зеркало"
    assert [lead.name for lead in leads] == ["Салон «Пион»"]


def test_places_live_empty_200_stops_mirror_round(monkeypatch):
    """200 с пустым elements — это «ничего не нашлось», дальше зеркала не нужны."""
    from factory.services import places as mod

    seen: list[str] = []

    class _Resp:
        status_code = 200

        def json(self):
            return {"elements": []}

    class _Client:
        def __init__(self, *args, **kwargs):
            pass

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

        def post(self, url, data=None):
            seen.append(url)
            return _Resp()

    monkeypatch.setattr(mod.httpx, "Client", _Client)
    source = PlacesSource(
        live=True,
        overpass_urls=("https://a.example/api/interpreter", "https://b.example/api/interpreter"),
    )
    assert source.search(LeadQuery(osm_tag="shop=florist", center=(55.79, 49.12))) == []
    assert seen == ["https://a.example/api/interpreter"], "пустой 200 не повод перебирать зеркала"


def test_places_live_fills_city_from_query_area(monkeypatch):
    """В OSM тега addr:city часто нет — город берётся из запроса, а не остаётся пустым."""
    from factory.services import places as mod

    class _Resp:
        status_code = 200

        def json(self):
            return {
                "elements": [
                    {
                        "type": "node",
                        "id": 11,
                        "lat": 55.79,
                        "lon": 49.12,
                        "tags": {
                            "name": "Клумба",
                            "shop": "florist",
                            "email": "info@klumba.ru",
                        },
                    },
                    {
                        "type": "node",
                        "id": 12,
                        "lat": 55.79,
                        "lon": 49.13,
                        "tags": {
                            "name": "Пион",
                            "shop": "florist",
                            "email": "pion@salon.ru",
                            "addr:city": "Казань",
                        },
                    },
                ]
            }

    class _Client:
        def __init__(self, *args, **kwargs):
            pass

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

        def post(self, url, data=None):
            return _Resp()

    monkeypatch.setattr(mod.httpx, "Client", _Client)
    query = LeadQuery(
        osm_tag="shop=florist", center=(55.79, 49.12), area="Казань", limit=5
    )
    leads = PlacesSource(live=True).search(query)
    assert {lead.name: lead.city for lead in leads} == {"Клумба": "Казань", "Пион": "Казань"}


# ------------------------------------------------------------------ Prospector


def test_prospector_drafts_personal_message(outreach_env):
    from factory.config import get_settings
    from factory.llm import LLMClient

    prospector = Prospector(LLMClient(get_settings()), places=PlacesSource(live=False))
    leads = prospector.plan_leads(LeadQuery(osm_tag="shop=florist", area="Москва"))
    assert leads, "лиды должны находиться без сети"
    message = prospector.draft_message(leads[0], "Трекер тренировок", description="Помогает бегать")
    assert message.subject, "тема письма обязательна"
    assert leads[0].name in message.subject, "письмо персонализировано под карточку"
    assert message.ai_disclosure is True


def test_prospector_falls_back_when_llm_fails():
    class _Boom:
        def complete_json(self, *args, **kwargs):
            raise RuntimeError("нет ключа")

    prospector = Prospector(_Boom(), places=PlacesSource(live=False))
    message = prospector.draft_message(_lead(), "Трекер тренировок", description="Помогает бегать")
    assert message.subject and "Трекер тренировок" in message.subject
    assert message.body
    assert message.ai_disclosure is True


# --------------------------------------------- гейт как разрешение владельца


def test_send_requires_approved_public_gate(outreach_env):
    """Без одобрения владельца письмо не уходит — PermissionDenied."""
    from factory.config import get_settings
    from factory.llm import LLMClient

    registry = GateRegistry(get_settings())
    lead = _lead()
    gate = _public_gate(registry, [lead.contact_action])
    prospector = Prospector(LLMClient(get_settings()), places=PlacesSource(live=False))
    message = OutreachMessage(subject="Тема", body="Текст")

    assert not gate.is_approved(), "PUBLIC_COMMUNICATION не авто-одобряется"
    with pytest.raises(PermissionDenied):
        prospector.send(message, lead, gate)

    gate.approve(decided_by="owner", comment="разрешаю")
    record = prospector.send(message, lead, gate)
    assert record["lead_id"] == lead.lead_id
    assert record["action"] == lead.contact_action
    assert record["to"] == lead.email
    assert record["gate_id"] == gate.gate_id
    assert record["dry_run"] is True, "без SMTP письмо только в аудит"
    assert record["source_url"] == lead.source_url
    assert record["license"] == lead.license


def test_send_denied_for_lead_not_in_unlocks(outreach_env):
    """Одобрение выдано на конкретных адресатов, а не «на всех вообще»."""
    from factory.config import get_settings
    from factory.llm import LLMClient

    registry = GateRegistry(get_settings())
    allowed = _lead()
    stranger = _lead(name="Чужая лавка", source_url="https://www.openstreetmap.org/node/99")
    gate = _public_gate(registry, [allowed.contact_action])
    gate.approve(decided_by="owner")
    prospector = Prospector(LLMClient(get_settings()), places=PlacesSource(live=False))
    message = OutreachMessage(subject="Тема", body="Текст")

    with pytest.raises(PermissionDenied):
        prospector.send(message, stranger, gate)
    assert prospector.send(message, allowed, gate)["lead_id"] == allowed.lead_id


def test_public_action_cannot_be_unlocked_by_other_gate_type(outreach_env):
    """Нельзя «одобрить» письмо гейтом идеи: класс действия -> класс гейта."""
    from factory.config import get_settings

    registry = GateRegistry(get_settings())
    lead = _lead()
    idea_gate = registry.create(
        gate_type=GateType.IDEA_APPROVAL,
        project_id="p1",
        description="Идея?",
        unlocks=[lead.contact_action],
    )
    idea_gate.approve(decided_by="owner")
    with pytest.raises(PermissionDenied):
        registry.require(idea_gate, lead.contact_action)


def test_send_email_carries_opt_out_and_disclosure(outreach_env, monkeypatch):
    """Письмо всегда содержит способ отписаться и раскрытие, что его писал ИИ."""
    from factory.config import get_settings
    from factory.llm import LLMClient
    from factory.services import mail as mail_mod

    monkeypatch.setattr(mail_mod.smtplib, "SMTP", _FakeSMTP)
    _FakeSMTP.sent = []
    registry = GateRegistry(get_settings())
    lead = _lead()
    gate = _public_gate(registry, [lead.contact_action])
    gate.approve(decided_by="owner")
    prospector = Prospector(
        LLMClient(get_settings()),
        places=PlacesSource(live=False),
        email_host="smtp.example",
        email_from="owner@example.com",
    )

    record = prospector.send(OutreachMessage(subject="Тема", body="Текст"), lead, gate)

    assert record["dry_run"] is False
    assert record["external_id"] == f"smtp:{lead.email}"
    assert len(_FakeSMTP.sent) == 1
    letter = _FakeSMTP.sent[0]
    assert letter["To"] == lead.email
    assert "unsubscribe" in letter["List-Unsubscribe"].lower()
    body = letter.get_content()
    assert OPT_OUT_LINE in body
    assert AI_DISCLOSURE_LINE in body


# ----------------------------------------------------------------- граф целиком


def test_growth_creates_per_lead_unlocks(outreach_env):
    """growth_node кладёт в unlocks по одному send_to_customer:<lead_id> на адресата."""
    os.environ["FACTORY_OUTREACH_ENABLED"] = "true"
    from factory.config import clear_settings_cache

    clear_settings_cache()
    from factory.graph.builder import create_factory_graph

    graph = create_factory_graph()
    try:
        out = graph.run("outreach", initial={"project_id": "outreach", "thread_id": "outreach"})
        leads = out.get("leads") or []
        assert leads, "проспектинг не дал лидов"
        drafts = out.get("outreach_draft") or {}
        emailable = [lead for lead in leads if lead.get("email")]
        assert emailable, "в демо-выборке есть предприятия с почтой"
        assert set(drafts) == {lead["lead_id"] for lead in emailable}, (
            "письмо готовится только тем, кому есть куда его отправить"
        )
        assert all(drafts[lead["lead_id"]]["subject"] for lead in emailable)

        gate = graph.gates.load(out["publish_gate_id"])
        assert gate is not None
        assert gate.gate_type == GateType.PUBLIC_COMMUNICATION
        assert not gate.is_approved(), "разрешение на рассылку даёт только владелец"
        for lead in emailable:
            assert f"send_to_customer:{lead['lead_id']}" in gate.unlocks
        per_lead = [u for u in gate.unlocks if u.startswith("send_to_customer:")]
        assert len(per_lead) == len(emailable), "unlock выдаётся ровно адресатам с письмом"
        assert gate.context.get("leads"), "владелец видит список адресатов в контексте гейта"
        assert not out.get("outreach_log"), "без одобрения письма не отправляются"
    finally:
        graph.close()


def test_publish_sends_only_unlocked_leads(outreach_env):
    """publish_node отправляет разрешённым, отказ по остальным пишет в аудит."""
    from factory.config import clear_settings_cache

    clear_settings_cache()
    from factory.graph.builder import create_factory_graph
    from factory.graph.nodes import publish_node

    graph = create_factory_graph()
    try:
        allowed = _lead()
        stranger = _lead(name="Чужая лавка", source_url="https://www.openstreetmap.org/node/99")
        gate = graph.gates.create(
            gate_type=GateType.PUBLIC_COMMUNICATION,
            project_id="p2",
            description="Публикация и письмо?",
            context={},
            unlocks=["publish:telegram", allowed.contact_action],
        )
        state = {
            "publish_gate_id": gate.gate_id,
            "growth_draft": {
                "platform": "telegram",
                "title": "Запуск",
                "body": "Черновик поста",
                "ai_disclosure_required": True,
                "suggested_hashtags": [],
            },
            "leads": [allowed.model_dump(), stranger.model_dump()],
            "outreach_draft": {
                allowed.lead_id: {"subject": "Тема", "body": "Текст", "ai_disclosure": True},
            },
        }

        pending = publish_node(state, graph.deps)
        assert pending["published"] == [] and pending["outreach_log"] == []

        graph.gates.decide(gate.gate_id, approved=True, comment="разрешаю")
        result = publish_node(state, graph.deps)
        log = result["outreach_log"]
        assert [item["status"] for item in log] == ["sent", "denied"]
        assert log[0]["lead_id"] == allowed.lead_id
        assert log[0]["dry_run"] is True, "без SMTP письмо только в аудит"
        assert log[1]["lead_id"] == stranger.lead_id
        assert "send_to_customer" in log[1]["action"]

        # Resume не рассылает одно и то же письмо повторно.
        again = publish_node(dict(state, outreach_log=log), graph.deps)
        assert [item["status"] for item in again["outreach_log"]] == ["denied"]
    finally:
        graph.close()


# --------------------------------------------------- список отказов (opt-out)


def test_optout_store_absent_file_allows_sending(tmp_path):
    """Никто не отписывался — стор пуст, отправка не блокируется."""
    store = OptOutStore(tmp_path / "optout.json")
    store.check("owner@shop.ru")
    assert store.is_suppressed("owner@shop.ru") is False
    assert store.records() == []


def test_optout_store_suppresses_address_and_domain(tmp_path):
    """Отказ по адресу и отказ по домену (`*@домен`) — оба уровня."""
    store = OptOutStore(tmp_path / "optout.json")
    store.suppress("Owner@Shop.RU", reason="ответил «отпишите»", source="письмо")
    assert store.is_suppressed("owner@shop.ru") is True
    assert store.is_suppressed("другой@shop.ru") is False, "отказ по адресу не глушит домен"

    store.suppress("*@lavka.ru", reason="просили не писать всей компании")
    assert store.is_suppressed("boss@lavka.ru") is True
    assert store.is_suppressed("anyone@other.ru") is False
    assert len(store.records()) == 2


def test_optout_store_persists_and_is_idempotent(tmp_path):
    """Отказ переживает перезапуск процесса; повторная запись не плодит дублей."""
    path = tmp_path / "optout.json"
    OptOutStore(path).suppress("owner@shop.ru")
    OptOutStore(path).suppress("OWNER@shop.ru", reason="повторный отказ")

    again = OptOutStore(path)  # «новый процесс»: читаем с диска
    assert again.is_suppressed("owner@shop.ru") is True
    records = again.records()
    assert len(records) == 1
    assert records[0]["reason"] == "повторный отказ"
    assert again.remove("owner@shop.ru") is True
    assert again.remove("owner@shop.ru") is False
    assert OptOutStore(path).records() == []


def test_optout_store_fails_closed_on_broken_file(tmp_path):
    """Битый файл — это запрет отправки, а не «отправим на всякий случай»."""
    path = tmp_path / "optout.json"
    path.write_text("{это не json", encoding="utf-8")
    store = OptOutStore(path)

    with pytest.raises(OptOutStoreError):
        store.is_suppressed("owner@shop.ru")
    with pytest.raises(SuppressedError) as err:
        store.check("owner@shop.ru")
    assert err.value.reason == "store_unreadable"
    assert store.records() == [], "чтение списка не должно ронять вызывающего"

    # Запись нового отказа лечит стор, испорченный файл остаётся рядом.
    store.suppress("owner@shop.ru")
    assert OptOutStore(path).is_suppressed("owner@shop.ru") is True
    assert (tmp_path / "optout.json.broken").exists()


def test_optout_store_rejects_garbage_address(tmp_path):
    store = OptOutStore(tmp_path / "optout.json")
    with pytest.raises(ValueError):
        store.suppress("не-адрес")
    with pytest.raises(ValueError):
        store.suppress("*@")


def test_send_blocked_by_optout_even_with_approved_gate(outreach_env, monkeypatch):
    """Одобренный гейт не отменяет отказ адресата: SMTP не вызывается вовсе."""
    from factory.config import get_settings
    from factory.llm import LLMClient
    from factory.services import mail as mail_mod

    monkeypatch.setattr(mail_mod.smtplib, "SMTP", _FakeSMTP)
    _FakeSMTP.sent = []
    registry = GateRegistry(get_settings())
    lead = _lead()
    gate = _public_gate(registry, [lead.contact_action])
    gate.approve(decided_by="owner")
    store = OptOutStore(outreach_env / "optout.json")
    store.suppress(lead.email, reason="попросил не писать")
    prospector = Prospector(
        LLMClient(get_settings()),
        places=PlacesSource(live=False),
        optout=store,
        email_host="smtp.example",
        email_from="owner@example.com",
    )

    with pytest.raises(SuppressedError) as err:
        prospector.send(OutreachMessage(subject="Тема", body="Текст"), lead, gate)

    assert "списк" in str(err.value)
    assert _FakeSMTP.sent == [], "отказ обязан блокировать отправку до SMTP"


def test_plan_leads_skips_opted_out_and_fails_closed(outreach_env):
    """Отказавшимся не готовим даже черновик; нечитаемый стор — никому не пишем."""
    from factory.config import get_settings
    from factory.llm import LLMClient

    path = outreach_env / "optout.json"
    store = OptOutStore(path)
    store.suppress("hello@romashka.example")
    prospector = Prospector(
        LLMClient(get_settings()), places=PlacesSource(live=False), optout=store,
    )
    query = LeadQuery(osm_tag="shop=florist", area="Москва", limit=5)

    leads = prospector.plan_leads(query)
    assert leads, "остальные предприятия должны остаться в работе"
    assert all(lead.email != "hello@romashka.example" for lead in leads)

    path.write_text("не json", encoding="utf-8")
    broken = Prospector(
        LLMClient(get_settings()),
        places=PlacesSource(live=False),
        optout=OptOutStore(path),
    )
    assert broken.plan_leads(query) == [], "нечитаемый список отказов = никому не пишем"


def test_publish_marks_suppressed_and_channel_unsupported(outreach_env):
    """Журнал отправок честный: sent / suppressed / channel_unsupported."""
    from factory.config import clear_settings_cache

    clear_settings_cache()
    from factory.graph.builder import create_factory_graph
    from factory.graph.nodes import publish_node

    graph = create_factory_graph()
    try:
        emailable = _lead()
        opted_out = _lead(
            name="Лавка «Отказ»",
            email="no@lavka.example",
            source_url="https://www.openstreetmap.org/node/77",
        )
        no_email = _lead(
            name="Студия без почты",
            email="",
            phone="",
            website="https://studio.example",
            source_url="https://www.openstreetmap.org/node/78",
        )
        OptOutStore(graph.deps.llm.settings.optout_path).suppress(opted_out.email)
        gate = graph.gates.create(
            gate_type=GateType.PUBLIC_COMMUNICATION,
            project_id="p3",
            description="Публикация и письма?",
            context={},
            unlocks=[
                "publish:telegram",
                emailable.contact_action,
                opted_out.contact_action,
                no_email.contact_action,
            ],
        )
        graph.gates.decide(gate.gate_id, approved=True, comment="разрешаю")
        state = {
            "publish_gate_id": gate.gate_id,
            "growth_draft": {
                "platform": "telegram",
                "title": "Запуск",
                "body": "Черновик поста",
                "ai_disclosure_required": True,
                "suggested_hashtags": [],
            },
            "leads": [
                emailable.model_dump(),
                opted_out.model_dump(),
                no_email.model_dump(),
            ],
            "outreach_draft": {
                emailable.lead_id: {"subject": "Тема", "body": "Текст", "ai_disclosure": True},
                opted_out.lead_id: {"subject": "Тема", "body": "Текст", "ai_disclosure": True},
            },
        }

        log = publish_node(state, graph.deps)["outreach_log"]

        assert [item["status"] for item in log] == [
            "sent", "suppressed", "channel_unsupported",
        ]
        assert "списк" in log[1]["reason"]
        assert log[2]["reason"].startswith("канал website_form")
    finally:
        graph.close()


# --------------------------------------------------- видимость: CLI и веб-API


def _run_outreach_thread(outreach_env, thread_id: str) -> None:
    """Прогнать поток до гейта проспектинга (leads в чекпоинте)."""
    os.environ["FACTORY_OUTREACH_ENABLED"] = "true"
    from factory.config import clear_settings_cache

    clear_settings_cache()
    from factory.graph.builder import create_factory_graph

    graph = create_factory_graph()
    try:
        graph.run(thread_id, initial={"project_id": thread_id, "thread_id": thread_id})
    finally:
        graph.close()


def test_cli_leads_shows_prospects_and_gate(outreach_env):
    """`factory leads` показывает лидов, черновики и что разрешит гейт."""
    from typer.testing import CliRunner

    from factory.cli import app as cli_app

    _run_outreach_thread(outreach_env, "cli-leads")

    result = CliRunner().invoke(cli_app, ["leads", "--thread", "cli-leads"])
    assert result.exit_code == 0, result.output
    assert "Лиды потока cli-leads" in result.output
    assert "email" in result.output
    assert "одобрение разрешит письма" in result.output
    assert "factory gate decide" in result.output

    as_json = CliRunner().invoke(cli_app, ["leads", "--thread", "cli-leads", "--json"])
    payload = json.loads(as_json.output[as_json.output.index("{") :])
    assert payload["leads"], "JSON обязан содержать лидов"
    assert payload["outreach_draft"], "JSON обязан содержать черновики писем"


def test_cli_leads_unknown_thread(outreach_env):
    from typer.testing import CliRunner

    from factory.cli import app as cli_app

    result = CliRunner().invoke(cli_app, ["leads", "--thread", "нет-такого"])
    assert result.exit_code == 0, result.output
    assert "Поток не найден" in result.output


def test_outreach_api_reports_leads_optout_and_gates(outreach_env):
    """GET /api/outreach/{project} + те же поля в карточке потока."""
    from fastapi.testclient import TestClient

    from factory.web.app import app

    _run_outreach_thread(outreach_env, "api-outreach")
    OptOutStore(Path(os.environ["FACTORY_OPTOUT_PATH"])).suppress("hello@romashka.example")

    with TestClient(app) as tc:
        resp = tc.get("/api/outreach/api-outreach")
        assert resp.status_code == 200, resp.text
        body = resp.json()
        assert body["leads"], "API обязан показывать найденных лидов"
        assert body["counts"]["leads"] == len(body["leads"])
        assert body["counts"]["drafted"] >= 1
        assert body["counts"]["opted_out"] == 1
        assert body["optout"]["entries"][-1]["email"] == "hello@romashka.example"
        assert body["gates"], "гейт с send_to_customer должен быть виден"
        unlocks = [u for gate in body["gates"] for u in gate.get("unlocks", [])]
        assert any(u.startswith("send_to_customer:") for u in unlocks)

        thread = tc.get("/api/threads/api-outreach").json()
        assert thread["leads"] == body["leads"]
        assert thread["outreach_draft"] == body["drafts"]
        assert thread["outreach_log"] == []

        missing = tc.get("/api/outreach/нет-такого")
        assert missing.status_code == 404
