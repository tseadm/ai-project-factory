"""Индекс проекта: файлы, объявления и связи по импортам (L51).

Контекст исполнителя был снапшотом «40 файлов × 80 строк»: 3200 строк обрывков
чужих файлов, из которых файл САМОЙ задачи показывался только первыми 80
строками. Модель видела много нерелевантного и мало нужного: если файл задачи
длиннее 80 строк, она не знала его продолжения и переписывала его вслепую.

Индекс даёт то же знание о проекте на порядок дешевле:
  * карта всех файлов с числом строк;
  * объявления каждого модуля (`def`, `class`, константы) — что где лежит;
  * связи по импортам: кто что импортирует и какие имена берёт, кто импортирует
    этот модуль.

Полное содержимое получают только файлы задачи — целиком, а не первые 80 строк.
Так объём контекста перестаёт расти вместе с проектом: 40 чужих файлов
описываются десятком строк объявлений вместо тысяч строк кода.
"""

from __future__ import annotations

import ast
import os
import posixpath
import re
from collections.abc import Iterable, Sequence
from dataclasses import dataclass, field
from pathlib import Path

# Каталоги, которые не являются кодом продукта.
SKIP_DIRS = frozenset({
    ".git", ".hg", ".svn", "node_modules", "__pycache__", ".venv", "venv",
    ".pytest_cache", ".mypy_cache", ".ruff_cache", "dist", "build", ".next",
    "data", ".idea", ".vscode", "htmlcov", ".expo", "android", "ios",
})

# Служебные файлы фабрики: продукта они не описывают, а в промпте уже переданы
# отдельными блоками (макет — design_block, статусы — компактной сводкой).
SKIP_NAMES = frozenset({
    "state.json", "design.json", "figma.json", "design-preview.html",
    "pitch.json", "pitch.md", "README.md",
})

PY_SUFFIXES = frozenset({".py"})
JS_SUFFIXES = frozenset({".js", ".jsx", ".ts", ".tsx", ".mjs", ".cjs"})
# Что вообще показываем в карте файлов (текст продукта, а не бинарь/картинка).
MAP_SUFFIXES = (
    PY_SUFFIXES | JS_SUFFIXES
    | frozenset({".html", ".css", ".json", ".toml", ".txt", ".yml", ".yaml", ".sql", ".md"})
)

MAX_INDEX_FILES = 200
MAX_SYMBOLS_PER_MODULE = 12
MAX_SIGNATURE_CHARS = 60
MAX_IMPORTERS = 6
MAX_EDGE_NAMES = 6
MAX_MAP_FILES = 60
MAX_BLOCK_CHARS = 6000
# Доля бюджета карты, которую занимает список файлов. Список — оглавление, а не
# содержание: объявления модулей важнее, и при тесном бюджете режется он.
MAP_SHARE = 0.35
# Сжатая строка модуля, когда полный блок не влез в остаток бюджета.
COMPACT_MODULE_CHARS = 240

# Полное содержимое файлов задачи (а не первые 80 строк, как раньше).
FOCUS_FILE_CHARS = 12000
FOCUS_MAX_CHARS = 20000
MAX_FOCUS_FILES = 5

# Подбор «соседних» файлов по словам задачи, когда test_spec не назвал файлов.
MIN_TOKEN_LEN = 4
MAX_QUERY_TOKENS = 60
RELATED_LIMIT = 4
RELATED_MIN_SCORE = 3
# Слова, которые совпадают почти с любым файлом и только съедают слоты фокуса.
STOP_TOKENS = frozenset({
    "test", "tests", "file", "files", "html", "json", "python", "pytest", "ruff",
    "should", "must", "true", "false", "none", "return", "self", "http", "https",
    "that", "this", "with", "code", "full",
})

