"""Манифест зависимостей JS/TS-продукта: `package.json` по факту импортов (L49).

L48 закрыл честность зависимостей для Python (`requirements.txt`), но мобильное
приложение на React Native/Expo — это `npm`-проект. Здесь та же логика без сети
и без установок:

  * статически собираем сторонние импорты (`import ... from`, `require()`,
    динамический `import()`) из `.js/.mjs/.cjs/.jsx/.ts/.tsx`;
  * отбрасываем относительные пути, алиасы (`@/`, `~/`), встроенные модули Node
    (`node:fs`, `fs/promises`) и локальные модули самого продукта;
  * сверяем с `dependencies`/`devDependencies`/`peerDependencies`;
  * недостающее называем по именам — имена и версии объявляет исполнитель
    (версию в `package.json` фабрика не выдумывает: её неоткуда знать без сети).

Версии в `npm` не подставляются намеренно: `npm view` требует сети, а выдуманная
версия означает нерабочую установку на CI. Проверка `npm_deps` в проектном CI
краснеет ПЕРЕЧНЕМ пакетов, а не молчанием.
"""

from __future__ import annotations

import json
import logging
import re
from pathlib import Path

logger = logging.getLogger(__name__)

PACKAGE_FILE = "package.json"

# Каталоги, которые не являются кодом продукта.
SKIP_DIRS = frozenset({
    "node_modules", ".git", ".hg", ".svn", "dist", "build", ".expo", ".next",
    "coverage", "__pycache__", ".venv", "venv", ".pytest_cache", "ios", "android",
})

MAX_FILES = 400
JS_SUFFIXES = (".js", ".mjs", ".cjs", ".jsx", ".ts", ".tsx", ".mts", ".cts")

# Встроенные модули Node: не требуют объявления в package.json.
NODE_BUILTINS = frozenset({
    "assert", "async_hooks", "buffer", "child_process", "cluster", "console",
    "constants", "crypto", "dgram", "diagnostics_channel", "dns", "domain",
    "events", "fs", "http", "http2", "https", "inspector", "module", "net", "os",
    "path", "perf_hooks", "process", "punycode", "querystring", "readline",
    "repl", "stream", "string_decoder", "telemetry", "timers", "tls", "trace_events",
    "tty", "url", "util", "v8", "vm", "wasi", "worker_threads", "zlib",
})

# Алиасы путей проекта (Expo/RN/Metro, TypeScript baseUrl): не пакеты.
LOCAL_ALIASES = ("@/", "~/", "src/", "app/", "components/")

_IMPORT_RE = re.compile(
    r"""(?:from|require\s*\(|import\s*\(|jest\.requireActual\s*\()\s*['"]([^'"\n]+)['"]"""
    r"""|^\s*import\s+['"]([^'"\n]+)['"]""",
    re.M,
)


def js_files(workdir: Path | str, limit: int = MAX_FILES) -> list[Path]:
    """JS/TS-файлы продукта, включая тесты (без `node_modules` и нативных каталогов).

    Тесты входят намеренно: `@testing-library/react-native` и `jest-expo`
    импортируются только в них, а объявлены всё равно обязаны быть — иначе
    `npm ci` на CI поставит проект без тестовой библиотеки.
    """
    root = Path(workdir)
    if not root.is_dir():
        return []
    out: list[Path] = []
    try:
        for path in sorted(root.rglob("*")):
            if len(out) >= limit:
                break
            if not path.is_file() or path.suffix.lower() not in JS_SUFFIXES:
                continue
            parts = path.relative_to(root).parts
            if any(part in SKIP_DIRS for part in parts):
                continue
            out.append(path)
    except OSError as exc:
        logger.warning("Обход JS-файлов не выполнен: %s", exc)
    return out


