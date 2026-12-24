"""L59: витрина релиза — публичная страница продукта.

Единица виральности у Lovable/Base44/Bolt.new — сам продукт пользователя, а не
пост о нём. Здесь проверяется, что фабрика умеет показать релиз: карточка
собирается детерминированно из `release.json`/`showcase.json`, наружу уходит
только то, что уже в свете, а HTML экранирует текст из LLM.
"""

from __future__ import annotations

import html
import json
from pathlib import Path

import pytest

from factory.services import release, showcase


@pytest.fixture()
def workdir(tmp_path):
    return tmp_path / "projects"


# ------------------------------------------------------------------ карточка


def test_card_takes_title_and_url_from_facts():
    card = showcase.build(
        "proj-1",
        release={
            "released": True,
            "live_url": "https://coffee.example",
            "channels": ["telegram"],
            "checked_at": "2025-01-02T03:04:05+00:00",
        },
        idea={"title": "Кофейная подписка", "description": "Три тарифа и форма заявки."},
        idea_source="owner",
    )
    assert card.title == "Кофейная подписка"
    assert card.description == "Три тарифа и форма заявки."
    assert card.live_url == "https://coffee.example"
    assert card.channels == ("telegram",)
    assert card.released is True
    assert showcase.is_public(card) is True


def test_card_without_idea_gets_readable_title():
    card = showcase.build("proj-2", release={"released": False, "reason": "нет токена"})
    assert card.title == "Проект proj-2"
    assert card.description == ""
    assert showcase.is_public(card) is False


def test_long_text_is_cut_to_one_line():
    card = showcase.build(
        "proj-3",
        release={"released": True, "live_url": "https://x.dev"},
        idea={"title": "Заголовок\n\nв две строки", "description": "а" * 500},
    )
    assert "\n" not in card.title
    assert len(card.description) <= showcase.DESCRIPTION_LIMIT
    assert card.description.endswith("…")


@pytest.mark.parametrize(
    "raw",
    ["javascript:alert(1)", "data:text/html,<script>", "ftp://x", "", "   "],
)
def test_unsafe_links_are_dropped(raw):
    assert showcase.safe_url(raw) == ""


def test_http_links_are_kept():
    assert showcase.safe_url("https://a.b/c?d=1") == "https://a.b/c?d=1"
    assert showcase.safe_url(" http://a.b ") == "http://a.b"


@pytest.mark.parametrize("pid", ["../../etc/passwd", "a/b", "", "..", "проект"])
def test_bad_project_ids_are_rejected(pid):
    assert showcase.valid_project_id(pid) is False


@pytest.mark.parametrize("pid", ["real-11", "l58-own2", "proj_1", "A.b-c"])
def test_good_project_ids_are_accepted(pid):
    assert showcase.valid_project_id(pid) is True


# ------------------------------------------------------------------ HTML


def test_render_shows_live_link_and_badge():
    card = showcase.build(
        "proj-4",
        release={"released": True, "live_url": "https://coffee.example", "channels": ["telegram"]},
        idea={"title": "Кофейная подписка", "description": "Форма заявки."},
        idea_source="owner",
    )
    page = showcase.render(card)
    assert showcase.BADGE in page
    assert 'href="https://coffee.example"' in page
    assert 'rel="noopener"' in page
    assert "Кофейная подписка" in page
    assert 'property="og:title"' in page
    assert "/?remix=proj-4" in page
    assert "идея владельца" in page


def test_render_escapes_llm_text():
    card = showcase.build(
        "proj-5",
        release={"released": True, "live_url": "https://x.dev"},
        idea={"title": "<script>alert(1)</script>", "description": 'a "b" <b>c</b>'},
    )
    page = showcase.render(card)
    assert "<script>alert(1)" not in page
    assert html.escape("<script>alert(1)</script>") in page
    assert html.escape('a "b" <b>c</b>') in page


def test_render_does_not_link_unreleased_project():
    card = showcase.build(
        "proj-6",
        release={"released": False, "live_url": "https://x.dev", "reason": "гейт не решён"},
        idea={"title": "Секретный продукт"},
    )
    page = showcase.render(card)
    assert 'href="https://x.dev"' not in page
    assert "ещё не в свете" in page
    assert "canonical" not in page


def test_render_publication_without_url_names_channel():
    card = showcase.build(
        "proj-7",
        release={"released": True, "channels": ["telegram", "email"]},
        idea={"title": "Продукт"},
    )
    page = showcase.render(card)
    assert "Telegram, письма" in page
    assert 'class="cta"' not in page


def test_render_missing_page_is_noindex():
    page = showcase.render_missing()
    assert 'name="robots" content="noindex"' in page
    assert "Релиз не найден" in page


# ------------------------------------------------------------------ диск


