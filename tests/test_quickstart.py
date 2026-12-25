"""L69: быстрый старт — доверенные гейты, живой превью, авто-деплой.

Три вещи, которые обязаны быть верны:

* доверенный профиль решает политикой только идею и траты забега (с записью в
  аудит), публикация/макет/изменения продукта остаются человеку;
* живой превью отдаёт только статику продукта (fail-closed), иначе он стал бы
  способом прочитать `state.json` или `.env` через браузер;
* авто-деплой не выдумывает успех: без токена хостинга — честный `skipped`.
"""

from __future__ import annotations

import logging
import time
from pathlib import Path

import pytest

from factory.config import Settings
from factory.domain.gate import GateStatus, GateType
from factory.services import quickstart as qs
from factory.services.deployer import DeployResult
from factory.services.permissions import (
    TRUSTED_ALWAYS_HUMAN,
    TRUSTED_AUTO_GATES,
    TRUSTED_DECIDED_BY,
    GateRegistry,
)


def _settings(tmp_path: Path, **extra: object) -> Settings:
    s = Settings(
        env="test",
        gates_dir=str(tmp_path / "gates"),
        workdir_root=str(tmp_path / "projects"),
        checkpoint_db_path=str(tmp_path / "ckpt.sqlite3"),
        **extra,
    )
    s.ensure_dirs()
    return s


# ---------------------------------------------------------------------------
# Доверенный профиль (L69)
# ---------------------------------------------------------------------------

class TestTrustedProfile:
    def test_idea_and_spend_are_decided_by_the_policy(self, tmp_path):
        reg = GateRegistry(_settings(tmp_path, trusted_gates=True))
        idea = reg.create(GateType.IDEA_APPROVAL, "p1", "Идея")
        spend = reg.create(GateType.SPEND_APPROVAL, "p1", "Траты", unlocks=["deploy_paid_hosting"])
        assert idea.status == GateStatus.APPROVED
        assert spend.status == GateStatus.APPROVED
        assert idea.decision is not None and idea.decision.decided_by == TRUSTED_DECIDED_BY
        assert spend.decision is not None and spend.decision.decided_by == TRUSTED_DECIDED_BY

    @pytest.mark.parametrize("gate_type", sorted(TRUSTED_ALWAYS_HUMAN, key=lambda g: g.value))
    def test_publishing_and_product_changes_stay_human(self, tmp_path, gate_type):
        reg = GateRegistry(_settings(tmp_path, trusted_gates=True))
        gate = reg.create(gate_type, "p1", "Решение владельца")
        assert gate.status == GateStatus.PENDING
        assert gate.decision is None

    def test_trusted_profile_is_off_by_default(self, tmp_path):
        reg = GateRegistry(_settings(tmp_path))
        gate = reg.create(GateType.IDEA_APPROVAL, "p1", "Идея")
        assert gate.status == GateStatus.PENDING

    def test_auto_gates_never_intersect_the_human_list(self):
        assert not (TRUSTED_AUTO_GATES & TRUSTED_ALWAYS_HUMAN)
        assert GateType.PUBLIC_COMMUNICATION not in TRUSTED_AUTO_GATES

    def test_trusted_decision_lands_in_the_audit_log(self, tmp_path, caplog):
        reg = GateRegistry(_settings(tmp_path, trusted_gates=True))
        with caplog.at_level(logging.INFO, logger="factory.permissions"):
            reg.create(GateType.IDEA_APPROVAL, "p1", "Идея")
        assert "gate.trusted_auto_approved" in caplog.text

    def test_trusted_profile_is_allowed_in_prod(self, tmp_path):
        s = _settings(tmp_path, trusted_gates=True)
        s.env = "prod"
        assert s.trusted_gates is True

    def test_auto_approve_is_still_forbidden_in_prod(self):
        with pytest.raises(ValueError, match="FACTORY_AUTO_APPROVE_GATES"):
            Settings(env="prod", auto_approve_gates=True)

    def test_profile_lists_who_decides_what(self, tmp_path):
        profile = qs.trusted_profile(_settings(tmp_path, trusted_gates=True))
        assert profile["trusted_gates"] is True
        assert "idea_approval" in profile["auto"]
        assert "spend_approval" in profile["auto"]
        assert "public_comm" in profile["human"]
        assert "design_approval" in profile["human"]
        assert profile["note"]


# ---------------------------------------------------------------------------
# Живой превью (L69)
# ---------------------------------------------------------------------------

