"""Регрессионные тесты «честного done» — рычаги L1–L5 по итогам живого прогона real-9.

real-9 получил 14.7/100 из-за каскада из пяти дефектов:

  * L1 ложный done: QA-турнир принял патч, менявший только `state.json`, потому
    что `run_tests()` (pytest по всему репозиторию) был зелёным из-за чужого
    теста, а `test_spec` самой задачи никто не проверял;
  * L2 жёсткое ребро `qa -> verification`: задачи, зависевшие от «починенной» T3,
    навсегда оставались pending (T9, T10);
  * L3 мёртвый провайдер `custom` (HTTP 400 `Arrearage` + таймауты 90 с)
    продолжал получать попытки исполнителя;
  * L4 автофикс лепил задачи-пустышки с `test_spec = test -d .` вместо возврата
    исходной задачи в очередь;
  * L5 `Agent.log` падал на `%` в тексте (`[100%]`) и съедал реальную ошибку, а
    `python` в `test_spec` не находился в PATH (на macOS его просто нет).

Каждый блок — независимый тест: реализация ломается -> тест падает.
"""

from __future__ import annotations

import logging
from pathlib import Path
from types import SimpleNamespace

from factory.agents.base import Agent
from factory.agents.executor import TaskExecutor
from factory.agents.qa import QACouncil, QAFile
from factory.config import ProviderSettings, Settings
from factory.domain.llm import ProviderConfig
from factory.domain.state import ProjectState, TaskRunState
from factory.domain.task import Task, TaskGraph
from factory.domain.verification import Finding, VerificationReport
from factory.llm import LLMClient, LLMError
from factory.llm.client import _is_fatal_provider_error
from factory.services.autofix import (
    fix_tasks_from_report,
    revive_targets,
    spec_for_finding,
)
from factory.services.git_service import GitService
from factory.services.test_spec import harden_test_spec

# ------------------------------------------------------------------ хелперы


def _settings(tmp_path: Path, **kw: object) -> Settings:
    """Settings с двумя настроенными провайдерами (в тестах .env изолирован)."""
    return Settings(
        env="test",
        llm_backend="mock",
        gates_dir=str(tmp_path / "gates"),
        workdir_root=str(tmp_path / "projects"),
        checkpoint_db_path=str(tmp_path / "ckpt.sqlite3"),
        deepseek=ProviderSettings(
            base_url="https://llm.local/v1", model="deepseek-chat", api_key="test-key",
        ),
        custom=ProviderSettings(
            base_url="https://gateway.local/v1", model="qwen-max", api_key="test-key",
        ),
        **kw,  # type: ignore[arg-type]
    )


def _ctask(task_id: str, spec: str, depends: list[str] | None = None) -> Task:
    return Task(
        task_id=task_id,
        title=f"Задача {task_id}",
        description="делает часть продукта",
        depends_on=depends or [],
        acceptance_criteria=["критерий выполнен"],
        test_spec=spec,
        estimated_minutes=30,
    )


def _cgraph(*tasks: Task, contracts: list[str] | None = None) -> TaskGraph:
    return TaskGraph(
        architecture_summary="FastAPI + SQLite",
        tech_stack=["python"],
        contracts=contracts or [],
        tasks=list(tasks),
    )


def _finding(
    title: str,
    *,
    task_id: str = "",
    file: str = "",
    severity: str = "error",
) -> Finding:
    return Finding(
        area="functional", severity=severity, title=title, detail="подробности",
        task_id=task_id, file=file,
    )


def _report(*findings: Finding) -> VerificationReport:
    report = VerificationReport(project_id="p1")
    report.findings.extend(findings)
    return report.compute_verdict()


# ------------------------------------------------- L1: «done» только при зелёной спеке

SPEC_NOTIFIER = "grep -q 'def send_alert' app/notifier.py"


