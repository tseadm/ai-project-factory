"""L90: GitHub sync продукта — репозиторий одной командой и push ветки.

Раньше код продукта уезжал в GitHub только через `FACTORY_GIT_REMOTE_URL`:
репозиторий должен был существовать заранее, а токен — быть вшит в адрес
руками. Здесь фабрика сама находит или заводит репозиторий через GitHub API
(`github_token` со scope `repo`) и пушит ветку `main`.

Проверяется:

* `normalize`-часть: имя репозитория из `project_id`, адрес push без токена и
  с токеном (`x-access-token`), заголовки API — токен только в них;
* `whoami` / `owner_for` — владелец из настроек главнее `GET /user`;
* `ensure_repo` — есть (не создаём) → создаём (404) → «уже есть» (422) → отказ
  площадки; свой аккаунт (`/user/repos`) против организации (`/orgs/…/repos`);
* `sync` — без токена честный пропуск без сети и без git; успех идёт через
  `GitService` (init → remote → push) и отдаёт repo/html_url/sha/branch;
  ошибка push — честный `ok=False`, а не «молча уехало»;
* `status` — без секретов: только SET/EMPTY;
* веб: `/api/github/status` и `POST /api/github/sync`, плохой `project_id` → 400;
* SPA: кнопка `data-action="github-sync"` на месте.
"""

from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from factory.services import github_sync
from factory.services.git_service import GitError


def _settings(tmp_path: Path, **over: object) -> SimpleNamespace:
    base: dict[str, object] = {
        "github_token": "",
        "github_owner": "",
        "github_private": True,
        "workdir_root": tmp_path / "projects",
    }
    base.update(over)
    return SimpleNamespace(**base)


def _with_token(tmp_path: Path, **over: object) -> SimpleNamespace:
    return _settings(tmp_path, github_token="ghp_secret_token", **over)


class _Resp:
    def __init__(self, status_code: int, payload: object = None):
        self.status_code = status_code
        self._payload = {} if payload is None else payload
        self.text = json.dumps(self._payload)

    def json(self):
        return self._payload


class _Client:
    """Двойник httpx.Client: отвечает по маршрутам и пишет все вызовы."""

    def __init__(self, routes: list[tuple[str, str, _Resp]], calls: list[tuple[str, str]]):
        self._routes = routes
        self._calls = calls

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def _pick(self, method: str, url: str) -> _Resp:
        self._calls.append((method, url))
        for m, suffix, resp in self._routes:
            if m == method and url.endswith(suffix):
                return resp
        return _Resp(404, {"message": "Not Found"})

    def get(self, url, params=None, headers=None):  # noqa: ANN001, ANN201
        return self._pick("GET", url)

    def post(self, url, headers=None, json=None):  # noqa: ANN001, ANN201
        return self._pick("POST", url)


def _fake_httpx(monkeypatch, routes: list[tuple[str, str, _Resp]]) -> list[tuple[str, str]]:
    calls: list[tuple[str, str]] = []
    monkeypatch.setattr(
        github_sync.httpx, "Client", lambda *a, **kw: _Client(routes, calls),
    )
    return calls


class _FakeGit:
    def __init__(self, workdir, *, is_repo=False, push_error=None, sha="abcdef1234"):
        self.workdir = workdir
        self.repo = is_repo
        self.calls: list[object] = []
        self._push_error = push_error
        self._sha = sha

    def is_repo(self) -> bool:
        return self.repo

    def init(self) -> None:
        self.calls.append("init")
        self.repo = True

    def set_remote(self, url: str, name: str = "origin") -> None:
        self.calls.append(("remote", url))

    def push(self, branch: str = "main", remote: str = "origin", set_upstream: bool = True) -> str:
        self.calls.append(("push", branch))
        if self._push_error is not None:
            raise self._push_error
        return "pushed"

    def head_sha(self) -> str:
        return self._sha


# ------------------------------------------------------------------ настройки


