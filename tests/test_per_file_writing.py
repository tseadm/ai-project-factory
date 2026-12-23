"""L50: пофайловая запись задачи — план файлов и один вызов модели на файл.

Живой прогон real-10: deepseek с `max_tokens=8192` не укладывал ПОЛНОЕ
содержимое всех файлов задачи в один JSON — ответ обрезался, JSON рвался, и
объём задачи упирался не в умение писать код, а в один вызов модели. Здесь
проверяется, что объём задачи больше не равен одному ответу:

  * путь и план файлов чистятся детерминированно (`file_plan.py`);
  * на каждый файл — свой вызов, свой ретрай и своя проверка синтаксиса;
  * ошибка в одном файле не переписывает уже записанные файлы;
  * гейт задачи (test_spec + проектный CI) и коммит остаются прежними.
"""

from __future__ import annotations

from pathlib import Path

import pytest
from pydantic import ValidationError

from factory.agents.executor import FileContent, FilesPatch, TaskExecutor
from factory.config import Settings
from factory.domain.state import ProjectState, TaskRunState
from factory.domain.task import Task
from factory.llm import LLMClient
from factory.services.budget_router import BudgetRouter
from factory.services.file_plan import (
    MAX_FILES_PER_TASK,
    FilePlan,
    FilePlanItem,
    OneFile,
    clean_relative_path,
    normalize_plan,
    one_file_prompt,
    plan_files_prompt,
)
from factory.services.git_service import GitService

LOGIC = "def value():\n    return 42\n"
TEST = "from app.logic import value\n\n\ndef test_value():\n    assert value() == 42\n"
LOGIC_PATH = "app/logic.py"
TEST_PATH = "tests/test_logic.py"
PLAN = [(LOGIC_PATH, "расчёт значения"), (TEST_PATH, "тест на value")]


def _workdir(tmp_path: Path) -> Path:
    root = tmp_path / "proj"
    root.mkdir()
    (root / "app").mkdir()
    (root / "app" / "__init__.py").write_text("", encoding="utf-8")
    return root


def _executor(workdir: Path, tmp_path: Path) -> TaskExecutor:
    settings = Settings(
        env="test",
        llm_backend="mock",
        executor_write_mode="per_file",
        gates_dir=str(tmp_path / "gates"),
        workdir_root=str(tmp_path / "projects"),
        checkpoint_db_path=str(tmp_path / "ckpt.sqlite3"),
    )
    settings.ensure_dirs()
    llm = LLMClient(settings)
    router = BudgetRouter(llm, mock_fallback=True)
    state = ProjectState.from_tasks("p1", {"T1": TaskRunState(status="pending")})
    return TaskExecutor(llm, GitService(workdir), router, state)


def _task(spec: str) -> Task:
    return Task(
        task_id="T1",
        title="Логика и тесты",
        description="Добавить расчёт значения и тест на него",
        acceptance_criteria=["value() возвращает 42"],
        test_spec=spec,
        estimated_minutes=30,
    )


def _fake(
    monkeypatch: pytest.MonkeyPatch,
    executor: TaskExecutor,
    *,
    plan: list[tuple[str, str]],
    answers: list[str],
    repairs: dict[str, str] | None = None,
) -> list[tuple[type, str]]:
    """Двойник LLM: план всегда один, ответы на файлы — по очереди из `answers`."""
    seen: list[tuple[type, str]] = []
    queue = list(answers)
    fix = dict(repairs or {})

    def fake(prompt, *, schema, provider=None, temperature=0.2):  # noqa: ANN001, ANN202
        seen.append((schema, prompt))
        if schema is FilePlan:
            return FilePlan(
                files=[FilePlanItem(path=p, purpose=u) for p, u in plan],
            )
        if schema is FilesPatch:
            return FilesPatch(
                files=[FileContent(path=p, content=c) for p, c in fix.items()],
            )
        return OneFile(path="", content=queue.pop(0))

    monkeypatch.setattr(executor.llm, "complete_json", fake)
    return seen


def _prompts(seen: list[tuple[type, str]], schema: type) -> list[str]:
    return [p for s, p in seen if s is schema]


# ------------------------------------------------------------ план файлов


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("./app/main.py", "app/main.py"),
        ("app/main.py", "app/main.py"),
        ("  `tests/test_api.py`  ", "tests/test_api.py"),
        ("/abs/path.py", "abs/path.py"),
        ("../escape.py", ""),
        ("app/../../escape.py", ""),
        ("app/", ""),
        ("", ""),
        ("http://example.com/app.py", ""),
    ],
)
def test_paths_from_model_are_cleaned_or_rejected(raw, expected):
    """Путь из ответа модели либо приводится к относительному, либо отвергается."""
    assert clean_relative_path(raw) == expected