class _QAFakeLLM:
    """Двойник LLMClient: ровно один кандидат-патч в files-режиме."""

    def __init__(self, files: list[QAFile]):
        self._files = files
        self.calls: list[str] = []
        self.prompts: list[str] = []

    def complete_json(self, prompt: str, *, schema, provider=None, temperature=0.2, **kw):
        self.calls.append(provider or "")
        self.prompts.append(prompt)
        return schema(diagnosis="патч от совета", files=self._files)


def _qa_council(
    tmp_path: Path, files: list[QAFile], ci_rc: int = 0,
) -> tuple[QACouncil, ProjectState]:
    """QA-совет над настоящим git-репозиторием: CI подменён, test_spec — реальный."""
    root = tmp_path / "proj"
    (root / "app").mkdir(parents=True, exist_ok=True)
    (root / "app" / "main.py").write_text("VALUE = 1\n", encoding="utf-8")
    GitService(root).init()

    council = QACouncil(
        _QAFakeLLM(files),  # type: ignore[arg-type]
        str(root),
        council_providers=["fake"],
        tournament=True,
        candidates=1,
        write_mode="files",
    )

    def _run_tests(command: str = "") -> tuple[int, str]:
        # CI «зелёный»: в проекте есть чужой проходящий тест (инцидент real-9).
        return ci_rc, "tests/test_db.py . 1 passed"

    council.run_tests = _run_tests  # type: ignore[method-assign]
    state = ProjectState.from_tasks("p1", {"T3": TaskRunState(status="failed")})
    return council, state


def test_qa_rejects_patch_that_only_touches_state_json(tmp_path):
    """Патч, меняющий только state.json/README, не делает задачу выполненной."""
    council, state = _qa_council(tmp_path, [QAFile(path="state.json", content="{}")])

    out = council.diagnose_and_fix(
        "T3", state, last_diff="", failed_log="ModuleNotFoundError: app.notifier",
        task_spec=SPEC_NOTIFIER,
    )

    assert out.passed is False
    assert out.attempts == 1, "кандидат рассмотрен и отклонён"
    assert out.candidates[0]["fitness"] == -1
    assert "не меняет код" in out.candidates[0]["validation"]
    assert out.escalated_to_owner is True
    assert not (Path(council.workdir) / "state.json").exists(), "пустышка не записана"


def test_qa_green_ci_but_red_spec_is_not_done(tmp_path):
    """CI зелёный за счёт чужого теста, а артефакта задачи нет -> задача не сделана."""
    council, state = _qa_council(
        tmp_path,
        [QAFile(path="app/notifier.py", content="def other():\n    return 1\n")],
    )

    out = council.diagnose_and_fix(
        "T3", state, last_diff="", failed_log="падение", task_spec=SPEC_NOTIFIER,
    )

    assert out.passed is False, "зелёный CI без test_spec задачи — не успех"
    assert out.candidates[0]["fitness"] == 0
    assert out.candidates[0]["spec_ok"] is False
    assert "test_spec задачи не проходит" in out.candidates[0]["log_tail"]
    assert out.escalated_to_owner is True


def test_qa_accepts_patch_when_spec_passes(tmp_path):
    """Патч, который действительно реализует задачу, принимается и коммитится."""
    council, state = _qa_council(
        tmp_path,
        [QAFile(path="app/notifier.py", content="def send_alert():\n    return True\n")],
    )

    out = council.diagnose_and_fix(
        "T3", state, last_diff="", failed_log="падение", task_spec=SPEC_NOTIFIER,
    )

    assert out.passed is True
    assert out.attempts == 1
    assert out.winner == "fake"
    assert out.candidates[0]["spec_ok"] is True
    assert not out.escalated_to_owner


def _notifier_task() -> Task:
    """Задача с описанием и критериями приёмки (то, чего не хватало в промпте QA)."""
    return Task(
        task_id="T3",
        title="Отправка алертов в Telegram",
        description="Уведомлять админа о падении сервиса через Telegram-бота",
        acceptance_criteria=[
            "def send_alert в app/notifier.py",
            "сообщение уходит в Telegram-чат админа",
        ],
        test_spec=SPEC_NOTIFIER,
        estimated_minutes=30,
    )


