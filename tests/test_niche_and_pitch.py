"""Тесты нишевой стратегии, скаутов с бюджетом, живого RealityFilter и pitch.

Проверяется фактическое поведение:
  * NicheThesis/opportunity_score поднимают идею с рвами и фазами;
  * скауты получают разные «линзы», дубли отсекаются, деньги — только с гейтом;
  * RealityFilter ищет живые аналоги, кэширует и не падает на ошибках сети;
  * pitch-документ создаётся до дизайна и пишется в каталог проекта.
"""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from factory.agents.ideation import LENSES, IdeaScoutAgent, scout_ideas
from factory.agents.pitch import PitchAgent
from factory.domain.idea import Idea, NicheThesis
from factory.domain.pitch import PitchDeck
from factory.services.budget_router import Assignment
from factory.services.reality_filter import RealityFilter

IDEA_PAYLOAD = {
    "idea_id": "idea-1",
    "title": "Планировщик тренировок для бегунов",
    "description": "Адаптивный план тренировок на данных о восстановлении.",
    "target_market": "Бегуны-любители",
    "revenue_estimate_monthly_usd": {"low": 100, "mid": 400, "high": 1500},
    "effort_estimate_days": 14,
    "competition_score": 0.6,
    "confidence": 0.7,
    "source_agent": "grok",
}

NICHE_PAYLOAD = {
    "moats": [
        {"name": "данные о восстановлении", "kind": "data", "strength": 0.9},
        {"name": "клубы бегунов", "kind": "distribution", "strength": 0.7},
    ],
    "moats_hold_scaling": True,
    "market_width": "приложения + часы + клубы",
    "market_depth": "ежедневно 12 месяцев",
    "cost_advantage": "одна модель вместо тренеров",
    "cost_gap_pct": 60,
    "displacement_plan": "в 10 раз дешевле тренера",
    "platform_layer": "слой планов для часов и клубов",
    "platform_lock_in": 0.5,
    "audience": {"segment": "бегуны", "size_users": 250000, "paying_share": 0.03},
    "phases": [
        {"phase": "pre_seed", "goal": "проверить боль", "must_do": ["10 интервью"]},
        {"phase": "seed", "goal": "MVP", "must_do": ["MVP"]},
        {"phase": "a", "goal": "рост", "must_do": ["каналы"]},
        {"phase": "b", "goal": "платформа", "must_do": ["API"]},
        {"phase": "c", "goal": "масштаб", "must_do": ["новые рынки"]},
    ],
}


def _idea(**kw) -> Idea:
    base = dict(IDEA_PAYLOAD)
    base.pop("idea_id")
    base.update(kw)
    return Idea(**base)


class _FakeLLM:
    """LLM, который возвращает заранее заданный payload (для детерминизма)."""

    def __init__(self, payload: dict):
        self.payload = payload
        self.prompts: list[str] = []

    def complete_json(self, prompt, schema, provider=None, **kw):
        self.prompts.append(prompt)
        return schema.model_validate(self.payload)


class _Router:
    def __init__(self, assignment: Assignment):
        self.assignment = assignment
        self.tasks: list[str] = []

    def assign(self, task_tier: str = "free", task_id: str = "?") -> Assignment:
        self.tasks.append(task_id)
        return self.assignment


# --------------------------------------------------------------- ниша и оценка

class TestNicheThesis:
    def test_idea_without_niche_loses_half_weight(self):
        idea = _idea()
        assert idea.niche is None
        assert idea.niche_score() == 0.0
        assert idea.opportunity_score() == pytest.approx(
            idea.rank_score() * 0.5, abs=1e-3
        )

    def test_full_niche_scores_high(self):
        niche = NicheThesis.model_validate(NICHE_PAYLOAD)
        assert niche.phases_covered() == 1.0
        assert niche.moat_strength() == pytest.approx(0.8)
        assert niche.niche_score() > 0.8

    def test_niche_boosts_opportunity(self):
        plain = _idea()
        strong = _idea(niche=NICHE_PAYLOAD)
        assert strong.opportunity_score() > plain.opportunity_score()

    def test_invalid_phase_rejected(self):
        bad = dict(NICHE_PAYLOAD)
        bad["phases"] = [{"phase": "series_z", "goal": "нет"}]
        with pytest.raises(Exception):
            NicheThesis.model_validate(bad)


