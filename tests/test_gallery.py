"""L64: галерея витрин, каталог шаблонов ниш, `sitemap.xml` и `robots.txt`.

Петля D («витрины и шаблоны → поисковый трафик → новые забеги»): у фабрики была
одна публичная страница на релиз и ни одной страницы-списка, а нишевая стратегия
(`NicheThesis`) лежала внутри рабочего каталога и людям не показывалась. Здесь
проверяется, что галерея собирается из релизов в свете, шаблон ниши рождается из
детерминированного `niche_score`, а карта сайта и `robots.txt` пускают краулеров
только на публичные страницы.
"""

from __future__ import annotations

import json
from html import escape as html_escape
from pathlib import Path
from types import SimpleNamespace

import pytest

from factory.services import gallery, niche_templates, showcase

LIVE = "https://coffee.example"
FACTORY = "https://factory.example.com"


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


def _niche(**overrides) -> dict:
    """Нишевый тезис, который заведомо проходит порог шаблона."""
    data = {
        "moats": [
            {"name": "Свой обжар", "kind": "supply", "strength": 0.8},
            {"name": "Сообщество", "kind": "network", "strength": 0.7},
        ],
        "moats_hold_scaling": True,
        "scaling_barrier": "обжарка не масштабируется без склада",
        "market_width": "малый бизнес и фрилансеры",
        "market_depth": "подписка на зерно и обучение",
        "cost_advantage": "свой обжар сокращает закупку на треть",
        "cost_gap_pct": 40.0,
        "displacement_plan": "дешевле на 30% при том же качестве",
        "platform_layer": "API заказов для кофеен",
        "platform_lock_in": 0.4,
        "audience": {
            "segment": "кофейни и офисы",
            "size_users": 12000,
            "reachable_channels": ["telegram", "email"],
        },
        "phases": [
            {"phase": "pre_seed", "goal": "первая сотня подписчиков"},
            {"phase": "seed", "goal": "повторяемость заказов"},
            {"phase": "a", "goal": "склад и логистика"},
            {"phase": "b", "goal": "франшиза обжарки"},
            {"phase": "c", "goal": "платформа для кофеен"},
        ],
    }
    data.update(overrides)
    return data


def _idea(title: str = "Кофейная подписка Coffee Club", niche: dict | None = None) -> dict:
    return {
        "title": title,
        "description": "Три тарифа и форма заявки за минуту.",
        "niche": _niche() if niche is None else niche,
    }


def _card(
    project_id: str = "g-1",
    *,
    released: bool = True,
    live_url: str = LIVE,
    built_at: str = "2026-01-02T10:00:00+00:00",
    title: str = "Кофейная подписка Coffee Club",
) -> showcase.Card:
    live = live_url if released else ""
    return showcase.Card(
        project_id=project_id,
        title=title,
        description="Три тарифа и форма заявки за минуту.",
        live_url=live,
        channels=() if live else ("telegram",),
        released=released,
        idea_source="owner",
        built_at=built_at,
    )


def _publish(
    workdir: Path,
    project_id: str = "g-1",
    *,
    with_template: bool = True,
    **card_kwargs,
) -> None:
    """Положить на диск витрину релиза и (по умолчанию) его шаблон ниши."""
    card = _card(project_id, **card_kwargs)
    pdir = workdir / project_id[:32]
    showcase.write_card(pdir, card)
    if not with_template:
        return
    template = niche_templates.build(project_id, _idea(), live_url=card.live_url)
    if template is not None:
        niche_templates.write_template(pdir, template)


# ------------------------------------------------------------------ slug


def test_slugify_transliterates_cyrillic():
    assert niche_templates.slugify("Кофейная подписка") == "kofeynaya-podpiska"


def test_slugify_keeps_latin_words():
    assert niche_templates.slugify("Fresh Bread 2.0") == "fresh-bread-2-0"


def test_slugify_falls_back_to_project_id():
    assert niche_templates.slugify("???", fallback="Proj_7") == "proj-7"


def test_slugify_limits_length():
    slug = niche_templates.slugify("очень длинное название " * 8)
    assert len(slug) <= niche_templates.SLUG_LIMIT
    assert not slug.endswith("-")


def test_slugify_without_anything_is_empty():
    assert niche_templates.slugify("", fallback="") == ""