def local_js_names(workdir: Path | str) -> set[str]:
    """Модули самого продукта: пакеты `src/`, каталоги корня и файлы рядом."""
    root = Path(workdir)
    names: set[str] = set()
    if not root.is_dir():
        return names
    try:
        for child in root.iterdir():
            if child.name in SKIP_DIRS or child.name.startswith("."):
                continue
            if child.is_dir():
                names.add(child.name)
            elif child.suffix.lower() in JS_SUFFIXES:
                names.add(child.stem)
        for base in ("src", "app", "lib", "components", "screens"):
            folder = root / base
            if folder.is_dir():
                names.add(base)
                for child in folder.iterdir():
                    if child.is_dir():
                        names.add(child.name)
                    elif child.suffix.lower() in JS_SUFFIXES:
                        names.add(child.stem)
    except OSError as exc:
        logger.warning("Список локальных JS-модулей не собран: %s", exc)
    return names


def _package_of(specifier: str) -> str | None:
    """Имя пакета из спецификатора импорта (`None` — импорт не сторонний)."""
    spec = (specifier or "").strip()
    if not spec or spec.startswith((".", "/", "http:", "https:", "data:")):
        return None
    if spec.startswith("node:"):
        return None
    if spec.startswith(LOCAL_ALIASES):
        return None
    if spec.startswith("@"):
        parts = spec.split("/")
        if len(parts) < 2 or not parts[1]:
            return None
        return f"{parts[0]}/{parts[1]}"
    base = spec.split("/")[0]
    if base in NODE_BUILTINS:
        return None
    return base or None


def external_js_imports(workdir: Path | str) -> dict[str, list[str]]:
    """Сторонние пакеты, которые реально импортирует код продукта."""
    root = Path(workdir)
    local = local_js_names(root)
    found: dict[str, list[str]] = {}
    for path in js_files(root):
        try:
            text = path.read_text(encoding="utf-8", errors="replace")
        except OSError as exc:
            logger.warning("Файл %s не читается: %s", path.name, exc)
            continue
        for match in _IMPORT_RE.finditer(text):
            spec = match.group(1) or match.group(2) or ""
            package = _package_of(spec)
            if package is None or package in local:
                # Локальный модуль (`src/db`, `components/Button`) — не пакет.
                # `local` содержит только префиксы первого уровня, поэтому
                # `react-native` в него не попадёт.
                continue
            found.setdefault(package, []).append(
                f"{path.relative_to(root).as_posix()}: {spec}"
            )
    return found


def read_package_json(workdir: Path | str) -> dict:
    """Содержимое `package.json` (пустой словарь, если файла нет или он битый)."""
    path = Path(workdir) / PACKAGE_FILE
    if not path.is_file():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        logger.warning("%s не читается: %s", PACKAGE_FILE, exc)
        return {}
    return data if isinstance(data, dict) else {}


def declared_packages(workdir: Path | str) -> set[str]:
    """Пакеты, объявленные в `package.json` (dependencies и devDependencies)."""
    data = read_package_json(workdir)
    names: set[str] = set()
    for section in ("dependencies", "devDependencies", "peerDependencies",
                    "optionalDependencies"):
        block = data.get(section)
        if isinstance(block, dict):
            names.update(str(key) for key in block)
    return names


def missing_packages(workdir: Path | str) -> list[str]:
    """Импортируемые, но не объявленные в `package.json` пакеты (по алфавиту)."""
    used = external_js_imports(workdir)
    declared = declared_packages(workdir)
    return sorted(name for name in used if name not in declared)


def package_json_block(workdir: Path | str, limit_chars: int = 1200) -> str:
    """Подсказка исполнителю: чего не хватает в `package.json` (L49)."""
    missing = missing_packages(workdir)
    if not missing:
        return ""
    lines = []
    for name in missing[:15]:
        lines.append(f"  * {name}")
    body = "\n".join(lines)
    text = (
        f"НЕ ОБЪЯВЛЕНЫ В {PACKAGE_FILE} (код их импортирует, а манифест молчит):\n"
        f"{body}\n"
        "Исправление: добавь каждый пакет в `package.json` с ТОЧНОЙ версией "
        "(`\"react-native\": \"0.76.5\"`) — библиотеки в `dependencies`, "
        "CLI-утилиты (`jest`, `typescript`, `@testing-library/*`, `jest-expo`) в "
        "`devDependencies`; либо убери импорт. Версию не выдумывай: если пакет "
        "неизвестен, не используй его.\n"
    )
    return text[:limit_chars]
