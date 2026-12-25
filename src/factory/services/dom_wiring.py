"""Связность JS и HTML (L80, L81): детерминированная сверка без браузера.

Живой прогон real-12 (25 вызовов deepseek, 29 проверок верификатора, 100/A,
деплой на Netlify) выпустил в публику форму, у которой кнопка «+ Добавить
позицию» не работала: `app.js` искал `#add-item-btn`, а в разметке был
`#add-item-button`. Каждый файл по отдельности валиден — `.js` разбирается
node, `.html` проходит проверку структуры, — а ломается связь между ними.
Ни pytest, ни ruff, ни проектные проверки, ни приёмка макета (DCE) этого не
видят: они смотрят файлы, а не то, находят ли они друг друга.

Второй живой прогон (real-13) вскрыл ту же болезнь в другом обличье: доска
оставалась пустой, потому что скрипт искал колонки как `[data-status="…"]`,
а в разметке они помечены `data-column`; id при этом сходились, и сверка
молчала. L81 добавляет к id селекторы — классы и атрибуты.

Здесь — статическая сверка, без браузера и без сети:

  * `missing` — id, который ищет JS, но которого нет ни на одной странице
    (блокирует вердикт: продукт заведомо не работает);
  * `unused`  — id есть в разметке, но не ищет его ни один скрипт и не
    ссылается на него сама разметка (`for=`, `href="#…"`, `aria-*`);
  * `selectors_missing` — селектор (`querySelector`, `querySelectorAll`,
    `closest`, `matches`) спрашивает класс или атрибут, которого нет в
    разметке (`[data-status="…"]` против `data-column`), — тоже блокирует
    вердикт; классы и атрибуты, которые скрипт создаёт сам, не в счёт;
  * `broken`  — страница ссылается на локальный файл, которого нет (404 на
    проде вместо кнопки);
  * `orphans` — js/css лежат в проекте, но их не грузит ни одна страница
    (`style.css` с `@media print`, не подключённый к `index.html`).

Сверка идёт по всему проекту сразу: id, определённый на соседней странице
многостраничника, не считается пропавшим — иначе каждая страница получала бы
ошибки за чужие элементы.
"""

from __future__ import annotations

import logging
import re
from collections.abc import Iterable
from dataclasses import dataclass, field
from html.parser import HTMLParser
from pathlib import Path

logger = logging.getLogger("factory.dom_wiring")

SKIP_DIRS = frozenset({
    ".git", ".hg", ".svn", ".venv", "venv", "env", "node_modules",
    "__pycache__", ".pytest_cache", ".mypy_cache", ".ruff_cache",
    "dist", "build", ".next", "coverage", ".expo", "site-packages",
})
PAGE_SUFFIXES = (".html", ".htm")
SCRIPT_SUFFIXES = (".js", ".mjs", ".cjs", ".jsx", ".ts", ".tsx")
STYLE_SUFFIXES = (".css",)
MAX_BYTES = 400_000