@pytest.mark.parametrize(
    "slug",
    ["coffee-club", "kofe-1", "a", "x" * niche_templates.SLUG_LIMIT],
)
def test_valid_slug_accepts_public_addresses(slug):
    assert niche_templates.valid_slug(slug)


@pytest.mark.parametrize(
    "slug",
    ["", "Coffee", "../etc", "a" * (niche_templates.SLUG_LIMIT + 1), "coffee--club", "-lead"],
)
def test_valid_slug_rejects_garbage(slug):
    assert niche_templates.valid_slug(slug) is False


# ------------------------------------------------------------------ балл ниши


def test_niche_score_of_empty_is_zero():
    assert niche_templates.niche_score({}) == 0.0
    assert niche_templates.niche_score(None) == 0.0  # type: ignore[arg-type]


def test_niche_score_survives_a_broken_thesis():
    """Мусор вместо тезиса — балл 0, а не исключение на весь каталог."""
    assert niche_templates.niche_score({"moats": "нет"}) == 0.0
    assert niche_templates.niche_score({"moats": [{"strength": 5}]}) == 0.0


def test_niche_score_of_full_thesis_is_high():
    assert niche_templates.niche_score(_niche()) >= 0.8


# ------------------------------------------------------------------ шаблон


def test_build_without_niche_is_none():
    assert niche_templates.build("p-1", {"title": "Продукт"}) is None
    assert niche_templates.build("p-1", {"title": "Продукт", "niche": {}}) is None
    assert niche_templates.build("p-1", None) is None


def test_build_low_score_is_none():
    """Пустая ниша в каталоге — SEO-мусор: ниже порога шаблона нет."""
    idea = {"title": "Продукт", "niche": {"market_width": "широкий"}}
    assert niche_templates.build("p-1", idea) is None


def test_build_rejects_bad_project_id():
    assert niche_templates.build("../etc", _idea()) is None


def test_build_requires_title():
    assert niche_templates.build("p-1", {"title": "", "niche": _niche()}) is None


def test_build_takes_audience_moats_and_phases():
    template = niche_templates.build("p-1", _idea(), live_url=LIVE)
    assert template is not None
    assert template.slug == "kofeynaya-podpiska-coffee-club"
    assert template.audience == "кофейни и офисы"
    assert template.audience_size == 12000
    assert template.channels == ("telegram", "email")
    assert template.moats[0] == "Свой обжар (supply)"
    assert (template.phases[0]) == ("pre_seed", "первая сотня подписчиков")
    assert template.cost_gap_pct == 40.0
    assert template.platform_layer == "API заказов для кофеен"
    assert template.live_url == LIVE
    assert template.score >= 0.8


def test_build_limits_moats_and_phases():
    niche = _niche(
        moats=[{"name": f"ров {i}", "kind": "data", "strength": 0.5} for i in range(12)],
        phases=[{"phase": "seed", "goal": f"цель {i}"} for i in range(12)],
    )
    template = niche_templates.build("p-1", _idea(niche=niche))
    assert template is not None
    assert len(template.moats) == niche_templates.MAX_MOATS
    assert len(template.phases) == niche_templates.MAX_PHASES


def test_build_phase_goal_falls_back_to_must_do():
    niche = _niche(phases=[{"phase": "pre_seed", "must_do": ["лендинг", "первые 100"]}])
    template = niche_templates.build("p-1", _idea(niche=niche))
    assert template is not None
    assert template.phases == (("pre_seed", "лендинг; первые 100"),)


def test_phases_without_a_name_are_skipped():
    """Строка фазы без имени в каталог не попадает: таблица роста — не мусор."""
    template = niche_templates.Template.from_dict(
        {"slug": "x", "title": "Ниша", "phases": [["", "что-то"], ["seed", "рост"]]}
    )
    assert template.phases == (("seed", "рост"),)


def test_build_idea_text_is_ready_for_the_form():
    template = niche_templates.build("p-1", _idea())
    assert template is not None
    assert template.idea_text.startswith("Кофейная подписка Coffee Club.")
    assert "\n" not in template.idea_text


def test_build_sanitizes_live_url():
    template = niche_templates.build("p-1", _idea(), live_url="javascript:alert(1)")
    assert template is not None
    assert template.live_url == ""


def test_build_refuses_a_thesis_that_fails_the_schema():
    """Тезис, не проходящий схему `NicheThesis`, шаблоном не становится."""
    niche = _niche(audience="не словарь")
    assert niche_templates.build("p-1", _idea(niche=niche)) is None


