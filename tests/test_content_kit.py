"""L62: контент-кит релиза и короткая ссылка `/r/<id>` со счётчиком переходов.

Петля B («каждый релиз — рекламный носитель») до L62 была неизмерима: тексты
для площадок владелец писал руками, а сколько людей пришло с конкретного
релиза — не знал никто. Здесь проверяется третий шаг петли: тред для X и
описание для TikTok собираются из фактов на диске, короткая ссылка
`<фабрика>/r/<id>?c=<канал>` считает переход и уводит на продукт, а сам счётчик
переживает битые файлы и не пускает наружу непубличный релиз.
"""

from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from factory.services import clicks, content_kit, showcase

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


def _card(project_id: str = "kit-1", *, released: bool = True,
          live_url: str = LIVE, channels: tuple[str, ...] = ()) -> showcase.Card:
    return showcase.build(
        project_id,
        release={
            "released": released,
            "live_url": live_url if released else "",
            "channels": list(channels),
            "reason": "" if released else "гейт не решён",
        },
        idea={
            "title": "Кофейная подписка Coffee Club",
            "description": "Три тарифа и форма заявки за минуту.",
        },
        idea_source="owner",
    )


def _publish(workdir: Path, project_id: str = "kit-1", **kwargs) -> None:
    showcase.write_card(workdir / project_id[:32], _card(project_id, **kwargs))


# ------------------------------------------------------------------ хэштеги


def test_hashtags_take_title_words_and_factory_signature():
    tags = content_kit.hashtags("Кофейная подписка Coffee Club", "три тарифа")
    assert "#coffee" in tags
    assert "#club" in tags
    assert "#aifactory" in tags
    assert "#buildinpublic" in tags


def test_hashtags_are_unique_and_limited():
    tags = content_kit.hashtags("alpha beta gamma delta epsilon zeta eta", limit=4)
    assert len(tags) == 4
    assert len(set(tags)) == 4


def test_hashtags_skip_stop_words():
    tags = content_kit.hashtags("the app for your pro project")
    assert "#the" not in tags
    assert "#project" in tags


def test_hashtags_without_latin_words_keep_signature():
    tags = content_kit.hashtags("Кофейная подписка")
    assert tags == ("#aifactory", "#buildinpublic")


# ------------------------------------------------------------------ тред для X


def test_thread_starts_with_hook_and_ends_with_call_to_action():
    tweets = content_kit.thread(
        "Кофейная подписка", "Три тарифа.", short_link=f"{FACTORY}/r/kit-1",
    )
    assert len(tweets) >= 3
    assert tweets[0].startswith("Кофейная подписка")
    assert "AI Factory" in tweets[1]
    assert f"{FACTORY}/r/kit-1" in tweets[2]


def test_thread_tweets_fit_the_twitter_limit():
    tweets = content_kit.thread("Название " * 40, "Описание " * 200, url=LIVE)
    assert tweets
    for tweet in tweets:
        assert len(tweet) <= content_kit.MAX_TWEET_CHARS


def test_thread_without_links_has_no_urls():
    tweets = content_kit.thread("Кофейная подписка", "Три тарифа.")
    assert tweets
    assert all("http" not in tweet for tweet in tweets)


def test_thread_drops_unsafe_link():
    tweets = content_kit.thread("Кофейная подписка", "Три тарифа.",
                                url="javascript:alert(1)")
    assert all("javascript" not in tweet for tweet in tweets)


def test_thread_is_empty_without_text():
    assert content_kit.thread("", "") == ()


def test_thread_mentions_published_video():
    tweets = content_kit.thread(
        "Кофейная подписка", "Три тарифа.", promo_post="https://tiktok.com/@me/video/1",
    )
    assert any("tiktok.com/@me/video/1" in tweet for tweet in tweets)


def test_thread_puts_hashtags_into_last_tweet():
    tweets = content_kit.thread(
        "Кофейная подписка", "Три тарифа.", tags=("#aifactory", "#buildinpublic"),
    )
    assert "#aifactory" in tweets[-1]