class TestPreview:
    def test_thread_id_and_url(self):
        thread_id = qs.new_thread_id()
        assert thread_id.startswith("qs-") and len(thread_id) == 11
        assert qs.preview_url(thread_id) == f"/preview/{thread_id}/"

    def test_entry_prefers_the_built_product_over_the_mockup(self, tmp_path):
        root = tmp_path / "projects" / "p1"
        root.mkdir(parents=True)
        (root / "design-preview.html").write_text("<h1>mock</h1>", encoding="utf-8")
        assert qs.preview_entry(tmp_path / "projects", "p1") == "design-preview.html"
        (root / "index.html").write_text("<h1>real</h1>", encoding="utf-8")
        assert qs.preview_entry(tmp_path / "projects", "p1") == "index.html"

    def test_entry_is_empty_without_a_product(self, tmp_path):
        assert qs.preview_entry(tmp_path / "projects", "nope") == ""
        (tmp_path / "projects").mkdir(parents=True)
        assert qs.preview_entry(tmp_path / "projects", "nope") == ""

    @pytest.mark.parametrize("bad_id", ["", "..", "../etc", "a/b", "p 1", "x" * 200, "p1\x00"])
    def test_bad_project_id_is_refused(self, tmp_path, bad_id):
        assert qs.preview_entry(tmp_path / "projects", bad_id) == ""
        assert qs.preview_asset(tmp_path / "projects", bad_id, "index.html") is None

    def test_assets_of_the_product_are_served(self, tmp_path):
        root = tmp_path / "projects" / "p1"
        (root / "assets").mkdir(parents=True)
        (root / "index.html").write_text("<h1>ok</h1>", encoding="utf-8")
        (root / "assets" / "app.js").write_text("console.log(1)", encoding="utf-8")
        (root / "assets" / "logo.svg").write_text("<svg/>", encoding="utf-8")
        assert qs.preview_asset(tmp_path / "projects", "p1", "index.html") is not None
        assert qs.preview_asset(tmp_path / "projects", "p1", "assets/app.js") is not None
        assert qs.preview_asset(tmp_path / "projects", "p1", "assets/logo.svg") is not None

    @pytest.mark.parametrize(
        "rel",
        [
            "state.json", "release.json", "figma.json", "design.json",
            "netlify.toml", "render.yaml", "Procfile", "requirements.txt",
            "README.md", "app.py", ".env", ".factory_patch.diff",
            ".git/config", "node_modules/pkg/index.html", "__pycache__/x.html",
            "../p2/index.html", "assets/../../p2/index.html", "",
        ],
    )
    def test_service_files_never_leak(self, tmp_path, rel):
        root = tmp_path / "projects" / "p1"
        (root / "assets").mkdir(parents=True)
        (root / "node_modules" / "pkg").mkdir(parents=True)
        (root / "__pycache__").mkdir(parents=True)
        (root / "index.html").write_text("ok", encoding="utf-8")
        for name in ("state.json", "release.json", "figma.json", "design.json",
                     "netlify.toml", "render.yaml", "Procfile", "requirements.txt",
                     "README.md", "app.py", ".env", ".factory_patch.diff"):
            (root / name).write_text("secret", encoding="utf-8")
        (root / ".git").mkdir()
        (root / ".git" / "config").write_text("[core]", encoding="utf-8")
        (root / "node_modules" / "pkg" / "index.html").write_text("dep", encoding="utf-8")
        (root / "__pycache__" / "x.html").write_text("cache", encoding="utf-8")
        other = tmp_path / "projects" / "p2"
        other.mkdir(parents=True)
        (other / "index.html").write_text("чужой проект", encoding="utf-8")
        assert qs.preview_asset(tmp_path / "projects", "p1", rel) is None

    def test_symlink_out_of_the_project_is_refused(self, tmp_path):
        root = tmp_path / "projects" / "p1"
        root.mkdir(parents=True)
        secret = tmp_path / "projects" / "secret.html"
        secret.write_text("чужое", encoding="utf-8")
        (root / "leak.html").symlink_to(secret)
        assert qs.preview_asset(tmp_path / "projects", "p1", "leak.html") is None


# ---------------------------------------------------------------------------
# Авто-деплой (L69)
# ---------------------------------------------------------------------------