def test_build_without_audience_is_fine():
    niche = _niche()
    niche.pop("audience")
    template = niche_templates.build("p-1", _idea(niche=niche))
    assert template is not None
    assert template.audience == ""
    assert template.channels == ()


def test_template_roundtrip_on_disk(tmp_path):
    template = niche_templates.build("p-1", _idea(), live_url=LIVE)
    assert template is not None
    niche_templates.write_template(tmp_path, template)
    back = niche_templates.read_template(tmp_path)
    assert back is not None
    assert back.slug == template.slug
    assert back.moats == template.moats
    assert back.phases == template.phases
    assert back.score == template.score
    assert back.live_url == LIVE


def test_read_template_missing_and_broken(tmp_path):
    assert niche_templates.read_template(tmp_path) is None
    (tmp_path / niche_templates.TEMPLATE_FILE).write_text("{не json", encoding="utf-8")
    assert niche_templates.read_template(tmp_path) is None


def test_read_template_skips_empty_slug(tmp_path):
    (tmp_path / niche_templates.TEMPLATE_FILE).write_text(
        json.dumps({"slug": "", "title": "Ниша"}), encoding="utf-8",
    )
    assert niche_templates.read_template(tmp_path) is None


def test_template_from_dict_survives_garbage():
    template = niche_templates.Template.from_dict(
        {"slug": "x", "title": "Ниша", "moats": "нет", "phases": "нет", "audience_size": "abc"}
    )
    assert template.moats == ()
    assert template.phases == ()
    assert template.audience_size == 0


def test_template_as_line_has_slug_score_and_url():
    template = niche_templates.build("p-1", _idea(), live_url=LIVE)
    assert template is not None
    line = template.as_line()
    assert f"/t/{template.slug}" in line
    assert LIVE in line


def test_scan_keeps_only_public_templates(workdir):
    """Шаблон без живого адреса не публичен: «собери такой же» вёл бы в пустоту."""
    _publish(workdir, "p-live")
    _publish(workdir, "p-nolive", live_url="")
    slugs = [t.project_id for t in niche_templates.scan(workdir)]
    assert slugs == ["p-live"]


def test_scan_dedups_same_slug_keeping_best_score(workdir):
    _publish(workdir, "p-a")
    weak = niche_templates.build(
        "p-b",
        {"title": "Кофейная подписка Coffee Club", "niche": _niche(phases=[])},
        live_url=LIVE,
    )
    assert weak is not None
    niche_templates.write_template(workdir / "p-b", weak)
    found = niche_templates.scan(workdir)
    assert len(found) == 1
    assert found[0].project_id == "p-a"


def test_scan_sorts_by_score(workdir):
    _publish(workdir, "p-low")
    strong = niche_templates.build(
        "p-high", _idea(title="Другая ниша"), live_url=LIVE,
    )
    assert strong is not None
    niche_templates.write_template(workdir / "p-high", strong)
    found = niche_templates.scan(workdir)
    assert len(found) == 2
    assert found[0].score >= found[1].score


def test_scan_missing_dir_is_empty(tmp_path):
    assert niche_templates.scan(tmp_path / "no-such") == []


def test_scan_skips_hidden_and_files(workdir, tmp_path):
    workdir.mkdir(parents=True, exist_ok=True)
    (workdir / ".cache").mkdir()
    (workdir / "note.txt").write_text("x", encoding="utf-8")
    assert niche_templates.scan(workdir) == []


# ------------------------------------------------------------------ галерея: данные


def test_cards_only_public_and_newest_first(workdir):
    _publish(workdir, "old", built_at="2026-01-01T00:00:00+00:00")
    _publish(workdir, "new", built_at="2026-03-01T00:00:00+00:00")
    _publish(workdir, "hidden", released=False)
    ids = [c.project_id for c in gallery.cards(workdir)]
    assert ids == ["new", "old"]


def test_cards_limit(workdir):
    for i in range(4):
        _publish(workdir, f"p-{i}")
    assert len(gallery.cards(workdir, limit=2)) == 2


def test_cards_missing_dir_is_empty(tmp_path):
    assert gallery.cards(tmp_path / "no-such") == []


