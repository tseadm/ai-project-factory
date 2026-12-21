"""Бэкенд продукта на хостинге (L32): FastAPI/Flask нельзя отдать статикой.

Продукт с бэкендом раньше уходил на Netlify/Vercel как статика: HTML открывался,
а `/api/...` возвращал 404 — деплой «успешный», продукт нерабочий. Теперь такой
продукт детектируется, получает render.yaml + Procfile и честный отказ, пока не
настроен Render (`FACTORY_RENDER_API_KEY` + публичный git remote).
"""

from __future__ import annotations

import json
import subprocess
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import httpx
import pytest

from factory.config import Settings
from factory.graph.nodes import GraphDeps, reporting_node
from factory.services.deployer import (
    HF_API,
    RENDER_API,
    BackendSpec,
    Deployer,
    hf_dockerfile,
    hf_readme,
    hf_space_host,
    hf_space_push_url,
    project_slug,
    render_public_repo_url,
    render_refusal,
    repo_push_url,
    serverless_adapter,
)
from factory.services.permissions import GateRegistry

# ---------------------------------------------------------------- проекты


def _static_project(root: Path, pid: str = "stat") -> Path:
    proj = root / pid
    proj.mkdir(parents=True, exist_ok=True)
    (proj / "index.html").write_text("<html></html>", encoding="utf-8")
    return proj


def _fastapi_project(root: Path, pid: str = "proj") -> Path:
    proj = root / pid
    (proj / "app").mkdir(parents=True, exist_ok=True)
    (proj / "app" / "__init__.py").write_text("", encoding="utf-8")
    (proj / "app" / "main.py").write_text(
        "from fastapi import FastAPI\n\napp = FastAPI(title='demo')\n", encoding="utf-8"
    )
    (proj / "requirements.txt").write_text("fastapi\nuvicorn\n", encoding="utf-8")
    (proj / "static").mkdir(exist_ok=True)
    (proj / "static" / "index.html").write_text("<html></html>", encoding="utf-8")
    return proj


# ---------------------------------------------------- детект бэкенда


def test_static_project_has_no_backend(tmp_path):
    proj = _static_project(tmp_path / "projects")
    d = Deployer(workdir_root=tmp_path / "projects", deploy_dir=tmp_path / "deploy")
    assert d.detect_backend(proj) is None


def test_fastapi_app_is_detected(tmp_path):
    proj = _fastapi_project(tmp_path / "projects")
    d = Deployer(workdir_root=tmp_path / "projects", deploy_dir=tmp_path / "deploy")
    spec = d.detect_backend(proj)
    assert spec is not None
    assert spec.framework == "fastapi"
    assert spec.entry == "app.main:app"
    assert spec.entry_path == "app/main.py"
    assert spec.start_command == "uvicorn app.main:app --host 0.0.0.0 --port $PORT"


def test_flask_app_uses_gunicorn(tmp_path):
    proj = tmp_path / "projects" / "fl"
    proj.mkdir(parents=True)
    (proj / "server.py").write_text(
        "from flask import Flask\n\napi = Flask(__name__)\n", encoding="utf-8"
    )
    d = Deployer(workdir_root=tmp_path / "projects", deploy_dir=tmp_path / "deploy")
    spec = d.detect_backend(proj)
    assert spec is not None
    assert spec.framework == "flask"
    assert spec.entry == "server:api"
    assert spec.start_command.startswith("gunicorn server:api")


def test_fastapi_inside_tests_is_not_a_backend(tmp_path):
    """Тесты создают `FastAPI()` для TestClient — это не продукт для хостинга."""
    proj = tmp_path / "projects" / "only-tests"
    (proj / "tests").mkdir(parents=True)
    (proj / "tests" / "test_api.py").write_text(
        "from fastapi import FastAPI\n\napp = FastAPI()\n", encoding="utf-8"
    )
    (proj / "index.html").write_text("<html></html>", encoding="utf-8")
    d = Deployer(workdir_root=tmp_path / "projects", deploy_dir=tmp_path / "deploy")
    assert d.detect_backend(proj) is None


def test_backend_in_package_init_is_usable(tmp_path):
    proj = tmp_path / "projects" / "pkg"
    (proj / "backend").mkdir(parents=True)
    (proj / "backend" / "__init__.py").write_text(
        "from fastapi import FastAPI\n\napp = FastAPI()\n", encoding="utf-8"
    )
    d = Deployer(workdir_root=tmp_path / "projects", deploy_dir=tmp_path / "deploy")
    spec = d.detect_backend(proj)
    assert spec is not None
    assert spec.entry == "backend:app"


# ---------------------------------------------------- манифесты


def test_backend_project_gets_render_manifest_and_procfile(tmp_path):
    root = tmp_path / "projects"
    proj = _fastapi_project(root)
    d = Deployer(workdir_root=root, deploy_dir=tmp_path / "deploy")
    res = d.deploy("proj")

    assert res.platform == "render"
    assert res.dry_run and not res.ok
    assert res.reason == "backend_not_hosted"
    assert res.url == ""
    assert res.backend["entry"] == "app.main:app"

    manifest = proj / "render.yaml"
    assert res.manifest_path == str(manifest)
    text = manifest.read_text(encoding="utf-8")
    assert "runtime: python" in text
    assert "plan: free" in text
    assert "startCommand: uvicorn app.main:app --host 0.0.0.0 --port $PORT" in text
    assert "buildCommand: pip install -r requirements.txt" in text
    assert (proj / "Procfile").read_text(encoding="utf-8").startswith(
        "web: uvicorn app.main:app"
    )


def test_backend_product_is_not_sent_to_netlify(tmp_path, monkeypatch):
    """Даже с токеном Netlify продукт с бэкендом не уходит как статика."""
    root = tmp_path / "projects"
    proj = _fastapi_project(root)
    monkeypatch.setattr(
        httpx, "Client",
        lambda *a, **k: (_ for _ in ()).throw(AssertionError("сеть не должна зваться")),
    )
    d = Deployer(
        workdir_root=root, netlify_token="tok", deploy_dir=tmp_path / "deploy"
    )
    res = d.deploy("proj")

    assert res.platform == "render"
    assert not (proj / "netlify.toml").exists()
    assert (proj / "render.yaml").exists()


def test_static_project_still_gets_netlify_manifest(tmp_path):
    root = tmp_path / "projects"
    proj = _static_project(root)
    d = Deployer(workdir_root=root, deploy_dir=tmp_path / "deploy")
    res = d.deploy("stat")
    assert res.platform == "netlify"
    assert res.ok and res.dry_run
    assert (proj / "netlify.toml").exists()
    assert not (proj / "render.yaml").exists()


