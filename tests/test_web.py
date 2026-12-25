"""Тесты веб-слоя (FastAPI REST API поверх FactoryGraph).

Используем изолированную конфигурацию (tmp_path + mock backend), чтобы
не трогать реальные данные пользователя. TestClient от FastAPI (httpx).
"""

from __future__ import annotations

import pytest


@pytest.fixture()
def client(tmp_path, monkeypatch):
    """Изолированный TestClient с временными хранилищами."""
    monkeypatch.setenv("FACTORY_ENV", "test")
    monkeypatch.setenv("FACTORY_LLM_BACKEND", "mock")
    monkeypatch.setenv("FACTORY_AUTO_APPROVE_GATES", "true")
    monkeypatch.setenv("FACTORY_CHECKPOINT_DB_PATH", str(tmp_path / "ckpt.sqlite3"))
    monkeypatch.setenv("FACTORY_WORKDIR_ROOT", str(tmp_path / "projects"))
    monkeypatch.setenv("FACTORY_GATES_DIR", str(tmp_path / "gates"))
    # Тенантские хранилища строятся от относительного data/tenants: уводим cwd
    # в tmp_path, чтобы прогоны не делили состояние между собой и с репозиторием.
    monkeypatch.chdir(tmp_path)

    # Сброс кэша настроек (lru_cache) после смены env
    from factory.config import clear_settings_cache
    clear_settings_cache()

    from fastapi.testclient import TestClient

    from factory.web.app import app

    with TestClient(app) as tc:
        yield tc

    clear_settings_cache()


# ---------------------------------------------------------------------------
# Системные
# ---------------------------------------------------------------------------

def test_health(client):
    resp = client.get("/api/health")
    assert resp.status_code == 200
    body = resp.json()
    assert body["status"] == "ok"
    assert body["llm_backend"] == "mock"
    assert "providers_enabled" in body


def test_config(client):
    resp = client.get("/api/config")
    assert resp.status_code == 200
    body = resp.json()
    assert body["env"] == "test"
    assert "providers_enabled" in body
    # Никаких секретов в публичном конфиге
    for key in body:
        assert "token" not in key.lower() or key.startswith("has_"), f"Утечка: {key}"


def test_cors_allows_configured_origin(client, monkeypatch):
    from factory.config import clear_settings_cache

    monkeypatch.setenv("FACTORY_CORS_ORIGINS", "https://dev.example.com")
    clear_settings_cache()

    r = client.get("/api/health", headers={"Origin": "https://dev.example.com"})
    assert r.headers.get("access-control-allow-origin") == "https://dev.example.com"

    denied = client.get("/api/health", headers={"Origin": "https://evil.example.com"})
    assert "access-control-allow-origin" not in denied.headers

    preflight = client.options(
        "/api/threads/run",
        headers={
            "Origin": "https://dev.example.com",
            "Access-Control-Request-Method": "POST",
        },
    )
    assert preflight.status_code == 200
    assert "X-Tenant-Id" in preflight.headers["access-control-allow-headers"]


def test_require_api_key_fail_closed(client, monkeypatch):
    from factory.config import clear_settings_cache

    monkeypatch.setenv("FACTORY_REQUIRE_API_KEY", "true")
    monkeypatch.setenv("FACTORY_TENANT_API_KEYS", "acme:secret")
    clear_settings_cache()

    # Без заголовков и без ключей — отказ
    assert client.get("/api/threads").status_code == 401
    # Ключ без тенанта — отказ
    assert client.get(
        "/api/threads", headers={"Authorization": "Bearer secret"},
    ).status_code == 401
    # Верный тенант, неверный ключ — отказ
    assert client.get(
        "/api/threads",
        headers={"X-Tenant-Id": "acme", "Authorization": "Bearer wrong"},
    ).status_code == 401
    # Верная пара — доступ
    ok = client.get(
        "/api/threads",
        headers={"X-Tenant-Id": "acme", "Authorization": "Bearer secret"},
    )
    assert ok.status_code == 200
    # health остаётся доступным для liveness-проб
    assert client.get("/api/health").status_code == 200