def test_card_roundtrip_on_disk(tmp_path):
    card = showcase.build(
        "proj-8",
        release={"released": True, "live_url": "https://x.dev", "channels": ["telegram"]},
        idea={"title": "Продукт", "description": "Описание"},
        idea_source="owner",
    )
    showcase.write_card(tmp_path, card)
    back = showcase.read_card(tmp_path)
    assert back is not None
    assert back.title == "Продукт"
    assert back.live_url == "https://x.dev"
    assert back.idea_source == "owner"


def test_card_is_rebuilt_from_release_json(tmp_path):
    """Старый поток (до L59): есть только `release.json` — витрина всё равно есть."""
    release.write_release(tmp_path, {"released": True, "live_url": "https://old.dev"})
    card = showcase.read_card(tmp_path)
    assert card is not None
    assert card.live_url == "https://old.dev"
    assert card.title == f"Проект {tmp_path.name}"


def test_no_facts_means_no_card(tmp_path):
    assert showcase.read_card(tmp_path) is None


def test_card_takes_name_from_pitch_when_present(tmp_path):
    """Старый поток: `release.json` + `pitch.json` — витрина с настоящим названием."""
    release.write_release(tmp_path, {"released": True, "live_url": "https://old.dev"})
    (tmp_path / "pitch.json").write_text(
        json.dumps(
            {"product_name": "Планировщик тренировок", "one_liner": "План под усталость"},
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    card = showcase.read_card(tmp_path)
    assert card is not None
    assert card.title == "Планировщик тренировок"
    assert card.description == "План под усталость"


def test_broken_showcase_file_falls_back_to_release(tmp_path):
    release.write_release(tmp_path, {"released": False, "reason": "нет токена"})
    (tmp_path / showcase.SHOWCASE_FILE).write_text("{не json", encoding="utf-8")
    card = showcase.read_card(tmp_path)
    assert card is not None
    assert card.released is False


# ------------------------------------------------------------------ узел


class _Gates:
    def load(self, gate_id: str):
        return None


class _Deps:
    def __init__(self, tmp_path: Path):
        self.gates = _Gates()
        self.workdir_root = str(tmp_path / "projects")


def test_release_node_writes_showcase_card(tmp_path):
    from factory.graph.nodes import release_node

    deps = _Deps(tmp_path)
    out = release_node(
        {
            "project_id": "rn-show",
            "idea_source": "owner",
            "ideas": [{"title": "Кофейная подписка", "description": "Три тарифа."}],
            "deploy_result": {"ok": True, "dry_run": False, "url": "https://coffee.example"},
        },
        deps,
    )
    assert out["phase"] == "release"
    pdir = release.project_dir(deps.workdir_root, "rn-show")
    card = showcase.read_card(pdir)
    assert card is not None
    assert card.title == "Кофейная подписка"
    assert card.live_url == "https://coffee.example"
    assert card.idea_source == "owner"
    assert showcase.is_public(card) is True


def test_release_node_writes_unreleased_card_too(tmp_path):
    from factory.graph.nodes import release_node

    deps = _Deps(tmp_path)
    release_node(
        {"project_id": "rn-dark", "deploy_result": {"ok": True, "dry_run": True, "url": ""}},
        deps,
    )
    card = showcase.read_card(release.project_dir(deps.workdir_root, "rn-dark"))
    assert card is not None
    assert card.released is False
    assert showcase.is_public(card) is False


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


def _publish(workdir: Path, project_id: str, released: bool = True) -> None:
    card = showcase.build(
        project_id,
        release={
            "released": released,
            "live_url": "https://coffee.example" if released else "",
            "reason": "" if released else "гейт не решён",
        },
        idea={"title": "Кофейная подписка"},
    )
    showcase.write_card(workdir / project_id[:32], card)


def test_web_showcase_serves_released_project(client, workdir):
    _publish(workdir, "web-1")
    resp = client.get("/p/web-1")
    assert resp.status_code == 200
    assert "Кофейная подписка" in resp.text
    assert 'href="https://coffee.example"' in resp.text
    assert "text/html" in resp.headers["content-type"]


def test_web_showcase_hides_unreleased(client, workdir):
    _publish(workdir, "web-2", released=False)
    resp = client.get("/p/web-2")
    assert resp.status_code == 404
    assert "Релиз не найден" in resp.text
    assert "Кофейная подписка" not in resp.text


def test_web_showcase_unknown_project_is_404(client):
    assert client.get("/p/нет-такого").status_code == 404
    assert client.get("/p/nope").status_code == 404


def test_web_showcase_needs_no_api_key(client, workdir, monkeypatch):
    """Витрина публичная: даже с включёнными ключами она открывается без Bearer."""
    monkeypatch.setenv("FACTORY_REQUIRE_API_KEY", "true")
    from factory.config import clear_settings_cache

    clear_settings_cache()
    _publish(workdir, "web-3")
    assert client.get("/p/web-3").status_code == 200
