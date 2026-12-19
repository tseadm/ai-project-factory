"""Фаза A: анализ рынка до выбора идеи.

Проверяем не «наличие полей», а поведение:
  * сводная оценка и вердикт считаются детерминированно, а не берутся у LLM;
  * агент возвращает персону, TAM/SAM/SOM, конкурентов, рвы и гипотезы;
  * ideation кладёт анализ в состояние и в контекст гейта idea_approval.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

import pytest
from pydantic import ValidationError

if TYPE_CHECKING:
    from factory.domain.market import MarketAnalysis


def _analysis(**over) -> MarketAnalysis:
    from factory.domain.market import Competitor, MarketAnalysis, Persona

    data = {
        "title": "Трекер тренировок",
        "target_user": Persona(name="Бегун", segment="25-40", willingness_to_pay_usd=9),
        "market_width": "приложения + клубы",
        "market_depth": "ежедневно",
        "tam_usd": 1_000_000_000.0,
        "sam_usd": 100_000_000.0,
        "som_usd": 5_000_000.0,
        "demand_score": 0.8,
        "urgency_score": 0.7,
        "competition_score": 0.5,
        "competitors": [Competitor(name="Strava", moat_depth=0.9)],
        "moats": ["данные тренировок"],
        "moat_score": 0.6,
        "investment_potential_usd": 1_000_000.0,
        "payback_months": 12,
        "verdict": "go",
        "confidence": 0.8,
    }
    data.update(over)
    return MarketAnalysis(**data)


def test_market_score_and_verdict_are_deterministic():
    strong = _analysis()
    assert strong.market_score() >= 0.6
    assert strong.deterministic_verdict() == "go"

    weak = _analysis(
        demand_score=0.1,
        urgency_score=0.1,
        moat_score=0.0,
        investment_potential_usd=0.0,
        competition_score=0.95,
    )
    assert weak.market_score() < 0.4
    assert weak.deterministic_verdict() == "no_go"

    # LLM-вердикт не влияет на детерминированный
    assert _analysis(verdict="go", demand_score=0.0, urgency_score=0.0,
                     moat_score=0.0, investment_potential_usd=0.0,
                     competition_score=1.0).deterministic_verdict() == "no_go"


def test_analysis_validates_ranges_and_verdict():
    with pytest.raises(ValidationError):
        _analysis(verdict="maybe")
    with pytest.raises(ValidationError):
        _analysis(demand_score=1.5)
    with pytest.raises(ValidationError):
        _analysis(tam_usd=-1.0)
    assert _analysis(demand_score=0.123456).demand_score == 0.1235


def test_gate_context_contains_user_and_moats():
    ctx = _analysis().to_gate_context()
    for key in (
        "target_user", "market_width", "market_depth", "tam_usd", "sam_usd", "som_usd",
        "demand_score", "urgency_score", "competition_score", "competitors", "moats",
        "investment_potential_usd", "hypotheses", "deterministic_verdict", "market_score",
        "blue_ocean", "blue_ocean_score", "is_blue_ocean",
    ):
        assert key in ctx
    assert ctx["target_user"]["name"] == "Бегун"
    assert ctx["competitors"][0]["name"] == "Strava"


@pytest.fixture()
def mock_env(tmp_path, monkeypatch):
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


def test_blue_ocean_requires_full_errc():
    from factory.domain.market import BlueOcean

    full = BlueOcean(
        eliminate=["ручной трекинг"],
        reduce=["цена", "число настроек"],
        raise_factors=["качество плана"],
        create=["план под ДНК восстановления", "тренер в чате"],
        is_blue_ocean=True,
        why="новое пространство",
    )
    assert full.score() >= 0.6
    assert full.qualifies() is True

    # Заявка без Create/Eliminate — не голубой океан
    empty = BlueOcean(is_blue_ocean=True)
    assert empty.qualifies() is False

    partial = BlueOcean(
        eliminate=["x"], reduce=["y"], raise_factors=["z"], create=[],
        is_blue_ocean=True,
    )
    assert partial.qualifies() is False


def test_blue_ocean_priority_sorts_above_red_ocean():
    from factory.domain.market import blue_ocean_priority

    class _A:
        def is_blue_ocean(self):
            return True

        def blue_ocean_score(self):
            return 0.8

        def market_score(self):
            return 0.5

    class _R:
        def is_blue_ocean(self):
            return False

        def blue_ocean_score(self):
            return 0.0

        def market_score(self):
            return 0.9

    assert blue_ocean_priority(0.1, _A()) > blue_ocean_priority(1.0, _R())
    assert blue_ocean_priority(1.0, None) == (0, 0.0, 0.0, 1.0)


def test_market_analyst_returns_full_analysis(mock_env):
    from factory.agents.market_analyst import MarketAnalyst
    from factory.config import get_settings
    from factory.domain.idea import Idea, RevenueEstimate
    from factory.domain.market import MarketAnalysis
    from factory.llm import LLMClient

    idea = Idea(
        title="Планировщик тренировок",
        description="Трекер беговых тренировок",
        target_market="Бегуны",
        revenue_estimate_monthly_usd=RevenueEstimate(low=100, mid=400, high=1500),
        effort_estimate_days=14,
        competition_score=0.6,
        confidence=0.7,
    )
    analysis = MarketAnalyst(LLMClient(get_settings())).analyze(idea)

    assert isinstance(analysis, MarketAnalysis)
    assert analysis.idea_id == idea.idea_id
    assert analysis.target_user.name
    assert analysis.tam_usd >= analysis.sam_usd >= analysis.som_usd
    assert analysis.competitors
    assert analysis.hypotheses
    assert analysis.blue_ocean is not None
    assert analysis.blue_ocean.eliminate
    assert analysis.blue_ocean.create
    assert analysis.blue_ocean.qualifies() is True
    assert analysis.to_gate_context()["deterministic_verdict"] in ("go", "watch", "no_go")


def test_ideation_puts_market_analysis_into_gate_and_state(mock_env):
    from factory.graph.builder import create_factory_graph

    g = create_factory_graph()
    try:
        out = g.run("market", initial={"project_id": "market", "thread_id": "market"})
        assert out["market_analyses"], "Анализ рынка не сохранён в состоянии"
        state = g.get_state("market")
        assert state["market_analyses"]

        gate = g.gates.load(out["idea_gate_id"])
        assert gate is not None
        ctx = gate.context or {}
        assert ctx["ideas"], "Идеи должны остаться в контексте гейта"
        market_ctx = ctx["market_analysis"]
        assert market_ctx, "Рынок должен попасть в контекст гейта idea_approval"
        sample = next(iter(market_ctx.values()))
        for key in ("target_user", "market_width", "market_depth", "moats",
                    "investment_potential_usd", "hypotheses", "deterministic_verdict",
                    "blue_ocean", "is_blue_ocean"):
            assert key in sample
    finally:
        g.close()


def test_market_analysis_can_be_disabled(mock_env, monkeypatch):
    from factory.config import clear_settings_cache
    from factory.graph.builder import create_factory_graph

    monkeypatch.setenv("FACTORY_MARKET_ANALYSIS_ENABLED", "false")
    clear_settings_cache()
    g = create_factory_graph()
    try:
        out = g.run("no-market", initial={"project_id": "no-market", "thread_id": "no-market"})
        assert not out.get("market_analyses")
        gate = g.gates.load(out["idea_gate_id"])
        assert (gate.context or {}).get("market_analysis") == {}
    finally:
        g.close()
