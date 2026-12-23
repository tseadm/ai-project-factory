"""L52: класс задачи «инфраструктура» и её бюджет попыток.

Разбор «почему фабрика делает простые продукты, но не сложные» упёрся в третью
стену — **бюджет попыток**. Он был один на все задачи: три захода исполнителя,
две попытки на файл. Для задачи «добавить кнопку» этого хватает, а для
«идемпотентность записи и журнал аудита» (real-11, T8) — нет: она меняет схему
БД, роут, модель и тесты, и первые два захода почти всегда уходят на выяснение
контракта, а не на код.

Здесь проверяется:

  * класс определяется детерминированно по тексту задачи (сильные признаки —
    миграции, идемпотентность, доступ/роли, транзакции; слабые складываются);
  * «настроить .env» само по себе инфраструктурой не является;
  * инфраструктурная задача получает больше заходов и больше попыток на файл;
  * исполнитель этим бюджетом действительно пользуется, а не только считает его.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from factory.agents.executor import FileContent, FilesPatch, TaskExecutor
from factory.config import Settings
from factory.domain.state import ProjectState, TaskRunState
from factory.domain.task import Task
from factory.llm import LLMClient
from factory.services.budget_router import BudgetRouter
from factory.services.file_plan import FilePlan, FilePlanItem, OneFile
from factory.services.git_service import GitService
from factory.services.task_class import (
    FEATURE,
    INFRA_PATCH_ATTEMPTS,
    INFRA_PER_FILE_ATTEMPTS,
    INFRASTRUCTURE,
    classify_task,
    is_infrastructure,
    patch_attempts,
    per_file_attempts,
    task_text,
)

INFRA_TITLE = "Идемпотентность записи и журнал аудита"
FEATURE_TITLE = "Кнопка записи на главной"


def _task(
    title: str,
    description: str = "d",
    criteria: list[str] | None = None,
    spec: str = "test -f app.py",
) -> Task:
    return Task(
        task_id="T1",
        title=title,
        description=description,
        acceptance_criteria=criteria or ["готово"],
        test_spec=spec,
        estimated_minutes=30,
    )


def _infra_task(spec: str = "test -f app.py") -> Task:
    """Задача масштаба real-11 T8: сквозной контракт, а не одна кнопка."""
    return _task(
        INFRA_TITLE,
        "Повторная отправка заявки не создаёт дубль, каждое изменение пишется в журнал",
        ["повторный POST возвращает ту же запись", "в журнале видно, кто менял"],
        spec,
    )


def _feature_task(spec: str = "test -f app.py") -> Task:
    return _task(FEATURE_TITLE, "Добавить кнопку записи на главную", ["кнопка видна"], spec)


# ------------------------------------------------------------------ признаки


@pytest.mark.parametrize(
    ("title", "description"),
    [
        ("Схема БД и миграции", "ALTER TABLE bookings ADD COLUMN slot_id INTEGER"),
        (INFRA_TITLE, "повторный запрос заявки не должен создавать дубль"),
        ("Доступ и роли", "разграничить права доступа: админ видит все записи"),
        ("Транзакции при бронировании", "сериализовать конкурентные записи в слот"),
    ],
)
def test_strong_signal_makes_task_infrastructure(title, description):
    """Сильный признак сам по себе — инфраструктура (потеря данных, а не «кнопка»)."""
    verdict = classify_task(_task(title, description))

    assert verdict.is_infrastructure
    assert verdict.kind == INFRASTRUCTURE
    assert verdict.signals, "признак должен быть назван"


def test_weak_signals_add_up():
    """Ретраи + фоновая работа вместе — уже инфраструктура, а не «фича»."""
    verdict = classify_task(
        _task("Устойчивость рассылки", "retry с backoff и таймаут; воркер шлёт письма"),
    )

    assert verdict.is_infrastructure
    assert set(verdict.signals) == {"ретраи и таймауты", "очереди и фоновая работа"}


def test_single_weak_signal_is_not_infrastructure():
    """`.env`/Dockerfile — ещё не сквозной контракт: задача остаётся фичей."""
    verdict = classify_task(
        _task("Конфигурация окружения", "вынести настройки в .env и не коммитить секреты"),
    )

    assert not verdict.is_infrastructure
    assert verdict.kind == FEATURE
    assert verdict.signals == ["конфигурация окружения"]


def test_plain_feature_has_no_signals():
    verdict = classify_task(_feature_task())

    assert verdict.kind == FEATURE
    assert verdict.signals == []
    assert "фича" in verdict.reason()


def test_missing_task_is_a_feature():
    """Нет задачи — нет и оснований давать ей повышенный бюджет."""
    assert classify_task(None).kind == FEATURE
    assert not is_infrastructure(None)
    assert task_text(None) == ""


def test_task_text_collects_all_fields():
    text = task_text(_task("Схема", "описание задачи", ["критерий приёмки"], "test -f db.py"))

    for part in ("Схема", "описание задачи", "критерий приёмки", "test -f db.py"):
        assert part in text


def test_reason_names_the_signals():
    """Решение объяснимо: в отчёте видно, почему задача стала инфраструктурной."""
    verdict = classify_task(_infra_task())

    assert "инфраструктура" in verdict.reason()
    assert "идемпотентность" in verdict.reason()


# ------------------------------------------------------------------ бюджет


def test_infrastructure_task_gets_a_bigger_budget():
    assert patch_attempts(_feature_task(), 3) == 3
    assert patch_attempts(_infra_task(), 3) == INFRA_PATCH_ATTEMPTS
    assert INFRA_PATCH_ATTEMPTS > 3


def test_budget_never_lowers_the_base():
    """Явно увеличенный базовый бюджет уважается, а не урезается классом."""
    assert patch_attempts(_infra_task(), 9) == 9
    assert patch_attempts(_infra_task(), 0) == INFRA_PATCH_ATTEMPTS
    assert patch_attempts(_feature_task(), 0) == 1


def test_per_file_budget_is_scaled_too():
    """Миграция/схема/модель чаще требуют ремонта, чем «кнопка»."""
    assert per_file_attempts(_feature_task(), 2) == 2
    assert per_file_attempts(_infra_task(), 2) == INFRA_PER_FILE_ATTEMPTS
    assert per_file_attempts(_infra_task(), 5) == 5


# --------------------------------------------------------------- исполнитель


def _workdir(tmp_path: Path) -> Path:
    root = tmp_path / "proj"
    root.mkdir()
    (root / "app.py").write_text("VALUE = 1\n", encoding="utf-8")
    GitService(root).init()
    return root


def _executor(root: Path, tmp_path: Path, *, write_mode: str = "files") -> TaskExecutor:
    settings = Settings(
        env="test",
        llm_backend="mock",
        executor_write_mode=write_mode,
        gates_dir=str(tmp_path / "gates"),
        workdir_root=str(tmp_path / "projects"),
        checkpoint_db_path=str(tmp_path / "ckpt.sqlite3"),
    )
    settings.ensure_dirs()
    llm = LLMClient(settings)
    router = BudgetRouter(llm, mock_fallback=True)
    state = ProjectState.from_tasks("p1", {"T1": TaskRunState(status="pending")})
    return TaskExecutor(
        llm, GitService(root), router, state, max_patch_attempts=3,
    )


def test_executor_gives_infrastructure_task_more_attempts(monkeypatch, tmp_path):
    """Три пустых ответа подряд: фича падает, инфраструктура доходит до четвёртого."""
    root = _workdir(tmp_path)
    executor = _executor(root, tmp_path)
    calls: list[int] = []

    def fake(prompt, *, schema, provider=None, temperature=0.2):  # noqa: ANN001, ANN202
        calls.append(len(calls) + 1)
        if len(calls) <= 3:
            return FilesPatch(files=[])
        return FilesPatch(
            files=[FileContent(path="app.py", content="VALUE = 1\nVALUE2 = 2\n")],
        )

    monkeypatch.setattr(executor.llm, "complete_json", fake)

    result = executor.execute(_infra_task())

    assert result.ok, result.message
    assert len(calls) == 4, "четвёртый заход — только у инфраструктурной задачи"
    assert "инфраструктура" in result.run_state.notes
    assert "VALUE2 = 2" in (root / "app.py").read_text(encoding="utf-8")


def test_executor_stops_feature_task_at_three_attempts(monkeypatch, tmp_path):
    root = _workdir(tmp_path)
    executor = _executor(root, tmp_path)
    calls: list[int] = []

    def fake(prompt, *, schema, provider=None, temperature=0.2):  # noqa: ANN001, ANN202
        calls.append(1)
        return FilesPatch(files=[])

    monkeypatch.setattr(executor.llm, "complete_json", fake)

    result = executor.execute(_feature_task())

    assert not result.ok
    assert len(calls) == 3
    assert executor._class_note(_feature_task()) == ""
    assert "инфраструктура" in executor._class_note(_infra_task())


def test_per_file_infrastructure_file_gets_three_tries(monkeypatch, tmp_path):
    """Пофайловый режим: пустой файл пробуется 3 раза за заход, а не 2."""
    root = _workdir(tmp_path)
    executor = _executor(root, tmp_path, write_mode="per_file")
    calls = {"plan": 0, "file": 0}

    def fake(prompt, *, schema, provider=None, temperature=0.2):  # noqa: ANN001, ANN202
        if schema is FilePlan:
            calls["plan"] += 1
            return FilePlan(files=[FilePlanItem(path="app.py", purpose="модуль")])
        calls["file"] += 1
        return OneFile(path="app.py", content="")

    monkeypatch.setattr(executor.llm, "complete_json", fake)

    result = executor.execute(_infra_task())

    assert not result.ok
    assert calls["plan"] == INFRA_PATCH_ATTEMPTS
    assert calls["file"] == INFRA_PATCH_ATTEMPTS * INFRA_PER_FILE_ATTEMPTS


# ------------------------------------------------------------------ настройка


def test_settings_expose_infrastructure_attempts():
    settings = Settings(env="test", llm_backend="mock")

    assert settings.infra_task_attempts == INFRA_PATCH_ATTEMPTS
    assert Settings(
        env="test", llm_backend="mock", infra_task_attempts=8,
    ).infra_task_attempts == 8