# Аргумент — ЦЕЛИКОМ литерал: `getElementById('col-' + status)` и
# `querySelector('#row-' + i)` собирают id на ходу, сверять такой префикс
# со списком id нельзя (иначе живой продукт получал бы «error» за то, чего
# не хватает по построению). Закрывающая кавычка и `)` — часть шаблона.
_RE_JS_GET_ID = re.compile(
    r"getElementById\s*\(\s*(?P<q>['\"`])(?P<id>[\w.:-]+)(?P=q)\s*\)"
)
_RE_JS_SELECTOR_ID = re.compile(
    r"querySelector(?:All)?\s*\(\s*(?P<q>['\"`])#(?P<id>[\w-]+)(?P=q)\s*\)"
)
_RE_JS_CLOSEST_ID = re.compile(
    r"closest\s*\(\s*(?P<q>['\"`])#(?P<id>[\w-]+)(?P=q)\s*\)"
)
# Селектор — аргумент четырёх методов поиска; разбираем его отдельно, потому
# что внутри кавычек бывают свои кавычки (`'[data-column="todo"]'`).
_RE_JS_SEL_CALL = re.compile(
    r"(?:querySelectorAll|querySelector|closest|matches)\s*\(\s*([^)]{1,200})\)"
)
_RE_SEL_ATTR = re.compile(
    r"\[\s*([A-Za-z_][\w-]*)\s*"
    r"(?:[~|^$*]?=\s*(?:\"([^\"]*)\"|'([^']*)'|([\w-]+)))?\s*\]"
)
_RE_SEL_QUOTED = re.compile(r"\"[^\"]*\"|'[^']*'")
_RE_SEL_CLASS = re.compile(r"\.([A-Za-z][\w-]*)")
# Имена, которые скрипт создаёт сам: их в разметке и не должно быть.
_RE_JS_SET_ATTR = re.compile(r"setAttribute\s*\(\s*['\"]([\w-]+)['\"]")
_RE_JS_DATASET = re.compile(r"\.dataset\.([A-Za-z]\w*)")
_RE_JS_CLASS_LIST = re.compile(r"classList\.(?:add|remove|toggle)\s*\(([^)]{1,200})\)")
_RE_JS_CLASS_ASSIGN = re.compile(r"className\s*=\s*['\"]([^'\"]*)['\"]")
_RE_JS_CLASS_HTML = re.compile(r"\bclass\s*=\s*[\"']([^\"'{}]+)[\"']")
_RE_JS_LITERAL_ANY = re.compile(r"['\"]([\w-]{1,40})['\"]")
_RE_JS_IMPORT = re.compile(
    r"(?:import\s[^;]*?from\s*|import\s*|require\s*\(\s*)['\"]([^'\"]+)['\"]"
)
_RE_HTML_ID = re.compile(r"\bid\s*=\s*[\"']([^\"'{}]+)[\"']")
_RE_SCRIPT_SRC = re.compile(r"<script[^>]*\bsrc\s*=\s*[\"']([^\"']+)[\"']", re.IGNORECASE)
_RE_LINK_HREF = re.compile(r"<link[^>]*\bhref\s*=\s*[\"']([^\"']+)[\"']", re.IGNORECASE)
_RE_MARKUP_REF = re.compile(
    r"\b(?:for|list|form|headers|aria-labelledby|aria-describedby|aria-controls"
    r"|aria-owns|aria-activedescendant)\s*=\s*[\"']([^\"']+)[\"']",
    re.IGNORECASE,
)
_RE_HREF_ANCHOR = re.compile(r"\bhref\s*=\s*[\"']#([\w-]+)[\"']", re.IGNORECASE)
_RE_INLINE_SCRIPT = re.compile(
    r"<script(?![^>]*\bsrc=)[^>]*>(.*?)</script>", re.IGNORECASE | re.DOTALL
)
_RE_INLINE_STYLE = re.compile(r"<style[^>]*>(.*?)</style>", re.IGNORECASE | re.DOTALL)
_RE_JS_LITERAL = re.compile(r"['\"`]([\w.:-]{2,60})['\"`]")
_RE_CSS_ID = re.compile(r"#([A-Za-z][\w-]*)")

_REMOTE_PREFIXES = (
    "http://", "https://", "//", "data:", "mailto:", "javascript:", "tel:", "blob:",
)


@dataclass(frozen=True)
class WiringReport:
    """Что нашла сверка связности. Пустые поля — всё сошлось."""

    pages: tuple[str, ...] = ()
    scripts: tuple[str, ...] = ()
    missing: dict[str, tuple[str, ...]] = field(default_factory=dict)
    unused: dict[str, tuple[str, ...]] = field(default_factory=dict)
    selectors_missing: dict[str, tuple[str, ...]] = field(default_factory=dict)
    selector_tokens: dict[str, tuple[str, ...]] = field(default_factory=dict)
    broken: tuple[str, ...] = ()
    orphans: tuple[str, ...] = ()

    @property
    def applicable(self) -> bool:
        """Сверять есть что: страница со скриптом."""
        return bool(self.pages) and bool(self.scripts)

    @property
    def ok(self) -> bool:
        return not self.missing and not self.broken and not self.selectors_missing

    def as_lines(self) -> list[str]:
        lines = [
            f"страниц {len(self.pages)}, скриптов {len(self.scripts)}",
            "id, которых нет в разметке: "
            + (", ".join(sorted(self.missing)) or "нет"),
            "id в разметке без потребителя: "
            + (", ".join(sorted(self.unused)) or "нет"),
            "селекторов без разметки: "
            + (", ".join(sorted(self.selectors_missing)) or "нет"),
            "битых ссылок на файлы: " + (", ".join(self.broken) or "нет"),
            "файлов, которые никто не грузит: " + (", ".join(self.orphans) or "нет"),
        ]
        return lines


