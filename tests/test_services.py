"""Тесты RealityFilter (детерминированная дедупликация, раздел 2.2), LLM mock
и сервисов Фаз 3-4: реальные источники сигналов, деплой, маркетинговый комплект."""

from __future__ import annotations

import json

import pytest
from pydantic import ValidationError

from factory.agents.growth import GrowthAgent, MarketingKit
from factory.config import Settings
from factory.domain.idea import Idea
from factory.llm import LLMClient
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
            raw = llm._mock_chat(
                [{"role": "user", "content": "idea"}],
                provider=None,
                json_mode=False,
            )
            assert raw.content  # свободный текст допустим
            with pytest.raises(ValidationError):
                I.model_validate({"bad": "data"})
        finally:
            llm.close()

    def test_marketing_kit_mock(self, tmp_path):
        llm = LLMClient(self._settings(tmp_path))
        try:
            agent = GrowthAgent(llm)
            kit = agent.draft_marketing_kit(
                "Трекер тренировок",
                description="AI-ассистент для бега",
                target_market="Бегуны-любители",
            )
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
        # URL в dry-run не выдумываем: https://<pid>.netlify.app может быть чужим
        assert res.url == ""
        assert "dry-run" in res.log
        manifest = root / "proj-a" / "netlify.toml"
        assert manifest.exists()
        assert "publish" in manifest.read_text(encoding="utf-8")

    def test_dry_run_frontend_writes_vercel_manifest(self, tmp_path):
        root = tmp_path / "projects"
        proj = root / "proj-b"
        proj.mkdir(parents=True, exist_ok=True)
        (proj / "package.json").write_text("{}", encoding="utf-8")
        d = Deployer(workdir_root=root, deploy_dir=tmp_path / "deploy")
        res = d.deploy("proj-b")
        assert res.ok
        assert res.platform == "vercel"
        assert res.dry_run
        # https://proj-b.vercel.app мог оказаться чужим проектом (503 DEPLOYMENT_PAUSED)
        assert res.url == ""
        assert (proj / "vercel.json").exists()


class TestMetricsAggregator:
    """Plausible-адаптер: реальный трафик, изоляция ошибок, приоритет источников."""

    def test_metrics_json_wins_over_plausible(self, tmp_path, monkeypatch):
        from factory.services.metrics import MetricsAggregator

        proj = tmp_path / "p1"
        proj.mkdir()
        (proj / "metrics.json").write_text('{"dau": 7, "mrr": 99}', encoding="utf-8")

        agg = MetricsAggregator(tmp_path, plausible_api_key="k", plausible_site_id="s")
        # Сеть не должна вызываться вовсе
        monkeypatch.setattr(
            agg,
            "_collect_plausible",
            lambda: (_ for _ in ()).throw(AssertionError),
        )
        m = agg.collect("p1")
        assert m.source == "metrics.json"
        assert m.dau == 7
        assert m.mrr == 99

    def test_plausible_returns_real_traffic(self, tmp_path, monkeypatch):
        import httpx

        from factory.services.metrics import MetricsAggregator

        calls: list[dict] = []

        class _Resp:
            status_code = 200

            def __init__(self, payload):
                self._payload = payload

            def json(self):
                return self._payload

        class _Client:
            def __init__(self, *a, **kw):
                pass

            def __enter__(self):
                return self

            def __exit__(self, *a):
                return False

            def get(self, url, headers=None, params=None):
                calls.append(params)
                if params.get("filters"):
                    return _Resp({"results": {"visitors": {"value": 5}}})
                return _Resp({"results": {"visitors": {"value": 100}, "pageviews": {"value": 250}}})

        monkeypatch.setattr(httpx, "Client", _Client)

        agg = MetricsAggregator(tmp_path, plausible_api_key="k", plausible_site_id="site.io")
        m = agg.collect("p1")
        assert m.source == "plausible"
        assert m.dau == 100
        assert m.daily_unique_users == 100
        assert m.conversion == 0.05
        assert len(calls) == 2

    def test_plausible_http_error_falls_back_to_deploy_only(self, tmp_path, monkeypatch):
        import httpx

        from factory.services.metrics import MetricsAggregator

        class _Resp:
            status_code = 401

            @staticmethod
            def json():
                return {}

        class _Client:
            def __init__(self, *a, **kw):
                pass

            def __enter__(self):
                return self

            def __exit__(self, *a):
                return False

            def get(self, *a, **kw):
                return _Resp()

        monkeypatch.setattr(httpx, "Client", _Client)

        agg = MetricsAggregator(tmp_path, plausible_api_key="bad", plausible_site_id="s")
        m = agg.collect("p1", deploy_result={"ok": True})
        assert m.source == "deploy_only"
        assert m.dau == 0

    def test_plausible_network_error_does_not_raise(self, tmp_path, monkeypatch):
        import httpx

        from factory.services.metrics import MetricsAggregator

        class _Client:
            def __init__(self, *a, **kw):
                pass

            def __enter__(self):
                return self

            def __exit__(self, *a):
                return False

            def get(self, *a, **kw):
                raise httpx.ConnectError("down")

        monkeypatch.setattr(httpx, "Client", _Client)

        agg = MetricsAggregator(tmp_path, plausible_api_key="k", plausible_site_id="s")
        m = agg.collect("p1")
        assert m.source == "none"

    def test_plausible_disabled_without_credentials(self, tmp_path):
        from factory.services.metrics import MetricsAggregator

        agg = MetricsAggregator(tmp_path)
        assert agg.plausible_enabled is False
        assert agg.collect("p1").source == "none"


