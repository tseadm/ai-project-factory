"""L88: публичный адрес продукта и «Поделиться» — домен, HTTPS, площадки.

У фабрики были витрина `/p/<id>` и короткая ссылка `/r/<id>`, но у самого
продукта адреса по умолчанию не было: пока владелец не задеплоил продукт,
поделиться было нечем (в API жил только относительный `/preview/<id>/`), а
`canonical` за обратным прокси получал `http://…`.

Здесь проверяется:

* `normalize_base` — публичный домен получает HTTPS, локальный хост остаётся
  `http`, `X-Forwarded-Proto` поднимает схему, мусор и `javascript:` — нет;
* `base_from_request` / `public_base` — `FACTORY_PUBLIC_URL` главнее заголовков,
  `X-Forwarded-*` главнее прямых заголовков;
* `address` — один адрес по умолчанию: живой деплой → превью фабрики → витрина
  → черновик → ничего;
* `share_data` / `channel_links` / `block_html` — ссылки Telegram, X, WhatsApp и
  ВКонтакте (с меткой `?c=<площадка>` для релиза в свете), подпись, HTML-блок
  без скриптов; черновиком делиться нельзя;
* маршруты: `/api/share/<id>` (публичный, без ключа), `public_url` и `share` в
  `/api/quickstart/<id>`, блок «Поделиться» на витрине `/p/<id>`.
"""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

import pytest

from factory.services import share, showcase

FACTORY = "https://factory.example.com"
HUMAN = "Mozilla/5.0 (Macintosh; Intel Mac OS X 14_0) AppleWebKit/537.36 Chrome/120 Safari"
TEXT = "Кофейная подписка. Три тарифа и форма заявки."


@pytest.fixture()
def workdir(tmp_path):
    return tmp_path / "projects"


def _card(
    project_id: str = "sh-1",
    *,
    released: bool = True,
    live_url: str = "",
) -> showcase.Card:
    return showcase.Card(
        project_id=project_id,
        title="Кофейная подписка",
        description="Три тарифа и форма заявки.",
        live_url=live_url,
        channels=() if live_url else ("telegram",),
        released=released,
        idea_source="owner",
        built_at="2026-02-03T10:00:00+00:00",
    )


def _product(workdir: Path, project_id: str) -> Path:
    root = workdir / project_id
    root.mkdir(parents=True, exist_ok=True)
    page = root / "index.html"
    page.write_text("<!doctype html><html><body>Кофе</body></html>", encoding="utf-8")
    return page


def _publish(workdir: Path, project_id: str, *, released: bool = True) -> None:
    showcase.write_card(workdir / project_id[:32], _card(project_id, released=released))


# ------------------------------------------------------------------ хосты


class TestHostOf:
    def test_plain_url_gives_the_host(self):
        assert share.host_of("https://shop.example.com/p/1") == "shop.example.com"

    def test_a_port_is_dropped(self):
        assert share.host_of("http://localhost:8000/preview/1/") == "localhost"

    def test_query_and_fragment_are_dropped(self):
        assert share.host_of("https://a.example.com?x=1#y") == "a.example.com"

    def test_ipv6_in_brackets_is_unwrapped(self):
        assert share.host_of("http://[::1]:8000/") == "::1"

    @pytest.mark.parametrize("bad", ["", None, "   "])
    def test_empty_gives_an_empty_host(self, bad):
        assert share.host_of(bad) == ""


class TestIsLocalHost:
    @pytest.mark.parametrize(
        "host",
        [
            "localhost", "127.0.0.1", "127.1.2.3", "::1", "[::1]", "0.0.0.0",
            "testserver", "factory", "printer.local", "web.localhost", "", None,
        ],
    )
    def test_local_hosts_stay_local(self, host):
        assert share.is_local_host(host) is True

    @pytest.mark.parametrize("host", ["shop.example.com", "factory.example.com", "x.co"])
    def test_a_public_domain_is_not_local(self, host):
        assert share.is_local_host(host) is False