def test_plan_keeps_required_files_the_model_forgot():
    """test_spec проверяет файл через `test -f` — он в плане, даже если модель забыла."""
    plan = FilePlan(
        files=[
            FilePlanItem(path="./app/logic.py", purpose="  логика   расчёта "),
            FilePlanItem(path="app/logic.py", purpose="дубль того же файла"),
        ],
    )

    items = normalize_plan(plan, required={TEST_PATH})

    assert [i.path for i in items] == [LOGIC_PATH, TEST_PATH]
    assert items[0].purpose == "логика расчёта"
    assert "test_spec" in items[1].purpose


def test_plan_limit_does_not_drop_required_files():
    """Лимит файлов режет план, но не выбрасывает обязательные файлы задачи."""
    plan = FilePlan(
        files=[
            FilePlanItem(path=f"app/m{i}.py", purpose="x")
            for i in range(MAX_FILES_PER_TASK + 3)
        ],
    )

    items = normalize_plan(plan, required={"tests/test_needed.py"})

    assert len(items) == MAX_FILES_PER_TASK
    assert items[-1].path == "tests/test_needed.py"


def test_plan_prompt_lists_required_and_existing_files():
    prompt = plan_files_prompt(
        "Задача T1", required={TEST_PATH}, existing=[LOGIC_PATH, "README.md"],
    )

    assert "Задача T1" in prompt
    assert "ОБЯЗАТЕЛЬНЫЕ ФАЙЛЫ ИЗ test_spec" in prompt
    assert TEST_PATH in prompt
    assert LOGIC_PATH in prompt
    assert "относительный" in prompt


def test_one_file_prompt_is_about_this_file_only():
    items = [
        FilePlanItem(path=LOGIC_PATH, purpose="расчёт значения"),
        FilePlanItem(path=TEST_PATH, purpose="тест на value"),
    ]

    prompt = one_file_prompt(
        "Задача T1", items[1], plan=items, written={LOGIC_PATH: LOGIC},
        rules="ПРАВИЛА ФАЙЛА", index=2, total=2,
    )

    assert "ФАЙЛ 2 ИЗ 2" in prompt
    assert TEST_PATH in prompt
    assert "НАЗНАЧЕНИЕ ФАЙЛА: тест на value" in prompt
    assert "ОСТАЛЬНЫЕ ФАЙЛЫ ЗАДАЧИ" in prompt
    assert "УЖЕ ЗАПИСАННЫЕ ФАЙЛЫ ЗАДАЧИ" in prompt
    assert "ПРАВИЛА ФАЙЛА" in prompt
    assert "ПОЛНОЕ содержимое файла" in prompt


# ------------------------------------------------------------ исполнитель


def test_one_call_per_file_writes_the_task(monkeypatch, tmp_path):
    """План + по вызову на файл: общий промпт с огромным снапшотом не нужен."""
    root = _workdir(tmp_path)
    GitService(root).init()
    executor = _executor(root, tmp_path)
    seen = _fake(monkeypatch, executor, plan=PLAN, answers=[LOGIC, TEST])

    result = executor.execute(_task("python -m pytest -q tests/test_logic.py"))

    assert result.ok, result.message
    assert [s.__name__ for s, _ in seen] == ["FilePlan", "OneFile", "OneFile"]
    assert (root / LOGIC_PATH).read_text(encoding="utf-8") == LOGIC
    assert (root / TEST_PATH).read_text(encoding="utf-8") == TEST
    assert result.files_changed == [LOGIC_PATH, TEST_PATH]
    prompts = [p for _, p in seen]
    assert not any("ТЕКУЩЕЕ СОДЕРЖИМОЕ РЕПОЗИТОРИЯ" in p for p in prompts), (
        "снапшот 40×80 в пофайловом режиме не отправляется"
    )
    test_prompt = prompts[-1]
    assert "=== ЧТО ОБЪЯВЛЕНО В ТВОИХ ФАЙЛАХ ===" in test_prompt
    assert "value" in test_prompt, "второй файл видит имена из первого"


def test_required_test_file_is_written_even_if_plan_omits_it(monkeypatch, tmp_path):
    """Модель забыла файл из test_spec — план дополняется детерминированно."""
    root = _workdir(tmp_path)
    GitService(root).init()
    executor = _executor(root, tmp_path)
    seen = _fake(
        monkeypatch, executor,
        plan=[(LOGIC_PATH, "расчёт значения")],
        answers=[LOGIC, TEST],
    )

    result = executor.execute(
        _task(f"test -f {TEST_PATH} && python -m pytest -q {TEST_PATH}"),
    )

    assert result.ok, result.message
    assert [s.__name__ for s, _ in seen] == ["FilePlan", "OneFile", "OneFile"]
    assert (root / TEST_PATH).is_file()