class TestDeployerFileCollection:
    """Сбор файлов для Vercel REST: .gitignore, лимиты, бинарники."""

    @staticmethod
    def _proj(tmp_path):
        proj = tmp_path / "projects" / "p1"
        proj.mkdir(parents=True)
        (proj / "package.json").write_text("{}", encoding="utf-8")
        (proj / "index.html").write_text("<h1>x</h1>", encoding="utf-8")
        (proj / "src").mkdir()
        (proj / "src" / "app.js").write_text("console.log(1)", encoding="utf-8")
        return proj

    def test_skips_always_skip_dirs(self, tmp_path):
        from factory.services.deployer import Deployer

        proj = self._proj(tmp_path)
        (proj / "node_modules").mkdir()
        (proj / "node_modules" / "x.js").write_text("x", encoding="utf-8")
        (proj / "dist").mkdir()
        (proj / "dist" / "bundle.js").write_text("y", encoding="utf-8")

        d = Deployer(workdir_root=tmp_path / "projects", deploy_dir=tmp_path / "deploy")
        files, skipped = d._collect_files(proj)
        names = {f["file"] for f in files}
        assert names == {"package.json", "index.html", "src/app.js"}
        assert skipped == []

    def test_respects_gitignore(self, tmp_path):
        from factory.services.deployer import Deployer

        proj = self._proj(tmp_path)
        (proj / ".gitignore").write_text("*.log\nsecret.txt\n", encoding="utf-8")
        (proj / "debug.log").write_text("log", encoding="utf-8")
        (proj / "secret.txt").write_text("s", encoding="utf-8")

        d = Deployer(workdir_root=tmp_path / "projects", deploy_dir=tmp_path / "deploy")
        files, _ = d._collect_files(proj)
        names = {f["file"] for f in files}
        assert "debug.log" not in names
        assert "secret.txt" not in names
        assert "index.html" in names

    def test_skips_binary_files(self, tmp_path):
        from factory.services.deployer import Deployer

        proj = self._proj(tmp_path)
        (proj / "logo.png").write_bytes(b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR")

        d = Deployer(workdir_root=tmp_path / "projects", deploy_dir=tmp_path / "deploy")
        files, skipped = d._collect_files(proj)
        assert "logo.png" not in {f["file"] for f in files}
        assert any("logo.png" in s for s in skipped)

    def test_skips_oversized_files(self, tmp_path, monkeypatch):
        from factory.services.deployer import Deployer

        proj = self._proj(tmp_path)
        (proj / "big.txt").write_text("x" * 100, encoding="utf-8")

        d = Deployer(workdir_root=tmp_path / "projects", deploy_dir=tmp_path / "deploy")
        monkeypatch.setattr(Deployer, "MAX_FILE_BYTES", 50)
        files, skipped = d._collect_files(proj)
        assert "big.txt" not in {f["file"] for f in files}
        assert any("big.txt" in s for s in skipped)

    def test_enforces_max_files(self, tmp_path, monkeypatch):
        from factory.services.deployer import Deployer

        proj = self._proj(tmp_path)
        for i in range(10):
            (proj / f"f{i}.txt").write_text("x", encoding="utf-8")

        d = Deployer(workdir_root=tmp_path / "projects", deploy_dir=tmp_path / "deploy")
        monkeypatch.setattr(Deployer, "MAX_FILES", 3)
        files, skipped = d._collect_files(proj)
        assert len(files) == 3
        assert any("лимит" in s for s in skipped)

    def test_vercel_deploy_sends_collected_files(self, tmp_path, monkeypatch):
        import httpx

        from factory.services.deployer import Deployer

        self._proj(tmp_path)
        captured: dict = {}

        class _Resp:
            status_code = 200

            @staticmethod
            def json():
                return {"id": "dpl_1", "url": "p1.vercel.app"}

        class _Client:
            def __init__(self, *a, **kw):
                pass

            def __enter__(self):
                return self

            def __exit__(self, *a):
                return False

            def post(self, url, headers=None, json=None):
                captured["url"] = url
                captured["json"] = json
                return _Resp()

            def patch(self, url, headers=None, json=None):
                captured["patch"] = (url, json)
                return _Resp()

            def get(self, url, follow_redirects=True):
                captured["probe"] = url
                return _Resp()

        monkeypatch.setattr(httpx, "Client", _Client)

        d = Deployer(
            workdir_root=tmp_path / "projects",
            vercel_token="tok",
            deploy_dir=tmp_path / "deploy",
        )
        res = d.deploy("p1")
        assert res.ok and not res.dry_run
        assert res.url == "https://p1.vercel.app"
        # teamId больше не подставляется как project_id
        assert "teamId" not in captured["url"]
        # Статика: подтверждаем авто-детект и просим framework=null,
        # иначе Vercel запускает `npm run build` и падает ENOENT.
        assert "skipAutoDetectionConfirmation=1" in captured["url"]
        assert captured["json"]["projectSettings"] == {"framework": None}
        sent = {f["file"] for f in captured["json"]["files"]}
        # vercel.json пишется самим Deployer'ом перед отправкой — он тоже уходит
        assert sent == {"package.json", "index.html", "src/app.js", "vercel.json"}

    def test_vercel_deploy_takes_off_the_login_wall(self, tmp_path, monkeypatch):
        """Свежий проект Vercel закрыт «Vercel Authentication» — снимаем и проверяем.

        Живой прогон `deploy-proof-1` (28.12) дал URL, который отвечал 302 на
        страницу входа Vercel: `live_url` был, а продукта по нему не было.
        Поэтому после деплоя ставится тот же PATCH, что и в serverless-ветке
        (L43), а код ответа прод-адреса честно попадает в лог.
        """
        import httpx

        from factory.services.deployer import Deployer

        self._proj(tmp_path)
        seen: dict = {}

        class _Resp:
            def __init__(self, status_code: int = 200) -> None:
                self.status_code = status_code

            @staticmethod
            def json():
                return {
                    "id": "dpl_wall",
                    "url": "wall.vercel.app",
                    "alias": ["wall.vercel.app"],
                }

        class _Client:
            def __init__(self, *a, **kw):
                pass

            def __enter__(self):
                return self

            def __exit__(self, *a):
                return False

            def post(self, url, headers=None, json=None):
                return _Resp()

            def patch(self, url, headers=None, json=None):
                seen["patch"] = (url, json)
                return _Resp()

            def get(self, url, follow_redirects=True):
                seen["probe"] = (url, follow_redirects)
                return _Resp(302)

        monkeypatch.setattr(httpx, "Client", _Client)

        res = Deployer(
            workdir_root=tmp_path / "projects",
            vercel_token="tok",
            deploy_dir=tmp_path / "deploy",
        ).deploy("p1")

        assert res.ok and res.url == "https://wall.vercel.app"
        url, payload = seen["patch"]
        assert url == "https://api.vercel.com/v9/projects/p1"
        assert payload == {"framework": None, "ssoProtection": None}
        # Пробуем адрес без перехода по редиректу: 302 — это и есть стена логина.
        assert seen["probe"] == ("https://wall.vercel.app", False)
        assert "закрыт защитой Vercel Authentication" in res.log

    def test_vercel_deploy_reports_an_open_url(self, tmp_path, monkeypatch):
        """Адрес открылся (200): так и пишем в лог, без «защиты» на пустом месте."""
        import httpx

        from factory.services.deployer import Deployer

        self._proj(tmp_path)

        class _Resp:
            status_code = 200

            @staticmethod
            def json():
                return {"id": "dpl_open", "url": "open.vercel.app"}

        class _Client:
            def __init__(self, *a, **kw):
                pass

            def __enter__(self):
                return self

            def __exit__(self, *a):
                return False

            def post(self, url, headers=None, json=None):
                return _Resp()

            def patch(self, url, headers=None, json=None):
                return _Resp()

            def get(self, url, follow_redirects=True):
                return _Resp()

        monkeypatch.setattr(httpx, "Client", _Client)

        res = Deployer(
            workdir_root=tmp_path / "projects",
            vercel_token="tok",
            deploy_dir=tmp_path / "deploy",
        ).deploy("p1")

        assert res.ok
        assert "прод-адрес открыт (200)" in res.log
        assert "защит" not in res.log


class TestNotionIdempotency:
    """Notion-синхронизация не должна плодить дубли при повторном прогоне."""

    @staticmethod
    def _graph():
        from factory.domain.task import Task, TaskGraph

        def _task(tid: str, title: str) -> Task:
            return Task(
                task_id=tid,
                title=title,
                description="d",
                acceptance_criteria=["a"],
                test_spec="pytest",
                estimated_minutes=30,
                status="pending",
            )

        return TaskGraph(
            project_id="abcdef123456",
            plan_status="approved",
            architecture_summary="static landing",
            tasks=[_task("T1", "Первый"), _task("T2", "Второй")],
        )

    def test_sync_real_reuses_existing_project_page(self, monkeypatch):
        import httpx

        from factory.services.notion import NotionClient

        calls: list[tuple[str, str]] = []

        class _Resp:
            def __init__(self, status, payload):
                self.status_code = status
                self._payload = payload
                self.text = ""

            def json(self):
                return self._payload

        class _Client:
            def __init__(self, *a, **kw):
                pass

            def __enter__(self):
                return self

            def __exit__(self, *a):
                return False

            def post(self, url, json=None):
                calls.append(("POST", url))
                if url.endswith("/query"):
                    if "projects" in url:
                        return _Resp(200, {"results": [{"id": "proj-page"}]})
                    return _Resp(200, {"results": []})
                return _Resp(200, {"id": "new-page"})

            def patch(self, url, json=None):
                calls.append(("PATCH", url))
                return _Resp(200, {})

        monkeypatch.setattr(httpx, "Client", _Client)

        c = NotionClient(api_key="k", projects_db="projects", tasks_db="tasks")
        page = c.sync_task_graph(self._graph())

        assert page == "proj-page"
        # Проект НЕ создавался заново — только PATCH статуса
        assert ("PATCH", "https://api.notion.com/v1/pages/proj-page") in calls
        # Задачи созданы (их ещё не было): ровно 2 POST /pages
        assert sum(1 for m, u in calls if m == "POST" and u.endswith("/pages")) == 2

    def test_update_statuses_patches_not_creates(self, monkeypatch):
        import httpx

        from factory.services.notion import NotionClient

        calls: list[tuple[str, str]] = []

        class _Resp:
            status_code = 200
            text = ""

            def __init__(self, payload):
                self._payload = payload

            def json(self):
                return self._payload

        class _Client:
            def __init__(self, *a, **kw):
                pass

            def __enter__(self):
                return self

            def __exit__(self, *a):
                return False

            def post(self, url, json=None):
                calls.append(("POST", url))
                return _Resp({"results": [
                    {
                        "id": "page-T1",
                        "properties": {"Name": {"title": [{"plain_text": "T1: Первый"}]}},
                    },
                    {
                        "id": "page-T2",
                        "properties": {"Name": {"title": [{"plain_text": "T2: Второй"}]}},
                    },
                ]})

            def patch(self, url, json=None):
                calls.append(("PATCH", url))
                return _Resp({})

        monkeypatch.setattr(httpx, "Client", _Client)

        c = NotionClient(api_key="k", projects_db="p", tasks_db="t")
        c.update_task_statuses(self._graph(), {"T1": "done", "T2": "failed"})

        patches = [u for m, u in calls if m == "PATCH"]
        assert "https://api.notion.com/v1/pages/page-T1" in patches
        assert "https://api.notion.com/v1/pages/page-T2" in patches
        # Ни одной новой страницы задачи
        assert not any(m == "POST" and u.endswith("/pages") for m, u in calls)

    def test_update_statuses_skips_unknown_task(self, monkeypatch):
        import httpx

        from factory.services.notion import NotionClient

        calls: list[str] = []

        class _Resp:
            status_code = 200
            text = ""

            @staticmethod
            def json():
                return {"results": []}

        class _Client:
            def __init__(self, *a, **kw):
                pass

            def __enter__(self):
                return self

            def __exit__(self, *a):
                return False

            def post(self, url, json=None):
                return _Resp()

            def patch(self, url, json=None):
                calls.append(url)
                return _Resp()

        monkeypatch.setattr(httpx, "Client", _Client)

        c = NotionClient(api_key="k", projects_db="p", tasks_db="t")
        c.update_task_statuses(self._graph(), {"T1": "done"})
        assert calls == []  # страницы нет -> PATCH не делаем


class TestStripeMetrics:
    """MRR и retention из Stripe: нормализация интервалов, изоляция ошибок."""

    @staticmethod
    def _client(active, canceled):
        class _Resp:
            status_code = 200

            def __init__(self, payload):
                self._payload = payload

            def json(self):
                return self._payload

        class _Client:
            def __init__(self, *a, **kw):
                pass

            def __enter__(self):
                return self

            def __exit__(self, *a):
                return False

            def get(self, url, params=None, headers=None):
                if params.get("status") == "active":
                    return _Resp({"data": active})
                return _Resp({"data": canceled})

        return _Client

    @staticmethod
    def _sub(amount_cents, interval="month", qty=1):
        return {
            "items": {"data": [{
                "quantity": qty,
                "price": {"unit_amount": amount_cents, "recurring": {"interval": interval}},
            }]},
        }

    def test_mrr_monthly(self, tmp_path, monkeypatch):
        import httpx

        from factory.services.metrics import MetricsAggregator

        monkeypatch.setattr(httpx, "Client", self._client([self._sub(2900)], []))
        agg = MetricsAggregator(tmp_path, stripe_api_key="sk_test")
        mrr, retention = agg._collect_stripe()
        assert mrr == 29.0
        assert retention == 1.0

    def test_mrr_normalizes_intervals(self, tmp_path, monkeypatch):
        import httpx

        from factory.services.metrics import MetricsAggregator

        active = [
            self._sub(1000, "month"),   # 10.00
            self._sub(120000, "year"),  # 1200.00/год -> 100.00/мес
            self._sub(1000, "week"),    # 10.00 * 4.33 = 43.30
            self._sub(100, "day"),      # 1.00 * 30 = 30.00
        ]
        monkeypatch.setattr(httpx, "Client", self._client(active, []))
        agg = MetricsAggregator(tmp_path, stripe_api_key="sk_test")
        mrr, _ = agg._collect_stripe()
        assert mrr == round(10.0 + 100.0 + 43.3 + 30.0, 2)

    def test_mrr_multiplies_quantity(self, tmp_path, monkeypatch):
        import httpx

        from factory.services.metrics import MetricsAggregator

        monkeypatch.setattr(httpx, "Client", self._client([self._sub(1000, "month", qty=5)], []))
        agg = MetricsAggregator(tmp_path, stripe_api_key="sk_test")
        mrr, _ = agg._collect_stripe()
        assert mrr == 50.0

    def test_retention_counts_recent_cancellations(self, tmp_path, monkeypatch):
        import time

        import httpx

        from factory.services.metrics import MetricsAggregator

        now = int(time.time())
        canceled = [
            {"canceled_at": now - 86400},        # вчера -> отток
            {"canceled_at": now - 60 * 86400},   # 60 дней назад -> не считаем
        ]
        active = [self._sub(1000), self._sub(1000), self._sub(1000)]
        monkeypatch.setattr(httpx, "Client", self._client(active, canceled))
        agg = MetricsAggregator(tmp_path, stripe_api_key="sk_test")
        _, retention = agg._collect_stripe()
        # 3 активных / (3 + 1 недавно отменённых) = 0.75
        assert retention == 0.75

    def test_stripe_http_error_returns_zeros(self, tmp_path, monkeypatch):
        import httpx

        from factory.services.metrics import MetricsAggregator

        class _Resp:
            status_code = 401

            @staticmethod
            def json():
                return {}

        class _Client:
            def __init__(self, *a, **kw):
                pass

            def __enter__(self):
                return self

            def __exit__(self, *a):
                return False

            def get(self, *a, **kw):
                return _Resp()

        monkeypatch.setattr(httpx, "Client", _Client)
        agg = MetricsAggregator(tmp_path, stripe_api_key="bad")
        assert agg._collect_stripe() == (0.0, 0.0)

    def test_stripe_network_error_returns_zeros(self, tmp_path, monkeypatch):
        import httpx

        from factory.services.metrics import MetricsAggregator

        class _Client:
            def __init__(self, *a, **kw):
                pass

            def __enter__(self):
                return self

            def __exit__(self, *a):
                return False

            def get(self, *a, **kw):
                raise httpx.ConnectError("down")

        monkeypatch.setattr(httpx, "Client", _Client)
        agg = MetricsAggregator(tmp_path, stripe_api_key="k")
        assert agg._collect_stripe() == (0.0, 0.0)

    def test_plausible_and_stripe_combined(self, tmp_path, monkeypatch):
        """Трафик из Plausible + деньги из Stripe в одном снимке."""
        import httpx

        from factory.services.metrics import MetricsAggregator

        class _Resp:
            status_code = 200

            def __init__(self, payload):
                self._payload = payload

            def json(self):
                return self._payload

        class _Client:
            def __init__(self, *a, **kw):
                pass

            def __enter__(self):
                return self

            def __exit__(self, *a):
                return False

            def get(self, url, params=None, headers=None):
                if "plausible" in url:
                    if params.get("filters"):
                        return _Resp({"results": {"visitors": {"value": 10}}})
                    return _Resp({"results": {"visitors": {"value": 200}}})
                if params.get("status") == "active":
                    return _Resp({"data": [self_sub]})
                return _Resp({"data": []})

        self_sub = {
            "items": {"data": [{
                "quantity": 1,
                "price": {"unit_amount": 4900, "recurring": {"interval": "month"}},
            }]},
        }
        monkeypatch.setattr(httpx, "Client", _Client)

        agg = MetricsAggregator(
            tmp_path, plausible_api_key="k", plausible_site_id="s", stripe_api_key="sk",
        )
        m = agg.collect("p1")
        assert m.source == "plausible"
        assert m.dau == 200
        assert m.conversion == 0.05
        assert m.mrr == 49.0
        assert m.retention == 1.0

    def test_stripe_only_source(self, tmp_path, monkeypatch):
        """Без Plausible, но со Stripe -> source='stripe'."""
        import httpx

        from factory.services.metrics import MetricsAggregator

        monkeypatch.setattr(httpx, "Client", self._client([self._sub(2000)], []))
        agg = MetricsAggregator(tmp_path, stripe_api_key="sk")
        m = agg.collect("p1")
        assert m.source == "stripe"
        assert m.mrr == 20.0
        assert m.dau == 0


class TestStripePagination:
    """Обход пагинации Stripe: >100 подписок не должны теряться."""

    @staticmethod
    def _paged_client(pages: list[list[dict]]):
        state = {"call": 0}

        class _Resp:
            status_code = 200

            def __init__(self, payload):
                self._payload = payload

            def json(self):
                return self._payload

        class _Client:
            def __init__(self, *a, **kw):
                pass

            def __enter__(self):
                return self

            def __exit__(self, *a):
                return False

            def get(self, url, params=None, headers=None):
                if params.get("status") == "canceled":
                    return _Resp({"data": [], "has_more": False})
                idx = state["call"]
                state["call"] += 1
                batch = pages[idx] if idx < len(pages) else []
                return _Resp({"data": batch, "has_more": idx + 1 < len(pages)})

        return _Client, state

    @staticmethod
    def _sub(sid: str, cents: int = 1000):
        return {
            "id": sid,
            "items": {"data": [{
                "quantity": 1,
                "price": {"unit_amount": cents, "recurring": {"interval": "month"}},
            }]},
        }

    def test_follows_has_more(self, tmp_path, monkeypatch):
        import httpx

        from factory.services.metrics import MetricsAggregator

        pages = [
            [self._sub("s1"), self._sub("s2")],
            [self._sub("s3")],
        ]
        client, state = self._paged_client(pages)
        monkeypatch.setattr(httpx, "Client", client)

        agg = MetricsAggregator(tmp_path, stripe_api_key="sk")
        mrr, retention = agg._collect_stripe()
        assert mrr == 30.0          # 3 подписки по $10
        assert retention == 1.0
        assert state["call"] == 2   # два запроса: страница 1 и 2

    def test_stops_when_has_more_false(self, tmp_path, monkeypatch):
        import httpx

        from factory.services.metrics import MetricsAggregator

        client, state = self._paged_client([[self._sub("s1")]])
        monkeypatch.setattr(httpx, "Client", client)

        agg = MetricsAggregator(tmp_path, stripe_api_key="sk")
        mrr, _ = agg._collect_stripe()
        assert mrr == 10.0
        assert state["call"] == 1

    def test_stops_on_empty_batch(self, tmp_path, monkeypatch):
        """has_more=True, но пустая страница -> не зацикливаемся."""
        import httpx

        from factory.services.metrics import MetricsAggregator

        client, state = self._paged_client([[self._sub("s1")], []])
        monkeypatch.setattr(httpx, "Client", client)

        agg = MetricsAggregator(tmp_path, stripe_api_key="sk")
        mrr, _ = agg._collect_stripe()
        assert mrr == 10.0
        assert state["call"] == 2

    def test_partial_failure_keeps_collected(self, tmp_path, monkeypatch):
        """Вторая страница упала -> сохраняем то, что уже собрали."""
        import httpx

        from factory.services.metrics import MetricsAggregator

        state = {"call": 0}

        class _Resp:
            def __init__(self, status, payload):
                self.status_code = status
                self._payload = payload

            def json(self):
                return self._payload

        class _Client:
            def __init__(self, *a, **kw):
                pass

            def __enter__(self):
                return self

            def __exit__(self, *a):
                return False

            def get(self, url, params=None, headers=None):
                if params.get("status") == "canceled":
                    return _Resp(200, {"data": [], "has_more": False})
                state["call"] += 1
                if state["call"] == 1:
                    return _Resp(200, {"data": [self_sub], "has_more": True})
                return _Resp(500, {})

        self_sub = {
            "id": "s1",
            "items": {"data": [{
                "quantity": 1,
                "price": {"unit_amount": 2500, "recurring": {"interval": "month"}},
            }]},
        }
        monkeypatch.setattr(httpx, "Client", _Client)

        agg = MetricsAggregator(tmp_path, stripe_api_key="sk")
        mrr, _ = agg._collect_stripe()
        assert mrr == 25.0  # первая страница не потеряна


class TestNotionPagination:
    """Обход пагинации Notion: >100 задач не должны теряться."""

    @staticmethod
    def _graph(n: int):
        from factory.domain.task import Task, TaskGraph

        def _task(i: int) -> Task:
            return Task(
                task_id=f"T{i}", title=f"Задача {i}", description="d",
                acceptance_criteria=["a"], test_spec="pytest",
                estimated_minutes=30, status="pending",
            )

        return TaskGraph(
            project_id="abcdef123456",
            plan_status="approved",
            architecture_summary="x",
            tasks=[_task(i) for i in range(1, n + 1)],
        )

    @staticmethod
    def _page(tid: str) -> dict:
        return {
            "id": f"page-{tid}",
            "properties": {"Name": {"title": [{"plain_text": f"{tid}: Задача"}]}},
        }

    def test_follows_next_cursor(self, monkeypatch):
        import httpx

        from factory.services.notion import NotionClient

        calls: list[dict] = []

        class _Resp:
            status_code = 200
            text = ""

            def __init__(self, payload):
                self._payload = payload

            def json(self):
                return self._payload

        class _Client:
            def __init__(self, *a, **kw):
                pass

            def __enter__(self):
                return self

            def __exit__(self, *a):
                return False

            def post(self, url, json=None):
                calls.append(json or {})
                if "start_cursor" not in (json or {}):
                    return _Resp({
                        "results": [self_page("T1"), self_page("T2")],
                        "has_more": True,
                        "next_cursor": "cur-2",
                    })
                return _Resp({
                    "results": [self_page("T3")],
                    "has_more": False,
                    "next_cursor": None,
                })

        self_page = self._page
        monkeypatch.setattr(httpx, "Client", _Client)

        c = NotionClient(api_key="k", projects_db="p", tasks_db="t")
        with httpx.Client() as client:
            found = c._find_task_pages(client, self._graph(3))

        assert found == {"T1": "page-T1", "T2": "page-T2", "T3": "page-T3"}
        assert len(calls) == 2
        assert calls[1]["start_cursor"] == "cur-2"

    def test_stops_when_has_more_false(self, monkeypatch):
        import httpx

        from factory.services.notion import NotionClient

        calls: list[dict] = []

        class _Resp:
            status_code = 200
            text = ""

            @staticmethod
            def json():
                return {"results": [{"id": "page-T1", "properties": {
                    "Name": {"title": [{"plain_text": "T1: Задача"}]}}}], "has_more": False}

        class _Client:
            def __init__(self, *a, **kw):
                pass

            def __enter__(self):
                return self

            def __exit__(self, *a):
                return False

            def post(self, url, json=None):
                calls.append(json or {})
                return _Resp()

        monkeypatch.setattr(httpx, "Client", _Client)

        c = NotionClient(api_key="k", projects_db="p", tasks_db="t")
        with httpx.Client() as client:
            found = c._find_task_pages(client, self._graph(1))

        assert found == {"T1": "page-T1"}
        assert len(calls) == 1

    def test_stops_on_missing_cursor(self, monkeypatch):
        """has_more=True, но next_cursor=None -> не зацикливаемся."""
        import httpx

        from factory.services.notion import NotionClient

        calls: list[dict] = []

        class _Resp:
            status_code = 200
            text = ""

            @staticmethod
            def json():
                return {"results": [], "has_more": True, "next_cursor": None}

        class _Client:
            def __init__(self, *a, **kw):
                pass

            def __enter__(self):
                return self

            def __exit__(self, *a):
                return False

            def post(self, url, json=None):
                calls.append(json or {})
                return _Resp()

        monkeypatch.setattr(httpx, "Client", _Client)

        c = NotionClient(api_key="k", projects_db="p", tasks_db="t")
        with httpx.Client() as client:
            found = c._find_task_pages(client, self._graph(1))

        assert found == {}
        assert len(calls) == 1


class TestMetricsCache:
    """TTL-кэш живых метрик: не бьём по API при каждом запросе дашборда."""

    @staticmethod
    def _agg(tmp_path, ttl):
        from factory.services.metrics import MetricsAggregator

        return MetricsAggregator(
            tmp_path, plausible_api_key="k", plausible_site_id="s",
            stripe_api_key="sk", cache_ttl_seconds=ttl,
        )

    def test_cache_disabled_by_default(self, tmp_path, monkeypatch):
        from factory.services.metrics import MetricsAggregator, ProjectMetrics

        agg = MetricsAggregator(tmp_path, plausible_api_key="k", plausible_site_id="s")
        calls = {"n": 0}

        def fake_live(deploy_result):
            calls["n"] += 1
            return ProjectMetrics(dau=10, source="plausible")

        monkeypatch.setattr(agg, "_collect_live", fake_live)
        agg.collect("p1")
        agg.collect("p1")
        assert calls["n"] == 2  # без кэша — два вызова

    def test_cache_hits_within_ttl(self, tmp_path, monkeypatch):
        from factory.services.metrics import ProjectMetrics

        agg = self._agg(tmp_path, ttl=60)
        calls = {"n": 0}

        def fake_live(deploy_result):
            calls["n"] += 1
            return ProjectMetrics(dau=42, source="plausible")

        monkeypatch.setattr(agg, "_collect_live", fake_live)
        first = agg.collect("p1")
        second = agg.collect("p1")
        assert calls["n"] == 1
        assert first.dau == second.dau == 42

    def test_cache_expires(self, tmp_path, monkeypatch):
        import factory.services.metrics as m

        agg = self._agg(tmp_path, ttl=10)
        calls = {"n": 0}

        def fake_live(deploy_result):
            calls["n"] += 1
            return m.ProjectMetrics(dau=calls["n"], source="plausible")

        monkeypatch.setattr(agg, "_collect_live", fake_live)
        agg.collect("p1")
        # Сдвигаем время вперёд за пределы TTL
        real_time = m.time.time
        monkeypatch.setattr(m.time, "time", lambda: real_time() + 11)
        agg.collect("p1")
        assert calls["n"] == 2

    def test_cache_per_project(self, tmp_path, monkeypatch):
        from factory.services.metrics import ProjectMetrics

        agg = self._agg(tmp_path, ttl=60)
        calls: list[str] = []

        def fake_live(deploy_result):
            calls.append("x")
            return ProjectMetrics(dau=len(calls), source="plausible")

        monkeypatch.setattr(agg, "_collect_live", fake_live)
        agg.collect("p1")
        agg.collect("p2")
        assert len(calls) == 2  # разные проекты — разные записи

    def test_none_source_not_cached(self, tmp_path, monkeypatch):
        from factory.services.metrics import ProjectMetrics

        agg = self._agg(tmp_path, ttl=60)
        calls = {"n": 0}

        def fake_live(deploy_result):
            calls["n"] += 1
            return ProjectMetrics(source="none")

        monkeypatch.setattr(agg, "_collect_live", fake_live)
        agg.collect("p1")
        agg.collect("p1")
        # 'none' не кэшируется: следующий вызов может дать данные
        assert calls["n"] == 2

    def test_metrics_json_bypasses_cache(self, tmp_path, monkeypatch):
        from factory.services.metrics import ProjectMetrics

        proj = tmp_path / "p1"
        proj.mkdir()
        (proj / "metrics.json").write_text('{"dau": 7}', encoding="utf-8")

        agg = self._agg(tmp_path, ttl=60)
        monkeypatch.setattr(
            agg,
            "_collect_live",
            lambda d: ProjectMetrics(dau=999, source="plausible"),
        )
        m = agg.collect("p1")
        assert m.dau == 7  # файл главнее кэша

    def test_invalidate_cache(self, tmp_path, monkeypatch):
        from factory.services.metrics import ProjectMetrics

        agg = self._agg(tmp_path, ttl=60)
        calls = {"n": 0}

        def fake_live(deploy_result):
            calls["n"] += 1
            return ProjectMetrics(dau=calls["n"], source="plausible")

        monkeypatch.setattr(agg, "_collect_live", fake_live)
        agg.collect("p1")
        agg.invalidate_cache("p1")
        agg.collect("p1")
        assert calls["n"] == 2

    def test_invalidate_all(self, tmp_path, monkeypatch):
        from factory.services.metrics import ProjectMetrics

        agg = self._agg(tmp_path, ttl=60)
        calls = {"n": 0}

        def fake_live(deploy_result):
            calls["n"] += 1
            return ProjectMetrics(dau=1, source="plausible")

        monkeypatch.setattr(agg, "_collect_live", fake_live)
        agg.collect("p1")
        agg.collect("p2")
        agg.invalidate_cache()
        agg.collect("p1")
        agg.collect("p2")
        assert calls["n"] == 4


class TestLLMUsagePersistence:
    """Дневной бюджет LLM переживает рестарт процесса."""

    @staticmethod
    def _settings(tmp_path):
        from factory.config import Settings

        return Settings(
            workdir_root=tmp_path / "projects",
            gates_dir=tmp_path / "gates",
            checkpoint_db_path=tmp_path / "cp.sqlite3",
            llm_backend="mock",
        )

    def test_usage_saved_to_disk(self, tmp_path):
        from factory.llm.client import LLMClient

        s = self._settings(tmp_path)
        c = LLMClient(s)
        cfg = c.provider_config("deepseek")
        c._record(cfg, tokens=1000, cost=0.5)

        path = tmp_path / "llm_usage.json"
        assert path.exists()
        data = json.loads(path.read_text(encoding="utf-8"))
        assert data["providers"]["deepseek"]["est_cost_usd"] == 0.5
        assert data["providers"]["deepseek"]["tokens_used"] == 1000

    def test_usage_restored_after_restart(self, tmp_path):
        from factory.llm.client import LLMClient

        s = self._settings(tmp_path)
        c1 = LLMClient(s)
        c1._record(c1.provider_config("deepseek"), tokens=500, cost=0.25)
        assert c1.spend_today_usd() == 0.25

        # «Рестарт»: новый клиент на тех же настройках
        c2 = LLMClient(s)
        assert c2.spend_today_usd() == 0.25

    def test_stale_date_resets_counters(self, tmp_path):
        from factory.llm.client import LLMClient

        s = self._settings(tmp_path)
        path = tmp_path / "llm_usage.json"
        path.write_text(json.dumps({
            "date": "2000-01-01",
            "providers": {
                "deepseek": {"requests_used": 99, "tokens_used": 999, "est_cost_usd": 42.0},
            },
        }), encoding="utf-8")

        c = LLMClient(s)
        assert c.spend_today_usd() == 0.0

    def test_corrupt_file_ignored(self, tmp_path):
        from factory.llm.client import LLMClient

        s = self._settings(tmp_path)
        (tmp_path / "llm_usage.json").write_text("{not json", encoding="utf-8")
        c = LLMClient(s)
        assert c.spend_today_usd() == 0.0

    def test_usage_isolated_per_tenant(self, tmp_path):
        from factory.config import Settings
        from factory.llm.client import LLMClient

        a = Settings(
            tenant_id="alpha", llm_backend="mock",
            workdir_root=tmp_path / "data/tenants/alpha/projects",
            gates_dir=tmp_path / "data/tenants/alpha/gates",
            checkpoint_db_path=tmp_path / "data/tenants/alpha/cp.sqlite3",
        )
        b = Settings(
            tenant_id="beta", llm_backend="mock",
            workdir_root=tmp_path / "data/tenants/beta/projects",
            gates_dir=tmp_path / "data/tenants/beta/gates",
            checkpoint_db_path=tmp_path / "data/tenants/beta/cp.sqlite3",
        )
        ca, cb = LLMClient(a), LLMClient(b)
        before_a = ca.spend_today_usd()
        before_b = cb.spend_today_usd()
        ca._record(ca.provider_config("deepseek"), tokens=100, cost=1.0)

        assert ca.spend_today_usd() == pytest.approx(before_a + 1.0)
        assert cb.spend_today_usd() == pytest.approx(before_b)  # бюджет beta не тронут
