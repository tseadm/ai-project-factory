"""L66: демо под нишу лида — страница предприятия со ссылкой на рабочий продукт.

Петля C («лид → демо → письмо») до L66 обещала «покажем, как это выглядит на
вашей точке», а показать было нечего. Здесь проверяется, что фабрика **сначала**
собирает демо под нишу конкретного предприятия и только потом письмо получает
ссылку на него — и только тогда, когда продукт уже в свете:

* демо без живого адреса не строится (`build` -> `None`), относительную ссылку
  в письмо не ставим и хост не выдумываем;
* ссылка в письме — одна строка, без дублей, и в пределах лимита тела письма;
* правила проспектинга не тронуты: письмо по-прежнему уходит только по APPROVED
  гейту с `send_to_customer:<lead_id>`, отписка и журнал отправок на месте;
* страница демо отдаётся с `noindex`, закрыта в `robots.txt` (`Disallow: /d/`) и
  открывается только у релиза в свете, иначе — та же 404, что у витрины;
* переход по демо считается в счётчике (`services/clicks`, канал `outreach`).
"""

from __future__ import annotations

import html
import json
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace

import pytest

from factory.services import clicks, lead_demo, showcase
from factory.services.templates import DEFAULT_TEMPLATE_KEY

FACTORY = "https://factory.example.com"
LIVE = "https://coffee.example"


@pytest.fixture()
def workdir(tmp_path):
    return tmp_path / "projects"


@pytest.fixture()
def env(tmp_path, monkeypatch):
    monkeypatch.setenv("FACTORY_ENV", "test")
    monkeypatch.setenv("FACTORY_LLM_BACKEND", "mock")
    monkeypatch.setenv("FACTORY_AUTO_APPROVE_GATES", "true")
    monkeypatch.setenv("FACTORY_CHECKPOINT_DB_PATH", str(tmp_path / "ckpt.sqlite3"))
    monkeypatch.setenv("FACTORY_WORKDIR_ROOT", str(tmp_path / "projects"))
    monkeypatch.setenv("FACTORY_GATES_DIR", str(tmp_path / "gates"))
    from factory.config import clear_settings_cache

    clear_settings_cache()
    yield tmp_path
    clear_settings_cache()


def _lead(
    lead_id: str = "lead-aaa111",
    name: str = "Цветочная лавка «Ромашка»",
    category: str = "shop=florist",
    city: str = "Москва",
    **extra,
) -> dict:
    data = {
        "lead_id": lead_id,
        "name": name,
        "category": category,
        "address": "ул. Ленина, 12",
        "city": city,
        "email": "hello@romashka.example",
        "source": "osm",
    }
    data.update(extra)
    return data


def _card(project_id: str = "d-1", *, released: bool = True) -> showcase.Card:
    return showcase.build(
        project_id,
        release={
            "released": released,
            "live_url": LIVE if released else "",
            "channels": [],
            "reason": "" if released else "гейт не решён",
        },
        idea={
            "title": "Кофейная подписка Coffee Club",
            "description": "Три тарифа и форма заявки за минуту.",
        },
        idea_source="owner",
    )


def _publish(workdir: Path, project_id: str = "d-1", **kwargs) -> None:
    showcase.write_card(workdir / project_id[:32], _card(project_id, **kwargs))


# --------------------------------------------------------------- валидация id


@pytest.mark.parametrize("lead_id", ["lead-aaa111", "a", "A.b_c-1", "lead_" + "x" * 42])
def test_valid_lead_id(lead_id):
    assert lead_demo.valid_lead_id(lead_id)


@pytest.mark.parametrize("lead_id", ["", None, "../etc/passwd", "with space", "-dash", "a" * 60])
def test_invalid_lead_id(lead_id):
    assert not lead_demo.valid_lead_id(lead_id)


# --------------------------------------------------------------------- сборка


def test_build_without_live_url_is_none(tmp_path):
    """Продукт не в свете — демо нечего показывать: ссылка вела бы в пустоту."""
    assert lead_demo.build(tmp_path / "projects", "d-1", _lead()) is None


def test_build_rejects_bad_project_or_lead(tmp_path):
    root = tmp_path / "projects"
    assert lead_demo.build(root, "../etc", _lead(), product_url=LIVE) is None
    assert lead_demo.build(root, "d-1", _lead(lead_id="../evil"), product_url=LIVE) is None
    assert lead_demo.build(root, "d-1", _lead(name=""), product_url=LIVE) is None
    assert lead_demo.build(root, "d-1", {"lead_id": "lead-aaa111"}, product_url=LIVE) is None


