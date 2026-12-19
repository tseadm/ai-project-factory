"""Контракты между задачами плана (lever 5).

Дефект класса «задачи не договорились»: T2 создаёт `app/db.py`, T5 проверяет
`app/db.py` в своём test_spec, но НЕ зависит от T2 — и падает при прогоне,
потому что файла ещё нет. Или одна задача называет таблицу `tasks`, другая
`task_items`. LLM-критик такое пропускает: каждая задача по отдельности
выглядит разумно.

Здесь — две детерминированные проверки:

1. `dependency_gaps(graph)` — если задача ссылается на файл, который в плане
   впервые упомянут другой задачей, то она обязана (транзитивно) от неё
   зависеть: иначе исполнитель может запустить её раньше создателя файла.
2. `missing_contract_files(graph, workdir)` — файлы, объявленные в
   `TaskGraph.contracts`, обязаны существовать в проекте к моменту приёмки.
"""

from __future__ import annotations

import re
from pathlib import Path

from factory.domain.task import Task, TaskGraph

# Путь к файлу с расширением (app/db.py, index.html, tests/test_x.py).
FILE_REF = re.compile(
    r"[A-Za-z0-9_][A-Za-z0-9_./-]*\."
    r"(?:py|js|mjs|cjs|ts|tsx|jsx|html|css|scss|json|ya?ml|toml|sql|md|txt|cfg|ini|sh|env)\b"
)

# Заголовок задачи-авто-фикса: так называет их autofix.fix_tasks_from_report().
_FIX_TITLE = re.compile(r"^Авто-фикс\s*\(раунд\s*\d+\)", re.IGNORECASE)

_SKIP_DIRS = frozenset({
    ".git", ".venv", "venv", "env", "node_modules", "__pycache__",
    ".pytest_cache", ".ruff_cache", "dist", "build",
})


def _paths_in(text: str) -> set[str]:
    """Файлы, упомянутые в строке (нормализованные пути)."""
    out: set[str] = set()
    for raw in FILE_REF.findall(str(text or "")):
        path = raw.strip("./")
        if path and "/" not in path.rsplit("/", 1)[-1]:
            out.add(path)
    return out


def task_files(task: Task) -> set[str]:
    """Файлы, которые задача упоминает в своей объективной проверке (test_spec)."""
    return _paths_in(task.test_spec)


def is_fix_task(task: Task) -> bool:
    """Задача-авто-фикс (не из плана) — контрактов плана не образует.

    Инцидент real-10: восемь задач-фиксов унаследовали `test_spec` задачи,
    которую чинят («python -m pytest -q tests/test_auth.py»), но остались с
    `depends_on=[]` — и каждая давала «разрыв контракта» с этой же задачей
    (10 фантомных разрывов, contracts 0.62). Ребро `depends_on` здесь не
    только бессмысленно (фикс правит ровно её файл), но и смертельно: цель
    фикса обычно в статусе `failed`, а `Task.is_ready()` признаёт только
    `done` — планировщик встал бы намертво. Графы, сохранённые до появления
    поля `Task.fixes`, узнаём по заголовку.
    """
    if (getattr(task, "fixes", "") or "").strip():
        return True
    return bool(_FIX_TITLE.match((task.title or "").strip()))


def _ancestors(graph: TaskGraph) -> dict[str, set[str]]:
    """Транзитивные зависимости каждой задачи."""
    deps = {t.task_id: set(t.depends_on) for t in graph.tasks}
    cache: dict[str, set[str]] = {}

    def walk(tid: str, seen: frozenset[str] = frozenset()) -> set[str]:
        if tid in cache:
            return cache[tid]
        out: set[str] = set()
        for dep in deps.get(tid, ()):
            if dep in seen:
                continue
            out.add(dep)
            out |= walk(dep, seen | {dep})
        cache[tid] = out
        return out

    for t in graph.tasks:
        walk(t.task_id)
    return cache


