"""Инфраструктура из коробки (L72): БД, ключи и секреты — часть продукта.

До L72 продукт-«приложение» уезжал в свет без доступов: базу, ключи API и
авторизацию владелец заводил руками отдельным шагом, поэтому после релиза
продукт не мог ни завести пользователя, ни сохранить данные (SQLite в
контейнере исчезает вместе с инстансом).

Здесь фиксируем контур целиком:

  * требования к инфраструктуре считаются детерминированно по идее
    (витрине — ничего, приложению — `DATABASE_URL`/ключи Supabase, роли и
    доступ добавляют серверный ключ) и уходят в промпт архитектора;
  * провижининг Supabase Management API: создать/найти проект, прочитать ключи,
    собрать строку подключения — и честный отказ вместо исключения;
  * идемпотентность: повторный деплой не заводит вторую базу и не ходит в сеть;
  * секреты не текут: `as_dict()`/лог/`infra.json` — без пароля и ключей,
    значения живут только в `data/infra/<id>.json` (права 600, вне git);
  * деплой бэкенда отдаёт переменные продукту на хостинге (Render `envVars`),
    а без ключей Supabase продукт остаётся на своей SQLite.
"""

from __future__ import annotations

import json
import stat
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import httpx
import pytest

from factory.agents.planner import PlanningCouncil
from factory.domain.idea import Idea, RevenueEstimate
from factory.services import infra_provision
from factory.services.deployer import RENDER_API, Deployer
from factory.services.infra_provision import (
    REQUIRED_VARS,
    SERVICE_KEY_VAR,
    InfraResult,
    ensure,
    missing,
    plan_line,
    project_name,
    provision,
    requirements,
    secrets_path,
    status,
    stored_env,
)

SUPABASE = infra_provision.SUPABASE_API

# ------------------------------------------------------------------ helpers


def _settings(**over: Any) -> SimpleNamespace:
    """Настройки провижининга так, как их видит `infra_provision`."""
    base: dict[str, Any] = {
        "supabase_access_token": "sbp_tok",
        "supabase_org_id": "org-1",
        "supabase_region": "eu-central-1",
        "supabase_db_pass": "",
        "infra_path": None,
    }
    base.update(over)
    return SimpleNamespace(**base)


def _idea(title: str, description: str, features: list[str]) -> Idea:
    return Idea(
        title=title,
        description=description,
        target_market="Малый бизнес",
        revenue_estimate_monthly_usd=RevenueEstimate(low=100, mid=500, high=2000),
        effort_estimate_days=10,
        competition_score=0.3,
        confidence=0.7,
        core_features=features,
    )


def _landing_idea() -> Idea:
    """Витрина: база и доступы ей не нужны."""
    return _idea(
        "Лендинг кофейни «Утро»",
        "Одностраничная витрина: меню, часы работы и карта проезда",
        ["меню", "часы работы", "карта проезда"],
    )


def _app_idea(roles: bool = False) -> Idea:
    """Приложение уровня real-11: запись, напоминания, оплата, дашборд."""
    features = [
        "онлайн-запись клиентов",
        "напоминания в мессенджерах",
        "оплата онлайн",
        "дашборд мастера",
    ]
    if roles:
        features.append("роли и права доступа: администратор, мастер, клиент")
    return _idea(
        "BarberFlow AI: автоматизация записи и напоминаний для барбершопов",
        "SaaS-платформа с онлайн-записью, напоминаниями, оплатой и базой клиентов",
        features,
    )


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


def _static_project(root: Path, pid: str = "stat") -> Path:
    proj = root / pid
    proj.mkdir(parents=True, exist_ok=True)
    (proj / "index.html").write_text("<html></html>", encoding="utf-8")
    return proj


# ------------------------------------------------------- двойник HTTP (Supabase)


class _Resp:
    def __init__(self, status_code: int, payload: Any = None):
        self.status_code = status_code
        self._payload = payload
        self.text = json.dumps(payload) if payload is not None else ""

    def json(self) -> Any:
        if self._payload is None:
            raise ValueError("нет JSON")
        return self._payload