# --------------------------------------------------------------------- разбор

def js_id_reads(text: str) -> set[str]:
    """id, которые скрипт спрашивает у документа.

    Только собранные из литерала целиком: `getElementById('col-' + status)`
    и шаблон `#${name}` — динамика, сверять в ней нечего.
    """
    found: set[str] = set()
    for pattern in (_RE_JS_GET_ID, _RE_JS_SELECTOR_ID, _RE_JS_CLOSEST_ID):
        found.update(m.group("id") for m in pattern.finditer(text or ""))
    return {ident for ident in found if ident and "${" not in ident}


def js_id_literals(text: str) -> set[str]:
    """Строковые литералы скрипта — возможные id, взятые не напрямую.

    `setSpan('preview-client-name', …)` и `querySelector('#x')` — тоже
    потребители id, просто через переменную: без этой поправки сверка
    объявляла бы «ненужными» половину живых элементов формы.
    """
    return set(_RE_JS_LITERAL.findall(text or ""))


def html_ids(text: str) -> set[str]:
    """id, объявленные в разметке."""
    return {value.strip() for value in _RE_HTML_ID.findall(text or "") if value.strip()}


def css_id_refs(text: str) -> set[str]:
    """id, которые оформляет подключённый CSS (`#premium-controls { … }`)."""
    return set(_RE_CSS_ID.findall(text or ""))


def html_markup_refs(text: str) -> set[str]:
    """id, на которые ссылается сама разметка (label, aria, якорь)."""
    refs: set[str] = set()
    for chunk in _RE_MARKUP_REF.findall(text or ""):
        refs.update(part.strip() for part in chunk.split() if part.strip())
    refs.update(_RE_HREF_ANCHOR.findall(text or ""))
    return refs


def html_script_srcs(text: str) -> list[str]:
    return _RE_SCRIPT_SRC.findall(text or "")


def html_style_hrefs(text: str) -> list[str]:
    return [
        href for href in _RE_LINK_HREF.findall(text or "")
        if href.lower().split("?")[0].endswith(".css")
    ]


# --------------------------------------------------- селекторы и разметка (L81)

@dataclass(frozen=True)
class MarkupIndex:
    """Что вообще есть в разметке: классы, атрибуты и их значения."""

    ids: frozenset[str] = frozenset()
    classes: frozenset[str] = frozenset()
    attrs: frozenset[str] = frozenset()
    attr_values: frozenset[tuple[str, str]] = frozenset()


class _MarkupParser(HTMLParser):
    """Обходит теги и собирает классы, атрибуты и пары «атрибут = значение»."""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.ids: set[str] = set()
        self.classes: set[str] = set()
        self.attrs: set[str] = set()
        self.attr_values: set[tuple[str, str]] = set()

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        self._absorb(attrs)

    def handle_startendtag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        self._absorb(attrs)

    def _absorb(self, attrs: list[tuple[str, str | None]]) -> None:
        for name, value in attrs:
            low = (name or "").lower()
            if not low:
                continue
            self.attrs.add(low)
            val = (value or "").strip()
            if low == "class":
                self.classes.update(
                    cls for cls in val.split()
                    if cls and "${" not in cls and "{{" not in cls
                )
                continue
            if low == "id":
                if val and "${" not in val and "{{" not in val:
                    self.ids.add(val)
                continue
            if val and "${" not in val and "{{" not in val:
                self.attr_values.add((low, val))


def markup_index(text: str) -> MarkupIndex:
    """Индекс разметки: `class`, атрибуты и их статические значения."""
    parser = _MarkupParser()
    try:
        parser.feed(text or "")
        parser.close()
    except Exception:  # noqa: BLE001 — кривая разметка не должна ронять сверку
        logger.debug("Разметка не разобралась целиком — беру, что успело собраться")
    return MarkupIndex(
        ids=frozenset(parser.ids),
        classes=frozenset(parser.classes),
        attrs=frozenset(parser.attrs),
        attr_values=frozenset(parser.attr_values),
    )


