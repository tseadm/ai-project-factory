"""Статический аудит импортов продукта: имена, которых нет в локальных модулях (L39).

Живой прогон real-11 (T8): `app/routers/appointments.py` импортировал
`IdempotencyKey` из `app.models`, а такого класса в модуле не было. Модель
узнавала об этом только из текста упавшего pytest, то есть на последней
попытке, и трижды не успевала добавить имя. Дешёвая детерминированная подсказка
в первом же промпте ломает этот круг: имена импортов сверяются с тем, что
локальный модуль реально объявляет.
"""

from __future__ import annotations

import ast
from pathlib import Path

# Каталоги, которые не являются кодом продукта.
SKIP_DIRS = frozenset({
    ".git", ".hg", ".svn", "node_modules", "__pycache__", ".venv", "venv",
    ".pytest_cache", ".mypy_cache", ".ruff_cache", "dist", "build", ".next",
    "data", ".idea", ".vscode", "htmlcov",
})
MAX_FILES = 300
MAX_GAPS = 12
MAX_BLOCK_CHARS = 700


def _py_files(workdir: Path, limit: int = MAX_FILES) -> list[Path]:
    """Python-файлы продукта (без вендоров, кэшей и каталогов фабрики)."""
    out: list[Path] = []
    for path in sorted(workdir.rglob("*.py")):
        # Смотрим только путь ВНУТРИ проекта: рабочая копия может лежать в
        # `data/real/projects/...`, и проверка по абсолютным частям выкинула бы
        # вообще всё (живой прогон L39: аудит вернул 0 пробелов на битом импорте).
        if any(part in SKIP_DIRS for part in path.relative_to(workdir).parts):
            continue
        out.append(path)
        if len(out) >= limit:
            break
    return out


def top_level_names(tree: ast.Module) -> set[str] | None:
    """Имена, которые модуль объявляет.

    `None` — модуль слишком динамичный (`from x import *`): про него ничего
    утверждать нельзя, и подсказка по нему не строится.
    """
    names: set[str] = set()
    star = False

    def visit(statements: list[ast.stmt]) -> None:
        nonlocal star
        for node in statements:
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                names.add(node.name)
                continue
            if isinstance(node, ast.Assign):
                for target in node.targets:
                    names.update(
                        n.id for n in ast.walk(target) if isinstance(n, ast.Name)
                    )
                continue
            if isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Name):
                names.add(node.target.id)
                continue
            if isinstance(node, (ast.Import, ast.ImportFrom)):
                for alias in node.names:
                    if alias.name == "*":
                        star = True
                        continue
                    names.add(alias.asname or alias.name.split(".")[0])
                continue
            # Объявления внутри if/try/with/for — тоже существуют: заходим внутрь,
            # но НЕ в тела функций/классов (там локальные переменные, а не API).
            for field in ("body", "orelse", "finalbody"):
                block = getattr(node, field, None)
                if isinstance(block, list) and block and isinstance(block[0], ast.stmt):
                    visit(block)
            for handler in getattr(node, "handlers", None) or []:
                visit(handler.body)

    visit(tree.body)
    return None if star else names


def _iter_imports(node: ast.AST):
    """`from ... import ...` верхнего уровня и внутри функций, но не в try/if.

    Импорты под `try/except ImportError` и `if TYPE_CHECKING:` опциональны —
    ругаться на них нельзя.
    """
    guarded: tuple[type[ast.AST], ...] = (ast.If, ast.Try)
    try_star = getattr(ast, "TryStar", None)
    if try_star is not None:
        guarded = (*guarded, try_star)
    for child in ast.iter_child_nodes(node):
        if isinstance(child, guarded):
            continue
        if isinstance(child, ast.ImportFrom):
            yield child
        yield from _iter_imports(child)


def _module_file(root: Path, module: str) -> Path | None:
    """Файл локального модуля (`app.models` -> `app/models.py` или `__init__.py`)."""
    base = root.joinpath(*module.split("."))
    for candidate in (base.with_suffix(".py"), base / "__init__.py"):
        if candidate.is_file():
            return candidate
    return None


def _declared(path: Path, cache: dict[Path, set[str] | None]) -> set[str] | None:
    """Объявленные имена файла модуля (`None` — модуль с `import *`)."""
    if path not in cache:
        try:
            cache[path] = top_level_names(
                ast.parse(path.read_text(encoding="utf-8", errors="ignore"))
            )
        except (OSError, SyntaxError):
            cache[path] = None
    return cache[path]


def missing_imports(workdir: Path | str, limit: int = MAX_GAPS) -> list[str]:
    """Импорты локальных модулей, которых в этих модулях нет.

    Возвращает строки вида `app/routers/appointments.py -> IdempotencyKey (нет в app.models)`.
    Внешние пакеты, относительные импорты и подмодули не считаются пробелами.
    """
    root = Path(workdir)
    if not root.is_dir():
        return []
    cache: dict[Path, set[str] | None] = {}
    gaps: list[str] = []
    seen: set[str] = set()
    for path in _py_files(root):
        try:
            tree = ast.parse(path.read_text(encoding="utf-8", errors="ignore"))
        except (OSError, SyntaxError):
            continue
        for node in _iter_imports(tree):
            if node.level or not node.module:
                continue
            module_path = _module_file(root, node.module)
            if module_path is None:
                continue  # внешняя зависимость, а не модуль продукта
            names = _declared(module_path, cache)
            if names is None:
                continue  # модуль с `import *` — утверждать нечего
            for alias in node.names:
                name = alias.name
                if name == "*" or name in names:
                    continue
                if _module_file(root, f"{node.module}.{name}") is not None:
                    continue
                rel = path.relative_to(root).as_posix()
                gap = f"{rel} -> {name} (нет в {node.module})"
                if gap in seen:
                    continue
                seen.add(gap)
                gaps.append(gap)
                if len(gaps) >= limit:
                    return gaps
    return gaps


def import_gaps_block(workdir: Path | str, limit_chars: int = MAX_BLOCK_CHARS) -> str:
    """Готовый блок промпта про отсутствующие имена (пусто, если всё чисто)."""
    gaps = missing_imports(workdir)
    if not gaps:
        return ""
    body = "\n".join(f"  * {gap}" for gap in gaps)
    text = (
        "=== ОТСУТСТВУЮЩИЕ ИМЕНА В ИМПОРТАХ (проверено статически) ===\n"
        "Код импортирует имена, которых в локальных модулях нет — тесты упадут "
        "на ImportError. Объяви их в указанном модуле (class/def/переменная) или "
        "убери импорт, иначе задача не пройдёт:\n"
        f"{body}\n"
    )
    return text[:limit_chars]