_JS_IMPORT_FROM = re.compile(r"""\bfrom\s*['"]([^'"]+)['"]""")
_JS_IMPORT_BARE = re.compile(r"""\bimport\s*['"]([^'"]+)['"]""")
_JS_REQUIRE = re.compile(r"""\brequire\(\s*['"]([^'"]+)['"]\s*\)""")
_JS_DYNAMIC = re.compile(r"""\bimport\(\s*['"]([^'"]+)['"]\s*\)""")
_JS_SYMBOL_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("def", re.compile(
        r"^\s*(?:export\s+(?:default\s+)?)?(?:async\s+)?function\s+([A-Za-z_$][\w$]*)",
        re.M,
    )),
    ("class", re.compile(
        r"^\s*(?:export\s+(?:default\s+)?)?class\s+([A-Za-z_$][\w$]*)", re.M,
    )),
    ("const", re.compile(
        r"^\s*export\s+(?:const|let|var)\s+([A-Za-z_$][\w$]*)", re.M,
    )),
    ("const", re.compile(
        r"^\s*exports\.([A-Za-z_$][\w$]*)\s*=", re.M,
    )),
)
_JS_SUFFIXES_ORDER = ("", ".js", ".ts", ".jsx", ".tsx", ".mjs", ".cjs")
_TOKEN_RE = re.compile(r"[A-Za-z_][A-Za-z0-9_]{3,}")


@dataclass(frozen=True)
class ModuleSymbol:
    """Объявление верхнего уровня: `def`/`class`/константа."""

    name: str
    kind: str
    signature: str = ""

    def line(self) -> str:
        if self.kind == "def":
            return f"def {self.name}({self.signature})" if self.signature else f"def {self.name}()"
        if self.kind == "class":
            return f"class {self.name}"
        return self.name


@dataclass(frozen=True)
class ImportEdge:
    """Связь модуля с другим модулем проекта: путь цели + взятые имена."""

    target: str
    names: tuple[str, ...] = ()


@dataclass
class ModuleInfo:
    """Модуль (или просто файл) проекта в индексе."""

    path: str
    lines: int = 0
    symbols: list[ModuleSymbol] = field(default_factory=list)
    imports: list[ImportEdge] = field(default_factory=list)
    imported_by: list[str] = field(default_factory=list)


# ---------------------------------------------------------------- файлы проекта


def project_files(root: Path, limit: int = MAX_INDEX_FILES) -> list[str]:
    """Текстовые файлы продукта (без вендоров, кэшей, каталогов фабрики)."""
    files: list[str] = []
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = sorted(d for d in dirnames if d not in SKIP_DIRS)
        for name in sorted(filenames):
            if name in SKIP_NAMES:
                continue
            if Path(name).suffix.lower() not in MAP_SUFFIXES:
                continue
            files.append(Path(dirpath, name).relative_to(root).as_posix())
            if len(files) >= limit:
                return sorted(files)
    return sorted(files)


def _line_count(text: str) -> int:
    return text.count("\n") + (1 if text and not text.endswith("\n") else 0)


# ---------------------------------------------------------------- Python


def _py_signature(node: ast.FunctionDef | ast.AsyncFunctionDef) -> str:
    try:
        args = ast.unparse(node.args)
    except Exception:  # noqa: BLE001 — подпись не стоит падения индекса
        return ""
    args = " ".join(args.split())
    if len(args) > MAX_SIGNATURE_CHARS:
        args = args[:MAX_SIGNATURE_CHARS - 1] + "…"
    return args


def py_symbols(tree: ast.Module) -> list[ModuleSymbol]:
    """Объявления верхнего уровня Python-модуля: функции, классы, константы."""
    defs: list[ModuleSymbol] = []
    consts: list[ModuleSymbol] = []
    for node in tree.body:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            defs.append(ModuleSymbol(node.name, "def", _py_signature(node)))
        elif isinstance(node, ast.ClassDef):
            defs.append(ModuleSymbol(node.name, "class"))
        elif isinstance(node, ast.Assign):
            for target in node.targets:
                if isinstance(target, ast.Name) and not target.id.startswith("__"):
                    consts.append(ModuleSymbol(target.id, "const"))
        elif isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Name):
            if not node.target.id.startswith("__"):
                consts.append(ModuleSymbol(node.target.id, "const"))
    seen: set[str] = set()
    out: list[ModuleSymbol] = []
    for item in [*defs, *consts]:
        if item.name in seen:
            continue
        seen.add(item.name)
        out.append(item)
    return out