class _SupabaseClient:
    """Двойник httpx.Client: отвечает как Supabase Management API."""

    calls: list[tuple[str, str, dict]] = []
    projects: list[dict] = []
    keys: list[dict] = [
        {"name": "anon", "api_key": "anon-key-1"},
        {"name": "service_role", "api_key": "service-key-1"},
    ]
    created: dict = {
        "id": "ref42",
        "name": "factory-proj",
        "database": {
            "host": "db.ref42.supabase.co",
            "port": 5432,
            "user_name": "postgres",
            "db_name": "postgres",
        },
    }
    fail_get = False
    # (код, тело) — POST /projects отвечает отказом Supabase.
    post_reject: tuple[int, dict] | None = None

    def __init__(self, *args, **kwargs):
        pass

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def get(self, url, params=None, headers=None):
        _SupabaseClient.calls.append(("GET", url, params or {}))
        if _SupabaseClient.fail_get:
            raise httpx.ConnectError("supabase недоступен")
        if url.endswith("/projects"):
            return _Resp(200, _SupabaseClient.projects)
        if url.endswith("/api-keys"):
            return _Resp(200, _SupabaseClient.keys)
        return _Resp(404, {"message": "not found"})

    def post(self, url, headers=None, json=None):
        _SupabaseClient.calls.append(("POST", url, json or {}))
        if url.endswith("/projects"):
            if _SupabaseClient.post_reject:
                code, payload = _SupabaseClient.post_reject
                return _Resp(code, payload)
            created = dict(_SupabaseClient.created)
            created["name"] = (json or {}).get("name", created.get("name", ""))
            return _Resp(201, created)
        return _Resp(404, {})


@pytest.fixture()
def supabase_client(monkeypatch):
    _SupabaseClient.calls = []
    _SupabaseClient.projects = []
    _SupabaseClient.keys = [
        {"name": "anon", "api_key": "anon-key-1"},
        {"name": "service_role", "api_key": "service-key-1"},
    ]
    _SupabaseClient.created = {
        "id": "ref42",
        "name": "factory-proj",
        "database": {
            "host": "db.ref42.supabase.co",
            "port": 5432,
            "user_name": "postgres",
            "db_name": "postgres",
        },
    }
    _SupabaseClient.fail_get = False
    _SupabaseClient.post_reject = None
    monkeypatch.setattr(httpx, "Client", _SupabaseClient)
    return _SupabaseClient


# ------------------------------------------------------- настройки и статус


def test_status_without_keys_names_env_vars_and_no_secrets():
    view = status(SimpleNamespace(supabase_access_token="", supabase_org_id=""))
    assert view["configured"] is False
    assert view["missing"] == ["FACTORY_SUPABASE_ACCESS_TOKEN", "FACTORY_SUPABASE_ORG_ID"]
    assert view["region"] == "eu-central-1"


def test_status_with_keys_is_configured_and_hides_token():
    s = _settings(supabase_access_token="sbp_secret_value", supabase_region="us-east-1")
    view = status(s)
    assert view == {"configured": True, "missing": [], "region": "us-east-1"}
    assert "sbp_secret_value" not in json.dumps(view)


def test_missing_requires_both_token_and_organization():
    assert missing(_settings(supabase_access_token="")) == ["FACTORY_SUPABASE_ACCESS_TOKEN"]
    assert missing(_settings(supabase_org_id="")) == ["FACTORY_SUPABASE_ORG_ID"]
    assert missing(_settings()) == []


def test_project_name_is_prefixed_slug():
    assert project_name("real-11") == "factory-real-11"
    assert project_name("Мой Проект!") == "factory-project"
    assert project_name("") == "factory-project"
    assert len(project_name("x" * 200)) <= 60


def test_secrets_path_sits_under_infra_dir(tmp_path):
    s = _settings(infra_path=tmp_path / "infra")
    assert secrets_path(s, "Proj A") == tmp_path / "infra" / "proj-a.json"


# ---------------------------------------------- требования к инфраструктуре


def test_landing_needs_no_infrastructure():
    idea = _landing_idea()
    assert requirements(idea) == []
    assert plan_line(idea) == ""


def test_app_needs_database_and_supabase_keys():
    idea = _app_idea()
    assert requirements(idea) == list(REQUIRED_VARS)
    assert REQUIRED_VARS == ("DATABASE_URL", "SUPABASE_URL", "SUPABASE_ANON_KEY")


def test_roles_in_idea_add_service_key():
    keys = requirements(_app_idea(roles=True))
    assert SERVICE_KEY_VAR in keys
    assert SERVICE_KEY_VAR in plan_line(_app_idea(roles=True))


def test_plan_line_tells_product_to_read_env_and_fall_back_to_sqlite():
    line = plan_line(_app_idea())
    assert "ИНФРАСТРУКТУРА (L72)" in line
    assert "DATABASE_URL" in line and "SUPABASE_ANON_KEY" in line
    assert "os.environ" in line or "os.getenv" in line
    assert "SQLite" in line


