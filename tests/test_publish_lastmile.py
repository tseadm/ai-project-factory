"""Последняя миля публикации (L28): одобрил гейт -> черновик ушёл в свет.

Дыра, которую закрывает L28: гейт `public_comm` создаётся на этапе growth, но
одобрение гейта само по себе ничего не публиковало. Владелец должен был
помнить, какой поток продолжать, и вручную запускать `factory resume`;
кнопка «Одобрить» в дашборде тоже только меняла статус. Теперь
`FactoryGraph.publish_from_gate` — единая точка последней мили, а её зовут
`factory gate decide`, `factory publish` и `POST /api/gates/{id}/decide`.
"""

from __future__ import annotations

import json
import os

import pytest

_ENV_KEYS = (
    "FACTORY_ENV",
    "FACTORY_LLM_BACKEND",
    "FACTORY_AUTO_APPROVE_GATES",
    "FACTORY_CHECKPOINT_DB_PATH",
    "FACTORY_WORKDIR_ROOT",
    "FACTORY_GATES_DIR",
    "FACTORY_OPTOUT_PATH",
    "FACTORY_OUTREACH_SENT_PATH",
    "FACTORY_PUBLISH_EMAIL_ACCOUNTS_PATH",
    "FACTORY_PUBLISH_TELEGRAM_TOKEN",
    "FACTORY_PUBLISH_TELEGRAM_CHAT_ID",
    "FACTORY_PRODUCTHUNT_PUBLISH_ENABLED",
    "FACTORY_PRODUCTHUNT_TOKEN",
)


@pytest.fixture()
def pub_env(tmp_path):
    """Герметичное окружение: mock-LLM, свои каталоги/бд, без токенов публикации."""
    for key in _ENV_KEYS:
        os.environ.pop(key, None)
    os.environ["FACTORY_ENV"] = "test"
    os.environ["FACTORY_LLM_BACKEND"] = "mock"
    # Решения по остальным гейтам — авто, чтобы поток дошёл до growth/reporting.
    # PUBLIC_COMMUNICATION при этом всё равно ждёт владельца (HUMAN_ONLY).
    os.environ["FACTORY_AUTO_APPROVE_GATES"] = "true"
    os.environ["FACTORY_CHECKPOINT_DB_PATH"] = str(tmp_path / "ckpt.sqlite3")
    os.environ["FACTORY_WORKDIR_ROOT"] = str(tmp_path / "projects")
    os.environ["FACTORY_GATES_DIR"] = str(tmp_path / "gates")
    os.environ["FACTORY_OPTOUT_PATH"] = str(tmp_path / "optout.json")
    os.environ["FACTORY_OUTREACH_SENT_PATH"] = str(tmp_path / "outreach_sent.json")
    os.environ["FACTORY_PUBLISH_EMAIL_ACCOUNTS_PATH"] = str(tmp_path / "mail_accounts.json")
    from factory.config import clear_settings_cache

    clear_settings_cache()
    yield tmp_path
    for key in _ENV_KEYS:
        os.environ.pop(key, None)
    clear_settings_cache()


def _run_thread(thread_id: str) -> dict:
    """Прогнать поток до конца и вернуть состояние (черновик + гейт публикации)."""
    from factory.graph.builder import create_factory_graph

    g = create_factory_graph()
    try:
        out = g.run(thread_id, initial={"project_id": thread_id, "thread_id": thread_id})
        assert out.get("publish_gate_id"), "гейт публикации не создан"
        assert out.get("growth_draft"), "черновик не создан"
        return out
    finally:
        g.close()


# ------------------------------------------------------- publish_from_gate


def test_publish_from_gate_ships_approved_draft(pub_env):
    """Одобренный гейт + черновик -> запись публикации в состоянии потока."""
    from factory.graph.builder import create_factory_graph

    out = _run_thread("lm-ok")
    gate_id = out["publish_gate_id"]

    g = create_factory_graph()
    try:
        # До решения владельца публикации нет.
        assert not g.get_state("lm-ok").get("published")
        g.gates.decide(gate_id, approved=True, decided_by="test-owner", comment="в свет")

        result = g.publish_from_gate(gate_id)
        assert result["ok"] is True, result
        assert result["already"] is False
        assert result["thread_id"] == "lm-ok"
        published = result["published"]
        assert len(published) == 1, published
        assert published[0]["gate_id"] == gate_id
        assert published[0]["platform"] == "telegram"
        assert published[0]["ai_disclosure"] is True
        # Токена нет -> dry-run, но запись есть: владелец видит, что одобрение дошло.
        assert published[0]["dry_run"] is True

        st = g.get_state("lm-ok")
        assert len(st.get("published") or []) == 1, "публикация не попала в чекпоинт"
    finally:
        g.close()


