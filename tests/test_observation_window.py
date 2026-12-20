"""Окно наблюдения после запуска продукта (L23).

Инцидент real-10: продукт задеплоен только что (dau=0, conversion=0, mrr=10.0),
а LLM-интерпретатор отчёта советовал «kill» с уверенностью 0.85. Причина —
у рекомендации не было окна наблюдения: судить о продукте по метрикам в день
релиза нельзя. Окно считается детерминированно, «kill» вне окна понижается.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace

from factory.agents.growth import ReportAgent
from factory.config import Settings
from factory.domain.gate import GateType
from factory.graph.nodes import GraphDeps, reporting_node
from factory.services.metrics import MetricsAggregator
from factory.services.observation import (
    GUARDED_CONFIDENCE_CAP,
    LAUNCH_MARKER,
    MIN_OBSERVATION_DAYS,
    guard_recommendation,
    mark_launch,
    observe,
    read_launch,
    window_for,
)
from factory.services.permissions import GateRegistry

NOW = datetime(2026, 3, 10, 12, 0, tzinfo=UTC)


def _iso(days_ago: int) -> str:
    return (NOW - timedelta(days=days_ago)).isoformat()


# --------------------------------------------------------------- окно наблюдения


def test_observe_without_launch_date_is_not_mature():
    window = observe(None, now=NOW)

    assert window.days_live is None
    assert window.mature is False
    assert window.days_left == MIN_OBSERVATION_DAYS
    assert "не подтверждено" in window.as_line()


def test_observe_counts_days_and_left():
    window = observe(_iso(3), now=NOW)

    assert window.days_live == 3
    assert window.mature is False
    assert window.days_left == MIN_OBSERVATION_DAYS - 3
    assert "3 дн." in window.as_line()


def test_window_matures_on_the_min_day():
    assert observe(_iso(MIN_OBSERVATION_DAYS - 1), now=NOW).mature is False
    mature = observe(_iso(MIN_OBSERVATION_DAYS), now=NOW)

    assert mature.mature is True
    assert mature.days_left == 0
    assert "набрано" in mature.as_line()


def test_observe_ignores_garbage_and_future_dates():
    assert observe("не дата", now=NOW).days_live is None
    assert observe(_iso(-5), now=NOW).days_live == 0


def test_mark_launch_is_idempotent(tmp_path):
    project = tmp_path / "p1"
    first = mark_launch(project, now=NOW)
    second = mark_launch(project, launched_at=(NOW + timedelta(days=30)).isoformat(), now=NOW)

    assert first == second
    assert (project / LAUNCH_MARKER).read_text(encoding="utf-8").strip() == first


def test_window_for_uses_marker_then_fallback(tmp_path):
    project = tmp_path / "p1"
    mark_launch(project, launched_at=_iso(2))

    assert window_for(project, fallback=_iso(30), now=NOW).days_live == 2
    assert window_for(tmp_path / "other", fallback=_iso(30), now=NOW).days_live == 30
    assert window_for(tmp_path / "empty", now=NOW).days_live is None


def test_corrupt_marker_does_not_raise(tmp_path):
    project = tmp_path / "p1"
    project.mkdir(parents=True, exist_ok=True)
    (project / LAUNCH_MARKER).write_text("мусор", encoding="utf-8")

    assert read_launch(project) == "мусор"
    assert window_for(project, now=NOW).days_live is None


# ------------------------------------------------------------- предохранитель


def _rec(verdict: str = "kill", confidence: float = 0.85) -> dict:
    return {
        "recommendation": verdict,
        "confidence": confidence,
        "rationale": "dau=0, conversion=0, mrr=10.0",
    }


def test_guard_downgrades_kill_before_window():
    window = observe(_iso(1), now=NOW)

    guarded = guard_recommendation(_rec(), window)

    assert guarded["recommendation"] == "continue"
    assert guarded["confidence"] <= GUARDED_CONFIDENCE_CAP
    assert guarded["guarded"] is True
    assert "окна наблюдения" in guarded["rationale"]
    assert "dau=0" in guarded["rationale"]


def test_guard_keeps_kill_after_window():
    window = observe(_iso(MIN_OBSERVATION_DAYS + 5), now=NOW)

    assert guard_recommendation(_rec(), window)["recommendation"] == "kill"


def test_guard_keeps_continue_untouched():
    rec = _rec("continue", 0.8)
    window = observe(_iso(0), now=NOW)

    assert guard_recommendation(rec, window) is rec


def test_guard_does_not_mutate_input_and_survives_bad_confidence():
    original = _rec("kill", "много")  # type: ignore[arg-type]
    window = observe(None, now=NOW)

    guarded = guard_recommendation(original, window)

    assert original["recommendation"] == "kill"
    assert guarded["confidence"] == 0.0
    assert guarded["guarded"] is True


# --------------------------------------------------------- агент отчёта и узел


class _KillLLM:
    """LLM-двойник: всегда рекомендует закрыть проект с уверенностью 0.85."""

    def __init__(self, verdict: str = "kill", confidence: float = 0.85) -> None:
        self.verdict = verdict
        self.confidence = confidence
        self.prompts: list[str] = []

    def complete_json(self, prompt, schema=None, **kwargs):  # noqa: ANN001, ANN003
        self.prompts.append(prompt)
        return schema(recommendation=self.verdict, confidence=self.confidence,
                      rationale="dau=0, conversion=0, mrr=10.0")


def test_report_agent_passes_window_to_prompt_and_guards_answer():
    llm = _KillLLM()
    agent = ReportAgent(llm)

    rec = agent.recommend({"dau": 0, "mrr": 10.0}, window=observe(_iso(0), now=NOW))

    assert "Окно наблюдения" in llm.prompts[0]
    assert rec["recommendation"] == "continue"
    assert rec["guarded"] is True


def test_daily_report_shows_window_and_guard_note():
    agent = ReportAgent(_KillLLM())
    rec = _rec()

    text = agent.daily_report(
        "p1", {"dau": 0}, rec, window=observe(_iso(1), now=NOW)
    )
    guarded_text = agent.daily_report(
        "p1", {"dau": 0}, guard_recommendation(rec, observe(_iso(1), now=NOW)),
        window=observe(_iso(1), now=NOW),
    )

    assert "Окно наблюдения" in text
    assert "Предохранитель" not in text
    assert "Предохранитель окна наблюдения" in guarded_text


def _deps(tmp_path: Path, llm) -> GraphDeps:  # noqa: ANN001
    settings = Settings(
        env="test",
        llm_backend="mock",
        gates_dir=str(tmp_path / "gates"),
        workdir_root=str(tmp_path / "projects"),
        checkpoint_db_path=str(tmp_path / "ckpt.sqlite3"),
    )
    settings.ensure_dirs()
    return GraphDeps(
        gates=GateRegistry(settings),
        llm=llm,
        router=None,
        reality=None,
        notion=None,
        notify=SimpleNamespace(notify_gate=lambda *a, **k: None),
        workdir_root=str(settings.workdir_root),
        metrics=MetricsAggregator(settings.workdir_root),
    )


def _state() -> dict:
    return {
        "project_id": "p1",
        "project_state": {"tasks": {}},
        "shortlisted": [{"niche": {"phases": []}}],
        "deploy_result": {"ok": True, "platform": "netlify"},
    }


def test_reporting_node_does_not_recommend_kill_on_launch_day(tmp_path):
    deps = _deps(tmp_path, _KillLLM())

    out = reporting_node(_state(), deps)

    gate = deps.gates.list_gates(project_id="p1")[0]
    assert gate.gate_type == GateType.KILL_CONTINUE
    assert gate.context["recommendation"]["recommendation"] == "continue"
    assert gate.context["recommendation"]["guarded"] is True
    assert gate.context["observation"]["mature"] is False
    assert "Окно наблюдения" in out["latest_report"]
    # Первый запуск зафиксирован маркером — окно теперь считается от него.
    assert read_launch(Path(deps.workdir_root) / "p1") is not None


def test_reporting_node_allows_kill_only_after_the_window(tmp_path):
    deps = _deps(tmp_path, _KillLLM())
    project_dir = Path(deps.workdir_root) / "p1"
    mark_launch(project_dir, launched_at=_iso(MIN_OBSERVATION_DAYS + 3))

    out = reporting_node(_state(), deps)

    gate = deps.gates.list_gates(project_id="p1")[0]
    # Повторный деплой не сбрасывает окно: маркер первого запуска сохранён.
    assert read_launch(project_dir) == _iso(MIN_OBSERVATION_DAYS + 3)
    assert gate.context["observation"]["mature"] is True
    assert gate.context["recommendation"]["recommendation"] == "kill"
    assert "guarded" not in gate.context["recommendation"]
    assert "Окно наблюдения" in out["latest_report"]


def test_observation_window_is_reported_even_without_deploy(tmp_path):
    """Нет деплоя -> нет маркера запуска; отчёт всё равно честно пишет про окно."""
    deps = _deps(tmp_path, _KillLLM(verdict="continue", confidence=0.8))
    state = _state()
    state["deploy_result"] = {}

    out = reporting_node(state, deps)

    gate = deps.gates.list_gates(project_id="p1")[0]
    assert gate.context["observation"]["days_live"] is None
    assert gate.context["observation"]["mature"] is False
    assert "окно наблюдения" in out["latest_report"]