def test_plan_line_goes_into_architect_prompt():
    prompt = PlanningCouncil._architect_prompt(None, _app_idea(), None, "", None)  # type: ignore[arg-type]
    assert "ИНФРАСТРУКТУРА (L72)" in prompt
    assert "DATABASE_URL" in prompt


def test_landing_prompt_has_no_infrastructure_requirements():
    prompt = PlanningCouncil._architect_prompt(None, _landing_idea(), None, "", None)  # type: ignore[arg-type]
    assert "ИНФРАСТРУКТУРА (L72)" not in prompt


# ------------------------------------------------------ результат и секреты


def test_result_env_vars_carry_secrets_but_dict_does_not():
    res = InfraResult(
        ok=True,
        status="created",
        project_ref="ref42",
        api_url="https://ref42.supabase.co",
        db_url="postgresql://postgres:pw@db.ref42.supabase.co:5432/postgres",
        anon_key="anon-key-1",
        service_key="service-key-1",
        detail="проект Supabase factory-proj (ref42)",
    )
    env = res.env_vars()
    assert env["DATABASE_URL"].startswith("postgresql://postgres:pw@")
    assert env["SUPABASE_URL"] == "https://ref42.supabase.co"
    assert env["SUPABASE_ANON_KEY"] == "anon-key-1"
    assert env[SERVICE_KEY_VAR] == "service-key-1"

    as_dict = res.as_dict()
    assert as_dict["env"] == [
        "DATABASE_URL",
        "SUPABASE_ANON_KEY",
        "SUPABASE_SERVICE_KEY",
        "SUPABASE_URL",
    ]
    dumped = json.dumps(as_dict)
    assert "postgresql://" not in dumped
    assert "anon-key-1" not in dumped
    assert "service-key-1" not in dumped


def test_result_line_is_secret_free():
    res = InfraResult(
        ok=True,
        status="ready",
        project_ref="ref42",
        api_url="https://ref42.supabase.co",
        db_url="postgresql://postgres:pw@db.ref42.supabase.co:5432/postgres",
        anon_key="anon-key-1",
        detail="",
    )
    line = res.as_line()
    assert "ref42" in line and "уже был" in line
    assert "postgresql://" not in line
    assert "anon-key-1" not in line


def test_refusal_line_is_readable():
    line = InfraResult(status="refused", detail="нет ключей").as_line()
    assert line == "инфраструктура: нет ключей"


# ------------------------------------------------------------- провижининг


def test_provision_without_keys_never_touches_network(monkeypatch):
    class _Boom:
        def __init__(self, *args, **kwargs):
            raise AssertionError("сеть не должна вызываться без ключей")

    monkeypatch.setattr(httpx, "Client", _Boom)
    res = provision(_settings(supabase_access_token="", supabase_org_id=""), "proj")
    assert res.ok is False
    assert res.status == "refused"
    assert "FACTORY_SUPABASE_ACCESS_TOKEN" in res.detail
    assert "FACTORY_SUPABASE_ORG_ID" in res.detail


def test_provision_creates_project_and_returns_connection(supabase_client):
    res = provision(_settings(), "proj")

    assert res.ok and res.status == "created"
    assert res.project_ref == "ref42"
    assert res.api_url == "https://ref42.supabase.co"
    assert res.anon_key == "anon-key-1"
    assert res.service_key == "service-key-1"
    assert res.db_url.startswith("postgresql://postgres:")
    assert "@db.ref42.supabase.co:5432/postgres" in res.db_url

    created = [c for c in supabase_client.calls if c[0] == "POST" and c[1].endswith("/projects")]
    assert len(created) == 1
    body = created[0][2]
    assert body["organization_id"] == "org-1"
    assert body["name"] == "factory-proj"
    assert body["plan"] == "free"
    assert body["region"] == "eu-central-1"
    # Пароль БД придуман фабрикой: буква, цифра и достаточно длины.
    assert len(body["db_pass"]) >= 24
    assert body["db_pass"].startswith("F") and body["db_pass"].endswith("9")


def test_provision_reuses_existing_project_by_name(supabase_client):
    supabase_client.projects = [{"id": "ref7", "name": project_name("proj")}]
    res = provision(_settings(), "proj")

    assert res.ok and res.status == "ready"
    assert res.project_ref == "ref7"
    assert not [c for c in supabase_client.calls if c[0] == "POST"]
    # Пароль существующего проекта неизвестен — строку подключения не выдумываем.
    assert res.db_url == ""
    assert "FACTORY_SUPABASE_DB_PASS" in res.detail