def test_cors_headers_present_on_auth_error(client, monkeypatch):
    from factory.config import clear_settings_cache

    monkeypatch.setenv("FACTORY_REQUIRE_API_KEY", "true")
    monkeypatch.setenv("FACTORY_TENANT_API_KEYS", "acme:secret")
    monkeypatch.setenv("FACTORY_CORS_ORIGINS", "https://dev.example.com")
    clear_settings_cache()
    r = client.get("/api/threads", headers={"Origin": "https://dev.example.com"})
    assert r.status_code == 401
    assert r.headers.get("access-control-allow-origin") == "https://dev.example.com"


def test_require_api_key_without_keys_is_503(client, monkeypatch):
    from factory.config import clear_settings_cache

    monkeypatch.setenv("FACTORY_REQUIRE_API_KEY", "true")
    monkeypatch.delenv("FACTORY_TENANT_API_KEYS", raising=False)
    clear_settings_cache()
    r = client.get("/api/threads", headers={"X-Tenant-Id": "acme"})
    assert r.status_code == 503


def test_openapi_exposes_bearer_scheme(client):
    r = client.get("/openapi.json")
    assert r.status_code == 200
    schema = r.json()
    assert schema["info"]["version"] == "1.0.0"
    assert schema["components"]["securitySchemes"]["BearerAuth"]["scheme"] == "bearer"
    assert schema["paths"]["/api/threads"]["get"]["security"] == [{"BearerAuth": []}]
    assert "security" not in schema["paths"]["/api/health"]["get"]


def test_reload_settings_disabled_without_admin_token(client):
    r = client.post("/api/admin/reload-settings", headers={"X-Admin-Token": "x"})
    assert r.status_code == 403
    assert "FACTORY_ADMIN_TOKEN" in r.json()["detail"]


def test_reload_settings_rejects_wrong_token(client, monkeypatch):
    from factory.config import clear_settings_cache

    monkeypatch.setenv("FACTORY_ADMIN_TOKEN", "s3cret")
    clear_settings_cache()

    r = client.post("/api/admin/reload-settings", headers={"X-Admin-Token": "wrong"})
    assert r.status_code == 401


def test_reload_settings_invalidates_cache(client, monkeypatch):
    """Смена env в процессе подхватывается после reload без рестарта."""
    from factory.config import clear_settings_cache

    monkeypatch.setenv("FACTORY_ADMIN_TOKEN", "s3cret")
    clear_settings_cache()
    r = client.post("/api/admin/reload-settings", headers={"X-Admin-Token": "s3cret"})
    assert r.status_code == 200
    assert r.json()["status"] == "reloaded"

    # Меняем переменную и убеждаемся, что файл настроек перечитан
    monkeypatch.setenv("FACTORY_TRAFFIC_UPGRADE_THRESHOLD_DAILY_USERS", "777")
    r = client.post("/api/admin/reload-settings", headers={"X-Admin-Token": "s3cret"})
    assert r.status_code == 200
    from factory.config import get_settings

    assert get_settings().traffic_upgrade_threshold_daily_users == 777


# ---------------------------------------------------------------------------
# Потоки
# ---------------------------------------------------------------------------

def test_run_and_list_threads(client, live_deploy):
    # Сначала пусто
    r = client.get("/api/threads")
    assert r.status_code == 200
    assert r.json()["threads"] == []

    # Запускаем поток в mock-режиме (auto-approve -> пройдёт весь граф)
    r = client.post("/api/threads/run", json={"thread_id": "web-test", "brief": ""})
    assert r.status_code == 200
    body = r.json()
    assert body["thread_id"] == "web-test"
    assert body["phase"] in (
        "ideation", "design", "planning", "execution", "qa", "verification", "reporting", "done",
    )

    # Поток появился в списке
    r = client.get("/api/threads")
    assert r.status_code == 200
    threads = r.json()["threads"]
    assert any(t["thread_id"] == "web-test" for t in threads)
    t = next(t for t in threads if t["thread_id"] == "web-test")
    assert t["project_id"] == "web-test"


def test_get_thread_detail(client):
    client.post("/api/threads/run", json={"thread_id": "detail-test"})
    r = client.get("/api/threads/detail-test")
    assert r.status_code == 200
    body = r.json()
    assert body["thread_id"] == "detail-test"
    assert "task_graph" in body
    assert "ideas" in body
    assert "gates" in body
    for key in ("design_spec", "verification_report", "metrics", "deploy_result"):
        assert key in body