# ------------------------------------------------------------------ TikTok


def test_tiktok_caption_collects_text_link_and_tags():
    caption = content_kit.tiktok_caption(
        "Кофейная подписка", "Три тарифа.", short_link=f"{FACTORY}/r/kit-1?c=tiktok",
        tags=("#aifactory",),
    )
    assert caption.startswith("Кофейная подписка")
    assert "Три тарифа." in caption
    assert f"{FACTORY}/r/kit-1?c=tiktok" in caption
    assert "#aifactory" in caption
    assert "AI Factory" in caption


def test_tiktok_caption_is_limited():
    caption = content_kit.tiktok_caption("Название", "Описание " * 1000, url=LIVE)
    assert len(caption) <= content_kit.MAX_TIKTOK_CHARS
    assert "…" in caption  # длинное описание срезано, а не раздувает подпись
    assert LIVE in caption


def test_tiktok_caption_is_empty_without_text():
    assert content_kit.tiktok_caption("", "") == ""


# ------------------------------------------------------------------ короткая ссылка


def test_short_link_leads_to_the_redirect():
    assert content_kit.short_link("kit-1", FACTORY) == f"{FACTORY}/r/kit-1"


def test_short_link_is_not_invented_without_factory_url():
    assert content_kit.short_link("kit-1", "") == ""


def test_short_link_rejects_bad_project_id():
    assert content_kit.short_link("../../etc", FACTORY) == ""
    assert content_kit.short_link("", FACTORY) == ""


def test_channel_link_adds_the_channel_marker():
    link = content_kit.channel_link("kit-1", FACTORY, "tiktok")
    assert link == f"{FACTORY}/r/kit-1?c=tiktok"


def test_channel_link_cleans_the_marker():
    assert content_kit.channel_link("kit-1", FACTORY, " X! ") == f"{FACTORY}/r/kit-1?c=x"
    assert content_kit.channel_link("kit-1", FACTORY, "!!!") == f"{FACTORY}/r/kit-1"


def test_channel_link_without_factory_url_is_empty():
    assert content_kit.channel_link("kit-1", "", "x") == ""


# ------------------------------------------------------------------ ролик aicon


def test_promo_post_prefers_tiktok():
    promo = {"platforms": {"instagram": {"url": "https://inst.example/1"},
                           "tiktok": {"url": "https://tiktok.com/@me/video/1"}}}
    assert content_kit.promo_post_of(promo) == "https://tiktok.com/@me/video/1"


def test_promo_post_without_platforms_is_empty():
    assert content_kit.promo_post_of({}) == ""
    assert content_kit.promo_post_of(None) == ""
    assert content_kit.promo_post_of({"platforms": {"tiktok": {}}}) == ""


def test_promo_post_skips_unsafe_url():
    promo = {"platforms": {"tiktok": {"url": "javascript:alert(1)"},
                           "linkedin": {"url": "https://linkedin.com/post/1"}}}
    assert content_kit.promo_post_of(promo) == "https://linkedin.com/post/1"


# ------------------------------------------------------------------ сборка кита


def test_build_takes_facts_from_the_showcase(workdir):
    _publish(workdir, "kit-build")
    kit = content_kit.build(workdir / "kit-build", "kit-build", factory_url=FACTORY)
    assert kit is not None
    assert kit.title == "Кофейная подписка Coffee Club"
    assert kit.url == LIVE
    assert kit.public is True
    assert kit.short_link == f"{FACTORY}/r/kit-build"
    assert f"{FACTORY}/r/kit-build" in kit.thread[-1]
    assert kit.tiktok and kit.hashtags


def test_build_marks_the_channel(workdir):
    _publish(workdir, "kit-chan")
    kit = content_kit.build(workdir / "kit-chan", "kit-chan", factory_url=FACTORY,
                            channel="x")
    assert kit is not None
    assert kit.short_link == f"{FACTORY}/r/kit-chan?c=x"