def js_selector_literals(text: str) -> set[str]:
    """Литералы скрипта вне селекторов: значения, которые ставит рантайм.

    Сами селекторы вырезаются: иначе `querySelector('[data-column="done"]')`
    считался бы «значением, которое скрипт упоминает», и пропажа значения
    никогда не находилась бы.
    """
    return js_id_literals(_RE_JS_SEL_CALL.sub(" ", text or ""))


def js_selectors(text: str) -> list[str]:
    """Селекторы, которые скрипт спрашивает у документа.

    Аргумент берётся, только если это литерал целиком: `querySelector('.card')`
    да, `querySelector(selector)` и `querySelector('#a' + i)` — нет (динамика).
    """
    found: list[str] = []
    for arg in _RE_JS_SEL_CALL.findall(text or ""):
        literal = _selector_literal(arg)
        if literal:
            found.append(literal)
    return found


def _selector_literal(arg: str) -> str:
    raw = (arg or "").strip()
    if len(raw) < 3 or raw[0] not in "'\"`" or raw[-1] != raw[0]:
        return ""
    return raw[1:-1].strip()


def _split_selector(selector: str) -> list[str]:
    """Разбить селектор по запятым верхнего уровня: `.a, .b[x="1,2"]`."""
    parts: list[str] = []
    buf: list[str] = []
    depth = 0
    quote = ""
    for char in selector:
        if quote:
            buf.append(char)
            if char == quote:
                quote = ""
            continue
        if char in "'\"":
            quote = char
            buf.append(char)
            continue
        if char == "[":
            depth += 1
        elif char == "]" and depth:
            depth -= 1
        elif char == "," and not depth:
            parts.append("".join(buf))
            buf = []
            continue
        buf.append(char)
    if buf:
        parts.append("".join(buf))
    return [part.strip() for part in parts if part.strip()]


def _attrs_of(part: str) -> list[tuple[str, str]]:
    """Атрибуты селектора: `[data-column="todo"]` -> (`data-column`, `todo`)."""
    out: list[tuple[str, str]] = []
    for match in _RE_SEL_ATTR.finditer(part):
        name = (match.group(1) or "").lower()
        value = match.group(2) or match.group(3) or match.group(4) or ""
        if "${" in value or "{{" in value:
            value = ""  # значение приходит в рантайме — сверяем только атрибут
        out.append((name, value))
    return out


def _classes_of(part: str) -> list[str]:
    stripped = _RE_SEL_ATTR.sub(" ", part)
    stripped = _RE_SEL_QUOTED.sub(" ", stripped)
    return _RE_SEL_CLASS.findall(stripped)


def js_created_names(text: str) -> set[str]:
    """Классы и атрибуты, которые скрипт создаёт сам.

    `card.className = 'card'`, `setAttribute('data-task-id', …)`,
    `dataset.dndBound = 'true'`, `classList.add('dragging')`, `class="card"`
    в шаблонной строке. Спрашивать такие имена у разметки нечего — иначе любая
    динамически нарисованная карточка считалась бы пропажей.
    """
    body = text or ""
    names: set[str] = set()
    names.update(_RE_JS_SET_ATTR.findall(body))
    for camel in _RE_JS_DATASET.findall(body):
        names.add("data-" + _kebab(camel))
    for args in _RE_JS_CLASS_LIST.findall(body):
        names.update(_RE_JS_LITERAL_ANY.findall(args))
    for chunk in _RE_JS_CLASS_ASSIGN.findall(body):
        names.update(part for part in chunk.split() if part)
    for chunk in _RE_JS_CLASS_HTML.findall(body):
        names.update(part for part in chunk.split() if part)
    return names


def _kebab(name: str) -> str:
    return re.sub(r"([a-z0-9])([A-Z])", r"\1-\2", name).lower()


def _absent_tokens(
    selector: str,
    markup: MarkupIndex,
    created: set[str],
    literals: set[str],
) -> list[str]:
    """Что селектор спрашивает, а в разметке этого нет.

    id здесь не проверяются — их ведёт `js_id_reads`. Классы и атрибуты,
    которые скрипт создаёт сам (`created`), пропускаются: их в разметке и не
    должно быть. Значения атрибутов, встречающиеся в скрипте литералами
    (`literals`), тоже не сверяются — их ставит рантайм.
    """
    absent: list[str] = []
    for part in _split_selector(selector):
        for name, value in _attrs_of(part):
            if name not in markup.attrs:
                if name not in created:
                    absent.append(f"атрибут {name}")
                continue
            if value and value not in literals and (name, value) not in markup.attr_values:
                absent.append(f"{name}={value}")
        for cls in _classes_of(part):
            if cls not in markup.classes and cls not in created:
                absent.append(f".{cls}")
    return absent


