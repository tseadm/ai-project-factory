"""Фаза 6B: петля обратной связи после запуска.

Проверяем поведение, а не поля:
  * без отзывов LLM не вызывается и изменений нет;
  * отзывы дают отчёт с детерминированными count/sentiment и consumed ids;
  * изменения продукта применяются только после APPROVED гейта product_change;
  * лимит циклов и отключение петли останавливают изменения.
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
    monkeypatch.setenv("FACTORY_FEEDBACK_MAX_CYCLES", "1")
    from factory.config import clear_settings_cache

    clear_settings_cache()
    yield tmp_path
    clear_settings_cache()


def test_store_roundtrip_and_sentiment(env):
    from factory.services.feedback import FeedbackStore, estimate_sentiment

    store = FeedbackStore(env / "projects" / "p1")
    good = store.add("Спасибо, очень удобно!", rating=5)
    bad = store.add("Баг: не работает напоминание", rating=1)

    assert good.sentiment > 0 > bad.sentiment
    items = store.load()
    assert len(items) == 2
    assert store.load(exclude_ids={good.feedback_id})[0].feedback_id == bad.feedback_id
    assert estimate_sentiment("нейтрально") == 0.0


def test_analyst_uses_real_feedback_only(env):
    from factory.agents.feedback_analyst import FeedbackAnalyst
    from factory.config import get_settings
    from factory.domain.feedback import UserFeedback
    from factory.llm import LLMClient

    items = [
        UserFeedback(text="Спасибо, удобно", sentiment=0.5),
        UserFeedback(text="Не работает напоминание", sentiment=-0.5),
    ]
    report = FeedbackAnalyst(LLMClient(get_settings())).analyze(items, project_id="p1")

    assert report.has_data is True
    assert report.feedback_count == 2
    assert report.sentiment_avg == 0.0
    assert set(report.consumed_feedback_ids) == {i.feedback_id for i in items}
    assert report.product_changes, "mock-аналитик должен предложить изменение"

    empty = FeedbackAnalyst(LLMClient(get_settings())).analyze([], project_id="p1")
    assert empty.has_data is False
    assert empty.feedback_count == 0
    assert empty.product_changes == []


def test_no_feedback_means_no_product_change_gate(env, live_deploy):
    from factory.graph.builder import create_factory_graph

    g = create_factory_graph()
    try:
        out = g.run("nofb", initial={"project_id": "nofb", "thread_id": "nofb"})
        assert out["phase"] == "done"
        assert not out.get("feedback_gate_id")
        assert not out.get("feedback_report")
        gates = g.gates.list_gates(project_id="nofb")
        assert all(gate.gate_type.value != "product_change" for gate in gates)
    finally:
        g.close()


def test_feedback_gate_then_changes_loop(env, live_deploy):
    from factory.graph.builder import create_factory_graph
    from factory.services.feedback import FeedbackStore

    pid = "fbloop"
    FeedbackStore(env / "projects" / pid).add("Не работает напоминание, добавьте push")
    FeedbackStore(env / "projects" / pid).add("Спасибо! Но хочу напоминания")

    g = create_factory_graph()
    try:
        out = g.run(pid, initial={"project_id": pid, "thread_id": pid})
        gate_id = out.get("feedback_gate_id")
        assert gate_id, "Должен быть создан гейт product_change"
        assert out["feedback_report"]["feedback_count"] == 2
        assert out["phase"] == "feedback", "Поток ждёт решения владельца"

        gate = g.gates.load(gate_id)
        assert gate.gate_type.value == "product_change"
        assert gate.status.value == "pending", "product_change не авто-одобряется"
        assert gate.context["product_changes"]

        g.gates.decide(gate_id, approved=True, decided_by="test")
        after = g.run(pid)

        assert after["feedback_cycles"] == 1
        assert after["phase"] == "done"
        task_ids = {t["task_id"] for t in after["task_graph"]["tasks"]}
        assert len(task_ids) > 2, "Задачи по фидбеку должны добавиться к плану"
        assert "T3" in task_ids
        assert any(
            "feedback changes approved" in entry for entry in after.get("audit_log") or []
        ), "Применение изменений должно оставить аудит-след"
    finally:
        g.close()


def test_gates_and_plan_are_idempotent_on_resume(env, monkeypatch):
    """Resume не должен пересоздавать план и гейт публикации."""
    from factory.config import clear_settings_cache
    from factory.graph.builder import create_factory_graph

    monkeypatch.setenv("FACTORY_FEEDBACK_ENABLED", "false")
    monkeypatch.setenv("FACTORY_VERIFICATION_ENABLED", "false")
    clear_settings_cache()

    g = create_factory_graph()
    try:
        out = g.run("idem", initial={"project_id": "idem", "thread_id": "idem"})
        gate_id = out["publish_gate_id"]
        tasks_before = [t["task_id"] for t in out["task_graph"]["tasks"]]
        again = g.run("idem")
        assert again["publish_gate_id"] == gate_id, "гейт публикации пересоздан"
        assert [t["task_id"] for t in again["task_graph"]["tasks"]] == tasks_before
        published_gates = [
            x for x in g.gates.list_gates(project_id="idem")
            if x.gate_type.value == "public_comm"
        ]
        assert len(published_gates) == 1
    finally:
        g.close()


def test_full_cycle_feedback_publish_and_strategy(env, monkeypatch, live_deploy):
    """Идея -> рынок -> код -> публикация -> фидбек -> изменение -> стратегия."""
    from factory.config import clear_settings_cache
    from factory.graph.builder import create_factory_graph
    from factory.services.feedback import FeedbackStore

    monkeypatch.setenv("FACTORY_VERIFICATION_ENABLED", "false")
    clear_settings_cache()
    pid = "full"
    store = FeedbackStore(env / "projects" / pid)
    store.add("Не работает напоминание, добавьте push", rating=2)
    store.add("Спасибо! Но хочу напоминания", rating=4)

    g = create_factory_graph()
    try:
        out = g.run(pid, initial={"project_id": pid, "thread_id": pid})
        assert out["phase"] == "feedback"
        assert out["market_analyses"]
        assert (out.get("swarm") or {}), "рой рынка должен оставить метаданные"

        g.gates.decide(out["publish_gate_id"], approved=True, decided_by="test")
        promoted = g.run(pid)
        published = promoted.get("published") or []
        assert published and published[0]["platform"] == "telegram"
        assert published[0]["dry_run"] is True

        g.gates.decide(promoted["feedback_gate_id"], approved=True, decided_by="test")
        final = g.run(pid)
        assert final["phase"] == "done"
        assert final["feedback_cycles"] == 1
        assert final["project_state"]["overall_progress_pct"] == 100.0
        assert final.get("strategy")
        assert (env / "projects" / pid / "reminders.html").exists()
        assert (env / "projects" / pid / "strategy_history.jsonl").exists()
    finally:
        g.close()


def test_feedback_disabled(env, monkeypatch, live_deploy):
    from factory.config import clear_settings_cache
    from factory.graph.builder import create_factory_graph
    from factory.services.feedback import FeedbackStore

    FeedbackStore(env / "projects" / "off").add("Добавьте экспорт в CSV")
    monkeypatch.setenv("FACTORY_FEEDBACK_ENABLED", "false")
    clear_settings_cache()

    g = create_factory_graph()
    try:
        out = g.run("off", initial={"project_id": "off", "thread_id": "off"})
        assert out["phase"] == "done"
        assert not out.get("feedback_gate_id")
        assert not out.get("feedback_report")
    finally:
        g.close()


def test_cycle_limit_blocks_new_changes(env):
    """При достигнутом лимите новый отзыв не создаёт гейт изменений."""
    from factory.graph.builder import create_factory_graph
    from factory.graph.nodes import feedback_node
    from factory.services.feedback import FeedbackStore

    pid = "limit"
    store = FeedbackStore(env / "projects" / pid)
    item = store.add("Ещё одна просьба: тёмная тема")

    g = create_factory_graph()
    try:
        state = {
            "project_id": pid,
            "feedback_cycles": 1,
            "feedback_report": {"consumed_feedback_ids": []},
        }
        out = feedback_node(state, g.deps)
        assert out["phase"] == "done"
        assert not out.get("feedback_gate_id")
        # Отзыв не потерян: он остаётся в хранилище для следующего периода
        assert store.load()[0].feedback_id == item.feedback_id
    finally:
        g.close()
