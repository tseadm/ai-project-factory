"""Визуальный редактор продукта (L92): перетащить элемент → дифф → превью → деплой.

L82 научил продукт правиться словами. Но «сделай кнопку синей» — это ещё и
работа мышью: владелец видит страницу, тянет блок, правит текст, красит фон.
Здесь — детерминированная половина этой петли, без модели:

* разбор (`parse_html`, `render`, `find_element`) — своё маленькое дерево
  разметки, где каждый узел помнит **исходный кусок текста**: правка не
  перепечатывает страницу, а вырезает и вставляет ровно то, что просили;
* описание (`outline`) — что на странице можно двигать и править: тег, id,
  класс, роль и текст, с однозначным селектором (`#id`, `tag.class:nth(n)`);
* операции (`OPS`, `apply_one`) — `move` (перетащить), `text`, `style`,
  `delete`, `duplicate`, `insert`. Значения закрыты белыми списками:
  CSS-свойства и значения проверяются, а вставка разметки не пускает
  `<script>`, `on*`-атрибуты и `javascript:`-ссылки;
* запись (`apply_ops`) — тот же путь, что у чат-правки L82: `apply_edits` с
  «до-снимком», `run_checks` (формат + связность JS/HTML), `deploy_now` по
  флагу, история в `state/chat.json` и `revert_last` для отката. Модель не
  вызывается — ни токенов, ни задержки;
* страница (`page`) — `/edit/<project_id>`: панель блоков и iframe живого
  превью, где элемент можно подсветить и выбрать мышью.

Честные границы: правится только HTML-файл продукта (по умолчанию вход
превью); перетаскивание — внутри одного родителя; `text` переписывает
содержимое элемента целиком (вложенные теги исчезают); JS продукта в этом
ходу не выполняется.
"""

from __future__ import annotations

import html as html_lib
import logging
import re
from collections.abc import Iterator
from dataclasses import dataclass, field
from datetime import UTC, datetime
from html.parser import HTMLParser
from pathlib import Path
from typing import Any

from pydantic import Field

from factory.services import chat_edit, quickstart
from factory.services.chat_edit import ChatResult, FileEdit
from factory.services.file_plan import clean_relative_path

logger = logging.getLogger("factory.visual_edit")

#: Файл по умолчанию, если у продукта нет входа превью (обычно `index.html`).
DEFAULT_FILE = "index.html"
#: Сколько блоков показывает панель и сколько операций применяем за ход.
MAX_ITEMS = 60
MAX_OPS = 24
#: Текст блока в панели и значение, введённое человеком.
MAX_TEXT = 120
MAX_VALUE = 80

#: Виды операций: переставить, переписать текст, покрасить, удалить, клонировать, вставить.
OPS: tuple[str, ...] = ("move", "text", "style", "delete", "duplicate", "insert")

#: Пустые теги (без закрывающего) и теги с «сырым» текстом внутри.
_VOID_TAGS = frozenset({
    "area", "base", "br", "col", "embed", "hr", "img", "input", "link",
    "meta", "param", "source", "track", "wbr",
})
_RAW_TEXT_TAGS = frozenset({"script", "style", "textarea", "title"})

#: Что вообще показываем в панели блоков: то, что видно и имеет смысл двигать.
BLOCK_TAGS = frozenset({
    "section", "header", "footer", "main", "nav", "article", "aside", "div",
    "h1", "h2", "h3", "h4", "h5", "h6", "p", "button", "a", "img", "ul", "ol",
    "li", "form", "figure", "blockquote", "table", "span", "label", "input",
    "textarea", "select", "video",
})

#: Роль блока для панели (человеческое слово вместо тега).
_ROLES: dict[str, str] = {
    "h1": "heading", "h2": "heading", "h3": "heading", "h4": "heading",
    "h5": "heading", "h6": "heading", "p": "text", "span": "text",
    "button": "button", "a": "link", "img": "image", "figure": "image",
    "video": "video", "input": "field", "textarea": "field", "select": "field",
    "label": "label", "ul": "list", "ol": "list", "li": "item",
    "table": "table", "form": "form", "blockquote": "quote",
    "header": "section", "footer": "section", "main": "section",
    "nav": "section", "section": "section", "article": "section",
    "aside": "section", "div": "block",
}

#: CSS-свойства, которые разрешает красить визуальный редактор.
_STYLE_PROPS = frozenset({
    "color", "background", "background-color", "background-image", "font-size",
    "font-weight", "font-family", "font-style", "line-height", "letter-spacing",
    "text-align", "text-decoration", "text-transform", "padding", "margin",
    "border", "border-radius", "border-color", "border-width", "border-style",
    "width", "min-width", "max-width", "height", "min-height", "max-height",
    "display", "gap", "opacity", "box-shadow", "align-items", "justify-content",
    "flex-direction", "flex-wrap", "position", "overflow", "cursor",
    "object-fit", "visibility", "z-index", "white-space",
})
_STYLE_PREFIXES = (
    "padding-", "margin-", "border-", "font-", "background-", "flex-", "grid-", "text-",
)
#: Подстроки, которых не должно быть в значении CSS: инъекция и внешние ресурсы.
_BAD_CSS = (";", "{", "}", "@", "<", ">", "\\", "url(", "expression", "javascript",
            "vbscript", "/*")

_RE_PROP = re.compile(r"^[a-z][a-z-]{1,31}$")
_RE_SEL = re.compile(
    r"^(?:(?P<tag>[A-Za-z][\w-]*))?(?:\.(?P<cls>[\w-]+))?(?::nth\((?P<nth>\d+)\))?$",
)
_RE_BAD_TAG = re.compile(
    r"<\s*(script|iframe|object|embed|link|meta|base|style)\b", re.IGNORECASE,
)
_RE_BAD_ATTR = re.compile(r"\son[a-z]+\s*=", re.IGNORECASE)
_RE_BAD_URI = re.compile(r"(javascript|vbscript|data:text/html)\s*:", re.IGNORECASE)


