"""L90: свой домен продукта — привязка к площадке и честные DNS-записи.

Паритет с Lovable: «Use your own domain». Владелец даёт домен, фабрика
привязывает его к проекту на площадке деплоя (Vercel/Netlify) и отдаёт
человеческие DNS-записи — `@` и `www`. Нет токена площадки — dry-run: план
записей есть, вызова в сеть нет.

Проверяется:

* `normalize_domain` — `HTTPS://Example.COM/www/` → `example.com`, порт и точка
  срезаются, `localhost` и IP-адреса доменом не становятся, punycode годен;
* `dns_records` — Vercel (A + CNAME), Netlify (ALIAS + CNAME), Render
  (A + CNAME на target), неизвестная площадка — без выдуманных A-записей;
* `platform_for` — явная площадка главнее токенов, Vercel раньше Netlify;
* `attach` — dry-run без токена, успех Vercel (запись в `domains.json`),
  409 = уже привязан, отказ площадки и мёртвая сеть — честный `ok=False`;
  Netlify — через `Deployer.netlify_site_id`, без сайта домен не привязан;
* `detach` / `get` / `url` / `records` / `status` — без секретов, только SET;
* свой домен становится публичным адресом продукта (`share.address` главнее
  живого деплоя, но только `https://`);
* веб: `GET /api/domains/<id>`, `POST /api/domains`, домен в `/api/share/<id>`
  и в `/api/quickstart/<id>`; CLI `domain status|attach`; SPA-кнопка.
"""

from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from factory.services import custom_domain, share

VALUE = "example.com"


def _settings(tmp_path: Path, **over: object) -> SimpleNamespace:
    base: dict[str, object] = {
        "vercel_token": "",
        "netlify_token": "",
        "domains_path": tmp_path / "domains.json",
    }
    base.update(over)
    return SimpleNamespace(**base)


def _with_vercel(tmp_path: Path, **over: object) -> SimpleNamespace:
    return _settings(tmp_path, vercel_token="vc_secret_token", **over)


class _Resp:
    def __init__(self, status_code: int, payload: object = None):
        self.status_code = status_code
        self._payload = {} if payload is None else payload
        self.text = json.dumps(self._payload)

    def json(self):
        return self._payload


class _Client:
    """Двойник httpx.Client: один ответ на POST и запись вызовов."""

    def __init__(self, resp: _Resp, calls: list[tuple[str, str]]):
        self._resp = resp
        self._calls = calls

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def post(self, url, headers=None, json=None):  # noqa: ANN001, ANN201
        self._calls.append(("POST", url))
        return self._resp


def _fake_httpx(monkeypatch, resp: _Resp | Exception) -> list[tuple[str, str]]:
    calls: list[tuple[str, str]] = []

    def factory(*a, **kw):  # noqa: ANN002, ANN003, ANN202
        if isinstance(resp, Exception):
            raise resp
        return _Client(resp, calls)

    monkeypatch.setattr(custom_domain.httpx, "Client", factory)
    return calls


# ------------------------------------------------------------ нормализация


class TestNormalizeDomain:
    def test_a_scheme_path_and_port_are_cut_away(self):
        assert custom_domain.normalize_domain("HTTPS://Example.COM/www/?x=1") == VALUE
        assert custom_domain.normalize_domain("example.com:8443") == VALUE

    def test_a_trailing_dot_and_spaces_are_tolerated(self):
        assert custom_domain.normalize_domain("  Shop.Example.com. ") == "shop.example.com"

    def test_punycode_is_a_domain(self):
        assert custom_domain.normalize_domain("xn--80asehdb.xn--p1ai") == ("xn--80asehdb.xn--p1ai")

    def test_localhost_is_not_a_domain(self):
        assert custom_domain.normalize_domain("localhost") == ""
        assert custom_domain.normalize_domain("shop.localhost") == ""

    def test_an_ip_address_is_not_a_domain(self):
        assert custom_domain.normalize_domain("127.0.0.1") == ""
        assert custom_domain.normalize_domain("76.76.21.21:443") == ""

    def test_garbage_is_not_a_domain(self):
        assert custom_domain.normalize_domain("") == ""
        assert custom_domain.normalize_domain("   ") == ""
        assert custom_domain.normalize_domain("example") == ""
        assert custom_domain.normalize_domain("example.c") == ""
        assert custom_domain.normalize_domain("not a domain") == ""
        assert custom_domain.normalize_domain("user@example.com") == ""

    def test_a_very_long_name_is_not_a_domain(self):
        assert custom_domain.normalize_domain(f"{'a' * 60}.{'b' * 200}.com") == ""

    def test_a_label_may_not_start_or_end_with_a_dash(self):
        assert custom_domain.normalize_domain("-bad.example.com") == ""
        assert custom_domain.normalize_domain("bad-.example.com") == ""