def test_build_unreleased_has_no_links_in_texts(workdir):
    _publish(workdir, "kit-dark", released=False)
    kit = content_kit.build(workdir / "kit-dark", "kit-dark", factory_url=FACTORY)
    assert kit is not None
    assert kit.public is False
    assert kit.short_link == ""
    assert kit.url == ""
    assert all("http" not in tweet for tweet in kit.thread)
    assert "http" not in kit.tiktok


def test_build_without_card_is_none(workdir):
    assert content_kit.build(workdir / "nope", "nope", factory_url=FACTORY) is None


def test_build_rejects_bad_project_id(workdir):
    assert content_kit.build(workdir / "x", "../etc", factory_url=FACTORY) is None


def test_build_without_factory_url_has_no_short_link(workdir):
    _publish(workdir, "kit-nourl")
    kit = content_kit.build(workdir / "kit-nourl", "kit-nourl")
    assert kit is not None
    assert kit.short_link == ""
    assert kit.url == LIVE


def test_build_names_the_published_video(workdir):
    _publish(workdir, "kit-promo")
    promo = {"platforms": {"tiktok": {"url": "https://tiktok.com/@me/video/7"}}}
    kit = content_kit.build(workdir / "kit-promo", "kit-promo", factory_url=FACTORY,
                            promo=promo)
    assert kit is not None
    assert kit.promo_post == "https://tiktok.com/@me/video/7"
    assert any("video/7" in tweet for tweet in kit.thread)


def test_build_reads_the_card_from_release_json(tmp_path):
    pdir = tmp_path / "old"
    pdir.mkdir(parents=True)
    (pdir / "release.json").write_text(
        json.dumps({"released": True, "live_url": LIVE, "channels": ["telegram"]}),
        encoding="utf-8",
    )
    (pdir / "pitch.json").write_text(
        json.dumps({"product_name": "Старый релиз", "one_liner": "Одна строка."}),
        encoding="utf-8",
    )
    kit = content_kit.build(pdir, "old", factory_url=FACTORY)
    assert kit is not None
    assert kit.title == "Старый релиз"
    assert kit.short_link == f"{FACTORY}/r/old"


# ------------------------------------------------------------------ кит на диске


def test_write_and_read_kit_roundtrip(workdir):
    _publish(workdir, "kit-disk")
    pdir = workdir / "kit-disk"
    kit = content_kit.build(pdir, "kit-disk", factory_url=FACTORY, channel="x")
    assert kit is not None
    path = content_kit.write_kit(pdir, kit)
    assert path.name == content_kit.KIT_FILE
    back = content_kit.read_kit(pdir)
    assert back is not None
    assert back.as_dict() == kit.as_dict()


def test_read_kit_without_file_is_none(tmp_path):
    assert content_kit.read_kit(tmp_path) is None


def test_read_kit_broken_file_is_none(tmp_path):
    (tmp_path / content_kit.KIT_FILE).write_text("{не json", encoding="utf-8")
    assert content_kit.read_kit(tmp_path) is None


def test_kit_dict_carries_all_fields(workdir):
    _publish(workdir, "kit-dict")
    kit = content_kit.build(workdir / "kit-dict", "kit-dict", factory_url=FACTORY)
    assert kit is not None
    data = kit.as_dict()
    assert data["project_id"] == "kit-dict"
    assert data["short_link"] == f"{FACTORY}/r/kit-dict"
    assert isinstance(data["thread"], list)
    assert isinstance(data["hashtags"], list)
    assert data["public"] is True


def test_kit_text_has_sections(workdir):
    _publish(workdir, "kit-text")
    kit = content_kit.build(workdir / "kit-text", "kit-text", factory_url=FACTORY)
    assert kit is not None
    text = kit.as_text()
    assert "Тред для X" in text
    assert "Описание для TikTok" in text
    assert f"{FACTORY}/r/kit-text" in text
    assert LIVE in text
    assert "Хэштеги:" in text