def test_provision_existing_project_uses_explicit_db_pass(supabase_client):
    supabase_client.projects = [{"id": "ref7", "name": project_name("proj")}]
    res = provision(_settings(supabase_db_pass="own-pw"), "proj")

    assert res.status == "ready"
    assert res.db_url == "postgresql://postgres:own-pw@db.ref7.supabase.co:5432/postgres"


def test_provision_uses_password_from_settings(supabase_client):
    res = provision(_settings(supabase_db_pass="from-env"), "proj")
    assert "from-env" in res.db_url
    body = [c for c in supabase_client.calls if c[0] == "POST"][0][2]
    assert body["db_pass"] == "from-env"


def test_provision_supabase_refusal_is_named_and_token_not_leaked(supabase_client):
    supabase_client.post_reject = (402, {"message": "Payment required"})
    res = provision(_settings(supabase_access_token="sbp_secret_value"), "proj")

    assert res.ok is False and res.status == "refused"
    assert "HTTP 402" in res.detail
    assert "Payment required" in res.detail
    assert "sbp_secret_value" not in json.dumps(res.as_dict())


def test_provision_network_error_is_honest_not_raised(supabase_client):
    supabase_client.fail_get = True
    res = provision(_settings(), "proj")
    assert res.ok is False and res.status == "refused"
    assert "недоступен" in res.detail


def test_provision_without_project_id_is_refused(supabase_client):
    supabase_client.created = {"name": "factory-proj"}
    res = provision(_settings(), "proj")
    assert res.ok is False and res.status == "refused"
    assert "id проекта" in res.detail


def test_provision_without_keys_names_the_gap_instead_of_hiding_it(supabase_client):
    """Проект есть, а ключи не прочитаны — это сказано словами, а не «всё ок»."""
    supabase_client.keys = []
    res = provision(_settings(), "proj")

    assert res.ok and res.status == "created"
    assert res.anon_key == ""
    assert "ключи проекта не прочитаны" in res.detail


def test_provision_result_has_no_token_in_logs(supabase_client, caplog):
    with caplog.at_level("DEBUG"):
        provision(_settings(supabase_access_token="sbp_secret_value"), "proj")
    assert "sbp_secret_value" not in caplog.text


# --------------------------------------------- идемпотентность и файлы


def test_ensure_writes_public_record_and_private_secrets(tmp_path, supabase_client):
    project_dir = _fastapi_project(tmp_path / "projects")
    s = _settings(infra_path=tmp_path / "infra")

    res = ensure(s, project_dir, "proj")
    assert res.ok and res.status == "created"

    record = json.loads((project_dir / "infra.json").read_text(encoding="utf-8"))
    assert record["project_ref"] == "ref42"
    assert record["api_url"] == "https://ref42.supabase.co"
    assert record["env"] == [
        "DATABASE_URL",
        "SUPABASE_ANON_KEY",
        "SUPABASE_SERVICE_KEY",
        "SUPABASE_URL",
    ]
    public = json.dumps(record)
    assert "postgresql://" not in public
    assert "anon-key-1" not in public
    assert "service-key-1" not in public

    secrets_file = tmp_path / "infra" / "proj.json"
    assert secrets_file.is_file()
    assert stat.S_IMODE(secrets_file.stat().st_mode) == 0o600
    stored = json.loads(secrets_file.read_text(encoding="utf-8"))
    assert stored["env"]["SUPABASE_ANON_KEY"] == "anon-key-1"
    assert stored["env"]["DATABASE_URL"].startswith("postgresql://postgres:")


def test_second_ensure_does_not_touch_network(tmp_path, supabase_client):
    project_dir = _fastapi_project(tmp_path / "projects")
    s = _settings(infra_path=tmp_path / "infra")
    first = ensure(s, project_dir, "proj")
    assert first.status == "created"

    supabase_client.calls = []
    second = ensure(s, project_dir, "proj")
    assert second.ok and second.status == "ready"
    assert second.project_ref == "ref42"
    assert second.api_url == "https://ref42.supabase.co"
    assert second.anon_key == "anon-key-1"
    assert second.db_url == first.db_url
    assert supabase_client.calls == []