# ---------------------------------------------------------------- DNS-план


class TestDnsRecords:
    def test_vercel_gives_apex_a_and_www_cname(self):
        out = custom_domain.dns_records(VALUE, "vercel")
        assert out == [
            {"name": "@", "type": "A", "value": "76.76.21.21"},
            {"name": "www", "type": "CNAME", "value": "cname.vercel-dns.com"},
        ]

    def test_netlify_gives_alias_and_cname(self):
        out = custom_domain.dns_records(VALUE, "netlify")
        assert out[0]["type"] == "ALIAS"
        assert out[0]["value"] == "apex-loadbalancer.netlify.com"
        assert out[1] == {
            "name": "www", "type": "CNAME", "value": "apex-loadbalancer.netlify.com",
        }

    def test_render_gives_its_ip_and_a_cname_on_the_target(self):
        out = custom_domain.dns_records(VALUE, "render", target="shop.onrender.com")
        assert out[0] == {"name": "@", "type": "A", "value": "216.24.57.1"}
        assert out[1] == {"name": "www", "type": "CNAME", "value": "shop.onrender.com"}

    def test_an_unknown_platform_does_not_invent_an_a_record(self):
        out = custom_domain.dns_records(VALUE, "cloudflare", target="edge.example.net")
        assert out == [{"name": "www", "type": "CNAME", "value": "edge.example.net"}]

    def test_without_a_target_an_unknown_platform_gives_nothing(self):
        assert custom_domain.dns_records(VALUE, "cloudflare") == []

    def test_a_bad_domain_has_no_records(self):
        assert custom_domain.dns_records("localhost", "vercel") == []


class TestPlatformFor:
    def test_an_explicit_platform_wins_over_tokens(self):
        s = _settings(Path("/tmp"), vercel_token="vc", netlify_token="nf")
        assert custom_domain.platform_for(s, "render") == "render"
        assert custom_domain.platform_for(s, "netlify") == "netlify"

    def test_vercel_is_picked_before_netlify(self):
        s = _settings(Path("/tmp"), vercel_token="vc", netlify_token="nf")
        assert custom_domain.platform_for(s) == "vercel"

    def test_only_a_netlify_token_means_netlify(self):
        s = _settings(Path("/tmp"), netlify_token="nf")
        assert custom_domain.platform_for(s) == "netlify"

    def test_without_tokens_and_without_a_platform_it_is_empty(self):
        assert custom_domain.platform_for(_settings(Path("/tmp"))) == ""

    def test_an_unknown_explicit_platform_falls_back_to_tokens(self):
        s = _settings(Path("/tmp"), vercel_token="vc")
        assert custom_domain.platform_for(s, "cloudflare") == "vercel"


# ------------------------------------------------------- хранилище доменов


class TestStore:
    def test_a_missing_file_is_an_empty_store(self, tmp_path):
        assert custom_domain.records(_settings(tmp_path)) == {}
        assert custom_domain.get(_settings(tmp_path), "p1") is None
        assert custom_domain.url(_settings(tmp_path), "p1") == ""

    def test_a_broken_file_does_not_crash(self, tmp_path):
        path = tmp_path / "domains.json"
        path.write_text("{не json", encoding="utf-8")
        assert custom_domain.records(_settings(tmp_path)) == {}

    def test_a_non_dict_file_is_an_empty_store(self, tmp_path):
        (tmp_path / "domains.json").write_text('["garbage"]', encoding="utf-8")
        assert custom_domain.records(_settings(tmp_path)) == {}

    def test_the_default_path_is_used_when_settings_say_nothing(self):
        assert custom_domain.path_of(SimpleNamespace()) == custom_domain.DEFAULT_DOMAINS_PATH

    def test_a_garbage_domain_in_the_file_is_skipped(self, tmp_path):
        (tmp_path / "domains.json").write_text(
            json.dumps({"p1": {"domain": "localhost", "platform": "vercel"}}),
            encoding="utf-8",
        )
        assert custom_domain.get(_settings(tmp_path), "p1") is None