# --------------------------------------------------------------------- скауты

class TestScoutLenses:
    def test_lenses_differ_per_source(self):
        llm = _FakeLLM(IDEA_PAYLOAD)
        grok = IdeaScoutAgent(llm, source="grok")
        gpt = IdeaScoutAgent(llm, source="gpt")
        assert grok.lens == LENSES["grok"]
        assert grok.lens != gpt.lens

    def test_scout_prompt_contains_lens_and_niche_requirements(self):
        llm = _FakeLLM(IDEA_PAYLOAD)
        IdeaScoutAgent(llm, source="claude").scout()
        prompt = llm.prompts[0]
        assert LENSES["claude"] in prompt
        assert "platform_layer" in prompt  # нишевый тезис требуется от модели


class TestScoutBudget:
    def test_blocked_without_spend_approval(self):
        llm = _FakeLLM(IDEA_PAYLOAD)
        router = _Router(Assignment(provider="mock", tier="paid",
                                   reason="лимит трат", needs_approval=True))
        out = scout_ideas(llm, router=router)
        assert out.ideas == []
        assert len(out.blocked) == 3
        assert llm.prompts == []  # ни одного вызова LLM без разрешения на траты

    def test_spend_approval_unblocks(self):
        llm = _FakeLLM(IDEA_PAYLOAD)
        router = _Router(Assignment(provider="mock", tier="paid",
                                   reason="лимит трат", needs_approval=True))
        out = scout_ideas(llm, router=router, spend_approved=True)
        assert len(out.ideas) == 1
        assert out.skipped_duplicates == 2  # одинаковые идеи не дублируются

    def test_router_called_per_scout(self):
        llm = _FakeLLM(IDEA_PAYLOAD)
        router = _Router(Assignment(provider="mock", tier="free", reason="ok"))
        scout_ideas(llm, router=router)
        assert router.tasks == ["scout:grok", "scout:gpt", "scout:claude"]

    def test_distinct_ideas_are_kept(self):
        class _MultiLIdea(_FakeLLM):
            def __init__(self):
                super().__init__(IDEA_PAYLOAD)
                self.n = 0

            def complete_json(self, prompt, schema, provider=None, **kw):
                self.n += 1
                payload = dict(IDEA_PAYLOAD)
                payload["title"] = f"Идея номер {self.n}"
                return schema.model_validate(payload)

        llm = _MultiLIdea()
        out = scout_ideas(llm)
        assert len(out.ideas) == 3
        assert out.skipped_duplicates == 0


# ------------------------------------------------------------ живой фильтр

class _LiveFilter(RealityFilter):
    """Фильтр с подменёнными источниками: сети нет, числа заданы."""

    def __init__(self, dup_threshold: int = 20, count: int = 30):
        super().__init__(dup_threshold=dup_threshold, live_search=True)
        self.count = count
        self.calls = 0

    def _search_github(self, phrase: str):
        def fetch():
            self.calls += 1
            return self.count, [f"github://org/repo-{i}" for i in range(3)]

        return self._cached(f"github:{phrase}", fetch)

    def _search_hackernews(self, phrase: str):
        return 2, ["hn://1"]

    def _search_producthunt(self, phrase: str):
        return 0, []


