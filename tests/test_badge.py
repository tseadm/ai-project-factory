"""L61: бейдж «Сделано в AI Factory» в футере продукта — каждый релиз реклама.

Петля A работала только на витрине фабрики: продукт уезжал к людям без подписи и
без обратной ссылки. Здесь проверяется подпись в странице продукта: адрес
фабрики не выдумывается, UTM-метки видно в ссылке, текст экранируется, вставка
идемпотентна, а выключенный владельцем бейдж снимается при следующем деплое.
"""

from __future__ import annotations

import html
from pathlib import Path
from urllib.parse import parse_qs, urlparse

import pytest

from factory.services import branding

FACTORY = "https://factory.example.com"
PAGE = "<!doctype html>\n<html><body>\n<h1>Кофейная подписка</h1>\n</body></html>\n"


def _hrefs(page: str) -> list[str]:
    """Ссылки из HTML — как их увидит браузер (с `&`, а не `&`)."""
    out: list[str] = []
    for chunk in page.split('href="')[1:]:
        out.append(html.unescape(chunk.split('"', 1)[0]))
    return out


def _badge_page(project_id: str = "proj-1", factory_url: str = FACTORY) -> str:
    return branding.insert(PAGE, branding.badge_html(project_id, factory_url))


# ------------------------------------------------------------------ разметка


def test_badge_without_factory_url_is_text_only():
    block = branding.badge_html("proj-1", "")
    assert branding.BADGE in block
    assert "href=" not in block
    assert "utm_" not in block
    assert branding.MARKER_START in block and branding.MARKER_END in block


def test_badge_links_back_to_factory_with_utm():
    block = branding.badge_html("proj-1", FACTORY)
    links = _hrefs(block)
    assert len(links) == 2, "подпись и «Хочу такой же»"
    badge_link = urlparse(links[0])
    assert badge_link.netloc == "factory.example.com"
    qs = parse_qs(badge_link.query)
    assert qs["utm_source"] == ["proj-1"]
    assert qs["utm_medium"] == ["footer"]
    assert qs["utm_campaign"] == ["ai-factory"]
    assert qs["utm_content"] == ["badge"]


def test_remix_link_leads_to_the_form_and_keeps_utm():
    links = _hrefs(branding.badge_html("proj-1", FACTORY))
    remix = urlparse(links[1])
    qs = parse_qs(remix.query)
    assert qs["remix"] == ["proj-1"], "ссылка ведёт в форму ремейка (L60)"
    assert qs["utm_content"] == ["remix"]
    assert qs["utm_source"] == ["proj-1"]
    assert qs["utm_medium"] == ["footer"]


def test_factory_url_is_not_invented():
    assert branding.base_url("") == ""
    assert branding.base_url("   ") == ""
    assert branding.base_url("javascript:alert(1)") == ""
    assert branding.base_url("ftp://files.example") == ""
    assert branding.base_url("https://factory.example.com/") == FACTORY
    assert branding.backlink("", "proj-1") == ""
    assert branding.remix_link("javascript:x", "proj-1") == ""


def test_backlink_types_differ_by_content():
    badge = branding.backlink(FACTORY, "proj-1", content="badge")
    remix = branding.remix_link(FACTORY, "proj-1")
    assert parse_qs(urlparse(badge).query)["utm_content"] == ["badge"]
    assert parse_qs(urlparse(remix).query)["utm_content"] == ["remix"]


def test_badge_escapes_text():
    block = branding.badge_html('"><script>alert(1)</script>', FACTORY)
    assert "<script>alert(1)" not in block
    assert "<script>" in block or "%3Cscript%3E" in block


# ------------------------------------------------------------------ вставка


def test_insert_puts_the_block_before_body_end():
    page = _badge_page()
    assert page.count(branding.BADGE) == 1
    assert page.index(branding.BADGE) < page.index("</body>")
    assert page.index("<h1>Кофейная подписка</h1>") < page.index(branding.BADGE)


