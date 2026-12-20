"""Изоляция арендаторов на уровне записей, а не только каталогов (L29).

Раньше изоляция была файловой: у каждого тенанта свой каталог гейтов и своя
БД чекпоинтов, но сама запись не знала, чья она. Значит общий каталог/БД
(или чекпоинт, случайно оказавшийся в общей базе) отдавали чужое без отказа,
а журнал отправок, `data/deploy` и снапшоты Notion были общими вообще на процесс.

Теперь владелец — часть записи:
  * `Gate.tenant_id` и `state["tenant_id"]`;
  * чтение/решение/запуск проверяют владельца и пишут отказ в аудит
    (`tenant.access_denied`), а не молча отдают данные;
  * `Settings(tenant_id=…)` сдвигает внутрь `data/tenants/<slug>/` ВСЕ
    хранилища: opt-out, журнал отправок, каталог деплоя, снапшоты Notion.
"""
from __future__ import annotations

import json
from pathlib import Path

import pytest


def _settings(tmp_path: Path, tenant: str = ""):
    """Настройки тенанта, но с ОДНИМИ И ТЕМИ ЖЕ путями на всех.

    Разные пути проверяет `test_config.py`; здесь важно именно то, что запись
    чужого владельца не читается даже из общего каталога и общей БД.
    """
    from factory.config import Settings

    s = Settings(tenant_id=tenant, llm_backend="mock", auto_approve_gates=False)
    s.gates_dir = tmp_path / "gates"
    s.workdir_root = tmp_path / "projects"
    s.checkpoint_db_path = tmp_path / "checkpoints.sqlite3"
    s.optout_path = tmp_path / "optout.json"
    s.outreach_sent_path = tmp_path / "outreach_sent.json"
    s.deploy_dir = tmp_path / "deploy"
    s.notion_snapshot_dir = tmp_path / "notion_snapshots"
    s.ensure_dirs()
    return s


def _registry(tmp_path: Path, tenant: str = ""):
    from factory.services.permissions import GateRegistry

    return GateRegistry(_settings(tmp_path, tenant))


def _spend_gate(registry, project_id: str = "p1"):
    from factory.domain.gate import GateType

    return registry.create(
        gate_type=GateType.SPEND_APPROVAL,
        project_id=project_id,
        description="растёт счёт за LLM",
    )


def _public_gate(registry, project_id: str = "p1"):
    from factory.domain.gate import GateType

    return registry.create(
        gate_type=GateType.PUBLIC_COMMUNICATION,
        project_id=project_id,
        description="пост в Telegram",
        unlocks=["publish:telegram"],
    )


