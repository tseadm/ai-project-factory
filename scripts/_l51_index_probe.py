"""L51: замер контекста исполнителя — снапшот 40×80 против карты проекта.

Читает реальный проект (`data/real/projects/real-11`), берёт типовую задачу
фабрики и считает, сколько символов занимает контекст в старом и новом виде:
что видит модель про проект и про файлы самой задачи.
"""

from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from factory.services.git_service import GitService  # noqa: E402
from factory.services.symbol_index import (  # noqa: E402
    build_index,
    focus_contents_block,
    index_block,
    relevant_paths,
)

PROJECT = Path(__file__).resolve().parents[1] / "data/real/projects/real-11"
TITLE = "Идемпотентность записи и журнал аудита"
DESCRIPTION = (
    "POST /appointments с заголовком Idempotency-Key не создаёт дубль записи: "
    "повторный запрос возвращает ту же запись. Каждое изменение пишется в AuditLog."
)
TEST_SPEC = (
    "python -m pytest -q tests/test_integrations.py && test -f app/routers/appointments.py"
)


def main() -> None:
    print(f"задача: {TITLE}")
    git = GitService(PROJECT)
    focus = [
        p for p in ("app/routers/appointments.py", "tests/test_integrations.py")
        if (PROJECT / p).is_file()
    ]
    snapshot = git.snapshot(max_files=40, per_file=80, focus=focus)
    shown = sum(len(git.show_file(p, 80)) for p in focus)
    print(f"\nснапшот 40×80: {len(snapshot)} символов; файлы задачи видны как {shown} символов")
    for path in focus:
        full = (PROJECT / path).read_text(encoding="utf-8", errors="replace")
        print(f"  {path}: всего {len(full)} символов, в снапшот попало {len(git.show_file(path, 80))}")

    modules = build_index(PROJECT)
    related = relevant_paths(modules, f"{TITLE} {DESCRIPTION} {TEST_SPEC}")
    target = list(dict.fromkeys([*focus, *related]))
    index = index_block(modules, focus=target)
    contents = focus_contents_block(PROJECT, target)
    print(f"\nновая карта проекта: {len(index)} символов (модулей: {len(modules)})")
    print(f"полное содержимое файлов задачи ({len(target)}): {len(contents)} символов")
    print(f"  файлы: {target}")
    print(f"итого контекст: {len(index) + len(contents)} символов")
    print(f"карта для пофайлового режима: "
          f"{len(index_block(modules, max_chars=2500, include_map=False))} символов")


if __name__ == "__main__":
    main()