class TestSettings:
    def test_without_token_the_sync_is_off(self, tmp_path):
        s = _settings(tmp_path)
        assert github_sync.configured(s) is False
        assert github_sync.token(s) == ""

    def test_token_is_configured(self, tmp_path):
        assert github_sync.configured(_with_token(tmp_path)) is True

    def test_private_by_default_keeps_the_product_code_private(self, tmp_path):
        assert github_sync.private_default(_settings(tmp_path)) is True
        assert github_sync.private_default(_with_token(tmp_path, github_private=False)) is False

    def test_owner_setting_is_used_when_present(self, tmp_path):
        assert github_sync.owner_setting(_with_token(tmp_path, github_owner="acme")) == "acme"

    def test_repo_name_is_the_project_slug(self):
        assert github_sync.repo_name("Real-11") == "real-11"
        assert github_sync.repo_name("qs-5e19fb9f") == "qs-5e19fb9f"

    def test_status_never_leaks_the_token(self, tmp_path):
        view = github_sync.status(_with_token(tmp_path))
        assert view["configured"] is True
        assert view["token"] == "SET"
        assert "ghp_secret_token" not in json.dumps(view)

    def test_status_of_empty_settings_says_empty(self, tmp_path):
        view = github_sync.status(_settings(tmp_path))
        assert view["configured"] is False
        assert view["token"] == "EMPTY"


class TestUrls:
    def test_push_url_without_token_is_plain_https(self):
        url = github_sync.repo_push_url("octo", "real-11")
        assert url == "https://github.com/octo/real-11.git"
        assert "x-access-token" not in url

    def test_push_url_carries_the_token_for_git(self):
        url = github_sync.repo_push_url("octo", "real-11", "ghp_secret_token")
        assert url.startswith("https://x-access-token:ghp_secret_token@github.com/")
        assert url.endswith("/octo/real-11.git")

    def test_html_url_is_for_a_human(self):
        assert github_sync.repo_html_url("octo", "real-11") == "https://github.com/octo/real-11"

    def test_api_headers_carry_the_bearer_token(self, tmp_path):
        headers = github_sync.api_headers(_with_token(tmp_path))
        assert headers["Authorization"] == "Bearer ghp_secret_token"
        assert headers["Accept"] == "application/vnd.github+json"


# ------------------------------------------------------------------ владелец


class TestOwner:
    def test_whoami_without_a_token_never_touches_the_network(self, tmp_path, monkeypatch):
        def boom(*a, **kw):
            raise AssertionError("сеть без токена")

        monkeypatch.setattr(github_sync.httpx, "Client", boom)
        assert github_sync.whoami(_settings(tmp_path)) == ""

    def test_whoami_returns_the_login(self, tmp_path, monkeypatch):
        _fake_httpx(monkeypatch, [("GET", "/user", _Resp(200, {"login": "octo"}))])
        assert github_sync.whoami(_with_token(tmp_path)) == "octo"

    def test_whoami_is_empty_on_a_refusal(self, tmp_path, monkeypatch):
        _fake_httpx(monkeypatch, [("GET", "/user", _Resp(401, {"message": "Bad credentials"}))])
        assert github_sync.whoami(_with_token(tmp_path)) == ""

    def test_the_owner_setting_wins_over_whoami(self, tmp_path, monkeypatch):
        def boom(*a, **kw):
            raise AssertionError("GET /user не нужен, если владелец задан")

        monkeypatch.setattr(github_sync.httpx, "Client", boom)
        s = _with_token(tmp_path, github_owner="acme")
        assert github_sync.owner_for(s) == "acme"


# ------------------------------------------------------------------ репозиторий


