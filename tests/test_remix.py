"""L60: кнопка «хочу такой же» — витрина ведёт в форму забега с готовой идеей.

Виральная петля L59 показывала релиз, но человеку с витрины некуда было идти:
кнопка вела на главную, где форма спрашивала только бриф, а свою идею SPA
отправлять не умела вовсе. Здесь проверяется второй шаг петли: витрина отдаёт
идею (`/api/showcase/<id>`), форма подставляет её, поток получает
`remix_of = <id>` и `idea_source = remix:<id>`, а наружу по-прежнему отдаётся
только релиз, который в свете.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from factory.services import showcase

REMIX_IDEA = "Кофейная подписка. Три тарифа и форма заявки."


@pytest.fixture()
def workdir(tmp_path):
    return tmp_path / "projects"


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


def _card(project_id: str = "src-1", released: bool = True) -> showcase.Card:
    return showcase.build(
        project_id,
        release={
            "released": released,
            "live_url": "https://coffee.example" if released else "",
            "reason": "" if released else "гейт не решён",
        },
        idea={"title": "Кофейная подписка", "description": "Три тарифа и форма заявки."},
        idea_source="owner",
    )


def _publish(workdir: Path, project_id: str = "src-1", released: bool = True) -> None:
    showcase.write_card(workdir / project_id[:32], _card(project_id, released))


# ------------------------------------------------------------------ сервис


def test_remix_idea_joins_title_and_description():
    assert showcase.remix_idea(_card()) == REMIX_IDEA


def test_remix_idea_without_description_is_title():
    card = showcase.build(
        "src-2",
        release={"released": True, "live_url": "https://x.dev"},
        idea={"title": "Кофейная подписка"},
    )
    assert showcase.remix_idea(card) == "Кофейная подписка"


def test_remix_idea_is_limited_for_the_form():
    card = showcase.build(
        "src-3",
        release={"released": True, "live_url": "https://x.dev"},
        idea={"title": "я" * 100, "description": "а" * 500},
    )
    idea = showcase.remix_idea(card)
    assert len(idea) <= showcase.IDEA_LIMIT
    assert "\n" not in idea


def test_remix_source_names_the_release():
    assert showcase.remix_source("src-1") == "remix:src-1"
    assert showcase.remix_source("  src-1  ") == "remix:src-1"


@pytest.mark.parametrize("bad", ["", "   ", "../etc", "a/b", "проект", ".."])
def test_remix_source_rejects_bad_ids(bad):
    assert showcase.remix_source(bad) == ""


def test_remix_url_is_the_single_entry_of_the_loop():
    """Галерея, шаблоны и витрина ведут по одному адресу (L71)."""
    assert showcase.remix_url("src-1") == "/?remix=src-1"


@pytest.mark.parametrize("bad", ["", "   ", "../etc", "a/b", "проект"])
def test_remix_url_rejects_bad_ids(bad):
    assert showcase.remix_url(bad) == ""


def test_is_remix_reads_the_prefix():
    assert showcase.is_remix("remix:src-1") is True
    assert showcase.is_remix("owner") is False
    assert showcase.is_remix("ai") is False
    assert showcase.is_remix("") is False


# ------------------------------------------------------------------ состояние


def test_state_declares_remix_of():
    """Поле обязано быть в схеме состояния, иначе чекпоинт его потеряет."""
    from factory.graph.state import FactoryState

    assert "remix_of" in FactoryState.__annotations__


# ------------------------------------------------------------------ идеация


def test_ideation_marks_remix_source(env):
    from factory.graph.builder import create_factory_graph
    from factory.graph.nodes import ideation_node

    g = create_factory_graph()
    try:
        out = ideation_node(
            {
                "project_id": "rm-1",
                "thread_id": "rm-1",
                "user_idea": REMIX_IDEA,
                "remix_of": "src-1",
            },
            g.deps,
        )
        assert out["idea_source"] == "remix:src-1"
        assert out["shortlisted"], "Идея ремейка должна попасть в шорт-лист"
        gate = g.deps.gates.load(out["idea_gate_id"])
        assert gate is not None
        assert gate.context.get("source") == "owner"
        assert gate.context.get("remix_of") == "src-1"
    finally:
        g.close()


def test_remix_idea_gets_market_analysis(env):
    """Скауты в ремейке не вызываются, но анализ рынка идти обязан.

    Сигналы трендов собираются только в режиме скаутов — раньше в режиме
    владельца `signals_text` был не определён, анализ падал и рынок оставался
    пустым (в гейте не было видно конкурентов).
    """
    from factory.graph.builder import create_factory_graph
    from factory.graph.nodes import ideation_node

    g = create_factory_graph()
    try:
        out = ideation_node(
            {
                "project_id": "rm-market",
                "thread_id": "rm-market",
                "user_idea": REMIX_IDEA,
                "remix_of": "src-1",
            },
            g.deps,
        )
        assert out["market_analyses"], "Анализ рынка должен пройти и без скаутов"
        gate = g.deps.gates.load(out["idea_gate_id"])
        assert gate is not None
        assert gate.context.get("market_analysis")
    finally:
        g.close()


def test_ideation_without_remix_keeps_owner_source(env):
    from factory.graph.builder import create_factory_graph
    from factory.graph.nodes import ideation_node

    g = create_factory_graph()
    try:
        out = ideation_node(
            {"project_id": "rm-2", "thread_id": "rm-2", "user_idea": REMIX_IDEA},
            g.deps,
        )
        assert out["idea_source"] == "owner"
        gate = g.deps.gates.load(out["idea_gate_id"])
        assert gate is not None
        assert "remix_of" not in gate.context
    finally:
        g.close()


def test_remix_without_idea_is_plain_ai_mode(env):
    """Без текста идеи ремейк не засчитывается: фабрика ищет идею сама."""
    from factory.graph.builder import create_factory_graph
    from factory.graph.nodes import ideation_node

    g = create_factory_graph()
    try:
        out = ideation_node(
            {"project_id": "rm-3", "thread_id": "rm-3", "remix_of": "src-1"},
            g.deps,
        )
        assert out["idea_source"] == "ai"
        gate = g.deps.gates.load(out["idea_gate_id"])
        assert gate is not None
        assert "remix_of" not in gate.context
    finally:
        g.close()


def test_bad_remix_id_falls_back_to_owner(env):
    from factory.graph.builder import create_factory_graph
    from factory.graph.nodes import ideation_node

    g = create_factory_graph()
    try:
        out = ideation_node(
            {
                "project_id": "rm-4",
                "thread_id": "rm-4",
                "user_idea": REMIX_IDEA,
                "remix_of": "../чужой",
            },
            g.deps,
        )
        assert out["idea_source"] == "owner"
    finally:
        g.close()


# ------------------------------------------------------------------ веб: запрос


def test_run_request_has_remix_field():
    from factory.web.app import RunRequest

    assert RunRequest(thread_id="w0").remix_of == ""
    assert RunRequest(thread_id="w1", remix_of="src-1").remix_of == "src-1"


def test_run_initial_carries_remix():
    from factory.web.app import RunRequest, _run_initial

    initial = _run_initial(
        RunRequest(thread_id="w1", idea="  мой продукт ", remix_of=" src-1 ")
    )
    assert initial["idea_source"] == "remix:src-1"
    assert initial["remix_of"] == "src-1"
    assert initial["user_idea"] == "мой продукт"


def test_run_initial_ignores_remix_without_idea():
    from factory.web.app import RunRequest, _run_initial

    initial = _run_initial(RunRequest(thread_id="w2", remix_of="src-1"))
    assert initial["idea_source"] == "ai"
    assert initial["remix_of"] == ""
    assert initial["user_idea"] == ""


def test_run_initial_drops_bad_remix_id():
    from factory.web.app import RunRequest, _run_initial

    initial = _run_initial(
        RunRequest(thread_id="w3", idea="мой продукт", remix_of="../etc/passwd")
    )
    assert initial["idea_source"] == "owner"
    assert initial["remix_of"] == ""


# ------------------------------------------------------------------ веб: карточка


@pytest.fixture()
def client(tmp_path, monkeypatch, workdir):
    monkeypatch.setenv("FACTORY_ENV", "test")
    monkeypatch.setenv("FACTORY_LLM_BACKEND", "mock")
    monkeypatch.setenv("FACTORY_WORKDIR_ROOT", str(workdir))
    monkeypatch.setenv("FACTORY_CHECKPOINT_DB_PATH", str(tmp_path / "ckpt.sqlite3"))
    monkeypatch.setenv("FACTORY_GATES_DIR", str(tmp_path / "gates"))
    monkeypatch.chdir(tmp_path)

    from factory.config import clear_settings_cache

    clear_settings_cache()
    from fastapi.testclient import TestClient

    from factory.web.app import app

    with TestClient(app) as tc:
        yield tc
    clear_settings_cache()


def test_showcase_json_serves_released_with_idea(client, workdir):
    _publish(workdir, "api-1")
    resp = client.get("/api/showcase/api-1")
    assert resp.status_code == 200
    data = resp.json()
    assert data["project_id"] == "api-1"
    assert data["title"] == "Кофейная подписка"
    assert data["remix_idea"] == REMIX_IDEA
    assert data["live_url"] == "https://coffee.example"
    assert data["remix_url"] == "/?remix=api-1"


def test_showcase_json_hides_unreleased(client, workdir):
    _publish(workdir, "api-2", released=False)
    resp = client.get("/api/showcase/api-2")
    assert resp.status_code == 404
    assert "Кофейная подписка" not in resp.text


def test_showcase_json_unknown_is_404(client):
    assert client.get("/api/showcase/nope").status_code == 404
    assert client.get("/api/showcase/нет-такого").status_code == 404


def test_showcase_json_needs_no_api_key(client, workdir, monkeypatch):
    """Кнопка «хочу такой же» приходит с витрины — ключа у человека нет."""
    monkeypatch.setenv("FACTORY_REQUIRE_API_KEY", "true")
    from factory.config import clear_settings_cache

    clear_settings_cache()
    _publish(workdir, "api-3")
    assert client.get("/api/showcase/api-3").status_code == 200


# ------------------------------------------------------------------ CLI


def test_cli_remix_idea_takes_card_text(env, workdir):
    from factory.cli import _remix_idea_from

    _publish(workdir, "src-1")
    assert _remix_idea_from("src-1") == REMIX_IDEA


def test_cli_remix_idea_rejects_bad_id(env):
    import typer

    from factory.cli import _remix_idea_from

    with pytest.raises(typer.Exit):
        _remix_idea_from("../etc")


def test_cli_remix_idea_requires_release_in_light(env, workdir):
    import typer

    from factory.cli import _remix_idea_from

    _publish(workdir, "dark-1", released=False)
    with pytest.raises(typer.Exit):
        _remix_idea_from("dark-1")
    with pytest.raises(typer.Exit):
        _remix_idea_from("нет-такого")


def test_cli_run_rejects_remix_and_idea_together(env):
    from typer.testing import CliRunner

    from factory.cli import app as cli_app

    res = CliRunner().invoke(
        cli_app, ["run", "--thread", "cli-bad", "--remix", "src-1", "--idea", "текст"]
    )
    assert res.exit_code == 1


def test_cli_run_with_remix_marks_the_source(env, workdir):
    from typer.testing import CliRunner

    from factory.cli import app as cli_app
    from factory.graph.builder import create_factory_graph

    _publish(workdir, "src-1")
    res = CliRunner().invoke(cli_app, ["run", "--thread", "cli-rm", "--remix", "src-1"])
    assert res.exit_code == 0, res.output
    assert "ремейк" in res.output.lower()
    g = create_factory_graph()
    try:
        st = g.get_state("cli-rm")
        assert st["idea_source"] == "remix:src-1"
        assert st["remix_of"] == "src-1"
        assert REMIX_IDEA in st["user_idea"]
    finally:
        g.close()


def test_cli_run_remix_without_release_fails(env):
    from typer.testing import CliRunner

    from factory.cli import app as cli_app

    res = CliRunner().invoke(cli_app, ["run", "--thread", "cli-dark", "--remix", "нет"])
    assert res.exit_code == 1


# ------------------------------------------------------------------ SPA


def _spa() -> str:
    return (
        Path(__file__).resolve().parents[1] / "src" / "factory" / "web" / "static" / "index.html"
    ).read_text(encoding="utf-8")


def test_spa_form_has_idea_field_and_remix():
    page = _spa()
    assert 'id="run-idea"' in page
    assert 'id="run-remix"' in page
    assert "remix_of" in page
    assert "/api/showcase/" in page
    assert "prefillRemix" in page


def test_spa_quickstart_prefills_the_idea_and_keeps_the_source():
    """«Сделай такой же» ведёт в быстрый старт, а не в пустую форму (L71)."""
    page = _spa()
    assert 'id="qs-idea"' in page
    assert 'id="qs-remix"' in page
    prefill = page.split("async function prefillRemix")[1].split("async function runThread")[0]
    assert 'document.getElementById("qs-idea").value = idea' in prefill
    assert 'qsBox.dataset.remix = card.project_id' in prefill
    assert 'href="/gallery"' in prefill
    quick = page.split("async function runQuickStart")[1].split("async function pollJob")[0]
    assert 'getElementById("qs-remix").dataset.remix' in quick
    assert "remix_of: remixOf" in quick
    assert "body: JSON.stringify(payload)" in quick


def test_showcase_json_is_plain_json(client, workdir):
    """Карточка — обычный JSON: SPA читает её без разбора HTML."""
    _publish(workdir, "api-4")
    resp = client.get("/api/showcase/api-4")
    assert resp.headers["content-type"].startswith("application/json")
    assert json.loads(resp.text)["released"] is True
