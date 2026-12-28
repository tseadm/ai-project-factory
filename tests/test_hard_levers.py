"""Регрессия на жёсткие рычаги, добавленные после живого прогона real-8.

Прогону real-8 было 0.0/100 (D) при 42% задач, и три причины были системными:

  * Planning Council принял «условный консенсус», хотя план не покрывал НИ ОДНОЙ
    из 6 функций идеи (архитектор расписал каркас самой фабрики);
  * weak-модель ломала строковые литералы Python, и общий ретрай переписывал
    весь набор файлов, ломая его снова;
  * «custom»-провайдер висел ~10 минут на каждый вызов (клиентский таймаут 300 с
    × 2 попытки), а fallback-URL деплоя `https://<project_id>.vercel.app`
    указывал на чужой припаркованный деплой (503 DEPLOYMENT_PAUSED).

Здесь каждый рычаг закреплён тестом.
"""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

import pytest

from factory.agents.executor import FileContent, FilesPatch, TaskExecutor
from factory.agents.planner import PlanningCouncil
from factory.config import Settings
from factory.domain.idea import Idea, RevenueEstimate
from factory.domain.llm import ProviderConfig
from factory.domain.task import Task, TaskGraph
from factory.llm import LLMClient, LLMError
from factory.services.code_validation import validate_many
from factory.services.plan_contracts import contract_feedback

# --------------------------------------------------------------- планировщик


def _idea(features: list[str]) -> Idea:
    return Idea(
        title="VoiceOps",
        description="Голосовые заметки превращаются в план задач",
        target_market="Малый бизнес",
        revenue_estimate_monthly_usd=RevenueEstimate(low=100, mid=500, high=2000),
        effort_estimate_days=10,
        competition_score=0.3,
        confidence=0.7,
        core_features=features,
    )


def _task(
    task_id: str,
    title: str,
    description: str,
    criteria: list[str],
    spec: str = "test -f app.py",
    depends_on: list[str] | None = None,
) -> Task:
    return Task(
        task_id=task_id,
        title=title,
        description=description,
        depends_on=depends_on or [],
        acceptance_criteria=criteria,
        test_spec=spec,
        estimated_minutes=30,
    )


def _framework_plan() -> TaskGraph:
    """План-каркас фабрики: ровно то, что совет выдал в real-8."""
    return TaskGraph(
        architecture_summary="Оркестратор задач фабрики",
        tech_stack=["python"],
        tasks=[
            _task("T1", "Модель TaskGraph", "Pydantic-модель графа задач", ["класс TaskGraph"]),
            _task("T2", "Scheduler", "Планировщик запуска задач", ["класс Scheduler"]),
            _task("T3", "Executor", "Исполнитель задач", ["класс Executor"]),
            _task("T4", "TestRunner", "Раннер тестов", ["класс TestRunner"]),
        ],
    )


def _product_plan() -> TaskGraph:
    """План про сам продукт: закрывает функции идеи, контракты не нарушены."""
    return TaskGraph(
        architecture_summary="FastAPI + SQLite",
        tech_stack=["python"],
        tasks=[
            _task(
                "T1",
                "Приём голосовых заметок",
                "POST /notes принимает голосовые заметки и сохраняет их в app/notes.py",
                ["POST /notes -> 201"],
                spec="test -f app/notes.py",
            ),
            _task(
                "T2",
                "Напоминания по расписанию",
                "Шлёт напоминание по расписанию для каждой заметки (app/reminders.py)",
                ["напоминание уходит по расписанию"],
                spec="test -f app/reminders.py",
            ),
        ],
    )


class _CouncilLLM:
    """Двойник совета: архитектор отдаёт заданный план, критик — заданный текст."""

    settings = None  # не mock-режим: критик вызывает chat()

    def __init__(self, draft: TaskGraph, critic_text: str = "OK"):
        self.draft = draft
        self.critic_text = critic_text
        self.prompts: list[str] = []

    def complete_json(self, prompt, schema=None, provider=None, temperature=None):
        self.prompts.append(prompt)
        return self.draft.model_copy(deep=True)

    def chat(self, messages, provider=None, temperature=None):
        return SimpleNamespace(content=self.critic_text)


