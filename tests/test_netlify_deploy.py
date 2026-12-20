"""CLI Netlify (v27): сайт резолвится через API, `--site <id>`, `--prod`.

L19: установленный netlify-cli сам по себе не делает деплой фабрики —
  * `--site-name X` КАЖДЫЙ запуск создаёт НОВЫЙ сайт (при занятом имени —
    с случайным суффиксом), поэтому один проект плодил бы сайты;
  * без `--site` CLI в неинтерактивном режиме заводит сайт со случайным именем;
  * `deploy` без `--prod` публикует только draft-URL (живёт недолго);
  * v27 печатает `Production URL: <https://x.netlify.app>`, а старый парсер
    искал метку «Live Draft URL» (её больше нет) и возвращал пустой URL.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from factory.services import deployer as deployer_mod
from factory.services.deployer import Deployer


class _Resp:
    def __init__(self, status_code: int, payload: object):
        self.status_code = status_code
        self._payload = payload
        self.text = json.dumps(payload)

    def json(self):
        return self._payload


class _Client:
    """Двойник httpx.Client: отдаёт заранее заданные ответы GET/POST.

    Очередь ответов: последний элемент повторяется, когда очередь исчерпана.
    """

    def __init__(self, gets: list[_Resp], posts: list[_Resp], calls: list):
        self._gets = list(gets)
        self._posts = list(posts)
        self._calls = calls

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    @staticmethod
    def _next(queue: list[_Resp]) -> _Resp:
        return queue.pop(0) if len(queue) > 1 else queue[0]

    def get(self, url, params=None, headers=None):  # noqa: ANN001, ANN201
        self._calls.append(("GET", url, params))
        return self._next(self._gets)

    def post(self, url, headers=None, json=None):  # noqa: ANN001, ANN201
        self._calls.append(("POST", url, json))
        return self._next(self._posts)


def _install_httpx(monkeypatch, gets: _Resp | list[_Resp],
                   posts: _Resp | list[_Resp]) -> list:
    gets = [gets] if isinstance(gets, _Resp) else list(gets)
    posts = [posts] if isinstance(posts, _Resp) else list(posts)
    calls: list = []
    monkeypatch.setattr(
        deployer_mod.httpx, "Client", lambda *a, **kw: _Client(gets, posts, calls)
    )
    return calls


@pytest.fixture()
def _static_project(tmp_path: Path) -> Path:
    root = tmp_path / "projects"
    proj = root / "real-10"
    proj.mkdir(parents=True, exist_ok=True)
    (proj / "index.html").write_text("<h1>ok</h1>", encoding="utf-8")
    return root


def test_netlify_deploy_uses_site_id_and_prod(tmp_path, monkeypatch, _static_project):
    monkeypatch.setattr(deployer_mod.shutil, "which", lambda name: "/usr/local/bin/netlify")
    _install_httpx(
        monkeypatch,
        _Resp(200, [{"id": "site-abc", "name": "real-10"}]),
        _Resp(201, {"id": "should-not-be-used"}),
    )
    argv: list[str] = []

    class _Done:
        returncode = 0
        stdout = (
            "🚀 Draft URL:   <https://69f0draft--real-10.netlify.app>\n"
            "🔥 Production URL: <https://real-10.netlify.app>\n"
        )
        stderr = ""

    def fake_run(cmd, **kwargs):  # noqa: ANN001, ANN003, ANN202
        argv.extend(cmd)
        return _Done()

    monkeypatch.setattr(deployer_mod.subprocess, "run", fake_run)
    d = Deployer(workdir_root=_static_project, netlify_token="tok",
                 deploy_dir=tmp_path / "deploy")
    res = d.deploy("real-10")

    assert res.ok
    assert res.platform == "netlify"
    assert not res.dry_run
    # Прод-URL, а не draft (он временный)
    assert res.url == "https://real-10.netlify.app"
    assert "--site" in argv
    assert argv[argv.index("--site") + 1] == "site-abc", "деплоим в существующий сайт по id"
    assert "--site-name" not in argv, "--site-name создаёт новый сайт на каждый деплой"
    assert "--prod" in argv, "без --prod публикуется только временный draft"
    assert "--no-build" in argv, "у статики нет сборки — не даём CLI искать build-команду"


def test_netlify_site_is_created_once_when_missing(tmp_path, monkeypatch, _static_project):
    monkeypatch.setattr(deployer_mod.shutil, "which", lambda name: "/usr/local/bin/netlify")
    calls = _install_httpx(
        monkeypatch, _Resp(200, []), _Resp(201, {"id": "site-new"})
    )

    class _Done:
        returncode = 0
        stdout = "🔥 Production URL: <https://real-10.netlify.app>\n"
        stderr = ""

    monkeypatch.setattr(deployer_mod.subprocess, "run", lambda cmd, **kw: _Done())
    d = Deployer(workdir_root=_static_project, netlify_token="tok",
                 deploy_dir=tmp_path / "deploy")
    res = d.deploy("real-10")

    assert res.ok
    assert any(c[0] == "POST" and c[2] == {"name": "real-10"} for c in calls), \
        "сайта нет — создаём его с именем проекта"


def test_netlify_taken_subdomain_falls_back_to_hashed_site_name(tmp_path, monkeypatch,
                                                                 _static_project):
    """`real-10` занят чужим аккаунтом (422 subdomain must be unique) — берём хеш."""
    monkeypatch.setattr(deployer_mod.shutil, "which", lambda name: "/usr/local/bin/netlify")
    calls = _install_httpx(
        monkeypatch,
        _Resp(200, []),
        [_Resp(422, {"errors": {"subdomain": ["must be unique"]}}),
         _Resp(201, {"id": "site-hashed", "name": "real-10-abc123"})],
    )
    argv: list[str] = []

    class _Done:
        returncode = 0
        stdout = "🔥 Production URL: <https://real-10-abc123.netlify.app>\n"
        stderr = ""

    def fake_run(cmd, **kwargs):  # noqa: ANN001, ANN003, ANN202
        argv.extend(cmd)
        return _Done()

    monkeypatch.setattr(deployer_mod.subprocess, "run", fake_run)
    d = Deployer(workdir_root=_static_project, netlify_token="tok",
                 deploy_dir=tmp_path / "deploy")
    res = d.deploy("real-10")

    assert res.ok
    assert res.url == "https://real-10-abc123.netlify.app"
    assert argv[argv.index("--site") + 1] == "site-hashed"
    created = [c[2]["name"] for c in calls if c[0] == "POST"]
    assert created[0] == "real-10"
    assert created[1].startswith("real-10-"), "второе имя — с детерминированным хешем"
    # Кандидаты стабильны между запусками (иначе каждый resume создавал бы сайт заново)
    assert Deployer._netlify_name_candidates("real-10") == \
        Deployer._netlify_name_candidates("real-10")
    assert len(set(Deployer._netlify_name_candidates("real-10"))) == 3


def test_netlify_existing_site_is_reused_without_creating(tmp_path, monkeypatch,
                                                          _static_project):
    monkeypatch.setattr(deployer_mod.shutil, "which", lambda name: "/usr/local/bin/netlify")
    calls = _install_httpx(
        monkeypatch,
        _Resp(200, [{"id": "site-abc", "name": "real-10"}]),
        _Resp(201, {"id": "unused"}),
    )

    class _Done:
        returncode = 0
        stdout = "🔥 Production URL: <https://real-10.netlify.app>\n"
        stderr = ""

    monkeypatch.setattr(deployer_mod.subprocess, "run", lambda cmd, **kw: _Done())
    d = Deployer(workdir_root=_static_project, netlify_token="tok",
                 deploy_dir=tmp_path / "deploy")
    res = d.deploy("real-10")

    assert res.ok
    assert not [c for c in calls if c[0] == "POST"], "сайт уже есть — не создаём второй"


def test_netlify_deploy_fails_when_site_cannot_be_resolved(tmp_path, monkeypatch,
                                                           _static_project):
    monkeypatch.setattr(deployer_mod.shutil, "which", lambda name: "/usr/local/bin/netlify")
    _install_httpx(monkeypatch, _Resp(500, {}), _Resp(500, {"message": "nope"}))

    def boom(cmd, **kwargs):  # noqa: ANN001, ANN003, ANN202
        raise AssertionError("CLI не должен запускаться без сайта")

    monkeypatch.setattr(deployer_mod.subprocess, "run", boom)
    d = Deployer(workdir_root=_static_project, netlify_token="tok",
                 deploy_dir=tmp_path / "deploy")
    res = d.deploy("real-10")

    assert not res.ok
    assert "сайт" in res.log


def test_netlify_deploy_serves_nested_entrypoint(tmp_path, monkeypatch):
    """real-10: index.html лежит в static/ — корень сайта отдал бы 404."""
    monkeypatch.setattr(deployer_mod.shutil, "which", lambda name: "/usr/local/bin/netlify")
    _install_httpx(
        monkeypatch,
        _Resp(200, [{"id": "site-abc", "name": "real-10"}]),
        _Resp(201, {"id": "unused"}),
    )
    root = tmp_path / "projects"
    proj = root / "real-10"
    (proj / "static").mkdir(parents=True)
    (proj / "static" / "index.html").write_text("<h1>ok</h1>", encoding="utf-8")
    argv: list[str] = []
    cwd: list[str] = []

    class _Done:
        returncode = 0
        stdout = "🔥 Production URL: <https://real-10.netlify.app>\n"
        stderr = ""

    def fake_run(cmd, **kwargs):  # noqa: ANN001, ANN003, ANN202
        argv.extend(cmd)
        cwd.append(str(kwargs.get("cwd", "")))
        return _Done()

    monkeypatch.setattr(deployer_mod.subprocess, "run", fake_run)
    d = Deployer(workdir_root=root, netlify_token="tok", deploy_dir=tmp_path / "deploy")
    res = d.deploy("real-10")

    assert res.ok
    assert argv[argv.index("--dir") + 1] == "static", \
        "--dir относительный: CLI склеивает его с cwd (абсолютный давал <project>/<abs>)"
    assert cwd == [str(proj)], "CLI должен читать netlify.toml проекта, а не корня репозитория"
    manifest = (proj / "netlify.toml").read_text(encoding="utf-8")
    assert 'publish = "static"' in manifest


def test_netlify_manifest_publish_is_dot_without_nested_entrypoint(tmp_path):
    proj = tmp_path / "flat"
    proj.mkdir()
    (proj / "index.html").write_text("<h1>ok</h1>", encoding="utf-8")
    d = Deployer(workdir_root=tmp_path, deploy_dir=tmp_path / "deploy")
    assert d._netlify_publish_dir(proj) == proj
    assert 'publish = "."' in d._write_manifest(proj, "netlify").read_text(encoding="utf-8")


def test_extract_netlify_url_prefers_production_and_strips_brackets():
    text = (
        "🚀 Draft URL:        <https://69f0draft--real-10.netlify.app>\n"
        "🔥 Production URL:   <https://real-10.netlify.app>\n"
    )
    assert Deployer._extract_netlify_url(text) == "https://real-10.netlify.app"


def test_extract_netlify_url_falls_back_to_any_netlify_app_domain():
    text = "Uploading... done\nLive at https://real-10.netlify.app deployed\n"
    assert Deployer._extract_netlify_url(text) == "https://real-10.netlify.app"
    assert Deployer._extract_netlify_url("ничего полезного") == ""