def test_thread_detail_market_analysis_has_scores(client):
    """UI получает детерминированные оценки, а не методы Pydantic-модели."""
    client.post("/api/threads/run", json={"thread_id": "market-test"})
    body = client.get("/api/threads/market-test").json()
    analyses = body["market_analyses"]
    assert analyses, "Анализ рынка должен присутствовать в деталях потока"
    first = analyses[0]
    assert 0.0 <= first["market_score"] <= 1.0
    assert first["deterministic_verdict"] in ("go", "watch", "no_go")
    assert isinstance(first["is_blue_ocean"], bool)
    assert first["blue_ocean_score"] == pytest.approx(
        (first.get("blue_ocean") or {}).get("score", 0.0)
    )
    if first.get("blue_ocean"):
        assert first["blue_ocean"]["score"] == pytest.approx(first["blue_ocean_score"])


def test_public_workdir_hides_service_files(tmp_path):
    """В артефактах не должно быть кешей тестов/линтеров и скрытых служебных файлов."""
    from factory.web.app import _public_workdir

    root = tmp_path / "projects" / "proj"
    (root / ".pytest_cache" / "v").mkdir(parents=True)
    (root / ".pytest_cache" / "v" / "nodeids").write_text("[]", encoding="utf-8")
    (root / "src").mkdir()
    (root / "src" / "app.js").write_text("console.log(1)", encoding="utf-8")
    (root / "index.html").write_text("<html></html>", encoding="utf-8")
    (root / ".gitignore").write_text("data/", encoding="utf-8")
    files = {f["path"] for f in _public_workdir(tmp_path / "projects", "proj")}
    assert files == {"index.html", "src/app.js"}


def test_resume_unknown_thread(client):
    r = client.post("/api/threads/resume", json={"thread_id": "no-such-thread"})
    assert r.status_code == 404


def test_feedback_api_stores_and_lists(client):
    r = client.post(
        "/api/feedback",
        json={"project_id": "fb-web", "text": "Не работает напоминание", "rating": 2},
    )
    assert r.status_code == 200
    body = r.json()
    assert body["status"] == "stored"
    assert body["feedback"]["sentiment"] < 0

    r = client.get("/api/feedback/fb-web")
    assert r.status_code == 200
    payload = r.json()
    assert payload["count"] == 1
    assert payload["feedback"][0]["text"] == "Не работает напоминание"


def test_thread_detail_exposes_feedback_report(client):
    client.post("/api/threads/run", json={"thread_id": "fb-detail"})
    r = client.get("/api/threads/fb-detail")
    assert r.status_code == 200
    body = r.json()
    assert "feedback_report" in body
    assert "feedback_cycles" in body
    assert "strategy" in body
    assert "swarm" in body


def test_strategy_api_returns_latest_and_history(client, live_deploy):
    client.post("/api/threads/run", json={"thread_id": "strat-web"})
    r = client.get("/api/strategy/strat-web")
    assert r.status_code == 200
    body = r.json()
    assert body["strategy"] is not None
    assert body["strategy"]["next_action"] in ("scale", "iterate", "pivot", "stop")
    assert len(body["history"]) >= 1


# ---------------------------------------------------------------------------
# Гейты
# ---------------------------------------------------------------------------

def test_gates_list_and_decide(client):
    # Создаём поток -> появляются гейты (в mock+auto-approve они approved)
    client.post("/api/threads/run", json={"thread_id": "gates-test"})

    r = client.get("/api/gates")
    assert r.status_code == 200
    gates = r.json()["gates"]
    assert gates, "Должны быть гейты после прогона потока"

    # Возьмём первый и посмотрим детали
    gid = gates[0]["gate_id"]
    r = client.get("/api/gates/" + gid)
    assert r.status_code == 200
    assert r.json()["gate_id"] == gid


def test_gate_decide_404(client):
    r = client.post("/api/gates/nonexistent/decide", json={"approved": True})
    assert r.status_code == 404


def test_gates_filter_by_project(client):
    client.post("/api/threads/run", json={"thread_id": "proj-a"})
    r = client.get("/api/gates", params={"project_id": "proj-a"})
    assert r.status_code == 200
    gates = r.json()["gates"]
    assert gates
    assert all(g["project_id"] == "proj-a" for g in gates)