def test_publish_from_gate_refuses_pending_gate(pub_env):
    """Без одобрения владельца публикации нет — human-in-the-loop не обойти."""
    from factory.graph.builder import create_factory_graph

    out = _run_thread("lm-pending")
    gate_id = out["publish_gate_id"]

    g = create_factory_graph()
    try:
        result = g.publish_from_gate(gate_id)
        assert result["ok"] is False
        assert "не одобрен" in result["error"]
        assert not g.get_state("lm-pending").get("published")
    finally:
        g.close()


def test_publish_from_gate_is_idempotent(pub_env):
    """Повторный вызов не отправляет черновик второй раз."""
    from factory.graph.builder import create_factory_graph

    out = _run_thread("lm-twice")
    gate_id = out["publish_gate_id"]

    g = create_factory_graph()
    try:
        g.gates.decide(gate_id, approved=True)
        first = g.publish_from_gate(gate_id)
        assert first["ok"] and not first["already"]

        second = g.publish_from_gate(gate_id)
        assert second["ok"] is True
        assert second["already"] is True
        assert len(second["published"]) == 1

        assert len(g.get_state("lm-twice").get("published") or []) == 1
    finally:
        g.close()


def test_publish_from_gate_unknown_gate(pub_env):
    from factory.graph.builder import create_factory_graph

    g = create_factory_graph()
    try:
        result = g.publish_from_gate("gate-нет-такого")
        assert result["ok"] is False
        assert "не найден" in result["error"]
    finally:
        g.close()


def test_publish_from_gate_without_thread(pub_env):
    """Гейт одобрен, но потока с чекпоинтами нет — внятная ошибка, не падение."""
    from factory.domain.gate import GateType
    from factory.graph.builder import create_factory_graph

    g = create_factory_graph()
    try:
        gate = g.gates.create(
            gate_type=GateType.PUBLIC_COMMUNICATION,
            project_id="ghost-project",
            description="нет такого потока",
        )
        g.gates.decide(gate.gate_id, approved=True)
        result = g.publish_from_gate(gate.gate_id)
        assert result["ok"] is False
        assert "не найден" in result["error"]
    finally:
        g.close()


def test_publish_from_gate_without_draft(pub_env):
    """Поток есть, черновика нет — публиковать нечего, причина названа."""
    from factory.domain.gate import GateType
    from factory.graph.builder import create_factory_graph

    g = create_factory_graph()
    try:
        g.graph.update_state(
            {"configurable": {"thread_id": "lm-nodraft"}},
            {"project_id": "lm-nodraft", "phase": "done"},
        )
        gate = g.gates.create(
            gate_type=GateType.PUBLIC_COMMUNICATION,
            project_id="lm-nodraft",
            description="черновика нет",
        )
        g.gates.decide(gate.gate_id, approved=True)

        result = g.publish_from_gate(gate.gate_id)
        assert result["ok"] is False
        assert "growth_draft" in result["error"]
    finally:
        g.close()


def test_resume_after_lastmile_publish_does_not_duplicate(pub_env):
    """После публикации через гейт `factory resume` не публикует второй раз."""
    from factory.graph.builder import create_factory_graph

    out = _run_thread("lm-resume")
    gate_id = out["publish_gate_id"]

    g = create_factory_graph()
    try:
        g.gates.decide(gate_id, approved=True)
        assert g.publish_from_gate(gate_id)["ok"] is True

        again = g.run("lm-resume")
        assert len(again.get("published") or []) == 1
    finally:
        g.close()


# ------------------------------------------------------------------- CLI


def test_cli_publish_single_gate_json(pub_env):
    """`factory publish --gate ID --json` отдаёт машинный результат."""
    from typer.testing import CliRunner

    from factory.cli import app as cli_app
    from factory.graph.builder import create_factory_graph

    out = _run_thread("lm-cli-one")
    gate_id = out["publish_gate_id"]
    g = create_factory_graph()
    try:
        g.gates.decide(gate_id, approved=True)
    finally:
        g.close()

    result = CliRunner().invoke(cli_app, ["publish", "--gate", gate_id, "--json"])
    assert result.exit_code == 0, result.output
    payload = json.loads(result.output[result.output.index("{") :])
    entry = payload["results"][0]
    assert entry["ok"] is True
    assert entry["published"][0]["gate_id"] == gate_id


def test_cli_publish_batch_picks_approved_gates(pub_env):
    """Без `--gate` команда сама находит одобренные гейты публикации."""
    from typer.testing import CliRunner

    from factory.cli import app as cli_app
    from factory.graph.builder import create_factory_graph

    out = _run_thread("lm-cli-batch")
    gate_id = out["publish_gate_id"]
    g = create_factory_graph()
    try:
        g.gates.decide(gate_id, approved=True)
    finally:
        g.close()

    result = CliRunner().invoke(cli_app, ["publish"])
    assert result.exit_code == 0, result.output
    assert "telegram" in result.output
    assert gate_id in result.output