# ------------------------------------------------------------------ attach


class TestAttachDryRun:
    def test_without_a_token_it_is_a_dry_run_with_a_dns_plan(self, tmp_path, monkeypatch):
        def boom(*a, **kw):
            raise AssertionError("без токена сеть не нужна")

        monkeypatch.setattr(custom_domain.httpx, "Client", boom)
        res = custom_domain.attach(_settings(tmp_path), "p1", VALUE, platform="vercel")
        assert res.ok is False
        assert res.dry_run is True
        assert res.url == "https://example.com"
        assert res.domain == VALUE
        assert res.platform == "vercel"
        assert len(res.dns) == 2
        assert res.as_line().startswith("домен example.com: dry-run")
        assert custom_domain.records(_settings(tmp_path)) == {}

    def test_the_dry_run_result_names_the_missing_token(self, tmp_path):
        res = custom_domain.attach(_settings(tmp_path), "p1", VALUE, platform="netlify")
        assert "FACTORY_NETLIFY_TOKEN" in res.detail
        assert "FACTORY_VERCEL_TOKEN" in res.detail

    def test_a_bad_domain_is_refused(self, tmp_path):
        res = custom_domain.attach(_settings(tmp_path), "p1", "localhost")
        assert res.ok is False
        assert res.dry_run is False
        assert "нужны project_id и домен" in res.detail

    def test_an_empty_project_is_refused(self, tmp_path):
        res = custom_domain.attach(_settings(tmp_path), "", VALUE)
        assert res.ok is False
        assert res.domain == VALUE

    def test_an_unknown_platform_with_a_token_is_honest(self, tmp_path):
        s = _settings(tmp_path, vercel_token="vc")
        res = custom_domain.attach(s, "p1", VALUE, platform="render")
        assert res.ok is False
        assert "не умеет привязывать домены" in res.detail


class TestAttachVercel:
    def test_a_successful_attach_is_remembered_and_becomes_the_address(
        self, tmp_path, monkeypatch,
    ):
        calls = _fake_httpx(monkeypatch, _Resp(201, {"name": VALUE}))
        s = _with_vercel(tmp_path)
        res = custom_domain.attach(s, "p1", "HTTPS://Example.com/www/")
        assert res.ok is True
        assert res.attached is True
        assert res.url == "https://example.com"
        assert calls == [("POST", f"{custom_domain.VERCEL_API}/v10/projects/p1/domains")]
        assert custom_domain.url(s, "p1") == "https://example.com"
        record = custom_domain.get(s, "p1")
        assert record is not None
        assert record["platform"] == "vercel"
        assert record["dns"][0]["type"] == "A"
        assert record["attached_at"]

    def test_an_already_attached_domain_is_still_ok(self, tmp_path, monkeypatch):
        _fake_httpx(monkeypatch, _Resp(409, {"error": {"code": "domain_already_in_use"}}))
        s = _with_vercel(tmp_path)
        res = custom_domain.attach(s, "p1", VALUE)
        assert res.ok is True
        assert res.attached is False
        assert "уже привязан" in res.detail
        assert custom_domain.url(s, "p1") == "https://example.com"

    def test_a_refusal_of_the_platform_is_not_ok_and_is_not_saved(
        self, tmp_path, monkeypatch,
    ):
        _fake_httpx(monkeypatch, _Resp(500, {"error": "boom"}))
        s = _with_vercel(tmp_path)
        res = custom_domain.attach(s, "p1", VALUE)
        assert res.ok is False
        assert "Vercel отказал: HTTP 500" in res.detail
        assert custom_domain.records(s) == {}

    def test_a_dead_network_is_not_a_crash(self, tmp_path, monkeypatch):
        _fake_httpx(monkeypatch, custom_domain.httpx.ConnectError("нет сети"))
        res = custom_domain.attach(_with_vercel(tmp_path), "p1", VALUE)
        assert res.ok is False
        assert "Vercel API недоступен" in res.detail

    def test_the_token_goes_only_into_the_headers(self, tmp_path, monkeypatch):
        seen: dict[str, object] = {}

        class _Spy(_Client):
            def post(self, url, headers=None, json=None):  # noqa: ANN001, ANN201
                seen["headers"] = headers
                seen["json"] = json
                return _Resp(201, {})

        monkeypatch.setattr(
            custom_domain.httpx, "Client", lambda *a, **kw: _Spy(_Resp(201, {}), []),
        )
        custom_domain.attach(_with_vercel(tmp_path), "p1", VALUE)
        assert seen["headers"] == {"Authorization": "Bearer vc_secret_token"}
        assert seen["json"] == {"name": VALUE}