class TestGateOwnership:
    """Гейт знает своего владельца, чужой не читается и не решается."""

    def test_gate_record_carries_owner_tenant(self, tmp_path):
        reg = _registry(tmp_path, "alpha")
        gate = _spend_gate(reg)
        raw = json.loads(
            (tmp_path / "gates" / f"{gate.gate_id}.json").read_text(encoding="utf-8")
        )
        assert raw["tenant_id"] == "alpha"

    def test_global_gate_has_no_tenant(self, tmp_path):
        reg = _registry(tmp_path, "")
        gate = _spend_gate(reg)
        raw = json.loads(
            (tmp_path / "gates" / f"{gate.gate_id}.json").read_text(encoding="utf-8")
        )
        assert raw["tenant_id"] == ""

    def test_foreign_tenant_cannot_load_gate(self, tmp_path):
        alpha = _registry(tmp_path, "alpha")
        gate = _spend_gate(alpha)
        beta = _registry(tmp_path, "beta")
        assert beta.load(gate.gate_id) is None
        # запись не тронута — владелец видит её как раньше
        assert alpha.load(gate.gate_id) is not None

    def test_foreign_load_is_audited(self, tmp_path, caplog):
        gate = _spend_gate(_registry(tmp_path, "alpha"))
        beta = _registry(tmp_path, "beta")
        with caplog.at_level("INFO"):
            assert beta.load(gate.gate_id) is None
        assert "tenant.access_denied" in caplog.text
        assert gate.gate_id in caplog.text

    def test_global_registry_cannot_read_tenant_gate(self, tmp_path):
        """Fail-closed в обе стороны: глобальный процесс — тоже «другой владелец»."""
        gate = _spend_gate(_registry(tmp_path, "alpha"))
        glob = _registry(tmp_path, "")
        assert glob.load(gate.gate_id) is None

    def test_list_gates_hides_foreign_gates(self, tmp_path, caplog):
        alpha = _registry(tmp_path, "alpha")
        mine = _spend_gate(alpha, project_id="a1")
        also_mine = _public_gate(alpha, project_id="a2")
        beta = _registry(tmp_path, "beta")
        theirs = _spend_gate(beta, project_id="b1")

        with caplog.at_level("INFO"):
            visible = beta.list_gates()
        assert [g.gate_id for g in visible] == [theirs.gate_id]
        assert "tenant.access_denied" in caplog.text

        ids = {g.gate_id for g in alpha.list_gates()}
        assert ids == {mine.gate_id, also_mine.gate_id}

    def test_foreign_tenant_cannot_decide(self, tmp_path):
        from factory.domain.gate import PermissionDenied

        alpha = _registry(tmp_path, "alpha")
        gate = _spend_gate(alpha)
        beta = _registry(tmp_path, "beta")
        with pytest.raises(PermissionDenied, match="другому тенанту"):
            beta.decide(gate.gate_id, approved=True)
        # решение не применилось: гейт всё ещё pending
        assert alpha.load(gate.gate_id).status.value == "pending"

    def test_foreign_decide_is_audited(self, tmp_path, caplog):
        from factory.domain.gate import PermissionDenied

        gate = _spend_gate(_registry(tmp_path, "alpha"))
        beta = _registry(tmp_path, "beta")
        with caplog.at_level("INFO"):
            with pytest.raises(PermissionDenied):
                beta.decide(gate.gate_id, approved=True)
        assert "tenant.access_denied" in caplog.text

    def test_require_denies_foreign_approved_gate(self, tmp_path):
        """Даже одобренный чужой гейт не разблокирует действие."""
        from factory.domain.gate import PermissionDenied

        alpha = _registry(tmp_path, "alpha")
        gate = _public_gate(alpha)
        alpha.decide(gate.gate_id, approved=True)
        fresh = alpha.load(gate.gate_id)
        assert fresh.is_approved()

        beta = _registry(tmp_path, "beta")
        with pytest.raises(PermissionDenied, match="другому тенанту"):
            beta.require(fresh, "publish:telegram")

    def test_owner_can_still_decide_and_require(self, tmp_path):
        alpha = _registry(tmp_path, "alpha")
        gate = _public_gate(alpha)
        decided = alpha.decide(gate.gate_id, approved=True)
        assert decided.status.value == "approved"
        alpha.require(alpha.load(gate.gate_id), "publish:telegram")

        # тот же файл не сломан соседом: второй тенант создаёт свой гейт
        beta = _registry(tmp_path, "beta")
        own = _spend_gate(beta, project_id="b1")
        assert beta.load(own.gate_id).tenant_id == "beta"


class TestTenantStorages:
    """`Settings(tenant_id=…)` уводит в каталог тенанта ВСЕ хранилища."""

    @staticmethod
    def _tenant(tenant: str):
        from factory.config import Settings

        return Settings(tenant_id=tenant)

    def test_global_settings_keep_shared_defaults(self):
        s = self._tenant("")
        assert s.optout_path == Path("data/optout.json")
        assert s.outreach_sent_path == Path("data/outreach_sent.json")
        assert s.deploy_dir == Path("data/deploy")
        assert s.notion_snapshot_dir == Path("data/notion_snapshots")

    def test_tenant_moves_outreach_journal(self):
        s = self._tenant("alpha")
        assert s.outreach_sent_path == Path("data/tenants/alpha/outreach_sent.json")

    def test_tenant_moves_deploy_and_notion_dirs(self):
        s = self._tenant("alpha")
        assert s.deploy_dir == Path("data/tenants/alpha/deploy")
        assert s.notion_snapshot_dir == Path("data/tenants/alpha/notion_snapshots")

    def test_two_tenants_share_no_storage(self):
        a, b = self._tenant("alpha"), self._tenant("beta")
        for field in (
            "workdir_root",
            "gates_dir",
            "checkpoint_db_path",
            "optout_path",
            "outreach_sent_path",
            "deploy_dir",
            "notion_snapshot_dir",
        ):
            assert getattr(a, field) != getattr(b, field), f"{field} общий у двух тенантов"

    def test_isolation_idempotent_for_every_storage(self):
        s = self._tenant("alpha")
        s2 = self._tenant("alpha")
        s2.deploy_dir = s.deploy_dir
        s2.notion_snapshot_dir = s.notion_snapshot_dir
        again = type(s2)(tenant_id="alpha", deploy_dir=s.deploy_dir,
                         notion_snapshot_dir=s.notion_snapshot_dir)
        assert again.deploy_dir == Path("data/tenants/alpha/deploy")
        assert again.notion_snapshot_dir == Path("data/tenants/alpha/notion_snapshots")