def test_cli_publish_batch_with_nothing_approved(pub_env):
    from typer.testing import CliRunner

    from factory.cli import app as cli_app

    _run_thread("lm-cli-none")
    result = CliRunner().invoke(cli_app, ["publish"])
    assert result.exit_code == 0, result.output
    assert "Одобренных гейтов публикации нет" in result.output


def test_cli_gate_decide_publishes_approved_draft(pub_env):
    """`factory gate decide --approve` сам доводит черновик до публикации."""
    from typer.testing import CliRunner

    from factory.cli import app as cli_app
    from factory.graph.builder import create_factory_graph

    out = _run_thread("lm-cli-decide")
    gate_id = out["publish_gate_id"]

    result = CliRunner().invoke(cli_app, ["gate", "decide", gate_id, "--approve"])
    assert result.exit_code == 0, result.output
    assert "approved" in result.output
    assert "telegram" in result.output and "dry-run" in result.output

    g = create_factory_graph()
    try:
        assert len(g.get_state("lm-cli-decide").get("published") or []) == 1
    finally:
        g.close()


def test_cli_gate_decide_no_publish_flag(pub_env):
    """`--no-publish` — владелец хочет одобрить сейчас, а публиковать позже."""
    from typer.testing import CliRunner

    from factory.cli import app as cli_app
    from factory.graph.builder import create_factory_graph

    out = _run_thread("lm-cli-nopub")
    gate_id = out["publish_gate_id"]

    result = CliRunner().invoke(
        cli_app, ["gate", "decide", gate_id, "--approve", "--no-publish"]
    )
    assert result.exit_code == 0, result.output

    g = create_factory_graph()
    try:
        assert not g.get_state("lm-cli-nopub").get("published")
    finally:
        g.close()


# ------------------------------------------------------------------- web


def test_web_decide_approve_returns_publication(pub_env):
    """Кнопка «Одобрить» в дашборде публикует черновик, а не только меняет статус."""
    from fastapi.testclient import TestClient

    from factory.web.app import app

    out = _run_thread("lm-web-ok")
    gate_id = out["publish_gate_id"]

    with TestClient(app) as tc:
        resp = tc.post(
            f"/api/gates/{gate_id}/decide",
            json={"approved": True, "decided_by": "web-owner", "comment": "в свет"},
        )
        assert resp.status_code == 200, resp.text
        body = resp.json()
        assert body["status"] == "approved"
        publication = body["publication"]
        assert publication["ok"] is True
        assert publication["published"][0]["gate_id"] == gate_id

        thread = tc.get("/api/threads/lm-web-ok").json()
        assert len(thread.get("published") or []) == 1


def test_web_decide_reject_does_not_publish(pub_env):
    from fastapi.testclient import TestClient

    from factory.web.app import app

    out = _run_thread("lm-web-no")
    gate_id = out["publish_gate_id"]

    with TestClient(app) as tc:
        resp = tc.post(f"/api/gates/{gate_id}/decide", json={"approved": False})
        assert resp.status_code == 200, resp.text
        body = resp.json()
        assert body["status"] == "rejected"
        assert "publication" not in body

        thread = tc.get("/api/threads/lm-web-no").json()
        assert not thread.get("published")


def test_web_decide_publish_false_skips_publication(pub_env):
    from fastapi.testclient import TestClient

    from factory.web.app import app

    out = _run_thread("lm-web-skip")
    gate_id = out["publish_gate_id"]

    with TestClient(app) as tc:
        resp = tc.post(
            f"/api/gates/{gate_id}/decide",
            json={"approved": True, "publish": False},
        )
        assert resp.status_code == 200, resp.text
        assert "publication" not in resp.json()
        assert not tc.get("/api/threads/lm-web-skip").json().get("published")


def test_web_decide_other_gate_type_is_untouched(pub_env, live_deploy):
    """Гейт не про публикацию (kill/continue) — публикации не запускаем.

    `live_deploy` нужен, чтобы поток дошёл до отчёта и создал гейт kill/continue:
    в L58 без выхода в свет конвейер останавливается на `awaiting_release`.
    """
    from fastapi.testclient import TestClient

    from factory.web.app import app

    out = _run_thread("lm-web-other")
    kill_gate = out.get("kill_continue_gate_id")
    assert kill_gate, "гейт kill/continue не создан"

    with TestClient(app) as tc:
        resp = tc.post(f"/api/gates/{kill_gate}/decide", json={"approved": True})
        assert resp.status_code == 200, resp.text
        assert "publication" not in resp.json()
        assert not tc.get("/api/threads/lm-web-other").json().get("published")