# ---------------------------------------------------------------------------
# Сервисы
# ---------------------------------------------------------------------------

def test_signals_mock(client):
    # В mock-режиме источники сигналов — детерминированные (без сети)
    r = client.get("/api/signals")
    assert r.status_code == 200
    body = r.json()
    assert body["backend"] == "mock"
    assert body["total"] >= 0
    assert isinstance(body["signals"], list)


def test_deploy_missing_project(client):
    r = client.post("/api/deploy", json={"project_id": "no-project"})
    assert r.status_code == 200
    body = r.json()
    assert body["ok"] is False
    assert "не найдена" in body["log"] or "найдена" in body["log"]


def test_marketing_missing_project(client):
    r = client.get("/api/marketing/no-project")
    assert r.status_code == 404


# ---------------------------------------------------------------------------
# Статика
# ---------------------------------------------------------------------------

def test_index_html(client):
    r = client.get("/")
    assert r.status_code == 200
    assert "AI Project" in r.text
    assert "text/html" in r.headers.get("content-type", "")


def test_index_html_has_prospecting_view(client):
    """SPA: раздел проспектинга поверх GET /api/outreach/{project}."""
    html = client.get("/").text
    assert 'data-view="outreach"' in html, "пункт навигации «Проспектинг»"
    assert 'id="view-outreach"' in html, "секция раздела"
    assert 'class="view" id="view-outreach"' in html
    assert 'id="outreach-project"' in html, "выбор потока (проекта)"
    assert "loadOutreach" in html, "загрузка данных раздела"
    assert "/api/outreach/" in html, "эндпоинт проспектинга"
    # L68: интерфейс дашборда — на английском, поэтому пункт называется «Outreach».
    assert "Outreach" in html


def test_favicon(client):
    r = client.get("/favicon.ico")
    assert r.status_code == 200
    assert "image/svg" in r.headers.get("content-type", "")


def test_cli_report_unknown_thread(client, monkeypatch):
    """factory report на несуществующем потоке -> exit code 1, без трейсбека."""
    from typer.testing import CliRunner

    from factory.cli import app as cli_app

    runner = CliRunner()
    result = runner.invoke(cli_app, ["report", "--thread", "no-such-thread"])
    assert result.exit_code == 1
    assert "не найден" in result.stdout


def test_cli_report_prints_metrics(client, monkeypatch):
    """factory report печатает отчёт и source метрик, гейт не создаёт."""
    from typer.testing import CliRunner

    from factory.cli import app as cli_app

    runner = CliRunner()
    runner.invoke(cli_app, ["run", "--thread", "cli-rep"])
    result = runner.invoke(cli_app, ["report", "--thread", "cli-rep"])
    assert result.exit_code == 0
    assert "Ежедневный отчёт" in result.stdout
    assert "source=" in result.stdout


class TestTenantRouting:
    """Фаза 5: тенант из заголовка X-Tenant-Id."""

    def test_no_header_uses_global(self, client):
        r = client.get("/api/health")
        assert r.status_code == 200
        assert r.json()["status"] == "ok"

    def test_valid_tenant_header_accepted(self, client):
        r = client.get("/api/health", headers={"X-Tenant-Id": "acme"})
        assert r.status_code == 200

    def test_invalid_tenant_header_rejected(self, client):
        for bad in ["../etc", "acme/../x", "a b", "acme!"]:
            r = client.get("/api/health", headers={"X-Tenant-Id": bad})
            assert r.status_code == 400, bad
            assert "X-Tenant-Id" in r.json()["detail"]

    def test_tenant_header_normalized(self, client):
        r = client.get("/api/health", headers={"X-Tenant-Id": "  ACME-01  "})
        assert r.status_code == 200

    def test_tenant_isolates_threads(self, client):
        """Поток, созданный в тенанте alpha, не виден в beta."""
        r = client.post(
            "/api/threads/run",
            json={"thread_id": "t-alpha", "brief": "x"},
            headers={"X-Tenant-Id": "alpha"},
        )
        assert r.status_code == 200

        alpha = client.get("/api/threads", headers={"X-Tenant-Id": "alpha"}).json()
        beta = client.get("/api/threads", headers={"X-Tenant-Id": "beta"}).json()
        alpha_ids = {t["thread_id"] for t in alpha["threads"]}
        beta_ids = {t["thread_id"] for t in beta["threads"]}
        assert "t-alpha" in alpha_ids
        assert "t-alpha" not in beta_ids

    def test_tenant_isolates_gates(self, client):
        """Гейт из alpha не виден в beta."""
        client.post(
            "/api/threads/run",
            json={"thread_id": "t-gate", "brief": "x"},
            headers={"X-Tenant-Id": "alpha"},
        )
        alpha = client.get("/api/gates", headers={"X-Tenant-Id": "alpha"}).json()
        beta = client.get("/api/gates", headers={"X-Tenant-Id": "beta"}).json()
        assert len(alpha["gates"]) > 0
        assert len(beta["gates"]) == 0