def test_plan_with_uncovered_features_is_escalated_not_accepted():
    """«Условный консенсус» запрещён, если функции идеи не покрыты планом."""
    idea = _idea(["Голосовые заметки", "Напоминания по расписанию"])
    council = PlanningCouncil(llm=_CouncilLLM(_framework_plan()), max_rounds=1)

    graph, note = council.plan(idea)

    assert graph is None, "план-каркас фабрики не должен уходить в исполнение"
    assert "ПЕРЕПИСАТЬ" in note
    assert "Напоминания по расписанию" in note
    assert "не про каркас фабрики" in note


def test_plan_with_missing_dependency_is_repaired_not_escalated():
    """T2 проверяет файл, который создаёт T1, но от T1 не зависит.

    Раньше такой план уходил в эскалацию: LLM-архитектор три раунда не мог
    дописать одно ребро (real-10: совет остановил поток с 3 незакрытыми
    зависимостями и годным покрытием продукта). Порядок задач выводится из
    плана детерминированно (кто первый создал файл), поэтому ребро достраивается
    само, а эскалация остаётся для того, что починить нельзя (цикл).
    """
    plan = TaskGraph(
        architecture_summary="FastAPI + SQLite",
        tech_stack=["python"],
        tasks=[
            _task(
                "T1",
                "Приём голосовых заметок",
                "Создаёт tests/test_notes.py с проверкой голосовых заметок",
                ["POST /notes -> 201"],
                spec="test -f tests/test_notes.py",
            ),
            _task(
                "T2",
                "Напоминания по расписанию",
                "Гоняет tests/test_notes.py для напоминаний по расписанию",
                ["напоминание уходит по расписанию"],
                spec="test -f tests/test_notes.py",
            ),
        ],
    )
    council = PlanningCouncil(llm=_CouncilLLM(plan), max_rounds=1)

    graph, note = council.plan(_idea(["Голосовые заметки", "Напоминания по расписанию"]))

    assert graph is not None, f"чинибельный контракт не повод останавливать поток: {note}"
    by_id = graph.task_map()
    assert by_id["T2"].depends_on == ["T1"], "ребро T2 <- T1 достроено по файлу"
    assert contract_feedback(graph) == "", "после починки контракты чисты"
    assert graph.validate_dependencies() == []


def test_plan_with_clean_gates_still_accepts_conditional_consensus():
    """Если гейты чисты, а критик просто ворчит — план принимается."""
    idea = _idea(["Голосовые заметки", "Напоминания по расписанию"])
    llm = _CouncilLLM(_product_plan(), critic_text="Есть замечания по стилю названий задач")
    council = PlanningCouncil(llm=llm, max_rounds=1)

    graph, note = council.plan(idea)

    assert graph is not None
    assert "условный консенсус" in note


def test_architect_prompt_forbids_building_the_factory_framework():
    """Промпт архитектора прямо запрещает планировать каркас фабрики."""
    council = PlanningCouncil(llm=SimpleNamespace())  # type: ignore[arg-type]
    prompt = council._architect_prompt(_idea(["Голосовые заметки"]), None, "", None)
    assert "TaskGraph" in prompt and "Scheduler" in prompt
    assert "ЗАПРЕЩЁН каркас управления задачами" in prompt


# -------------------------------------------------------------------- граф


def test_route_after_planning_stops_graph_on_escalation():
    from factory.graph.builder import FactoryGraph

    router = object.__new__(FactoryGraph)  # маршрутизация не трогает поля графа
    assert router._route_after_planning({"plan_escalated": "нужен новый план"}) == "end"
    assert router._route_after_planning({}) == "execution"


# ---------------------------------------------------------------- исполнитель


class _RepairLLM:
    """LLM-двойник ремонта синтаксиса: возвращает заданный FilesPatch."""

    def __init__(self, patch: FilesPatch | None = None, *, fail: bool = False):
        self.patch = patch
        self.fail = fail
        self.prompts: list[str] = []

    def complete_json(self, prompt, schema=None, provider=None, temperature=None):
        self.prompts.append(prompt)
        if self.fail:
            raise LLMError("провайдер недоступен")
        return self.patch