# ---------------------------------------------------- Render REST API


class _Resp:
    def __init__(self, status_code: int, payload: Any = None):
        self.status_code = status_code
        self._payload = payload
        self.text = json.dumps(payload) if payload is not None else ""

    def json(self) -> Any:
        if self._payload is None:
            raise ValueError("нет JSON")
        return self._payload


class _RenderClient:
    """Двойник httpx.Client: отвечает как Render REST API."""

    calls: list[tuple[str, str, dict]] = []
    existing: list[dict] = []
    fail_get = False
    # (код, тело) — POST /services отвечает отказом Render (L42).
    post_reject: tuple[int, dict] | None = None

    def __init__(self, *args, **kwargs):
        pass

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def get(self, url, params=None, headers=None):
        _RenderClient.calls.append(("GET", url, params or {}))
        if _RenderClient.fail_get:
            raise httpx.ConnectError("render недоступен")
        if url.endswith("/owners"):
            return _Resp(200, [{"owner": {"id": "own-1"}}])
        if url.endswith("/services"):
            return _Resp(200, _RenderClient.existing)
        if f"{RENDER_API}/services/" in url:
            return _Resp(
                200, {"id": "srv-1", "serviceDetails": {"url": "svc1.onrender.com"}}
            )
        return _Resp(404, {"message": "not found"})

    def post(self, url, headers=None, json=None):
        _RenderClient.calls.append(("POST", url, json or {}))
        if url.endswith("/services"):
            if _RenderClient.post_reject:
                code, payload = _RenderClient.post_reject
                return _Resp(code, payload)
            return _Resp(201, {"id": "srv-1", "name": (json or {}).get("name", "")})
        if url.endswith("/deploys"):
            return _Resp(201, {"id": "dep-1"})
        return _Resp(404, {})


@pytest.fixture()
def render_client(monkeypatch):
    _RenderClient.calls = []
    _RenderClient.existing = []
    _RenderClient.fail_get = False
    _RenderClient.post_reject = None
    monkeypatch.setattr(httpx, "Client", _RenderClient)
    monkeypatch.setattr(
        Deployer, "_git_remote",
        staticmethod(lambda project_dir: "https://github.com/owner/proj.git"),
    )
    monkeypatch.setattr(Deployer, "_git_branch", staticmethod(lambda project_dir: "main"))
    return _RenderClient


def test_render_deploy_creates_free_service_and_returns_url(tmp_path, render_client):
    root = tmp_path / "projects"
    _fastapi_project(root)
    d = Deployer(
        workdir_root=root, render_api_key="rnd_tok",
        deploy_dir=tmp_path / "deploy",
    )
    res = d.deploy("proj")

    assert res.ok and not res.dry_run
    assert res.platform == "render"
    assert res.url == "https://svc1.onrender.com"
    created = [c for c in render_client.calls if c[0] == "POST" and c[1].endswith("/services")]
    assert len(created) == 1
    body = created[0][2]
    assert body["type"] == "web_service"
    assert body["repo"] == "https://github.com/owner/proj.git"
    assert body["branch"] == "main"
    details = body["serviceDetails"]
    assert details["plan"] == "free"
    assert details["envSpecificDetails"]["startCommand"] == (
        "uvicorn app.main:app --host 0.0.0.0 --port $PORT"
    )
    assert any(c[1].endswith("/services/srv-1/deploys") for c in render_client.calls)


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        (
            "https://x-access-token:ghp_secret@github.com/owner/proj.git",
            "https://github.com/owner/proj.git",
        ),
        ("https://ghp_secret@github.com/owner/proj.git", "https://github.com/owner/proj.git"),
        ("https://github.com/owner/proj.git", "https://github.com/owner/proj.git"),
        ("git@github.com:owner/proj.git", "git@github.com:owner/proj.git"),
        ("", ""),
    ],
)
def test_public_repo_url_strips_credentials(raw, expected):
    """L41: логин/токен вырезается из URL, форма адреса не меняется."""
    assert Deployer._public_repo_url(raw) == expected


# ------------------------------ per-project публичный репозиторий (L44)


@pytest.mark.parametrize(
    ("template", "project_id", "expected"),
    [
        ("https://github.com/owner/{project}", "real-11", "https://github.com/owner/real-11"),
        ("https://github.com/owner/{project}/", "real-11", "https://github.com/owner/real-11"),
        # Шаблон без плейсхолдера — родительский каталог репозиториев.
        ("https://github.com/owner", "real-11", "https://github.com/owner/real-11"),
        ("https://github.com/owner/", "Real 11", "https://github.com/owner/real-11"),
        ("", "real-11", ""),
    ],
)
def test_public_repo_template_is_per_project(template, project_id, expected):
    """L44: `FACTORY_RENDER_PUBLIC_REPO` разворачивается в отдельный репо проекта."""
    assert render_public_repo_url(template, project_id) == expected


def test_project_slug_matches_render_service_name():
    """Слаг тот же, что у имени сервиса Render: `[a-z0-9-]`, пустое -> `project`."""
    assert project_slug("Real 11!") == "real-11"
    assert project_slug("???") == "project"


@pytest.mark.parametrize(
    ("url", "token", "expected"),
    [
        (
            "https://github.com/owner/real-11",
            "ghp_secret",
            "https://x-access-token:ghp_secret@github.com/owner/real-11",
        ),
        # Креды уже в шаблоне — второй раз не добавляем.
        (
            "https://x-access-token:ghp_secret@github.com/owner/real-11",
            "ghp_secret",
            "https://x-access-token:ghp_secret@github.com/owner/real-11",
        ),
        # SSH-адрес не трогаем: токен в него не вставить.
        ("git@github.com:owner/real-11.git", "ghp_secret", "git@github.com:owner/real-11.git"),
        ("https://github.com/owner/real-11", "", "https://github.com/owner/real-11"),
    ],
)
def test_repo_push_url_adds_token_only_to_https(url, token, expected):
    """L44: токен нужен только на `git push`, Render получает тот же адрес без кредов."""
    assert repo_push_url(url, token) == expected