def test_kit_text_shows_clicks(workdir):
    _publish(workdir, "kit-clicks")
    kit = content_kit.build(workdir / "kit-clicks", "kit-clicks", factory_url=FACTORY)
    assert kit is not None
    stats = clicks.ClickStats(project_id="kit-clicks", clicks=3,
                              by_channel=(("x", 2), ("tiktok", 1)))
    text = kit.as_text(clicks=stats)
    assert "переходов 3" in text
    assert "x: 2" in text


def test_kit_text_says_when_there_is_no_link(workdir):
    _publish(workdir, "kit-nolink", released=False)
    kit = content_kit.build(workdir / "kit-nolink", "kit-nolink", factory_url=FACTORY)
    assert kit is not None
    assert "Короткая ссылка: —" in kit.as_text()


def test_kit_line_mentions_link_and_clicks(workdir):
    _publish(workdir, "kit-line")
    kit = content_kit.build(workdir / "kit-line", "kit-line", factory_url=FACTORY)
    assert kit is not None
    line = content_kit.kit_line(kit, clicks.ClickStats(project_id="kit-line"))
    assert "/r/kit-line" in line
    assert "TikTok" in line
    assert "переходов" in line


# ------------------------------------------------------------------ счётчик


def test_record_counts_a_direct_click(tmp_path):
    path = tmp_path / "clicks.json"
    stats = clicks.record("cl-1", path=path)
    assert stats.clicks == 1
    assert stats.channels() == {"direct": 1}
    assert stats.last_at


def test_record_counts_the_channel(tmp_path):
    path = tmp_path / "clicks.json"
    clicks.record("cl-2", channel="x", path=path)
    stats = clicks.record("cl-2", channel="x", path=path)
    assert stats.clicks == 2
    assert stats.channels() == {"x": 2}


def test_record_cleans_the_channel_slug(tmp_path):
    path = tmp_path / "clicks.json"
    assert clicks.record("cl-3", channel=" TikTok ", path=path).channels() == {"tiktok": 1}
    assert clicks.record("cl-4", channel="a b", path=path).channels() == {"direct": 1}


def test_record_rejects_bad_project_id(tmp_path):
    path = tmp_path / "clicks.json"
    assert clicks.record("../etc", path=path).clicks == 0
    assert clicks.record("", path=path).clicks == 0
    assert not path.exists()


def test_record_survives_a_broken_file(tmp_path):
    path = tmp_path / "clicks.json"
    path.write_text("{не json", encoding="utf-8")
    stats = clicks.record("cl-5", path=path)
    assert stats.clicks == 1
    assert json.loads(path.read_text(encoding="utf-8"))["projects"]["cl-5"]["clicks"] == 1


def test_record_survives_unwritable_path(tmp_path):
    blocker = tmp_path / "blocked"
    blocker.write_text("я файл, а не каталог", encoding="utf-8")
    stats = clicks.record("cl-6", path=blocker / "clicks.json")
    assert stats.clicks == 0


def test_read_missing_file_is_zero(tmp_path):
    stats = clicks.read("cl-7", tmp_path / "clicks.json")
    assert stats.clicks == 0
    assert stats.by_channel == ()
    assert "нет" in stats.as_line()


def test_total_sums_all_projects(tmp_path):
    path = tmp_path / "clicks.json"
    clicks.record("cl-8", path=path)
    clicks.record("cl-9", channel="x", path=path)
    clicks.record("cl-9", channel="x", path=path)
    assert clicks.total(path) == 3


def test_channels_are_capped(tmp_path, monkeypatch):
    monkeypatch.setattr(clicks, "MAX_CHANNELS", 3)
    path = tmp_path / "clicks.json"
    for name in ("a", "b", "c", "d", "e"):
        clicks.record("cl-10", channel=name, path=path)
    stats = clicks.read("cl-10", path)
    assert len(stats.by_channel) == 3
    assert stats.clicks == 5