class TestAttachNetlify:
    def test_a_site_id_is_found_and_the_domain_is_added(self, tmp_path, monkeypatch):
        from factory.services.deployer import Deployer

        class _Deployer:
            def netlify_site_id(self, project_id: str) -> str:
                return "site-123"

        monkeypatch.setattr(Deployer, "from_settings", classmethod(lambda cls, s: _Deployer()))
        calls = _fake_httpx(monkeypatch, _Resp(201, {"name": VALUE}))
        s = _settings(tmp_path, netlify_token="nf_secret")
        res = custom_domain.attach(s, "p1", VALUE)
        assert res.ok is True
        assert res.platform == "netlify"
        assert calls == [("POST", f"{custom_domain.NETLIFY_API}/sites/site-123/domains")]
        assert custom_domain.url(s, "p1") == "https://example.com"

    def test_without_a_site_the_domain_is_not_attached(self, tmp_path, monkeypatch):
        from factory.services.deployer import Deployer

        class _Deployer:
            def netlify_site_id(self, project_id: str) -> str:
                return ""

        monkeypatch.setattr(Deployer, "from_settings", classmethod(lambda cls, s: _Deployer()))
        s = _settings(tmp_path, netlify_token="nf_secret")
        res = custom_domain.attach(s, "p1", VALUE)
        assert res.ok is False
        assert "сайт Netlify" in res.detail
        assert custom_domain.records(s) == {}

    def test_an_existing_domain_is_still_ok(self, tmp_path, monkeypatch):
        from factory.services.deployer import Deployer

        class _Deployer:
            def netlify_site_id(self, project_id: str) -> str:
                return "site-123"

        monkeypatch.setattr(Deployer, "from_settings", classmethod(lambda cls, s: _Deployer()))
        _fake_httpx(monkeypatch, _Resp(422, {"errors": "domain already exists"}))
        s = _settings(tmp_path, netlify_token="nf_secret")
        res = custom_domain.attach(s, "p1", VALUE)
        assert res.ok is True
        assert res.attached is False
        assert "уже привязан" in res.detail

    def test_a_netlify_refusal_is_not_ok(self, tmp_path, monkeypatch):
        from factory.services.deployer import Deployer

        class _Deployer:
            def netlify_site_id(self, project_id: str) -> str:
                return "site-123"

        monkeypatch.setattr(Deployer, "from_settings", classmethod(lambda cls, s: _Deployer()))
        _fake_httpx(monkeypatch, _Resp(403, {"message": "forbidden"}))
        res = custom_domain.attach(_settings(tmp_path, netlify_token="nf"), "p1", VALUE)
        assert res.ok is False
        assert "Netlify отказал: HTTP 403" in res.detail


class TestDetachAndStatus:
    def test_detach_forgets_the_domain(self, tmp_path, monkeypatch):
        _fake_httpx(monkeypatch, _Resp(201, {}))
        s = _with_vercel(tmp_path)
        custom_domain.attach(s, "p1", VALUE)
        assert custom_domain.detach(s, "p1") is True
        assert custom_domain.url(s, "p1") == ""

    def test_detach_of_an_unknown_project_is_false(self, tmp_path):
        assert custom_domain.detach(_settings(tmp_path), "nope") is False

    def test_status_has_no_secrets(self, tmp_path, monkeypatch):
        _fake_httpx(monkeypatch, _Resp(201, {}))
        s = _with_vercel(tmp_path)
        custom_domain.attach(s, "p1", VALUE)
        view = custom_domain.status(s, "p1")
        assert view["configured"] is True
        assert view["platform"] == "vercel"
        assert view["domain"]["url"] == "https://example.com"
        assert view["project_id"] == "p1"
        raw = json.dumps(view)
        assert "vc_secret_token" not in raw

    def test_status_without_tokens_says_not_configured(self, tmp_path):
        view = custom_domain.status(_settings(tmp_path))
        assert view["configured"] is False
        assert view["platform"] == ""
        assert view["domains"] == {}

    def test_status_of_a_project_without_a_domain_is_honest(self, tmp_path):
        view = custom_domain.status(_settings(tmp_path), "p9")
        assert view["domain"] is None