class TestEnsureRepo:
    def test_without_a_token_the_step_is_skipped_without_network(self, tmp_path, monkeypatch):
        def boom(*a, **kw):
            raise AssertionError("сеть без токена")

        monkeypatch.setattr(github_sync.httpx, "Client", boom)
        out = github_sync.ensure_repo(_settings(tmp_path), "real-11")
        assert out["ok"] is False
        assert out["skipped"] is True
        assert "FACTORY_GITHUB_TOKEN" in out["detail"]

    def test_an_existing_repo_is_not_created_again(self, tmp_path, monkeypatch):
        routes = [
            ("GET", "/user", _Resp(200, {"login": "octo"})),
            ("GET", "/repos/octo/real-11", _Resp(200, {"html_url": "https://github.com/octo/real-11"})),
        ]
        calls = _fake_httpx(monkeypatch, routes)
        out = github_sync.ensure_repo(_with_token(tmp_path), "real-11")
        assert out["ok"] is True
        assert out["created"] is False
        assert out["full_name"] == "octo/real-11"
        assert out["html_url"] == "https://github.com/octo/real-11"
        assert [m for m, _ in calls] == ["GET", "GET"]

    def test_a_missing_repo_is_created_on_the_user_account(self, tmp_path, monkeypatch):
        routes = [
            ("GET", "/user", _Resp(200, {"login": "octo"})),
            ("GET", "/repos/octo/real-11", _Resp(404, {"message": "Not Found"})),
            ("POST", "/user/repos", _Resp(201, {"html_url": "https://github.com/octo/real-11"})),
        ]
        calls = _fake_httpx(monkeypatch, routes)
        out = github_sync.ensure_repo(_with_token(tmp_path), "real-11")
        assert out["ok"] is True
        assert out["created"] is True
        assert calls[-1] == ("POST", f"{github_sync.GITHUB_API}/user/repos")

    def test_a_missing_repo_in_an_org_is_created_under_the_org(self, tmp_path, monkeypatch):
        routes = [
            ("GET", "/user", _Resp(200, {"login": "octo"})),
            ("GET", "/repos/acme/real-11", _Resp(404, {"message": "Not Found"})),
            ("POST", "/orgs/acme/repos", _Resp(201, {"html_url": "https://github.com/acme/real-11"})),
        ]
        calls = _fake_httpx(monkeypatch, routes)
        s = _with_token(tmp_path, github_owner="acme")
        out = github_sync.ensure_repo(s, "real-11")
        assert out["ok"] is True
        assert out["full_name"] == "acme/real-11"
        assert calls[-1] == ("POST", f"{github_sync.GITHUB_API}/orgs/acme/repos")

    def test_name_already_exists_is_not_a_failure(self, tmp_path, monkeypatch):
        routes = [
            ("GET", "/user", _Resp(200, {"login": "octo"})),
            ("GET", "/repos/octo/real-11", _Resp(404, {"message": "Not Found"})),
            ("POST", "/user/repos", _Resp(422, {"message": "name already exists on this account"})),
        ]
        _fake_httpx(monkeypatch, routes)
        out = github_sync.ensure_repo(_with_token(tmp_path), "real-11")
        assert out["ok"] is True
        assert out["created"] is False
        assert out["html_url"] == "https://github.com/octo/real-11"

    def test_a_refusal_is_honest(self, tmp_path, monkeypatch):
        routes = [
            ("GET", "/user", _Resp(200, {"login": "octo"})),
            ("GET", "/repos/octo/real-11", _Resp(404, {"message": "Not Found"})),
            ("POST", "/user/repos", _Resp(500, {"message": "boom"})),
        ]
        _fake_httpx(monkeypatch, routes)
        out = github_sync.ensure_repo(_with_token(tmp_path), "real-11")
        assert out["ok"] is False
        assert "HTTP 500" in out["detail"]

    def test_without_an_owner_and_without_user_the_repo_is_not_invented(
        self, tmp_path, monkeypatch,
    ):
        _fake_httpx(monkeypatch, [("GET", "/user", _Resp(401, {"message": "Bad credentials"}))])
        out = github_sync.ensure_repo(_with_token(tmp_path), "real-11")
        assert out["ok"] is False
        assert "FACTORY_GITHUB_OWNER" in out["detail"]

    def test_the_network_error_is_not_a_crash(self, tmp_path, monkeypatch):
        def boom(*a, **kw):
            raise github_sync.httpx.ConnectError("нет сети")

        monkeypatch.setattr(github_sync.httpx, "Client", boom)
        settings = _with_token(tmp_path, github_owner="octo")
        out = github_sync.ensure_repo(settings, "real-11")
        assert out["ok"] is False
        assert "недоступен" in out["detail"]

    def test_a_dead_network_without_an_owner_still_says_what_to_set(
        self, tmp_path, monkeypatch,
    ):
        def boom(*a, **kw):
            raise github_sync.httpx.ConnectError("нет сети")

        monkeypatch.setattr(github_sync.httpx, "Client", boom)
        out = github_sync.ensure_repo(_with_token(tmp_path), "real-11")
        assert out["ok"] is False
        assert "FACTORY_GITHUB_OWNER" in out["detail"]