def test_items_carry_template_slug(workdir):
    _publish(workdir, "p-1")
    _publish(workdir, "p-2", with_template=False)
    items = gallery.items(workdir)
    by_id = {i.project_id: i for i in items}
    assert by_id["p-1"].template == "kofeynaya-podpiska-coffee-club"
    assert by_id["p-2"].template == ""
    assert by_id["p-1"].as_dict()["template"] == "kofeynaya-podpiska-coffee-club"


def test_item_carries_the_remix_entry(workdir):
    """Карточка галереи знает свой адрес входа «сделай такой же» (L71)."""
    _publish(workdir, "p-1")
    item = gallery.items(workdir)[0]
    assert item.remix_url == "/?remix=p-1"
    assert item.as_dict()["remix_url"] == "/?remix=p-1"


def test_item_without_a_valid_id_has_no_remix_entry():
    """Негодный id — пустая ссылка, а не форма с чужого имени."""
    assert gallery.Item(project_id="../etc", title="Продукт").remix_url == ""


def test_item_as_line_shows_template_and_url(workdir):
    _publish(workdir, "p-1")
    item = gallery.items(workdir)[0]
    line = item.as_line()
    assert "/t/kofeynaya-podpiska-coffee-club" in line
    assert LIVE in line


def test_niche_catalog_is_capped(workdir, monkeypatch):
    monkeypatch.setattr(niche_templates, "scan", lambda root: [object()] * 5)
    assert len(gallery.niche_catalog(workdir, limit=2)) == 2


# ------------------------------------------------------------------ галерея: HTML


def test_render_gallery_lists_releases(workdir):
    _publish(workdir, "p-1")
    html = gallery.render_gallery(gallery.items(workdir))
    assert "/p/p-1" in html
    assert "Кофейная подписка Coffee Club" in html
    assert "index,follow" in html


def test_render_gallery_shows_remix_and_template_links(workdir):
    _publish(workdir, "p-1")
    html = gallery.render_gallery(gallery.items(workdir))
    assert "/?remix=p-1" in html
    assert "Хочу такой же" in html
    assert "/t/kofeynaya-podpiska-coffee-club" in html
    assert "Шаблон ниши" in html


def test_render_gallery_remix_is_the_only_primary_button(workdir):
    """«Хочу такой же» — кнопка, а не четвёртая ссылка в строке `meta` (L71)."""
    _publish(workdir, "p-1")
    html = gallery.render_gallery(gallery.items(workdir))
    assert '<a class="cta" href="/?remix=p-1">Хочу такой же</a>' in html
    assert html.count("/?remix=p-1") == 1
    assert '<p class="meta"><a href="/p/p-1">Витрина</a>' in html


def test_render_gallery_tells_what_the_button_does(workdir):
    """Человек с поиска должен понять кнопку без чтения кода витрины."""
    _publish(workdir, "p-1")
    html = gallery.render_gallery(gallery.items(workdir))
    assert "Кнопка «Хочу такой же» открывает быстрый старт с готовой идеей" in html


def test_render_gallery_shows_the_live_product(workdir):
    _publish(workdir, "p-1")
    html = gallery.render_gallery(gallery.items(workdir))
    assert f'href="{LIVE}"' in html
    assert 'rel="noopener"' in html


def test_render_gallery_empty_state():
    html = gallery.render_gallery([])
    assert "Пока ни одного релиза в свете" in html
    assert "index,follow" in html


def test_render_gallery_counts_templates(workdir):
    _publish(workdir, "p-1")
    html = gallery.render_gallery(
        gallery.items(workdir), templates=gallery.niche_catalog(workdir),
    )
    assert "Шаблонов ниш в каталоге: 1" in html


def test_render_gallery_escapes_llm_text(workdir):
    _publish(workdir, "p-1", title="<script>alert(1)</script>")
    page = gallery.render_gallery(gallery.items(workdir))
    assert "<script>alert(1)</script>" not in page
    assert html_escape("<script>alert(1)</script>") in page


def test_render_gallery_has_canonical_with_base_url(workdir):
    _publish(workdir, "p-1")
    html = gallery.render_gallery(gallery.items(workdir), base_url=FACTORY)
    assert f'<link rel="canonical" href="{FACTORY}/gallery">' in html


def test_render_gallery_without_base_has_no_canonical(workdir):
    _publish(workdir, "p-1")
    assert "canonical" not in gallery.render_gallery(gallery.items(workdir))