def test_insert_appends_when_there_is_no_body():
    page = branding.insert("<h1>Лендинг</h1>", branding.badge_html("proj-1", FACTORY))
    assert branding.BADGE in page
    assert page.startswith("<h1>Лендинг</h1>")


def test_insert_is_idempotent():
    once = _badge_page()
    twice = branding.insert(once, branding.badge_html("proj-1", FACTORY))
    assert twice == once
    assert twice.count(branding.MARKER_START) == 1


def test_strip_returns_the_original_page():
    assert branding.strip(_badge_page()) == PAGE


def test_strip_ignores_page_without_badge():
    assert branding.strip(PAGE) == PAGE
    broken = PAGE.replace("</body>", f"{branding.MARKER_START}</body>")
    assert branding.strip(broken) == broken, "маркер без пары не режем"


# ------------------------------------------------------------------ сервис


def test_apply_writes_badge_into_the_page(tmp_path):
    (tmp_path / "index.html").write_text(PAGE, encoding="utf-8")
    res = branding.apply(tmp_path, "proj-1", factory_url=FACTORY)
    assert res.applied is True
    assert res.page == "index.html"
    assert res.linked is True
    assert res.reason == ""
    page = (tmp_path / "index.html").read_text(encoding="utf-8")
    assert branding.BADGE in page
    assert "utm_campaign=ai-factory" in page


def test_apply_keeps_the_sign_but_marks_missing_factory_url(tmp_path):
    (tmp_path / "index.html").write_text(PAGE, encoding="utf-8")
    res = branding.apply(tmp_path, "proj-1", factory_url="")
    assert res.applied is True
    assert res.linked is False
    assert res.reason == "no_factory_url"
    page = (tmp_path / "index.html").read_text(encoding="utf-8")
    assert branding.BADGE in page
    assert "utm_source" not in page
    assert "FACTORY_PUBLIC_URL" in res.as_line()


def test_owner_can_disable_and_old_badge_is_removed(tmp_path):
    page_path = tmp_path / "index.html"
    page_path.write_text(PAGE, encoding="utf-8")
    branding.apply(tmp_path, "proj-1", factory_url=FACTORY)
    assert branding.BADGE in page_path.read_text(encoding="utf-8")
    res = branding.apply(tmp_path, "proj-1", enabled=False, factory_url=FACTORY)
    assert res.applied is False
    assert res.reason == "disabled"
    assert page_path.read_text(encoding="utf-8") == PAGE
    assert "выключен владельцем" in res.as_line()


def test_apply_is_idempotent_on_disk(tmp_path):
    page_path = tmp_path / "index.html"
    page_path.write_text(PAGE, encoding="utf-8")
    branding.apply(tmp_path, "proj-1", factory_url=FACTORY)
    first = page_path.read_text(encoding="utf-8")
    branding.apply(tmp_path, "proj-1", factory_url=FACTORY)
    assert page_path.read_text(encoding="utf-8") == first
    assert first.count(branding.MARKER_START) == 1


def test_apply_follows_the_published_page(tmp_path):
    """Точка входа не в корне (`static/index.html`) — бейдж ставится туда."""
    (tmp_path / "static").mkdir()
    (tmp_path / "static" / "index.html").write_text(PAGE, encoding="utf-8")
    res = branding.apply(tmp_path, "proj-1", factory_url=FACTORY)
    assert res.page == "static/index.html"
    assert branding.BADGE in (tmp_path / "static" / "index.html").read_text(encoding="utf-8")


def test_apply_without_page_says_so(tmp_path):
    res = branding.apply(tmp_path, "proj-1", factory_url=FACTORY)
    assert res.applied is False
    assert res.reason == "no_page"
    assert "нет HTML-страницы" in res.as_line()


@pytest.mark.parametrize("bad", ["../etc", "a/b", "", "проект"])
def test_apply_rejects_bad_project_id(tmp_path, bad):
    page_path = tmp_path / "index.html"
    page_path.write_text(PAGE, encoding="utf-8")
    res = branding.apply(tmp_path, bad, factory_url=FACTORY)
    assert res.applied is False
    assert res.reason == "bad_id"
    assert page_path.read_text(encoding="utf-8") == PAGE