def test_qa_prompt_includes_task_requirements(tmp_path):
    """Совет видит, ЧТО требуется от задачи: описание, критерии и test_spec (L6)."""
    council, state = _qa_council(
        tmp_path,
        [QAFile(path="app/notifier.py", content="def send_alert():\n    return True\n")],
    )

    council.diagnose_and_fix(
        "T3", state, last_diff="", failed_log="ModuleNotFoundError: app.notifier",
        task_spec=SPEC_NOTIFIER, task=_notifier_task(),
    )

    prompt = council.llm.prompts[0]  # type: ignore[attr-defined]
    assert "ЧТО ТРЕБУЕТСЯ ОТ ЗАДАЧИ" in prompt
    assert "Уведомлять админа о падении сервиса" in prompt, "описание задачи в промпте"
    assert "def send_alert в app/notifier.py" in prompt, "критерий приёмки в промпте"
    assert "сообщение уходит в Telegram-чат админа" in prompt
    assert SPEC_NOTIFIER in prompt, "машинная проверка в промпте"
    assert "не закрывает" in prompt, "явный запрет «починить» одним state.json"


def test_qa_takes_task_spec_from_task_when_not_passed(tmp_path):
    """Спека берётся из задачи, если её не передали строкой (иначе проверка молча пропадает)."""
    council, state = _qa_council(
        tmp_path,
        [QAFile(path="app/notifier.py", content="def other():\n    return 1\n")],
    )

    out = council.diagnose_and_fix(
        "T3", state, last_diff="", failed_log="падение", task=_notifier_task(),
    )

    assert out.passed is False, "артефакта задачи нет — не done"
    assert out.candidates[0]["spec_ok"] is False


def test_qa_prompt_without_task_keeps_spec_line(tmp_path):
    """Без объекта задачи промпт не ломается и всё равно содержит test_spec."""
    council, state = _qa_council(tmp_path, [QAFile(path="app/notifier.py", content="x = 1\n")])

    council.diagnose_and_fix("T3", state, last_diff="", failed_log="лог", task_spec=SPEC_NOTIFIER)

    prompt = council.llm.prompts[0]  # type: ignore[attr-defined]
    assert SPEC_NOTIFIER in prompt
    assert "Критерии приёмки" not in prompt


def test_spec_passes_ignores_prose_and_empty_spec(tmp_path):
    """Проза/пустая спека — не повод валить задачу; команда — повод."""
    root = tmp_path / "w"
    root.mkdir()
    council = QACouncil(_QAFakeLLM([]), str(root))  # type: ignore[arg-type]

    assert council.spec_passes("") == (True, "")
    assert council.spec_passes("n/a")[0] is True
    assert council.spec_passes("Проверить, что файл app.py содержит VALUE")[0] is True

    ok, _log = council.spec_passes("test -f app/none.py")
    assert ok is False, "команда с ненулевым кодом возврата — спека не проходит"


# --------------------------------------------- L2: условное ребро qa -> execution


def _router():
    from factory.graph.builder import FactoryGraph

    return FactoryGraph.__new__(FactoryGraph)


def _qa_state(
    graph: TaskGraph | None,
    statuses: dict[str, str],
    outcomes: int = 0,
) -> dict:
    state: dict = {
        "project_state": {
            "project_id": graph.project_id if graph else "p1",
            "tasks": {tid: {"status": st} for tid, st in statuses.items()},
        },
        "qa_outcomes": [{"passed": False}] * outcomes,
    }
    if graph is not None:
        state["task_graph"] = graph.model_dump()
    return state


def test_route_after_qa_returns_to_execution_for_pending_task():
    """После QA граф идёт доделывать pending-задачи, а не сразу в верификацию."""
    graph = _cgraph(
        _ctask("T1", "test -f app/db.py"),
        _ctask("T9", "test -f app/worker.py", depends=["T1"]),
    )
    state = _qa_state(graph, {"T1": "done", "T9": "pending"})

    assert _router()._route_after_qa(state) == "execution"