def _merge_markup(indexes: Iterable[MarkupIndex]) -> MarkupIndex:
    ids: set[str] = set()
    classes: set[str] = set()
    attrs: set[str] = set()
    values: set[tuple[str, str]] = set()
    for index in indexes:
        ids |= index.ids
        classes |= index.classes
        attrs |= index.attrs
        values |= index.attr_values
    return MarkupIndex(
        ids=frozenset(ids),
        classes=frozenset(classes),
        attrs=frozenset(attrs),
        attr_values=frozenset(values),
    )


def _selector_gaps(
    page_selectors: dict[str, set[str]],
    page_markup: dict[str, MarkupIndex],
    created: set[str],
    literals: set[str],
) -> tuple[dict[str, tuple[str, ...]], dict[str, tuple[str, ...]]]:
    """Селекторы, которые не находят ничего, и чего именно им не хватает."""
    merged = _merge_markup(page_markup.values())
    missing: dict[str, set[str]] = {}
    tokens: dict[str, set[str]] = {}
    for rel_page, selectors in page_selectors.items():
        for selector in sorted(selectors):
            absent = _absent_tokens(selector, merged, created, literals)
            if not absent:
                continue
            missing.setdefault(selector, set()).add(rel_page)
            tokens.setdefault(selector, set()).update(absent)
    return (
        {sel: tuple(sorted(who)) for sel, who in sorted(missing.items())},
        {sel: tuple(sorted(what)) for sel, what in sorted(tokens.items())},
    )


def _local_ref(ref: str) -> bool:
    """Ссылка на файл проекта, а не на внешний ресурс и не на шаблон."""
    low = (ref or "").strip().lower()
    if not low or "${" in low or "{{" in low:
        return False
    return not low.startswith(_REMOTE_PREFIXES)


def _resolve(page: Path, ref: str, workdir: Path) -> Path:
    clean = ref.split("?")[0].split("#")[0].strip()
    if clean.startswith("/"):
        return (workdir / clean.lstrip("/")).resolve()
    return (page.parent / clean).resolve()


def _rel(path: Path, workdir: Path) -> str:
    try:
        return str(path.relative_to(workdir))
    except ValueError:
        return str(path)


def _read(path: Path) -> str | None:
    try:
        if path.stat().st_size > MAX_BYTES:
            return None
        return path.read_text(encoding="utf-8", errors="ignore")
    except OSError:
        return None


def _files(workdir: Path, suffixes: tuple[str, ...]) -> list[Path]:
    out: list[Path] = []
    try:
        for path in sorted(workdir.rglob("*")):
            if path.suffix.lower() not in suffixes or not path.is_file():
                continue
            if any(part in SKIP_DIRS for part in path.parts):
                continue
            out.append(path)
    except OSError:
        return out
    return out


# -------------------------------------------------------------------- сверка

