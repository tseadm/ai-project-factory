"""Манифест зависимостей продукта: `requirements.txt` по факту импортов (L48).

Фабрика строила сайты, поэтому зависимостей у неё не было вообще: ни планировщик,
ни исполнитель, ни проектный CI не знали слова `requirements.txt` (деплоер искал
файл и, не найдя, подставлял HF_FALLBACK_DEPS). Для приложения это дыра в
приёмке: код импортирует `fastapi`, `sqlalchemy`, `httpx`, а манифеста нет —
и Render (``buildCommand: pip install -r requirements.txt``) собирает сервис,
в котором тесты падают на ImportError, либо падает на сборке.

Здесь три детерминированные вещи, без LLM и без сети:

  * `external_imports` — какие сторонние модули реально импортирует код проекта
    (stdlib, локальные модули и dev-инструменты отбрасываются);
  * `missing_requirements` — какие из них НЕ объявлены в `requirements.txt`
    (сравнение по нормализованному имени и по карте «модуль → дистрибутив»);
  * `autofix_requirements` — дописать недостающие строки с ТОЧНОЙ версией,
    которая стоит в текущем интерпретаторе (версии берутся из установленных
    дистрибутивов, ничего не выдумывается). Не установленный пакет не
    объявляется: он честно попадает в `unresolved`.
"""

from __future__ import annotations

import ast
import logging
import re
import sys
from dataclasses import dataclass, field
from importlib import metadata
from importlib.util import find_spec
from pathlib import Path

logger = logging.getLogger("factory.deps_manifest")

# Каталоги, которые не являются кодом продукта (как в import_audit).
SKIP_DIRS = frozenset({
    ".git", ".hg", ".svn", "node_modules", "__pycache__", ".venv", "venv",
    ".pytest_cache", ".mypy_cache", ".ruff_cache", "dist", "build", ".next",
    "data", ".idea", ".vscode", "htmlcov",
})
MAX_FILES = 400

# Инструменты разработки и приёмки: в манифест продукта не идут (их ставит CI).
DEV_MODULES = frozenset({
    "pytest", "pytest_asyncio", "ruff", "mypy", "flake8", "coverage", "tox",
})

# Модуль импортируется не под тем именем, под которым называется дистрибутив.
MODULE_TO_DIST: dict[str, str] = {
    "PIL": "Pillow",
    "yaml": "PyYAML",
    "bs4": "beautifulsoup4",
    "dateutil": "python-dateutil",
    "jwt": "PyJWT",
    "dotenv": "python-dotenv",
    "sklearn": "scikit-learn",
    "jose": "python-jose",
    "OpenSSL": "pyOpenSSL",
    "Crypto": "pycryptodome",
    "docx": "python-docx",
    "pptx": "python-pptx",
    "fitz": "PyMuPDF",
    "magic": "python-magic",
    "psycopg2": "psycopg2-binary",
    "pydantic_settings": "pydantic-settings",
    "win32com": "pywin32",
    "pkg_resources": "setuptools",
}

# Пространства имён (namespace packages): объявлять их в манифесте бессмысленно.
NAMESPACE_MODULES = frozenset({"google", "zope"})

REQUIREMENTS_FILE = "requirements.txt"
_HEADER = "# Зависимости продукта: собрано фабрикой по импортам (L48).\n"
_REQUIREMENT_NAME = re.compile(r"^\s*([A-Za-z0-9][A-Za-z0-9._-]*)")


def _normalize(name: str) -> str:
    """Имя пакета по PEP 503: `PyYAML` == `pyyaml`, `a_b` == `a-b`."""
    return re.sub(r"[-_.]+", "-", str(name or "").strip().lower())


def stdlib_modules() -> set[str]:
    """Модули стандартной библиотеки (плюс `__future__`)."""
    names = set(getattr(sys, "stdlib_module_names", ()) or ())
    names.update(sys.builtin_module_names)
    names.add("__future__")
    return names


