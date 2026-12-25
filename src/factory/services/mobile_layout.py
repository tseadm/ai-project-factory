"""Мобильная адаптация продукта (L85): узкий экран, а не десктоп в миниатюре.

Живые продукты фабрики открывают на телефоне: ссылку кидают в мессенджер, и
первое, что видит человек, — страница шириной 1200 px, ужатая в 390 px, либо
страница без `meta viewport`, которую браузер показывает как десктоп с лупой
вместо пальца. Ни pytest, ни ruff, ни связность JS/HTML (L80/L81), ни приёмка
макета (DCE) этого не видят: код валиден и связен, а на телефоне продукт
нечитаем.

Здесь — три вещи:

  * `needs_mobile()` / `plan_line()` / `requirements()` — что требовать от
    планировщика и архитектора: `meta viewport` в каждой странице, медиа-запросы
    на 768 и 480 px, один столбец на узком экране, цели касания не меньше
    44 px, поля ввода со шрифтом 16 px (иначе iOS зумит страницу при фокусе),
    никаких фиксированных ширин шире телефона;
  * `ensure()` — дописать каркас адаптивности: `mobile.css` с медиа-правилами и
    предохранителем `max-width: 100%` против фиксированных ширин модели, плюс
    `meta viewport` и `<link>` в страницы. Ничего не перетирает: если продукт
    уже адаптивен, он не трогается;
  * `check_mobile()` — статическая проверка смысла (viewport, медиа-правила,
    широкие фиксированные ширины, зумирующие поля ввода), без браузера и сети.
    Широкая ширина считается смягчённой, если тот же селектор переопределён в
    `@media` или если в медиа-блоке есть глобальный предохранитель `*` с
    `max-width` — тогда это не находка, а нормальная вёрстка.

Живой замер «на узком экране нет горизонтальной прокрутки» делает браузерная
проверка (`external_checks`: страница открывается вторым размером 390×844).
"""

from __future__ import annotations

import logging
import posixpath
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from factory.domain.idea import Idea
from factory.services import product_kind

logger = logging.getLogger("factory.mobile_layout")

MOBILE_CSS = "mobile.css"
PAGE_SUFFIXES = (".html", ".htm")
STYLE_SUFFIXES = (".css",)
PAGE_CANDIDATES = ("index.html", "static/index.html", "public/index.html", "web/index.html")
# Служебные страницы фабрики: превью макета (DCE) — не продукт, адаптировать нечего.
SERVICE_PAGES = frozenset({"design-preview.html"})
# Всё, что шире телефона (320–430 px), обязано переопределяться на узком экране.
WIDE_PX = 480.0
# iOS Safari зумит страницу при фокусе на поле со шрифтом меньше 16 px.
MIN_INPUT_FONT_PX = 16.0
# Минимальная цель касания по рекомендации Apple/Google.
TAP_TARGET_PX = 44
MAX_BYTES = 400_000

SKIP_DIRS = frozenset({
    ".git", ".hg", ".svn", ".venv", "venv", "env", "node_modules",
    "__pycache__", ".pytest_cache", ".mypy_cache", ".ruff_cache",
    "dist", "build", ".next", "coverage", ".expo", "site-packages",
})

# Признаки того, что мобильная вёрстка уже подключена к странице.
_WIRED_RE = re.compile(r"mobile\.css", re.I)
_VIEWPORT_RE = re.compile(
    r"<meta[^>]*\bname\s*=\s*[\"']?viewport\b", re.I
)
_HEAD_END_RE = re.compile(r"</head\s*>", re.I)
_BODY_START_RE = re.compile(r"<body\b", re.I)
_HTML_START_RE = re.compile(r"<html\b[^>]*>", re.I)

