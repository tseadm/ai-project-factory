"""L51: карта проекта вместо снапшота 40×80.

Контекст исполнителя был снапшотом «40 файлов × 80 строк»: 3200 строк чужих
обрывков, а файл САМОЙ задачи — только первые 80 строк (real-11: из 7422
символов `app/routers/appointments.py` модель видела 2612 и, переписывая файл
целиком, теряла его продолжение). Здесь проверяется замена:

  * индекс модулей: объявления (`def`/`class`/константы) и связи по импортам —
    кто что берёт и кто кого импортирует;
  * полное содержимое файлов задачи (целиком, а не первые 80 строк);
  * подбор связанных файлов по словам задачи, когда `test_spec` их не назвал;
  * бюджет: карта растёт с числом модулей, а не с их объёмом;
  * сбой индекса не роняет задачу — откат к снапшоту.
"""

from __future__ import annotations

import ast
from pathlib import Path

import pytest

from factory.agents.executor import TaskExecutor
from factory.config import Settings
from factory.domain.state import ProjectState, TaskRunState
from factory.domain.task import Task
from factory.llm import LLMClient
from factory.services.budget_router import BudgetRouter
from factory.services.git_service import GitService
from factory.services.symbol_index import (
    MAX_BLOCK_CHARS,
    build_index,
    focus_contents_block,
    index_block,
    js_symbols,
    module_dotted,
    project_files,
    py_symbols,
    relevant_paths,
)

LONG_TAIL = "def last_symbol():\n    return 'конец файла'\n"


# ---------------------------------------------------------------- файлы


def test_project_files_skips_vendor_dirs_and_factory_artifacts(tmp_path: Path):
    (tmp_path / "app").mkdir()
    (tmp_path / "app" / "logic.py").write_text("def value():\n    return 1\n", encoding="utf-8")
    (tmp_path / "node_modules" / "x").mkdir(parents=True)
    (tmp_path / "node_modules" / "x" / "index.js").write_text("module.exports = {};\n",
                                                             encoding="utf-8")
    (tmp_path / "__pycache__").mkdir()
    (tmp_path / "__pycache__" / "logic.py").write_text("x = 1\n", encoding="utf-8")
    (tmp_path / "state.json").write_text("{}", encoding="utf-8")
    (tmp_path / "pitch.md").write_text("# питч\n", encoding="utf-8")
    (tmp_path / "logo.png").write_bytes(b"\x89PNG\r\n")

    files = project_files(tmp_path)

    assert "app/logic.py" in files
    assert all("node_modules" not in f for f in files)
    assert all("__pycache__" not in f for f in files)
    assert "state.json" not in files, "служебный файл фабрики в карту не идёт"
    assert "pitch.md" not in files
    assert "logo.png" not in files


@pytest.mark.parametrize(
    ("rel", "dotted"),
    [
        ("app/main.py", "app.main"),
        ("app/routers/appointments.py", "app.routers.appointments"),
        ("app/__init__.py", "app"),
        ("src/app/main.py", "app.main"),
        ("src/app/__init__.py", "app"),
        ("main.py", "main"),
    ],
)
def test_module_dotted_ignores_src_layout_and_init(rel: str, dotted: str):
    assert module_dotted(rel) == dotted


# ---------------------------------------------------------------- объявления


def test_py_symbols_lists_functions_classes_and_constants():
    tree = ast.parse(
        "RATE = 0.5\n"
        "__all__ = ['book']\n"
        "class Store:\n"
        "    def inner(self):\n"
        "        pass\n"
        "def book(client, slot_id, *, force=False):\n"
        "    return 1\n"
        "async def fetch():\n"
        "    return 2\n"
    )

    symbols = py_symbols(tree)

    assert [s.name for s in symbols] == ["Store", "book", "fetch", "RATE"]
    assert symbols[0].line() == "class Store"
    assert symbols[1].line().startswith("def book(client, slot_id")
    assert symbols[3].line() == "RATE"
    assert "__all__" not in [s.name for s in symbols], "дундеры не объявления API"


def test_py_symbols_skip_methods_and_nested_functions():
    tree = ast.parse(
        "class Store:\n"
        "    def save(self):\n"
        "        def helper():\n"
        "            return 1\n"
        "        return helper()\n"
    )

    names = [s.name for s in py_symbols(tree)]

    assert names == ["Store"]