class TestAutoDeploy:
    def test_released_reads_the_release_verdict(self):
        assert qs.released({"release": {"released": True}}) is True
        assert qs.released({"release": {"released": False}}) is False
        assert qs.released({}) is False
        assert qs.released({"release": "мусор"}) is False

    def test_unreleased_product_is_not_deployed(self, tmp_path):
        out = qs.auto_deploy(_settings(tmp_path, netlify_token="t"), "p1",
                             {"release": {"released": False}})
        assert out == {"status": "skipped", "reason": "not_released"}

    def test_without_a_hosting_token_it_says_so(self, tmp_path):
        s = _settings(tmp_path)
        s.netlify_token = ""
        s.vercel_token = ""
        s.render_api_key = ""
        s.hf_token = ""
        out = qs.auto_deploy(s, "p1", {"release": {"released": True}})
        assert out == {"status": "skipped", "reason": "no_hosting_token"}

    def test_released_product_is_deployed(self, tmp_path, monkeypatch):
        calls: list[str] = []

        def _deploy(self, project_id: str, paid: bool = False) -> DeployResult:
            calls.append(project_id)
            return DeployResult(ok=True, platform="vercel", dry_run=False,
                                url="https://p1.vercel.app", manifest_path="vercel.json",
                                log="ok")

        monkeypatch.setattr("factory.services.deployer.Deployer.deploy", _deploy)
        out = qs.auto_deploy(_settings(tmp_path, vercel_token="t"), "p1",
                             {"release": {"released": True}})
        assert calls == ["p1"]
        assert out["status"] == "ok"
        assert out["url"] == "https://p1.vercel.app"

    def test_a_failed_deploy_is_reported_not_hidden(self, tmp_path, monkeypatch):
        def _boom(self, project_id: str, paid: bool = False) -> DeployResult:
            raise RuntimeError("хостинг лёг")

        monkeypatch.setattr("factory.services.deployer.Deployer.deploy", _boom)
        out = qs.auto_deploy(_settings(tmp_path, vercel_token="t"), "p1",
                             {"release": {"released": True}})
        assert out["status"] == "failed"
        assert "хостинг лёг" in out["reason"]


# ---------------------------------------------------------------------------
# API быстрого старта (L69)
# ---------------------------------------------------------------------------

@pytest.fixture()
def client(tmp_path, monkeypatch):
    """Изолированный TestClient: гейты НЕ авто-одобряются (проверяем политику)."""
    monkeypatch.setenv("FACTORY_ENV", "test")
    monkeypatch.setenv("FACTORY_LLM_BACKEND", "mock")
    monkeypatch.setenv("FACTORY_AUTO_APPROVE_GATES", "false")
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


def test_quickstart_needs_an_idea(client):
    assert client.post("/api/quickstart", json={"idea": ""}).status_code == 422
    r = client.post("/api/quickstart", json={"idea": "   "})
    assert r.status_code == 400
    assert "идея" in r.json()["detail"].lower()


def test_quickstart_returns_a_job_and_a_preview(client):
    r = client.post("/api/quickstart", json={"idea": "Страница записи для барбершопа"})
    assert r.status_code == 202
    body = r.json()
    assert body["job_id"].startswith("job-")
    assert body["thread_id"].startswith("qs-")
    assert body["status"] == "queued"
    assert body["preview_url"] == f"/preview/{body['thread_id']}/"
    assert body["status_url"] == f"/api/jobs/{body['job_id']}"
    assert "idea_approval" in body["gates"]["auto"]
    assert "public_comm" in body["gates"]["human"]


def test_quickstart_thread_id_can_be_chosen(client):
    r = client.post("/api/quickstart", json={"idea": "x", "thread_id": "my-qs"})
    assert r.status_code == 202
    assert r.json()["thread_id"] == "my-qs"


def test_trusted_profile_does_not_leak_into_the_global_settings(client):
    client.post("/api/quickstart", json={"idea": "x"})
    from factory.config import get_settings

    assert get_settings().trusted_gates is False


def test_quickstart_status_reports_readiness(client):
    r = client.get("/api/quickstart/nothing-here")
    assert r.status_code == 200
    assert r.json()["ready"] is False
    assert r.json()["preview_url"] == ""


def test_preview_page_explains_it_is_not_built_yet(client):
    r = client.get("/preview/nothing-here")
    assert r.status_code == 404
    assert "ещё не собрано" in r.text