_MOBILE_CSS_CODE = """/* L85: мобильная адаптация (дописано фабрикой; правьте как обычный CSS).
   Подключается последним, но специфичность `body *` ниже, чем у классов
   модели, поэтому предохранитель стоит с !important: он обязан победить и
   фиксированную `width`, и `min-width` из классов модели. */

html {
  -webkit-text-size-adjust: 100%;
}

img,
svg,
video,
canvas {
  max-width: 100%;
  height: auto;
}

@media (max-width: 768px) {
  body * {
    max-width: 100% !important;
    min-width: 0 !important;
    box-sizing: border-box;
  }

  main,
  section,
  .container,
  .wrapper,
  .content {
    width: auto;
    max-width: 100%;
  }

  .grid,
  .columns,
  .cards,
  .board {
    grid-template-columns: 1fr;
  }

  .row,
  .toolbar,
  nav,
  nav ul,
  .header-actions,
  form {
    flex-wrap: wrap;
  }

  table {
    display: block;
    max-width: 100%;
    overflow-x: auto;
  }

  button,
  .btn,
  a.button,
  [role="button"] {
    min-height: 44px;
  }

  input,
  select,
  textarea {
    /* !important: iOS зумит страницу при фокусе на поле со шрифтом < 16px,
       и это правило обязано победить любую десктопную специфичность. */
    font-size: 16px !important;
    min-height: 44px;
  }
}

@media (max-width: 480px) {
  body * {
    max-width: 100% !important;
  }

  main,
  section {
    padding-left: 12px;
    padding-right: 12px;
  }

  h1 {
    font-size: 26px;
  }
}
"""


# ------------------------------------------------------------------ что нужно


def needs_mobile(idea: Idea | None) -> bool:
    """Нужна ли мобильная адаптация: веб-вёрстке — да, нативному приложению — нет."""
    if idea is None:
        return False
    return not product_kind.classify(idea).is_mobile


def plan_line(idea: Idea | None) -> str:
    """Строка для промпта планировщика (L85): что обязательно для узкого экрана."""
    if not needs_mobile(idea):
        return ""
    return (
        "МОБИЛЬНАЯ АДАПТАЦИЯ (L85): продукт открывают с телефона, и на 390 px он "
        "обязан читаться без луп и горизонтальной прокрутки. Обязательно в плане и "
        "в коде: в каждой HTML-странице `<meta name=\"viewport\" "
        "content=\"width=device-width, initial-scale=1\">`; медиа-запросы "
        "`@media (max-width: 768px)` и `@media (max-width: 480px)`; на узком "
        "экране один столбец (`grid-template-columns: 1fr`, `flex-wrap: wrap`); "
        "кнопки и ссылки-действия не ниже 44 px; поля ввода со `font-size: 16px` "
        "(иначе iOS зумит страницу при фокусе); картинки и таблицы `max-width: "
        "100%`; никаких фиксированных `width`/`min-width` больше 420 px без "
        "переопределения в медиа-запросе. Файл `mobile.css` с медиа-правилами и "
        "`meta viewport` фабрика дописывает сама, если модель их не сделала, — но "
        "план обязан на них опираться, а не спорить с ними.\n"
    )


def requirements(idea: Idea | None) -> list[str]:
    """Короткий список того, что мобильная адаптация считает обязательным."""
    if not needs_mobile(idea):
        return []
    return [
        'meta name="viewport" в каждой странице',
        "медиа-запросы @media (max-width: 768px) и (max-width: 480px)",
        "один столбец на узком экране",
        f"цели касания не меньше {TAP_TARGET_PX} px",
        f"поля ввода со шрифтом не меньше {int(MIN_INPUT_FONT_PX)} px",
        f"нет фиксированных ширин больше {int(WIDE_PX)} px без @media",
    ]


# ------------------------------------------------------------------- результат


