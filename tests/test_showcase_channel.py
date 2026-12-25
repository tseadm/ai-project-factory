"""L78: витрина как канал — индексация, одна дорога, честный счётчик показов.

Публичные `/p/<id>` и `sitemap.xml` появились в L59/L64, но краулеры и люди
приходят не на них: у витрины не было собственного `canonical` (ссылка вела на
живой адрес продукта), микроразметки и `robots`, вход с витрины в галерею и
ремикс был неочевиден, а показы витрины не считались вовсе — владелец видел
только переходы по короткой ссылке `/r/<id>`.

Здесь проверяется, что:

* `canonical` и `og:url` витрины — сам адрес `/p/<id>` (а не чужой домен),
  `robots` пускает краулера только к релизу в свете, а микроразметка
  schema.org валидна и не превращается в скрипт от текста из LLM;
* с витрины одна дорога: «Хочу такой же» → `/?remix=<id>` и «Галерея релизов» →
  `/gallery`, а адрес витрины в `sitemap.xml` совпадает с её `canonical`;
* показ витрины считает `clicks.record_view`, и он честный: краулер, curl и
  python-httpx в счётчик не попадают, клики он не трогает, а битый файл
  статистики не ломает страницу.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from factory.services import clicks, gallery, showcase

LIVE = "https://coffee.example"
FACTORY = "https://factory.example.com"
HUMAN = "Mozilla/5.0 (Macintosh; Intel Mac OS X 14_0) AppleWebKit/537.36 Chrome/120.0 Safari/537.36"


@pytest.fixture()
def workdir(tmp_path):
    return tmp_path / "projects"


def _card(
    project_id: str = "ch-1",
    *,
    released: bool = True,
    live_url: str = LIVE,
    built_at: str = "2026-02-03T10:00:00+00:00",
    title: str = "Кофейная подписка",
    description: str = "Три тарифа и форма заявки.",
) -> showcase.Card:
    live = live_url if released else ""
    return showcase.Card(
        project_id=project_id,
        title=title,
        description=description,
        live_url=live,
        channels=() if live else ("telegram",),
        released=released,
        idea_source="owner",
        built_at=built_at,
    )


def _json_ld(page: str) -> dict:
    start = page.index('<script type="application/ld+json">')
    raw = page[start:].split(">", 1)[1].split("</script>", 1)[0]
    return json.loads(raw)


# ------------------------------------------------------- canonical витрины


def test_canonical_url_builds_the_showcase_address():
    assert showcase.canonical_url("ch-1", FACTORY) == f"{FACTORY}/p/ch-1"
    assert showcase.canonical_url("ch-1", f"{FACTORY}/") == f"{FACTORY}/p/ch-1"


def test_canonical_url_without_base_is_empty():
    """Относительный `canonical` краулеру бесполезен — не выдумываем его."""
    assert showcase.canonical_url("ch-1", "") == ""
    assert showcase.canonical_url("ch-1") == ""


@pytest.mark.parametrize("pid", ["../etc", "a/b", "", "проект"])
def test_canonical_url_rejects_bad_ids(pid):
    assert showcase.canonical_url(pid, FACTORY) == ""


def test_render_canonical_points_to_showcase_not_live_product():
    """Главная правка L78: canonical — сама витрина, а не домен продукта."""
    page = showcase.render(_card("ch-2"), base_url=FACTORY)
    assert f'<link rel="canonical" href="{FACTORY}/p/ch-2">' in page
    assert f'<meta property="og:url" content="{FACTORY}/p/ch-2">' in page
    assert f'property="og:url" content="{LIVE}"' not in page
    # живой адрес остался кнопкой «Открыть продукт»
    assert f'href="{LIVE}" rel="noopener"' in page


def test_render_without_base_has_no_canonical():
    page = showcase.render(_card("ch-3"))
    assert "canonical" not in page
    assert "og:url" not in page


def test_render_unreleased_has_no_canonical_even_with_base():
    """Не публиковали — не претендуем на поиск: ни canonical, ни разметки."""
    page = showcase.render(_card("ch-4", released=False), base_url=FACTORY)
    assert "canonical" not in page
    assert "application/ld+json" not in page


def test_render_public_page_is_indexable():
    page = showcase.render(_card("ch-5"), base_url=FACTORY)
    assert '<meta name="robots" content="index,follow">' in page


def test_render_unreleased_page_is_noindex():
    page = showcase.render(_card("ch-6", released=False), base_url=FACTORY)
    assert '<meta name="robots" content="noindex">' in page


def test_render_public_without_live_url_still_has_canonical():
    """Релиз в свете без живого адреса (публикация каналом) — витрина индексируется."""
    card = _card("ch-7", live_url="")
    page = showcase.render(card, base_url=FACTORY)
    assert f'<link rel="canonical" href="{FACTORY}/p/ch-7">' in page
    assert 'class="cta"' not in page


def test_render_missing_page_is_noindex_and_has_no_canonical():
    page = showcase.render_missing()
    assert '<meta name="robots" content="noindex">' in page
    assert "canonical" not in page


# ------------------------------------------------------------- микроразметка


def test_render_has_json_ld_about_the_product():
    page = showcase.render(_card("ch-8"), base_url=FACTORY)
    data = _json_ld(page)
    assert data["@context"] == "https://schema.org"
    assert data["@type"] == "SoftwareApplication"
    assert data["name"] == "Кофейная подписка"
    assert data["description"] == "Три тарифа и форма заявки."
    assert data["url"] == f"{FACTORY}/p/ch-8"
    assert data["datePublished"] == "2026-02-03"
    assert data["installUrl"] == LIVE


def test_json_ld_without_live_url_and_built_at_is_still_valid():
    card = _card("ch-9", live_url="", built_at="")
    data = _json_ld(showcase.render(card, base_url=FACTORY))
    assert data["name"] == "Кофейная подписка"
    assert "installUrl" not in data
    assert "datePublished" not in data


def test_json_ld_escapes_closing_script_from_llm_text():
    """`</script>` в названии не должен закрывать тег разметки (XSS)."""
    card = _card("ch-10", title='</script><script>alert(1)</script>')
    page = showcase.render(card, base_url=FACTORY)
    assert page.count("</script>") == 1
    assert "<script>alert(1)</script>" not in page
    assert _json_ld(page)["name"] == '</script><script>alert(1)</script>'


# --------------------------------------------------------- одна дорога в свет


def test_render_leads_to_gallery_and_remix():
    page = showcase.render(_card("ch-11"), base_url=FACTORY)
    assert 'href="/gallery"' in page
    assert 'href="/?remix=ch-11"' in page
    assert 'href="/"' in page


def test_gallery_leads_to_showcase_and_remix(workdir):
    pdir = workdir / "ch-12"
    showcase.write_card(pdir, _card("ch-12", live_url=LIVE))
    html = gallery.render_gallery(gallery.items(workdir), base_url=FACTORY)
    assert 'href="/p/ch-12"' in html
    assert 'href="/?remix=ch-12"' in html
    assert '<a class="cta" href="/?remix=ch-12">Хочу такой же</a>' in html


def test_sitemap_loc_of_showcase_is_its_canonical(workdir):
    pdir = workdir / "ch-13"
    showcase.write_card(pdir, _card("ch-13", live_url=LIVE))
    xml = gallery.sitemap(base_url=FACTORY, cards_items=gallery.items(workdir))
    assert f"<loc>{showcase.canonical_url('ch-13', FACTORY)}</loc>" in xml
    assert "<lastmod>2026-02-03</lastmod>" in xml


def test_robots_does_not_block_showcase_pages():
    text = gallery.robots(FACTORY)
    assert "Disallow: /p/" not in text
    assert "Allow: /" in text


# ------------------------------------------------------- счётчик: показы витрин


@pytest.mark.parametrize(
    "ua",
    [
        "Mozilla/5.0 (compatible; Googlebot/2.1; +http://www.google.com/bot.html)",
        "Mozilla/5.0 (compatible; YandexBot/3.0; +http://yandex.com/bots)",
        "Mozilla/5.0 (compatible; bingbot/2.0)",
        "curl/8.4.0",
        "python-requests/2.31.0",
        "python-httpx/0.27.0",
        "facebookexternalhit/1.1",
        "Slackbot-LinkExpanding 1.0",
        "Mozilla/5.0 (X11; Linux x86_64) HeadlessChrome/120.0",
    ],
)
def test_record_view_ignores_crawlers(tmp_path, ua):
    path = tmp_path / "clicks.json"
    stats = clicks.record_view("ch-bot", path=path, user_agent=ua)
    assert stats.views == 0
    assert not path.exists()


@pytest.mark.parametrize(
    "ua",
    ["Googlebot", "curl", "httpx", "Slackbot", "facebookexternalhit", "HeadlessChrome"],
)
def test_is_bot_spots_crawlers(ua):
    assert clicks.is_bot(f"Mozilla/5.0 {ua} 1.0") is True


@pytest.mark.parametrize("ua", [HUMAN, "Mozilla/5.0 (iPhone; CPU iPhone OS 17_0)", "", "   "])
def test_is_bot_passes_people_and_empty_agent(ua):
    assert clicks.is_bot(ua) is False


def test_record_view_counts_a_human(tmp_path):
    path = tmp_path / "clicks.json"
    stats = clicks.record_view("ch-14", path=path, user_agent=HUMAN)
    assert stats.views == 1
    assert stats.clicks == 0
    assert stats.last_at
    assert clicks.read("ch-14", path).views == 1


def test_record_view_counts_every_open(tmp_path):
    path = tmp_path / "clicks.json"
    clicks.record_view("ch-15", path=path, user_agent=HUMAN)
    stats = clicks.record_view("ch-15", path=path, user_agent=HUMAN)
    assert stats.views == 2


def test_click_does_not_reset_views(tmp_path):
    path = tmp_path / "clicks.json"
    clicks.record_view("ch-16", path=path, user_agent=HUMAN)
    clicks.record_view("ch-16", path=path, user_agent=HUMAN)
    stats = clicks.record("ch-16", channel="x", path=path)
    assert stats.views == 2
    assert stats.clicks == 1
    assert stats.channels() == {"x": 1}


def test_view_does_not_touch_clicks(tmp_path):
    path = tmp_path / "clicks.json"
    clicks.record("ch-17", channel="x", path=path)
    stats = clicks.record_view("ch-17", path=path, user_agent=HUMAN)
    assert stats.clicks == 1
    assert stats.views == 1


@pytest.mark.parametrize("pid", ["../etc", "", "a b"])
def test_record_view_rejects_bad_id(tmp_path, pid):
    path = tmp_path / "clicks.json"
    assert clicks.record_view(pid, path=path, user_agent=HUMAN).views == 0
    assert not path.exists()


def test_record_view_survives_a_broken_file(tmp_path):
    path = tmp_path / "clicks.json"
    path.write_text("{не json", encoding="utf-8")
    assert clicks.record_view("ch-18", path=path, user_agent=HUMAN).views == 1


def test_views_total_and_summary(tmp_path):
    path = tmp_path / "clicks.json"
    clicks.record_view("ch-19", path=path, user_agent=HUMAN)
    clicks.record_view("ch-19", path=path, user_agent=HUMAN)
    clicks.record_view("ch-20", path=path, user_agent=HUMAN)
    clicks.record("ch-20", channel="x", path=path)
    assert clicks.views_total(path) == 3
    assert clicks.summary(path) == {"views": 3, "clicks": 1, "projects": 2}


def test_stats_dict_and_line_carry_views(tmp_path):
    path = tmp_path / "clicks.json"
    clicks.record_view("ch-21", path=path, user_agent=HUMAN)
    clicks.record("ch-21", channel="x", path=path)
    stats = clicks.read("ch-21", path)
    assert stats.as_dict()["views"] == 1
    assert stats.as_dict()["clicks"] == 1
    assert "показов витрины 1" in stats.as_line()
    assert "переходов 1 (x: 1)" in stats.as_line()


def test_stats_line_without_views_is_unchanged(tmp_path):
    path = tmp_path / "clicks.json"
    stats = clicks.record("ch-22", path=path)
    assert stats.as_line() == "переходов 1 (direct: 1)"


# ------------------------------------------------------------------ веб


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


def _publish(workdir: Path, project_id: str, *, released: bool = True) -> None:
    card = _card(
        project_id,
        released=released,
        live_url=LIVE if released else "",
    )
    showcase.write_card(workdir / project_id[:32], card)


def test_web_showcase_counts_a_human_view(client, workdir, tmp_path):
    _publish(workdir, "web-ch-1")
    resp = client.get("/p/web-ch-1", headers={"user-agent": HUMAN})
    assert resp.status_code == 200
    stats = clicks.read("web-ch-1", tmp_path / "clicks.json")
    assert stats.views == 1
    assert stats.clicks == 0


def test_web_showcase_does_not_count_a_crawler(client, workdir, tmp_path):
    _publish(workdir, "web-ch-2")
    resp = client.get(
        "/p/web-ch-2",
        headers={"user-agent": "Mozilla/5.0 (compatible; Googlebot/2.1)"},
    )
    assert resp.status_code == 200
    assert clicks.read("web-ch-2", tmp_path / "clicks.json").views == 0


def test_web_showcase_404_is_not_counted(client, tmp_path):
    resp = client.get("/p/nope-78", headers={"user-agent": HUMAN})
    assert resp.status_code == 404
    assert clicks.read("nope-78", tmp_path / "clicks.json").views == 0


def test_web_unreleased_showcase_is_not_counted(client, workdir, tmp_path):
    _publish(workdir, "web-ch-3", released=False)
    assert client.get("/p/web-ch-3", headers={"user-agent": HUMAN}).status_code == 404
    assert clicks.read("web-ch-3", tmp_path / "clicks.json").views == 0


def test_web_showcase_canonical_uses_public_url(client, workdir, monkeypatch):
    from factory.config import clear_settings_cache

    monkeypatch.setenv("FACTORY_PUBLIC_URL", FACTORY)
    clear_settings_cache()
    _publish(workdir, "web-ch-4")
    resp = client.get("/p/web-ch-4", headers={"user-agent": HUMAN})
    assert f'rel="canonical" href="{FACTORY}/p/web-ch-4"' in resp.text
    assert f'property="og:url" content="{FACTORY}/p/web-ch-4"' in resp.text
    assert "application/ld+json" in resp.text


def test_web_showcase_canonical_falls_back_to_the_request_host(client, workdir):
    _publish(workdir, "web-ch-5")
    resp = client.get("/p/web-ch-5", headers={"user-agent": HUMAN})
    assert 'rel="canonical" href="http://testserver/p/web-ch-5"' in resp.text


def test_web_showcase_leads_to_gallery_and_remix(client, workdir):
    _publish(workdir, "web-ch-6")
    resp = client.get("/p/web-ch-6", headers={"user-agent": HUMAN})
    assert "index,follow" in resp.text
    assert 'href="/gallery"' in resp.text
    assert 'href="/?remix=web-ch-6"' in resp.text


def test_web_redirect_counts_click_next_to_views(client, workdir, tmp_path):
    _publish(workdir, "web-ch-7")
    client.get("/p/web-ch-7", headers={"user-agent": HUMAN})
    resp = client.get("/r/web-ch-7?c=x", follow_redirects=False)
    assert resp.status_code == 302
    stats = clicks.read("web-ch-7", tmp_path / "clicks.json")
    assert stats.views == 1
    assert stats.clicks == 1
    assert stats.channels() == {"x": 1}


def test_web_showcase_survives_unreadable_clicks_file(client, workdir, tmp_path):
    """Счётчик не важнее страницы: битый файл статистики не ломает витрину."""
    _publish(workdir, "web-ch-8")
    (tmp_path / "clicks.json").write_text("{не json", encoding="utf-8")
    resp = client.get("/p/web-ch-8", headers={"user-agent": HUMAN})
    assert resp.status_code == 200
    assert "Кофейная подписка" in resp.text
    assert clicks.read("web-ch-8", tmp_path / "clicks.json").views == 1


def test_web_sitemap_and_canonical_agree(client, workdir):
    _publish(workdir, "web-ch-9")
    page = client.get("/p/web-ch-9", headers={"user-agent": HUMAN}).text
    xml = client.get("/sitemap.xml").text
    assert 'rel="canonical" href="http://testserver/p/web-ch-9"' in page
    assert "<loc>http://testserver/p/web-ch-9</loc>" in xml


def test_web_robots_keeps_showcase_open(client):
    assert "Disallow: /p/" not in client.get("/robots.txt").text


# ------------------------------------------------------------------ CLI


@pytest.fixture()
def env(tmp_path, monkeypatch):
    monkeypatch.setenv("FACTORY_ENV", "test")
    monkeypatch.setenv("FACTORY_LLM_BACKEND", "mock")
    monkeypatch.setenv("FACTORY_WORKDIR_ROOT", str(tmp_path / "projects"))
    monkeypatch.setenv("FACTORY_CHECKPOINT_DB_PATH", str(tmp_path / "ckpt.sqlite3"))
    monkeypatch.setenv("FACTORY_GATES_DIR", str(tmp_path / "gates"))
    monkeypatch.setenv("FACTORY_CLICKS_PATH", str(tmp_path / "clicks.json"))
    monkeypatch.chdir(tmp_path)
    from factory.config import clear_settings_cache

    clear_settings_cache()
    yield tmp_path
    clear_settings_cache()


def test_cli_gallery_stats_prints_views_and_clicks(env):
    from typer.testing import CliRunner

    from factory.cli import app as cli_app

    workdir = env / "projects"
    _publish(workdir, "cli-ch-1")
    path = env / "clicks.json"
    clicks.record_view("cli-ch-1", path=path, user_agent=HUMAN)
    clicks.record("cli-ch-1", channel="x", path=path)
    res = CliRunner().invoke(cli_app, ["gallery", "--stats"])
    assert res.exit_code == 0, res.output
    assert "показов витрины 1" in res.output
    assert "переходов 1 (x: 1)" in res.output
    assert "честный счётчик" in res.output


def test_cli_gallery_without_stats_has_no_counters(env):
    from typer.testing import CliRunner

    from factory.cli import app as cli_app

    workdir = env / "projects"
    _publish(workdir, "cli-ch-2")
    res = CliRunner().invoke(cli_app, ["gallery"])
    assert res.exit_code == 0, res.output
    assert "показов" not in res.output
    assert "честный счётчик" not in res.output


def test_cli_gallery_stats_json(env):
    from typer.testing import CliRunner

    from factory.cli import app as cli_app

    workdir = env / "projects"
    _publish(workdir, "cli-ch-3")
    path = env / "clicks.json"
    clicks.record_view("cli-ch-3", path=path, user_agent=HUMAN)
    clicks.record_view("cli-ch-3", path=path, user_agent=HUMAN)
    res = CliRunner().invoke(cli_app, ["gallery", "--stats", "--json"])
    assert res.exit_code == 0, res.output
    data = json.loads(res.output)
    assert data["stats"]["cli-ch-3"]["views"] == 2
    assert data["stats"]["cli-ch-3"]["clicks"] == 0
    assert data["summary"] == {"views": 2, "clicks": 0, "projects": 1}


def test_cli_showcase_writes_canonical_from_public_url(env, monkeypatch):
    from typer.testing import CliRunner

    from factory.cli import app as cli_app
    from factory.config import clear_settings_cache

    monkeypatch.setenv("FACTORY_PUBLIC_URL", FACTORY)
    clear_settings_cache()
    workdir = env / "projects"
    _publish(workdir, "cli-ch-4")
    target = env / "out" / "showcase.html"
    res = CliRunner().invoke(cli_app, ["showcase", "cli-ch-4", "--out", str(target)])
    assert res.exit_code == 0, res.output
    page = target.read_text(encoding="utf-8")
    assert f'<link rel="canonical" href="{FACTORY}/p/cli-ch-4">' in page
    assert 'href="/gallery"' in page