class TestTenantAuth:
    """Фаза 5: API-ключ на тенанта (FACTORY_TENANT_API_KEYS)."""

    @staticmethod
    def _with_keys(monkeypatch, spec: str):
        from factory.config import clear_settings_cache

        monkeypatch.setenv("FACTORY_TENANT_API_KEYS", spec)
        clear_settings_cache()

    def test_auth_disabled_without_keys(self, client, monkeypatch):
        from factory.config import clear_settings_cache

        monkeypatch.delenv("FACTORY_TENANT_API_KEYS", raising=False)
        clear_settings_cache()
        r = client.get("/api/health", headers={"X-Tenant-Id": "acme"})
        assert r.status_code == 200

    def test_missing_token_rejected(self, client, monkeypatch):
        self._with_keys(monkeypatch, "acme:secret1")
        r = client.get("/api/health", headers={"X-Tenant-Id": "acme"})
        assert r.status_code == 401

    def test_wrong_token_rejected(self, client, monkeypatch):
        self._with_keys(monkeypatch, "acme:secret1")
        r = client.get(
            "/api/health",
            headers={"X-Tenant-Id": "acme", "Authorization": "Bearer wrong"},
        )
        assert r.status_code == 401

    def test_correct_token_accepted(self, client, monkeypatch):
        self._with_keys(monkeypatch, "acme:secret1")
        r = client.get(
            "/api/health",
            headers={"X-Tenant-Id": "acme", "Authorization": "Bearer secret1"},
        )
        assert r.status_code == 200

    def test_unregistered_tenant_forbidden(self, client, monkeypatch):
        self._with_keys(monkeypatch, "acme:secret1")
        r = client.get(
            "/api/health",
            headers={"X-Tenant-Id": "evil", "Authorization": "Bearer secret1"},
        )
        assert r.status_code == 403

    def test_token_of_other_tenant_rejected(self, client, monkeypatch):
        """Ключ alpha не даёт доступ к beta."""
        self._with_keys(monkeypatch, "alpha:key-a,beta:key-b")
        r = client.get(
            "/api/health",
            headers={"X-Tenant-Id": "beta", "Authorization": "Bearer key-a"},
        )
        assert r.status_code == 401

    def test_non_bearer_scheme_rejected(self, client, monkeypatch):
        self._with_keys(monkeypatch, "acme:secret1")
        r = client.get(
            "/api/health",
            headers={"X-Tenant-Id": "acme", "Authorization": "Basic secret1"},
        )
        assert r.status_code == 401

    def test_global_endpoints_need_no_token(self, client, monkeypatch):
        """Без X-Tenant-Id auth не применяется — health доступен."""
        self._with_keys(monkeypatch, "acme:secret1")
        r = client.get("/api/health")
        assert r.status_code == 200

    def test_tenant_keys_parsing(self, monkeypatch):
        from factory.config import Settings

        s = Settings(tenant_api_keys=" acme: k1 , beta:k2 ,broken, :nokey ,gamma: ")
        assert s.tenant_keys() == {"acme": "k1", "beta": "k2"}
        assert s.tenant_auth_enabled is True

    def test_tenant_keys_empty(self):
        from factory.config import Settings

        s = Settings(tenant_api_keys="")
        assert s.tenant_keys() == {}
        assert s.tenant_auth_enabled is False