def test_route_after_qa_goes_to_verification_when_nothing_ready():
    graph = _cgraph(_ctask("T1", "test -f app/db.py"))
    state = _qa_state(graph, {"T1": "done"})

    assert _router()._route_after_qa(state) == "verification"


def test_route_after_qa_stops_looping_after_budget():
    """Красная задача не должна крутить граф вечно: после бюджета — верификация."""
    graph = _cgraph(_ctask("T1", "test -f app/db.py"))
    state = _qa_state(graph, {"T1": "pending"}, outcomes=8)

    assert _router()._route_after_qa(state) == "verification"


def test_route_after_qa_without_graph_goes_to_verification():
    assert _router()._route_after_qa(_qa_state(None, {})) == "verification"


# ------------------------------------------- L3: нездоровый провайдер в карантине


def test_fatal_provider_error_classification():
    # Aliyun/DashScope: просроченная оплата приходит как HTTP 400
    assert _is_fatal_provider_error(400, '{"error":{"code":"Arrearage"}}') is True
    assert _is_fatal_provider_error(401, "") is True
    assert _is_fatal_provider_error(402, "") is True
    assert _is_fatal_provider_error(403, "") is True
    # транзиентные ошибки — не повод банить провайдера
    assert _is_fatal_provider_error(429, "rate limit exceeded") is False
    assert _is_fatal_provider_error(500, "internal error") is False
    assert _is_fatal_provider_error(400, "invalid request: bad model") is False


def test_unhealthy_provider_is_quarantined(tmp_path):
    client = LLMClient(_settings(tmp_path))
    assert client.is_healthy("deepseek") is True

    client.mark_unhealthy("deepseek", "HTTP 400: Arrearage")
    assert client.is_healthy("deepseek") is False

    client.mark_healthy("deepseek")
    assert client.is_healthy("deepseek") is True


def test_quarantine_expires_after_ttl(tmp_path, monkeypatch):
    now = {"t": 1000.0}
    monkeypatch.setattr("factory.llm.client.time.monotonic", lambda: now["t"])
    client = LLMClient(_settings(tmp_path))

    client.mark_unhealthy("custom", "таймаут 90с")
    assert client.is_healthy("custom") is False

    now["t"] += LLMClient.UNHEALTHY_TTL_SECONDS + 1
    assert client.is_healthy("custom") is True, "карантин не навсегда"


def test_pick_provider_fails_fast_when_quarantined(tmp_path):
    client = LLMClient(_settings(tmp_path))
    client.mark_unhealthy("deepseek", "HTTP 400: Arrearage")

    try:
        client._pick_provider("deepseek")
        raise AssertionError("нездоровый провайдер не должен выбираться")
    except LLMError as exc:
        assert "нездоров" in str(exc), "быстрый отказ вместо ещё одного вызова"


def test_real_chat_quarantines_provider_on_arrearage(tmp_path):
    """HTTP 400 «Arrearage» -> провайдер в карантине, чтобы не жечь попытки."""
    client = LLMClient(_settings(tmp_path))
    cfg = ProviderConfig(
        name="custom", base_url="http://gateway.local/v1", api_key="k", model="m",
    )

    class _Resp:
        status_code = 400
        text = '{"error":{"code":"Arrearage","message":"overdue payment"}}'

        @staticmethod
        def json() -> dict:
            return {}

    client._client = SimpleNamespace(  # type: ignore[assignment]
        post=lambda *a, **kw: _Resp(),
    )

    try:
        client._real_chat(cfg, [{"role": "user", "content": "hi"}], temperature=0.1,
                          json_mode=False)
        raise AssertionError("HTTP 400 должен поднять LLMError")
    except LLMError as exc:
        assert "HTTP 400" in str(exc)
    assert client.is_healthy("custom") is False, "провайдер отправлен в карантин"