# ------------------------------------------------------------ адрес продукта


class TestOwnDomainAddress:
    def test_the_own_domain_wins_over_a_live_deploy(self, tmp_path):
        out = share.address(
            tmp_path, "p1", base_url="https://factory.example.com",
            live_url="https://p1.netlify.app", custom_url="https://shop.example.com",
        )
        assert out["url"] == "https://shop.example.com"
        assert out["kind"] == share.KIND_DOMAIN

    def test_an_http_custom_url_is_not_a_public_address(self, tmp_path):
        out = share.address(
            tmp_path, "p1", base_url="https://factory.example.com",
            live_url="https://p1.netlify.app", custom_url="http://shop.example.com",
        )
        assert out["kind"] == share.KIND_LIVE
        assert out["url"] == "https://p1.netlify.app"

    def test_a_javascript_custom_url_is_ignored(self, tmp_path):
        out = share.address(
            tmp_path, "p1", base_url="https://factory.example.com",
            live_url="https://p1.netlify.app", custom_url="javascript:alert(1)",
        )
        assert out["url"] == "https://p1.netlify.app"

    def test_share_data_carries_the_own_domain(self, tmp_path):
        data = share.share_data(
            tmp_path, "p1", base_url="https://factory.example.com",
            title="Кофе", custom_url="https://shop.example.com",
        )
        assert data is not None
        assert data["public_url"] == "https://shop.example.com"
        assert data["kind"] == "domain"


# --------------------------------------------------------------------- веб


@pytest.fixture()
def client(tmp_path, monkeypatch):
    workdir = tmp_path / "projects"
    monkeypatch.setenv("FACTORY_ENV", "test")
    monkeypatch.setenv("FACTORY_LLM_BACKEND", "mock")
    monkeypatch.setenv("FACTORY_WORKDIR_ROOT", str(workdir))
    monkeypatch.setenv("FACTORY_CHECKPOINT_DB_PATH", str(tmp_path / "ckpt.sqlite3"))
    monkeypatch.setenv("FACTORY_GATES_DIR", str(tmp_path / "gates"))
    monkeypatch.setenv("FACTORY_CLICKS_PATH", str(tmp_path / "clicks.json"))
    monkeypatch.setenv("FACTORY_DOMAINS_PATH", str(tmp_path / "domains.json"))
    monkeypatch.setenv("FACTORY_VERCEL_TOKEN", "")
    monkeypatch.setenv("FACTORY_NETLIFY_TOKEN", "")
    monkeypatch.chdir(tmp_path)

    from factory.config import clear_settings_cache

    clear_settings_cache()
    from fastapi.testclient import TestClient

    from factory.web.app import app

    with TestClient(app) as tc:
        yield tc
    clear_settings_cache()


def _product(workdir: Path, project_id: str) -> Path:
    root = workdir / project_id
    root.mkdir(parents=True, exist_ok=True)
    page = root / "index.html"
    page.write_text("<!doctype html><html><body>Кофе</body></html>", encoding="utf-8")
    return page


def _remember(tmp_path: Path, project_id: str, host: str) -> None:
    s = SimpleNamespace(domains_path=tmp_path / "domains.json")
    path = tmp_path / "domains.json"
    path.write_text(
        json.dumps({project_id: {
            "domain": host, "platform": "vercel",
            "dns": custom_domain.dns_records(host, "vercel"),
            "attached_at": "2026-02-03T10:00:00+00:00",
        }}),
        encoding="utf-8",
    )
    assert custom_domain.url(s, project_id) == f"https://{host}"