def test_render_deploy_pushes_branch_to_public_repo(tmp_path, render_client, monkeypatch):
    """L44: с `FACTORY_RENDER_PUBLIC_REPO` ветка продукта едет в публичный репозиторий."""
    pushed: list[tuple[str, str]] = []

    def fake_push(project_dir, push_url, branch):
        pushed.append((push_url, branch))
        return ""

    monkeypatch.setattr(Deployer, "_push_public_repo", staticmethod(fake_push))
    root = tmp_path / "projects"
    _fastapi_project(root)
    d = Deployer(
        workdir_root=root, render_api_key="rnd_tok",
        render_public_repo="https://github.com/owner/{project}",
        render_public_repo_token="ghp_secret",
        deploy_dir=tmp_path / "deploy",
    )
    res = d.deploy("proj")

    assert res.ok and res.platform == "render"
    # Push идёт с токеном в ветку продукта, а Render получает адрес без кредов.
    assert pushed == [("https://x-access-token:ghp_secret@github.com/owner/proj", "main")]
    created = [c for c in render_client.calls if c[0] == "POST" and c[1].endswith("/services")]
    assert created[0][2]["repo"] == "https://github.com/owner/proj"
    assert "ghp_secret" not in json.dumps([c[2] for c in render_client.calls])


def test_public_repo_push_failure_is_named_and_not_sent_to_render(
    tmp_path, render_client, monkeypatch
):
    """L44: push не прошёл -> честная причина и ни одного запроса к Render."""

    def fake_run(args, **kwargs):
        assert args[:2] == ["git", "push"]
        assert "--force" in args
        assert args[3] == "https://x-access-token:ghp_secret@github.com/owner/proj"
        return subprocess.CompletedProcess(
            args, 128, "",
            "fatal: unable to access "
            "'https://x-access-token:ghp_secret@github.com/owner/proj': "
            "The requested URL returned error: 403",
        )

    monkeypatch.setattr("factory.services.deployer.subprocess.run", fake_run)
    root = tmp_path / "projects"
    _fastapi_project(root)
    d = Deployer(
        workdir_root=root, render_api_key="rnd_tok",
        render_public_repo="https://github.com/owner/{project}",
        render_public_repo_token="ghp_secret",
        deploy_dir=tmp_path / "deploy",
    )
    res = d.deploy("proj")

    assert not res.ok
    assert res.platform == "render"
    assert res.reason == "public_repo_push_failed"
    assert "https://github.com/owner/proj" in res.log
    assert "ghp_secret" not in res.log  # токен из текста git вырезан
    assert not [c for c in render_client.calls if c[0] == "POST"]


def test_public_repo_push_failure_falls_back_to_serverless(tmp_path, vercel_client, monkeypatch):
    """L44: публичный репозиторий не принял push -> бэкенд уезжает в serverless (L43)."""

    def fake_push(project_dir, push_url, branch):
        return "fatal: repository not found"

    monkeypatch.setattr(Deployer, "_push_public_repo", staticmethod(fake_push))
    root = tmp_path / "projects"
    _fastapi_project(root)
    d = Deployer(
        workdir_root=root, render_api_key="rnd_tok", vercel_token="vtok",
        render_public_repo="https://github.com/owner/{project}",
        deploy_dir=tmp_path / "deploy",
    )
    res = d.deploy("proj")

    assert res.ok
    assert res.platform == "vercel"
    assert "public_repo_push_failed" in res.log


def test_render_service_is_created_without_token_in_repo(tmp_path, render_client, monkeypatch):
    """L41: токен из remote не уходит в тело `POST /services` и в вызовы Render."""
    root = tmp_path / "projects"
    _fastapi_project(root)
    monkeypatch.setattr(
        Deployer,
        "_git_remote",
        staticmethod(
            lambda project_dir: "https://x-access-token:ghp_secret@github.com/owner/proj.git"
        ),
    )
    d = Deployer(
        workdir_root=root, render_api_key="rnd_tok", deploy_dir=tmp_path / "deploy"
    )
    d.deploy("proj")

    created = [c for c in render_client.calls if c[0] == "POST" and c[1].endswith("/services")]
    assert created, "сервис должен создаваться"
    body = created[0][2]
    assert body["repo"] == "https://github.com/owner/proj.git"
    assert "ghp_secret" not in json.dumps(render_client.calls)


def test_render_deploy_reuses_existing_service(tmp_path, render_client):
    root = tmp_path / "projects"
    _fastapi_project(root)
    render_client.existing = [{"service": {"id": "srv-1", "name": "proj"}}]
    d = Deployer(workdir_root=root, render_api_key="rnd_tok",
                 deploy_dir=tmp_path / "deploy")
    res = d.deploy("proj")

    assert res.ok
    # Второй сервис не создаётся: имя уже наше.
    assert not [c for c in render_client.calls if c[0] == "POST" and c[1].endswith("/services")]
    assert any(c[1].endswith("/deploys") for c in render_client.calls)


def test_render_deploy_uses_explicit_owner_id(tmp_path, render_client):
    root = tmp_path / "projects"
    _fastapi_project(root)
    d = Deployer(
        workdir_root=root, render_api_key="rnd_tok", render_owner_id="own-explicit",
        deploy_dir=tmp_path / "deploy",
    )
    d.deploy("proj")
    assert not [c for c in render_client.calls if c[1].endswith("/owners")]
    found = [c for c in render_client.calls if c[1].endswith("/services") and c[0] == "GET"]
    assert found and all(c[2].get("ownerId") == "own-explicit" for c in found)


def test_render_deploy_without_git_remote_is_honest(tmp_path, monkeypatch):
    root = tmp_path / "projects"
    _fastapi_project(root)
    monkeypatch.setattr(Deployer, "_git_remote", staticmethod(lambda project_dir: ""))
    d = Deployer(workdir_root=root, render_api_key="rnd_tok",
                 deploy_dir=tmp_path / "deploy")
    res = d.deploy("proj")

    assert not res.ok
    assert res.reason == "no_git_remote"
    assert res.url == ""
    assert "git" in res.log


def test_render_network_error_is_reported_not_raised(tmp_path, render_client):
    root = tmp_path / "projects"
    _fastapi_project(root)
    render_client.fail_get = True
    # Владелец задан явно, поэтому сетевой сбой случается на поиске сервиса.
    d = Deployer(workdir_root=root, render_api_key="rnd_tok",
                 render_owner_id="own-1", deploy_dir=tmp_path / "deploy")
    res = d.deploy("proj")

    assert not res.ok
    assert res.platform == "render"
    assert res.reason == "service_failed"
    assert res.url == ""


def test_render_owner_lookup_failure_is_reported_not_raised(tmp_path, render_client):
    root = tmp_path / "projects"
    _fastapi_project(root)
    render_client.fail_get = True
    d = Deployer(workdir_root=root, render_api_key="rnd_tok",
                 deploy_dir=tmp_path / "deploy")
    res = d.deploy("proj")

    assert not res.ok
    assert res.reason == "no_owner"
    assert res.url == ""
    assert "FACTORY_RENDER_OWNER_ID" in res.log


# -------------------------------------------- отказы Render словами владельца (L42)