def module_dotted(rel: str) -> str:
    """`src/app/main.py` -> `app.main`, `app/__init__.py` -> `app`."""
    path = rel
    if path.startswith("src/"):
        path = path[4:]
    stem = path.rsplit(".", 1)[0]
    parts = [p for p in stem.split("/") if p]
    if parts and parts[-1] == "__init__":
        parts = parts[:-1]
    return ".".join(parts)


def _package_parts(rel: str, dotted: str) -> list[str]:
    parts = dotted.split(".") if dotted else []
    if rel.endswith("__init__.py"):
        return parts
    return parts[:-1]


def _py_edges(
    tree: ast.Module, rel: str, mods: dict[str, str],
) -> list[ImportEdge]:
    """Связи Python-модуля с другими модулями продукта (внешние пакеты — мимо)."""
    dotted = module_dotted(rel)
    package = _package_parts(rel, dotted)
    edges: dict[str, tuple[list[str], bool]] = {}

    def add(target: str, name: str, *, is_module: bool) -> None:
        if target == rel:
            return
        names, was_module = edges.setdefault(target, ([], False))
        if name and not is_module:
            if name not in names:
                names.append(name)
        elif is_module:
            edges[target] = (names, True)

    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom):
            # Абсолютный импорт (`from app.db import X`) считается от корня
            # проекта, относительный (`from .models import X`) — от пакета файла.
            base_parts: list[str] = []
            if node.level:
                drop = node.level - 1
                base_parts = package[: max(len(package) - drop, 0)]
            base = ".".join([*base_parts, *([node.module] if node.module else [])])
            for alias in node.names:
                if alias.name == "*":
                    continue
                sub = f"{base}.{alias.name}" if base else alias.name
                if sub in mods:
                    add(mods[sub], "", is_module=True)
                elif base in mods:
                    add(mods[base], alias.name, is_module=False)
        elif isinstance(node, ast.Import):
            for alias in node.names:
                if alias.name in mods:
                    add(mods[alias.name], "", is_module=True)
    return [
        ImportEdge(target, tuple(names[:MAX_EDGE_NAMES]))
        for target, (names, _) in sorted(edges.items())
    ]


def _py_module(
    rel: str, text: str, mods: dict[str, str],
) -> tuple[list[ModuleSymbol], list[ImportEdge]]:
    try:
        tree = ast.parse(text)
    except (SyntaxError, ValueError):
        return [], []
    return py_symbols(tree), _py_edges(tree, rel, mods)


# ---------------------------------------------------------------- JS/TS


def js_symbols(text: str) -> list[ModuleSymbol]:
    """Объявления JS/TS: exported-функции/классы/константы и `function foo`."""
    seen: set[str] = set()
    out: list[ModuleSymbol] = []
    for kind, pattern in _JS_SYMBOL_PATTERNS:
        for name in pattern.findall(text):
            if name in seen:
                continue
            seen.add(name)
            out.append(ModuleSymbol(name, kind))
            if len(out) >= MAX_SYMBOLS_PER_MODULE:
                return out
    return out


def _js_specifiers(text: str) -> list[str]:
    found: list[str] = []
    for pattern in (_JS_IMPORT_FROM, _JS_IMPORT_BARE, _JS_REQUIRE, _JS_DYNAMIC):
        for spec in pattern.findall(text):
            if spec not in found:
                found.append(spec)
    return found


def _js_target(spec: str, rel: str, files: set[str]) -> str | None:
    """Относительный импорт JS -> путь файла проекта (пакеты npm не наши)."""
    if not spec.startswith("."):
        return None
    base = posixpath.normpath(posixpath.join(posixpath.dirname(rel), spec))
    candidates = [base + suffix for suffix in _JS_SUFFIXES_ORDER]
    candidates += [f"{base}/index{suffix}" for suffix in _JS_SUFFIXES_ORDER]
    for candidate in candidates:
        if candidate in files:
            return candidate
    return None