@dataclass
class MobileResult:
    """Итог дописывания каркаса адаптивности: что создано, что уже было, что подключено."""

    applicable: bool = False
    already: bool = False
    created: list[str] = field(default_factory=list)
    patched: list[str] = field(default_factory=list)
    skipped: list[str] = field(default_factory=list)
    needs_manual: str = ""

    def as_dict(self) -> dict[str, Any]:
        return {
            "applicable": self.applicable,
            "already": self.already,
            "created": list(self.created),
            "patched": list(self.patched),
            "skipped": list(self.skipped),
            "needs_manual": self.needs_manual,
        }

    def note(self) -> str:
        """Строка для журнала: коротко и без пустых частей."""
        if not self.applicable:
            return ""
        if self.already and not (self.created or self.patched):
            return "вёрстка уже адаптивна"
        parts: list[str] = []
        if self.created:
            parts.append("создано: " + ", ".join(self.created))
        if self.patched:
            parts.append("подключено: " + ", ".join(self.patched))
        if self.skipped:
            parts.append("оставлено как есть: " + ", ".join(self.skipped))
        if self.needs_manual:
            parts.append("руками: " + self.needs_manual)
        return "; ".join(parts)


@dataclass
class MobileReport:
    """Что нашла проверка адаптивности: читается ли продукт на телефоне."""

    applicable: bool = False
    pages: tuple[str, ...] = ()
    styles: tuple[str, ...] = ()
    no_viewport: tuple[str, ...] = ()
    has_media: bool = False
    fixed_widths: tuple[str, ...] = ()
    input_zoom: tuple[str, ...] = ()
    gaps: list[str] = field(default_factory=list)

    @property
    def ok(self) -> bool:
        return not self.gaps

    def as_dict(self) -> dict[str, Any]:
        return {
            "applicable": self.applicable,
            "pages": list(self.pages),
            "styles": list(self.styles),
            "no_viewport": list(self.no_viewport),
            "has_media": self.has_media,
            "fixed_widths": list(self.fixed_widths),
            "input_zoom": list(self.input_zoom),
            "gaps": list(self.gaps),
            "ok": self.ok,
        }

    def as_lines(self) -> list[str]:
        lines = [
            f"страниц {len(self.pages)}, стилей {len(self.styles)}",
            "без meta viewport: " + (", ".join(self.no_viewport) or "нет"),
            "медиа-запросы: " + ("есть" if self.has_media else "нет"),
            "широкие фиксированные ширины: "
            + (", ".join(self.fixed_widths) or "нет"),
            "поля ввода, зумирующие страницу: "
            + (", ".join(self.input_zoom) or "нет"),
            "итог: " + ("ок" if self.ok else "пропуски есть"),
        ]
        return lines


# ------------------------------------------------------------- разбор файлов


def _read(path: Path) -> str:
    try:
        text = path.read_text(encoding="utf-8", errors="ignore")
    except OSError:
        return ""
    return text[:MAX_BYTES]


def _files(
    project_dir: Path,
    suffixes: tuple[str, ...],
    skip: frozenset[str] = frozenset(),
) -> list[Path]:
    """Файлы продукта с нужным расширением (без зависимостей, кэшей и служебных)."""
    out: list[Path] = []
    try:
        candidates = sorted(project_dir.rglob("*"))
    except OSError:
        return out
    for path in candidates:
        if not path.is_file() or path.suffix.lower() not in suffixes:
            continue
        if path.name.lower() in skip:
            continue
        parts = path.relative_to(project_dir).parts
        if any(part in SKIP_DIRS for part in parts):
            continue
        out.append(path)
    return out


def _rel(project_dir: Path, path: Path) -> str:
    try:
        return path.relative_to(project_dir).as_posix()
    except ValueError:
        return path.as_posix()


def _write(path: Path, text: str) -> bool:
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
        return True
    except OSError as exc:
        logger.warning("Не удалось записать %s: %s", path, exc)
        return False


def start_page(project_dir: Path | str) -> Path | None:
    """Стартовая страница продукта: та, которую открывает превью."""
    root = Path(project_dir)
    for rel in PAGE_CANDIDATES:
        path = root / rel
        if path.is_file():
            return path
    pages = _files(root, PAGE_SUFFIXES, SERVICE_PAGES)
    if not pages:
        return None
    pages.sort(key=lambda p: (len(_rel(root, p).split("/")), _rel(root, p)))
    return pages[0]


