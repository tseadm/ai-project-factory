"""Фаза 7: swarm-lite для анализа рынка.

Рой не голосует «мнением»: числовые оценки агрегируются медианой,
конкуренты/рвы/гипотезы — объединением, вердикт — большинством; при сбое
членов роя система деградирует до одного агента, а не падает.
"""

from __future__ import annotations

import pytest


def _analysis(**over):
    from factory.domain.market import Competitor, DemandHypothesis, MarketAnalysis, Persona

    data = {
        "title": "Трекер",
        "target_user": Persona(name="Бегун", willingness_to_pay_usd=9),
        "market_width": "приложения",
        "market_depth": "ежедневно",
        "tam_usd": 1000.0,
        "sam_usd": 100.0,
        "som_usd": 10.0,
        "demand_score": 0.5,
        "urgency_score": 0.5,
        "competition_score": 0.5,
        "competitors": [Competitor(name="Strava", moat_depth=0.9)],
        "moats": ["данные"],
        "moat_score": 0.5,
        "investment_potential_usd": 100.0,
        "payback_months": 12,
        "hypotheses": [DemandHypothesis(statement="платят за план", confidence=0.4)],
        "verdict": "watch",
        "confidence": 0.5,
    }
    data.update(over)
    return MarketAnalysis(**data)


def test_single_analysis_passthrough():
    from factory.services.swarm import aggregate_market_analyses

    one = _analysis()
    assert aggregate_market_analyses([one]) is one


def test_median_and_union_aggregation():
    from factory.services.swarm import aggregate_market_analyses, swarm_spread

    a = _analysis(
        demand_score=0.2,
        tam_usd=1000.0,
        competitors=[],
        moats=["данные"],
        hypotheses=[],
        confidence=0.4,
        verdict="no_go",
    )
    b = _analysis(
        demand_score=0.9,
        tam_usd=3000.0,
        competitors=[],
        moats=["бренд"],
        hypotheses=[],
        confidence=0.9,
        verdict="go",
    )
    c = _analysis(
        demand_score=0.5,
        tam_usd=2000.0,
        competitors=[],
        moats=["данные"],
        hypotheses=[],
        confidence=0.5,
        verdict="go",
    )
    merged = aggregate_market_analyses([a, b, c])

    assert merged.demand_score == 0.5, "медиана, не среднее"
    assert merged.tam_usd == 2000.0
    assert merged.verdict == "go", "большинство голосов"
    assert merged.moats == ["данные", "бренд"], "объединение без дублей"
    assert merged.target_user.name == "Бегун"
    assert merged.source_agent == "market_analyst_swarm"
    spread = swarm_spread([a, b, c])
    assert spread["members"] == 3
    assert spread["demand_spread"] == 0.7


def test_verdict_tie_is_conservative():
    from factory.services.swarm import aggregate_market_analyses

    merged = aggregate_market_analyses([
        _analysis(verdict="go"),
        _analysis(verdict="no_go"),
    ])
    assert merged.verdict == "watch"


@pytest.fixture()
def env(tmp_path, monkeypatch):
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


def test_ideation_runs_market_swarm(env):
    from factory.graph.builder import create_factory_graph

    g = create_factory_graph()
    try:
        out = g.run("swarm", initial={"project_id": "swarm", "thread_id": "swarm"})
        swarm = out.get("swarm") or {}
        assert swarm, "Метаданные роя должны попасть в состояние"
        sample = next(iter(swarm.values()))
        assert sample["requested"] == 3
        assert sample["members"] == 3
        assert sample["degraded"] is False
        assert sample["spread"]["members"] == 3

        assert out["market_analyses"], "Агрегированный анализ должен сохраниться"
        gate = g.gates.load(out["idea_gate_id"])
        assert gate.context["market_analysis"], "Рынок должен попасть в гейт"
    finally:
        g.close()


def test_swarm_degrades_to_single_agent(env, monkeypatch):
    from factory.agents.market_analyst import MarketAnalyst
    from factory.domain.market import MarketAnalysis, Persona
    from factory.graph.builder import create_factory_graph

    real = MarketAnalyst.analyze

    def flaky(self, idea, signals_text="", variant=0):
        if variant == 0:
            return MarketAnalysis(
                title=idea.title,
                target_user=Persona(name="Бегун"),
                demand_score=0.4,
                verdict="watch",
            )
        raise RuntimeError("агент недоступен")

    monkeypatch.setattr(MarketAnalyst, "analyze", flaky)
    try:
        g = create_factory_graph()
        try:
            out = g.run("swarm-deg", initial={"project_id": "swarm-deg", "thread_id": "swarm-deg"})
        finally:
            g.close()
        sample = next(iter(out["swarm"].values()))
        assert sample["members"] == 1
        assert sample["degraded"] is True
        assert out["market_analyses"], "Анализ единственного выжившего сохраняется"
    finally:
        monkeypatch.setattr(MarketAnalyst, "analyze", real)


