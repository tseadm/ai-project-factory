"""Фаза 6C: стратегия и аналитика.

Проверяем:
  * прогресс KPI и next_action считаются детерминированно;
  * fallback работает без LLM и не падает;
  * store сохраняет latest + history;
  * граф пересчитывает стратегию на каждом терминальном цикле;
  * отключение через FACTORY_STRATEGY_ENABLED.
"""

from __future__ import annotations

import pytest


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


def test_kpi_progress_and_next_action():
    from factory.domain.strategy import KPI, Experiment, StrategyReport

    up = KPI(name="dau", baseline=0, target=100, current=50, direction="up")
    assert up.progress() == 0.5
    assert not up.is_met()

    down = KPI(name="churn", baseline=10, target=2, current=6, direction="down")
    assert down.progress() == 0.5

    # Нулевая цель — отсутствие измеримой цели, а не её достижение
    assert KPI(name="dau", baseline=0, target=0, current=0).progress() == 0.0

    report = StrategyReport(
        market_score=0.7,
        kpis=[KPI(name="dau", baseline=0, target=100, current=90)],
    )
    assert report.compute_next_action(sentiment=0.2) == "scale"

    risk = StrategyReport(
        market_score=0.1,
        kpis=[KPI(name="dau", baseline=0, target=100, current=5)],
    )
    assert risk.compute_next_action(sentiment=-0.5) == "stop"

    pivot = StrategyReport(
        market_score=0.5,
        kpis=[KPI(name="dau", baseline=0, target=100, current=20)],
    )
    assert pivot.compute_next_action(sentiment=-0.6) == "pivot"

    lift = StrategyReport(
        market_score=0.5,
        kpis=[KPI(name="dau", baseline=0, target=100, current=50)],
        experiments=[Experiment(
            hypothesis="напоминания повышают удержание",
            status="decided", winner="b", lift_pct=12,
        )],
    )
    assert lift.best_experiment_lift() == 12
    assert lift.compute_next_action(sentiment=0.0) == "iterate"


def test_fallback_without_llm():
    from factory.domain.strategy import StrategyReport

    report = StrategyReport.fallback(
        "p1",
        {"dau": 0, "conversion": 0.0, "mrr": 0.0, "retention": 0.0},
        sentiment=0.0,
        cycle=2,
    )
    assert report.cycle == 2
    assert report.kpis
    assert report.next_action in ("scale", "iterate", "pivot", "stop")
    assert report.metrics_snapshot["dau"] == 0


def test_store_history(env):
    from factory.domain.strategy import StrategyReport
    from factory.services.strategy_store import StrategyStore

    store = StrategyStore(env / "projects" / "p1")
    assert store.load() is None

    store.save(StrategyReport.fallback("p1", {"dau": 1}, cycle=1))
    store.save(StrategyReport.fallback("p1", {"dau": 2}, cycle=2))

    latest = store.load()
    assert latest is not None and latest.cycle == 2
    history = store.history()
    assert [h.cycle for h in history] == [1, 2]


def test_graph_builds_strategy(env, live_deploy):
    from factory.graph.builder import create_factory_graph

    g = create_factory_graph()
    try:
        out = g.run("strat", initial={"project_id": "strat", "thread_id": "strat"})
        assert out["phase"] == "done"
        strategy = out.get("strategy")
        assert strategy, "Стратегия должна попасть в состояние"
        assert strategy["next_action"] in ("scale", "iterate", "pivot", "stop")
        assert strategy["metrics_snapshot"]
        assert out["strategy_cycles"] == 1
        assert (env / "projects" / "strat" / "strategy.json").exists()
        assert (env / "projects" / "strat" / "strategy_history.jsonl").exists()
    finally:
        g.close()


def test_strategy_disabled(env, monkeypatch, live_deploy):
    from factory.config import clear_settings_cache
    from factory.graph.builder import create_factory_graph

    monkeypatch.setenv("FACTORY_STRATEGY_ENABLED", "false")
    clear_settings_cache()
    g = create_factory_graph()
    try:
        out = g.run("nostrat", initial={"project_id": "nostrat", "thread_id": "nostrat"})
        assert out["phase"] == "done"
        assert not out.get("strategy")
        assert not (env / "projects" / "nostrat" / "strategy.json").exists()
    finally:
        g.close()