# -------------------------------------------------------------- разбор CSS

_COMMENT_RE = re.compile(r"/\*.*?\*/", re.DOTALL)
_MEDIA_HEAD_RE = re.compile(r"@media([^{]*)\{")
_RULE_RE = re.compile(r"(?P<sel>[^{}]+)\{(?P<body>[^{}]*)\}")
_PX_RE = re.compile(r"^(-?\d+(?:\.\d+)?)px$")
_INPUT_RE = re.compile(r"\b(input|textarea|select)\b", re.I)


def _strip_comments(text: str) -> str:
    return _COMMENT_RE.sub(" ", text)


def _matching_brace(text: str, start: int) -> int:
    """Индекс закрывающей скобки для блока, начавшегося перед `start`."""
    depth = 1
    i = start
    while i < len(text):
        char = text[i]
        if char == "{":
            depth += 1
        elif char == "}":
            depth -= 1
            if depth == 0:
                return i
        i += 1
    return -1


def _split_media(text: str) -> tuple[str, list[tuple[str, str]]]:
    """Разделить CSS на «вне медиа» и блоки `@media` (по скобкам, без regex-магии)."""
    plain: list[str] = []
    media: list[tuple[str, str]] = []
    i = 0
    while i < len(text):
        match = _MEDIA_HEAD_RE.match(text, i)
        if match is None:
            plain.append(text[i])
            i += 1
            continue
        start = match.end()
        end = _matching_brace(text, start)
        if end < 0:
            break
        media.append((match.group(1).strip(), text[start:end]))
        i = end + 1
    return "".join(plain), media


def _rules(text: str) -> list[tuple[str, str]]:
    """Правила CSS: `(селектор, тело)`. Вложенные @media сюда не попадают."""
    out: list[tuple[str, str]] = []
    for match in _RULE_RE.finditer(text):
        selector = match.group("sel").strip()
        if selector and not selector.startswith("@"):
            out.append((selector, match.group("body")))
    return out


def _declarations(body: str) -> list[tuple[str, str]]:
    out: list[tuple[str, str]] = []
    for chunk in body.split(";"):
        if ":" not in chunk:
            continue
        name, value = chunk.split(":", 1)
        out.append((name.strip().lower(), value.strip()))
    return out


def _px(value: str) -> float | None:
    cleaned = re.sub(r"!\s*important", "", value.strip(), flags=re.I).strip()
    match = _PX_RE.match(cleaned)
    if match is None:
        return None
    try:
        return float(match.group(1))
    except ValueError:
        return None


def _tokens(selector: str) -> set[str]:
    """Простые селекторы из списка: по ним видно, что правило про тот же элемент."""
    out: set[str] = set()
    for part in selector.split(","):
        words = [w for w in re.split(r"[\s>+~]+", part.strip().lower()) if w]
        if words:
            out.add(words[-1])
    return out


_INPUT_TOKENS = frozenset({"input", "textarea", "select"})


def _zoom_covered(selector: str, font_tokens: set[str]) -> bool:
    """Шрифт поля ввода переопределён в медиа: тем же селектором или общим `input`."""
    if _tokens(selector) & font_tokens:
        return True
    return bool(_INPUT_RE.search(selector)) and bool(_INPUT_TOKENS & font_tokens)


def _is_narrow_query(query: str) -> bool:
    """Медиа-запрос про узкий экран (а не про широкий монитор)."""
    return bool(re.search(r"max-width", query.lower()))


