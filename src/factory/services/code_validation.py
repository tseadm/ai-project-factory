"""Валидация сгенерированного кода (Фаза 9).

Дешёвые модели чаще всего ломаются не на «идее», а на формате: незакрытые
теги, битый JSON, невалидный Python/JS. Валидируем сразу после записи файла,
чтобы возвращать модели точную ошибку, а не ждать финального CI.
"""

from __future__ import annotations

import json
import re
import subprocess
from html.parser import HTMLParser
from pathlib import Path

_VOID = {
    "area", "base", "br", "col", "embed", "hr", "img", "input", "link",
    "meta", "param", "source", "track", "wbr",
}


class _HtmlChecker(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.stack: list[str] = []
        self.errors: list[str] = []

    def handle_starttag(self, tag: str, attrs) -> None:
        if tag not in _VOID:
            self.stack.append(tag)

    def handle_startendtag(self, tag: str, attrs) -> None:
        return

    def handle_endtag(self, tag: str) -> None:
        if tag in _VOID:
            return
        if not self.stack:
            self.errors.append(f"лишний закрывающий тег </{tag}>")
            return
        if self.stack[-1] == tag:
            self.stack.pop()
            return
        if tag in self.stack:
            while self.stack and self.stack[-1] != tag:
                open_tag = self.stack.pop()
                self.errors.append(f"не закрыт <{open_tag}> перед </{tag}>")
            if self.stack:
                self.stack.pop()
        else:
            self.errors.append(f"закрывающий тег </{tag}> без открывающего")


def validate_text(path: str, content: str) -> list[str]:
    """Проверить содержимое по расширению. Возвращает список ошибок."""
    suffix = Path(path).suffix.lower()
    errors: list[str] = []

    if suffix in (".html", ".htm"):
        checker = _HtmlChecker()
        checker.feed(content)
        checker.close()
        errors.extend(checker.errors)
        errors.extend(f"не закрыт <{tag}>" for tag in checker.stack)
        if "<html" not in content.lower():
            errors.append("нет тега <html>")
        if "<body" in content.lower() and content.lower().rfind("</body>") == -1:
            errors.append("нет </body>")

    elif suffix == ".json":
        try:
            json.loads(content)
        except json.JSONDecodeError as exc:
            errors.append(f"невалидный JSON: {exc}")

    elif suffix == ".py":
        try:
            compile(content, path, "exec")
        except SyntaxError as exc:
            errors.append(f"Python SyntaxError: {exc.msg} (line {exc.lineno})")

    elif suffix in (".js", ".mjs", ".cjs"):
        node = _node_binary()
        if node:
            try:
                r = subprocess.run(
                    [node, "--check", "-"],
                    input=content, capture_output=True, text=True, timeout=30,
                )
                if r.returncode != 0:
                    errors.append(f"JS SyntaxError: {(r.stderr or r.stdout)[-300:]}")
            except (OSError, subprocess.TimeoutExpired):
                pass  # node недоступен/завис — не блокируем

    elif suffix == ".css":
        if content.count("{") != content.count("}"):
            errors.append("CSS: несбалансированные фигурные скобки")

    return errors


def validate_many(files: dict[str, str]) -> dict[str, list[str]]:
    """Проверить набор файлов, вернуть только проблемные."""
    out: dict[str, list[str]] = {}
    for path, content in files.items():
        errs = validate_text(path, content)
        if errs:
            out[path] = errs
    return out


def format_errors(errors: dict[str, list[str]]) -> str:
    lines: list[str] = []
    for path, errs in errors.items():
        lines.append(f"{path}:")
        lines.extend(f"  - {e}" for e in errs[:10])
    return "\n".join(lines)


_LINE_MARK = re.compile(r"\(line (\d+)\)")


def has_python_syntax_error(errors: dict[str, list[str]]) -> bool:
    """Есть ли среди ошибок валидации Python SyntaxError.

    Именно этот класс дефектов лечится отдельным коротким ремонтом: слабая
    модель обрывает строку-литерал в длинном файле, а в общем ретрае
    переписывает весь набор файлов и ломает его снова.
    """
    return any("Python SyntaxError" in e for errs in errors.values() for e in errs)


def first_python_error_line(errors: list[str]) -> int | None:
    """Номер строки первой синтаксической ошибки из текста ошибок валидации."""
    for err in errors:
        m = _LINE_MARK.search(err)
        if m:
            return int(m.group(1))
    return None


def python_error_window(content: str, lineno: int | None, context: int = 6) -> str:
    """Пронумерованный фрагмент файла вокруг строки с ошибкой (для промпта ремонта)."""
    lines = content.splitlines()
    if not lines:
        return ""
    center = max(1, min(lineno or 1, len(lines)))
    start = max(1, center - context)
    end = min(len(lines), center + context)
    chunk = [f"{i:>4} | {lines[i - 1]}" for i in range(start, end + 1)]
    return "\n".join(chunk)[:6000]


_STUB_PATTERNS = (
    re.compile(r"\bTODO\b", re.IGNORECASE),
    re.compile(r"\bLorem ipsum\b", re.IGNORECASE),
)


def looks_like_stub(content: str) -> bool:
    """Грубая эвристика заглушки вместо реализации."""
    return any(p.search(content) for p in _STUB_PATTERNS)


def _node_binary() -> str | None:
    for candidate in ("node", "nodejs"):
        try:
            subprocess.run(
                [candidate, "--version"], capture_output=True, timeout=5, check=True,
            )
            return candidate
        except (OSError, subprocess.SubprocessError):
            continue
    return None