class TestRealityFilterLive:
    def test_live_search_marks_duplicate(self):
        res = _LiveFilter(count=30).filter(_idea())
        assert res.is_duplicate
        assert res.analog_count >= 30
        assert any(m.startswith("github://") for m in res.similar_products)

    def test_live_search_below_threshold(self):
        res = _LiveFilter(count=2).filter(_idea())
        assert not res.is_duplicate

    def test_live_search_off_by_default(self):
        res = RealityFilter().filter(_idea())
        assert not any(m.startswith("github://") for m in res.similar_products)

    def test_http_error_isolated(self, monkeypatch):
        mine = RealityFilter(live_search=True)

        def boom(*a, **kw):
            raise RuntimeError("сеть недоступна")

        monkeypatch.setattr(
            "factory.services.reality_filter.httpx.Client", boom, raising=True
        )
        res = mine.filter(_idea())
        assert res.is_duplicate is False  # ошибки сети не роняют пайплайн

    def test_cache_prevents_second_call(self):
        filt = _LiveFilter(count=5)
        filt.filter(_idea())
        filt.filter(_idea())
        assert filt.calls == 1

    def test_cached_failure_not_cached(self):
        filt = RealityFilter(live_search=True, cache_ttl_seconds=60)
        calls = {"n": 0}

        def flaky():
            calls["n"] += 1
            raise RuntimeError("boom")

        assert filt._cached("k", flaky) == (0, [])
        filt._cached("k", flaky)
        assert calls["n"] == 2  # ошибка не кэшируется: следующий прогон пробует снова


# ------------------------------------------------------------------------ pitch

class TestPitchAgent:
    def test_build_fills_from_idea_and_niche(self):
        llm = _FakeLLM({})  # модель «ничего не ответила»
        deck = PitchAgent(llm).build(_idea(niche=NICHE_PAYLOAD))
        assert deck.product_name == IDEA_PAYLOAD["title"]
        assert len(deck.phases) == 5  # фазы добраны из нишевого тезиса
        assert deck.audience_size_users == 250000
        assert deck.moats

    def test_persist_writes_json_and_markdown(self, tmp_path):
        deck = PitchAgent(_FakeLLM({})).build(_idea(niche=NICHE_PAYLOAD))
        deck = PitchAgent(_FakeLLM({})).persist(deck, tmp_path)
        assert (tmp_path / "pitch.json").exists()
        md = (tmp_path / "pitch.md").read_text(encoding="utf-8")
        assert "## Фазы развития" in md
        assert deck.md_path.endswith("pitch.md")

    def test_markdown_reports_missing_phases(self):
        deck = PitchDeck(product_name="X", phases=[])
        md = PitchAgent.render_markdown(deck)
        assert "Не описаны фазы" in md

    def test_llm_failure_falls_back(self):
        class _Broken:
            def complete_json(self, *a, **kw):
                raise RuntimeError("модель недоступна")

        deck = PitchAgent(_Broken()).build(_idea())
        assert deck.product_name == IDEA_PAYLOAD["title"]
        assert deck.slides  # детерминированные слайды


class TestPitchNode:
    def test_node_writes_pitch_before_design(self, tmp_path):
        from factory.graph.nodes import pitch_node

        deps = SimpleNamespace(
            llm=_FakeLLM({}), workdir_root=str(tmp_path), pitch_enabled=True
        )
        state = {
            "project_id": "pitch-test",
            "shortlisted": [_idea(niche=NICHE_PAYLOAD).model_dump()],
            "market_analyses": [],
        }
        ret = pitch_node(state, deps)
        assert ret["phase"] == "pitch"
        assert ret["pitch"]["phases"]
        assert (tmp_path / "pitch-test" / "pitch.md").exists()

    def test_node_is_idempotent(self):
        from factory.graph.nodes import pitch_node

        deps = SimpleNamespace(llm=_FakeLLM({}), workdir_root="/tmp/x", pitch_enabled=True)
        existing = PitchDeck(product_name="Готово", md_path="/tmp/x/pitch.md")
        ret = pitch_node(
            {"project_id": "p", "shortlisted": [], "pitch": existing.model_dump()}, deps
        )
        assert ret == {"phase": "pitch", "pitch_path": "/tmp/x/pitch.md"}

    def test_node_disabled(self):
        from factory.graph.nodes import pitch_node

        deps = SimpleNamespace(llm=_FakeLLM({}), workdir_root="/tmp/x", pitch_enabled=False)
        assert pitch_node({}, deps) == {"phase": "pitch"}
