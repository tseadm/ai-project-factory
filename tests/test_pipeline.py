"""Интеграционный тест: прогон всего графа в mock-режиме с auto-approve.

Проверяет: ideation -> planning -> execution -> qa -> ops -> growth -> reporting
с checkpointing (resume с того же чекпоинта).
"""

from __future__ import annotations

import os
from pathlib import Path

import pytest


@pytest.fixture()
def mock_env(tmp_path):
    """Запускаем граф в mock-режиме с auto-approve гейтов (только для теста)."""
    os.environ["FACTORY_ENV"] = "test"
    os.environ["FACTORY_LLM_BACKEND"] = "mock"
    os.environ["FACTORY_AUTO_APPROVE_GATES"] = "true"
    os.environ["FACTORY_CHECKPOINT_DB_PATH"] = str(tmp_path / "ckpt.sqlite3")
    os.environ["FACTORY_WORKDIR_ROOT"] = str(tmp_path / "projects")
    os.environ["FACTORY_GATES_DIR"] = str(tmp_path / "gates")
    yield tmp_path
    for k in ("FACTORY_ENV", "FACTORY_LLM_BACKEND", "FACTORY_AUTO_APPROVE_GATES",
              "FACTORY_CHECKPOINT_DB_PATH", "FACTORY_WORKDIR_ROOT", "FACTORY_GATES_DIR"):
        os.environ.pop(k, None)


def test_full_pipeline(mock_env, live_deploy):
    """Полный прогон: релиз состоялся (живой деплой) -> отчёт -> стратегия (L58)."""
    from factory.graph.builder import create_factory_graph

    g = create_factory_graph()
    try:
        out = g.run("itest", initial={"project_id": "itest", "thread_id": "itest"})

        # Прошли весь граф до reporting
        assert out.get("latest_report"), "Отчёт не сформирован"
        assert out.get("kill_continue_gate_id"), "Гейт kill/continue не создан"
        assert out.get("growth_draft"), "Черновик контента не создан"

        # Новые этапы: дизайн до разработки + независимая верификация
        assert out.get("design_spec"), "Макет не создан (этап DESIGN)"
        assert out.get("verification_report"), "Отчёт верификации не создан"
        assert out.get("verification_passed") is True, "Независимая верификация не пройдена"

        # state.json сгенерирован
        workdir = Path(g.settings.workdir_root) / "itest"
        assert (workdir / "state.json").exists(), "state.json не создан"
        assert (workdir / "README.md").exists(), "README (проекция) не создан"

        # Чекпоинт сохранён: статус показывает ту же фазу
        st = g.get_state("itest")
        assert st.get("phase") in (
            "execution", "qa", "verification", "reporting", "ideation", "done",
        )
    finally:
        g.close()


def test_checkpoint_resume(mock_env):
    """resume с того же thread_id продолжает с чекпоинта, не начиная заново."""
    from factory.graph.builder import create_factory_graph

    g1 = create_factory_graph()
    try:
        g1.run("resume-test", initial={"project_id": "resume-test", "thread_id": "resume-test"})
    finally:
        g1.close()

    g2 = create_factory_graph()
    try:
        st = g2.get_state("resume-test")
        assert st, "Чекпоинт не сохранён между запусками процесса"
        assert st.get("task_graph") is not None, "Граф задач должен быть в чекпоинте"
    finally:
        g2.close()


def test_growth_creates_publish_gate(mock_env):
    """growth_node создаёт гейт PUBLIC_COMMUNICATION на публикацию черновика."""
    from factory.graph.builder import create_factory_graph

    g = create_factory_graph()
    try:
        out = g.run("pub-gate", initial={"project_id": "pub-gate", "thread_id": "pub-gate"})
        gate_id = out.get("publish_gate_id")
        assert gate_id, "Гейт публикации не создан"
        gate = g.gates.load(gate_id)
        assert gate is not None
        assert gate.gate_type.value == "public_comm"
        # auto-approve не действует на HUMAN_ONLY_GATES — гейт ждёт владельца
        assert not gate.is_approved(), "PUBLIC_COMMUNICATION не должен авто-одобряться"
        # Без одобрения публикации нет (поле не заполняется — publish_node не вызван)
        assert not out.get("published"), "Публикация без гейта недопустима"
    finally:
        g.close()