def _py_files(workdir: Path, limit: int = MAX_FILES) -> list[Path]:
    out: list[Path] = []
    try:
        candidates = sorted(workdir.rglob("*.py"))
    except OSError as exc:
        logger.warning("Не удалось прочитать дерево %s: %s", workdir, exc)
        return out
    for path in candidates:
        if any(part in SKIP_DIRS for part in path.relative_to(workdir).parts):
            continue
        out.append(path)
        if len(out) >= limit:
            break
    return out


def local_names(workdir: Path | str) -> set[str]:
    """Модули и пакеты самого продукта (их в манифест писать не нужно)."""
    root = Path(workdir)
    names: set[str] = set()
    if not root.is_dir():
        return names
    try:
        entries = list(root.iterdir())
    except OSError:
        return names
    for entry in entries:
        if entry.name in SKIP_DIRS:
            continue
        if entry.is_dir():
            names.add(entry.name)
        elif entry.suffix == ".py":
            names.add(entry.stem)
    return names


def external_imports(workdir: Path | str) -> dict[str, list[str]]:
    """Сторонние модули, которые импортирует код продукта: модуль -> файлы."""
    root = Path(workdir)
    if not root.is_dir():
        return {}
    stdlib = stdlib_modules()
    local = local_names(root)
    found: dict[str, set[str]] = {}
    for path in _py_files(root):
        try:
            tree = ast.parse(path.read_text(encoding="utf-8", errors="ignore"))
        except (OSError, SyntaxError):
            continue
        rel = path.relative_to(root).as_posix()
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                names = [alias.name for alias in node.names]
            elif isinstance(node, ast.ImportFrom):
                if node.level or not node.module:
                    continue
                names = [node.module]
            else:
                continue
            for name in names:
                top = name.split(".")[0]
                if not top or top in stdlib or top in local:
                    continue
                if top in DEV_MODULES or top in NAMESPACE_MODULES:
                    continue
                found.setdefault(top, set()).add(rel)
    return {name: sorted(files) for name, files in sorted(found.items())}


def distribution_name(module: str) -> str:
    """Имя дистрибутива для модуля (`PIL` -> `Pillow`, `fastapi` -> `fastapi`)."""
    return MODULE_TO_DIST.get(module, module)


def declared_requirements(workdir: Path | str) -> set[str]:
    """Имена пакетов, объявленных в `requirements.txt` (нормализованные)."""
    path = Path(workdir) / REQUIREMENTS_FILE
    if not path.is_file():
        return set()
    try:
        raw = path.read_text(encoding="utf-8", errors="ignore")
    except OSError:
        return set()
    declared: set[str] = set()
    for line in raw.splitlines():
        text = line.split("#", 1)[0].strip()
        if not text or text.startswith("-"):
            continue  # опции pip: -r, -e, --index-url
        match = _REQUIREMENT_NAME.match(text)
        if match:
            declared.add(_normalize(match.group(1)))
    return declared


def missing_requirements(workdir: Path | str) -> list[str]:
    """Сторонние импорты, которых нет в `requirements.txt` (модули, по алфавиту)."""
    declared = declared_requirements(workdir)
    out: list[str] = []
    for module in external_imports(workdir):
        names = {_normalize(module), _normalize(distribution_name(module))}
        if names & declared:
            continue
        out.append(module)
    return sorted(out)


def is_installed(module: str) -> bool:
    """Есть ли модуль в текущем интерпретаторе (без импорта, только поиск)."""
    try:
        return find_spec(module) is not None
    except (ImportError, ValueError, AttributeError):
        return False


def installed_version(module: str) -> str:
    """Версия установленного дистрибутива модуля (пусто, если не найден)."""
    if not is_installed(module):
        return ""
    for name in (distribution_name(module), module):
        try:
            return metadata.version(name)
        except metadata.PackageNotFoundError:
            continue
        except Exception:  # noqa: BLE001 — метаданные вторичны
            continue
    return ""


def not_installed(workdir: Path | str) -> list[str]:
    """Импорты проекта, которых нет в окружении: тесты упадут на ImportError."""
    return sorted(name for name in external_imports(workdir) if not is_installed(name))


