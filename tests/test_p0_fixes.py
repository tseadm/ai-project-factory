"""Регрессии P0: SPEND_APPROVAL, платный деплой, KILL_CONTINUE, веб-детали.

Проверяем не «намерения», а фактическое поведение графа и сервисов:
  * заблокированная бюджетом задача создаёт гейт SPEND_APPROVAL и поток
    останавливается, а не уходит молча в QA/HUMAN_ESCALATION;
  * APPROVED гейт снимает блокировку;
  * платный деплой помечается флагом paid;
  * решение KILL_CONTINUE переводит поток в monitoring/killed.
"""

from __future__ import annotations

import os

import pytest


@pytest.fixture()
def env(tmp_path):
    os.environ["FACTORY_ENV"] = "test"
    os.environ["FACTORY_LLM_BACKEND"] = "mock"
    os.environ["FACTORY_AUTO_APPROVE_GATES"] = "true"
    os.environ["FACTORY_CHECKPOINT_DB_PATH"] = str(tmp_path / "ckpt.sqlite3")
    os.environ["FACTORY_WORKDIR_ROOT"] = str(tmp_path / "projects")
    os.environ["FACTORY_GATES_DIR"] = str(tmp_path / "gates")

    from factory.config import get_settings

    get_settings.cache_clear()
    yield tmp_path
    for k in ("FACTORY_ENV", "FACTORY_LLM_BACKEND", "FACTORY_AUTO_APPROVE_GATES",
              "FACTORY_CHECKPOINT_DB_PATH", "FACTORY_WORKDIR_ROOT", "FACTORY_GATES_DIR",
              "FACTORY_DESIGN_GATE_REQUIRED"):
        os.environ.pop(k, None)
    get_settings.cache_clear()


def _patch_needs_approval(monkeypatch):
    from factory.services.budget_router import Assignment, BudgetRouter

    def _assign(self, task_tier: str = "free", task_id: str = "?") -> Assignment:
        return Assignment(
            provider="mock",
            tier="paid",
            reason="превышен дневной лимит трат",
            needs_approval=True,
        )

    monkeypatch.setattr(BudgetRouter, "assign", _assign)


# ------------------------------------------------------------------ spend gate

def test_blocked_task_creates_spend_gate(env, monkeypatch):
    from factory.graph.builder import create_factory_graph

    _patch_needs_approval(monkeypatch)
    g = create_factory_graph()
    try:
        out = g.run("spend", initial={"project_id": "spend", "thread_id": "spend"})
        assert out["phase"] == "spend_approval"
        gate = g.gates.load(out["spend_gate_id"])
        assert gate is not None
        assert gate.gate_type.value == "spend_approval"
        assert gate.status.value == "pending"  # SPEND_APPROVAL не авто-одобряется
        assert "purchase_paid_llm" in gate.unlocks

        before = len(g.gates.list_gates(project_id="spend"))
        again = g.run("spend")
        assert again["spend_gate_id"] == out["spend_gate_id"]
        assert len(g.gates.list_gates(project_id="spend")) == before
        assert again["phase"] == "spend_approval"
    finally:
        g.close()


def test_spend_gate_approval_unblocks_execution(env, monkeypatch, live_deploy):
    from factory.graph.builder import create_factory_graph

    _patch_needs_approval(monkeypatch)
    g = create_factory_graph()
    try:
        out = g.run("spend2", initial={"project_id": "spend2", "thread_id": "spend2"})
        g.gates.decide(out["spend_gate_id"], approved=True, decided_by="test")
        after = g.run("spend2")
        assert after["phase"] == "done"
    finally:
        g.close()


# ------------------------------------------------------------------ paid deploy

def test_paid_deploy_is_flagged(env):
    from factory.services.deployer import Deployer

    project = env / "projects" / "pd"
    project.mkdir(parents=True)
    (project / "index.html").write_text("<html></html>", encoding="utf-8")

    deployer = Deployer(env / "projects", deploy_dir=env / "deploy")
    free = deployer.deploy("pd")
    paid = deployer.deploy("pd", paid=True)
    assert free.ok and not free.paid
    assert paid.ok and paid.paid and paid.dry_run
    assert paid.as_dict()["paid"] is True


# ------------------------------------------------------------------ KILL_CONTINUE

def test_kill_continue_reject_terminates(env, live_deploy):
    from factory.graph.builder import create_factory_graph

    g = create_factory_graph()
    try:
        out = g.run("kc-kill", initial={"project_id": "kc-kill", "thread_id": "kc-kill"})
        gate_id = out["kill_continue_gate_id"]
        assert gate_id
        g.gates.decide(gate_id, approved=False, decided_by="test", comment="kill")
        after = g.run("kc-kill")
        assert after["phase"] == "killed"
        # повторный запуск убитого потока не перезапускает пайплайн
        assert g.run("kc-kill")["phase"] == "killed"
    finally:
        g.close()


def test_kill_continue_approve_sets_monitoring(env, live_deploy):
    from factory.graph.builder import create_factory_graph

    g = create_factory_graph()
    try:
        out = g.run("kc-go", initial={"project_id": "kc-go", "thread_id": "kc-go"})
        gate_id = out["kill_continue_gate_id"]
        assert gate_id
        g.gates.decide(gate_id, approved=True, decided_by="test", comment="continue")
        after = g.run("kc-go")
        assert after["phase"] == "monitoring"
    finally:
        g.close()