def test_projects_are_capped(tmp_path, monkeypatch):
    monkeypatch.setattr(clicks, "MAX_PROJECTS", 2)
    path = tmp_path / "clicks.json"
    for index, pid in enumerate(("cl-a", "cl-b", "cl-c")):
        clicks.record(pid, path=path, at=f"2026-01-0{index + 1}T00:00:00+00:00")
    assert set(clicks.read_all(path)) == {"cl-b", "cl-c"}


def test_click_stats_dict_and_line(tmp_path):
    path = tmp_path / "clicks.json"
    clicks.record("cl-11", channel="x", path=path)
    stats = clicks.read("cl-11", path)
    assert stats.as_dict()["by_channel"] == {"x": 1}
    assert "переходов 1" in stats.as_line()
    assert "x: 1" in clicks.clicks_line(stats)


def test_settings_have_clicks_path(env):
    from factory.config import get_settings

    assert get_settings().clicks_path.name == "clicks.json"


def test_clicks_path_is_isolated_per_tenant(env, monkeypatch):
    from factory.config import clear_settings_cache, get_settings

    monkeypatch.setenv("FACTORY_TENANT_ID", "beta")
    clear_settings_cache()
    assert str(get_settings().clicks_path).startswith("data/tenants/beta")
    clear_settings_cache()


# ------------------------------------------------------------------ веб: редирект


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


def _clicks_file() -> Path:
    return Path("data") / "clicks.json"


def test_redirect_leads_to_the_product_and_counts(client, workdir):
    _publish(workdir, "rd-1")
    resp = client.get("/r/rd-1", follow_redirects=False)
    assert resp.status_code == 302
    assert resp.headers["location"] == LIVE
    assert clicks.read("rd-1", _clicks_file()).clicks == 1


def test_redirect_counts_the_channel(client, workdir):
    _publish(workdir, "rd-2")
    client.get("/r/rd-2?c=x", follow_redirects=False)
    stats = clicks.read("rd-2", _clicks_file())
    assert stats.channels() == {"x": 1}


def test_redirect_falls_back_to_the_showcase_page(client, workdir):
    _publish(workdir, "rd-3", live_url="", channels=("telegram",))
    resp = client.get("/r/rd-3", follow_redirects=False)
    assert resp.status_code == 302
    assert resp.headers["location"] == "/p/rd-3"


def test_redirect_hides_unreleased_and_counts_nothing(client, workdir):
    _publish(workdir, "rd-4", released=False)
    resp = client.get("/r/rd-4", follow_redirects=False)
    assert resp.status_code == 404
    assert "noindex" in resp.text
    assert clicks.read("rd-4", _clicks_file()).clicks == 0


def test_redirect_unknown_project_is_404(client):
    assert client.get("/r/nope", follow_redirects=False).status_code == 404
    assert client.get("/r/..%2Fetc", follow_redirects=False).status_code == 404


def test_redirect_needs_no_api_key(client, workdir, monkeypatch):
    from factory.config import clear_settings_cache

    monkeypatch.setenv("FACTORY_REQUIRE_API_KEY", "true")
    clear_settings_cache()
    _publish(workdir, "rd-5")
    resp = client.get("/r/rd-5", follow_redirects=False)
    assert resp.status_code == 302


# ------------------------------------------------------------------ узел release


class _Gates:
    def load(self, gate_id: str):
        return None


def _deps(tmp_path: Path, factory_url: str = "") -> SimpleNamespace:
    deps = SimpleNamespace(gates=_Gates(), workdir_root=str(tmp_path / "projects"))
    if factory_url:
        deps.llm = SimpleNamespace(settings=SimpleNamespace(factory_url=factory_url))
    return deps


def test_release_node_writes_content_kit(tmp_path):
    from factory.graph.nodes import release_node

    deps = _deps(tmp_path)
    out = release_node(
        {
            "project_id": "kit-node",
            "idea_source": "owner",
            "ideas": [{"title": "Кофейная подписка", "description": "Три тарифа."}],
            "deploy_result": {"ok": True, "dry_run": False, "url": LIVE},
        },
        deps,
    )
    assert out["phase"] == "release"
    kit = content_kit.read_kit(Path(deps.workdir_root) / "kit-node")
    assert kit is not None
    assert kit.title == "Кофейная подписка"
    assert kit.url == LIVE
    assert kit.thread