@dataclass
class DepsFixResult:
    """Итог синхронизации `requirements.txt` с импортами проекта."""

    added: list[str] = field(default_factory=list)
    unresolved: list[str] = field(default_factory=list)
    created: bool = False

    @property
    def ok(self) -> bool:
        return not self.unresolved

    def note(self) -> str:
        """Короткая запись для журнала задачи."""
        if not self.added and not self.unresolved:
            return ""
        parts: list[str] = []
        if self.added:
            verb = "создан" if self.created else "дополнен"
            parts.append(f"{REQUIREMENTS_FILE} {verb}: {', '.join(self.added)}")
        if self.unresolved:
            parts.append(
                "не объявлены (не установлены в окружении): "
                + ", ".join(self.unresolved)
            )
        return "; ".join(parts)


def autofix_requirements(workdir: Path | str) -> DepsFixResult:
    """Дописать в `requirements.txt` недостающие пакеты с точной версией (L48).

    Детерминированно и без LLM: состав берётся из AST импортов, версии — из
    установленных дистрибутивов. Ничего не выдумывается: пакет, которого нет в
    окружении, остаётся в `unresolved` (и это видно в CI как долг, а не как
    тихо выдуманная версия).
    """
    root = Path(workdir)
    result = DepsFixResult()
    if not root.is_dir():
        return result
    missing = missing_requirements(root)
    if not missing:
        return result
    lines: list[str] = []
    seen: set[str] = set()
    for module in missing:
        dist = distribution_name(module)
        key = _normalize(dist)
        if key in seen:
            continue
        version = installed_version(module)
        if not version:
            result.unresolved.append(module)
            continue
        seen.add(key)
        entry = f"{dist}=={version}"
        lines.append(entry)
        result.added.append(entry)
    if not lines:
        return result
    path = root / REQUIREMENTS_FILE
    try:
        if path.is_file():
            existing = path.read_text(encoding="utf-8", errors="ignore")
            body = existing if existing.endswith("\n") or not existing else existing + "\n"
            path.write_text(body + "\n".join(lines) + "\n", encoding="utf-8")
        else:
            path.write_text(_HEADER + "\n".join(lines) + "\n", encoding="utf-8")
            result.created = True
    except OSError as exc:
        logger.warning("Не удалось обновить %s: %s", path, exc)
        result.added.clear()
        return result
    logger.info(
        "%s: добавлено %d зависимостей (%s)",
        path, len(result.added), ", ".join(result.added[:5]),
    )
    return result


def requirements_block(workdir: Path | str, limit_chars: int = 1200) -> str:
    """Блок промпта исполнителя: чего не хватает в манифесте и в окружении."""
    missing = missing_requirements(workdir)
    absent = [name for name in external_imports(workdir) if not is_installed(name)]
    if not missing and not absent:
        return ""
    files = external_imports(workdir)
    parts: list[str] = ["=== ЗАВИСИМОСТИ ПРОДУКТА (проверено статически) ===\n"]
    if missing:
        rows = "\n".join(
            f"  * {name} ({', '.join(files.get(name, [])[:2])})" for name in missing[:10]
        )
        parts.append(
            "Эти сторонние пакеты импортируются кодом, но НЕ объявлены в "
            f"{REQUIREMENTS_FILE} — деплой их не установит, тесты упадут:\n"
            f"{rows}\n"
            "Правило: каждый сторонний пакет объявляй одной строкой "
            f"`name==version` в {REQUIREMENTS_FILE}, без диапазонов и без пробелов "
            "вокруг `==`. Стандартная библиотека и модули самого продукта в "
            "манифест не пишутся; pytest/ruff — инструменты приёмки, их тоже нет "
            "в манифесте.\n"
        )
    if absent:
        rows = ", ".join(absent[:10])
        parts.append(
            "НЕ УСТАНОВЛЕНЫ в окружении фабрики (тесты упадут на ImportError): "
            f"{rows}. Используй библиотеки, которые уже доступны, а не эти.\n"
        )
    return "".join(parts)[:limit_chars]