# ------------------------------------------------------------ нормализация


class TestNormalizeBase:
    def test_a_public_domain_gets_https(self):
        assert share.normalize_base("http://factory.example.com") == FACTORY

    def test_https_is_kept(self):
        assert share.normalize_base(FACTORY) == FACTORY

    def test_a_trailing_slash_is_trimmed(self):
        assert share.normalize_base(f"{FACTORY}/") == FACTORY

    def test_localhost_stays_http(self):
        assert share.normalize_base("http://localhost:8000") == "http://localhost:8000"

    def test_a_bare_name_stays_http(self):
        """`testserver` и имя контейнера — не публичный домен."""
        assert share.normalize_base("http://testserver") == "http://testserver"

    def test_forwarded_proto_promotes_a_local_address(self):
        got = share.normalize_base("http://localhost:8000", proto="https")
        assert got == "https://localhost:8000"

    @pytest.mark.parametrize("bad", ["", None, "   ", "javascript:alert(1)", "ftp://x.y"])
    def test_garbage_and_foreign_schemes_are_refused(self, bad):
        assert share.normalize_base(bad) == ""

    def test_an_idempotent_call_changes_nothing(self):
        once = share.normalize_base("http://factory.example.com/")
        assert share.normalize_base(once) == once


class TestBaseFromRequest:
    def test_scheme_and_host_make_a_local_base(self):
        got = share.base_from_request(scheme="http", host="testserver")
        assert got == "http://testserver"

    def test_a_public_host_becomes_https(self):
        got = share.base_from_request(scheme="http", host="shop.example.com")
        assert got == "https://shop.example.com"

    def test_forwarded_proto_wins(self):
        got = share.base_from_request(
            scheme="http", host="shop.example.com", forward_proto="https",
        )
        assert got.startswith("https://")

    def test_forwarded_host_wins(self):
        got = share.base_from_request(
            scheme="http", host="internal:8000", forward_host="shop.example.com",
        )
        assert got == "https://shop.example.com"

    def test_the_first_value_of_a_comma_list_is_used(self):
        got = share.base_from_request(
            scheme="http",
            host="internal",
            forward_proto="https, http",
            forward_host="shop.example.com, proxy.internal",
        )
        assert got == "https://shop.example.com"

    def test_no_host_means_no_base(self):
        assert share.base_from_request(scheme="http", host="") == ""


class TestPublicBase:
    def test_the_configured_url_wins_over_the_request(self):
        s = SimpleNamespace(factory_url=FACTORY)
        got = share.public_base(s, scheme="http", host="testserver")
        assert got == FACTORY

    def test_without_a_configured_url_the_request_is_used(self):
        s = SimpleNamespace(factory_url="")
        got = share.public_base(s, scheme="http", host="shop.example.com")
        assert got == "https://shop.example.com"

    def test_a_configured_http_domain_is_promoted_to_https(self):
        s = SimpleNamespace(factory_url="http://factory.example.com")
        assert share.public_base(s) == FACTORY

    def test_a_local_host_from_the_request_stays_http(self):
        s = SimpleNamespace(factory_url="")
        assert share.public_base(s, scheme="http", host="localhost:8000") == (
            "http://localhost:8000"
        )


# ---------------------------------------------------------- адрес продукта