# ------------------------------------------------------------------ дерево разметки


@dataclass(eq=False)
class _Text:
    """Кусок текста (или комментарий/doctype) ровно как в исходном файле."""

    raw: str


@dataclass(eq=False)
class _El:
    """Элемент разметки: исходный открывающий тег, дети и закрывающий тег."""

    tag: str
    attrs: dict[str, str] = field(default_factory=dict)
    open_raw: str = ""
    close_raw: str = ""
    children: list[Any] = field(default_factory=list)
    self_closing: bool = False


class _OpenTag(HTMLParser):
    """Атрибуты одного открывающего тега — тем же парсером, что у браузера."""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.tag = ""
        self.attrs: dict[str, str] = {}
        self.self_closing = False

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        self._absorb(tag, attrs)

    def handle_startendtag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        self._absorb(tag, attrs)
        self.self_closing = True

    def _absorb(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        self.tag = (tag or "").lower()
        for name, value in attrs or []:
            low = (name or "").lower()
            if low:
                self.attrs[low] = value or ""


def _tag_end(text: str, start: int) -> int:
    """Конец тега, начиная с `<`: `>` внутри кавычек атрибутов не в счёт."""
    quote = ""
    i = start + 1
    n = len(text)
    while i < n:
        ch = text[i]
        if quote:
            if ch == quote:
                quote = ""
        elif ch in ("'", '"'):
            quote = ch
        elif ch == ">":
            return i + 1
        i += 1
    return -1


def _tokens(text: str) -> list[tuple[int, int, str]]:
    """Куски-теги текста: `(начало, конец, вид)`; вид — `open` | `close` | `other`."""
    out: list[tuple[int, int, str]] = []
    i = 0
    n = len(text)
    while i < n:
        lt = text.find("<", i)
        if lt < 0 or lt + 1 >= n:
            break
        nxt = text[lt + 1]
        if text.startswith("<!--", lt):
            end = text.find("-->", lt + 4)
            end = n if end < 0 else end + 3
            out.append((lt, end, "other"))
            i = end
            continue
        if nxt in "!?":
            end = text.find(">", lt)
            end = n if end < 0 else end + 1
            out.append((lt, end, "other"))
            i = end
            continue
        if nxt == "/":
            end = text.find(">", lt)
            end = n if end < 0 else end + 1
            out.append((lt, end, "close"))
            i = end
            continue
        if not nxt.isalpha():
            i = lt + 1
            continue
        end = _tag_end(text, lt)
        if end < 0:
            i = lt + 1
            continue
        out.append((lt, end, "open"))
        i = end
    return out


def _parse_open(raw: str) -> tuple[str, dict[str, str], bool]:
    """Тег, атрибуты и признак «самозакрытый» для одного открывающего тега."""
    parser = _OpenTag()
    try:
        parser.feed(raw)
        parser.close()
    except Exception:  # noqa: BLE001 — кривой тег не должен ронять разбор
        return "", {}, False
    tag = parser.tag
    closed = parser.self_closing or raw.rstrip().endswith("/>") or tag in _VOID_TAGS
    return tag, parser.attrs, closed


def _close_name(raw: str) -> str:
    """Имя тега из `</div>` (или пустая строка)."""
    body = raw[2:]
    body = body.split(">", 1)[0]
    return body.strip().strip("/").split()[0].lower() if body.strip() else ""


def _find_close(text: str, tag: str, from_pos: int) -> tuple[int, int] | None:
    """Где закрывается «сырой» тег (`script`, `style`, `textarea`, `title`)."""
    low = text.lower()
    key = f"</{tag}"
    pos = from_pos
    while True:
        at = low.find(key, pos)
        if at < 0:
            return None
        after = low[at + len(key) : at + len(key) + 1]
        if after in ("", ">", " ", "\t", "\n", "/"):
            end = text.find(">", at)
            return at, (len(text) if end < 0 else end + 1)
        pos = at + len(key)


def parse_html(text: str) -> _El:
    """Дерево разметки с исходными кусками текста в каждом узле.

    Разбор терпимый: незакрытый тег закрывается концом родителя, лишний
    закрывающий остаётся текстом. Кривой HTML не повод падать — операции
    всё равно применяются к тому, что разобралось.
    """
    root = _El(tag="#document")
    stack: list[_El] = [root]
    pos = 0
    for start, end, kind in _tokens(text):
        if start < pos:
            # Закрывающий тег «сырого» элемента уже съеден вместе с содержимым.
            continue
        parent = stack[-1]
        if start > pos:
            parent.children.append(_Text(text[pos:start]))
        raw = text[start:end]
        if kind == "open":
            tag, attrs, closed = _parse_open(raw)
            node = _El(tag=tag, attrs=attrs, open_raw=raw, self_closing=closed)
            parent.children.append(node)
            if tag in _RAW_TEXT_TAGS and not closed:
                found = _find_close(text, tag, end)
                if found is None:
                    node.children.append(_Text(text[end:]))
                    pos = len(text)
                else:
                    close_start, close_end = found
                    if close_start > end:
                        node.children.append(_Text(text[end:close_start]))
                    node.close_raw = text[close_start:close_end]
                    pos = close_end
                continue
            if not closed:
                stack.append(node)
            pos = end
            continue
        if kind == "close":
            name = _close_name(raw)
            idx = next(
                (k for k in range(len(stack) - 1, 0, -1) if stack[k].tag == name), None,
            )
            if idx is None:
                parent.children.append(_Text(raw))
            else:
                for k in range(len(stack) - 1, idx, -1):
                    stack[k].close_raw = ""
                stack[idx].close_raw = raw
                del stack[idx:]
            pos = end
            continue
        parent.children.append(_Text(raw))
        pos = end
    if pos < len(text):
        stack[-1].children.append(_Text(text[pos:]))
    return root


def render(node: _El | _Text) -> str:
    """Собрать разметку обратно из дерева (исходные куски — как были)."""
    if isinstance(node, _Text):
        return node.raw
    return node.open_raw + "".join(render(c) for c in node.children) + node.close_raw


_AMP = "&" + "amp;"
_QUOT = "&" + "quot;"
_LT = "&" + "lt;"


def _attr_escape(value: str) -> str:
    """Экранировать значение атрибута для записи в разметку."""
    return str(value).replace("&", _AMP).replace('"', _QUOT).replace("<", _LT)


def _open_tag(tag: str, attrs: dict[str, str], *, self_closing: bool = False) -> str:
    """Открывающий тег из словаря атрибутов (порядок — как в словаре)."""
    parts = [f"<{tag}"]
    for name, value in attrs.items():
        parts.append(f' {name}="{_attr_escape(value)}"')
    parts.append(" />" if self_closing else ">")
    return "".join(parts)


def _iter_elements(root: _El) -> Iterator[tuple[_El, _El]]:
    """Все элементы документа по порядку вместе с их родителем."""
    for child in root.children:
        if isinstance(child, _El):
            yield child, root
            yield from _iter_elements(child)


def _classes(el: _El) -> list[str]:
    return [c for c in str(el.attrs.get("class", "")).split() if c]


def _first_class(el: _El) -> str:
    return (_classes(el) or [""])[0]


def find_element(root: _El, selector: str) -> tuple[_El, _El] | None:
    """Элемент и его родитель по селектору: `#id`, `tag`, `.cls`, `tag.cls:nth(n)`."""
    sel = str(selector or "").strip()
    if not sel:
        return None
    if sel.startswith("#"):
        wanted = sel[1:].strip()
        if not wanted:
            return None
        for el, parent in _iter_elements(root):
            if el.attrs.get("id") == wanted:
                return el, parent
        return None
    match = _RE_SEL.match(sel)
    if not match or not (match.group("tag") or match.group("cls")):
        return None
    tag = (match.group("tag") or "").lower()
    cls = match.group("cls") or ""
    nth = int(match.group("nth") or 0)
    seen = 0
    for el, parent in _iter_elements(root):
        if tag and el.tag != tag:
            continue
        if cls and cls not in _classes(el):
            continue
        if seen == nth:
            return el, parent
        seen += 1
    return None


def selector_of(root: _El, wanted: _El) -> str:
    """Однозначный селектор элемента: `#id`, иначе `tag.class:nth(n)`."""
    ident = str(wanted.attrs.get("id", "") or "")
    if ident:
        return f"#{ident}"
    counts: dict[tuple[str, str], int] = {}
    for el, _parent in _iter_elements(root):
        key = (el.tag, _first_class(el))
        nth = counts.get(key, 0)
        counts[key] = nth + 1
        if el is wanted:
            kind = f"{el.tag}.{key[1]}" if key[1] else el.tag
            return f"{kind}:nth({nth})"
    return ""


# ---------------------------------------------------------------- описание страницы


@dataclass(frozen=True)
class Block:
    """Один блок страницы для панели визуального редактора."""

    selector: str = ""
    tag: str = ""
    id: str = ""
    cls: str = ""
    role: str = "block"
    text: str = ""
    depth: int = 0

    def as_dict(self) -> dict[str, Any]:
        return {
            "selector": self.selector, "tag": self.tag, "id": self.id, "cls": self.cls,
            "role": self.role, "text": self.text, "depth": self.depth,
        }


def _text_of(el: _El, limit: int = MAX_TEXT) -> str:
    """Видимый текст элемента (скрипты и стили не читаем)."""
    parts: list[str] = []

    def walk(node: _El | _Text) -> None:
        if isinstance(node, _Text):
            parts.append(node.raw)
            return
        if node.tag in _RAW_TEXT_TAGS:
            return
        for child in node.children:
            walk(child)

    for child in el.children:
        walk(child)
    text = " ".join("".join(parts).split())
    return text[:limit] + ("…" if len(text) > limit else "")


def outline(root: _El, *, limit: int = MAX_ITEMS) -> list[Block]:
    """Что на странице можно двигать и править: блоки со своими селекторами."""
    counts: dict[tuple[str, str], int] = {}
    depth: dict[int, int] = {}
    blocks: list[Block] = []
    for el, parent in _iter_elements(root):
        key = (el.tag, _first_class(el))
        nth = counts.get(key, 0)
        counts[key] = nth + 1
        depth[id(el)] = depth.get(id(parent), 0) + 1 if parent.tag != "#document" else 1
        if el.tag not in BLOCK_TAGS:
            continue
        ident = str(el.attrs.get("id", "") or "")
        if ident:
            selector = f"#{ident}"
        else:
            kind = f"{el.tag}.{key[1]}" if key[1] else el.tag
            selector = f"{kind}:nth({nth})"
        blocks.append(Block(
            selector=selector, tag=el.tag, id=ident, cls=" ".join(_classes(el))[:MAX_TEXT],
            role=_ROLES.get(el.tag, "block"), text=_text_of(el), depth=depth[id(el)],
        ))
        if len(blocks) >= limit:
            break
    return blocks


# ------------------------------------------------------------------- операции


def _parse_style(text: str) -> dict[str, str]:
    """`style="color: red; width: 10px"` → словарь свойств."""
    out: dict[str, str] = {}
    for part in str(text or "").split(";"):
        name, _, value = part.partition(":")
        key = name.strip().lower()
        if key and value.strip():
            out[key] = value.strip()
    return out


def _safe_prop(name: str) -> bool:
    if not _RE_PROP.fullmatch(name):
        return False
    return name in _STYLE_PROPS or name.startswith(_STYLE_PREFIXES)


def _safe_value(value: str) -> bool:
    if not value or len(value) > MAX_VALUE:
        return False
    low = value.lower()
    return not any(bad in low for bad in _BAD_CSS)


def _unsafe_fragment(text: str) -> str:
    """Причина отказа вставке разметки (или пустая строка)."""
    if _RE_BAD_TAG.search(text):
        return "во вставке есть тег вне разрешённых (script/iframe/object/style/…)"
    if _RE_BAD_ATTR.search(text):
        return "во вставке есть обработчик on* — разметка с кодом не вставляется"
    if _RE_BAD_URI.search(text):
        return "во вставке есть ссылка javascript:/data:text/html"
    return ""


def _unclosed(node: _El) -> list[str]:
    """Незакрытые теги фрагмента (вставка не должна ломать документ)."""
    bad: list[str] = []
    stack = [node]
    while stack:
        cur = stack.pop()
        if cur.tag != "#document" and not cur.self_closing and not cur.close_raw:
            bad.append(cur.tag)
        stack.extend(c for c in cur.children if isinstance(c, _El))
    return bad


def _all_ids(root: _El) -> set[str]:
    return {
        str(el.attrs.get("id", "")) for el, _parent in _iter_elements(root)
        if el.attrs.get("id")
    }


def _dedupe_ids(node: _El, taken: set[str]) -> None:
    """Клон не должен приносить второй такой же id: даём суффикс `-copy`."""
    ident = str(node.attrs.get("id", "") or "")
    if ident:
        fresh = f"{ident}-copy"
        k = 2
        while fresh in taken:
            fresh = f"{ident}-copy{k}"
            k += 1
        node.attrs["id"] = fresh
        node.open_raw = _open_tag(node.tag, node.attrs, self_closing=node.self_closing)
        taken.add(fresh)
    for child in node.children:
        if isinstance(child, _El):
            _dedupe_ids(child, taken)


def apply_one(root: _El, kind: str, op: dict[str, Any]) -> tuple[bool, str]:
    """Одна операция над деревом. Возвращает (получилось, что сделано или почему нет)."""
    if kind == "insert":
        return _op_insert(root, op)
    target = str(op.get("target") or op.get("selector") or "").strip()
    found = find_element(root, target)
    if found is None:
        return False, f"элемент «{target or '—'}» не найден в разметке"
    el, parent = found
    if kind == "move":
        return _op_move(root, el, parent, op, target)
    if kind == "text":
        return _op_text(el, op, target)
    if kind == "style":
        return _op_style(el, op, target)
    if kind == "delete":
        parent.children.remove(el)
        return True, f"удалён {target}"
    if kind == "duplicate":
        return _op_duplicate(root, el, parent, target)
    return False, f"неизвестная операция «{kind}»"


def _op_move(
    root: _El, el: _El, parent: _El, op: dict[str, Any], target: str,
) -> tuple[bool, str]:
    """Перетаскивание: переставить элемент рядом с якорем внутри одного родителя."""
    before = str(op.get("before") or "").strip()
    after = str(op.get("after") or "").strip()
    anchor_sel = before or after
    if not anchor_sel:
        return False, "нужно «before» или «after»: куда перетащить"
    anchor = find_element(root, anchor_sel)
    if anchor is None:
        return False, f"якорь «{anchor_sel}» не найден в разметке"
    anchor_el, anchor_parent = anchor
    if anchor_parent is not parent:
        return False, "перетаскивание между контейнерами не поддерживается"
    if anchor_el is el:
        return False, "цель и якорь — один и тот же элемент"
    parent.children.remove(el)
    idx = parent.children.index(anchor_el)
    parent.children.insert(idx + (0 if before else 1), el)
    return True, f"переставлен {target} {'до' if before else 'после'} {anchor_sel}"


def _op_text(el: _El, op: dict[str, Any], target: str) -> tuple[bool, str]:
    """Переписать текст элемента целиком (вложенные теги при этом исчезают)."""
    if el.self_closing:
        return False, "у элемента нет содержимого (пустой тег)"
    raw = op.get("value") if op.get("value") is not None else op.get("text")
    value = str(raw if raw is not None else "").strip()[:MAX_TEXT * 20]
    if not value:
        return False, "нужен текст в «value»"
    nested = sum(1 for c in el.children if isinstance(c, _El))
    el.children = [_Text(html_lib.escape(value))]
    tail = f" (заменено вложенных тегов: {nested})" if nested else ""
    return True, f"текст {target}{tail}"


def _op_style(el: _El, op: dict[str, Any], target: str) -> tuple[bool, str]:
    """Покрасить элемент: слияние с текущим `style`, значения — по белому списку."""
    raw_set = op.get("set")
    if not isinstance(raw_set, dict) or not raw_set:
        return False, "нужен «set»: {свойство: значение}"
    current = _parse_style(str(el.attrs.get("style", "") or ""))
    changed: list[str] = []
    for prop, value in list(raw_set.items())[:12]:
        name = str(prop).strip().lower()
        if not _safe_prop(name):
            return False, f"свойство «{name[:40]}» не из белого списка"
        text_value = " ".join(str(value or "").split())[:MAX_VALUE]
        if not text_value:
            current.pop(name, None)
        else:
            if not _safe_value(text_value):
                return False, f"значение «{text_value[:40]}» недопустимо"
            current[name] = text_value
        changed.append(name)
    if current:
        el.attrs["style"] = "; ".join(f"{k}: {v}" for k, v in current.items())
    else:
        el.attrs.pop("style", None)
    el.open_raw = _open_tag(el.tag, el.attrs, self_closing=el.self_closing)
    return True, f"стиль {target}: {', '.join(changed)}"


def _op_duplicate(root: _El, el: _El, parent: _El, target: str) -> tuple[bool, str]:
    """Клонировать элемент рядом с ним; id клона получает суффикс `-copy`."""
    clone_root = parse_html(render(el))
    nodes = [c for c in clone_root.children if isinstance(c, _El)]
    if not nodes:
        return False, "нечего клонировать: элемент пуст"
    taken = _all_ids(root)
    for node in nodes:
        _dedupe_ids(node, taken)
    idx = parent.children.index(el)
    parent.children[idx + 1 : idx + 1] = nodes
    return True, f"дубликат {target}"


def _op_insert(root: _El, op: dict[str, Any]) -> tuple[bool, str]:
    """Вставить разметку рядом с элементом (`after`/`before`) или внутрь (`inside`)."""
    fragment = str(op.get("html") or "").strip()
    if not fragment:
        return False, "нужен «html»: что вставить"
    if len(fragment) > 4000:
        return False, "вставка больше 4000 символов — это уже не блок, а страница"
    reason = _unsafe_fragment(fragment)
    if reason:
        return False, reason
    parsed = parse_html(fragment)
    nodes = [c for c in parsed.children if isinstance(c, _El)]
    if not nodes:
        return False, "во вставке нет ни одного тега"
    unclosed = _unclosed(parsed)
    if unclosed:
        return False, f"во вставке не закрыты теги: {', '.join(sorted(set(unclosed))[:4])}"
    inside = str(op.get("inside") or "").strip()
    anchor_sel = str(op.get("after") or op.get("before") or "").strip()
    if inside:
        found = find_element(root, inside)
        if found is None:
            return False, f"элемент «{inside}» не найден в разметке"
        el, _parent = found
        el.children.extend(nodes)
        return True, f"вставлено внутрь {inside} (узлов: {len(nodes)})"
    if not anchor_sel:
        return False, "нужно «after», «before» или «inside»: куда вставить"
    found = find_element(root, anchor_sel)
    if found is None:
        return False, f"якорь «{anchor_sel}» не найден в разметке"
    el, parent = found
    idx = parent.children.index(el) + (0 if op.get("before") else 1)
    parent.children[idx:idx] = nodes
    side = "до" if op.get("before") else "после"
    return True, f"вставлено {side} {anchor_sel} (узлов: {len(nodes)})"


# ------------------------------------------------------------------ ход редактора


class VisualResult(ChatResult):
    """Итог хода визуального редактора: тот же `ChatResult` плюс список операций."""

    ops: list[str] = Field(default_factory=list)
    file: str = ""


def _read(path: Path) -> str:
    try:
        return path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return ""


def _stored(result: VisualResult) -> dict:
    """Ход для истории: диффы подрезаны, лишнего не храним (как в L82)."""
    turn = result.model_dump()
    for change in turn.get("changes") or []:
        diff = str(change.get("diff") or "")
        limit = chat_edit.MAX_STORED_DIFF
        change["diff"] = diff[:limit] + ("\n… (обрезано)" if len(diff) > limit else "")
    return turn


def apply_ops(
    workdir_root: Path | str,
    project_id: str,
    ops: list[dict[str, Any]] | tuple[dict[str, Any], ...],
    *,
    file: str = "",
    deploy: bool = False,
    settings: Any = None,
) -> VisualResult:
    """Ход визуального редактора: операции → разметка → дифф → проверки → превью.

    Модель не вызывается: «перетащить» и «покрасить» — детерминированные
    правки HTML. Дальше всё как у чат-правки L82: файл пишется с «до-снимком»,
    проверяется формат и связность, история пополняется, откат — `revert_last`.
    """
    at = datetime.now(UTC).isoformat()
    root = Path(workdir_root) / project_id
    preview_url = quickstart.preview_url(project_id) if project_id else ""
    if not root.is_dir():
        return VisualResult(
            ok=False, project_id=project_id, preview_url="", at=at,
            errors=[f"проект {project_id} не найден в workdir_root"],
        )
    rel = (
        clean_relative_path(str(file or ""))
        or quickstart.preview_entry(workdir_root, project_id)
        or DEFAULT_FILE
    )
    if not chat_edit.is_editable(rel) or Path(rel).suffix.lower() not in (".html", ".htm"):
        return VisualResult(
            ok=False, project_id=project_id, preview_url=preview_url, at=at,
            errors=["визуальный редактор правит только HTML продукта"],
        )
    source = root / rel
    if not source.is_file():
        return VisualResult(
            ok=False, project_id=project_id, preview_url=preview_url, at=at,
            errors=[f"файл {rel} не найден в продукте"],
        )
    text = _read(source)
    doc = parse_html(text)
    notes: list[str] = []
    errors: list[str] = []
    raw_ops = list(ops or [])
    if not raw_ops:
        errors.append("нет операций: перетащите блок или поправьте текст")
    for i, op in enumerate(raw_ops[:MAX_OPS], start=1):
        if not isinstance(op, dict):
            errors.append(f"операция {i}: не объект")
            continue
        kind = str(op.get("op") or "").strip().lower()
        if kind not in OPS:
            errors.append(f"операция {i}: неизвестный вид «{kind or 'пусто'}»")
            continue
        ok, note = apply_one(doc, kind, op)
        if ok:
            notes.append(f"{kind}: {note}")
        else:
            errors.append(f"операция {i} ({kind}): {note}")
    new_text = render(doc) if notes else text
    stamp = datetime.now(UTC).strftime("%Y%m%d-%H%M%S-%f")
    changes: list[Any] = []
    backup = ""
    if notes and new_text != text:
        changes, backup = chat_edit.apply_edits(
            root,
            [FileEdit(path=rel, content=new_text,
                      summary=f"визуальная правка: операций {len(notes)}")],
            stamp=stamp,
        )
    touched = [c.path for c in changes if c.action in ("created", "updated", "deleted")]
    format_errors, wiring = chat_edit.run_checks(root, touched)
    if deploy and touched:
        deploy_payload = chat_edit.deploy_now(settings, project_id)
    elif deploy:
        deploy_payload = {"status": "skipped", "reason": "no_changes"}
    else:
        deploy_payload = {"status": "skipped", "reason": "not_requested"}
    entry = quickstart.preview_entry(workdir_root, project_id)
    reply = "; ".join(notes)[: chat_edit.MAX_REPLY_CHARS]
    result = VisualResult(
        ok=not errors and not format_errors, project_id=project_id,
        message=f"операций: {len(raw_ops)}", reply=reply, changes=changes,
        changed=touched, errors=errors + format_errors, wiring=wiring, entry=entry,
        preview_url=preview_url if entry else "", deploy=deploy_payload,
        backup=backup, at=at, ops=notes[:MAX_OPS], file=rel,
    )
    chat_edit.append_history(root, _stored(result))
    logger.info("%s", result.as_line())
    return result


def outline_payload(workdir_root: Path | str, project_id: str, *, file: str = "") -> dict:
    """Снимок для страницы редактора: готов ли превью и какие блоки на странице."""
    root = Path(workdir_root) / project_id
    entry = quickstart.preview_entry(workdir_root, project_id)
    if not root.is_dir() or not entry:
        return {
            "project_id": project_id, "ready": False, "entry": entry, "file": "",
            "preview_url": "", "blocks": [],
        }
    rel = clean_relative_path(str(file or "")) or entry
    doc = parse_html(_read(root / rel))
    return {
        "project_id": project_id, "ready": True, "entry": entry, "file": rel,
        "preview_url": quickstart.preview_url(project_id),
        "blocks": [b.as_dict() for b in outline(doc)],
    }


# -------------------------------------------------------------------- страница


_PAGE = """<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Visual editor — __PROJECT__</title>
<style>
  :root { color-scheme: light dark; }
  * { box-sizing: border-box; }
  body { margin: 0; font: 14px/1.45 system-ui, -apple-system, Segoe UI, sans-serif; }
  header { display: flex; gap: 12px; align-items: center; flex-wrap: wrap;
    padding: 10px 14px; border-bottom: 1px solid #8884; }
  header h1 { margin: 0; font-size: 15px; font-weight: 600; }
  header .grow { flex: 1 1 auto; }
  button { font: inherit; padding: 6px 10px; border-radius: 8px;
    border: 1px solid #8886; background: transparent; cursor: pointer; min-height: 32px; }
  button.primary { background: #4f46e5; border-color: #4f46e5; color: #fff; }
  main { display: grid; grid-template-columns: minmax(280px, 340px) 1fr;
    height: calc(100vh - 52px); }
  aside { border-right: 1px solid #8884; overflow: auto; padding: 10px; }
  aside h2 { font-size: 12px; text-transform: uppercase; letter-spacing: .06em;
    opacity: .65; margin: 0 0 8px; }
  .muted { opacity: .65; font-size: 12px; }
  #ve-list { list-style: none; margin: 0; padding: 0; }
  .ve-item { border: 1px solid #8885; border-radius: 8px; padding: 6px 8px;
    margin-bottom: 6px; cursor: grab; background: #8881; }
  .ve-item.sel { border-color: #4f46e5; box-shadow: 0 0 0 1px #4f46e5 inset; }
  .ve-item.over { border-style: dashed; border-color: #4f46e5; }
  .ve-item.dragging { opacity: .45; }
  .ve-tag { font-weight: 600; }
  .ve-role { opacity: .6; font-size: 12px; }
  .ve-text { font-size: 12px; opacity: .8; overflow: hidden;
    text-overflow: ellipsis; white-space: nowrap; }
  #ve-tools { margin-top: 12px; border-top: 1px solid #8884; padding-top: 10px; }
  #ve-tools label { display: block; font-size: 12px; opacity: .8; margin-top: 8px; }
  #ve-tools input, #ve-tools textarea { width: 100%; font: inherit; padding: 5px 7px;
    border-radius: 8px; border: 1px solid #8886; background: transparent; color: inherit; }
  #ve-tools .row { display: flex; gap: 6px; flex-wrap: wrap; margin-top: 8px; }
  #ve-stage { position: relative; background: #8881; }
  #ve-frame { width: 100%; height: 100%; border: 0; background: #fff; }
  #ve-note { margin: 0; padding: 8px 14px; font-size: 12px; border-bottom: 1px solid #8884; }
  #ve-note.bad { background: #fee2e2; color: #991b1b; }
  #ve-diff { margin: 0; padding: 10px 14px; max-height: 180px; overflow: auto;
    font: 12px/1.4 ui-monospace, SFMono-Regular, Menlo, monospace;
    border-top: 1px solid #8884; white-space: pre; }
  @media (max-width: 860px) {
    main { grid-template-columns: 1fr; height: auto; }
    aside { border-right: 0; border-bottom: 1px solid #8884; max-height: 45vh; }
    #ve-stage { height: 60vh; }
  }
</style>
</head>
<body data-project="__PROJECT__">
<header>
  <h1>Visual editor · __PROJECT__</h1>
  <span class="grow"></span>
  <button data-action="ve-reload" title="Reload the preview and the blocks">Reload</button>
  <button data-action="ve-undo" title="Undo the last edit (same backup)">Undo last edit</button>
  <a class="muted" href="__PREVIEW_URL__" target="_blank" rel="noopener">Open preview</a>
</header>
<p id="ve-note" hidden>__HINT__</p>
<main>
  <aside>
    <h2>Blocks</h2>
    <p class="muted">Drag a block to reorder it, click to select it, or pick an element
      right inside the preview.</p>
    <ul id="ve-list"></ul>
    <div id="ve-tools" hidden>
      <h2>Selected: <span id="ve-selected">—</span></h2>
      <label>Text
        <textarea id="ve-text" rows="2"></textarea>
      </label>
      <div class="row">
        <button class="primary" data-action="ve-text">Apply text</button>
      </div>
      <label>Background</label>
      <div class="row">
        <input type="color" id="ve-bg" value="#ffffff">
        <button data-action="ve-bg">Paint background</button>
      </div>
      <label>Colour</label>
      <div class="row">
        <input type="color" id="ve-color" value="#111111">
        <button data-action="ve-color">Paint text</button>
      </div>
      <label>Font size (px)</label>
      <div class="row">
        <input type="number" id="ve-size" value="16" min="8" max="96" step="1">
        <button data-action="ve-size">Set size</button>
      </div>
      <label>Insert HTML after this block</label>
      <textarea id="ve-insert" rows="2" placeholder="New heading or a small snippet"></textarea>
      <div class="row">
        <button data-action="ve-insert">Insert</button>
        <button data-action="ve-duplicate">Duplicate</button>
        <button data-action="ve-delete">Delete</button>
      </div>
    </div>
  </aside>
  <section id="ve-stage">
    <iframe id="ve-frame" src="__PREVIEW_URL__" title="Live preview"></iframe>
  </section>
</main>
<pre id="ve-diff" hidden></pre>
<script>
(function () {
  "use strict";
  var project = document.body.getAttribute("data-project") || "";
  var list = document.getElementById("ve-list");
  var tools = document.getElementById("ve-tools");
  var frame = document.getElementById("ve-frame");
  var note = document.getElementById("ve-note");
  var diffBox = document.getElementById("ve-diff");
  var selectedBox = document.getElementById("ve-selected");
  var blocks = [];
  var selected = "";
  var dragFrom = "";

  var AMP = "&" + "amp;";
  var LT = "&" + "lt;";
  var GT = "&" + "gt;";
  var QUOT = "&" + "quot;";

  function esc(value) {
    return String(value === null || value === undefined ? "" : value)
      .replace(/&/g, AMP).replace(/</g, LT).replace(/>/g, GT)
      .replace(/"/g, QUOT);
  }

  function say(text, bad) {
    note.hidden = !text;
    note.className = bad ? "bad" : "";
    note.textContent = text || "";
  }

  function previewUrl(base) {
    var url = base || ("/preview/" + encodeURIComponent(project) + "/");
    return url + (url.indexOf("?") < 0 ? "?" : "&") + "t=" + Date.now();
  }

  function reloadPreview(base) {
    frame.src = previewUrl(base);
  }

  function select(selector) {
    selected = selector || "";
    selectedBox.textContent = selected || "—";
    tools.hidden = !selected;
    var block = blocks.filter(function (b) { return b.selector === selected; })[0];
    document.getElementById("ve-text").value = block ? (block.text || "") : "";
    draw();
  }

  function draw() {
    list.innerHTML = "";
    blocks.forEach(function (block) {
      var li = document.createElement("li");
      li.className = "ve-item" + (block.selector === selected ? " sel" : "");
      li.setAttribute("draggable", "true");
      li.setAttribute("data-selector", block.selector);
      li.innerHTML = '<span class="ve-tag">' + esc(block.tag) + '</span> ' +
        '<span class="ve-role">' + esc(block.role) + '</span>' +
        '<div class="ve-text">' + esc(block.text || "(no text)") + '</div>';
      li.addEventListener("click", function () { select(block.selector); });
      li.addEventListener("dragstart", function (ev) {
        dragFrom = block.selector;
        if (ev.dataTransfer) {
          ev.dataTransfer.setData("text/plain", block.selector);
          ev.dataTransfer.effectAllowed = "move";
        }
        li.classList.add("dragging");
      });
      li.addEventListener("dragend", function () {
        dragFrom = "";
        li.classList.remove("dragging");
        Array.prototype.forEach.call(list.children, function (node) {
          node.classList.remove("over");
        });
      });
      li.addEventListener("dragover", function (ev) {
        ev.preventDefault();
        li.classList.add("over");
      });
      li.addEventListener("dragleave", function () { li.classList.remove("over"); });
      li.addEventListener("drop", function (ev) {
        ev.preventDefault();
        li.classList.remove("over");
        var from = dragFrom ||
          (ev.dataTransfer ? ev.dataTransfer.getData("text/plain") : "");
        if (!from || from === block.selector) { return; }
        var rect = li.getBoundingClientRect();
        var after = (ev.clientY - rect.top) > rect.height / 2;
        apply([after
          ? { op: "move", target: from, after: block.selector }
          : { op: "move", target: from, before: block.selector }]);
      });
      list.appendChild(li);
    });
  }

  function loadOutline(callback) {
    return fetch("/api/visual/" + encodeURIComponent(project))
      .then(function (res) { return res.json(); })
      .then(function (data) {
        blocks = data.blocks || [];
        if (data.preview_url) { frame.setAttribute("data-preview", data.preview_url); }
        if (!blocks.length) { say(data.ready ? "No editable blocks found." :
          "No preview yet \u2014 build the product first.", true); }
        draw();
        if (typeof callback === "function") { callback(data); }
      })
      .catch(function (err) { say("Outline failed: " + err.message, true); });
  }

  function apply(ops) {
    say("");
    fetch("/api/visual/apply", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ project_id: project, ops: ops }),
    })
      .then(function (res) { return res.json(); })
      .then(function (data) {
        var bits = [];
        if ((data.ops || []).length) { bits.push(data.ops.join(" \u00b7 ")); }
        if ((data.changed || []).length) { bits.push("changed: " + data.changed.join(", ")); }
        if ((data.errors || []).length) { bits.push("errors: " + data.errors.join("; ")); }
        if ((data.wiring || []).length) { bits.push("wiring: " + data.wiring.join("; ")); }
        say(bits.join(" \u2014 "), !data.ok);
        var diffs = (data.changes || []).map(function (c) { return c.diff || ""; })
          .filter(Boolean).join("\\n");
        diffBox.hidden = !diffs;
        diffBox.textContent = diffs;
        if ((data.changed || []).length) { reloadPreview(data.preview_url); }
        loadOutline();
      })
      .catch(function (err) { say("Visual edit failed: " + err.message, true); });
  }

  function selectedOrWarn() {
    if (!selected) { say("Pick a block first.", true); return ""; }
    return selected;
  }

  document.querySelector('[data-action="ve-text"]').addEventListener("click", function () {
    var target = selectedOrWarn();
    if (!target) { return; }
    apply([{ op: "text", target: target, value: document.getElementById("ve-text").value }]);
  });
  document.querySelector('[data-action="ve-bg"]').addEventListener("click", function () {
    var target = selectedOrWarn();
    if (!target) { return; }
    apply([{ op: "style", target: target,
      set: { "background-color": document.getElementById("ve-bg").value } }]);
  });
  document.querySelector('[data-action="ve-color"]').addEventListener("click", function () {
    var target = selectedOrWarn();
    if (!target) { return; }
    apply([{ op: "style", target: target,
      set: { color: document.getElementById("ve-color").value } }]);
  });
  document.querySelector('[data-action="ve-size"]').addEventListener("click", function () {
    var target = selectedOrWarn();
    if (!target) { return; }
    var size = document.getElementById("ve-size").value || "16";
    apply([{ op: "style", target: target, set: { "font-size": size + "px" } }]);
  });
  document.querySelector('[data-action="ve-insert"]').addEventListener("click", function () {
    var target = selectedOrWarn();
    if (!target) { return; }
    var html = document.getElementById("ve-insert").value || "";
    if (!html.trim()) { say("Type a small HTML snippet first.", true); return; }
    apply([{ op: "insert", after: target, html: html }]);
  });
  document.querySelector('[data-action="ve-duplicate"]').addEventListener("click", function () {
    var target = selectedOrWarn();
    if (!target) { return; }
    apply([{ op: "duplicate", target: target }]);
  });
  document.querySelector('[data-action="ve-delete"]').addEventListener("click", function () {
    var target = selectedOrWarn();
    if (!target) { return; }
    apply([{ op: "delete", target: target }]);
  });
  document.querySelector('[data-action="ve-reload"]').addEventListener("click", function () {
    say("");
    reloadPreview(frame.getAttribute("data-preview"));
    loadOutline();
  });
  document.querySelector('[data-action="ve-undo"]').addEventListener("click", function () {
    fetch("/api/chat/" + encodeURIComponent(project) + "/revert", { method: "POST" })
      .then(function (res) { return res.json(); })
      .then(function (data) {
        say(data.ok ? "Undone: " + (data.restored || []).join(", ") :
          "Nothing to undo (" + (data.reason || "no_backup") + ")", !data.ok);
        reloadPreview(frame.getAttribute("data-preview"));
        loadOutline();
      })
      .catch(function (err) { say("Undo failed: " + err.message, true); });
  });

  /* Hovering the preview highlights the element: the files are never touched,
     this is only the parent document poking the same-origin iframe DOM. */
  frame.addEventListener("load", function () {
    try {
      var doc = frame.contentDocument;
      if (!doc) { return; }
      doc.addEventListener("mouseover", function (ev) {
        if (ev.target && ev.target.style) { ev.target.style.outline = "2px dashed #4f46e5"; }
      }, true);
      doc.addEventListener("mouseout", function (ev) {
        if (ev.target && ev.target.style) { ev.target.style.outline = ""; }
      }, true);
      doc.addEventListener("click", function (ev) {
        var node = ev.target;
        if (!node || !node.tagName) { return; }
        var fresh = blocks.filter(function (b) {
          return b.id && node.id === b.id;
        })[0];
        if (fresh) { select(fresh.selector); return; }
      }, true);
    } catch (err) {
      say("Preview is not same-origin: pick blocks from the list.", true);
    }
  });

  loadOutline();
})();
</script>
</body>
</html>
"""


def page(workdir_root: Path | str, project_id: str) -> str:
    """Страница `/edit/<project_id>`: панель блоков и iframe живого превью."""
    ident = str(project_id or "")
    entry = quickstart.preview_entry(workdir_root, ident)
    preview = quickstart.preview_url(ident) if entry else ""
    hint = "" if preview else "No preview yet — build the product first."
    text = _PAGE.replace("__PROJECT__", html_lib.escape(ident, quote=True))
    text = text.replace("__PREVIEW_URL__", html_lib.escape(preview, quote=True))
    return text.replace("__HINT__", html_lib.escape(hint, quote=False))