def _js_module(
    rel: str, text: str, files: set[str],
) -> tuple[list[ModuleSymbol], list[ImportEdge]]:
    edges = []
    for spec in _js_specifiers(text):
        target = _js_target(spec, rel, files)
        if target and target != rel:
            edges.append(ImportEdge(target))
    return js_symbols(text), edges


# ---------------------------------------------------------------- индекс


def build_index(workdir: Path | str) -> list[ModuleInfo]:
    """Индекс проекта: объявления каждого модуля и связи по импортам."""
    root = Path(workdir)
    if not root.is_dir():
        return []
    paths = project_files(root)
    files = set(paths)
    mods: dict[str, str] = {}
    for rel in paths:
        dotted = module_dotted(rel)
        if dotted:
            mods.setdefault(dotted, rel)
    modules: list[ModuleInfo] = []
    for rel in paths:
        try:
            text = (root / rel).read_text(encoding="utf-8", errors="replace")
        except OSError:
            text = ""
        info = ModuleInfo(path=rel, lines=_line_count(text))
        suffix = Path(rel).suffix.lower()
        if suffix in PY_SUFFIXES:
            info.symbols, info.imports = _py_module(rel, text, mods)
        elif suffix in JS_SUFFIXES:
            info.symbols, info.imports = _js_module(rel, text, files)
        modules.append(info)
    by_path = {m.path: m for m in modules}
    for module in modules:
        for edge in module.imports:
            target = by_path.get(edge.target)
            if target is None or target.path == module.path:
                continue
            if module.path not in target.imported_by:
                target.imported_by.append(module.path)
    for module in modules:
        module.imported_by.sort()
    return modules


def _module_lines(module: ModuleInfo) -> list[str]:
    lines = [f"--- {module.path} ({module.lines} строк)"]
    if module.symbols:
        shown = [s.line() for s in module.symbols[:MAX_SYMBOLS_PER_MODULE]]
        tail = len(module.symbols) - len(shown)
        body = ", ".join(shown) + (f" … (+{tail})" if tail > 0 else "")
        lines.append(f"    объявляет: {body}")
    if module.imports:
        edges = [
            f"{e.target}" + (f" ({', '.join(e.names)})" if e.names else "")
            for e in module.imports[:MAX_SYMBOLS_PER_MODULE]
        ]
        lines.append(f"    импортирует: {', '.join(edges)}")
    if module.imported_by:
        users = module.imported_by[:MAX_IMPORTERS]
        more = len(module.imported_by) - len(users)
        lines.append(
            f"    импортируют: {', '.join(users)}" + (f" … (+{more})" if more > 0 else "")
        )
    return lines


def _compact_module(module: ModuleInfo, focus: bool) -> str:
    """Модуль одной строкой: путь, размер и имена объявлений."""
    mark = "★ " if focus else ""
    names = ", ".join(s.name for s in module.symbols[:MAX_SYMBOLS_PER_MODULE])
    line = f"--- {mark}{module.path} ({module.lines} строк)"
    if names:
        line += f": {names}"
    return line[:COMPACT_MODULE_CHARS]


def index_block(
    modules: Sequence[ModuleInfo],
    focus: Iterable[str] = (),
    max_chars: int = MAX_BLOCK_CHARS,
    include_map: bool = True,
) -> str:
    """Текст для промпта: карта файлов + объявления и связи модулей."""
    if not modules:
        return "=== КАРТА ПРОЕКТА ===\n<проект пуст: файлов пока нет>"
    wanted = [p for p in dict.fromkeys(focus) if p]
    focus_set = set(wanted)
    by_path = {m.path: m for m in modules}
    ordered = [by_path[p] for p in wanted if p in by_path]
    ordered += [m for m in modules if m.path not in focus_set]

    parts = [
        "=== КАРТА ПРОЕКТА (объявления и связи вместо полного содержимого) ===",
    ]
    if include_map:
        map_items = [
            f"{m.path} ({m.lines})" for m in sorted(modules, key=lambda m: m.path)
        ][:MAX_MAP_FILES]
        allowance = max(int(max_chars * MAP_SHARE), 200)
        shown: list[str] = []
        used = 0
        for item in map_items:
            if used + len(item) + 2 > allowance:
                break
            shown.append(item)
            used += len(item) + 2
        rest = len(modules) - len(shown)
        parts.append(
            f"Файлы ({len(modules)}): " + ", ".join(shown)
            + (f" … (+{rest})" if rest > 0 else "")
        )
    budget = max_chars - len("\n".join(parts))
    shown = 0
    for module in ordered:
        block = "\n".join(_module_lines(module))
        if module.path in focus_set:
            block = block.replace("--- ", "--- ★ ", 1)
        if len(block) > budget:
            # Модуль задачи важнее полноты его блока: показываем хотя бы имена.
            block = _compact_module(module, module.path in focus_set)
            if len(block) > budget:
                parts.append(f"… ещё {len(ordered) - shown} модулей опущено (лимит)")
                break
        budget -= len(block)
        shown += 1
        parts.append(block)
    return "\n".join(parts)