def _executor_with(llm: object) -> TaskExecutor:
    return TaskExecutor(llm, None, None, None)  # type: ignore[arg-type]


def test_repair_syntax_rewrites_only_broken_file():
    broken = "def value():\n    return 'оборванная строка\n"
    healthy = "def test_ok():\n    assert True\n"
    files = {"app/main.py": broken, "tests/test_ok.py": healthy}
    bad = {"app/main.py": ["Python SyntaxError (line 2): unterminated string literal"]}
    assert validate_many(files), "исходный набор действительно битый"

    llm = _RepairLLM(
        FilesPatch(
            diagnosis="закрыл строковый литерал",
            files=[FileContent(path="app/main.py", content="def value():\n    return 'ok'\n")],
        ),
    )
    out = _executor_with(llm)._repair_syntax(files, bad, "deepseek")

    assert validate_many(out) == {}, "после ремонта набор валиден"
    assert out["tests/test_ok.py"] == healthy, "здоровые файлы не переписываются"
    prompt = llm.prompts[0]
    assert "app/main.py" in prompt
    assert "2 |     return 'оборванная строка" in prompt, "в промпт уходит окно строк"
    assert "tests/test_ok.py" not in prompt
    assert "тройных кавычках" in prompt


def test_repair_syntax_keeps_files_when_provider_fails():
    files = {"app/main.py": "def value(:\n    return 1\n"}
    bad = {"app/main.py": ["Python SyntaxError (line 1): invalid syntax"]}

    out = _executor_with(_RepairLLM(fail=True))._repair_syntax(files, bad, "deepseek")

    assert out is files, "сбой ремонта не должен менять набор файлов"


def test_repair_syntax_ignores_non_python_files():
    files = {"web/index.html": "<html><body>ok</body></html>"}
    bad = {"web/index.html": ["Python SyntaxError (line 1): на самом деле не python"]}
    llm = _RepairLLM(FilesPatch(diagnosis="нечего чинить", files=[]))

    out = _executor_with(llm)._repair_syntax(files, bad, "deepseek")

    assert out is files
    assert llm.prompts == [], "без .py-файлов модель не зовём — экономим вызов"


# --------------------------------------------------------------- таймаут LLM


class _TimeoutClient:
    """httpx-двойник: считает вызовы и запоминает переданный таймаут."""

    def __init__(self):
        self.calls: list[float] = []

    def post(self, url, json=None, headers=None, timeout=None):
        self.calls.append(timeout)
        raise __import__("httpx").ReadTimeout("провайдер молчит")


def _client(tmp_path: Path) -> LLMClient:
    settings = Settings(
        env="test",
        llm_backend="mock",
        gates_dir=str(tmp_path / "gates"),
        workdir_root=str(tmp_path / "projects"),
        checkpoint_db_path=str(tmp_path / "ckpt.sqlite3"),
    )
    settings.ensure_dirs()
    return LLMClient(settings)


def test_provider_timeout_raises_immediately_without_retry(tmp_path):
    """Висящий шлюз отваливается за один таймаут и отдаётся наверх для fallback."""
    client = _client(tmp_path)
    fake = _TimeoutClient()
    client._client = fake  # type: ignore[assignment]
    cfg = ProviderConfig(
        name="custom",
        base_url="https://gw.local/v1",
        api_key="k",
        model="qwen",
        request_timeout_seconds=60.0,
    )

    with pytest.raises(LLMError) as exc:
        client._real_chat(
            cfg, [{"role": "user", "content": "hi"}], temperature=0.1, json_mode=False,
        )

    assert fake.calls == [60.0], "ровно один запрос с жёстким таймаутом 60с"
    assert "таймаут" in str(exc.value)


