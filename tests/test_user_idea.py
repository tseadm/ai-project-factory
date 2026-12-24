"""L58: два режима идеации — ИИ придумывает сам или владелец приносит свою идею.

Раньше фабрика умела только одно: скауты (три линзы LLM) генерировали идеи,
фильтр реальности отсеивал похожие, а гейт `idea_approval` показывал шорт-лист.
Владельцу, который уже знает, что строить, приходилось ждать генерацию и
смотреть, как его идею подменяют чужой.

Теперь `state["user_idea"]` переключает режим: скауты не вызываются, идея
владельца берётся дословно (заголовок и описание — его слова, LLM только
упаковывает её в схему), фильтр реальности её не выбрасывает (аналоги
показываются в гейте), а `idea_source` в состоянии говорит, откуда идея.
"""

from __future__ import annotations

import pytest

from factory.domain.idea import Idea, RevenueEstimate

OWN_IDEA = "Сервис напоминаний для барбершопов: клиент забывает про стрижку"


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


# ------------------------------------------------------------------ helpers


class _StubLLM:
    """LLM, который возвращает заданную Idea (или падает)."""

    def __init__(self, idea: Idea | None = None, fail: bool = False):
        self.idea = idea
        self.fail = fail
        self.prompts: list[str] = []

    def complete_json(self, prompt: str, schema: type | None = None, **kwargs):
        self.prompts.append(prompt)
        if self.fail:
            raise RuntimeError("провайдер недоступен")
        return self.idea


class _Deps:
    def __init__(self, llm):
        self.llm = llm


def _enriched() -> Idea:
    return Idea(
        title="Чужая идея от модели",
        description="Модель придумала своё",
        target_market="барбершопы в США",
        core_features=["напоминания по SMS", "журнал визитов", "оплата"],
        revenue_estimate_monthly_usd=RevenueEstimate(low=200, mid=1200, high=4000),
        effort_estimate_days=21,
        competition_score=0.4,
        confidence=0.7,
    )


# ------------------------------------------------------------------ helpers узла


def test_idea_from_text_keeps_owner_words():
    from factory.graph.nodes import _idea_from_text

    idea = _idea_from_text("  Моя   идея  ")
    assert idea.title == "Моя идея"
    assert idea.description == "Моя идея"
    assert idea.source_agent == "owner"
    assert idea.revenue_estimate_monthly_usd.mid == 0
    assert idea.source_signals == []


def test_idea_from_text_handles_empty_text():
    from factory.graph.nodes import _idea_from_text

    idea = _idea_from_text("   ")
    assert idea.title == "идея владельца"
    assert idea.source_agent == "owner"


def test_owner_idea_keeps_title_and_description():
    """LLM не подменяет заказ: заголовок и описание — слова владельца."""
    from factory.graph.nodes import _owner_idea

    llm = _StubLLM(_enriched())
    idea = _owner_idea(OWN_IDEA, _Deps(llm))
    assert idea.title == OWN_IDEA
    assert idea.description == OWN_IDEA
    assert idea.source_agent == "owner"
    # Из ответа модели берём только то, чего в тексте владельца нет.
    assert idea.target_market == "барбершопы в США"
    assert idea.core_features == ["напоминания по SMS", "журнал визитов", "оплата"]
    assert idea.effort_estimate_days == 21


def test_owner_idea_prompt_forbids_replacing_the_idea():
    from factory.graph.nodes import _owner_idea

    llm = _StubLLM(_enriched())
    _owner_idea(OWN_IDEA, _Deps(llm))
    prompt = llm.prompts[0]
    assert "НЕ придумывай другую" in prompt
    assert OWN_IDEA in prompt


def test_owner_idea_survives_llm_failure():
    """Модель недоступна — идея владельца всё равно идёт в поток."""
    from factory.graph.nodes import _owner_idea

    idea = _owner_idea(OWN_IDEA, _Deps(_StubLLM(fail=True)))
    assert idea.title == OWN_IDEA
    assert idea.description == OWN_IDEA
    assert idea.source_agent == "owner"


def test_owner_idea_truncates_long_text():
    from factory.graph.nodes import _idea_from_text

    idea = _idea_from_text("я" * 900)
    assert len(idea.title) == 120
    assert len(idea.description) == 500


