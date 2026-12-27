"""Связность «скрипт ↔ API» (L93): вызов из JS обязан иметь роут в бэкенде.

L80 и L81 сверили разметку со скриптами. Но у продукта-приложения есть вторая
граница — фронт и бэкенд: `fetch("/api/orders")` в JS — это обещание, что в
Python-коде продукта есть роут `/api/orders`. Пока такой сверки не было, новый
роут мог молча остаться мёртвым, а кнопка — битой.

Здесь та же идея, что в `dom_wiring`, только с другой стороны:

* **вызовы из скриптов** — `fetch`, `axios.get/post`, `XMLHttpRequest.open`;
* **роуты бэкенда** — разбор Python-файлов продукта через `ast`:
  `APIRouter(prefix=…)`, `FastAPI()`, декораторы `@router.get|post|put|patch|delete`,
  у Flask — `@bp.route(…, methods=[…])`;
* **сверка** — путь из JS против пути роута; сегмент `{id}` с обеих сторон
  считается одинаковым, `?query` и `${…}` не мешают.

Отчёт ничего не правит: он отвечает, какие вызовы остались без роута
(`missing`) и какие роуты никто не зовёт (`unused` — не ошибка, а подсказка).
"""

from __future__ import annotations

import ast
import logging
import re
from dataclasses import dataclass
from pathlib import Path

logger = logging.getLogger(__name__)

#: Куда не заходим: зависимости, кэши, служебное.
SKIP_DIRS = frozenset({
    ".git", ".hg", ".svn", ".venv", "venv", "env", "node_modules", "__pycache__",
    "dist", "build", ".next", "migrations", "state",
})
PY_SUFFIXES = (".py",)
JS_SUFFIXES = (".js", ".mjs", ".cjs", ".jsx", ".ts", ".tsx")
#: Больше этого файл не читаем: сверка — не чтение проекта целиком.
MAX_BYTES = 400_000
#: Сколько вызовов и роутов вообще рассматриваем.
MAX_CALLS = 80
MAX_ROUTES = 300
#: Короткий вид HTTP-метода в декораторе FastAPI.
HTTP_METHODS = ("get", "post", "put", "patch", "delete", "head", "options")

_RE_FETCH = re.compile(
    r"\bfetch\s*\(\s*(?P<q>['\"`])(?P<path>/[^'\"`]{0,200})(?P=q)(?P<tail>[^)\n]{0,240})"
)
_RE_AXIOS = re.compile(
    r"\baxios\s*\.\s*(?P<method>get|post|put|patch|delete|head|options)\s*\(\s*"
    r"(?P<q>['\"`])(?P<path>/[^'\"`]{0,200})(?P=q)"
)
_RE_XHR = re.compile(
    r"\bopen\s*\(\s*(?P<q>['\"])(?P<method>[A-Za-z]{3,8})(?P=q)\s*,\s*"
    r"(?P<q2>['\"`])(?P<path>/[^'\"`]{0,200})(?P=q2)"
)
_RE_METHOD = re.compile(r"\bmethod\s*:\s*(?P<q>['\"`])(?P<name>[A-Za-z]{3,8})(?P=q)")
#: Сегмент-заполнитель пути: `{id}`, `{item_id}`, `<int:id>`, `:id`.
_PLACEHOLDER = re.compile(r"^(?:\{[^{}]*\}|<[^>]*>|:[A-Za-z_][\w]*)$")


# --------------------------------------------------------------------- чтение


def _read(path: Path) -> str:
    """Текст файла (пустая строка, если не читается)."""
    try:
        return path.read_text(encoding="utf-8", errors="replace")[:MAX_BYTES]
    except OSError:
        return ""


def _files(root: Path, suffixes: tuple[str, ...]) -> list[Path]:
    """Файлы продукта с нужным расширением (без вендоров и кэшей)."""
    out: list[Path] = []
    try:
        for path in sorted(root.rglob("*")):
            if not path.is_file() or path.suffix.lower() not in suffixes:
                continue
            rel = path.relative_to(root)
            if any(part in SKIP_DIRS or part.startswith(".") for part in rel.parts):
                continue
            out.append(path)
    except OSError:  # noqa: PERF203 — обход каталога: сбой не должен ронять сверку
        return out
    return out