def test_ensure_refusal_is_not_cached(tmp_path):
    project_dir = _fastapi_project(tmp_path / "projects")
    s = _settings(supabase_access_token="", supabase_org_id="", infra_path=tmp_path / "infra")
    res = ensure(s, project_dir, "proj")

    assert res.status == "refused"
    assert not (project_dir / "infra.json").exists()
    assert not (tmp_path / "infra" / "proj.json").exists()


def test_stored_env_reads_secrets_and_skips_empty_values(tmp_path):
    s = _settings(infra_path=tmp_path / "infra")
    path = secrets_path(s, "proj")
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        json.dumps({"env": {"DATABASE_URL": "postgresql://x", "SUPABASE_URL": ""}}),
        encoding="utf-8",
    )
    assert stored_env(s, "proj") == {"DATABASE_URL": "postgresql://x"}
    assert stored_env(s, "other") == {}


# ------------------------------------------------------- деплой и хостинг


class _AllClient:
    """Двойник httpx.Client: Supabase Management API + Render REST API."""

    calls: list[tuple[str, str, dict]] = []
    supabase_projects: list[dict] = []

    def __init__(self, *args, **kwargs):
        pass

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def get(self, url, params=None, headers=None):
        _AllClient.calls.append(("GET", url, params or {}))
        if url.startswith(SUPABASE):
            if url.endswith("/projects"):
                return _Resp(200, _AllClient.supabase_projects)
            if url.endswith("/api-keys"):
                return _Resp(200, _SupabaseClient.keys)
            return _Resp(404, {"message": "not found"})
        if url.endswith("/owners"):
            return _Resp(200, [{"owner": {"id": "own-1"}}])
        if url.endswith("/services"):
            return _Resp(200, [])
        if f"{RENDER_API}/services/" in url:
            return _Resp(
                200, {"id": "srv-1", "serviceDetails": {"url": "svc1.onrender.com"}}
            )
        return _Resp(404, {"message": "not found"})

    def post(self, url, headers=None, json=None):
        _AllClient.calls.append(("POST", url, json or {}))
        if url.startswith(SUPABASE) and url.endswith("/projects"):
            return _Resp(201, {"id": "ref42", "name": (json or {}).get("name", "")})
        if url.endswith("/services"):
            return _Resp(201, {"id": "srv-1", "name": (json or {}).get("name", "")})
        if url.endswith("/deploys"):
            return _Resp(201, {"id": "dep-1"})
        return _Resp(404, {})


@pytest.fixture()
def all_client(monkeypatch):
    _AllClient.calls = []
    _AllClient.supabase_projects = []
    monkeypatch.setattr(httpx, "Client", _AllClient)
    monkeypatch.setattr(
        Deployer, "_git_remote",
        staticmethod(lambda project_dir: "https://github.com/owner/proj.git"),
    )
    monkeypatch.setattr(Deployer, "_git_branch", staticmethod(lambda project_dir: "main"))
    return _AllClient


def _deployer(tmp_path: Path, **over: Any) -> Deployer:
    kwargs: dict[str, Any] = {
        "workdir_root": tmp_path / "projects",
        "render_api_key": "rnd_tok",
        "deploy_dir": tmp_path / "deploy",
        "infra_path": tmp_path / "infra",
        "supabase_access_token": "sbp_tok",
        "supabase_org_id": "org-1",
    }
    kwargs.update(over)
    return Deployer(**kwargs)


def test_backend_deploy_provisions_infra_and_sends_env_to_render(tmp_path, all_client):
    root = tmp_path / "projects"
    _fastapi_project(root)
    res = _deployer(tmp_path).deploy("proj")

    assert res.ok and res.platform == "render"
    assert res.infra["status"] == "created"
    assert res.infra["project_ref"] == "ref42"
    assert res.infra["api_url"] == "https://ref42.supabase.co"
    assert res.infra["env"] == [
        "DATABASE_URL",
        "SUPABASE_ANON_KEY",
        "SUPABASE_SERVICE_KEY",
        "SUPABASE_URL",
    ]
    # Секреты не утекают в ответ API и в лог деплоя.
    dumped = json.dumps(res.as_dict())
    assert "postgresql://" not in dumped
    assert "anon-key-1" not in dumped
    assert "service-key-1" not in dumped

    created = [c for c in all_client.calls if c[0] == "POST" and c[1].endswith("/services")]
    env = {item["key"]: item["value"] for item in created[0][2]["envVars"]}
    assert env["SUPABASE_URL"] == "https://ref42.supabase.co"
    assert env["SUPABASE_ANON_KEY"] == "anon-key-1"
    assert env["DATABASE_URL"].startswith("postgresql://postgres:")
    # Публичный `infra.json` продукта — без секретов.
    record = (root / "proj" / "infra.json").read_text(encoding="utf-8")
    assert "postgresql://" not in record