def check_wiring(workdir: Path | str) -> WiringReport:
    """Сверить id, селекторы и подключения файлов. Пустой отчёт — нечего сверять."""
    wd = Path(workdir).resolve()
    if not wd.is_dir():
        return WiringReport()

    pages = _files(wd, PAGE_SUFFIXES)
    if not pages:
        return WiringReport()

    page_ids: dict[str, set[str]] = {}
    page_refs: dict[str, set[str]] = {}
    page_reads: dict[str, set[str]] = {}
    page_uses: dict[str, set[str]] = {}
    page_selectors: dict[str, set[str]] = {}
    page_markup: dict[str, MarkupIndex] = {}
    created: set[str] = set()
    sel_literals: set[str] = set()
    broken: list[str] = []
    linked: set[str] = set()
    scripts: set[str] = set()

    for page in pages:
        rel_page = _rel(page, wd)
        text = _read(page)
        if text is None:
            continue
        ids = html_ids(text)
        page_ids[rel_page] = ids
        page_refs[rel_page] = html_markup_refs(text)
        page_markup[rel_page] = markup_index(text)

        reads: set[str] = set()
        uses: set[str] = set()
        selectors: set[str] = set()
        inline = "\n".join(_RE_INLINE_SCRIPT.findall(text))
        if inline.strip():
            reads |= js_id_reads(inline)
            uses |= js_id_literals(inline)
            selectors |= set(js_selectors(inline))
            created |= js_created_names(inline)
            sel_literals |= js_selector_literals(inline)
            scripts.add(f"{rel_page}#inline")

        inline_css = "\n".join(_RE_INLINE_STYLE.findall(text))
        if inline_css.strip():
            uses |= css_id_refs(inline_css)

        for ref in html_script_srcs(text):
            if not _local_ref(ref):
                continue
            path = _resolve(page, ref, wd)
            if not path.is_file():
                broken.append(f"{rel_page} -> {ref}")
                continue
            name = _rel(path, wd)
            linked.add(name)
            scripts.add(name)
            body = _read(path) or ""
            reads |= js_id_reads(body)
            uses |= js_id_literals(body)
            selectors |= set(js_selectors(body))
            created |= js_created_names(body)
            sel_literals |= js_selector_literals(body)

        for ref in html_style_hrefs(text):
            if not _local_ref(ref):
                continue
            path = _resolve(page, ref, wd)
            if not path.is_file():
                broken.append(f"{rel_page} -> {ref}")
                continue
            name = _rel(path, wd)
            linked.add(name)
            uses |= css_id_refs(_read(path) or "")

        if reads:
            page_reads[rel_page] = reads
        if selectors:
            page_selectors[rel_page] = selectors
        if reads or selectors:
            page_uses[rel_page] = uses | reads

    if not page_reads and not page_selectors:
        # Ни одной страницы со скриптом — сверять связность нечего.
        return WiringReport(pages=tuple(sorted(page_ids)), broken=tuple(broken))

    all_ids: set[str] = set().union(*page_ids.values())
    all_uses: set[str] = set().union(*page_uses.values()) if page_uses else set()

    missing: dict[str, set[str]] = {}
    for rel_page, reads in page_reads.items():
        for ident in reads:
            if ident in all_ids:
                continue
            missing.setdefault(ident, set()).add(rel_page)

    unused: dict[str, set[str]] = {}
    for rel_page, ids in page_ids.items():
        if rel_page not in page_reads:
            continue
        refs = page_refs.get(rel_page, set())
        for ident in ids:
            if ident in all_uses or ident in refs:
                continue
            unused.setdefault(ident, set()).add(rel_page)

    sel_missing, sel_tokens = _selector_gaps(
        page_selectors, page_markup, created, sel_literals
    )

    orphans = _orphans(wd, linked)
    return WiringReport(
        pages=tuple(sorted(page_ids)),
        scripts=tuple(sorted(scripts)),
        missing={ident: tuple(sorted(who)) for ident, who in missing.items()},
        unused={ident: tuple(sorted(who)) for ident, who in unused.items()},
        selectors_missing=sel_missing,
        selector_tokens=sel_tokens,
        broken=tuple(broken),
        orphans=tuple(orphans),
    )


def _orphans(workdir: Path, linked: set[str]) -> list[str]:
    """js/css проекта, которые не грузит ни одна страница.

    Импорты внутри подключённых скриптов считаются подключением: `import
    './utils.js'` — это тоже часть страницы, а не мёртвый файл.
    """
    assets = [
        *_files(workdir, SCRIPT_SUFFIXES),
        *_files(workdir, STYLE_SUFFIXES),
    ]
    for _ in range(2):
        for rel in list(linked):
            path = workdir / rel
            if path.suffix.lower() not in SCRIPT_SUFFIXES:
                continue
            text = _read(path) or ""
            for ref in _RE_JS_IMPORT.findall(text):
                if not _local_ref(ref):
                    continue
                base = (path.parent / ref.split("?")[0]).resolve()
                candidates = [base, base.with_suffix(".js"), base.with_suffix(".mjs")]
                for candidate in candidates:
                    if candidate.is_file():
                        linked.add(_rel(candidate, workdir))
                        break
    return sorted(_rel(path, workdir) for path in assets if _rel(path, workdir) not in linked)