def test_resume_applies_late_publish_approval(mock_env):
    """Одобрение публикации после остановки релиза применяется при resume.

    Регрессия UX: гейт создаётся в growth, а решение владелец принимает уже
    после остановки потока. В L58 остановка стала явной — `awaiting_release`:
    пока продукт не в свете, отчёта нет. В mock-среде публикация dry-run,
    поэтому даже после одобрения релиз НЕ состоялся — и это видно в состоянии.
    """
    from factory.graph.builder import create_factory_graph

    g = create_factory_graph()
    try:
        out = g.run("pub-late", initial={"project_id": "pub-late", "thread_id": "pub-late"})
        gate_id = out["publish_gate_id"]
        assert not out.get("published"), "Публикация без решения владельца недопустима"
        assert out.get("phase") == "awaiting_release"
        assert (out.get("release") or {}).get("released") is False

        g.gates.decide(gate_id, approved=True, comment="публикуем позже")
        resumed = g.run("pub-late")
        published = resumed.get("published") or []
        assert len(published) == 1, f"Ожидалась отложенная публикация, получено {published}"
        assert published[0]["gate_id"] == gate_id
        assert published[0]["dry_run"] is True
        # dry-run — не выход в свет: конвейер по-прежнему стоит на релизе.
        assert resumed.get("phase") == "awaiting_release"
        assert "dry-run" in (resumed.get("release") or {}).get("reason", "")

        # Повторный resume не публикует второй раз.
        again = g.run("pub-late")
        assert len(again.get("published") or []) == 1
    finally:
        g.close()


def test_publish_requires_approved_gate(mock_env):
    """publish_node публикует только при APPROVED гейте и пишет аудит-запись."""
    from factory.graph.builder import create_factory_graph
    from factory.graph.nodes import publish_node

    g = create_factory_graph()
    try:
        out = g.run("pub-ok", initial={"project_id": "pub-ok", "thread_id": "pub-ok"})
        gate_id = out["publish_gate_id"]
        state = {"publish_gate_id": gate_id, "growth_draft": out["growth_draft"]}

        # 1) Гейт pending -> публикации нет
        assert publish_node(state, g.deps).get("published") == []

        # 2) Владелец одобрил -> публикация с аудит-записью
        g.gates.decide(gate_id, approved=True, comment="публикуем")
        result = publish_node(state, g.deps)
        published = result.get("published") or []
        assert len(published) == 1, f"Ожидалась одна публикация, получено {published}"
        assert published[0]["gate_id"] == gate_id
        assert published[0]["platform"] == "telegram"
        assert published[0]["ai_disclosure"] is True
        # Без токена — dry-run, внешнего вызова нет
        assert published[0]["dry_run"] is True
    finally:
        g.close()


def test_publish_telegram_real_call(monkeypatch):
    """С токеном publish() делает реальный вызов Bot API и возвращает message_id."""
    import httpx

    from factory.agents.growth import ContentDraft, GrowthAgent
    from factory.domain.gate import Gate, GateType

    captured: dict = {}

    class _Resp:
        status_code = 200

        @staticmethod
        def json():
            return {"ok": True, "result": {"message_id": 4242}}

    class _Client:
        def __init__(self, *a, **kw):
            pass

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        def post(self, url, json=None):
            captured["url"] = url
            captured["json"] = json
            return _Resp()

    monkeypatch.setattr(httpx, "Client", _Client)

    gate = Gate.create(
        gate_type=GateType.PUBLIC_COMMUNICATION,
        project_id="p1",
        description="test",
        unlocks=["publish:telegram"],
    )
    gate.approve(decided_by="owner")

    agent = GrowthAgent(llm=None, telegram_token="T0KEN", telegram_chat_id="-100123")
    draft = ContentDraft(platform="telegram", title="T", body="Hello", ai_disclosure_required=True)
    record = agent.publish(draft, gate)

    assert record["dry_run"] is False
    assert record["external_id"] == "4242"
    assert "T0KEN" in captured["url"]
    assert captured["json"]["chat_id"] == "-100123"
    assert "Сгенерировано с помощью ИИ" in captured["json"]["text"]