def test_second_deploy_reuses_database_and_keeps_env(tmp_path, all_client):
    root = tmp_path / "projects"
    _fastapi_project(root)
    d = _deployer(tmp_path)
    first = d.deploy("proj")
    assert first.infra["status"] == "created"

    all_client.calls = []
    second = d.deploy("proj")

    assert second.ok
    assert second.infra["status"] == "ready"
    assert second.infra["project_ref"] == "ref42"
    assert second.infra["env"] == first.infra["env"]
    assert not [c for c in all_client.calls if c[1].startswith(SUPABASE)]
    created = [c for c in all_client.calls if c[0] == "POST" and c[1].endswith("/services")]
    env = {item["key"]: item["value"] for item in created[0][2]["envVars"]}
    assert env["DATABASE_URL"].startswith("postgresql://postgres:")


def test_deployer_without_supabase_refuses_and_keeps_sqlite(tmp_path, all_client):
    root = tmp_path / "projects"
    _fastapi_project(root)
    res = _deployer(tmp_path, supabase_access_token="", supabase_org_id="").deploy("proj")

    assert res.ok  # продукт всё равно онлайн — просто на своей SQLite
    assert res.infra["status"] == "refused"
    assert "FACTORY_SUPABASE_ACCESS_TOKEN" in res.infra["detail"]
    body = [c for c in all_client.calls if c[1].endswith("/services")][0][2]
    assert "envVars" not in body
    assert not (root / "proj" / "infra.json").exists()


def test_deployer_without_hosting_token_does_not_create_infra(tmp_path, all_client):
    root = tmp_path / "projects"
    _fastapi_project(root)
    d = _deployer(tmp_path, render_api_key="", vercel_token="", hf_token="")
    res = d.deploy("proj")

    assert res.infra["status"] == "refused"
    assert "хостинг" in res.infra["detail"]
    assert not [c for c in all_client.calls if c[1].startswith(SUPABASE)]


def test_static_project_gets_no_infrastructure(tmp_path, all_client):
    root = tmp_path / "projects"
    _static_project(root)
    res = _deployer(tmp_path, netlify_token="").deploy("stat")

    assert res.infra == {}
    assert not [c for c in all_client.calls if c[1].startswith(SUPABASE)]
    assert not (root / "stat" / "infra.json").exists()


def test_from_settings_carries_supabase_settings(tmp_path):
    from factory.config import Settings

    s = Settings(
        supabase_access_token="sbp_tok",
        supabase_org_id="org-1",
        supabase_region="us-east-1",
        supabase_db_pass="pw",
        infra_path=tmp_path / "infra",
    )
    d = Deployer.from_settings(s)

    assert d.supabase_access_token == "sbp_tok"
    assert d.supabase_org_id == "org-1"
    assert d.supabase_region == "us-east-1"
    assert d.supabase_db_pass == "pw"
    assert d.infra_path == tmp_path / "infra"


# ------------------------------------------------------- публичная конфигурация


def test_config_exposes_infra_status_without_secrets(tmp_path, monkeypatch):
    monkeypatch.setenv("FACTORY_ENV", "test")
    monkeypatch.setenv("FACTORY_LLM_BACKEND", "mock")
    monkeypatch.setenv("FACTORY_CHECKPOINT_DB_PATH", str(tmp_path / "ckpt.sqlite3"))
    monkeypatch.setenv("FACTORY_WORKDIR_ROOT", str(tmp_path / "projects"))
    monkeypatch.setenv("FACTORY_GATES_DIR", str(tmp_path / "gates"))
    monkeypatch.setenv("FACTORY_SUPABASE_ACCESS_TOKEN", "sbp_secret_value")
    monkeypatch.setenv("FACTORY_SUPABASE_ORG_ID", "org-1")
    monkeypatch.chdir(tmp_path)

    from factory.config import clear_settings_cache

    clear_settings_cache()
    try:
        from fastapi.testclient import TestClient

        from factory.web.app import app

        with TestClient(app) as tc:
            body = tc.get("/api/config").json()
    finally:
        clear_settings_cache()

    assert body["infra"]["configured"] is True
    assert body["infra"]["missing"] == []
    assert "sbp_secret_value" not in json.dumps(body)