class TestAddress:
    def test_a_live_deploy_is_the_address(self, workdir):
        _product(workdir, "sh-1")
        got = share.address(
            workdir, "sh-1", base_url=FACTORY, live_url="https://coffee.example",
        )
        assert got == {"url": "https://coffee.example", "kind": "live", "base": FACTORY}

    def test_the_factory_preview_is_the_default_address(self, workdir):
        """Пока хостинга нет, адрес по умолчанию — превью фабрики."""
        _product(workdir, "sh-2")
        got = share.address(workdir, "sh-2", base_url=FACTORY)
        assert got["url"] == f"{FACTORY}/preview/sh-2/"
        assert got["kind"] == "preview"

    def test_the_showcase_is_used_when_there_is_no_product(self, workdir):
        _publish(workdir, "sh-3")
        got = share.address(workdir, "sh-3", base_url=FACTORY)
        assert got["url"] == f"{FACTORY}/p/sh-3"
        assert got["kind"] == "showcase"

    def test_a_draft_has_an_address_but_says_it_is_a_draft(self, workdir):
        from factory.services import first_paint

        first_paint.write_draft(workdir, "sh-4", "Кофейная подписка")
        got = share.address(workdir, "sh-4", base_url=FACTORY)
        assert got["kind"] == "draft"
        assert got["url"] == f"{FACTORY}/preview/sh-4/"

    def test_an_empty_install_has_no_address(self, workdir):
        workdir.mkdir(parents=True, exist_ok=True)
        got = share.address(workdir, "sh-5", base_url=FACTORY)
        assert got["url"] == ""
        assert got["kind"] == ""

    @pytest.mark.parametrize("bad", ["", "../etc", "a/b", "проект"])
    def test_a_bad_id_has_no_address(self, workdir, bad):
        assert share.address(workdir, bad, base_url=FACTORY)["url"] == ""

    def test_without_a_base_there_is_no_address(self, workdir):
        _product(workdir, "sh-6")
        assert share.address(workdir, "sh-6", base_url="")["url"] == ""

    def test_a_dangerous_live_url_is_ignored(self, workdir):
        _product(workdir, "sh-7")
        got = share.address(workdir, "sh-7", base_url=FACTORY, live_url="javascript:alert(1)")
        assert got["kind"] == "preview"

    def test_a_local_base_keeps_http(self, workdir):
        _product(workdir, "sh-8")
        got = share.address(workdir, "sh-8", base_url="http://localhost:8000")
        assert got["url"] == "http://localhost:8000/preview/sh-8/"


# -------------------------------------------------------------- ссылки


class TestChannelLinks:
    def test_four_platforms_in_a_stable_order(self):
        links = share.channel_links("sh-1", FACTORY, f"{FACTORY}/preview/sh-1/", TEXT)
        assert [name for name, _ in links] == ["telegram", "x", "whatsapp", "vk"]

    def test_a_link_in_light_goes_through_the_short_counter(self):
        links = dict(share.channel_links(
            "sh-1", FACTORY, f"{FACTORY}/preview/sh-1/", TEXT, in_light=True,
        ))
        assert "r%2Fsh-1%3Fc%3Dtelegram" in links["telegram"] or (
            "%2Fr%2Fsh-1%3Fc%3Dtelegram" in links["telegram"]
        )
        assert "c%3Dx" in links["x"]

    def test_without_a_release_the_public_address_is_used(self):
        links = dict(share.channel_links("sh-1", FACTORY, "https://coffee.example", TEXT))
        assert "coffee.example" in links["telegram"]
        assert "/r/" not in links["telegram"]

    def test_the_text_is_url_encoded(self):
        links = dict(share.channel_links("sh-1", FACTORY, "https://coffee.example", TEXT))
        assert "%D0%9A" in links["telegram"]
        assert " " not in links["telegram"]

    def test_whatsapp_puts_the_link_after_the_text(self):
        links = dict(share.channel_links("sh-1", FACTORY, "https://coffee.example", "Кофе"))
        assert "https%3A%2F%2Fcoffee.example" in links["whatsapp"]
        assert links["whatsapp"].startswith("https://wa.me/?")

    def test_vk_carries_the_title(self):
        links = dict(share.channel_links("sh-1", FACTORY, "https://coffee.example", "Кофе"))
        assert "title=" in links["vk"]

    def test_without_a_public_address_there_are_no_links(self):
        assert share.channel_links("sh-1", FACTORY, "", TEXT) == ()
        assert share.channel_links("sh-1", FACTORY, "javascript:alert(1)", TEXT) == ()