def relevant_paths(
    modules: Sequence[ModuleInfo], query: str, limit: int = RELATED_LIMIT,
) -> list[str]:
    """Файлы, похожие на текст задачи: по пути и по именам объявлений.

    `test_spec` не всегда называет файлы, который задача правит (например,
    «добавить идемпотентность в создание записи»). Совпадение слова задачи с
    именем модуля или его функцией — дешёвый способ выбрать, что показать
    целиком, вместо «первые 80 строк сорока файлов».
    """
    tokens: list[str] = []
    for token in _TOKEN_RE.findall(query.lower()):
        if len(token) < MIN_TOKEN_LEN or token in STOP_TOKENS or token in tokens:
            continue
        tokens.append(token)
        if len(tokens) >= MAX_QUERY_TOKENS:
            break
    if not tokens:
        return []
    scored: list[tuple[int, str]] = []
    for module in modules:
        if not module.lines:
            continue
        stem = Path(module.path).stem.lower()
        folder = Path(module.path).parent.as_posix().lower()
        hay_symbols = " ".join(s.name.lower() for s in module.symbols)
        score = 0
        for token in tokens:
            # Совпадение с именем файла весомее каталога: иначе `routers`
            # вытягивает в фокус весь каталог роутеров, а не нужный файл.
            if token in stem:
                score += 3
            elif token in folder:
                score += 1
            if token in hay_symbols:
                score += 3
        if score >= RELATED_MIN_SCORE:
            scored.append((score, module.path))
    scored.sort(key=lambda item: (-item[0], item[1]))
    return [path for _, path in scored[:limit]]


def focus_contents_block(
    workdir: Path | str,
    paths: Iterable[str],
    per_file: int = FOCUS_FILE_CHARS,
    max_chars: int = FOCUS_MAX_CHARS,
) -> str:
    """Полное содержимое файлов задачи: правим их, а не сочиняем заново.

    Раньше файл задачи показывался первыми 80 строками (`snapshot(per_file=80)`):
    всё, что ниже, модель не видела и при полной перезаписи теряла. Бюджет
    держится на числе файлов задачи, а не на размере репозитория.
    """
    root = Path(workdir)
    wanted = [p for p in dict.fromkeys(paths) if p]
    if not wanted:
        return ""
    parts: list[str] = []
    budget = max_chars
    kept = 0
    for rel in wanted:
        if kept >= MAX_FOCUS_FILES:
            break
        path = root / rel
        if not path.is_file():
            continue
        try:
            text = path.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        lines = _line_count(text)
        if len(text) > per_file:
            text = (
                text[:per_file]
                + f"\n... (файл обрезан по бюджету: {len(text)} символов > {per_file})"
            )
        if len(text) > budget:
            parts.append(f"--- {rel} ---\n(не поместился в бюджет контекста)")
            break
        budget -= len(text)
        kept += 1
        parts.append(f"--- {rel} ({lines} строк, целиком) ---\n{text}")
    if not parts:
        return ""
    return (
        "=== ФАЙЛЫ ЗАДАЧИ ЦЕЛИКОМ (правь их, сохраняя существующую логику) ===\n"
        + "\n".join(parts)
    )