class TestWebDomain:
    def test_status_of_a_project_without_a_domain(self, client):
        data = client.get("/api/domains/dm-1").json()
        assert data["configured"] is False
        assert data["project_id"] == "dm-1"
        assert data["domain"] is None

    def test_attach_without_tokens_is_a_dry_run_with_dns(self, client):
        resp = client.post(
            "/api/domains",
            json={"project_id": "dm-1", "domain": "shop.example.com", "platform": "vercel"},
        )
        assert resp.status_code == 200
        data = resp.json()
        assert data["dry_run"] is True
        assert data["ok"] is False
        assert data["url"] == "https://shop.example.com"
        assert {row["name"] for row in data["dns"]} == {"@", "www"}

    def test_a_bad_domain_is_answered_honestly(self, client):
        data = client.post(
            "/api/domains", json={"project_id": "dm-1", "domain": "localhost"},
        ).json()
        assert data["ok"] is False
        assert data["dns"] == []

    def test_the_own_domain_becomes_the_public_address(self, client, tmp_path):
        _product(tmp_path / "projects", "dm-1")
        _remember(tmp_path, "dm-1", "shop.example.com")
        data = client.get("/api/share/dm-1").json()
        assert data["public_url"] == "https://shop.example.com"
        assert data["kind"] == "domain"

    def test_the_domain_is_listed_in_the_status(self, client, tmp_path):
        _remember(tmp_path, "dm-1", "shop.example.com")
        data = client.get("/api/domains/dm-1").json()
        assert data["domains"]["dm-1"]["url"] == "https://shop.example.com"

    def test_the_quickstart_status_carries_the_own_domain(self, client, tmp_path):
        _product(tmp_path / "projects", "dm-2")
        _remember(tmp_path, "dm-2", "shop.example.com")
        data = client.get("/api/quickstart/dm-2").json()
        assert data["custom_domain"] == "https://shop.example.com"
        assert data["public_url"] == "https://shop.example.com"

    def test_the_spa_has_the_domain_button(self, client):
        html = client.get("/").text
        assert 'data-action="domain-attach"' in html
        assert 'data-action="github-sync"' in html


# --------------------------------------------------------------------- CLI


def _cli(*args: str):
    from typer.testing import CliRunner

    from factory.cli import app as cli_app
    from factory.config import clear_settings_cache

    clear_settings_cache()
    try:
        return CliRunner().invoke(cli_app, list(args))
    finally:
        clear_settings_cache()


class TestCliDomain:
    def test_status_without_domains_is_honest(self, tmp_path, monkeypatch):
        monkeypatch.chdir(tmp_path)
        result = _cli("domain", "status")
        assert result.exit_code == 0
        assert "Привязанных доменов пока нет" in result.stdout

    def test_attach_without_tokens_prints_the_dns_plan(self, tmp_path, monkeypatch):
        monkeypatch.chdir(tmp_path)
        monkeypatch.setenv("FACTORY_VERCEL_TOKEN", "")
        monkeypatch.setenv("FACTORY_NETLIFY_TOKEN", "")
        result = _cli("domain", "attach", "p1", "shop.example.com", "--platform", "vercel")
        assert result.exit_code == 0
        assert "dry-run" in result.stdout
        assert "A @" in result.stdout
        assert "CNAME www" in result.stdout

    def test_attach_json_is_machine_readable(self, tmp_path, monkeypatch):
        monkeypatch.chdir(tmp_path)
        monkeypatch.setenv("FACTORY_VERCEL_TOKEN", "")
        monkeypatch.setenv("FACTORY_NETLIFY_TOKEN", "")
        result = _cli(
            "domain", "attach", "p1", "shop.example.com", "--platform", "vercel", "--json",
        )
        assert result.exit_code == 0
        assert '"dry_run": true' in result.stdout
        assert '"domain": "shop.example.com"' in result.stdout

    def test_status_json_lists_a_remembered_domain(self, tmp_path, monkeypatch):
        monkeypatch.chdir(tmp_path)
        _remember(tmp_path, "p1", "shop.example.com")
        monkeypatch.setenv("FACTORY_DOMAINS_PATH", str(tmp_path / "domains.json"))
        result = _cli("domain", "status", "--json")
        assert result.exit_code == 0
        assert "https://shop.example.com" in result.stdout