# ------------------------------------------------------------------ sync


class TestSync:
    def test_without_a_token_nothing_is_pushed(self, tmp_path, monkeypatch):
        def boom(*a, **kw):
            raise AssertionError("без токена сеть не нужна")

        monkeypatch.setattr(github_sync, "GitService", boom)
        monkeypatch.setattr(github_sync.httpx, "Client", boom)
        res = github_sync.sync(_settings(tmp_path), tmp_path / "p1", "p1")
        assert res.ok is False
        assert res.skipped is True
        assert res.as_line().startswith("github: пропущено")

    def test_a_fresh_product_is_committed_and_pushed(self, tmp_path, monkeypatch):
        routes = [
            ("GET", "/user", _Resp(200, {"login": "octo"})),
            ("GET", "/repos/octo/p1", _Resp(404, {"message": "Not Found"})),
            ("POST", "/user/repos", _Resp(201, {"html_url": "https://github.com/octo/p1"})),
        ]
        _fake_httpx(monkeypatch, routes)
        fake = _FakeGit(tmp_path / "p1", is_repo=False)
        monkeypatch.setattr(github_sync, "GitService", lambda workdir: fake)
        res = github_sync.sync(_with_token(tmp_path), tmp_path / "p1", "p1")
        assert res.ok is True
        assert res.created is True
        assert res.repo == "octo/p1"
        assert res.html_url == "https://github.com/octo/p1"
        assert res.branch == "main"
        assert res.sha == "abcdef1234"
        assert fake.calls[0] == "init"
        assert fake.calls[1][0] == "remote"
        assert fake.calls[2] == ("push", "main")
        # Токен уходит в remote, но не возвращается в результат.
        assert "ghp_secret_token" in fake.calls[1][1]
        assert "ghp_secret_token" not in json.dumps(res.as_dict())

    def test_an_existing_repo_gets_a_new_commit(self, tmp_path, monkeypatch):
        routes = [
            ("GET", "/user", _Resp(200, {"login": "octo"})),
            ("GET", "/repos/octo/p1", _Resp(200, {"html_url": "https://github.com/octo/p1"})),
        ]
        _fake_httpx(monkeypatch, routes)
        fake = _FakeGit(tmp_path / "p1", is_repo=True)
        monkeypatch.setattr(github_sync, "GitService", lambda workdir: fake)
        res = github_sync.sync(_with_token(tmp_path), tmp_path / "p1", "p1")
        assert res.ok is True
        assert res.created is False
        assert "init" not in fake.calls
        assert ("push", "main") in fake.calls

    def test_a_push_error_is_reported_not_hidden(self, tmp_path, monkeypatch):
        routes = [
            ("GET", "/user", _Resp(200, {"login": "octo"})),
            ("GET", "/repos/octo/p1", _Resp(200, {"html_url": "https://github.com/octo/p1"})),
        ]
        _fake_httpx(monkeypatch, routes)
        fake = _FakeGit(tmp_path / "p1", is_repo=True, push_error=GitError("нет прав"))
        monkeypatch.setattr(github_sync, "GitService", lambda workdir: fake)
        res = github_sync.sync(_with_token(tmp_path), tmp_path / "p1", "p1")
        assert res.ok is False
        assert "push не выполнен" in res.detail
        assert res.as_line().startswith("github: не вышло")

    def test_a_custom_name_and_branch_are_respected(self, tmp_path, monkeypatch):
        routes = [
            ("GET", "/user", _Resp(200, {"login": "octo"})),
            ("GET", "/repos/octo/coffee", _Resp(200, {"html_url": "https://github.com/octo/coffee"})),
        ]
        calls = _fake_httpx(monkeypatch, routes)
        fake = _FakeGit(tmp_path / "p1", is_repo=True)
        monkeypatch.setattr(github_sync, "GitService", lambda workdir: fake)
        res = github_sync.sync(
            _with_token(tmp_path), tmp_path / "p1", "p1", name="coffee", branch="prod",
        )
        assert res.ok is True
        assert res.repo == "octo/coffee"
        assert ("push", "prod") in fake.calls
        assert any("/repos/octo/coffee" in url for _, url in calls)

    def test_a_repo_name_comes_from_the_project_id_by_default(self, tmp_path, monkeypatch):
        routes = [
            ("GET", "/user", _Resp(200, {"login": "octo"})),
            ("GET", "/repos/octo/real-11", _Resp(200, {"html_url": "https://github.com/octo/real-11"})),
        ]
        _fake_httpx(monkeypatch, routes)
        fake = _FakeGit(tmp_path / "Real-11", is_repo=True)
        monkeypatch.setattr(github_sync, "GitService", lambda workdir: fake)
        res = github_sync.sync(_with_token(tmp_path), tmp_path / "Real-11", "Real-11")
        assert res.ok is True
        assert res.repo == "octo/real-11"