# ------------------------------------------------------------------ нормализация


def normalize_path(raw: str) -> str:
    """Путь к API в одном виде: без `?query`, `#якоря` и шаблонных вставок."""
    text = str(raw or "").strip()
    for cut in ("?", "#"):
        if cut in text:
            text = text.split(cut, 1)[0]
    text = re.sub(r"\$\{[^}]*\}", "{}", text)
    text = re.sub(r"<[^>]*>", "{}", text)
    if text and not text.startswith("/"):
        text = f"/{text}"
    while "//" in text:
        text = text.replace("//", "/")
    text = text.rstrip("/") or "/"
    return text


def _join(prefix: str, path: str) -> str:
    """Склейть `prefix` роутера и путь декоратора: `"/api/x"` + `""` -> `/api/x`."""
    left = normalize_path(prefix) if prefix else ""
    right = normalize_path(path) if path else ""
    if not left:
        return right
    if not right or right == "/":
        return left
    return f"{left}{right}"


def _placeholder(segment: str) -> bool:
    return bool(_PLACEHOLDER.match(segment))


def _segments(path: str) -> list[str]:
    return [part for part in normalize_path(path).strip("/").split("/") if part]


def paths_match(call: str, route: str) -> bool:
    """Совпал ли путь вызова с путём роута (сегмент-заполнитель — любой)."""
    left, right = _segments(call), _segments(route)
    if len(left) != len(right):
        return False
    return all(
        a == b or _placeholder(a) or _placeholder(b)
        for a, b in zip(left, right, strict=True)
    )


# ----------------------------------------------------------------------- скрипты


def js_api_calls(text: str) -> list[tuple[str, str]]:
    """Вызовы API из скрипта: `("GET", "/api/orders")` — в порядке появления."""
    hits: list[tuple[int, str, str]] = []
    for match in _RE_FETCH.finditer(text or ""):
        method = "GET"
        found = _RE_METHOD.search(match.group("tail") or "")
        if found:
            method = (found.group("name") or "GET").upper()
        hits.append((match.start(), method, normalize_path(match.group("path"))))
    for match in _RE_AXIOS.finditer(text or ""):
        hits.append((
            match.start(),
            (match.group("method") or "get").upper(),
            normalize_path(match.group("path")),
        ))
    for match in _RE_XHR.finditer(text or ""):
        hits.append((
            match.start(),
            (match.group("method") or "get").upper(),
            normalize_path(match.group("path")),
        ))
    hits.sort(key=lambda item: item[0])
    seen: set[tuple[str, str]] = set()
    out: list[tuple[str, str]] = []
    for _pos, method, path in hits:
        if not path.startswith("/api"):
            continue
        pair = (method, path)
        if pair in seen:
            continue
        seen.add(pair)
        out.append(pair)
        if len(out) >= MAX_CALLS:
            break
    return out


# ------------------------------------------------------------------------ роуты


def _const(node: ast.AST | None) -> str | None:
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return node.value
    return None


def _first_arg(call: ast.Call) -> str | None:
    if call.args:
        return _const(call.args[0])
    for kw in call.keywords:
        if kw.arg in ("path", "rule"):
            return _const(kw.value)
    return None


def _methods_of(call: ast.Call) -> list[str]:
    """`methods=["POST", "PUT"]` у Flask-роута."""
    for kw in call.keywords:
        if kw.arg != "methods" or not isinstance(kw.value, (ast.List, ast.Tuple)):
            continue
        out = [str(_const(item) or "").upper() for item in kw.value.elts]
        out = [name for name in out if name]
        if out:
            return out
    return ["GET"]


def _router_prefixes(tree: ast.Module) -> dict[str, str]:
    """Префиксы роутеров модуля: `router = APIRouter(prefix="/api/x")` -> `/api/x`."""
    out: dict[str, str] = {}
    for node in ast.walk(tree):
        if not isinstance(node, ast.Assign) or not isinstance(node.value, ast.Call):
            continue
        func = node.value.func
        name = func.id if isinstance(func, ast.Name) else getattr(func, "attr", "")
        if name not in ("APIRouter", "FastAPI", "Blueprint"):
            continue
        prefix = ""
        for kw in node.value.keywords:
            if kw.arg == "prefix":
                prefix = _const(kw.value) or ""
        for target in node.targets:
            if isinstance(target, ast.Name):
                out[target.id] = prefix
    return out