def test_qa_tournament_picks_test_winner(env):
    from factory.agents.qa import QACouncil
    from factory.domain.state import ProjectState

    (env / "proj").mkdir()
    council = QACouncil(
        llm=None, workdir=str(env / "proj"), max_attempts=2,
        tournament=True, candidates=3, call_budget=3,
    )
    council._collect_proposals = lambda *a, **kw: [
        {"provider": "deepseek", "diagnosis": "bad", "diff": "diff-a"},
        {"provider": "kimi", "diagnosis": "good", "diff": "diff-b"},
    ]
    council._apply_patch = lambda patch: True
    results = iter([(1, "red"), (0, "green")])
    council.run_tests = lambda command="python -m pytest -q": next(results)

    outcome = council.diagnose_and_fix("T1", ProjectState.from_tasks("p", {}), "", "red")
    assert outcome.passed is True
    assert outcome.winner == "kimi"
    assert outcome.attempts == 2
    assert len(outcome.candidates) == 2
    assert outcome.candidates[0]["fitness"] == 0
    assert outcome.candidates[1]["fitness"] == 1


def test_qa_tournament_respects_call_budget(env):
    from factory.agents.qa import PatchProposal, QACouncil
    from factory.domain.state import ProjectState

    calls: list[str] = []

    class _LLM:
        def complete_json(self, prompt, schema, provider=None, temperature=0.0):
            calls.append(provider)
            return PatchProposal(diagnosis="d", diff=f"diff-{provider}")

    council = QACouncil(
        llm=_LLM(), workdir=str(env / "proj"),
        council_providers=["deepseek", "kimi", "gemini"],
        tournament=True, candidates=3, call_budget=1, write_mode="diff",
    )
    proposals = council._collect_proposals(
        "T1", ProjectState.from_tasks("p", {}), "", "red",
    )
    assert len(proposals) == 1
    assert calls == ["deepseek"], "квота LLM-вызовов роя соблюдается"


def test_verification_quorum_majority_flooding():
    from factory.domain.verification import Finding, VerificationReport
    from factory.services.swarm import aggregate_verification_reports

    def report(findings, pct=90.0):
        return VerificationReport(
            project_id="p",
            findings=findings,
            checks_run=["pytest"],
            design_conformance_pct=pct,
        )

    common = Finding(area="functional", severity="error", title="CI-тесты падают")
    minority = Finding(area="spec", severity="critical", title="не соответствует идее")
    quiet = Finding(area="spec", severity="info", title="спорный аспект")

    merged = aggregate_verification_reports([
        report([common, minority, quiet]),
        report([common]),
        report([common, quiet]),
    ])
    titles = {f.title for f in merged.findings}
    assert "CI-тесты падают" in titles
    assert "не соответствует идее" not in titles, "finding меньшинства отброшен"
    assert "спорный аспект" in titles, "finding большинства сохранён"
    assert merged.verdict == "failed"
    assert merged.verifier_model == "quorum:3"


def test_graph_verifier_quorum(env, monkeypatch):
    from factory.config import Settings
    from factory.graph.builder import create_factory_graph

    monkeypatch.setattr(Settings, "provider_names", lambda self: ["deepseek", "kimi"])
    g = create_factory_graph()
    try:
        out = g.run("quorum", initial={"project_id": "quorum", "thread_id": "quorum"})
        meta = (out.get("swarm") or {}).get("verification") or {}
        assert meta.get("requested") == 2
        assert meta.get("members") == 2
        assert meta.get("quorum") is True
        assert meta.get("degraded") is False
    finally:
        g.close()


def test_swarm_can_be_disabled(env, monkeypatch):
    from factory.config import clear_settings_cache
    from factory.graph.builder import create_factory_graph

    monkeypatch.setenv("FACTORY_SWARM_ENABLED", "false")
    clear_settings_cache()
    g = create_factory_graph()
    try:
        out = g.run("swarm-off", initial={"project_id": "swarm-off", "thread_id": "swarm-off"})
        sample = next(iter(out["swarm"].values()))
        assert sample["requested"] == 1
        assert sample["members"] == 1
        assert sample["degraded"] is False
    finally:
        g.close()