def test_render_niches_lists_templates(workdir):
    _publish(workdir, "p-1")
    html = gallery.render_niches(gallery.niche_catalog(workdir))
    assert "/t/kofeynaya-podpiska-coffee-club" in html
    assert "Аудитория: кофейни и офисы" in html
    assert "/?remix=p-1" in html


def test_render_niches_remix_is_a_button(workdir):
    _publish(workdir, "p-1")
    html = gallery.render_niches(gallery.niche_catalog(workdir))
    assert '<a class="cta" href="/?remix=p-1">Собрать такой же</a>' in html
    assert html.count("/?remix=p-1") == 1


def test_render_niches_empty_state():
    html = gallery.render_niches([])
    assert "Шаблонов пока нет" in html
    assert "index,follow" in html


def test_render_niche_shows_facts_moats_and_phases(workdir):
    _publish(workdir, "p-1")
    template = gallery.niche_catalog(workdir)[0]
    html = gallery.render_niche(template)
    assert "Кофейная подписка Coffee Club" in html
    assert "Свой обжар (supply)" in html
    assert "pre-seed" in html
    assert "первая сотня подписчиков" in html
    assert "Издержки ниже отраслевых на 40%" in html
    assert "Платформенный слой: API заказов для кофеен" in html
    assert "/?remix=p-1" in html
    assert f'href="{LIVE}"' in html


def test_render_niche_counts_the_audience(workdir):
    _publish(workdir, "p-1")
    html = gallery.render_niche(gallery.niche_catalog(workdir)[0])
    assert "кофейни и офисы — 12 000" in html


def test_render_niche_escapes_text():
    template = niche_templates.build(
        "p-1",
        {
            "title": "Ниша <b>злая</b>",
            "niche": _niche(platform_layer="<script>x</script>"),
        },
        live_url=LIVE,
    )
    assert template is not None
    page = gallery.render_niche(template)
    assert "<script>x</script>" not in page
    assert html_escape("<script>x</script>") in page


def test_render_missing_is_noindex():
    html = gallery.render_missing()
    assert "noindex" in html
    assert "Шаблон не найден" in html


# ------------------------------------------------------------------ sitemap и robots


def test_sitemap_has_core_urls():
    xml = gallery.sitemap(base_url=FACTORY)
    assert xml.startswith('<?xml version="1.0" encoding="UTF-8"?>')
    assert f"<loc>{FACTORY}/</loc>" in xml
    assert f"<loc>{FACTORY}/gallery</loc>" in xml
    assert f"<loc>{FACTORY}/templates</loc>" in xml
    assert xml.rstrip().endswith("</urlset>")


def test_sitemap_lists_public_pages_and_templates(workdir):
    _publish(workdir, "p-1")
    xml = gallery.sitemap(
        base_url=FACTORY,
        cards_items=gallery.items(workdir),
        templates=gallery.niche_catalog(workdir),
    )
    assert f"<loc>{FACTORY}/p/p-1</loc>" in xml
    assert f"<loc>{FACTORY}/t/kofeynaya-podpiska-coffee-club</loc>" in xml


def test_sitemap_has_lastmod_date(workdir):
    _publish(workdir, "p-1", built_at="2026-01-02T10:00:00+00:00")
    xml = gallery.sitemap(base_url=FACTORY, cards_items=gallery.items(workdir))
    assert "<lastmod>2026-01-02</lastmod>" in xml


def test_sitemap_drops_broken_lastmod():
    item = gallery.Item(project_id="p-1", title="Продукт", built_at="вчера")
    xml = gallery.sitemap(base_url=FACTORY, cards_items=[item])
    assert "<lastmod>" not in xml


def test_sitemap_without_base_is_empty():
    """Протокол sitemap требует абсолютных адресов: без адреса карты нет."""
    assert gallery.sitemap(base_url="", cards_items=[gallery.Item("p", "П")]) == ""


def test_sitemap_escapes_the_base():
    xml = gallery.sitemap(base_url="https://f.example.com/a&b")
    assert html_escape("https://f.example.com/a&b/gallery") in xml


def test_robots_allows_public_and_blocks_private():
    text = gallery.robots(FACTORY)
    assert "User-agent: *" in text
    assert "Allow: /" in text
    assert "Disallow: /api/" in text
    assert "Disallow: /login" in text
    assert "Disallow: /auth/" in text
    assert "Disallow: /r/" in text
    assert f"Sitemap: {FACTORY}/sitemap.xml" in text