def test_release_node_kit_has_short_link_when_factory_url_set(tmp_path):
    from factory.graph.nodes import release_node

    deps = _deps(tmp_path, factory_url=FACTORY)
    release_node(
        {
            "project_id": "kit-node2",
            "ideas": [{"title": "Кофейная подписка", "description": "Три тарифа."}],
            "deploy_result": {"ok": True, "dry_run": False, "url": LIVE},
        },
        deps,
    )
    kit = content_kit.read_kit(Path(deps.workdir_root) / "kit-node2")
    assert kit is not None
    assert kit.short_link == f"{FACTORY}/r/kit-node2"


def test_release_node_kit_without_release_has_no_links(tmp_path):
    from factory.graph.nodes import release_node

    deps = _deps(tmp_path, factory_url=FACTORY)
    out = release_node(
        {"project_id": "kit-node3", "deploy_result": {"ok": True, "dry_run": True}},
        deps,
    )
    assert out["phase"] == "awaiting_release"
    kit = content_kit.read_kit(Path(deps.workdir_root) / "kit-node3")
    assert kit is not None
    assert kit.public is False
    assert kit.short_link == ""


# ------------------------------------------------------------------ CLI


def test_cli_kit_prints_text(env, workdir, monkeypatch):
    from typer.testing import CliRunner

    from factory.cli import app as cli_app
    from factory.config import clear_settings_cache

    monkeypatch.setenv("FACTORY_PUBLIC_URL", FACTORY)
    clear_settings_cache()
    _publish(workdir, "cli-kit")
    res = CliRunner().invoke(cli_app, ["kit", "cli-kit"])
    assert res.exit_code == 0, res.output
    assert "Тред для X" in res.output
    assert f"{FACTORY}/r/cli-kit" in res.output
    assert (workdir / "cli-kit" / content_kit.KIT_FILE).is_file()


def test_cli_kit_json_carries_clicks(env, workdir, monkeypatch):
    from typer.testing import CliRunner

    from factory.cli import app as cli_app
    from factory.config import clear_settings_cache

    monkeypatch.setenv("FACTORY_PUBLIC_URL", FACTORY)
    monkeypatch.setenv("FACTORY_CLICKS_PATH", str(env / "data" / "clicks.json"))
    clear_settings_cache()
    _publish(workdir, "cli-kit2")
    clicks.record("cli-kit2", channel="x", path=env / "data" / "clicks.json")
    res = CliRunner().invoke(cli_app, ["kit", "cli-kit2", "--json", "--channel", "x"])
    assert res.exit_code == 0, res.output
    data = json.loads(res.output)
    assert data["short_link"] == f"{FACTORY}/r/cli-kit2?c=x"
    assert data["clicks"]["clicks"] == 1


def test_cli_kit_writes_text_file(env, workdir, tmp_path, monkeypatch):
    from typer.testing import CliRunner

    from factory.cli import app as cli_app
    from factory.config import clear_settings_cache

    monkeypatch.setenv("FACTORY_PUBLIC_URL", FACTORY)
    clear_settings_cache()
    _publish(workdir, "cli-kit3")
    target = tmp_path / "out" / "kit.txt"
    res = CliRunner().invoke(cli_app, ["kit", "cli-kit3", "--out", str(target)])
    assert res.exit_code == 0, res.output
    assert "Описание для TikTok" in target.read_text(encoding="utf-8")


def test_cli_kit_without_release_fails(env, workdir):
    from typer.testing import CliRunner

    from factory.cli import app as cli_app

    res = CliRunner().invoke(cli_app, ["kit", "no-such-release"])
    assert res.exit_code == 1


def test_cli_kit_rejects_bad_id(env):
    from typer.testing import CliRunner

    from factory.cli import app as cli_app

    res = CliRunner().invoke(cli_app, ["kit", "../etc"])
    assert res.exit_code == 2