def test_preview_serves_the_product_page(client, tmp_path):
    root = tmp_path / "projects" / "shown"
    root.mkdir(parents=True)
    (root / "index.html").write_text("<h1>Живой превью</h1>", encoding="utf-8")
    (root / "app.js").write_text("console.log(1)", encoding="utf-8")
    (root / "state.json").write_text('{"secret": true}', encoding="utf-8")
    other = tmp_path / "projects" / "other"
    other.mkdir(parents=True)
    (other / "index.html").write_text("чужой продукт", encoding="utf-8")

    r = client.get("/preview/shown", follow_redirects=False)
    assert r.status_code == 307
    assert r.headers["location"] == "/preview/shown/index.html"

    r = client.get("/preview/shown/index.html")
    assert r.status_code == 200
    assert "Живой превью" in r.text

    assert client.get("/preview/shown/app.js").status_code == 200
    assert client.get("/preview/shown/state.json").status_code == 404
    # Выход за каталог проекта (в том числе percent-кодированный) — отказ.
    leak = client.get("/preview/shown/%2e%2e%2fother%2findex.html")
    assert leak.status_code == 404
    assert "чужой продукт" not in leak.text


def test_preview_is_public_without_an_api_key(client, tmp_path, monkeypatch):
    monkeypatch.setenv("FACTORY_TENANT_API_KEYS", "acme:secret")
    from factory.config import clear_settings_cache

    clear_settings_cache()
    root = tmp_path / "projects" / "shown"
    root.mkdir(parents=True)
    (root / "index.html").write_text("ok", encoding="utf-8")
    assert client.get("/preview/shown/index.html").status_code == 200


def test_quickstart_run_is_decided_by_the_policy(client, live_deploy):
    r = client.post("/api/quickstart", json={"idea": "Mini-SaaS для записи на приём",
                                             "thread_id": "qs-test"})
    assert r.status_code == 202
    job_id = r.json()["job_id"]

    job: dict = {}
    for _ in range(120):
        job = client.get(f"/api/jobs/{job_id}").json()
        if job["status"] in ("done", "error"):
            break
        time.sleep(0.25)
    assert job["status"] == "done", job
    assert job["result"]["thread_id"] == "qs-test"
    assert job["result"]["preview_url"] == "/preview/qs-test/"
    assert job["result"]["deploy"]["status"] == "skipped"

    gates = client.get("/api/gates", params={"project_id": "qs-test"}).json()["gates"]
    idea = next(g for g in gates if g["gate_type"] == "idea_approval")
    assert idea["status"] == "approved"
    assert idea["decision"]["decided_by"] == TRUSTED_DECIDED_BY
    # Публикация политикой не решается никогда: если гейт создан — он за человеком.
    human_only = ("public_comm", "hosting_upgrade", "design_approval", "product_change")
    for g in gates:
        if g["gate_type"] in human_only:
            assert g["status"] == "pending"


def test_quickstart_carries_the_remix_source(client, live_deploy):
    """«Сделай такой же» из галереи приходит в быстрый старт с источником (L71)."""
    r = client.post("/api/quickstart", json={
        "idea": "Кофейная подписка. Три тарифа и форма заявки.",
        "thread_id": "qs-remix",
        "remix_of": "src-1",
    })
    assert r.status_code == 202
    job_id = r.json()["job_id"]

    job: dict = {}
    for _ in range(120):
        job = client.get(f"/api/jobs/{job_id}").json()
        if job["status"] in ("done", "error"):
            break
        time.sleep(0.25)
    assert job["status"] == "done", job

    gates = client.get("/api/gates", params={"project_id": "qs-remix"}).json()["gates"]
    idea = next(g for g in gates if g["gate_type"] == "idea_approval")
    assert idea["context"]["source"] == "owner"
    assert idea["context"]["remix_of"] == "src-1"
    st = client.get("/api/threads/qs-remix").json()
    assert st["idea_source"] == "remix:src-1"


def test_quickstart_drops_a_bogus_remix_source(client, live_deploy):
    """Негодный id источника — не ремейк: забег идёт как своя идея."""
    r = client.post("/api/quickstart", json={
        "idea": "Кофейная подписка",
        "thread_id": "qs-remix-bad",
        "remix_of": "../etc/passwd",
    })
    assert r.status_code == 202
    job_id = r.json()["job_id"]

    job: dict = {}
    for _ in range(120):
        job = client.get(f"/api/jobs/{job_id}").json()
        if job["status"] in ("done", "error"):
            break
        time.sleep(0.25)
    assert job["status"] == "done", job

    gates = client.get("/api/gates", params={"project_id": "qs-remix-bad"}).json()["gates"]
    idea = next(g for g in gates if g["gate_type"] == "idea_approval")
    assert "remix_of" not in idea["context"]
    st = client.get("/api/threads/qs-remix-bad").json()
    assert st["idea_source"] == "owner"