def test_robots_without_base_has_no_sitemap():
    text = gallery.robots("")
    assert "Sitemap:" not in text
    assert "Allow: /" in text


# ------------------------------------------------------------------ веб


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


def test_gallery_page_lists_released_project(client, workdir):
    _publish(workdir, "gw-1")
    resp = client.get("/gallery")
    assert resp.status_code == 200
    assert "/p/gw-1" in resp.text
    assert "Галерея релизов" in resp.text


def test_gallery_page_hides_unreleased(client, workdir):
    _publish(workdir, "gw-hidden", released=False)
    resp = client.get("/gallery")
    assert resp.status_code == 200
    assert "gw-hidden" not in resp.text
    assert "Пока ни одного релиза в свете" in resp.text


def test_gallery_page_shows_template_link(client, workdir):
    _publish(workdir, "gw-2")
    resp = client.get("/gallery")
    assert "kofeynaya-podpiska-coffee-club" in resp.text


def test_templates_page_lists_templates(client, workdir):
    _publish(workdir, "gw-3")
    resp = client.get("/templates")
    assert resp.status_code == 200
    assert "Шаблоны ниш" in resp.text
    assert "/t/kofeynaya-podpiska-coffee-club" in resp.text


def test_templates_page_empty(client):
    resp = client.get("/templates")
    assert resp.status_code == 200
    assert "Шаблонов пока нет" in resp.text


def test_template_page_opens_by_slug(client, workdir):
    _publish(workdir, "gw-4")
    resp = client.get("/t/kofeynaya-podpiska-coffee-club")
    assert resp.status_code == 200
    assert "Свой обжар (supply)" in resp.text
    assert "/?remix=gw-4" in resp.text


def test_template_page_unknown_slug_is_404(client):
    resp = client.get("/t/no-such-niche")
    assert resp.status_code == 404
    assert "noindex" in resp.text


def test_template_page_hides_unreleased(client, workdir):
    _publish(workdir, "gw-5", released=False)
    assert client.get("/t/kofeynaya-podpiska-coffee-club").status_code == 404


def test_sitemap_served_as_xml(client, workdir):
    _publish(workdir, "gw-6")
    resp = client.get("/sitemap.xml")
    assert resp.status_code == 200
    assert "xml" in resp.headers["content-type"]
    assert "/p/gw-6" in resp.text
    assert "/t/kofeynaya-podpiska-coffee-club" in resp.text


def test_sitemap_uses_public_url(client, workdir, monkeypatch):
    from factory.config import clear_settings_cache

    monkeypatch.setenv("FACTORY_PUBLIC_URL", FACTORY)
    clear_settings_cache()
    _publish(workdir, "gw-7")
    resp = client.get("/sitemap.xml")
    assert f"<loc>{FACTORY}/gallery</loc>" in resp.text
    assert f"<loc>{FACTORY}/p/gw-7</loc>" in resp.text


def test_sitemap_falls_back_to_the_request_host(client, workdir):
    _publish(workdir, "gw-8")
    resp = client.get("/sitemap.xml")
    assert "<loc>http://testserver/gallery</loc>" in resp.text
    assert "<loc>http://testserver/p/gw-8</loc>" in resp.text


def test_sitemap_hides_unreleased(client, workdir):
    _publish(workdir, "gw-hidden2", released=False)
    resp = client.get("/sitemap.xml")
    assert "gw-hidden2" not in resp.text


def test_robots_served_as_text(client):
    resp = client.get("/robots.txt")
    assert resp.status_code == 200
    assert resp.headers["content-type"].startswith("text/plain")
    assert "Disallow: /api/" in resp.text
    assert "Sitemap: http://testserver/sitemap.xml" in resp.text


def test_public_pages_need_no_api_key(client, workdir, monkeypatch):
    from factory.config import clear_settings_cache

    monkeypatch.setenv("FACTORY_REQUIRE_API_KEY", "true")
    clear_settings_cache()
    _publish(workdir, "gw-9")
    for path in ("/gallery", "/templates", "/sitemap.xml", "/robots.txt"):
        assert client.get(path).status_code == 200, path
    assert client.get("/t/kofeynaya-podpiska-coffee-club").status_code == 200


def test_gallery_canonical_uses_public_url(client, workdir, monkeypatch):
    from factory.config import clear_settings_cache

    monkeypatch.setenv("FACTORY_PUBLIC_URL", FACTORY)
    clear_settings_cache()
    _publish(workdir, "gw-10")
    resp = client.get("/gallery")
    assert f'rel="canonical" href="{FACTORY}/gallery"' in resp.text