def test_build_takes_live_url_from_the_showcase(workdir):
    _publish(workdir, "d-2")
    demo = lead_demo.build(workdir, "d-2", _lead())
    assert demo is not None
    assert demo.product_url == LIVE
    assert demo.product == "Кофейная подписка Coffee Club"
    assert demo.path == "/d/d-2/lead-aaa111"
    assert demo.url == ""  # без адреса фабрики ссылку не строим


def test_build_prefers_explicit_product_url(workdir):
    _publish(workdir, "d-3")
    demo = lead_demo.build(workdir, "d-3", _lead(), product_url="https://other.example")
    assert demo is not None
    assert demo.product_url == "https://other.example"


def test_build_skips_an_unsafe_url_and_falls_back_to_the_showcase(workdir):
    _publish(workdir, "d-4")
    demo = lead_demo.build(workdir, "d-4", _lead(), product_url="javascript:alert(1)")
    assert demo is not None
    assert demo.product_url == LIVE


def test_build_takes_the_niche_template(workdir):
    demo = lead_demo.build(
        workdir, "d-5", _lead(category="shop=florist", city="Казань"), product_url=LIVE,
    )
    assert demo is not None
    assert demo.niche == "florist"
    assert demo.niche_title == "Цветочный магазин"
    assert demo.city == "Казань"
    assert "витрина" in demo.pitch.lower()
    assert demo.cta


def test_build_falls_back_to_the_default_template(workdir):
    demo = lead_demo.build(
        workdir, "d-6", _lead(category="shop=nonexistent-xyz"), product_url=LIVE,
    )
    assert demo is not None
    assert demo.niche == DEFAULT_TEMPLATE_KEY


def test_build_takes_the_product_name_from_the_argument(workdir):
    demo = lead_demo.build(
        workdir,
        "d-7",
        _lead(category="amenity=cafe", name="Кафе «Утро»"),
        product="Кофейная подписка",
        product_url=LIVE,
    )
    assert demo is not None
    assert demo.niche == "cafe"
    assert demo.product == "Кофейная подписка"


def test_build_strips_newlines_from_the_card(workdir):
    demo = lead_demo.build(
        workdir, "d-8", _lead(name="Лавка\nс переводом  строки"), product_url=LIVE,
    )
    assert demo is not None
    assert "\n" not in demo.name
    assert demo.name == "Лавка с переводом строки"


def test_build_keeps_the_base_url_for_the_letter(workdir):
    demo = lead_demo.build(workdir, "d-9", _lead(), base_url=FACTORY, product_url=LIVE)
    assert demo is not None
    assert demo.url == f"{FACTORY}/d/d-9/lead-aaa111"


def test_attach_all_writes_demos_and_skips_bad_cards(workdir):
    leads = [_lead(), _lead(lead_id="../evil"), {"name": "без id"}, _lead(lead_id="lead-bbb222")]
    demos = lead_demo.attach_all(workdir, "d-10", leads, product_url=LIVE)
    assert [d.lead_id for d in demos] == ["lead-aaa111", "lead-bbb222"]
    assert lead_demo.demo_path(workdir, "d-10", "lead-aaa111").is_file()
    assert lead_demo.html_path(workdir, "d-10", "lead-aaa111").is_file()
    assert len(lead_demo.list_demos(workdir, "d-10")) == 2


def test_attach_all_without_live_url_writes_nothing(workdir):
    assert lead_demo.attach_all(workdir, "d-11", [_lead()]) == []
    assert lead_demo.list_demos(workdir, "d-11") == []


# ----------------------------------------------------------------- хранение


def test_write_and_read_roundtrip(workdir):
    demo = lead_demo.build(workdir, "d-12", _lead(), base_url=FACTORY, product_url=LIVE)
    assert demo is not None
    path = lead_demo.write(workdir, "d-12", demo)
    assert path is not None and path.is_file()
    back = lead_demo.read(workdir, "d-12", demo.lead_id)
    assert back is not None
    assert back.lead_id == demo.lead_id
    assert back.name == demo.name
    assert back.product_url == LIVE
    assert back.url == demo.url