def test_js_symbols_finds_exports_and_plain_functions():
    text = (
        "export function render() {}\n"
        "export class Store {}\n"
        "export const STATE = {};\n"
        "function helper() {}\n"
        "exports.build = () => ({});\n"
    )

    names = [s.name for s in js_symbols(text)]

    assert set(names) == {"render", "Store", "STATE", "helper", "build"}
    assert len(names) == len(set(names)), "одно объявление — одна строка карты"
    kinds = {s.name: s.kind for s in js_symbols(text)}
    assert kinds["Store"] == "class"
    assert kinds["render"] == "def"


# ---------------------------------------------------------------- связи


def _py_project(tmp_path: Path) -> Path:
    root = tmp_path / "proj"
    (root / "app" / "routers").mkdir(parents=True)
    (root / "app" / "__init__.py").write_text("", encoding="utf-8")
    (root / "app" / "db.py").write_text(
        "def get_session():\n    return None\n", encoding="utf-8",
    )
    (root / "app" / "models.py").write_text("class Store:\n    pass\n", encoding="utf-8")
    (root / "app" / "routers" / "__init__.py").write_text("", encoding="utf-8")
    (root / "app" / "routers" / "appointments.py").write_text(
        "from app.db import get_session\n"
        "from app.models import Store\n"
        "from fastapi import APIRouter\n"
        "import app.db\n"
        "\n"
        "def list_appointments():\n"
        "    return get_session()\n",
        encoding="utf-8",
    )
    return root


def test_index_finds_internal_imports_and_names(tmp_path: Path):
    modules = {m.path: m for m in build_index(_py_project(tmp_path))}

    router = modules["app/routers/appointments.py"]
    edges = {e.target: e.names for e in router.imports}

    assert edges["app/db.py"] == ("get_session",)
    assert edges["app/models.py"] == ("Store",)
    assert "fastapi" not in " ".join(edges), "внешние пакеты в карту не идут"


def test_index_computes_reverse_importers(tmp_path: Path):
    modules = {m.path: m for m in build_index(_py_project(tmp_path))}

    assert modules["app/routers/appointments.py"].imported_by == []
    assert modules["app/db.py"].imported_by == ["app/routers/appointments.py"]
    assert modules["app/models.py"].imported_by == ["app/routers/appointments.py"]


def test_index_understands_relative_imports(tmp_path: Path):
    root = _py_project(tmp_path)
    (root / "app" / "service.py").write_text(
        "from .models import Store\nfrom . import db\n", encoding="utf-8",
    )

    modules = {m.path: m for m in build_index(root)}
    edges = {e.target for e in modules["app/service.py"].imports}

    assert "app/models.py" in edges, "`from .models import X` — тот же модуль проекта"
    assert "app/db.py" in edges


def test_index_links_js_imports_only_inside_project(tmp_path: Path):
    root = tmp_path / "proj"
    (root / "js").mkdir(parents=True)
    (root / "js" / "app.js").write_text(
        "import { render } from './ui.js';\n"
        "import React from 'react';\n"
        "const api = require('./api');\n"
        "export function main() {}\n",
        encoding="utf-8",
    )
    (root / "js" / "ui.js").write_text("export function render() {}\n", encoding="utf-8")
    (root / "js" / "api.js").write_text("exports.load = () => 1;\n", encoding="utf-8")

    modules = {m.path: m for m in build_index(root)}
    app = modules["js/app.js"]

    assert {e.target for e in app.imports} == {"js/ui.js", "js/api.js"}
    assert [s.name for s in app.symbols] == ["main"], "своё объявление, а не чужой импорт"


def test_index_survives_broken_python_file(tmp_path: Path):
    root = tmp_path / "proj"
    root.mkdir()
    (root / "broken.py").write_text("def oops(:\n", encoding="utf-8")

    modules = build_index(root)

    assert [m.path for m in modules] == ["broken.py"]
    assert modules[0].symbols == []


# ---------------------------------------------------------------- текст карты