def test_executor_drops_quarantined_provider_from_candidates():
    """"Исполнитель не тратит попытки на провайдера в карантине."""
    fake = SimpleNamespace(is_healthy=lambda name: name != "custom")
    executor = SimpleNamespace(llm=fake)

    assert TaskExecutor._healthy(executor, ["deepseek", "custom"]) == ["deepseek"]
    # если живых не осталось — не оставляем исполнителя без попытки вообще
    only_dead = SimpleNamespace(is_healthy=lambda name: False)
    assert TaskExecutor._healthy(SimpleNamespace(llm=only_dead), ["custom"]) == ["custom"]


def test_executor_healthy_is_noop_for_fake_llm():
    """Двойник без is_healthy не должен ломать исполнителя."""
    executor = SimpleNamespace(llm=SimpleNamespace())
    assert TaskExecutor._healthy(executor, ["deepseek", "custom"]) == ["deepseek", "custom"]


# ------------------------------- L4: автофикс возвращает исходную задачу в очередь


def test_revive_targets_picks_unfinished_tasks_only():
    report = _report(
        _finding("Задача T9 не завершена", task_id="T9"),
        _finding("Контракт плана не реализован", file="app/db.py"),
        # без task_id вернуть некого — находка не про конкретную задачу
        _finding("test_spec задачи не проходит"),
        _finding("мелкое замечание", task_id="T5", severity="warning"),
    )

    assert revive_targets(report) == ["T9"]


def test_revive_targets_reads_task_id_of_spec_finding():
    report = _report(_finding("test_spec задачи не проходит", task_id="T3"))

    assert revive_targets(report) == ["T3"]


def test_fix_tasks_skip_unfinished_task_findings():
    """«Задача T1 не завершена» закрывается возвратом T1, а не новой пустышкой."""
    graph = _cgraph(_ctask("T1", SPEC_NOTIFIER))
    report = _report(_finding("Задача T1 не завершена", task_id="T1"))

    assert fix_tasks_from_report(graph, report, round_no=1) == []
    assert revive_targets(report) == ["T1"]


def test_fix_task_spec_takes_original_task_spec():
    """Спека фикса — из исходной задачи: она проверяет суть, а не факт файла."""
    graph = _cgraph(_ctask("T1", SPEC_NOTIFIER))
    report = _report(_finding("Контракт плана не реализован", task_id="T1",
                              file="app/notifier.py"))

    tasks = fix_tasks_from_report(graph, report, round_no=1)

    assert len(tasks) == 1
    assert tasks[0].test_spec == SPEC_NOTIFIER


def test_spec_for_finding_prefers_task_spec_over_file():
    finding = _finding("Что-то не так", file="app/notifier.py")

    assert spec_for_finding(finding) == "test -f app/notifier.py"
    assert spec_for_finding(finding, SPEC_NOTIFIER) == SPEC_NOTIFIER
    # проза в спеке не исполняется — откатываемся к проверке файла
    assert spec_for_finding(finding, "Проверить, что нотификатор работает") == (
        "test -f app/notifier.py"
    )
    assert spec_for_finding(_finding("Ничего не понятно")) == "test -d ."


# --------------------------------- L5: гигиена логов и `python` -> `python3`


def test_agent_log_survives_percent_sign(caplog):
    """`%` в сообщении (вывод pytest `[100%]`) больше не роняет логирование."""
    agent = Agent(None)  # type: ignore[arg-type]

    with caplog.at_level(logging.INFO, logger="factory.agents"):
        agent.log("pytest -q: 3 passed [100%] in 0.42s")
        agent.log("провайдер %s упал: %s", "custom", "Arrearage")

    assert "3 passed [100%]" in caplog.text, "сообщение дошло целиком"
    assert "провайдер custom упал: Arrearage" in caplog.text, "подстановка args работает"


def test_harden_test_spec_uses_python3():
    assert harden_test_spec("python -m pytest -q tests/test_api.py") == (
        "python3 -m pytest -q tests/test_api.py"
    )
    assert harden_test_spec("python -c 'import app.main'") == "python3 -c 'import app.main'"
    # пути и имена файлов не трогаем
    assert harden_test_spec("test -f app/auth.py") == "test -f app/auth.py"
    assert harden_test_spec("grep -q python3 README.md") == "grep -q python3 README.md"