class TestProjectQuota:
    """Фаза 5: квота проектов на тенанта."""

    @staticmethod
    def _quota(monkeypatch, n: int):
        from factory.config import clear_settings_cache

        monkeypatch.setenv("FACTORY_MAX_PROJECTS_PER_TENANT", str(n))
        clear_settings_cache()

    def test_no_quota_by_default(self, client, monkeypatch, live_deploy):
        from factory.config import clear_settings_cache

        monkeypatch.delenv("FACTORY_MAX_PROJECTS_PER_TENANT", raising=False)
        clear_settings_cache()
        for i in range(3):
            r = client.post(
                "/api/threads/run",
                json={"thread_id": f"q{i}", "brief": "x"},
                headers={"X-Tenant-Id": "quota-free"},
            )
            assert r.status_code == 200

    def test_quota_exceeded_returns_429(self, client, monkeypatch):
        self._quota(monkeypatch, 1)
        h = {"X-Tenant-Id": "quota-one"}
        r1 = client.post("/api/threads/run", json={"thread_id": "p1", "brief": "x"}, headers=h)
        assert r1.status_code == 200

        r2 = client.post("/api/threads/run", json={"thread_id": "p2", "brief": "x"}, headers=h)
        assert r2.status_code == 429
        assert "Квота проектов исчерпана" in r2.json()["detail"]

    def test_quota_does_not_block_existing_thread(self, client, monkeypatch):
        """Повторный запуск существующего потока — не новый проект."""
        self._quota(monkeypatch, 1)
        h = {"X-Tenant-Id": "quota-resume"}
        client.post("/api/threads/run", json={"thread_id": "same", "brief": "x"}, headers=h)
        r = client.post("/api/threads/run", json={"thread_id": "same", "brief": "y"}, headers=h)
        assert r.status_code == 200

    def test_quota_per_tenant(self, client, monkeypatch):
        """Квота alpha не расходуется проектами beta."""
        self._quota(monkeypatch, 1)
        client.post(
            "/api/threads/run",
            json={"thread_id": "a1", "brief": "x"},
            headers={"X-Tenant-Id": "quota-alpha"},
        )
        r = client.post(
            "/api/threads/run",
            json={"thread_id": "b1", "brief": "x"},
            headers={"X-Tenant-Id": "quota-beta"},
        )
        assert r.status_code == 200

    def test_quota_negative_rejected(self):
        import pytest as _pytest

        from factory.config import Settings

        with _pytest.raises(ValueError):
            Settings(max_projects_per_tenant=-1)