# ------------------------------------------------------------------ узел release


class _Gates:
    def load(self, gate_id: str):
        return None


def _deps(tmp_path: Path) -> SimpleNamespace:
    return SimpleNamespace(gates=_Gates(), workdir_root=str(tmp_path / "projects"))


def test_release_node_writes_niche_template(tmp_path):
    from factory.graph.nodes import release_node

    deps = _deps(tmp_path)
    out = release_node(
        {
            "project_id": "rn-niche",
            "idea_source": "owner",
            "ideas": [_idea()],
            "deploy_result": {"ok": True, "dry_run": False, "url": LIVE},
        },
        deps,
    )
    assert out["phase"] == "release"
    template = niche_templates.read_template(Path(deps.workdir_root) / "rn-niche")
    assert template is not None
    assert template.title == "Кофейная подписка Coffee Club"
    assert template.live_url == LIVE
    assert template.slug


def test_release_node_without_niche_writes_no_template(tmp_path):
    from factory.graph.nodes import release_node

    deps = _deps(tmp_path)
    release_node(
        {
            "project_id": "rn-plain",
            "ideas": [{"title": "Продукт", "description": "Без нишевой стратегии."}],
            "deploy_result": {"ok": True, "dry_run": False, "url": LIVE},
        },
        deps,
    )
    assert niche_templates.read_template(Path(deps.workdir_root) / "rn-plain") is None


def test_release_node_template_without_live_url_is_not_public(tmp_path):
    from factory.graph.nodes import release_node

    deps = _deps(tmp_path)
    out = release_node(
        {
            "project_id": "rn-dry",
            "ideas": [_idea()],
            "deploy_result": {"ok": True, "dry_run": True},
        },
        deps,
    )
    assert out["phase"] == "awaiting_release"
    template = niche_templates.read_template(Path(deps.workdir_root) / "rn-dry")
    assert template is not None
    assert template.live_url == ""
    assert niche_templates.scan(Path(deps.workdir_root)) == []


# ------------------------------------------------------------------ CLI


def test_cli_gallery_prints_items(env, workdir):
    from typer.testing import CliRunner

    from factory.cli import app as cli_app

    _publish(workdir, "cli-g1")
    res = CliRunner().invoke(cli_app, ["gallery"])
    assert res.exit_code == 0, res.output
    assert "cli-g1" in res.output
    assert LIVE in res.output


def test_cli_gallery_empty(env, workdir):
    from typer.testing import CliRunner

    from factory.cli import app as cli_app

    res = CliRunner().invoke(cli_app, ["gallery"])
    assert res.exit_code == 0, res.output
    assert "В галерее пусто" in res.output


def test_cli_gallery_json(env, workdir):
    from typer.testing import CliRunner

    from factory.cli import app as cli_app

    _publish(workdir, "cli-g2")
    res = CliRunner().invoke(cli_app, ["gallery", "--json"])
    assert res.exit_code == 0, res.output
    data = json.loads(res.output)
    assert data["count"] == 1
    assert data["items"][0]["project_id"] == "cli-g2"
    assert data["templates"] == ["kofeynaya-podpiska-coffee-club"]


def test_cli_templates_prints(env, workdir):
    from typer.testing import CliRunner

    from factory.cli import app as cli_app

    _publish(workdir, "cli-g3")
    res = CliRunner().invoke(cli_app, ["templates"])
    assert res.exit_code == 0, res.output
    assert "/t/kofeynaya-podpiska-coffee-club" in res.output


def test_cli_templates_empty(env, workdir):
    from typer.testing import CliRunner

    from factory.cli import app as cli_app

    res = CliRunner().invoke(cli_app, ["templates"])
    assert res.exit_code == 0, res.output
    assert "Шаблонов нет" in res.output


def test_cli_templates_json(env, workdir):
    from typer.testing import CliRunner

    from factory.cli import app as cli_app

    _publish(workdir, "cli-g4")
    res = CliRunner().invoke(cli_app, ["templates", "--json"])
    assert res.exit_code == 0, res.output
    data = json.loads(res.output)
    assert data["count"] == 1
    assert data["templates"][0]["slug"] == "kofeynaya-podpiska-coffee-club"
    assert data["templates"][0]["moats"]