# ------------------------------------------------------------------ ideation_node


def test_ideation_owner_mode_uses_owner_idea(env):
    from factory.graph.builder import create_factory_graph
    from factory.graph.nodes import ideation_node

    g = create_factory_graph()
    try:
        out = ideation_node(
            {"project_id": "own-1", "thread_id": "own-1", "user_idea": OWN_IDEA},
            g.deps,
        )
        assert out["idea_source"] == "owner"
        assert out["shortlisted"], "Идея владельца должна попасть в шорт-лист"
        first = out["shortlisted"][0]
        assert first["source_agent"] == "owner"
        assert OWN_IDEA in first["title"]
        gate = g.deps.gates.load(out["idea_gate_id"])
        assert gate is not None
        assert gate.context.get("source") == "owner"
        assert "Ваша идея" in gate.description
    finally:
        g.close()


def test_ideation_ai_mode_still_uses_scouts(env):
    from factory.graph.builder import create_factory_graph
    from factory.graph.nodes import ideation_node

    g = create_factory_graph()
    try:
        out = ideation_node({"project_id": "ai-1", "thread_id": "ai-1"}, g.deps)
        assert out["idea_source"] == "ai"
        gate = g.deps.gates.load(out["idea_gate_id"])
        assert gate.context.get("source") is None
        assert "Выберите идею из шорт-листа" in gate.description
    finally:
        g.close()


def test_blank_user_idea_falls_back_to_ai(env):
    """Пробелы вместо идеи — это обычный режим ИИ, а не «пустая своя идея»."""
    from factory.graph.builder import create_factory_graph
    from factory.graph.nodes import ideation_node

    g = create_factory_graph()
    try:
        out = ideation_node(
            {"project_id": "blank-1", "thread_id": "blank-1", "user_idea": "   "}, g.deps
        )
        assert out["idea_source"] == "ai"
        assert out["shortlisted"]
    finally:
        g.close()


def test_owner_idea_is_not_dropped_as_duplicate(env, monkeypatch):
    """Фильтр реальности не выбрасывает идею владельца — он показывает аналоги."""
    from factory.graph.builder import create_factory_graph
    from factory.graph.nodes import ideation_node
    from factory.services.reality_filter import RealityFilterResult

    g = create_factory_graph()
    try:
        analogs = ["https://analog-1.example", "https://analog-2.example"]

        def _dup(idea):
            return RealityFilterResult(
                idea=idea,
                similar_products=list(analogs),
                analog_count=len(analogs),
                is_duplicate=True,
            )

        monkeypatch.setattr(g.deps.reality, "filter", _dup)
        out = ideation_node(
            {"project_id": "own-dup", "thread_id": "own-dup", "user_idea": OWN_IDEA},
            g.deps,
        )
        assert out["shortlisted"], "Идея владельца выброшена — так нельзя"
        gate = g.deps.gates.load(out["idea_gate_id"])
        assert gate.context.get("analogs") == analogs
    finally:
        g.close()


def test_ai_ideas_are_still_dropped_as_duplicates(env, monkeypatch):
    """Для идей ИИ фильтр реальности работает как раньше (жёстко)."""
    from factory.graph.builder import create_factory_graph
    from factory.graph.nodes import ideation_node
    from factory.services.reality_filter import RealityFilterResult

    g = create_factory_graph()
    try:
        def _dup(idea):
            return RealityFilterResult(
                idea=idea, similar_products=["https://a.example"], analog_count=1,
                is_duplicate=True,
            )

        monkeypatch.setattr(g.deps.reality, "filter", _dup)
        out = ideation_node({"project_id": "ai-dup", "thread_id": "ai-dup"}, g.deps)
        assert "errors" in out
        assert out["errors"] == ["Все идеи отсеяны фильтром реальности"]
    finally:
        g.close()


# ------------------------------------------------------------------ граф