def test_read_missing_and_broken(workdir):
    assert lead_demo.read(workdir, "d-13", "lead-none") is None
    path = lead_demo.demo_path(workdir, "d-13", "lead-bad")
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("{не json", encoding="utf-8")
    assert lead_demo.read(workdir, "d-13", "lead-bad") is None
    path.write_text("[]", encoding="utf-8")
    assert lead_demo.read(workdir, "d-13", "lead-bad") is None
    assert lead_demo.read(workdir, "../etc", "lead-bad") is None
    assert lead_demo.read(workdir, "d-13", "../etc") is None


def test_write_refuses_bad_ids(workdir):
    demo = lead_demo.build(workdir, "d-14", _lead(), product_url=LIVE)
    assert demo is not None
    assert lead_demo.write(workdir, "../etc", demo) is None


def test_list_demos_fresh_first(workdir):
    for index, lead_id in enumerate(("lead-aaa111", "lead-bbb222", "lead-ccc333")):
        demo = lead_demo.build(workdir, "d-15", _lead(lead_id=lead_id), product_url=LIVE)
        assert demo is not None
        demo = replace(demo, created_at=f"2026-01-0{index + 1}T00:00:00+00:00")
        lead_demo.write(workdir, "d-15", demo)
    assert [d.lead_id for d in lead_demo.list_demos(workdir, "d-15")] == [
        "lead-ccc333",
        "lead-bbb222",
        "lead-aaa111",
    ]


def test_demos_are_capped(workdir, monkeypatch):
    monkeypatch.setattr(lead_demo, "MAX_DEMOS", 2)
    for index in range(4):
        demo = lead_demo.build(
            workdir, "d-16", _lead(lead_id=f"lead-{index:03d}"), product_url=LIVE,
        )
        assert demo is not None
        lead_demo.write(workdir, "d-16", demo)
    assert len(lead_demo.list_demos(workdir, "d-16")) == 2


def test_list_demos_ignores_bad_project_id(workdir):
    assert lead_demo.list_demos(workdir, "../etc") == []


# ------------------------------------------------------------------- объект


def test_demo_url_without_base_is_empty():
    demo = lead_demo.Demo(
        project_id="d-17", lead_id="lead-aaa111", name="Лавка", product_url=LIVE,
    )
    assert demo.path == "/d/d-17/lead-aaa111"
    assert demo.url == ""
    line = demo.as_line()
    assert line.startswith("lead-aaa111 | Лавка | ")
    assert "/d/d-17/lead-aaa111" in line
    assert LIVE in line


def test_demo_as_dict_carries_url_and_path():
    demo = lead_demo.Demo(
        project_id="d-18",
        lead_id="lead-aaa111",
        name="Лавка",
        niche_title="Цветочный магазин",
        base_url=FACTORY,
    )
    data = demo.as_dict()
    assert data["path"] == "/d/d-18/lead-aaa111"
    assert data["url"] == f"{FACTORY}/d/d-18/lead-aaa111"
    assert data["created_at"]


def test_from_dict_survives_garbage():
    demo = lead_demo.Demo.from_dict({"lead_id": 42, "name": None, "product_url": "javascript:1"})
    assert demo.lead_id == "42"
    assert demo.name == "предприятие"
    assert demo.product_url == ""
    assert lead_demo.Demo.from_dict({}).lead_id == ""


# ------------------------------------------------------------ ссылка в письмо


def test_link_line_has_the_label():
    line = lead_demo.link_line("https://x.example/d/1/2")
    assert line == f"{lead_demo.LINK_LABEL} https://x.example/d/1/2"


def test_add_link_appends_once():
    body = "Здравствуйте! Пишем по делу."
    url = "https://factory.example.com/d/p/lead-1"
    once = lead_demo.add_link(body, url)
    assert once.endswith(f"{lead_demo.LINK_LABEL} {url}")
    assert lead_demo.add_link(once, url) == once


def test_add_link_ignores_empty_or_unsafe_url():
    body = "Текст письма"
    assert lead_demo.add_link(body, "") == body
    assert lead_demo.add_link(body, "javascript:alert(1)") == body


def test_add_link_trims_a_long_body():
    body = "а" * 5000
    url = "https://factory.example.com/d/p/lead-1"
    out = lead_demo.add_link(body, url)
    assert len(out) <= lead_demo.BODY_LIMIT
    assert url in out