def py_routes(text: str) -> list[str]:
    """Роуты одного Python-файла: `"GET /api/orders"` (с учётом `prefix`)."""
    try:
        tree = ast.parse(text or "")
    except SyntaxError:
        return []
    prefixes = _router_prefixes(tree)
    found: list[str] = []
    for node in ast.walk(tree):
        if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            continue
        for decorator in node.decorator_list:
            if not isinstance(decorator, ast.Call):
                continue
            func = decorator.func
            if isinstance(func, ast.Attribute) and isinstance(func.value, ast.Name):
                owner, attr = func.value.id, func.attr
            else:
                continue
            path = _first_arg(decorator)
            if path is None:
                continue
            full = _join(prefixes.get(owner, ""), path)
            if not full.startswith("/api"):
                continue  # /health, страницы и статика — не API
            if attr == "route":
                found.extend(f"{m} {full}" for m in _methods_of(decorator))
            elif attr.lower() in HTTP_METHODS:
                found.append(f"{attr.upper()} {full}")
    return found


def backend_routes(workdir: Path | str) -> list[str]:
    """Все роуты API продукта: `["GET /api/auth/me", …]` — без дублей."""
    root = Path(workdir)
    if not root.is_dir():
        return []
    seen: set[str] = set()
    for path in _files(root, PY_SUFFIXES):
        seen.update(py_routes(_read(path)))
    return sorted(seen)[:MAX_ROUTES]


def frontend_calls(workdir: Path | str) -> list[str]:
    """Все вызовы API из скриптов продукта: `["POST /api/chat", …]`."""
    root = Path(workdir)
    if not root.is_dir():
        return []
    seen: set[str] = set()
    for path in _files(root, JS_SUFFIXES):
        for method, url in js_api_calls(_read(path)):
            seen.add(f"{method} {url}")
    return sorted(seen)[:MAX_CALLS]


# ------------------------------------------------------------------------- отчёт


@dataclass(frozen=True)
class ApiWiringReport:
    """Что нашла сверка «скрипт ↔ API». Пустые `missing` — всё сошлось."""

    routes: tuple[str, ...] = ()
    calls: tuple[str, ...] = ()
    missing: tuple[str, ...] = ()
    unused: tuple[str, ...] = ()

    @property
    def ok(self) -> bool:
        """Есть ли у каждого вызова из скрипта свой роут в бэкенде."""
        return not self.missing

    def as_dict(self) -> dict[str, object]:
        return {
            "ok": self.ok,
            "routes": list(self.routes),
            "calls": list(self.calls),
            "missing": list(self.missing),
            "unused": list(self.unused),
        }


def _split(item: str) -> tuple[str, str]:
    method, _, path = str(item or "").partition(" ")
    return method.upper(), normalize_path(path or "/")


def check_api_wiring(workdir: Path | str) -> ApiWiringReport:
    """Сверить вызовы API из скриптов с роутами бэкенда продукта."""
    routes = backend_routes(workdir)
    calls = frontend_calls(workdir)
    if not routes and not calls:
        return ApiWiringReport()
    missing: list[str] = []
    for call in calls:
        method, path = _split(call)
        if not any(
            _split(route)[0] == method and paths_match(path, _split(route)[1])
            for route in routes
        ):
            missing.append(call)
    unused: list[str] = []
    for route in routes:
        _method, path = _split(route)
        if not any(paths_match(_split(call)[1], path) for call in calls):
            unused.append(route)
    return ApiWiringReport(
        routes=tuple(routes), calls=tuple(calls),
        missing=tuple(missing), unused=tuple(unused)[:MAX_ROUTES],
    )


def as_lines(report: ApiWiringReport, *, limit: int = 8) -> list[str]:
    """Короткие строки для отчёта о правке: только то, что действительно сломано."""
    return [f"вызов без роута: {item}" for item in report.missing[:limit]]