# --------------------------------------------------------------- данные


class TestShareData:
    def _data(self, workdir, project_id="sh-1", **extra):
        _product(workdir, project_id)
        return share.share_data(workdir, project_id, base_url=FACTORY, **extra)

    def test_the_public_address_is_the_preview(self, workdir):
        data = self._data(workdir)
        assert data["public_url"] == f"{FACTORY}/preview/sh-1/"
        assert data["kind"] == "preview"
        assert data["base"] == FACTORY

    def test_the_flag_says_whether_the_scheme_is_secure(self, workdir):
        assert self._data(workdir)["https"] is True

    def test_a_local_address_is_not_https(self, workdir):
        _product(workdir, "sh-local")
        data = share.share_data(workdir, "sh-local", base_url="http://localhost:8000")
        assert data["https"] is False

    def test_all_four_platforms_are_ready(self, workdir):
        data = self._data(workdir)
        assert set(data["links"]) == {"telegram", "x", "whatsapp", "vk"}
        assert [item["name"] for item in data["link_list"]] == [
            "telegram", "x", "whatsapp", "vk",
        ]
        assert data["link_list"][0]["label"] == "Telegram"

    def test_a_product_without_a_release_has_no_short_link(self, workdir):
        data = self._data(workdir)
        assert data["short_url"] == ""
        assert data["canonical"] == ""

    def test_a_release_in_light_gets_the_short_link_and_the_canonical(self, workdir):
        _publish(workdir, "sh-light")
        data = share.share_data(
            workdir, "sh-light", base_url=FACTORY, card=_card("sh-light"),
        )
        assert data["kind"] == "showcase"
        assert data["short_url"] == f"{FACTORY}/r/sh-light"
        assert data["canonical"] == f"{FACTORY}/p/sh-light"
        assert "c%3Dtelegram" in data["links"]["telegram"]

    def test_a_draft_cannot_be_shared(self, workdir):
        from factory.services import first_paint

        first_paint.write_draft(workdir, "sh-draft", "Кофейная подписка")
        assert share.share_data(workdir, "sh-draft", base_url=FACTORY) is None

    def test_an_empty_install_has_nothing_to_share(self, workdir):
        workdir.mkdir(parents=True, exist_ok=True)
        assert share.share_data(workdir, "sh-nope", base_url=FACTORY) is None

    @pytest.mark.parametrize("bad", ["", "../etc", "a/b", "проект"])
    def test_a_bad_id_is_refused(self, workdir, bad):
        assert share.share_data(workdir, bad, base_url=FACTORY) is None

    def test_the_text_is_the_title_and_the_description(self, workdir):
        _publish(workdir, "sh-1")
        data = share.share_data(workdir, "sh-1", base_url=FACTORY, card=_card("sh-1"))
        assert data["text"].startswith("Кофейная подписка.")
        assert "Три тарифа и форма заявки." in data["text"]
        assert len(data["text"]) <= share.TEXT_LIMIT + 20

    def test_a_very_long_description_is_cut(self, workdir):
        _product(workdir, "sh-long")
        data = share.share_data(
            workdir, "sh-long", base_url=FACTORY, title="Кофе", description="я" * 900,
        )
        assert len(data["text"]) <= share.TEXT_LIMIT

    def test_without_a_title_the_project_id_is_named(self, workdir):
        _product(workdir, "sh-untitled")
        data = share.share_data(workdir, "sh-untitled", base_url=FACTORY)
        assert "sh-untitled" in data["title"]

    def test_a_live_deploy_is_the_public_address(self, workdir):
        _product(workdir, "sh-live")
        data = share.share_data(
            workdir, "sh-live", base_url=FACTORY, live_url="https://coffee.example",
        )
        assert data["public_url"] == "https://coffee.example"
        assert data["kind"] == "live"


# -------------------------------------------------------------- HTML-блок