def test_publish_telegram_error_does_not_raise(monkeypatch):
    """Сбой сети при публикации не роняет граф — ошибка уходит в аудит-запись."""
    import httpx

    from factory.agents.growth import ContentDraft, GrowthAgent
    from factory.domain.gate import Gate, GateType

    class _Client:
        def __init__(self, *a, **kw):
            pass

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        def post(self, url, json=None):
            raise httpx.ConnectError("boom")

    monkeypatch.setattr(httpx, "Client", _Client)

    gate = Gate.create(
        gate_type=GateType.PUBLIC_COMMUNICATION,
        project_id="p1",
        description="test",
        unlocks=["publish:telegram"],
    )
    gate.approve(decided_by="owner")

    agent = GrowthAgent(llm=None, telegram_token="T", telegram_chat_id="1")
    draft = ContentDraft(platform="telegram", title="T", body="B")
    record = agent.publish(draft, gate)

    assert record["dry_run"] is False
    assert "boom" in record["error"]


def test_publish_email_dry_run_without_smtp():
    """Без SMTP-настроек email-публикация остаётся dry-run (аудит без внешнего вызова)."""
    from factory.agents.growth import ContentDraft, GrowthAgent
    from factory.domain.gate import Gate, GateType

    gate = Gate.create(
        gate_type=GateType.PUBLIC_COMMUNICATION,
        project_id="p1",
        description="test",
        unlocks=["publish:email"],
    )
    gate.approve(decided_by="owner")

    agent = GrowthAgent(llm=None)
    draft = ContentDraft(platform="email", title="Тема", body="Текст", ai_disclosure_required=True)
    record = agent.publish(draft, gate)

    assert record["dry_run"] is True
    assert record["platform"] == "email"
    assert not record.get("error")


def test_publish_email_real_call(monkeypatch):
    """С SMTP-настройками publish() отправляет письмо и возвращает external_id."""
    import smtplib

    from factory.agents.growth import ContentDraft, GrowthAgent
    from factory.domain.gate import Gate, GateType

    captured: dict = {}

    class _SMTP:
        def __init__(self, host, port, timeout=None, context=None):
            captured["host"] = host
            captured["port"] = port

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        def ehlo(self):
            captured["ehlo"] = True

        def starttls(self, context=None):
            captured["tls"] = True

        def login(self, user, password):
            captured["login"] = (user, password)

        def send_message(self, msg):
            captured["msg"] = msg

    monkeypatch.setattr(smtplib, "SMTP", _SMTP)

    gate = Gate.create(
        gate_type=GateType.PUBLIC_COMMUNICATION,
        project_id="p1",
        description="test",
        unlocks=["publish:email"],
    )
    gate.approve(decided_by="owner")

    agent = GrowthAgent(
        llm=None,
        email_host="smtp.example.com",
        email_port=587,
        email_user="bot",
        email_password="secret",
        email_from="bot@example.com",
        email_to="list@example.com",
    )
    draft = ContentDraft(platform="email", title="Тема", body="Текст", ai_disclosure_required=True)
    record = agent.publish(draft, gate)

    assert record["dry_run"] is False
    assert record["external_id"] == "smtp:list@example.com"
    assert captured["host"] == "smtp.example.com"
    assert captured["tls"] is True
    assert captured["login"] == ("bot", "secret")
    assert captured["msg"]["To"] == "list@example.com"
    assert captured["msg"]["Message-ID"], "Message-ID обязателен: без него письмо — спам"
    assert captured["msg"]["Date"], "Date обязателен (RFC 5322)"
    assert "Сгенерировано с помощью ИИ" in captured["msg"].get_content()
    assert record["message_id"] == captured["msg"]["Message-ID"]