_BILLING_REFUSAL = {
    "message": (
        "Payment information is required to complete this request. "
        "To add a card, visit https://dashboard.render.com/billing"
    )
}
_UNFETCHABLE_REFUSAL = {
    "message": (
        "passed in repository URL is invalid or unfetchable: "
        "https://github.com/gafuradm/ai-factory-projects.git. Accepted formats are: "
        "https://github.com/{namespace}/{repository}, https://gitlab.com/{namespace}/"
        "{repository}, https://bitbucket.org/{namespace}/{repository}, or "
        "https://cursor.com/codebase/{namespace}/{repository}. You may pass in a branch "
        "in the branch field."
    )
}


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        (json.dumps(_BILLING_REFUSAL), "render_billing_required"),
        (json.dumps(_UNFETCHABLE_REFUSAL), "repo_unfetchable"),
        ('{"message": "name already in use"}', ""),
        ("", ""),
    ],
)
def test_render_refusal_is_classified(text, expected):
    """L42: отказ Render раскладывается на причину, которую не лечит смена имени."""
    assert render_refusal(text) == expected


def _deploy_with_reject(tmp_path, render_client, reject):
    root = tmp_path / "projects"
    _fastapi_project(root)
    render_client.post_reject = reject
    d = Deployer(
        workdir_root=root, render_api_key="rnd_tok", deploy_dir=tmp_path / "deploy",
    )
    return d.deploy("proj"), render_client


def test_render_billing_refusal_is_named_and_not_retried(tmp_path, render_client):
    """L42: 402 «нужна карта» — своя причина, другие имена сервиса не пробуем."""
    res, client = _deploy_with_reject(tmp_path, render_client, (402, _BILLING_REFUSAL))
    posts = [c for c in client.calls if c[0] == "POST" and c[1].endswith("/services")]

    assert not res.ok
    assert res.reason == "render_billing_required"
    assert len(posts) == 1, "перебор имён при 402 бессмысленен"
    assert "карту" in res.log
    assert "dashboard.render.com/billing" in res.log


def test_render_private_repo_refusal_is_named_and_not_retried(tmp_path, render_client):
    """L42: 400 «invalid or unfetchable» — подсказка про GitHub App, один POST."""
    res, client = _deploy_with_reject(
        tmp_path, render_client, (400, _UNFETCHABLE_REFUSAL)
    )
    posts = [c for c in client.calls if c[0] == "POST" and c[1].endswith("/services")]

    assert not res.ok
    assert res.reason == "repo_unfetchable"
    assert len(posts) == 1
    assert "GitHub App" in res.log
    # Текст ответа больше не обрезан до 200 символов: суть («Accepted formats…») видна.
    assert "Accepted formats" in res.log


def test_render_name_conflict_still_tries_the_next_name(tmp_path, render_client):
    """L42: «имя занято» по-прежнему лечится перебором вариантов имени."""
    res, client = _deploy_with_reject(
        tmp_path, render_client, (400, {"message": "name already in use"})
    )
    posts = [c for c in client.calls if c[0] == "POST" and c[1].endswith("/services")]

    assert not res.ok
    assert res.reason == "service_failed"
    assert len(posts) > 1


def test_render_deploy_without_key_never_touches_network(tmp_path, monkeypatch):
    root = tmp_path / "projects"
    _fastapi_project(root)
    monkeypatch.setattr(
        httpx, "Client",
        lambda *a, **k: (_ for _ in ()).throw(AssertionError("сеть не должна зваться")),
    )
    d = Deployer(workdir_root=root, deploy_dir=tmp_path / "deploy")
    res = d.deploy("proj")
    assert res.reason == "backend_not_hosted"


# ---------------------------------------------------- git-факты


def test_git_remote_and_branch_are_read_from_the_repo(tmp_path):
    proj = _static_project(tmp_path / "projects")
    env = {"GIT_CONFIG_GLOBAL": "/dev/null", "GIT_CONFIG_SYSTEM": "/dev/null"}
    subprocess.run(["git", "init", "-b", "trunk"], cwd=proj, check=True,
                   capture_output=True, env={**env, "PATH": "/usr/bin:/bin"})
    subprocess.run(
        ["git", "remote", "add", "origin", "https://github.com/owner/proj.git"],
        cwd=proj, check=True, capture_output=True,
    )
    subprocess.run(
        ["git", "-c", "user.email=t@e.x", "-c", "user.name=t", "commit",
         "--allow-empty", "-m", "init"],
        cwd=proj, check=True, capture_output=True,
    )
    assert Deployer._git_remote(proj) == "https://github.com/owner/proj.git"
    assert Deployer._git_branch(proj) == "trunk"


def test_git_facts_are_empty_without_a_repo(tmp_path):
    proj = _static_project(tmp_path / "projects")
    assert Deployer._git_remote(proj) == ""
    assert Deployer._git_branch(proj) == "main"


# ---------------------------------------------------- отчёт и скор


def test_deploy_result_dict_carries_backend_and_reason(tmp_path):
    root = tmp_path / "projects"
    _fastapi_project(root)
    d = Deployer(workdir_root=root, deploy_dir=tmp_path / "deploy")
    data = d.deploy("proj").as_dict()
    assert data["reason"] == "backend_not_hosted"
    assert data["backend"]["framework"] == "fastapi"
    assert data["platform"] == "render"


def test_backend_not_hosted_is_not_a_deploy_failure_but_is_named(tmp_path):
    """Продукт не онлайн — это сказано в отчёте, но штрафа «деплой не удался» нет:
    причина — отсутствие ключа Render, а не сломанный деплой."""
    settings = Settings(
        env="test",
        llm_backend="mock",
        gates_dir=str(tmp_path / "gates"),
        workdir_root=str(tmp_path / "projects"),
        checkpoint_db_path=str(tmp_path / "ckpt.sqlite3"),
        feedback_enabled=False,
    )
    settings.ensure_dirs()
    from factory.llm import LLMClient
    from factory.services.metrics import MetricsAggregator

    deps = GraphDeps(
        gates=GateRegistry(settings),
        llm=LLMClient(settings),
        router=None,
        reality=None,
        notion=None,
        notify=SimpleNamespace(notify_gate=lambda *a, **k: None),
        workdir_root=str(settings.workdir_root),
        metrics=MetricsAggregator(settings.workdir_root),
    )
    state = {
        "project_id": "p1",
        "task_graph": {"project_id": "p1", "tasks": []},
        "project_state": {"tasks": {}},
        "verification_report": None,
        "deploy_result": {
            "ok": False,
            "platform": "render",
            "dry_run": True,
            "reason": "backend_not_hosted",
            "manifest_path": "/tmp/render.yaml",
            "backend": {"start_command": "uvicorn app.main:app --host 0.0.0.0 --port $PORT"},
        },
    }
    out = reporting_node(state, deps)

    assert "деплой не удался" not in out["quality_score"]["penalties"]
    assert "НЕ выложен" in out["latest_report"]
    assert "FACTORY_RENDER_API_KEY" in out["latest_report"]