def test_index_block_names_declarations_and_edges(tmp_path: Path):
    modules = build_index(_py_project(tmp_path))

    block = index_block(modules)

    assert "=== КАРТА ПРОЕКТА" in block
    assert "--- app/routers/appointments.py" in block
    assert "объявляет: def list_appointments()" in block
    assert "импортирует: app/db.py (get_session)" in block
    assert "импортируют: app/routers/appointments.py" in block, "обратная связь видна"


def test_index_block_marks_task_files_first(tmp_path: Path):
    modules = build_index(_py_project(tmp_path))

    block = index_block(modules, focus=["app/models.py"])

    assert "--- ★ app/models.py" in block
    assert block.index("app/models.py") < block.index("app/routers/appointments.py")


def test_index_block_without_map_is_compact(tmp_path: Path):
    modules = build_index(_py_project(tmp_path))

    without_map = index_block(modules, include_map=False)

    assert "Файлы (" not in without_map
    assert "app/models.py" in without_map


def test_index_block_respects_char_budget_and_counts_omitted(tmp_path: Path):
    root = tmp_path / "proj"
    root.mkdir()
    for i in range(30):
        (root / f"mod{i:02d}.py").write_text(
            f"def handler_{i}(request, payload, *, strict=False):\n    return {i}\n",
            encoding="utf-8",
        )
    modules = build_index(root)

    block = index_block(modules, max_chars=800)

    assert len(block) < 1600, f"бюджет карты превышен: {len(block)}"
    assert "модулей опущено" in block
    assert "def handler_0(" in block, "первые модули всё равно показаны"


def test_index_block_keeps_focus_module_under_tight_budget(tmp_path: Path):
    root = tmp_path / "proj"
    root.mkdir()
    for i in range(20):
        (root / f"other{i}.py").write_text("def other():\n    return 0\n", encoding="utf-8")
    (root / "a_target.py").write_text(
        "def target_handler(a, b, c):\n    return 1\n", encoding="utf-8",
    )
    modules = build_index(root)

    block = index_block(modules, focus=["a_target.py"], max_chars=260)

    assert "a_target.py" in block, "файл задачи не выпадает из карты из-за бюджета"


def test_index_block_of_empty_project_says_so():
    block = index_block([])

    assert "проект пуст" in block


# ---------------------------------------------------------------- выбор файлов


def test_relevant_paths_prefers_file_stem_over_folder_match(tmp_path: Path):
    modules = build_index(_py_project(tmp_path))

    picked = relevant_paths(modules, "создать appointment в router appointments")

    assert picked == ["app/routers/appointments.py"]


def test_relevant_paths_ignores_stopwords_and_cyrillic_only_text(tmp_path: Path):
    modules = build_index(_py_project(tmp_path))

    assert relevant_paths(modules, "добавить проверку тестов test file") == []


def test_relevant_paths_matches_declared_names(tmp_path: Path):
    modules = build_index(_py_project(tmp_path))

    picked = relevant_paths(modules, "идемпотентность get_session")

    assert "app/db.py" in picked


# ---------------------------------------------------------------- содержимое файлов


def test_focus_contents_block_gives_the_whole_file(tmp_path: Path):
    root = tmp_path / "proj"
    root.mkdir()
    body = "def first():\n    return 1\n" + "\n".join(
        f"def filler_{i}():\n    return {i}" for i in range(120)
    ) + "\n" + LONG_TAIL
    (root / "app.py").write_text(body, encoding="utf-8")

    block = focus_contents_block(root, ["app.py"])

    assert "def last_symbol()" in block, "файл задачи виден ЦЕЛИКОМ, а не первые 80 строк"
    assert "целиком" in block
    assert len(block) > len(body.splitlines()[0]) * 80


def test_focus_contents_block_respects_per_file_budget(tmp_path: Path):
    root = tmp_path / "proj"
    root.mkdir()
    (root / "big.py").write_text("x = 1\n" * 400, encoding="utf-8")

    block = focus_contents_block(root, ["big.py"], per_file=500)

    assert "файл обрезан по бюджету" in block
    assert len(block) < 900


def test_focus_contents_block_skips_missing_and_oversized(tmp_path: Path):
    root = tmp_path / "proj"
    root.mkdir()
    (root / "a.py").write_text("x = 1\n" * 200, encoding="utf-8")
    (root / "b.py").write_text("y = 2\n", encoding="utf-8")

    block = focus_contents_block(root, ["нет_такого.py", "a.py", "b.py"], max_chars=300)

    assert "a.py" in block
    assert "не поместился в бюджет" in block
    assert "y = 2" not in block