class TestGlobalParallelism:
    """Глобальный потолок процесса (max_parallel_projects)."""

    @staticmethod
    def _limit(monkeypatch, n: int):
        from factory.config import clear_settings_cache

        monkeypatch.setenv("FACTORY_MAX_PARALLEL_PROJECTS", str(n))
        clear_settings_cache()

    def test_count_active_threads_empty(self, tmp_path):
        from factory.config import Settings
        from factory.web.app import _count_active_threads

        s = Settings(
            workdir_root=tmp_path / "p",
            gates_dir=tmp_path / "g",
            checkpoint_db_path=tmp_path / "cp.sqlite3",
        )
        assert _count_active_threads(s) == 0

    @staticmethod
    def _blob(channels: dict) -> bytes:
        import ormsgpack

        return ormsgpack.packb({
            "v": 4,
            "ts": "2026-01-01T00:00:00+00:00",
            "id": "x",
            "channel_values": channels,
            "channel_versions": {},
            "versions_seen": {},
            "updated_channels": [],
        })

    def test_count_active_threads_ignores_terminal(self, tmp_path):
        import sqlite3

        from factory.config import Settings
        from factory.web.app import _count_active_threads

        db = tmp_path / "cp.sqlite3"
        conn = sqlite3.connect(str(db))
        conn.execute(
            "CREATE TABLE checkpoints (thread_id TEXT, checkpoint_id TEXT, checkpoint BLOB)",
        )
        # 'a' и 'c' в терминальных фазах, 'b' ещё в работе
        conn.execute(
            "INSERT INTO checkpoints VALUES ('a', '1', ?)",
            (self._blob({"phase": "done"}),),
        )
        conn.execute(
            "INSERT INTO checkpoints VALUES ('b', '1', ?)",
            (self._blob({"phase": "coding", "branch:to:qa": None}),),
        )
        conn.execute(
            "INSERT INTO checkpoints VALUES ('c', '1', ?)",
            (self._blob({"phase": "killed"}),),
        )
        conn.commit()
        conn.close()

        s = Settings(
            workdir_root=tmp_path / "p",
            gates_dir=tmp_path / "g",
            checkpoint_db_path=db,
        )
        assert _count_active_threads(s) == 1  # только 'b'

    def test_count_active_threads_corrupt_blob(self, tmp_path):
        import sqlite3

        from factory.config import Settings
        from factory.web.app import _count_active_threads

        db = tmp_path / "cp.sqlite3"
        conn = sqlite3.connect(str(db))
        conn.execute(
            "CREATE TABLE checkpoints (thread_id TEXT, checkpoint_id TEXT, checkpoint BLOB)",
        )
        conn.execute("INSERT INTO checkpoints VALUES ('x', '1', ?)", (b"{broken",))
        conn.commit()
        conn.close()

        s = Settings(
            workdir_root=tmp_path / "p",
            gates_dir=tmp_path / "g",
            checkpoint_db_path=db,
        )
        # Битый blob не должен ронять подсчёт; нечитаемый -> считаем активным
        assert _count_active_threads(s) == 1

    def test_global_limit_blocks_new_project(self, client, monkeypatch):
        """Потолок считается по активным потокам, а не по всем когда-либо созданным.

        Mock-граф проходит до END за один вызов, поэтому после `run` поток
        уже в фазе `done` и слот свободен. Чтобы проверить блокировку,
        подкладываем в чекпоинт-БД тенанта незавершённый поток.
        """
        import sqlite3

        from factory.config import get_tenant_settings

        self._limit(monkeypatch, 1)
        h = {"X-Tenant-Id": "par-a"}
        r1 = client.post("/api/threads/run", json={"thread_id": "g1", "brief": "x"}, headers=h)
        assert r1.status_code == 200

        from langgraph.checkpoint.sqlite import SqliteSaver

        ts = get_tenant_settings("par-a")
        conn = sqlite3.connect(str(ts.checkpoint_db_path))
        SqliteSaver(conn).setup()
        conn.execute("DELETE FROM checkpoints WHERE thread_id = 'busy'")
        conn.execute(
            "INSERT INTO checkpoints (thread_id, checkpoint_id, checkpoint) "
            "VALUES ('busy', '1', ?)",
            (self._blob({"phase": "execution", "branch:to:qa": None}),),
        )
        conn.commit()
        conn.close()

        r2 = client.post(
            "/api/threads/run",
            json={"thread_id": "g2", "brief": "x"},
            headers={"X-Tenant-Id": "par-b"},
        )
        assert r2.status_code == 429
        assert "потолок параллельных проектов" in r2.json()["detail"]

    def test_global_limit_allows_resume(self, client, monkeypatch):
        """Повторный запуск существующего потока не упирается в потолок.

        Mock-граф завершает поток за один вызов, поэтому после первого `run`
        слот свободен. Чтобы проверить именно resume, подкладываем занятый
        слот и убеждаемся, что запрос по уже существующему thread_id проходит.
        """
        import sqlite3

        from factory.config import get_tenant_settings

        self._limit(monkeypatch, 1)
        h = {"X-Tenant-Id": "par-resume"}
        client.post("/api/threads/run", json={"thread_id": "r1", "brief": "x"}, headers=h)

        from langgraph.checkpoint.sqlite import SqliteSaver

        ts = get_tenant_settings("par-resume")
        conn = sqlite3.connect(str(ts.checkpoint_db_path))
        SqliteSaver(conn).setup()
        conn.execute("DELETE FROM checkpoints WHERE thread_id = 'busy'")
        conn.execute(
            "INSERT INTO checkpoints (thread_id, checkpoint_id, checkpoint) "
            "VALUES ('busy', '1', ?)",
            (self._blob({"phase": "execution", "branch:to:qa": None}),),
        )
        conn.commit()
        conn.close()

        r = client.post("/api/threads/run", json={"thread_id": "r1", "brief": "y"}, headers=h)
        assert r.status_code == 200