def _media_cover(
    media: list[tuple[str, str]],
) -> tuple[set[str], set[str], bool]:
    """Что переопределяют медиа-блоки: токены ширин, токены шрифтов, предохранитель."""
    width_tokens: set[str] = set()
    font_tokens: set[str] = set()
    guard = False
    for query, body in media:
        if not _is_narrow_query(query):
            continue
        for selector, decl_body in _rules(body):
            names = {name for name, _ in _declarations(decl_body)}
            if "*" in selector and ({"max-width", "width"} & names):
                guard = True
            if {"max-width", "width"} & names:
                width_tokens |= _tokens(selector)
            if "font-size" in names:
                font_tokens |= _tokens(selector)
    return width_tokens, font_tokens, guard


def _wide_declarations(text: str) -> list[tuple[str, str, float]]:
    """Фиксированные ширины шире телефона: `(селектор, свойство, px)`."""
    out: list[tuple[str, str, float]] = []
    for selector, body in _rules(text):
        for name, value in _declarations(body):
            if name not in ("width", "min-width"):
                continue
            px = _px(value)
            if px is not None and px > WIDE_PX:
                out.append((selector, name, px))
    return out


def _zoom_declarations(text: str) -> list[tuple[str, float]]:
    """Поля ввода со шрифтом меньше 16 px: iOS зумит на них страницу."""
    out: list[tuple[str, float]] = []
    for selector, body in _rules(text):
        if not _INPUT_RE.search(selector):
            continue
        for name, value in _declarations(body):
            if name != "font-size":
                continue
            px = _px(value)
            if px is not None and px < MIN_INPUT_FONT_PX:
                out.append((selector, px))
    return out


# --------------------------------------------------------------------- каркас


def _insert_head(text: str, snippet: str) -> str:
    """Вставить разметку в `<head>`: перед `</head>`, иначе перед `<body>`."""
    match = _HEAD_END_RE.search(text)
    if match is not None:
        head = text[: match.start()].rstrip("\n")
        tail = text[match.start():]
        return f"{head}\n{snippet}\n{tail}"
    match = _BODY_START_RE.search(text)
    if match is not None:
        return text[: match.start()] + snippet + "\n" + text[match.start():]
    match = _HTML_START_RE.search(text)
    if match is not None:
        return text[: match.end()] + "\n" + snippet + text[match.end():]
    return snippet + "\n" + text


def _link_href(page_rel: str, css_rel: str) -> str:
    page_dir = posixpath.dirname(page_rel) or "."
    return posixpath.relpath(css_rel, page_dir)


def ensure(project_dir: Path | str, idea: Idea | None = None, *,
           need_mobile: bool | None = None) -> MobileResult:
    """Дописать каркас мобильной адаптации в продукт (L85).

    Ничего не перетирает: свой `mobile.css` продукта остаётся как есть, а
    страницы получают только отсутствующие `meta viewport` и `<link>`. Если
    вёрстка уже адаптивна (viewport в каждой странице и медиа-правила есть),
    файлы не трогаются вовсе.
    """
    root = Path(project_dir)
    result = MobileResult()
    needed = needs_mobile(idea) if need_mobile is None else bool(need_mobile)
    if not root.is_dir():
        return result
    result.applicable = needed
    if not needed:
        return result

    pages = _files(root, PAGE_SUFFIXES, SERVICE_PAGES)
    if not pages:
        result.needs_manual = "в проекте нет HTML-страниц — адаптировать нечего"
        return result
    start = start_page(root) or pages[0]
    before = check_mobile(root)
    if before.ok:
        result.already = True
        result.skipped = [_rel(root, page) for page in pages]
        return result

    css_path = start.parent / MOBILE_CSS
    css_rel = _rel(root, css_path)
    if css_path.is_file():
        result.skipped.append(css_rel)
    elif _write(css_path, _MOBILE_CSS_CODE):
        result.created.append(css_rel)

    for page in pages:
        rel = _rel(root, page)
        text = _read(page)
        if not text:
            continue
        snippet: list[str] = []
        if not _VIEWPORT_RE.search(text):
            snippet.append(
                '<meta name="viewport" content="width=device-width, initial-scale=1">'
            )
        if not _WIRED_RE.search(text):
            href = _link_href(rel, css_rel)
            snippet.append(f'<link rel="stylesheet" href="{href}">')
        if not snippet:
            result.skipped.append(rel)
            continue
        patched = _insert_head(text, "  " + "\n  ".join(snippet))
        if _write(page, patched):
            result.patched.append(rel)

    note = result.note()
    if note:
        logger.info("L85 мобильная адаптация (%s): %s", root.name, note)
    return result