# --------------------------------------------------------------------- HTML


def test_render_html_is_noindex_and_leads_to_the_product():
    demo = lead_demo.Demo(
        project_id="d-19",
        lead_id="lead-aaa111",
        name="Цветочная лавка «Ромашка»",
        niche_title="Цветочный магазин",
        city="Москва",
        product="Кофейная подписка Coffee Club",
        product_url=LIVE,
        pitch="Букеты покупают в моменте.",
        cta="Ответьте на письмо.",
        base_url=FACTORY,
    )
    page = lead_demo.render_html(demo)
    assert 'name="robots" content="noindex"' in page
    assert f'href="{LIVE}"' in page
    assert "Открыть рабочий продукт" in page
    assert "Цветочная лавка «Ромашка»" in page
    assert "Цветочный магазин · Москва" in page
    assert f"{FACTORY}/d/d-19/lead-aaa111" in page
    assert f"{FACTORY}/?remix=d-19" in page


def test_render_html_without_product_url_says_so():
    demo = lead_demo.Demo(project_id="d-20", lead_id="lead-aaa111", name="Лавка")
    page = lead_demo.render_html(demo)
    assert "Живой адрес продукта ещё не получен." in page
    assert "Открыть рабочий продукт" not in page


def test_render_html_escapes_the_card_text():
    demo = lead_demo.Demo(
        project_id="d-21",
        lead_id="lead-aaa111",
        name="<script>alert(1)</script>",
        city='" onmouseover="x',
        product_url=LIVE,
    )
    page = lead_demo.render_html(demo)
    assert "<script>alert(1)</script>" not in page
    assert html.escape("<script>alert(1)</script>", quote=True) in page
    assert 'onmouseover="x"' not in page


def test_render_html_base_url_from_demo_when_not_passed():
    demo = lead_demo.Demo(
        project_id="d-22",
        lead_id="lead-aaa111",
        name="Лавка",
        base_url=FACTORY,
    )
    page = lead_demo.render_html(demo)
    assert f'rel="canonical" href="{FACTORY}/d/d-22/lead-aaa111"' in page


def test_render_missing_is_noindex_and_says_nothing_about_ids():
    page = lead_demo.render_missing()
    assert 'name="robots" content="noindex"' in page
    assert "Демо не найдено" in page
    assert "/d/" not in page


# --------------------------------------------------------------- веб: /d/...


@pytest.fixture()
def client(tmp_path, monkeypatch, workdir):
    monkeypatch.setenv("FACTORY_ENV", "test")
    monkeypatch.setenv("FACTORY_LLM_BACKEND", "mock")
    monkeypatch.setenv("FACTORY_WORKDIR_ROOT", str(workdir))
    monkeypatch.setenv("FACTORY_CHECKPOINT_DB_PATH", str(tmp_path / "ckpt.sqlite3"))
    monkeypatch.setenv("FACTORY_GATES_DIR", str(tmp_path / "gates"))
    monkeypatch.setenv("FACTORY_CLICKS_PATH", str(tmp_path / "clicks.json"))
    monkeypatch.chdir(tmp_path)

    from factory.config import clear_settings_cache

    clear_settings_cache()
    from fastapi.testclient import TestClient

    from factory.web.app import app

    with TestClient(app) as tc:
        yield tc
    clear_settings_cache()


def _clicks_file() -> Path:
    return Path("clicks.json")


def test_demo_page_opens_and_counts_a_click(client, workdir):
    _publish(workdir, "dw-1")
    lead = _lead()
    lead_demo.attach_all(workdir, "dw-1", [lead], product_url=LIVE, base_url=FACTORY)
    resp = client.get(f"/d/dw-1/{lead['lead_id']}")
    assert resp.status_code == 200
    assert "Цветочная лавка «Ромашка»" in resp.text
    assert LIVE in resp.text
    assert 'name="robots" content="noindex"' in resp.text
    stats = clicks.read("dw-1", _clicks_file())
    assert stats.clicks == 1
    assert stats.channels() == {lead_demo.DEMO_CHANNEL: 1}


def test_demo_page_hides_unreleased_project(client, workdir):
    lead = _lead()
    lead_demo.attach_all(workdir, "dw-2", [lead], product_url=LIVE)
    resp = client.get(f"/d/dw-2/{lead['lead_id']}")
    assert resp.status_code == 404
    assert "Демо не найдено" in resp.text
    assert clicks.read("dw-2", _clicks_file()).clicks == 0


