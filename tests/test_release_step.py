"""L58: появление продукта в свет — обязательный шаг конвейера.

До этого раунда публикация была опцией: при неодобренном гейте
PUBLIC_COMMUNICATION `_route_after_growth` вёл поток прямо в reporting, и
фабрика отчитывалась о продукте, которого никто не видел (с рекомендацией
continue/kill по нулевым метрикам). Теперь между growth/publish и отчётом
стоит узел `release`: он детерминированно решает, вышел продукт в свет или
нет, и без выхода поток останавливается на фазе `awaiting_release`.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from factory.domain.gate import GateType
from factory.services import release


@pytest.fixture()
def env(tmp_path, monkeypatch):
    """Герметичный mock-режим: свои каталоги, БД чекпоинтов и гейты."""
    monkeypatch.setenv("FACTORY_ENV", "test")
    monkeypatch.setenv("FACTORY_LLM_BACKEND", "mock")
    monkeypatch.setenv("FACTORY_AUTO_APPROVE_GATES", "true")
    monkeypatch.setenv("FACTORY_CHECKPOINT_DB_PATH", str(tmp_path / "ckpt.sqlite3"))
    monkeypatch.setenv("FACTORY_WORKDIR_ROOT", str(tmp_path / "projects"))
    monkeypatch.setenv("FACTORY_GATES_DIR", str(tmp_path / "gates"))
    from factory.config import clear_settings_cache

    clear_settings_cache()
    yield tmp_path
    clear_settings_cache()


# ------------------------------------------------------------------ сервис


def test_live_deploy_url_is_release():
    report = release.evaluate({"ok": True, "dry_run": False, "url": "https://p.dev"})
    assert report.released is True
    assert report.live_url == "https://p.dev"
    assert report.channels == ()
    assert "https://p.dev" in report.as_line()


def test_dry_run_deploy_is_not_release():
    """Манифест на диске — не публичный адрес."""
    report = release.evaluate({"ok": True, "platform": "vercel", "dry_run": True, "url": ""})
    assert report.released is False
    assert "dry-run" in report.reason
    assert "НЕ в свете" in report.as_line()


def test_deploy_without_token_names_the_flag():
    report = release.evaluate({"ok": True, "dry_run": True, "url": ""})
    assert "FACTORY_VERCEL_TOKEN" in report.reason


def test_missing_deploy_is_not_release():
    report = release.evaluate(None)
    assert report.released is False
    assert "деплой не выполнялся" in report.reason


def test_skipped_deploy_explains_verification():
    report = release.evaluate({"ok": False, "skipped": True, "reason": "verification_failed"})
    assert report.released is False
    assert "верификация не пройдена" in report.reason


@pytest.mark.parametrize(
    "reason,expected",
    [
        ("backend_not_hosted", "нужен бэкенд"),
        ("mobile_store_not_configured", "App Store"),
        ("no_git_remote", "git remote"),
    ],
)
def test_deploy_failure_reasons_are_human_readable(reason, expected):
    report = release.evaluate({"ok": False, "reason": reason})
    assert report.released is False
    assert expected in report.reason


def test_live_publication_record_is_release():
    report = release.evaluate(
        None, [{"platform": "telegram", "dry_run": False, "external_id": "42"}]
    )
    assert report.released is True
    assert report.channels == ("telegram",)
    assert "Telegram" in report.as_line()


def test_dry_run_publication_is_not_release():
    """`dry_run: True` в записи публикации — черновик, а не выход в свет."""
    report = release.evaluate(None, [{"platform": "telegram", "dry_run": True}])
    assert report.released is False
    assert report.channels == ()


def test_failed_publication_is_not_release():
    records = [
        {"platform": "telegram", "dry_run": False, "error": "401 Unauthorized"},
        {"platform": "web", "dry_run": False, "status": "error"},
    ]
    report = release.evaluate(None, records)
    assert report.released is False


def test_package_on_disk_and_video_queue_are_not_release():
    """Пакет Product Hunt и очередь ролика aicon никого не увидели."""
    records = [
        {"platform": "producthunt", "dry_run": False, "status": "package_ready"},
        {"kind": "video", "platform": "tiktok", "dry_run": True, "status": "enqueued"},
    ]
    assert release.evaluate(None, records).released is False


def test_non_public_platforms_are_ignored():
    assert release.public_channels([{"platform": "producthunt", "dry_run": False}], []) == []


def test_sent_outreach_letter_is_email_channel():
    log = [{"lead_id": "l1", "status": "sent", "dry_run": False}]
    report = release.evaluate(None, [], log)
    assert report.released is True
    assert report.channels == ("email",)


@pytest.mark.parametrize("status", ["denied", "suppressed", "duplicate", "throttled", "error"])
def test_unsent_outreach_is_not_release(status):
    log = [{"lead_id": "l1", "status": status}]
    assert release.evaluate(None, [], log).released is False


def test_dry_run_outreach_is_not_release():
    log = [{"lead_id": "l1", "status": "sent", "dry_run": True}]
    assert release.evaluate(None, [], log).released is False


def test_channels_are_deduplicated():
    records = [
        {"platform": "telegram", "dry_run": False},
        {"platform": "telegram", "dry_run": False},
        {"platform": "web", "dry_run": False},
    ]
    assert release.public_channels(records, []) == ["telegram", "web"]


def test_pending_gate_is_named_as_the_obstacle():
    report = release.evaluate(
        {"ok": True, "dry_run": True, "url": ""},
        None,
        None,
        gate_id="gate-x-1",
        gate_approved=False,
    )
    assert report.gate_id == "gate-x-1"
    assert "gate-x-1" in report.reason
    assert "решения владельца" in report.reason


def test_approved_gate_is_not_blamed():
    """Гейт одобрен — значит мешает уже не он, а хостинг; гейт в причине не называется."""
    report = release.evaluate(
        {"ok": True, "dry_run": True, "url": ""},
        None,
        None,
        gate_id="gate-x-1",
        gate_approved=True,
    )
    assert report.released is False
    assert "gate-x-1" not in report.reason
    assert "решения владельца" not in report.reason
    assert "dry-run" in report.reason


def test_no_facts_at_all_names_the_missing_public_entry():
    report = release.evaluate(None, None, None)
    assert report.released is False
    assert "деплой не выполнялся" in report.reason


def test_empty_deploy_verdict_explains_itself():
    """Деплой ok и не dry-run, но без адреса — это не релиз, и причина названа."""
    report = release.evaluate({"ok": True, "dry_run": False, "url": ""}, None, None)
    assert report.released is False
    assert "не вернул публичный адрес" in report.reason


def test_report_roundtrip_survives_as_dict():
    report = release.evaluate({"ok": True, "dry_run": False, "url": "https://p.dev"})
    data = report.as_dict()
    assert data["released"] is True
    assert data["channels"] == []
    assert data["checked_at"]
    assert "в свете" in release.release_line(data)


def test_release_line_without_verdict():
    assert "не проверялось" in release.release_line(None)
    assert "не проверялось" in release.release_line({})


def test_release_file_roundtrip(tmp_path):
    project = release.project_dir(tmp_path / "projects", "abcdefghij" * 5)
    assert project.name == ("abcdefghij" * 5)[:32]
    path = release.write_release(project, {"released": True, "live_url": "https://x.dev"})
    assert path.exists()
    assert release.read_release(project)["live_url"] == "https://x.dev"
    assert release.read_release(tmp_path / "nope") == {}


def test_broken_release_file_is_empty(tmp_path):
    project = tmp_path / "p"
    project.mkdir()
    (project / release.RELEASE_FILE).write_text("{не json", encoding="utf-8")
    assert release.read_release(project) == {}


# ------------------------------------------------------------------ узел


class _GateStub:
    def __init__(self, approved: bool = False):
        self._approved = approved

    def is_approved(self) -> bool:
        return self._approved


class _Gates:
    def __init__(self, gate: _GateStub | None = None):
        self.gate = gate

    def load(self, gate_id: str):
        return self.gate if gate_id else None


class _Deps:
    """Минимальный носитель зависимостей: release_node нужны гейты и workdir."""

    def __init__(self, tmp_path: Path, gate: _GateStub | None = None):
        self.gates = _Gates(gate)
        self.workdir_root = str(tmp_path / "projects")


def test_release_node_stops_without_light(tmp_path):
    from factory.graph.nodes import release_node

    deps = _Deps(tmp_path)
    out = release_node(
        {"project_id": "rn", "deploy_result": {"ok": True, "dry_run": True, "url": ""}}, deps
    )
    assert out["phase"] == "awaiting_release"
    assert out["release"]["released"] is False
    assert out["audit_log"][0].startswith("release blocked")
    assert release.read_release(release.project_dir(deps.workdir_root, "rn"))["released"] is False


def test_release_node_marks_released_with_live_url(tmp_path):
    from factory.graph.nodes import release_node

    deps = _Deps(tmp_path)
    out = release_node(
        {
            "project_id": "rn2",
            "deploy_result": {"ok": True, "dry_run": False, "url": "https://x.dev"},
        },
        deps,
    )
    assert out["phase"] == "release"
    assert out["release"]["released"] is True
    assert out["release"]["live_url"] == "https://x.dev"
    assert out["audit_log"][0].startswith("released:")


def test_release_node_names_pending_gate(tmp_path):
    from factory.graph.nodes import release_node

    deps = _Deps(tmp_path, gate=_GateStub(approved=False))
    out = release_node(
        {"project_id": "rn3", "publish_gate_id": "gate-pub-1", "published": []}, deps
    )
    assert out["release"]["released"] is False
    assert "gate-pub-1" in out["release"]["reason"]


def test_release_node_accepts_live_publication(tmp_path):
    from factory.graph.nodes import release_node

    deps = _Deps(tmp_path, gate=_GateStub(approved=True))
    out = release_node(
        {
            "project_id": "rn4",
            "publish_gate_id": "gate-pub-2",
            "published": [{"platform": "telegram", "dry_run": False, "gate_id": "gate-pub-2"}],
        },
        deps,
    )
    assert out["release"]["released"] is True
    assert out["release"]["channels"] == ["telegram"]
    assert "telegram" in out["audit_log"][0].lower()


# ------------------------------------------------------------------ граф


def test_release_is_a_graph_node(env):
    from factory.graph.builder import create_factory_graph

    g = create_factory_graph()
    try:
        assert "release" in set(g.graph.get_graph().nodes)
    finally:
        g.close()


def test_route_after_growth_goes_to_release_without_approval(env):
    """Неодобренный гейт публикации больше не ведёт прямо в отчёт."""
    from factory.graph.builder import create_factory_graph

    g = create_factory_graph()
    try:
        assert g._route_after_growth({"publish_gate_id": ""}) == "release"
        gate = g.gates.create(
            gate_type=GateType.PUBLIC_COMMUNICATION,
            project_id="route-pub",
            description="публикация черновика",
            context={},
            unlocks=["publish:telegram"],
        )
        assert g._route_after_growth({"publish_gate_id": gate.gate_id}) == "release"
        g.gates.decide(gate.gate_id, approved=True, decided_by="test")
        assert g._route_after_growth({"publish_gate_id": gate.gate_id}) == "publish"
    finally:
        g.close()


def test_route_after_release_needs_light(env):
    from factory.graph.builder import create_factory_graph

    g = create_factory_graph()
    try:
        assert g._route_after_release({}) == "end"
        assert g._route_after_release({"release": {"released": False}}) == "end"
        assert g._route_after_release({"release": {"released": True}}) == "reporting"
    finally:
        g.close()


def test_pipeline_stops_without_release(env):
    """Без живого деплоя и публикации ни отчёта, ни kill/continue не будет."""
    from factory.graph.builder import create_factory_graph

    g = create_factory_graph()
    try:
        out = g.run("rel-stop", initial={"project_id": "rel-stop", "thread_id": "rel-stop"})
        assert out["phase"] == "awaiting_release"
        assert out.get("release", {}).get("released") is False
        assert not out.get("latest_report"), "Отчёт при пустом релизе — самообман"
        assert not out.get("kill_continue_gate_id"), "kill/continue без релиза не решаем"
        assert out.get("growth_draft"), "growth по-прежнему выполняется"
        project = Path(g.settings.workdir_root) / "rel-stop"
        assert (project / release.RELEASE_FILE).exists()
    finally:
        g.close()


def test_pipeline_reaches_report_with_live_deploy(env, live_deploy):
    from factory.graph.builder import create_factory_graph

    g = create_factory_graph()
    try:
        out = g.run("rel-ok", initial={"project_id": "rel-ok", "thread_id": "rel-ok"})
        assert out["phase"] == "done"
        assert out["release"]["released"] is True
        assert "vercel.app" in out["release"]["live_url"]
        assert out.get("latest_report")
        assert "Появление в свет" in (out.get("latest_report") or "")
        assert out.get("kill_continue_gate_id")
    finally:
        g.close()


def test_resume_finishes_release_after_hosting_token(env, monkeypatch):
    """Владелец добавил токен хостинга -> resume доводит релиз до отчёта (L58)."""
    from factory.graph.builder import create_factory_graph
    from factory.services.deployer import DeployResult

    def _dry(self, project_id: str, paid: bool = False) -> DeployResult:
        return DeployResult(ok=True, platform="vercel", dry_run=True, url="")

    def _live(self, project_id: str, paid: bool = False) -> DeployResult:
        return DeployResult(ok=True, platform="vercel", dry_run=False,
                            url=f"https://{project_id}.vercel.app")

    g = create_factory_graph()
    try:
        monkeypatch.setattr("factory.services.deployer.Deployer.deploy", _dry)
        out = g.run("rel-res", initial={"project_id": "rel-res", "thread_id": "rel-res"})
        assert out["phase"] == "awaiting_release"
        assert not out.get("latest_report")

        monkeypatch.setattr("factory.services.deployer.Deployer.deploy", _live)
        after = g.run("rel-res")
        assert after["phase"] == "done"
        assert after["release"]["released"] is True
        assert "rel-res.vercel.app" in after["release"]["live_url"]
        assert after.get("latest_report"), "Отчёт появляется только после релиза"
        assert after.get("strategy"), "Стратегия считается после отчёта"
        assert Path(g.settings.workdir_root, "rel-res", release.RELEASE_FILE).exists()
    finally:
        g.close()


def test_resume_without_light_keeps_waiting(env):
    from factory.graph.builder import create_factory_graph

    g = create_factory_graph()
    try:
        out = g.run("rel-wait", initial={"project_id": "rel-wait", "thread_id": "rel-wait"})
        assert out["phase"] == "awaiting_release"
        after = g.run("rel-wait")
        assert after["phase"] == "awaiting_release"
        assert not after.get("latest_report")
        assert not after.get("published")
    finally:
        g.close()


def test_report_has_no_release_line_without_verdict(env):
    """reporting_node без вердикта о релизе не выдумывает строку (старые потоки)."""
    from factory.graph.builder import create_factory_graph
    from factory.graph.nodes import reporting_node

    g = create_factory_graph()
    try:
        out = reporting_node({"project_id": "no-rel", "shortlisted": []}, g.deps)
        assert "Появление в свет" not in (out.get("latest_report") or "")
    finally:
        g.close()


def test_report_prints_release_verdict(env):
    from factory.graph.builder import create_factory_graph
    from factory.graph.nodes import reporting_node

    g = create_factory_graph()
    try:
        state = {
            "project_id": "with-rel",
            "shortlisted": [],
            "release": {
                "released": True,
                "live_url": "https://with-rel.vercel.app",
                "channels": [],
                "reason": "",
            },
        }
        out = reporting_node(state, g.deps)
        report = out.get("latest_report") or ""
        assert "Появление в свет" in report
        assert "with-rel.vercel.app" in report
    finally:
        g.close()


def test_next_step_points_to_the_gate_when_it_is_pending():
    from factory.cli import _release_next_step

    step = _release_next_step(
        {
            "reason": "публикация ждёт решения владельца: гейт gate-1 (`factory gate decide`)",
            "gate_id": "gate-1",
        }
    )
    assert "gate-1" in step
    assert "gate decide" in step
    assert "resume" in step


def test_next_step_points_to_the_hosting_token_on_dry_run():
    from factory.cli import _release_next_step

    step = _release_next_step(
        {"reason": "деплой в dry-run: токена хостинга нет", "gate_id": ""}
    )
    assert ".env" in step
    assert "FACTORY_VERCEL_TOKEN" in step
    assert "gate decide" not in step


def test_next_step_points_to_deploy_when_verification_blocked():
    from factory.cli import _release_next_step

    step = _release_next_step({"reason": "деплой пропущен: верификация не пройдена"})
    assert "factory deploy" in step


def test_next_step_falls_back_to_resume():
    from factory.cli import _release_next_step

    step = _release_next_step({"reason": "деплой не удался"})
    assert "устраните причину" in step
    assert "resume" in step
