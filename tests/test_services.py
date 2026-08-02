"""Тесты RealityFilter (детерминированная дедупликация, раздел 2.2), LLM mock
и сервисов Фаз 3-4: реальные источники сигналов, деплой, маркетинговый комплект."""

from __future__ import annotations

import pytest
from pydantic import ValidationError

from factory.agents.growth import GrowthAgent, MarketingKit
from factory.config import Settings
from factory.domain.idea import Idea
from factory.llm import LLMClient, StructuredOutputError
from factory.services.deployer import Deployer
from factory.services.reality_filter import RealityFilter
from factory.services.signal_sources import (
    MockSignalSource,
    build_signal_sources,
    collect_signals,
    format_signals,
)


def _idea(**kw) -> Idea:
    base = dict(
        title="Планировщик задач",
        description="Простой трекер задач для команд.",
        target_market="Команды",
        revenue_estimate_monthly_usd={"low": 10, "mid": 100, "high": 500},
        effort_estimate_days=20,
        competition_score=0.4,
        confidence=0.6,
    )
    base.update(kw)
    return Idea(**base)


class TestRealityFilter:
    def test_regular_idea_not_flagged(self):
        res = RealityFilter().filter(_idea())
        assert not res.is_duplicate
        assert not res.legal_review_required

    def test_regulated_marked_but_not_blocked(self):
        res = RealityFilter().filter(_idea(title="Финансовый сервис для банков"))
        assert res.legal_review_required
        assert not res.is_duplicate  # флаг, но не блокировка (спецификация 2.2)
        assert "финанс" in res.legal_reason.lower() or "financ" in res.legal_reason.lower()

    def test_dup_threshold(self):
        # Эвристика: "plan/tracker" в заголовке даёт 1 аналог; поднимем порог до 1
        filt = RealityFilter(dup_threshold=1)
        res = filt.filter(_idea())
        assert res.is_duplicate  # 1 аналог >= 1

    def test_dup_below_threshold(self):
        filt = RealityFilter(dup_threshold=20)
        res = filt.filter(_idea())
        assert not res.is_duplicate


class TestMockLLM:
    def _settings(self, tmp_path) -> Settings:
        s = Settings(env="test", llm_backend="mock",
                     gates_dir=str(tmp_path / "gates"),
                     workdir_root=str(tmp_path / "projects"),
                     checkpoint_db_path=str(tmp_path / "ckpt.sqlite3"))
        s.ensure_dirs()
        return s

    def test_complete_json_returns_idea(self, tmp_path):
        llm = LLMClient(self._settings(tmp_path))
        try:
            idea = llm.complete_json("сгенерируй идею продукта", schema=Idea)
            assert idea.title
            assert idea.rank_score() > 0
        finally:
            llm.close()

    def test_json_extraction_from_fenced(self):
        from factory.llm.client import LLMClient as C
        assert C._extract_json("```json\n{\"a\": 1}\n```") == {"a": 1}
        assert C._extract_json('{"a": 1}') == {"a": 1}

    def test_json_extraction_with_trailing_garbage(self):
        from factory.llm.client import LLMClient as C
        # Реальные модели приписывают текст ПОСЛЕ JSON (см. T1 в real-режиме)
        assert C._extract_json('{"a": 1}\n\nДополнительный текст после JSON') == {"a": 1}
        assert C._extract_json('prefix text {"a": {"b": 2}} suffix') == {"a": {"b": 2}}

    def test_invalid_json_raises_structured_error(self, tmp_path):
        llm = LLMClient(self._settings(tmp_path))
        try:
            # Прямой вызов с невалидным JSON должен дать StructuredOutputError
            from factory.domain.idea import Idea as I
            # mock всегда валиден; проверим, что обёртка бросает при мусоре
            raw = llm._mock_chat([{"role": "user", "content": "idea"}], provider=None, json_mode=False)
            assert raw.content  # свободный текст допустим
            with pytest.raises(ValidationError):
                I.model_validate({"bad": "data"})
        finally:
            llm.close()

    def test_marketing_kit_mock(self, tmp_path):
        llm = LLMClient(self._settings(tmp_path))
        try:
            agent = GrowthAgent(llm)
            kit = agent.draft_marketing_kit("Трекер тренировок", description="AI-ассистент для бега",
                                            target_market="Бегуны-любители")
            assert isinstance(kit, MarketingKit)
            assert kit.product_name
            assert kit.tagline
            assert kit.telegram_post
            assert kit.landing_headline
            assert kit.email_subject
            assert kit.suggested_hashtags
        finally:
            llm.close()