def test_result_dict_carries_facts(tmp_path):
    (tmp_path / "index.html").write_text(PAGE, encoding="utf-8")
    data = branding.apply(tmp_path, "proj-1", factory_url=FACTORY).as_dict()
    assert data == {"applied": True, "page": "index.html", "linked": True, "reason": ""}


# ------------------------------------------------------------------ настройки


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


def test_settings_have_badge_flag_and_public_url(env, monkeypatch):
    from factory.config import clear_settings_cache, get_settings

    monkeypatch.setenv("FACTORY_PUBLIC_URL", "https://factory.example.com/")
    clear_settings_cache()
    s = get_settings()
    assert s.product_badge is True, "по умолчанию подпись включена"
    assert s.factory_url == FACTORY

    monkeypatch.setenv("FACTORY_PRODUCT_BADGE", "false")
    clear_settings_cache()
    assert get_settings().product_badge is False


def test_factory_url_falls_back_to_unsubscribe_base(env, monkeypatch):
    from factory.config import clear_settings_cache, get_settings

    monkeypatch.delenv("FACTORY_PUBLIC_URL", raising=False)
    monkeypatch.setenv("FACTORY_UNSUBSCRIBE_BASE_URL", "https://factory.example.com/")
    clear_settings_cache()
    assert get_settings().factory_url == FACTORY


def test_factory_url_is_empty_by_default(env):
    from factory.config import get_settings

    assert get_settings().factory_url == ""


# ------------------------------------------------------------------ деплоер


def _project(root: Path, pid: str = "proj-1", page: str = PAGE) -> Path:
    proj = root / pid
    proj.mkdir(parents=True, exist_ok=True)
    (proj / "index.html").write_text(page, encoding="utf-8")
    return proj


def test_deploy_puts_badge_and_reports_it(tmp_path):
    from factory.services.deployer import Deployer

    root = tmp_path / "projects"
    proj = _project(root)
    d = Deployer(
        workdir_root=root, deploy_dir=tmp_path / "deploy", public_url=FACTORY,
    )
    res = d.deploy("proj-1")
    assert res.badge == {"applied": True, "page": "index.html", "linked": True, "reason": ""}
    assert res.as_dict()["badge"]["applied"] is True
    page = (proj / "index.html").read_text(encoding="utf-8")
    assert branding.BADGE in page
    assert "utm_content=badge" in page
    assert "utm_content=remix" in page


def test_deploy_without_public_url_has_no_links(tmp_path):
    from factory.services.deployer import Deployer

    root = tmp_path / "projects"
    proj = _project(root)
    d = Deployer(workdir_root=root, deploy_dir=tmp_path / "deploy")
    res = d.deploy("proj-1")
    assert res.badge["applied"] is True
    assert res.badge["linked"] is False
    assert res.badge["reason"] == "no_factory_url"
    assert "href=" not in (proj / "index.html").read_text(encoding="utf-8")


def test_deploy_with_badge_disabled_removes_previous_signature(tmp_path):
    from factory.services.deployer import Deployer

    root = tmp_path / "projects"
    proj = _project(root)
    Deployer(workdir_root=root, deploy_dir=tmp_path / "deploy", public_url=FACTORY).deploy("proj-1")
    assert branding.BADGE in (proj / "index.html").read_text(encoding="utf-8")

    d = Deployer(
        workdir_root=root, deploy_dir=tmp_path / "deploy",
        public_url=FACTORY, product_badge=False,
    )
    res = d.deploy("proj-1")
    assert res.badge["applied"] is False
    assert res.badge["reason"] == "disabled"
    assert (proj / "index.html").read_text(encoding="utf-8") == PAGE