def test_graph_run_carries_owner_idea(env):
    from factory.graph.builder import create_factory_graph

    g = create_factory_graph()
    try:
        out = g.run(
            "own-run",
            initial={
                "project_id": "own-run",
                "thread_id": "own-run",
                "user_idea": OWN_IDEA,
                "idea_source": "owner",
            },
        )
        assert out["idea_source"] == "owner"
        assert OWN_IDEA in out["shortlisted"][0]["title"]
        gate = g.gates.load(out["idea_gate_id"])
        assert gate.context.get("source") == "owner"
    finally:
        g.close()


# ------------------------------------------------------------------ CLI


def test_cli_idea_helper_normalises_text():
    from factory.cli import _user_idea_from

    assert _user_idea_from("  моя   идея ") == "моя идея"
    assert _user_idea_from("") == ""


def test_cli_idea_helper_reads_file(tmp_path):
    from factory.cli import _user_idea_from

    path = tmp_path / "idea.md"
    path.write_text("Идея из файла\n\nвторая строка", encoding="utf-8")
    assert _user_idea_from(idea_file=str(path)) == "Идея из файла вторая строка"


def test_cli_idea_helper_rejects_both_sources(tmp_path):
    import typer

    from factory.cli import _user_idea_from

    path = tmp_path / "idea.md"
    path.write_text("идея", encoding="utf-8")
    with pytest.raises(typer.Exit):
        _user_idea_from("текст", idea_file=str(path))


def test_cli_idea_helper_rejects_missing_file(tmp_path):
    import typer

    from factory.cli import _user_idea_from

    with pytest.raises(typer.Exit):
        _user_idea_from(idea_file=str(tmp_path / "нет-такого.md"))


def test_cli_idea_helper_truncates_to_limit():
    from factory.cli import MAX_IDEA_CHARS, _user_idea_from

    assert len(_user_idea_from("я" * (MAX_IDEA_CHARS + 500))) == MAX_IDEA_CHARS


def test_cli_run_with_idea_reaches_owner_mode(env):
    from typer.testing import CliRunner

    from factory.cli import app as cli_app
    from factory.graph.builder import create_factory_graph

    res = CliRunner().invoke(cli_app, ["run", "--thread", "cli-own", "--idea", OWN_IDEA])
    assert res.exit_code == 0, res.output
    assert "своя идея" in res.output.lower()
    g = create_factory_graph()
    try:
        st = g.get_state("cli-own")
        assert st["idea_source"] == "owner"
        assert st["user_idea"] == OWN_IDEA
        assert OWN_IDEA in st["shortlisted"][0]["title"]
    finally:
        g.close()


def test_cli_run_rejects_idea_and_file_together(env, tmp_path):
    from typer.testing import CliRunner

    from factory.cli import app as cli_app

    path = tmp_path / "idea.txt"
    path.write_text("идея", encoding="utf-8")
    res = CliRunner().invoke(
        cli_app,
        ["run", "--thread", "cli-bad", "--idea", "текст", "--idea-file", str(path)],
    )
    assert res.exit_code == 1


def test_cli_run_without_idea_keeps_ai_mode(env):
    from typer.testing import CliRunner

    from factory.cli import app as cli_app
    from factory.graph.builder import create_factory_graph

    res = CliRunner().invoke(cli_app, ["run", "--thread", "cli-ai"])
    assert res.exit_code == 0, res.output
    g = create_factory_graph()
    try:
        st = g.get_state("cli-ai")
        assert st["idea_source"] == "ai"
        assert not st.get("user_idea")
    finally:
        g.close()


# ------------------------------------------------------------------ веб


def test_web_run_initial_carries_idea():
    from factory.web.app import RunRequest, _run_initial

    initial = _run_initial(RunRequest(thread_id="w1", brief="", idea="  мой продукт "))
    assert initial["user_idea"] == "мой продукт"
    assert initial["idea_source"] == "owner"
    assert initial["project_id"] == "w1"


def test_web_run_initial_without_idea_is_ai_mode():
    from factory.web.app import RunRequest, _run_initial

    initial = _run_initial(RunRequest(thread_id="w2"))
    assert initial["user_idea"] == ""
    assert initial["idea_source"] == "ai"


def test_web_run_request_accepts_idea():
    from factory.web.app import RunRequest

    req = RunRequest(thread_id="w3", idea=OWN_IDEA)
    assert req.idea == OWN_IDEA
    assert RunRequest(thread_id="w4").idea == ""