class TestThreadOwnership:
    """Поток (чекпоинт) знает владельца: чужой не читается и не запускается."""

    @staticmethod
    def _graph(tmp_path: Path, tenant: str):
        from factory.graph.builder import FactoryGraph

        return FactoryGraph(_settings(tmp_path, tenant))

    @staticmethod
    def _seed(graph, thread_id: str, values: dict) -> None:
        graph.graph.update_state({"configurable": {"thread_id": thread_id}}, values)

    def test_run_records_tenant_in_state(self, tmp_path, monkeypatch):
        g = self._graph(tmp_path, "alpha")
        captured: dict = {}

        def fake_invoke(payload, config=None):
            captured.update(payload)
            return payload

        monkeypatch.setattr(g.graph, "invoke", fake_invoke)
        try:
            g.run("t-new", {"project_id": "p1"})
        finally:
            g.close()
        assert captured["tenant_id"] == "alpha"

    def test_resume_records_tenant_in_state(self, tmp_path, monkeypatch):
        """Продолжение потока тоже помечает владельца (иначе чекпоинт «ничей»)."""
        g = self._graph(tmp_path, "alpha")
        captured: dict = {}

        def fake_invoke(payload, config=None):
            captured.update(payload)
            return payload

        monkeypatch.setattr(g.graph, "invoke", fake_invoke)
        try:
            g.run("t-resume")
        finally:
            g.close()
        assert captured["tenant_id"] == "alpha"

    def test_owner_reads_own_thread(self, tmp_path):
        g = self._graph(tmp_path, "alpha")
        try:
            self._seed(g, "shared-1", {"tenant_id": "alpha", "project_id": "p1"})
            st = g.get_state("shared-1")
            assert st.get("project_id") == "p1"
        finally:
            g.close()

    def test_foreign_tenant_gets_empty_state_and_audit(self, tmp_path, caplog):
        alpha = self._graph(tmp_path, "alpha")
        beta = self._graph(tmp_path, "beta")
        try:
            self._seed(alpha, "shared-2", {"tenant_id": "alpha", "project_id": "p1"})
            with caplog.at_level("INFO"):
                assert beta.get_state("shared-2") == {}
            assert "tenant.access_denied" in caplog.text
            assert "shared-2" in caplog.text
            # владелец по-прежнему видит свой поток
            assert alpha.get_state("shared-2").get("project_id") == "p1"
        finally:
            alpha.close()
            beta.close()

    def test_global_graph_cannot_read_tenant_thread(self, tmp_path):
        alpha = self._graph(tmp_path, "alpha")
        glob = self._graph(tmp_path, "")
        try:
            self._seed(alpha, "shared-3", {"tenant_id": "alpha", "project_id": "p1"})
            assert glob.get_state("shared-3") == {}
        finally:
            alpha.close()
            glob.close()

    def test_foreign_tenant_cannot_run_thread(self, tmp_path):
        from factory.domain.gate import PermissionDenied

        alpha = self._graph(tmp_path, "alpha")
        beta = self._graph(tmp_path, "beta")
        try:
            self._seed(alpha, "shared-4", {"tenant_id": "alpha", "project_id": "p1"})
            with pytest.raises(PermissionDenied, match="другому тенанту"):
                beta.run("shared-4")
        finally:
            alpha.close()
            beta.close()

    def test_untagged_thread_is_not_given_away(self, tmp_path):
        """Поток без метки (старые чекпоинты) не отдаётся тенанту молча."""
        alpha = self._graph(tmp_path, "alpha")
        try:
            self._seed(alpha, "legacy-1", {"project_id": "p1"})
            assert alpha.get_state("legacy-1") == {}
        finally:
            alpha.close()


class TestPublicationOwnership:
    """Последняя миля публикации (L28) тоже не работает по чужому гейту."""

    def test_publish_from_gate_refuses_foreign_gate(self, tmp_path):
        from factory.graph.builder import FactoryGraph

        alpha = _registry(tmp_path, "alpha")
        gate = _public_gate(alpha)
        alpha.decide(gate.gate_id, approved=True)

        beta = FactoryGraph(_settings(tmp_path, "beta"))
        try:
            result = beta.publish_from_gate(gate.gate_id)
        finally:
            beta.close()
        assert result["ok"] is False
        assert "не найден" in result["error"]
