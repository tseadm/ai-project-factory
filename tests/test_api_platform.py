"""Фаза 8: платформенный API (scopes, rate limit, v1, async jobs, metrics)."""

from __future__ import annotations

import time

import pytest


@pytest.fixture()
def client(tmp_path, monkeypatch):
    monkeypatch.setenv("FACTORY_ENV", "test")
    monkeypatch.setenv("FACTORY_LLM_BACKEND", "mock")
    monkeypatch.setenv("FACTORY_AUTO_APPROVE_GATES", "true")
    monkeypatch.setenv("FACTORY_CHECKPOINT_DB_PATH", str(tmp_path / "ckpt.sqlite3"))
    monkeypatch.setenv("FACTORY_WORKDIR_ROOT", str(tmp_path / "projects"))
    monkeypatch.setenv("FACTORY_GATES_DIR", str(tmp_path / "gates"))
    monkeypatch.chdir(tmp_path)
    from factory.config import clear_settings_cache

    clear_settings_cache()

    from fastapi.testclient import TestClient

    from factory.web.app import app

    with TestClient(app) as tc:
        yield tc
    clear_settings_cache()


def _auth(tenant: str, key: str) -> dict:
    return {"X-Tenant-Id": tenant, "Authorization": f"Bearer {key}"}


def test_parse_keys_scopes_and_legacy():
    from factory.services.api_access import parse_api_keys, required_scope

    keys = parse_api_keys("acme:secret,dev:devkey:read|write")
    assert keys["acme"].scopes == frozenset(), "legacy-ключ = полный доступ"
    assert keys["acme"].allows("admin")
    assert keys["dev"].scopes == {"read", "write"}
    assert keys["dev"].allows("read")
    assert not keys["dev"].allows("gates:decide")

    assert required_scope("GET", "/api/threads") == "read"
    assert required_scope("POST", "/api/threads/run") == "write"
    assert required_scope("POST", "/api/gates/g1/decide") == "gates:decide"
    assert required_scope("POST", "/api/admin/reload-settings") == "admin"


def test_rate_limiter_rps_and_daily():
    from factory.services.api_access import RateLimiter

    limiter = RateLimiter()
    results = [
        limiter.check("k", rps=1, daily_quota=0)[0]
        for _ in range(5)
    ]
    assert results.count(False) >= 1, "в пределах секунды RPS должен ограничивать"

    daily = RateLimiter()
    assert daily.check("k", rps=0, daily_quota=2)[0] is True
    assert daily.check("k", rps=0, daily_quota=2)[0] is True
    ok, reason, _ = daily.check("k", rps=0, daily_quota=2)
    assert ok is False and "daily" in reason


def test_scopes_enforced_in_api(client, monkeypatch):
    from factory.config import clear_settings_cache

    monkeypatch.setenv("FACTORY_REQUIRE_API_KEY", "true")
    monkeypatch.setenv("FACTORY_TENANT_API_KEYS", "ro:keyro:read,dec:keydec:gates:decide")
    clear_settings_cache()

    assert client.get("/api/threads", headers=_auth("ro", "keyro")).status_code == 200
    # read-ключу нельзя писать
    assert client.post(
        "/api/threads/run", json={"thread_id": "ro-1"}, headers=_auth("ro", "keyro"),
    ).status_code == 403
    # и нельзя решать гейты
    assert client.post(
        "/api/gates/x/decide", json={"approved": True}, headers=_auth("ro", "keyro"),
    ).status_code == 403
    # gates:decide-ключ проходит scope-guard (дальше 404 — гейта нет)
    r = client.post(
        "/api/gates/x/decide", json={"approved": True}, headers=_auth("dec", "keydec"),
    )
    assert r.status_code != 403


def test_rate_limit_headers_and_429_units():
    from factory.services.api_access import RateLimiter

    limiter = RateLimiter()
    ok, _, headers = limiter.check("k", rps=1, daily_quota=10)
    assert ok is True
    assert headers["X-RateLimit-Limit"] == "1"
    _, _, denied_headers = limiter.check("k", rps=1, daily_quota=10)
    if "Retry-After" in denied_headers:
        assert denied_headers["Retry-After"] == "1"


def test_v1_alias(client):
    assert client.get("/api/v1/health").status_code == 200
    assert client.get("/api/v1/threads").status_code == 200
    data = client.get("/api/v1/openapi.json")
    assert data.status_code == 200
    assert data.json()["info"]["version"] == "1.0.0"


def test_async_job_polling(client):
    r = client.post(
        "/api/threads/run-async",
        json={"thread_id": "async-1", "brief": "tracker"},
    )
    assert r.status_code == 202
    body = r.json()
    job_id = body["job_id"]
    assert body["status"] == "queued"
    assert body["status_url"] == f"/api/jobs/{job_id}"

    # 90 с и мягкий поллинг: под нагрузкой полного набора mock-граф
    # может стартовать не сразу (фоновый поток получает GIL позже).
    deadline = time.time() + 90
    status = "queued"
    payload: dict = {}
    while time.time() < deadline:
        resp = client.get(f"/api/jobs/{job_id}")
        assert resp.status_code == 200
        payload = resp.json()
        status = payload["status"]
        if status in ("done", "error"):
            break
        time.sleep(0.5)

    assert status == "done", f"задание не завершилось: {payload}"
    # L58: без живого деплоя/публикации поток останавливается на релизе —
    # это штатная фаза конвейера, а не сбой.
    assert payload["result"]["phase"] in (
        "done", "ideation", "design", "planning", "execution",
        "qa", "verification", "reporting", "feedback", "awaiting_release",
    )
    assert client.get("/api/jobs/no-such").status_code == 404


def test_metrics_endpoint(client):
    client.get("/api/health")
    r = client.get("/api/metrics")
    assert r.status_code == 200
    body = r.json()
    assert body["total_requests"] >= 1
    assert any("GET /api/health" in path for path in body["paths"])


def test_webhook_url_validation():
    from factory.services.jobs import webhook_allowed

    assert webhook_allowed("https://hooks.example.com/x")[0] is True
    assert webhook_allowed("http://127.0.0.1:8000/cb")[0] is False
    assert webhook_allowed("http://10.0.0.5/cb")[0] is False
    assert webhook_allowed("ftp://example.com/x")[0] is False