def dependency_gaps(graph: TaskGraph | None) -> list[tuple[str, str, str]]:
    """(задача-потребитель, задача-владелец файла, путь) без зависимости.

    Владелец файла — первая по порядку задача плана, упомянувшая его в
    test_spec: именно она создаёт файл, остальные его проверяют/используют.
    Задачи-авто-фиксы (`is_fix_task`) в анализ не входят: ни как потребители,
    ни как владельцы файлов — они чинят уже написанное, а не строят продукт.
    """
    if graph is None:
        return []
    first_owner: dict[str, str] = {}
    gaps: list[tuple[str, str, str]] = []
    deps = _ancestors(graph)
    for task in graph.tasks:
        if is_fix_task(task):
            continue
        for path in sorted(task_files(task)):
            owner = first_owner.get(path)
            if owner is None:
                first_owner[path] = task.task_id
                continue
            if owner == task.task_id:
                continue
            if owner not in deps.get(task.task_id, set()):
                gaps.append((task.task_id, owner, path))
    return gaps


def repair_dependencies(
    graph: TaskGraph | None, max_passes: int = 4,
) -> tuple[TaskGraph | None, list[str]]:
    """Достроить `depends_on` по файловым контрактам (детерминированно).

    LLM-архитектор стабильно забывает зависимость: задача проверяет
    `app/main.py`, который создаёт другая задача, и падает при исполнении
    (real-10: совет три раунда не смог дописать три ребра и ушёл в эскалацию,
    хотя план был годный). Порядок здесь выводится из факта «кто первый создал
    файл», а не из мнения модели; ребро, замыкающее цикл, не добавляется.

    Возвращает (исправленный граф, список добавленных рёбер для аудита).
    """
    if graph is None:
        return None, []
    out = graph.model_copy(deep=True)
    added: list[str] = []
    for _ in range(max_passes):
        gaps = dependency_gaps(out)
        if not gaps:
            break
        deps = _ancestors(out)
        tasks = {t.task_id: t for t in out.tasks}
        fixed = False
        for consumer, owner, path in gaps:
            if owner in deps.get(consumer, set()):
                continue
            if consumer in deps.get(owner, set()):
                continue  # ребро замкнуло бы цикл — план станет невалидным
            task = tasks.get(consumer)
            if task is None or owner in task.depends_on:
                continue
            task.depends_on = [*task.depends_on, owner]
            added.append(f"{consumer} <- {owner} ({path})")
            fixed = True
        if not fixed:
            break
    return out, added


def contract_feedback(graph: TaskGraph | None) -> str:
    """Текст замечаний по контрактам (пусто = замечаний нет)."""
    gaps = dependency_gaps(graph)
    if not gaps:
        return ""
    width = max(len(g[0]) for g in gaps)
    lines = "\n".join(
        f" - {consumer:<{width}} использует {path}, но не зависит от {owner} "
        f"(файл появляется только в {owner})"
        for consumer, owner, path in gaps[:8]
    )
    return (
        "НАРУШЕНЫ КОНТРАКТЫ МЕЖДУ ЗАДАЧАМИ (добавь depends_on и опиши файл "
        "в contracts):\n" + lines
    )


def declared_files(contracts: list[str] | None) -> list[str]:
    """Файлы, объявленные в контрактах плана."""
    out: list[str] = []
    seen: set[str] = set()
    for line in contracts or []:
        for path in sorted(_paths_in(line)):
            if path not in seen:
                seen.add(path)
                out.append(path)
    return out


def missing_contract_files(graph: TaskGraph | None, workdir: str | Path) -> list[str]:
    """Объявленные в contracts файлы, которых нет в проекте."""
    if graph is None:
        return []
    root = Path(workdir)
    missing: list[str] = []
    for path in declared_files(graph.contracts):
        if any(part in _SKIP_DIRS for part in Path(path).parts):
            continue
        if not (root / path).exists():
            missing.append(path)
    return missing