def test_real_deploy_failure_still_penalised(tmp_path):
    settings = Settings(
        env="test",
        llm_backend="mock",
        gates_dir=str(tmp_path / "gates"),
        workdir_root=str(tmp_path / "projects"),
        checkpoint_db_path=str(tmp_path / "ckpt.sqlite3"),
        feedback_enabled=False,
    )
    settings.ensure_dirs()
    from factory.llm import LLMClient
    from factory.services.metrics import MetricsAggregator

    deps = GraphDeps(
        gates=GateRegistry(settings),
        llm=LLMClient(settings),
        router=None,
        reality=None,
        notion=None,
        notify=SimpleNamespace(notify_gate=lambda *a, **k: None),
        workdir_root=str(settings.workdir_root),
        metrics=MetricsAggregator(settings.workdir_root),
    )
    state = {
        "project_id": "p1",
        "task_graph": {"project_id": "p1", "tasks": []},
        "project_state": {"tasks": {}},
        "verification_report": None,
        "deploy_result": {"ok": False, "platform": "netlify", "log": "HTTP 500"},
    }
    out = reporting_node(state, deps)
    assert any("деплой не удался" in p for p in out["quality_score"]["penalties"])


# ------------------------------------ бэкенд без карты: serverless Vercel (L43)


class _VercelClient:
    """Двойник httpx.Client: отвечает и как Vercel REST, и как Render REST."""

    calls: list[tuple[str, str, dict]] = []
    # PATCH /v9/projects/* -> коды ответов по порядку (404 = проекта ещё нет).
    patches: list[int] = []
    # readyState деплоя по одному на опрос (GET /v13/deployments/*).
    states: list[str] = []
    alias: str = "proj.vercel.app"
    post_status: int = 200
    # Отказ Render на POST /services: (код, тело) — как в L42.
    render_reject: tuple[int, dict] | None = None

    def __init__(self, *args, **kwargs):
        pass

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def patch(self, url, headers=None, json=None):
        _VercelClient.calls.append(("PATCH", url, json or {}))
        code = _VercelClient.patches.pop(0) if _VercelClient.patches else 200
        payload = {"id": "prj_1"} if code < 300 else {"error": {"message": "not found"}}
        return _Resp(code, payload)

    def post(self, url, headers=None, json=None):
        _VercelClient.calls.append(("POST", url, json or {}))
        if url.startswith(RENDER_API):
            if url.endswith("/services") and _VercelClient.render_reject:
                code, payload = _VercelClient.render_reject
                return _Resp(code, payload)
            return _Resp(201, {"id": "srv-1"})
        if _VercelClient.post_status >= 400:
            return _Resp(_VercelClient.post_status, {"error": {"message": "bad"}})
        return _Resp(200, {"id": "dpl_1", "url": "proj-1.vercel.app"})

    def get(self, url, params=None, headers=None):
        _VercelClient.calls.append(("GET", url, params or {}))
        if url.startswith(RENDER_API):
            if url.endswith("/owners"):
                return _Resp(200, [{"owner": {"id": "own-1"}}])
            if url.endswith("/services"):
                return _Resp(200, [])
            if f"{RENDER_API}/services/" in url:
                return _Resp(
                    200, {"id": "srv-1", "serviceDetails": {"url": "svc1.onrender.com"}}
                )
            return _Resp(404, {})
        state = _VercelClient.states.pop(0) if _VercelClient.states else "READY"
        return _Resp(
            200,
            {
                "id": "dpl_1",
                "readyState": state,
                "alias": [_VercelClient.alias] if state == "READY" else [],
                "url": "proj-1.vercel.app",
            },
        )


@pytest.fixture()
def vercel_client(monkeypatch):
    import factory.services.deployer as deployer_module

    _VercelClient.calls = []
    _VercelClient.patches = []
    _VercelClient.states = []
    _VercelClient.alias = "proj.vercel.app"
    _VercelClient.post_status = 200
    _VercelClient.render_reject = None
    monkeypatch.setattr(httpx, "Client", _VercelClient)
    monkeypatch.setattr(deployer_module, "VERCEL_POLL_SECONDS", 0)
    return _VercelClient


def _calls(kind: str) -> list[tuple[str, str, dict]]:
    return [c for c in _VercelClient.calls if c[0] == kind]


def test_serverless_adapter_chdirs_to_tmp_for_relative_sqlite(tmp_path):
    """Продукт с `sqlite:///./salon.db` получает CWD=/tmp ДО импорта (L43).

    Иначе в serverless (`/var/task` только для чтения) импорт падает
    `unable to open database file` и функция отвечает 500.
    """
    backend = BackendSpec(
        framework="fastapi", entry="app.main:app",
        start_command="uvicorn app.main:app", entry_path="app/main.py",
    )
    proj = _fastapi_project(tmp_path / "projects")
    (proj / "app" / "db.py").write_text(
        'SQLALCHEMY_DATABASE_URL = "sqlite:///./salon.db"\n', encoding="utf-8"
    )
    text = serverless_adapter(backend, proj)
    assert 'os.chdir("/tmp")' in text
    assert text.index("os.chdir") < text.index("from app.main import app")
    assert "sys.path.insert" in text

    (proj / "app" / "db.py").unlink()
    assert "os.chdir" not in serverless_adapter(backend, proj)


def test_backend_without_render_key_goes_to_vercel_serverless(tmp_path, vercel_client):
    """Без карты Render бэкенд всё равно онлайн: одна serverless-функция Vercel."""
    root = tmp_path / "projects"
    proj = _fastapi_project(root)
    d = Deployer(workdir_root=root, vercel_token="vtok", deploy_dir=tmp_path / "deploy")
    res = d.deploy("proj")

    assert res.ok and not res.dry_run
    assert res.platform == "vercel"
    assert res.url == "https://proj.vercel.app"
    assert res.backend["entry"] == "app.main:app"
    assert res.manifest_path == str(proj / "vercel.json")

    adapter = proj / "api" / "index.py"
    assert adapter.is_file()
    assert "from app.main import app" in adapter.read_text(encoding="utf-8")
    manifest = json.loads((proj / "vercel.json").read_text(encoding="utf-8"))
    assert manifest["rewrites"] == [{"source": "/(.*)", "destination": "/api/index"}]

    patch = _calls("PATCH")[0]
    assert patch[1] == "https://api.vercel.com/v9/projects/proj"
    assert patch[2] == {"framework": None, "ssoProtection": None}
    posts = _calls("POST")
    assert len(posts) == 1
    assert "skipAutoDetectionConfirmation=1" in posts[0][1]
    assert posts[0][2]["projectSettings"] == {"framework": None}
    sent = {f["file"] for f in posts[0][2]["files"]}
    assert {"api/index.py", "vercel.json", "app/main.py"} <= sent