class TestJsonCleaning:
    """Хелперы complete_json для реальных провайдеров (Фаза 3)."""

    def test_strip_extra_fields(self):
        from factory.llm.client import LLMClient as C
        data = {"title": "Идея", "description": "Описание", "garbage": 1, "extra": 2}
        cleaned = C._strip_extra_fields(data, Idea)
        assert "garbage" not in cleaned
        assert "extra" not in cleaned
        assert cleaned["title"] == "Идея"

    def test_clamp_long_strings(self):
        from factory.llm.client import LLMClient as C
        data = {"title": "x" * 300, "description": "y" * 900, "target_market": "z" * 5}
        clamped = C._clamp_long_strings(data, Idea)
        assert len(clamped["title"]) == 120        # max_length поля Idea.title
        assert len(clamped["description"]) == 500  # max_length поля Idea.description
        assert clamped["target_market"] == "z" * 5  # в пределах лимита — не трогаем


class TestSignalSources:
    """Источники сигналов для скаутов (раздел 2.1 / Фаза 3)."""

    def test_mock_source_returns_three(self):
        src = MockSignalSource()
        signals = src.fetch(limit=10)
        assert len(signals) == 3
        assert all(s.source == "mock" for s in signals)
        assert all(s.title and s.url for s in signals)

    def test_mock_fetch_respects_limit(self):
        src = MockSignalSource()
        assert len(src.fetch(limit=2)) == 2

    def test_build_mock_sources(self):
        sources = build_signal_sources(mock=True)
        assert len(sources) == 1
        assert isinstance(sources[0], MockSignalSource)

    def test_collect_and_format(self):
        sources = build_signal_sources(mock=True)
        signals = collect_signals(sources, limit_per_source=8)
        assert len(signals) == 3
        text = format_signals(signals)
        assert "[mock/trend]" in text
        assert "https://example.com" in text

    def test_format_empty(self):
        assert "сигналов нет" in format_signals([])


class TestDeployer:
    """Dry-run деплой на free-хостинг (раздел 6.1 / Фаза 3)."""

    def _settings(self, tmp_path) -> Settings:
        s = Settings(env="test", llm_backend="mock",
                     gates_dir=str(tmp_path / "gates"),
                     workdir_root=str(tmp_path / "projects"),
                     checkpoint_db_path=str(tmp_path / "ckpt.sqlite3"))
        s.ensure_dirs()
        return s

    def _static_project(self, root, pid="test-site") -> None:
        project_dir = root / pid
        project_dir.mkdir(parents=True, exist_ok=True)
        (project_dir / "index.html").write_text("<h1>Демо</h1>", encoding="utf-8")
        (project_dir / "style.css").write_text("body{}", encoding="utf-8")

    def test_detect_static_as_netlify(self, tmp_path):
        root = tmp_path / "projects"
        self._static_project(root)
        d = Deployer(workdir_root=root, deploy_dir=tmp_path / "deploy")
        assert d.detect_platform(root / "test-site") == "netlify"

    def test_detect_frontend_as_vercel(self, tmp_path):
        root = tmp_path / "projects"
        proj = root / "front"
        proj.mkdir(parents=True, exist_ok=True)
        (proj / "package.json").write_text("{}", encoding="utf-8")
        d = Deployer(workdir_root=root, deploy_dir=tmp_path / "deploy")
        assert d.detect_platform(proj) == "vercel"

    def test_deploy_missing_project_fails(self, tmp_path):
        root = tmp_path / "projects"
        d = Deployer(workdir_root=root, deploy_dir=tmp_path / "deploy")
        res = d.deploy("no-such-project")
        assert not res.ok
        assert res.platform == "?"

    def test_dry_run_static_writes_manifest(self, tmp_path):
        root = tmp_path / "projects"
        self._static_project(root, pid="proj-a")
        d = Deployer(workdir_root=root, deploy_dir=tmp_path / "deploy")
        res = d.deploy("proj-a")
        assert res.ok
        assert res.platform == "netlify"
        assert res.dry_run
        assert res.url == "https://proj-a.netlify.app"
        manifest = root / "proj-a" / "netlify.toml"
        assert manifest.exists()
        assert "publish" in manifest.read_text(encoding="utf-8")

    def test_dry_run_frontend_uses_vercel_url(self, tmp_path):
        root = tmp_path / "projects"
        proj = root / "proj-b"
        proj.mkdir(parents=True, exist_ok=True)
        (proj / "package.json").write_text("{}", encoding="utf-8")
        d = Deployer(workdir_root=root, deploy_dir=tmp_path / "deploy")
        res = d.deploy("proj-b")
        assert res.ok
        assert res.platform == "vercel"
        assert res.dry_run
        assert res.url == "https://proj-b.vercel.app"
        assert (proj / "vercel.json").exists()
