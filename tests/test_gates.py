"""Тесты permission-системы гейтов (human-in-the-loop на уровне кода)."""

from __future__ import annotations

import pytest

from factory.config import Settings
from factory.domain.gate import Gate, GateStatus, GateType
from factory.services.permissions import GateRegistry, PermissionDenied


def _settings(tmp_path) -> Settings:
    s = Settings(env="test", gates_dir=str(tmp_path / "gates"),
                 workdir_root=str(tmp_path / "projects"),
                 checkpoint_db_path=str(tmp_path / "ckpt.sqlite3"))
    s.ensure_dirs()
    return s


class TestGate:
    def test_pending_by_default(self):
        gate = Gate.create(GateType.IDEA_APPROVAL, "p1", "Описание")
        assert gate.status == GateStatus.PENDING
        assert not gate.is_approved()

    def test_approve_reject(self):
        gate = Gate.create(GateType.IDEA_APPROVAL, "p1", "Описание")
        gate.approve(decided_by="owner", comment="ок")
        assert gate.is_approved()
        assert gate.decision and gate.decision.decision == "approved"

        gate2 = Gate.create(GateType.IDEA_APPROVAL, "p1", "Описание")
        gate2.reject(decided_by="owner", comment="нет")
        assert gate2.status == GateStatus.REJECTED

    def test_ensure_approved_blocks(self):
        gate = Gate.create(GateType.SPEND_APPROVAL, "p1", "Деньги", unlocks=["deploy_paid_hosting"])
        with pytest.raises(PermissionDenied):
            gate.ensure_approved("deploy_paid_hosting")
        gate.approve()
        gate.ensure_approved("deploy_paid_hosting")  # не должно упасть

    def test_action_not_in_unlocks(self):
        gate = Gate.create(GateType.SPEND_APPROVAL, "p1", "Деньги", unlocks=["deploy_paid_hosting"])
        gate.approve()
        with pytest.raises(PermissionDenied):
            gate.ensure_approved("create_payment_entity")  # не в unlocks


class TestGateRegistry:
    def test_create_and_persist(self, tmp_path):
        reg = GateRegistry(_settings(tmp_path))
        gate = reg.create(GateType.IDEA_APPROVAL, "p1", "Одобрить идею")
        loaded = reg.load(gate.gate_id)
        assert loaded is not None
        assert loaded.project_id == "p1"

    def test_pending_not_approved_blocks(self, tmp_path):
        reg = GateRegistry(_settings(tmp_path))
        gate = reg.create(GateType.SPEND_APPROVAL, "p1", "Траты", unlocks=["enable_paid_provider"])
        with pytest.raises(PermissionDenied):
            reg.require(gate, "enable_paid_provider")

    def test_decide_then_allow(self, tmp_path):
        reg = GateRegistry(_settings(tmp_path))
        gate = reg.create(GateType.SPEND_APPROVAL, "p1", "Траты", unlocks=["enable_paid_provider"])
        reg.decide(gate.gate_id, approved=True, decided_by="owner", comment="разрешаю")
        gate = reg.load(gate.gate_id)
        reg.require(gate, "enable_paid_provider")  # не должно упасть

    def test_reject_blocks(self, tmp_path):
        reg = GateRegistry(_settings(tmp_path))
        gate = reg.create(GateType.SPEND_APPROVAL, "p1", "Траты", unlocks=["enable_paid_provider"])
        reg.decide(gate.gate_id, approved=False, decided_by="owner")
        gate = reg.load(gate.gate_id)
        with pytest.raises(PermissionDenied):
            reg.require(gate, "enable_paid_provider")

    def test_auto_approve_only_dev(self, tmp_path):
        s = _settings(tmp_path)
        s.auto_approve_gates = True
        reg = GateRegistry(s)
        gate = reg.create(GateType.IDEA_APPROVAL, "p1", "Авто")
        assert gate.is_approved()

    def test_expired_gate(self, tmp_path):
        reg = GateRegistry(_settings(tmp_path))
        gate = Gate.create(GateType.IDEA_APPROVAL, "p1", "старый",
                           timeout_hours=-1)  # истёк
        reg.save(gate)
        loaded = reg.load(gate.gate_id)
        assert loaded.is_expired()
        with pytest.raises(PermissionError):
            loaded.approve()

    def test_spend_actions_whitelist(self, tmp_path):
        reg = GateRegistry(_settings(tmp_path))
        gate = reg.create(GateType.SPEND_APPROVAL, "p1", "Траты", unlocks=["deploy_paid_hosting"])
        reg.decide(gate.gate_id, approved=True)
        gate = reg.load(gate.gate_id)
        # известное spend-действие проходит
        reg.require_spend("deploy_paid_hosting", gate)
        # неизвестное — нет
        with pytest.raises(PermissionDenied):
            reg.require_spend("random_action", gate)