def test_demo_page_unknown_lead_is_404(client, workdir):
    _publish(workdir, "dw-3")
    resp = client.get("/d/dw-3/lead-nope")
    assert resp.status_code == 404
    assert clicks.read("dw-3", _clicks_file()).clicks == 0


def test_demo_page_unknown_project_is_404(client):
    assert client.get("/d/nope/lead-x").status_code == 404
    assert client.get("/d/..%2Fetc/lead-x").status_code == 404


def test_demo_page_needs_no_api_key(client, workdir, monkeypatch):
    from factory.config import clear_settings_cache

    lead = _lead()
    _publish(workdir, "dw-4")
    lead_demo.attach_all(workdir, "dw-4", [lead], product_url=LIVE)
    monkeypatch.setenv("FACTORY_REQUIRE_API_KEY", "true")
    clear_settings_cache()
    resp = client.get(f"/d/dw-4/{lead['lead_id']}")
    assert resp.status_code == 200


def test_robots_disallows_lead_demos(client):
    from factory.services import gallery as gallery_service

    assert "Disallow: /d/" in gallery_service.robots()
    assert "Disallow: /d/" in client.get("/robots.txt").text


# ------------------------------------------------------------ узел release


class _Gates:
    def load(self, gate_id: str):
        return None


def _deps(tmp_path: Path, *, factory_url: str = FACTORY, demo: bool = True) -> SimpleNamespace:
    settings = SimpleNamespace(factory_url=factory_url, outreach_demo=demo)
    return SimpleNamespace(
        gates=_Gates(),
        workdir_root=str(tmp_path / "projects"),
        llm=SimpleNamespace(settings=settings),
    )


def test_release_node_builds_lead_demos(tmp_path):
    from factory.graph.nodes import release_node

    deps = _deps(tmp_path)
    lead = _lead()
    out = release_node(
        {
            "project_id": "l66-rel",
            "idea_source": "owner",
            "ideas": [{"title": "Кофейная подписка Coffee Club", "description": "Три тарифа."}],
            "deploy_result": {"ok": True, "dry_run": False, "url": LIVE},
            "leads": [lead],
            "outreach_draft": {
                lead["lead_id"]: {"subject": "Тема", "body": "Текст письма", "ai_disclosure": True},
            },
        },
        deps,
    )
    assert out["phase"] == "release"
    assert "lead demos: 1" in out["audit_log"]
    draft = out["outreach_draft"][lead["lead_id"]]
    assert draft["demo"]["lead_id"] == lead["lead_id"]
    assert f"{FACTORY}/d/l66-rel/{lead['lead_id']}" in draft["body"]
    demo = lead_demo.read(deps.workdir_root, "l66-rel", lead["lead_id"])
    assert demo is not None
    assert demo.product_url == LIVE
    assert demo.niche == "florist"
    assert lead_demo.html_path(deps.workdir_root, "l66-rel", lead["lead_id"]).is_file()


def test_release_node_skips_demos_when_flag_is_off(tmp_path):
    from factory.graph.nodes import release_node

    deps = _deps(tmp_path, demo=False)
    lead = _lead()
    out = release_node(
        {
            "project_id": "l66-off",
            "ideas": [{"title": "Кофейная подписка Coffee Club"}],
            "deploy_result": {"ok": True, "dry_run": False, "url": LIVE},
            "leads": [lead],
            "outreach_draft": {
                lead["lead_id"]: {"subject": "Тема", "body": "Текст письма", "ai_disclosure": True},
            },
        },
        deps,
    )
    assert out["phase"] == "release"
    assert "outreach_draft" not in out
    assert lead_demo.list_demos(deps.workdir_root, "l66-off") == []


def test_release_node_without_leads_writes_no_demos(tmp_path):
    from factory.graph.nodes import release_node

    deps = _deps(tmp_path)
    out = release_node(
        {
            "project_id": "l66-noleads",
            "ideas": [{"title": "Кофейная подписка Coffee Club"}],
            "deploy_result": {"ok": True, "dry_run": False, "url": LIVE},
        },
        deps,
    )
    assert out["phase"] == "release"
    assert "outreach_draft" not in out
    assert lead_demo.list_demos(deps.workdir_root, "l66-noleads") == []