# ------------------------------------------------------------------ веб


@pytest.fixture()
def client(tmp_path, monkeypatch):
    monkeypatch.setenv("FACTORY_ENV", "test")
    monkeypatch.setenv("FACTORY_LLM_BACKEND", "mock")
    monkeypatch.setenv("FACTORY_WORKDIR_ROOT", str(tmp_path / "projects"))
    monkeypatch.setenv("FACTORY_CHECKPOINT_DB_PATH", str(tmp_path / "ckpt.sqlite3"))
    monkeypatch.setenv("FACTORY_GATES_DIR", str(tmp_path / "gates"))
    monkeypatch.setenv("FACTORY_CLICKS_PATH", str(tmp_path / "clicks.json"))
    monkeypatch.setenv("FACTORY_DOMAINS_PATH", str(tmp_path / "domains.json"))
    monkeypatch.setenv("FACTORY_GITHUB_TOKEN", "")
    monkeypatch.chdir(tmp_path)

    from factory.config import clear_settings_cache

    clear_settings_cache()
    from fastapi.testclient import TestClient

    from factory.web.app import app

    with TestClient(app) as tc:
        yield tc
    clear_settings_cache()


class TestWebGithub:
    def test_the_status_endpoint_tells_the_truth(self, client):
        resp = client.get("/api/github/status")
        assert resp.status_code == 200
        assert resp.json()["configured"] is False
        assert resp.json()["token"] == "EMPTY"

    def test_the_sync_endpoint_skips_without_a_token(self, client):
        resp = client.post("/api/github/sync", json={"project_id": "qs-1"})
        assert resp.status_code == 200
        data = resp.json()
        assert data["ok"] is False
        assert data["skipped"] is True
        assert "FACTORY_GITHUB_TOKEN" in data["detail"]

    def test_a_bad_project_id_is_refused(self, client):
        resp = client.post("/api/github/sync", json={"project_id": "../etc"})
        assert resp.status_code == 400

    def test_the_spa_has_the_github_button(self):
        spa = Path("src/factory/web/static/index.html").read_text(encoding="utf-8")
        assert 'data-action="github-sync"' in spa
        assert "/api/github/sync" in spa