def test_new_vercel_project_is_redeployed_after_preset_removal(tmp_path, vercel_client):
    """Свежий проект Vercel создаётся с пресетом `fastapi` -> нужен второй деплой."""
    _VercelClient.patches = [404, 200]
    root = tmp_path / "projects"
    _fastapi_project(root)
    d = Deployer(workdir_root=root, vercel_token="vtok", deploy_dir=tmp_path / "deploy")
    res = d.deploy("proj")

    assert res.ok
    assert len(_calls("PATCH")) == 2
    assert len(_calls("POST")) == 2


def test_any_render_failure_falls_back_to_serverless(tmp_path, vercel_client, monkeypatch):
    """Не только 402/400: сеть/500 у Render тоже не должны оставлять продукт без URL."""
    _VercelClient.render_reject = (500, {"message": "internal error"})
    monkeypatch.setattr(
        Deployer, "_git_remote",
        staticmethod(lambda project_dir: "https://github.com/owner/proj.git"),
    )
    monkeypatch.setattr(Deployer, "_git_branch", staticmethod(lambda project_dir: "main"))
    root = tmp_path / "projects"
    _fastapi_project(root)
    d = Deployer(
        workdir_root=root, render_api_key="rnd_tok", vercel_token="vtok",
        deploy_dir=tmp_path / "deploy",
    )
    res = d.deploy("proj")

    assert res.ok
    assert res.platform == "vercel"
    assert res.url == "https://proj.vercel.app"


def test_serverless_polls_until_ready(tmp_path, vercel_client):
    _VercelClient.states = ["QUEUED", "BUILDING", "READY"]
    root = tmp_path / "projects"
    _fastapi_project(root)
    d = Deployer(workdir_root=root, vercel_token="vtok", deploy_dir=tmp_path / "deploy")
    res = d.deploy("proj")

    assert res.ok
    assert len(_calls("GET")) == 3


@pytest.mark.parametrize(
    "reject",
    [
        (402, {"message": "Payment information is required"}),
        (400, {"message": "Repository URL is invalid or unfetchable"}),
    ],
)
def test_render_refusal_falls_back_to_free_serverless(tmp_path, vercel_client, reject,
                                                     monkeypatch):
    """Render отказал (карта/приватный репо) -> бэкенд уезжает в serverless (L43)."""
    _VercelClient.render_reject = reject
    monkeypatch.setattr(
        Deployer, "_git_remote",
        staticmethod(lambda project_dir: "https://github.com/owner/proj.git"),
    )
    monkeypatch.setattr(Deployer, "_git_branch", staticmethod(lambda project_dir: "main"))
    root = tmp_path / "projects"
    proj = _fastapi_project(root)
    d = Deployer(
        workdir_root=root, render_api_key="rnd_tok", vercel_token="vtok",
        deploy_dir=tmp_path / "deploy",
    )
    res = d.deploy("proj")

    assert res.ok
    assert res.platform == "vercel"
    assert res.url == "https://proj.vercel.app"
    assert "Render отказал (repo_unfetchable" in res.log or (
        "Render отказал (render_billing_required" in res.log
    )
    assert (proj / "api" / "index.py").is_file()


def test_serverless_build_error_is_reported_not_raised(tmp_path, vercel_client):
    _VercelClient.states = ["ERROR"]
    root = tmp_path / "projects"
    _fastapi_project(root)
    d = Deployer(workdir_root=root, vercel_token="vtok", deploy_dir=tmp_path / "deploy")
    res = d.deploy("proj")

    assert not res.ok
    assert res.platform == "vercel"
    assert res.reason == "vercel_build_failed"
    assert "ERROR" in res.log


def test_serverless_post_failure_is_reported_and_not_retried(tmp_path, vercel_client):
    """HTTP-отказ на создании деплоя не лечится повтором (нет смысла деплоить дважды)."""
    _VercelClient.patches = [404]
    _VercelClient.post_status = 403
    root = tmp_path / "projects"
    _fastapi_project(root)
    d = Deployer(workdir_root=root, vercel_token="vtok", deploy_dir=tmp_path / "deploy")
    res = d.deploy("proj")

    assert not res.ok
    assert res.reason == "vercel_build_failed"
    assert "403" in res.log
    assert len(_calls("POST")) == 1


def test_serverless_failure_keeps_render_reason_visible(tmp_path, vercel_client,
                                                        monkeypatch):
    """Не вышло ни там, ни там — в логе оба пути, а не только последний."""
    _VercelClient.render_reject = (402, {"message": "Payment information is required"})
    _VercelClient.post_status = 403
    monkeypatch.setattr(
        Deployer, "_git_remote",
        staticmethod(lambda project_dir: "https://github.com/owner/proj.git"),
    )
    monkeypatch.setattr(Deployer, "_git_branch", staticmethod(lambda project_dir: "main"))
    root = tmp_path / "projects"
    _fastapi_project(root)
    d = Deployer(
        workdir_root=root, render_api_key="rnd_tok", vercel_token="vtok",
        deploy_dir=tmp_path / "deploy",
    )
    res = d.deploy("proj")

    assert not res.ok
    assert res.reason == "vercel_build_failed"
    assert "render_billing_required" in res.log
    assert "serverless Vercel" in res.log


# --------------------------- контейнер без карты: Hugging Face Spaces (L45)