class TestBlockHtml:
    def _data(self, workdir) -> dict:
        _product(workdir, "sh-1")
        return share.share_data(workdir, "sh-1", base_url=FACTORY)

    def test_the_block_has_a_marker_and_the_links(self, workdir):
        block = share.block_html(self._data(workdir))
        assert share.MARKER in block
        assert share.MARKER_END in block
        assert "t.me/share/url" in block
        assert "wa.me" in block
        assert "vk.com/share.php" in block

    def test_the_public_address_is_printed_as_text(self, workdir):
        block = share.block_html(self._data(workdir))
        assert f"{FACTORY}/preview/sh-1/" in block

    def test_the_block_has_no_scripts(self, workdir):
        block = share.block_html(self._data(workdir))
        assert "<script" not in block

    @pytest.mark.parametrize("bad", [None, {}, {"public_url": ""}, {"link_list": []}])
    def test_nothing_to_share_gives_an_empty_block(self, bad):
        assert share.block_html(bad) == ""

    def test_a_foreign_link_is_dropped_and_the_rest_stays(self, workdir):
        data = self._data(workdir)
        data["link_list"] = [
            {"name": "x", "label": "X", "url": "javascript:alert(1)"},
            {"name": "telegram", "label": "Telegram", "url": "https://t.me/share/url?a=1"},
        ]
        block = share.block_html(data)
        assert "javascript" not in block
        assert "t.me/share/url" in block

    def test_the_label_is_escaped(self, workdir):
        data = self._data(workdir)
        data["link_list"] = [
            {"name": "x", "label": '"><script>x</script>',
             "url": "https://t.me/share/url?a=1"},
        ]
        block = share.block_html(data)
        assert "<script>" not in block

    def test_a_long_platform_link_is_not_lost(self, workdir):
        """Ссылка площадки длиннее 300 знаков — это нормально, а не мусор."""
        data = self._data(workdir)
        data["text"] = "я" * 200
        block = share.block_html(data)
        assert "t.me/share/url" in block
        assert len(block) > 300

    def test_the_line_names_the_address_and_the_scheme(self, workdir):
        line = share.as_line(self._data(workdir))
        assert f"{FACTORY}/preview/sh-1/" in line
        assert "https" in line
        assert "Telegram" in line

    def test_without_data_the_line_is_honest(self):
        assert share.as_line(None) == "публичного адреса нет"


# ---------------------------------------------------------------- витрина


class TestShowcaseRenderShare:
    def test_the_block_goes_into_the_page_before_the_footer(self):
        page = showcase.render(_card(), base_url=FACTORY, share="<div>SHARE</div>")
        assert "<div>SHARE</div>" in page
        assert page.index("<div>SHARE</div>") < page.index("<footer>")

    def test_without_a_block_there_is_no_marker(self):
        page = showcase.render(_card(), base_url=FACTORY)
        assert share.MARKER not in page

    def test_the_canonical_is_unchanged_by_the_block(self):
        page = showcase.render(_card(), base_url=FACTORY, share="<div>SHARE</div>")
        assert f'<link rel="canonical" href="{FACTORY}/p/sh-1">' in page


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