# ------------------------------------------------------------------ проверка


def check_mobile(project_dir: Path | str) -> MobileReport:
    """Проверить по файлам, читается ли продукт на телефоне (L85).

    Смотрит смысл, а не имена файлов: годится и для каркаса фабрики, и для
    своей вёрстки. Ничего не пишет и не запускает — только читает.
    """
    root = Path(project_dir)
    report = MobileReport()
    if not root.is_dir():
        return report

    pages = _files(root, PAGE_SUFFIXES, SERVICE_PAGES)
    styles = _files(root, STYLE_SUFFIXES)
    report.pages = tuple(_rel(root, page) for page in pages)
    report.styles = tuple(_rel(root, style) for style in styles)
    report.applicable = bool(report.pages)
    if not report.applicable:
        return report

    no_viewport: list[str] = []
    for page in pages:
        if not _VIEWPORT_RE.search(_read(page)):
            no_viewport.append(_rel(root, page))
    report.no_viewport = tuple(no_viewport)

    narrow_media = False
    guard = False
    parsed: list[tuple[str, str, set[str]]] = []
    font_tokens: set[str] = set()

    for style in styles:
        rel = _rel(root, style)
        plain, media = _split_media(_strip_comments(_read(style)))
        narrow = [(query, body) for query, body in media if _is_narrow_query(query)]
        narrow_media = narrow_media or bool(narrow)
        covered_widths, covered_fonts, covered_guard = _media_cover(media)
        guard = guard or covered_guard
        font_tokens |= covered_fonts
        parsed.append((rel, plain, covered_widths))

    # Широкая ширина смягчена в двух случаях: тот же селектор переопределён в
    # @media этого же файла, либо в проекте есть глобальный предохранитель
    # (`*` с `max-width` в медиа-блоке) — его ставит каркас фабрики. Шрифт полей
    # ввода ищется по всем медиа-блокам: каркас ставит его с !important.
    fixed_widths: list[str] = []
    input_zoom: list[str] = []
    for rel, plain, covered_widths in parsed:
        for selector, name, px in _wide_declarations(plain):
            if guard or (_tokens(selector) & covered_widths):
                continue
            fixed_widths.append(f"{rel}: {selector} {{ {name}: {int(px)}px }}")
        for selector, px in _zoom_declarations(plain):
            if _zoom_covered(selector, font_tokens):
                continue
            input_zoom.append(f"{rel}: {selector} {{ font-size: {px:g}px }}")

    report.has_media = narrow_media
    report.fixed_widths = tuple(fixed_widths)
    report.input_zoom = tuple(input_zoom)

    for page in report.no_viewport:
        report.gaps.append(
            f"страница {page} без `<meta name=\"viewport\">`: браузер покажет её "
            "как десктоп — с лупой вместо пальца"
        )
    if not report.has_media:
        report.gaps.append(
            "в стилях нет ни одного `@media (max-width: …)`: на узком экране "
            "вёрстка остаётся десктопной"
        )
    for item in report.fixed_widths:
        report.gaps.append(
            f"фиксированная ширина шире телефона: {item} — на 390 px это "
            "горизонтальная прокрутка (нужен `max-width: 100%` или @media)"
        )
    for item in report.input_zoom:
        report.gaps.append(
            f"поле ввода со шрифтом меньше {int(MIN_INPUT_FONT_PX)} px: {item} — "
            "iOS зумит страницу при фокусе"
        )
    return report