class _HfClient(_VercelClient):
    """Двойник httpx.Client: HF API, а остальное — через родителя (Vercel/Render)."""

    hf_owner: str = "owner"
    hf_orgs: list[str] = []
    hf_whoami_status: int = 200
    # Зарегистрированные Space: id -> {} (нет записи -> GET отдаёт 404).
    hf_spaces: dict[str, dict] = {}
    # Стадия рантайма: одно значение на все опросы ("RUNNING" по умолчанию).
    hf_stages: list[str] = []
    hf_host: str = "owner-proj.hf.space"
    hf_create_status: int = 200

    @classmethod
    def reset(cls) -> None:
        # Сброс и родительских (Vercel/Render) состояний: тесты L43 правят их
        # напрямую, а не через monkeypatch, и «хвост» ломает фолбэк L45.
        _VercelClient.calls = []
        _VercelClient.patches = []
        _VercelClient.states = []
        _VercelClient.alias = "proj.vercel.app"
        _VercelClient.post_status = 200
        _VercelClient.render_reject = None
        cls.hf_owner = "owner"
        cls.hf_orgs = []
        cls.hf_whoami_status = 200
        cls.hf_spaces = {}
        cls.hf_stages = []
        cls.hf_host = "owner-proj.hf.space"
        cls.hf_create_status = 200

    def get(self, url, params=None, headers=None):
        if url == f"{HF_API}/whoami-v2":
            _VercelClient.calls.append(("GET", url, {}))
            if _HfClient.hf_whoami_status >= 400:
                return _Resp(_HfClient.hf_whoami_status, {"error": "Invalid credentials"})
            return _Resp(200, {
                "name": _HfClient.hf_owner,
                "orgs": [{"name": name} for name in _HfClient.hf_orgs],
            })
        if url.startswith(f"{HF_API}/spaces/"):
            _VercelClient.calls.append(("GET", url, {}))
            space_id = url[len(f"{HF_API}/spaces/"):]
            if space_id not in _HfClient.hf_spaces:
                return _Resp(404, {"error": "Space not found"})
            stage = _HfClient.hf_stages[0] if _HfClient.hf_stages else "RUNNING"
            return _Resp(200, {
                "id": space_id,
                "host": _HfClient.hf_host,
                "runtime": {"stage": stage, "message": ""},
            })
        return super().get(url, params=params, headers=headers)

    def post(self, url, headers=None, json=None):
        if url == f"{HF_API}/repos/create":
            _VercelClient.calls.append(("POST", url, json or {}))
            if _HfClient.hf_create_status >= 300:
                payload = {"error": "Repository already exists"}
                if _HfClient.hf_create_status == 402:
                    # Дословный ответ HF бесплатному аккаунту (живой замер 2025-12).
                    payload = {
                        "error": "Static Spaces are free for everyone, but hosting "
                                 "Gradio and Docker Spaces on free cpu-basic requires "
                                 "a PRO subscription.",
                    }
                return _Resp(_HfClient.hf_create_status, payload)
            owner = (json or {}).get("organization") or _HfClient.hf_owner
            _HfClient.hf_spaces[f"{owner}/{(json or {}).get('name', '')}"] = {}
            return _Resp(200, {"url": f"https://huggingface.co/spaces/{owner}/proj"})
        return super().post(url, headers=headers, json=json)


@pytest.fixture()
def hf_client(monkeypatch):
    import factory.services.deployer as deployer_module

    _HfClient.reset()
    monkeypatch.setattr(httpx, "Client", _HfClient)
    # Сборка docker-образа на HF идёт минутами — в тестах ждать нечего.
    monkeypatch.setattr(deployer_module, "HF_SPACE_POLL_SECONDS", 0)
    return _HfClient


def _no_push(monkeypatch) -> list[tuple[str, str]]:
    """Подменить `git push` в Space: вернуть список (push_url, branch)."""
    pushed: list[tuple[str, str]] = []

    def fake_push(project_dir, push_url, branch):
        pushed.append((push_url, branch))
        return ""

    monkeypatch.setattr(Deployer, "_push_hf_space", staticmethod(fake_push))
    return pushed


@pytest.mark.parametrize(
    ("namespace", "space_name", "expected"),
    [
        ("gafuradm", "real-11", "gafuradm-real-11"),
        ("Gafuradm", "real-11", "gafuradm-real-11"),
        # HF не терпит `_` и `.` в поддомене — только дефис и нижний регистр.
        ("my_org", "Real 11", "my-org-real-11"),
        ("org.sub", "proj", "org-sub-proj"),
    ],
)
def test_hf_space_host_is_owner_and_name(namespace, space_name, expected):
    assert hf_space_host(namespace, space_name) == expected


@pytest.mark.parametrize(
    ("token", "expected"),
    [
        ("", "https://huggingface.co/spaces/owner/real-11"),
        ("hf_secret", "https://hf:hf_secret@huggingface.co/spaces/owner/real-11"),
    ],
)
def test_hf_space_push_url_keeps_token_in_userinfo(token, expected):
    """L45: токен нужен только push'у и живёт в userinfo, а не в адресе Space."""
    assert hf_space_push_url("owner/real-11", token) == expected


def test_hf_dockerfile_exposes_space_port_and_keeps_start_command():
    backend = BackendSpec(
        framework="fastapi", entry="app.main:app",
        start_command="uvicorn app.main:app --host 0.0.0.0 --port $PORT",
        entry_path="app/main.py",
    )
    text = hf_dockerfile(backend, has_requirements=True)
    assert "EXPOSE 7860" in text
    assert "ENV PORT=7860" in text
    assert "pip install --no-cache-dir -r requirements.txt" in text
    # `$PORT` раскрывается только в шелле: CMD обязан идти через `sh -c`.
    assert 'CMD ["sh", "-c", "uvicorn app.main:app --host 0.0.0.0 --port $PORT"]' in text

    no_req = hf_dockerfile(backend, has_requirements=False)
    assert "pip install --no-cache-dir fastapi uvicorn[standard]" in no_req
    assert "requirements.txt" not in no_req


def test_hf_readme_puts_its_frontmatter_first_and_drops_the_old_one():
    old = "---\ntitle: old\nsdk: gradio\n---\n\n# real-11\n\nТело README продукта.\n"
    text = hf_readme("real-11", old)
    assert text.startswith("---\ntitle: real-11\n")
    assert "sdk: docker" in text and "app_port: 7860" in text
    assert "sdk: gradio" not in text
    assert "# real-11" in text and "Тело README продукта." in text
    assert text.count("\n---\n") == 1


def test_hf_space_deploy_creates_space_and_returns_url(tmp_path, hf_client, monkeypatch):
    """L45: Space создаётся через API, код уезжает push'ем, URL — hf.space."""
    pushed = _no_push(monkeypatch)
    root = tmp_path / "projects"
    proj = _fastapi_project(root)
    d = Deployer(workdir_root=root, hf_token="hf_secret", deploy_dir=tmp_path / "deploy")
    res = d.deploy("proj")

    assert res.ok and not res.dry_run
    assert res.platform == "huggingface"
    assert res.url == "https://owner-proj.hf.space"
    created = [c for c in hf_client.calls if c[0] == "POST" and c[1].endswith("/repos/create")]
    assert len(created) == 1
    body = created[0][2]
    assert body["type"] == "space" and body["name"] == "proj" and body["sdk"] == "docker"
    # Ни в одном запросе к HF токена нет: он живёт только в push-адресе.
    assert "hf_secret" not in json.dumps([c[2] for c in hf_client.calls], ensure_ascii=False)
    assert pushed and pushed[0][0].endswith("huggingface.co/spaces/owner/proj")
    assert pushed[0][1] == "main"
    assert (proj / "Dockerfile").is_file()
    assert "sdk: docker" in (proj / "README.md").read_text(encoding="utf-8")