class TestWebShare:
    def test_the_product_gets_a_public_address(self, client, workdir):
        _product(workdir, "sh-1")
        resp = client.get("/api/share/sh-1")
        assert resp.status_code == 200
        data = resp.json()
        assert data["public_url"] == "http://testserver/preview/sh-1/"
        assert data["kind"] == "preview"

    def test_all_platform_links_are_ready_to_send(self, client, workdir):
        _product(workdir, "sh-2")
        data = client.get("/api/share/sh-2").json()
        assert set(data["links"]) == {"telegram", "x", "whatsapp", "vk"}
        assert "testserver" in data["links"]["telegram"]

    def test_without_a_product_there_is_nothing_to_share(self, client):
        assert client.get("/api/share/sh-nope").status_code == 404

    def test_a_draft_is_not_shareable(self, client, workdir):
        from factory.services import first_paint

        first_paint.write_draft(workdir, "sh-draft", "Кофейная подписка")
        assert client.get("/api/share/sh-draft").status_code == 404

    def test_a_bad_id_is_a_404(self, client):
        assert client.get("/api/share/../etc").status_code == 404

    def test_a_release_in_light_uses_the_short_link(self, client, workdir):
        _publish(workdir, "sh-light")
        data = client.get("/api/share/sh-light").json()
        assert data["kind"] == "showcase"
        assert data["short_url"] == "http://testserver/r/sh-light"
        assert "c%3Dtelegram" in data["links"]["telegram"]

    def test_forwarded_headers_make_the_address_https(self, client, workdir):
        _product(workdir, "sh-fwd")
        resp = client.get(
            "/api/share/sh-fwd",
            headers={"x-forwarded-proto": "https", "x-forwarded-host": "shop.example.com"},
        )
        data = resp.json()
        assert data["public_url"] == "https://shop.example.com/preview/sh-fwd/"
        assert data["https"] is True

    def test_the_public_url_setting_wins(self, client, workdir, monkeypatch):
        from factory.config import clear_settings_cache

        monkeypatch.setenv("FACTORY_PUBLIC_URL", "http://factory.example.com")
        clear_settings_cache()
        _product(workdir, "sh-env")
        data = client.get("/api/share/sh-env").json()
        assert data["public_url"] == f"{FACTORY}/preview/sh-env/"

    def test_the_share_endpoint_is_public_without_an_api_key(
        self, client, workdir, monkeypatch,
    ):
        from factory.config import clear_settings_cache

        monkeypatch.setenv("FACTORY_REQUIRE_API_KEY", "true")
        clear_settings_cache()
        _product(workdir, "sh-open")
        assert client.get("/api/share/sh-open").status_code == 200

    def test_the_quickstart_status_carries_the_public_address(self, client, workdir):
        _product(workdir, "sh-qs")
        data = client.get("/api/quickstart/sh-qs").json()
        assert data["public_url"] == "http://testserver/preview/sh-qs/"
        assert data["share"]["kind"] == "preview"

    def test_a_draft_has_a_public_address_but_no_share_block(self, client, workdir):
        from factory.services import first_paint

        first_paint.write_draft(workdir, "sh-qs-draft", "Кофейная подписка")
        data = client.get("/api/quickstart/sh-qs-draft").json()
        assert data["public_url"] == "http://testserver/preview/sh-qs-draft/"
        assert data["share"] is None

    def test_the_showcase_page_shows_the_share_block(self, client, workdir):
        _publish(workdir, "sh-page")
        page = client.get("/p/sh-page", headers={"user-agent": HUMAN}).text
        assert share.MARKER in page
        assert "t.me/share/url" in page
        assert "http://testserver/p/sh-page" in page

    def test_the_showcase_page_without_a_release_has_no_block(self, client, workdir):
        _publish(workdir, "sh-unreleased", released=False)
        resp = client.get("/p/sh-unreleased", headers={"user-agent": HUMAN})
        assert resp.status_code == 404
        assert share.MARKER not in resp.text

    def test_the_showcase_canonical_follows_the_same_base(self, client, workdir, monkeypatch):
        from factory.config import clear_settings_cache

        monkeypatch.setenv("FACTORY_PUBLIC_URL", "http://factory.example.com")
        clear_settings_cache()
        _publish(workdir, "sh-canon")
        page = client.get("/p/sh-canon", headers={"user-agent": HUMAN}).text
        assert f'<link rel="canonical" href="{FACTORY}/p/sh-canon">' in page
        # Ссылка площадки идёт через короткую `/r/<id>?c=…` — в HTML она
        # urlencode-нута, поэтому проверяем сам путь с меткой канала.
        assert "r%2Fsh-canon%3Fc%3Dtelegram" in page