def test_deploy_twice_keeps_one_badge(tmp_path):
    from factory.services.deployer import Deployer

    root = tmp_path / "projects"
    proj = _project(root)
    d = Deployer(workdir_root=root, deploy_dir=tmp_path / "deploy", public_url=FACTORY)
    d.deploy("proj-1")
    d.deploy("proj-1")
    page = (proj / "index.html").read_text(encoding="utf-8")
    assert page.count(branding.MARKER_START) == 1
    assert page.count(branding.BADGE) == 1


def test_deploy_of_missing_project_has_empty_badge(tmp_path):
    from factory.services.deployer import Deployer

    d = Deployer(workdir_root=tmp_path / "projects", deploy_dir=tmp_path / "deploy")
    res = d.deploy("no-such-project")
    assert res.ok is False
    assert res.badge == {}


# ------------------------------------------------------------------ граф и CLI


def test_graph_deployer_gets_badge_settings(env, monkeypatch):
    from factory.config import clear_settings_cache
    from factory.graph.builder import create_factory_graph

    monkeypatch.setenv("FACTORY_PUBLIC_URL", FACTORY)
    monkeypatch.setenv("FACTORY_PRODUCT_BADGE", "false")
    clear_settings_cache()
    g = create_factory_graph()
    try:
        assert g.deployer.public_url == FACTORY
        assert g.deployer.product_badge is False
    finally:
        g.close()


def test_ops_node_deploys_with_badge(env, monkeypatch):
    from factory.graph.builder import create_factory_graph
    from factory.graph.nodes import ops_node

    monkeypatch.setenv("FACTORY_PUBLIC_URL", FACTORY)
    from factory.config import clear_settings_cache

    clear_settings_cache()
    g = create_factory_graph()
    try:
        proj = Path(g.deps.workdir_root) / "ops-1"
        proj.mkdir(parents=True, exist_ok=True)
        (proj / "index.html").write_text(PAGE, encoding="utf-8")
        out = ops_node({"project_id": "ops-1", "verification_passed": True}, g.deps)
        assert out["deploy_result"]["badge"]["applied"] is True
        page = (proj / "index.html").read_text(encoding="utf-8")
        assert branding.BADGE in page
        assert "utm_campaign=ai-factory" in page
        assert page.count(branding.MARKER_START) == 1, "push и деплой не дублируют бейдж"
    finally:
        g.close()


def test_ops_node_respects_owner_opt_out(env, monkeypatch):
    from factory.config import clear_settings_cache
    from factory.graph.builder import create_factory_graph
    from factory.graph.nodes import ops_node

    monkeypatch.setenv("FACTORY_PUBLIC_URL", FACTORY)
    monkeypatch.setenv("FACTORY_PRODUCT_BADGE", "false")
    clear_settings_cache()
    g = create_factory_graph()
    try:
        proj = Path(g.deps.workdir_root) / "ops-2"
        proj.mkdir(parents=True, exist_ok=True)
        (proj / "index.html").write_text(PAGE, encoding="utf-8")
        out = ops_node({"project_id": "ops-2", "verification_passed": True}, g.deps)
        assert out["deploy_result"]["badge"]["reason"] == "disabled"
        assert (proj / "index.html").read_text(encoding="utf-8") == PAGE
    finally:
        g.close()


def test_cli_deploy_prints_badge_line(env, monkeypatch):
    from typer.testing import CliRunner

    from factory.cli import app as cli_app
    from factory.config import clear_settings_cache

    monkeypatch.setenv("FACTORY_PUBLIC_URL", FACTORY)
    monkeypatch.setenv("FACTORY_DEPLOY_DIR", str(env / "deploy"))
    clear_settings_cache()
    project_root = env / "projects"
    _project(project_root, "cli-1")
    res = CliRunner().invoke(cli_app, ["deploy", "cli-1"])
    assert res.exit_code == 0, res.output
    assert "Бейдж" in res.output
    assert "index.html" in res.output
    assert branding.BADGE in (project_root / "cli-1" / "index.html").read_text(encoding="utf-8")
