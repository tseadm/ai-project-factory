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

    # Сброс кэша настроек (lru_cache) после смены env
    from factory.config import get_settings
    get_settings.cache_clear()

    from fastapi.testclient import TestClient
    from factory.web.app import app

    with TestClient(app) as tc:
        yield tc

    get_settings.cache_clear()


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


# ---------------------------------------------------------------------------
# Потоки
# ---------------------------------------------------------------------------

def test_run_and_list_threads(client):
    # Сначала пусто
    r = client.get("/api/threads")
    assert r.status_code == 200
    assert r.json()["threads"] == []

    # Запускаем поток в mock-режиме (auto-approve -> пройдёт весь граф)
    r = client.post("/api/threads/run", json={"thread_id": "web-test", "brief": ""})
    assert r.status_code == 200
    body = r.json()
    assert body["thread_id"] == "web-test"
    assert body["phase"] in ("ideation", "planning", "execution", "qa", "reporting")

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


def test_resume_unknown_thread(client):
    r = client.post("/api/threads/resume", json={"thread_id": "no-such-thread"})
    assert r.status_code == 404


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


def test_favicon(client):
    r = client.get("/favicon.ico")
    assert r.status_code == 200
    assert "image/svg" in r.headers.get("content-type", "")