def test_provider_timeout_has_safe_default():
    """Незаданный таймаут = 90 с и не может быть нулём (иначе «без таймаута»)."""
    cfg = ProviderConfig(
        name="custom", base_url="https://gw.local/v1", api_key="k", model="qwen",
    )
    assert cfg.request_timeout_seconds == 90.0
    with pytest.raises(Exception):
        ProviderConfig(
            name="custom", base_url="https://gw.local/v1", api_key="k", model="qwen",
            request_timeout_seconds=0.0,
        )


# --------------------------------------------------------------------- деплой


def test_vercel_deploy_prefers_project_alias(tmp_path, monkeypatch):
    """Прод-алиас проекта стабильнее случайного deployment-URL."""
    import httpx

    from factory.services.deployer import Deployer

    project = tmp_path / "projects" / "alias1"
    project.mkdir(parents=True)
    (project / "package.json").write_text('{"name": "alias1"}', encoding="utf-8")
    (project / "index.html").write_text("<html><body>ok</body></html>", encoding="utf-8")

    class _Resp:
        status_code = 200

        @staticmethod
        def json():
            return {
                "id": "dpl_1",
                "url": "alias1-abc123.vercel.app",
                "alias": ["alias1.vercel.app"],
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
            return _Resp()

        def get(self, url, follow_redirects=True):
            return _Resp()

    monkeypatch.setattr(httpx, "Client", _Client)

    res = Deployer(
        workdir_root=tmp_path / "projects",
        vercel_token="tok",
        deploy_dir=tmp_path / "deploy",
    ).deploy("alias1")

    assert res.ok and not res.dry_run
    assert res.url == "https://alias1.vercel.app"


def test_vercel_deploy_falls_back_to_deployment_url(tmp_path, monkeypatch):
    """Алиаса нет (первый деплой) — берём deployment-URL из ответа."""
    import httpx

    from factory.services.deployer import Deployer

    project = tmp_path / "projects" / "alias2"
    project.mkdir(parents=True)
    (project / "package.json").write_text('{"name": "alias2"}', encoding="utf-8")

    class _Resp:
        status_code = 200

        @staticmethod
        def json():
            return {"id": "dpl_2", "url": "alias2-xyz.vercel.app"}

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
    ).deploy("alias2")

    assert res.ok
    assert res.url == "https://alias2-xyz.vercel.app"


def test_vercel_deploy_retries_once_after_network_timeout(tmp_path, monkeypatch):
    """real-10 resume10: Vercel ответил «timed out» — один ретрай спасает деплой."""
    import httpx

    from factory.services.deployer import Deployer

    project = tmp_path / "projects" / "retry1"
    project.mkdir(parents=True)
    (project / "package.json").write_text('{"name": "retry1"}', encoding="utf-8")

    calls: list[int] = []

    class _Resp:
        status_code = 200

        @staticmethod
        def json():
            return {"id": "dpl_r", "url": "retry1-abc.vercel.app"}

    class _Client:
        def __init__(self, *a, **kw):
            pass

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        def post(self, url, headers=None, json=None):
            calls.append(1)
            if len(calls) == 1:
                raise httpx.ReadTimeout("timed out")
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
    ).deploy("retry1")

    assert res.ok and not res.dry_run
    assert res.url == "https://retry1-abc.vercel.app"
    assert len(calls) == 2


def test_vercel_deploy_gives_up_after_two_network_failures(tmp_path, monkeypatch):
    """Два сетевых сбоя подряд — честный ok=False, а не бесконечный ретрай."""
    import httpx

    from factory.services.deployer import Deployer

    project = tmp_path / "projects" / "retry2"
    project.mkdir(parents=True)
    (project / "package.json").write_text('{"name": "retry2"}', encoding="utf-8")

    calls: list[int] = []

    class _Client:
        def __init__(self, *a, **kw):
            pass

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        def post(self, url, headers=None, json=None):
            calls.append(1)
            raise httpx.ConnectError("Empty reply from server")

    monkeypatch.setattr(httpx, "Client", _Client)

    res = Deployer(
        workdir_root=tmp_path / "projects",
        vercel_token="tok",
        deploy_dir=tmp_path / "deploy",
    ).deploy("retry2")

    assert not res.ok
    assert len(calls) == 2
    assert "deploy error" in res.log