def test_release_node_unreleased_builds_no_demos(tmp_path):
    from factory.graph.nodes import release_node

    deps = _deps(tmp_path)
    lead = _lead()
    out = release_node(
        {
            "project_id": "l66-block",
            "ideas": [{"title": "Кофейная подписка Coffee Club"}],
            "deploy_result": {"ok": True, "dry_run": True},
            "leads": [lead],
        },
        deps,
    )
    assert out["phase"] == "awaiting_release"
    assert lead_demo.list_demos(deps.workdir_root, "l66-block") == []


# ------------------------------------------------------------ узел publish


@pytest.fixture()
def pub_env(tmp_path, monkeypatch):
    for key in (
        "FACTORY_AUTO_APPROVE_GATES",
        "FACTORY_OUTREACH_ENABLED",
        "FACTORY_OUTREACH_DEMO",
        "FACTORY_OUTREACH_SEND_DELAY_SECONDS",
        "FACTORY_OUTREACH_DAILY_LIMIT",
        "FACTORY_OUTREACH_DOMAIN_LIMIT",
        "FACTORY_OUTREACH_COOLDOWN_DAYS",
        "FACTORY_PUBLIC_URL",
        "FACTORY_UNSUBSCRIBE_SECRET",
        "FACTORY_UNSUBSCRIBE_BASE_URL",
        "FACTORY_REQUIRE_API_KEY",
        "FACTORY_TENANT_API_KEYS",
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
    monkeypatch.setenv("FACTORY_PUBLISH_EMAIL_SMTP_HOST", "smtp.example")
    monkeypatch.setenv("FACTORY_PUBLISH_EMAIL_FROM", "owner@example.com")
    monkeypatch.setenv("FACTORY_PUBLIC_URL", FACTORY)
    from factory.config import clear_settings_cache

    clear_settings_cache()
    yield tmp_path
    clear_settings_cache()


def _approved_gate(graph, lead: dict, project_id: str):
    from factory.domain.gate import GateType

    gate = graph.gates.create(
        gate_type=GateType.PUBLIC_COMMUNICATION,
        project_id=project_id,
        description="Письма предприятиям?",
        context={},
        unlocks=["publish:telegram", f"send_to_customer:{lead['lead_id']}"],
    )
    graph.gates.decide(gate.gate_id, approved=True, comment="разрешаю")
    return gate


def _publish_state(gate_id: str, lead: dict, project_id: str) -> dict:
    return {
        "project_id": project_id,
        "publish_gate_id": gate_id,
        "ideas": [{"title": "Кофейная подписка Coffee Club", "description": "Три тарифа."}],
        "deploy_result": {"ok": True, "dry_run": False, "url": LIVE},
        "growth_draft": {
            "platform": "telegram",
            "title": "Запуск",
            "body": "Черновик поста",
            "ai_disclosure_required": True,
            "suggested_hashtags": [],
        },
        "leads": [lead],
        "outreach_draft": {
            lead["lead_id"]: {"subject": "Тема", "body": "Текст письма", "ai_disclosure": True},
        },
    }


def test_publish_node_letter_carries_the_demo_link(pub_env, monkeypatch):
    from factory.agents import prospector as prospector_mod
    from factory.graph.builder import create_factory_graph
    from factory.graph.nodes import publish_node

    captured: dict = {}

    def fake_send(cfg, *, to, subject, body, headers=None):
        captured.update({"to": to, "subject": subject, "body": body})
        return {"ok": True, "message_id": "<id@smtp>", "port": 465, "mode": "implicit"}

    monkeypatch.setattr(prospector_mod, "send_mail", fake_send)
    graph = create_factory_graph()
    try:
        lead = _lead()
        gate = _approved_gate(graph, lead, "l66-pub")
        log = publish_node(_publish_state(gate.gate_id, lead, "l66-pub"), graph.deps)[
            "outreach_log"
        ]
        url = f"{FACTORY}/d/l66-pub/{lead['lead_id']}"
        assert [item["status"] for item in log] == ["sent"]
        assert log[0]["demo_url"] == url
        assert url in captured["body"]
        demo = lead_demo.read(graph.deps.workdir_root, "l66-pub", lead["lead_id"])
        assert demo is not None
        assert demo.product_url == LIVE
        assert demo.niche == "florist"
    finally:
        graph.close()


def test_publish_node_without_demo_flag_sends_plain_letter(pub_env, monkeypatch):
    from factory.agents import prospector as prospector_mod
    from factory.config import clear_settings_cache
    from factory.graph.builder import create_factory_graph
    from factory.graph.nodes import publish_node

    monkeypatch.setenv("FACTORY_OUTREACH_DEMO", "false")
    clear_settings_cache()
    captured: dict = {}

    def fake_send(cfg, *, to, subject, body, headers=None):
        captured.update({"to": to, "subject": subject, "body": body})
        return {"ok": True, "message_id": "<id@smtp>", "port": 465, "mode": "implicit"}

    monkeypatch.setattr(prospector_mod, "send_mail", fake_send)
    graph = create_factory_graph()
    try:
        lead = _lead()
        gate = _approved_gate(graph, lead, "l66-pub-off")
        log = publish_node(_publish_state(gate.gate_id, lead, "l66-pub-off"), graph.deps)[
            "outreach_log"
        ]
        assert [item["status"] for item in log] == ["sent"]
        assert "demo_url" not in log[0]
        assert lead_demo.LINK_LABEL not in captured["body"]
        assert lead_demo.list_demos(graph.deps.workdir_root, "l66-pub-off") == []
    finally:
        graph.close()


def test_publish_node_without_live_url_sends_plain_letter(pub_env, monkeypatch):
    from factory.agents import prospector as prospector_mod
    from factory.graph.builder import create_factory_graph
    from factory.graph.nodes import publish_node

    captured: dict = {}

    def fake_send(cfg, *, to, subject, body, headers=None):
        captured.update({"to": to, "subject": subject, "body": body})
        return {"ok": True, "message_id": "<id@smtp>", "port": 465, "mode": "implicit"}

    monkeypatch.setattr(prospector_mod, "send_mail", fake_send)
    graph = create_factory_graph()
    try:
        lead = _lead()
        gate = _approved_gate(graph, lead, "l66-pub-nolive")
        state = _publish_state(gate.gate_id, lead, "l66-pub-nolive")
        state["deploy_result"] = {"ok": False, "dry_run": True, "url": ""}
        log = publish_node(state, graph.deps)["outreach_log"]
        assert [item["status"] for item in log] == ["sent"]
        assert "demo_url" not in log[0]
        assert lead_demo.LINK_LABEL not in captured["body"]
    finally:
        graph.close()


# ---------------------------------------------------------------------- CLI


def test_cli_demos_prints_rows(env, workdir):
    from typer.testing import CliRunner

    from factory.cli import app as cli_app

    lead = _lead()
    lead_demo.attach_all(workdir, "cli-demo", [lead], product_url=LIVE, base_url=FACTORY)
    res = CliRunner().invoke(cli_app, ["demos", "cli-demo"])
    assert res.exit_code == 0, res.output
    assert lead["lead_id"] in res.output
    assert "Цветочная лавка" in res.output


def test_cli_demos_json_carries_the_url(env, workdir, monkeypatch):
    from typer.testing import CliRunner

    from factory.cli import app as cli_app
    from factory.config import clear_settings_cache

    monkeypatch.setenv("FACTORY_PUBLIC_URL", FACTORY)
    clear_settings_cache()
    lead = _lead()
    lead_demo.attach_all(workdir, "cli-demo2", [lead], product_url=LIVE, base_url=FACTORY)
    res = CliRunner().invoke(cli_app, ["demos", "cli-demo2", "--json"])
    assert res.exit_code == 0, res.output
    data = json.loads(res.output)
    assert data["count"] == 1
    assert data["demos"][0]["lead_id"] == lead["lead_id"]
    assert data["demos"][0]["url"] == f"{FACTORY}/d/cli-demo2/{lead['lead_id']}"
    assert data["demos"][0]["product_url"] == LIVE


def test_cli_demos_empty(env, workdir):
    from typer.testing import CliRunner

    from factory.cli import app as cli_app

    res = CliRunner().invoke(cli_app, ["demos", "cli-demo3"])
    assert res.exit_code == 0, res.output
    assert "Демо нет" in res.output


def test_cli_demos_rejects_bad_id(env):
    from typer.testing import CliRunner

    from factory.cli import app as cli_app

    res = CliRunner().invoke(cli_app, ["demos", "../etc"])
    assert res.exit_code == 2