def test_second_file_retry_does_not_rewrite_the_first(monkeypatch, tmp_path):
    """Пустой ответ на второй файл — ретрай только этого файла."""
    root = _workdir(tmp_path)
    GitService(root).init()
    executor = _executor(root, tmp_path)
    seen = _fake(
        monkeypatch, executor, plan=PLAN,
        answers=[LOGIC, "", TEST],  # второй файл: пустой ответ, потом годный
    )

    result = executor.execute(_task("python -m pytest -q tests/test_logic.py"))

    assert result.ok, result.message
    file_calls = _prompts(seen, OneFile)
    assert len(file_calls) == 3
    assert sum("ФАЙЛ 1 ИЗ 2" in p for p in file_calls) == 1, (
        "первый файл запрошен один раз, его ответ не переписывался"
    )
    retried = [p for p in file_calls if "ПРОШЛАЯ ПОПЫТКА ЭТОГО ФАЙЛА ПРОВАЛИЛАСЬ" in p]
    assert len(retried) == 1
    assert "пустое содержимое файла" in retried[0]


def test_python_syntax_error_is_repaired_without_regenerating_the_file(
    monkeypatch, tmp_path,
):
    """Битый Python лечится точечным ремонтом, а не новым вызовом «напиши файл»."""
    root = _workdir(tmp_path)
    GitService(root).init()
    executor = _executor(root, tmp_path)
    seen = _fake(
        monkeypatch, executor,
        plan=[(LOGIC_PATH, "расчёт значения")],
        answers=["def value(:\n    return 42\n"],
        repairs={LOGIC_PATH: LOGIC},
    )

    result = executor.execute(_task('python -c "import app.logic"'))

    assert result.ok, result.message
    assert [s.__name__ for s, _ in seen] == ["FilePlan", "OneFile", "FilesPatch"]
    assert (root / LOGIC_PATH).read_text(encoding="utf-8") == LOGIC


def test_failed_gate_replans_and_shows_the_previous_attempt(monkeypatch, tmp_path):
    """Красный test_spec: откат, новый план с ошибкой и свой прошлый текст."""
    root = _workdir(tmp_path)
    GitService(root).init()
    executor = _executor(root, tmp_path)
    executor.max_patch_attempts = 2
    wrong_test = (
        "from app.logic import value\n\n\n"
        "def test_value():\n    assert value() == 7\n"
    )
    seen = _fake(
        monkeypatch, executor, plan=PLAN,
        answers=[LOGIC, wrong_test, LOGIC, TEST],
    )

    result = executor.execute(_task("python -m pytest -q tests/test_logic.py"))

    assert result.ok, result.message
    plans = _prompts(seen, FilePlan)
    assert len(plans) == 2
    assert "ПРОШЛАЯ ПОПЫТКА ЗАДАЧИ ПРОВАЛИЛАСЬ" in plans[1]
    file_calls = _prompts(seen, OneFile)
    assert any("value() == 7" in p for p in file_calls), (
        "вторая попытка правит свой прошлый текст, а не сочиняет заново"
    )
    assert (root / TEST_PATH).read_text(encoding="utf-8") == TEST


def test_file_that_never_becomes_valid_fails_the_task_honestly(
    monkeypatch, tmp_path,
):
    """Файл не сгенерирован — задача провалена, мусор в рабочей копии не остаётся."""
    root = _workdir(tmp_path)
    GitService(root).init()
    executor = _executor(root, tmp_path)
    executor.max_patch_attempts = 1
    _fake(
        monkeypatch, executor,
        plan=[(LOGIC_PATH, "расчёт значения")],
        answers=["", ""],
    )

    result = executor.execute(_task('python -c "import app.logic"'))

    assert not result.ok
    assert "не сгенерирован" in result.message
    assert not (root / LOGIC_PATH).exists()
    assert result.run_state.status == "failed"


def test_mock_backend_can_run_per_file_mode(tmp_path):
    """Заглушка LLM отвечает на оба новых запроса — демо-прогон не ломается."""
    root = _workdir(tmp_path)
    GitService(root).init()
    executor = _executor(root, tmp_path)

    result = executor.execute(_task("test -f index.html && test -f css/style.css"))

    assert result.ok, result.message
    assert (root / "index.html").is_file()
    assert (root / "css" / "style.css").is_file()
    assert (root / "js" / "app.js").is_file()


def test_settings_accept_per_file_write_mode():
    settings = Settings(
        env="test", llm_backend="mock", executor_write_mode="per_file",
    )
    assert settings.executor_write_mode == "per_file"


def test_settings_reject_unknown_write_mode():
    with pytest.raises(ValidationError):
        Settings(env="test", llm_backend="mock", executor_write_mode="bet")