def test_hf_space_reuses_existing_space(tmp_path, hf_client, monkeypatch):
    """Space уже есть -> не создаём второй, только перезаливаем код."""
    _no_push(monkeypatch)
    hf_client.hf_spaces["owner/proj"] = {}
    root = tmp_path / "projects"
    _fastapi_project(root)
    d = Deployer(workdir_root=root, hf_token="hf_secret", deploy_dir=tmp_path / "deploy")
    res = d.deploy("proj")

    assert res.ok
    assert not [c for c in hf_client.calls if c[1].endswith("/repos/create")]
    assert "уже был" in res.log


def test_hf_space_keeps_product_dockerfile(tmp_path, hf_client, monkeypatch):
    """Свой Dockerfile продукта не перезаписывается: он уже описывает сборку."""
    _no_push(monkeypatch)
    root = tmp_path / "projects"
    proj = _fastapi_project(root)
    (proj / "Dockerfile").write_text("FROM python:3.12\n", encoding="utf-8")
    d = Deployer(workdir_root=root, hf_token="hf_secret", deploy_dir=tmp_path / "deploy")
    d.deploy("proj")

    assert (proj / "Dockerfile").read_text(encoding="utf-8") == "FROM python:3.12\n"


def test_hf_space_goes_to_organization_when_token_belongs_to_it(tmp_path, hf_client,
                                                                  monkeypatch):
    """Токен организации -> Space создаётся в ней (`organization` в теле запроса)."""
    _no_push(monkeypatch)
    hf_client.hf_owner = "gafuradm"
    hf_client.hf_orgs = ["my-org"]
    hf_client.hf_host = "my-org-proj.hf.space"
    root = tmp_path / "projects"
    _fastapi_project(root)
    d = Deployer(
        workdir_root=root, hf_token="hf_secret", hf_namespace="my-org",
        deploy_dir=tmp_path / "deploy",
    )
    res = d.deploy("proj")

    assert res.ok
    assert res.url == "https://my-org-proj.hf.space"
    body = [c for c in hf_client.calls if c[1].endswith("/repos/create")][0][2]
    assert body["organization"] == "my-org"


def test_hf_token_rejected_is_named_and_token_not_leaked(tmp_path, hf_client, monkeypatch):
    _no_push(monkeypatch)
    hf_client.hf_whoami_status = 401
    root = tmp_path / "projects"
    _fastapi_project(root)
    d = Deployer(workdir_root=root, hf_token="hf_secret", deploy_dir=tmp_path / "deploy")
    res = d.deploy("proj")

    assert not res.ok
    assert res.reason == "hf_token_rejected"
    assert "401" in res.log
    assert "hf_secret" not in res.log


def test_hf_space_push_failure_is_named_and_not_claimed_ok(tmp_path, hf_client, monkeypatch):
    monkeypatch.setattr(
        Deployer, "_push_hf_space",
        staticmethod(lambda project_dir, push_url, branch: "remote: Permission denied"),
    )
    root = tmp_path / "projects"
    _fastapi_project(root)
    d = Deployer(workdir_root=root, hf_token="hf_secret", deploy_dir=tmp_path / "deploy")
    res = d.deploy("proj")

    assert not res.ok
    assert res.reason == "hf_space_push_failed"
    assert "huggingface.co/spaces/owner/proj" in res.log
    assert "hf_secret" not in res.log


def test_hf_space_runtime_error_stops_polling(tmp_path, hf_client, monkeypatch):
    """Поломанная стадия — не ждём 24 опроса: причина сразу в отчёте."""
    _no_push(monkeypatch)
    hf_client.hf_spaces["owner/proj"] = {}
    hf_client.hf_stages = ["RUNTIME_ERROR"]
    root = tmp_path / "projects"
    _fastapi_project(root)
    d = Deployer(workdir_root=root, hf_token="hf_secret", deploy_dir=tmp_path / "deploy")
    res = d.deploy("proj")

    assert not res.ok
    assert res.reason == "hf_space_not_running"
    assert "RUNTIME_ERROR" in res.log
    space_gets = [c for c in hf_client.calls if c[1].startswith(f"{HF_API}/spaces/")]
    assert len(space_gets) == 2  # один GET на «есть ли Space», один — на стадию


def test_hf_docker_space_needs_pro_is_named_and_not_claimed_ok(tmp_path, hf_client,
                                                               monkeypatch):
    """L45, живой замер 2025-12: бесплатный аккаунт HF получает 402 на docker-Space.

    Это не «не удалось создать»: причина называется отдельно (`hf_pro_required`),
    чтобы владелец видел, что дело в подписке HF PRO, а не в токене и не в коде.
    """
    _no_push(monkeypatch)
    hf_client.hf_create_status = 402
    root = tmp_path / "projects"
    _fastapi_project(root)
    d = Deployer(workdir_root=root, hf_token="hf_secret", deploy_dir=tmp_path / "deploy")
    res = d.deploy("proj")

    assert not res.ok
    assert res.reason == "hf_pro_required"
    assert "402" in res.log and "PRO" in res.log
    assert "hf_secret" not in res.log
    # Ни push'а, ни ожидания сборки: Space не создан — идти дальше некуда.
    # GET /spaces/owner/proj ровно один — проверка «Space уже есть», без опроса стадии.
    assert len([c for c in hf_client.calls if c[1].startswith(f"{HF_API}/spaces/owner/")]) == 1
    assert not [c for c in hf_client.calls if c[0] == "POST" and "vercel" in c[1]]


def test_hf_space_failure_falls_back_to_serverless(tmp_path, hf_client, monkeypatch):
    """Space не поднялся -> с токеном Vercel бэкенд всё равно онлайн (L43)."""
    monkeypatch.setattr(
        Deployer, "_push_hf_space",
        staticmethod(lambda project_dir, push_url, branch: "remote: Permission denied"),
    )
    root = tmp_path / "projects"
    _fastapi_project(root)
    d = Deployer(
        workdir_root=root, hf_token="hf_secret", vercel_token="vtok",
        deploy_dir=tmp_path / "deploy",
    )
    res = d.deploy("proj")

    assert res.ok
    assert res.platform == "vercel"
    assert "HF Spaces отказал (hf_space_push_failed)" in res.log
