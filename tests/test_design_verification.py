"""Тесты новых этапов: DESIGN (макет) и VERIFICATION (независимый агент)."""

from __future__ import annotations

import os
from pathlib import Path

import pytest

from factory.domain.design import DesignNode, DesignSpec, DesignToken
from factory.domain.verification import Finding, VerificationReport


@pytest.fixture()
def mock_env(tmp_path):
    os.environ["FACTORY_ENV"] = "test"
    os.environ["FACTORY_LLM_BACKEND"] = "mock"
    os.environ["FACTORY_AUTO_APPROVE_GATES"] = "true"
    os.environ["FACTORY_CHECKPOINT_DB_PATH"] = str(tmp_path / "ckpt.sqlite3")
    os.environ["FACTORY_WORKDIR_ROOT"] = str(tmp_path / "projects")
    os.environ["FACTORY_GATES_DIR"] = str(tmp_path / "gates")
    # get_settings() кэшируется через lru_cache — сбрасываем, иначе тест увидит
    # настройки предыдущего теста (env меняется между тестами).
    from factory.config import get_settings

    get_settings.cache_clear()
    yield tmp_path
    for k in ("FACTORY_ENV", "FACTORY_LLM_BACKEND", "FACTORY_AUTO_APPROVE_GATES",
              "FACTORY_CHECKPOINT_DB_PATH", "FACTORY_WORKDIR_ROOT", "FACTORY_GATES_DIR",
              "FACTORY_DESIGN_GATE_REQUIRED"):
        os.environ.pop(k, None)
    get_settings.cache_clear()


# ---------------------------------------------------------------- domain

def test_design_spec_requires_screens():
    with pytest.raises(Exception):
        DesignSpec(title="x", screens=[])


def test_design_spec_figma_document():
    spec = DesignSpec(
        title="Landing",
        tokens=[DesignToken(name="primary", value="#2563EB")],
        screens=[DesignNode(name="Home", type="FRAME", width=1440, height=900)],
        components=["Hero"],
    )
    doc = spec.to_figma_document()
    assert doc["document"]["type"] == "DOCUMENT"
    assert doc["styles"]["primary"]["value"] == "#2563EB"
    assert doc["components"] == ["Hero"]


def test_verification_verdict_is_deterministic():
    ok = VerificationReport().compute_verdict()
    assert ok.verdict == "passed"

    bad = VerificationReport(findings=[
        Finding(area="functional", severity="critical", title="CI red"),
    ]).compute_verdict()
    assert bad.verdict == "failed"

    warn = VerificationReport(findings=[
        Finding(area="design", severity="warning", title="minor"),
    ]).compute_verdict()
    assert warn.verdict == "passed", "warning не блокирует"


# ---------------------------------------------------------------- pipeline

def test_design_artifacts_created(mock_env):
    from factory.graph.builder import create_factory_graph

    g = create_factory_graph()
    try:
        out = g.run("dtest", initial={"project_id": "dtest", "thread_id": "dtest"})
        assert out.get("design_spec"), "Макет не создан"
        workdir = Path(g.settings.workdir_root) / "dtest"
        assert (workdir / "design.json").exists()
        assert (workdir / "figma.json").exists()
        assert (workdir / "design-preview.html").exists()
    finally:
        g.close()


def test_verification_runs_and_passes(mock_env):
    from factory.graph.builder import create_factory_graph

    g = create_factory_graph()
    try:
        out = g.run("vtest", initial={"project_id": "vtest", "thread_id": "vtest"})
        report = out.get("verification_report") or {}
        assert report, "Отчёт верификации не создан"
        assert out.get("verification_passed") is True
        assert report.get("design_conformance_pct", 0) >= 66.0
        assert "pytest" in report.get("checks_run", [])
    finally:
        g.close()


def test_verifier_is_different_model(mock_env):
    """Верификатор обязан быть другой моделью, чем исполнитель (раздел 5.3)."""
    from factory.graph.builder import create_factory_graph
    from factory.graph.nodes import _pick_verifier_provider

    g = create_factory_graph()
    try:
        chosen = _pick_verifier_provider(g.deps, executor_provider="deepseek")
        assert chosen != "deepseek", "Верификатор не может совпадать с исполнителем"
    finally:
        g.close()


def test_design_gate_blocks_until_approved(mock_env):
    """При design_gate_required граф останавливается на гейте макета."""
    os.environ["FACTORY_DESIGN_GATE_REQUIRED"] = "true"
    from factory.graph.builder import create_factory_graph

    g = create_factory_graph()
    try:
        out = g.run("gtest", initial={"project_id": "gtest", "thread_id": "gtest"})
        gate_id = out.get("design_gate_id")
        assert gate_id, "Гейт макета не создан"
        assert out.get("design_approved") is False
        assert not out.get("task_graph"), "Разработка не должна начаться до утверждения макета"
    finally:
        g.close()