def test_focus_contents_block_without_paths_is_empty(tmp_path: Path):
    assert focus_contents_block(tmp_path, []) == ""


# ---------------------------------------------------------------- исполнитель


def _executor(workdir: Path, tmp_path: Path) -> TaskExecutor:
    settings = Settings(
        env="test",
        llm_backend="mock",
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
        title="Идемпотентность записи",
        description="Повторный POST не создаёт дубль записи",
        acceptance_criteria=["повтор возвращает ту же запись"],
        test_spec=spec,
        estimated_minutes=30,
    )


def _repo_with_long_task_file(tmp_path: Path) -> Path:
    root = tmp_path / "proj"
    (root / "app" / "routers").mkdir(parents=True)
    (root / "app" / "__init__.py").write_text("", encoding="utf-8")
    (root / "app" / "db.py").write_text(
        "def get_session():\n    return None\n", encoding="utf-8",
    )
    body = (
        "from app.db import get_session\n"
        "\n"
        + "\n".join(f"def filler_{i}():\n    return {i}" for i in range(120))
        + "\n"
        + LONG_TAIL
    )
    (root / "app" / "routers" / "appointments.py").write_text(body, encoding="utf-8")
    (root / "state.json").write_text('{"tasks": {"T1": {"status": "pending"}}}\n',
                                     encoding="utf-8")
    GitService(root).init()
    return root


def test_executor_prompt_gives_the_whole_task_file_not_first_80_lines(tmp_path: Path):
    root = _repo_with_long_task_file(tmp_path)
    executor = _executor(root, tmp_path)

    prompt = executor._build_prompt(
        _task("python -m pytest -q tests/test_appointments.py && "
              "test -f app/routers/appointments.py"),
    )

    assert "def last_symbol()" in prompt, "хвост файла задачи теперь виден модели"
    assert "=== КАРТА ПРОЕКТА" in prompt
    assert "импортирует: app/db.py (get_session)" in prompt
    assert "--- state.json ---" not in prompt


def test_executor_prompt_shows_map_for_files_outside_task(tmp_path: Path):
    root = _repo_with_long_task_file(tmp_path)
    executor = _executor(root, tmp_path)

    prompt = executor._build_prompt(_task("test -f app/routers/appointments.py"))

    assert "app/db.py" in prompt
    assert "объявляет: def get_session()" in prompt, "чужой модуль — только объявления"
    assert "def get_session():\n    return None" not in prompt, "и без его кода"
    assert "def filler_0():\n    return 0" in prompt, "файл задачи — целиком"
    assert prompt.index("=== КАРТА ПРОЕКТА") < prompt.index("def filler_0():")


def test_executor_falls_back_to_snapshot_when_index_fails(monkeypatch, tmp_path: Path):
    root = _repo_with_long_task_file(tmp_path)
    executor = _executor(root, tmp_path)

    def boom(_workdir):  # noqa: ANN001, ANN202
        raise OSError("не читается")

    monkeypatch.setattr("factory.agents.executor.build_index", boom)

    prompt = executor._build_prompt(_task("test -f app/routers/appointments.py"))

    assert "<контекст проекта недоступен>" not in prompt
    assert "=== Файлы репозитория" in prompt, "старый снапшот — резервный путь"


def test_per_file_rules_include_project_map(tmp_path: Path):
    root = _repo_with_long_task_file(tmp_path)
    executor = _executor(root, tmp_path)

    rules = executor._per_file_rules()

    assert "=== КАРТА ПРОЕКТА" in rules
    assert "def get_session()" in rules, "файл B видит объявления чужих модулей"
    assert "Файлы (" not in rules, "в пофайловом промпте карта без списка файлов"


def test_index_block_default_budget_is_bounded(tmp_path: Path):
    root = tmp_path / "proj"
    root.mkdir()
    for i in range(60):
        (root / f"mod{i:02d}.py").write_text(
            f"def handler_{i}(a, b, c):\n    return {i}\n", encoding="utf-8",
        )

    block = index_block(build_index(root))

    assert len(block) <= MAX_BLOCK_CHARS + 600
