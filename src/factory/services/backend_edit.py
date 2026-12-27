"""Конструктор данных и правил продукта (L93): перетащить поле → роут → превью.

L92 научил перетаскивать блоки разметки. Но у продукта-приложения половина
ценности — в бэкенде: таблицы, поля, связи и «кто что видит». Здесь тот же
визуальный редактор, только над данными и правилами, а не над HTML.

Главный принцип — никакой свободной генерации. Код пишется шаблонами по белым
спискам, как каркас L83 и оплата L84:

* **сущности** (`Table`, `Column`) разбираются из `SCHEMA` в `app/db.py`;
* **операции** (`OPS`) — `field.add|drop|type`, `table.add|drop`,
  `route.add|drop`, `rule.set`; имя таблицы и поля — `^[a-z][a-z0-9_]{1,30}$`,
  тип — из `TYPES`, всё остальное отказ;
* **роуты** генерируются целиком в `app/<table>_routes.py` (файл с маркером
  «конструктор данных (L93)») и подключаются в `app/main.py` одной строкой;
* **правило доступа** — `public` / `auth` / `owner`; `owner` требует колонку
  `user_id` и пускает только к своим записям;
* **проверки** — те же, что у L82, плюс L93: синтаксис, имена импортов,
  связность «скрипт ↔ API» и прогон тестов продукта: если до правки они были
  зелёными, а после покраснели — ход отменяется, файлы возвращаются.

Дальше всё как у чат-правок и визуального редактора L92: дифф, «до-снимок» в
`state/chat-backup/`, история в `state/chat.json`, откат `revert_last`,
необязательный деплой.

Честная граница: конструктор поднимает CRUD-слой и правила доступа. Алгоритмы,
интеграции и «посчитать скидку по купону» перетаскиванием не собираются — для
них есть чат-правки L82, которым L93 открыл Python-код продукта.
"""

from __future__ import annotations

import logging
import os
import re
import subprocess
import sys
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from pydantic import Field

from factory.services import api_wiring, chat_edit, quickstart
from factory.services.chat_edit import FileEdit

logger = logging.getLogger("factory.backend_edit")

#: Файлы продукта, с которыми работает конструктор.
DB_FILE = "app/db.py"
MAIN_FILE = "app/main.py"
ROUTES_NAME = "app/{table}_routes.py"
TEST_NAME = "tests/test_{table}.py"

#: Пределы хода: больше — это уже переписывание продукта, а не правка.
MAX_OPS = 16
MAX_TABLES = 40
MAX_COLUMNS = 24
MAX_ROWS_SHOWN = 200

#: Белый список типов полей: вид → (SQL-тип, Python-тип модели).
TYPES: dict[str, tuple[str, str]] = {
    "text": ("TEXT", "str"),
    "integer": ("INTEGER", "int"),
    "boolean": ("INTEGER", "int"),
    "real": ("REAL", "float"),
    "timestamp": ("TEXT", "str"),
}
#: Как ещё называют тип поля (панель, человек, модель).
TYPE_ALIASES: dict[str, str] = {
    "str": "text", "string": "text", "text": "text",
    "int": "integer", "number": "integer", "integer": "integer",
    "float": "real", "real": "real", "double": "real",
    "bool": "boolean", "boolean": "boolean",
    "date": "timestamp", "datetime": "timestamp", "timestamp": "timestamp",
}
#: Значение-образец для сгенерированного теста продукта.
SAMPLE: dict[str, str] = {
    "text": '"Тест"',
    "integer": "1",
    "boolean": "1",
    "real": "1.5",
    "timestamp": '"2024-01-01 00:00:00"',
}
#: Операции конструктора.
OPS = (
    "field.add", "field.drop", "field.type",
    "table.add", "table.drop",
    "route.add", "route.drop", "rule.set",
)
#: Правила доступа роута.
ACCESS = ("public", "auth", "owner")
#: Таблицы каркаса (L83/L84): их не удаляем и ключевые поля не трогаем.
PROTECTED_TABLES = frozenset({"users", "sessions", "orders", "subscriptions"})
LOCKED_COLUMNS = frozenset({"id", "email", "password_hash", "token"})
#: Метка своих файлов: чужой файл с тем же именем конструктор не перетирает.
ROUTES_MARKER = "конструктор данных (L93)"
#: Метка своих тестов: `(L93)` в первой строке docstring.
TESTS_MARKER = "(L93)"

_RE_NAME = re.compile(r"^[a-z][a-z0-9_]{1,30}$")
_RE_TABLE = re.compile(
    r"CREATE\s+TABLE\s+(?:IF\s+NOT\s+EXISTS\s+)?(?P<name>[A-Za-z_]\w*)\s*\("
    r"(?P<body>.*?)\)\s*;",
    re.IGNORECASE | re.DOTALL,
)
_RE_SCHEMA_VAR = re.compile(
    r"""(?P<head>SCHEMA\s*=\s*)(?P<q>\"\"\"|''')(?P<body>.*?)(?P=q)""", re.DOTALL,
)
_RE_COLUMN = re.compile(r"^(?P<name>[A-Za-z_]\w*)\s+(?P<type>[A-Za-z]+)\b(?P<tail>.*)$", re.DOTALL)
_RE_CONSTRAINT = re.compile(r"^(?:FOREIGN\s+KEY|PRIMARY\s+KEY|UNIQUE|CHECK|CONSTRAINT)\b", re.I)
_RE_ACCESS = re.compile(r"^ACCESS\s*=\s*[\"'](?P<name>[a-z]+)[\"']", re.MULTILINE)


# ------------------------------------------------------------------ сущности


@dataclass(frozen=True)
class Column:
    """Колонка таблицы: имя, SQL-тип и всё, что идёт после него."""

    name: str
    sql_type: str = "TEXT"
    tail: str = ""

    @property
    def line(self) -> str:
        """Как колонка выглядит в `CREATE TABLE`."""
        return " ".join(part for part in (self.name, self.sql_type, self.tail) if part)

    @property
    def kind(self) -> str:
        """Вид поля для панели: text | integer | boolean | real | timestamp."""
        sql = (self.sql_type or "").upper()
        if sql in ("INTEGER", "INT"):
            return "integer"
        if sql in ("REAL", "FLOAT", "DOUBLE", "NUMERIC"):
            return "real"
        if "CURRENT_TIMESTAMP" in (self.tail or "").upper():
            return "timestamp"
        return "text"

    def as_dict(self) -> dict[str, str]:
        return {"name": self.name, "type": self.kind, "sql": self.line}


@dataclass
class Table:
    """Таблица схемы продукта: колонки и строки-ограничения как есть."""

    name: str
    columns: list[Column] = field(default_factory=list)
    constraints: list[str] = field(default_factory=list)

    def column(self, name: str) -> Column | None:
        for item in self.columns:
            if item.name == name:
                return item
        return None

    @property
    def fields(self) -> list[Column]:
        """Поля, которые пользователь заполняет: всё, кроме `id`."""
        return [item for item in self.columns if item.name != "id"]

    def as_dict(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "columns": [c.as_dict() for c in self.columns],
            "protected": self.name in PROTECTED_TABLES,
        }


@dataclass
class Doc:
    """Разобранная схема `SCHEMA` из `app/db.py`."""

    tables: dict[str, Table] = field(default_factory=dict)
    chunks: list[str] = field(default_factory=list)
    touched: set[str] = field(default_factory=set)
    added: list[str] = field(default_factory=list)
    removed: set[str] = field(default_factory=set)


# -------------------------------------------------------------------- парсер


def _split_items(body: str) -> list[str]:
    """Тело `CREATE TABLE` → элементы по запятым верхнего уровня."""
    items: list[str] = []
    buf: list[str] = []
    depth = 0
    for char in body or "":
        if char == "(":
            depth += 1
        elif char == ")":
            depth = max(0, depth - 1)
        if char == "," and depth == 0:
            item = "".join(buf).strip()
            if item:
                items.append(item)
            buf = []
            continue
        buf.append(char)
    tail = "".join(buf).strip()
    if tail:
        items.append(tail)
    return items


def _parse_table(match: re.Match[str]) -> Table:
    table = Table(name=match.group("name"))
    for item in _split_items(match.group("body")):
        if _RE_CONSTRAINT.match(item):
            table.constraints.append(item)
            continue
        found = _RE_COLUMN.match(item)
        if not found:
            continue
        tail = " ".join((found.group("tail") or "").split())
        table.columns.append(Column(
            name=found.group("name"),
            sql_type=found.group("type").upper(),
            tail=tail,
        ))
    return table


def parse_schema(text: str) -> Doc:
    """Разобрать `SCHEMA`: таблицы и остальные куски (индексы) — как есть."""
    doc = Doc()
    pos = 0
    for match in _RE_TABLE.finditer(text or ""):
        head = text[pos:match.start()]
        if head:
            doc.chunks.append(head)
        doc.chunks.append(match.group(0))
        table = _parse_table(match)
        doc.tables[table.name] = table
        pos = match.end()
    tail = (text or "")[pos:]
    if tail:
        doc.chunks.append(tail)
    return doc


def render_table(table: Table) -> str:
    """Таблица обратно в SQL (только для изменённых таблиц)."""
    lines = [column.line for column in table.columns] + list(table.constraints)
    body = ",\n".join(f"    {line}" for line in lines)
    return f"CREATE TABLE IF NOT EXISTS {table.name} (\n{body}\n);"


def render_schema(doc: Doc) -> str:
    """Собрать `SCHEMA`: неизменённые куски — байт в байт, изменённые — заново."""
    parts: list[str] = []
    seen: set[str] = set()
    for chunk in doc.chunks:
        match = _RE_TABLE.search(chunk)
        name = match.group("name") if match else ""
        if name and name in doc.removed:
            seen.add(name)
            continue
        if name and name in doc.touched and name in doc.tables:
            parts.append(render_table(doc.tables[name]))
            seen.add(name)
            continue
        parts.append(chunk)
        if name:
            seen.add(name)
    for name in doc.added:
        if name in doc.tables and name not in seen:
            parts.append(f"\n{render_table(doc.tables[name])}\n")
    return "".join(parts)


# ------------------------------------------------------------------ чтение БД


def _read(path: Path) -> str:
    try:
        return path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return ""


def load_db(root: Path) -> tuple[str, Doc] | None:
    """Текст `app/db.py` и разобранная схема — или `None`, если схемы нет."""
    text = _read(root / DB_FILE)
    if not text:
        return None
    match = _RE_SCHEMA_VAR.search(text)
    if not match:
        return None
    return text, parse_schema(match.group("body"))


def _with_schema(text: str, body: str) -> str:
    """Подставить новое тело `SCHEMA` в текст файла."""
    match = _RE_SCHEMA_VAR.search(text)
    if not match:
        return text
    return f"{text[:match.start('body')]}{body}{text[match.end('body'):]}"


def _existing_routes(root: Path) -> dict[str, str]:
    """Наши файлы роутов: таблица → правило доступа (чужие файлы не считаем)."""
    out: dict[str, str] = {}
    app_dir = root / "app"
    if not app_dir.is_dir():
        return out
    for path in sorted(app_dir.glob("*_routes.py")):
        text = _read(path)
        if ROUTES_MARKER not in text[:800]:
            continue
        name = path.name[: -len("_routes.py")]
        found = _RE_ACCESS.search(text)
        out[name] = found.group("name") if found else "auth"
    return out


def _foreign_route(root: Path, table: str) -> str:
    """Причина, по которой роут таблицы нельзя писать (пусто — можно)."""
    rel = ROUTES_NAME.format(table=table)
    path = root / rel
    if path.is_file() and ROUTES_MARKER not in _read(path)[:800]:
        return f"файл {rel} написан не конструктором — правьте его вручную"
    test_rel = TEST_NAME.format(table=table)
    test = root / test_rel
    if test.is_file() and TESTS_MARKER not in _read(test)[:400]:
        return f"файл {test_rel} написан не конструктором — правьте его вручную"
    return ""


# -------------------------------------------------------------------- имена


def _name(raw: Any) -> str:
    """Имя таблицы или поля по белому списку (`""` — не годится)."""
    text = str(raw or "").strip().lower()
    return text if _RE_NAME.match(text) else ""


def _kind(raw: Any) -> str:
    """Вид поля из введённого (`""` — неизвестный тип)."""
    text = str(raw or "").strip().lower()
    if text in TYPES:
        return text
    return TYPE_ALIASES.get(text, "")


def _class_name(table: str) -> str:
    """`order_items` → `OrderItems` (имя pydantic-модели)."""
    return "".join(part.capitalize() for part in table.split("_") if part) or "Item"


def _py_default(kind: str) -> str:
    py = TYPES.get(kind, ("TEXT", "str"))[1]
    return {"str": '""', "int": "0", "float": "0.0"}.get(py, '""')


# ------------------------------------------------------------------- операции


@dataclass
class _State:
    """Что известно о проекте помимо схемы: правила и планы перегенерации."""

    access: dict[str, str] = field(default_factory=dict)
    rebuild: set[str] = field(default_factory=set)
    drop_routes: set[str] = field(default_factory=set)


def _table_of(doc: Doc, op: dict[str, Any]) -> tuple[Table | None, str]:
    name = _name(op.get("table"))
    if not name:
        return None, "нужно имя таблицы: строчные латинские буквы, цифры и _"
    table = doc.tables.get(name)
    if table is None:
        return None, f"таблицы {name} нет в схеме"
    return table, name


def _op_field_add(doc: Doc, op: dict[str, Any], state: _State) -> tuple[bool, str]:
    table, name = _table_of(doc, op)
    if table is None:
        return False, name
    fname = _name(op.get("name"))
    if not fname:
        return False, "нужно имя поля: строчные латинские буквы, цифры и _"
    if table.column(fname) is not None:
        return False, f"поле {name}.{fname} уже есть"
    if len(table.columns) >= MAX_COLUMNS:
        return False, f"в {name} уже {MAX_COLUMNS} полей"
    kind = _kind(op.get("type") or "text")
    if not kind:
        return False, f"неизвестный тип поля: {op.get('type')!r}"
    sql, _py = TYPES[kind]
    tail = "NOT NULL DEFAULT CURRENT_TIMESTAMP" if kind == "timestamp" else ""
    link = _name(op.get("link"))
    if link:
        if link not in doc.tables:
            return False, f"таблицы для связи {link} нет в схеме"
        tail = f"REFERENCES {link}(id)"
        if kind != "timestamp":
            tail += " NOT NULL"
    elif op.get("required") and kind != "timestamp":
        tail = "NOT NULL"
    table.columns.append(Column(name=fname, sql_type=sql, tail=tail))
    doc.touched.add(name)
    if name in state.access:
        state.rebuild.add(name)
    return True, f"поле {name}.{fname} ({kind}) добавлено"


def _op_field_drop(doc: Doc, op: dict[str, Any], state: _State) -> tuple[bool, str]:
    table, name = _table_of(doc, op)
    if table is None:
        return False, name
    fname = _name(op.get("name"))
    column = table.column(fname) if fname else None
    if column is None:
        return False, f"поля {fname or '—'} в {name} нет"
    if fname in LOCKED_COLUMNS:
        return False, f"поле {name}.{fname} — часть входа или сессий, его удалять нельзя"
    table.columns.remove(column)
    doc.touched.add(name)
    if name in state.access:
        state.rebuild.add(name)
    return True, f"поле {name}.{fname} удалено"


def _op_field_type(doc: Doc, op: dict[str, Any], state: _State) -> tuple[bool, str]:
    table, name = _table_of(doc, op)
    if table is None:
        return False, name
    fname = _name(op.get("name"))
    column = table.column(fname) if fname else None
    if column is None:
        return False, f"поля {fname or '—'} в {name} нет"
    if fname in LOCKED_COLUMNS:
        return False, f"тип поля {name}.{fname} менять нельзя"
    kind = _kind(op.get("type"))
    if not kind:
        return False, f"неизвестный тип поля: {op.get('type')!r}"
    sql, _py = TYPES[kind]
    tail = column.tail
    if kind == "timestamp" and "CURRENT_TIMESTAMP" not in tail.upper():
        tail = "NOT NULL DEFAULT CURRENT_TIMESTAMP"
    elif kind != "timestamp" and "CURRENT_TIMESTAMP" in tail.upper():
        tail = ""
    table.columns[table.columns.index(column)] = Column(name=fname, sql_type=sql, tail=tail)
    doc.touched.add(name)
    if name in state.access:
        state.rebuild.add(name)
    return True, f"поле {name}.{fname} теперь {kind}"


def _op_table_add(doc: Doc, op: dict[str, Any], state: _State) -> tuple[bool, str]:
    name = _name(op.get("name"))
    if not name:
        return False, "нужно имя таблицы: строчные латинские буквы, цифры и _"
    if name in doc.tables:
        return False, f"таблица {name} уже есть"
    if len(doc.tables) >= MAX_TABLES:
        return False, f"таблиц уже {MAX_TABLES}"
    fields = [item for item in (op.get("fields") or []) if isinstance(item, dict)]
    if not fields:
        return False, "нужно хотя бы одно поле: {\"name\": \"title\", \"type\": \"text\"}"
    columns = [Column(name="id", sql_type="INTEGER", tail="PRIMARY KEY AUTOINCREMENT")]
    for raw in fields[:MAX_COLUMNS]:
        fname = _name(raw.get("name"))
        kind = _kind(raw.get("type") or "text")
        if not fname or not kind:
            return False, f"поле {raw.get('name')!r} / {raw.get('type')!r} не годится"
        if any(item.name == fname for item in columns):
            return False, f"поле {fname} уже есть"
        sql, _py = TYPES[kind]
        tail = "NOT NULL DEFAULT CURRENT_TIMESTAMP" if kind == "timestamp" else ""
        columns.append(Column(name=fname, sql_type=sql, tail=tail))
    if not any(item.name == "created_at" for item in columns):
        columns.append(Column(
            name="created_at", sql_type="TEXT", tail="NOT NULL DEFAULT CURRENT_TIMESTAMP",
        ))
    doc.tables[name] = Table(name=name, columns=columns)
    doc.touched.add(name)
    doc.added.append(name)
    return True, f"таблица {name} добавлена (полей: {len(columns) - 2})"


def _op_table_drop(doc: Doc, op: dict[str, Any], state: _State) -> tuple[bool, str]:
    name = _name(op.get("name"))
    if not name or name not in doc.tables:
        return False, f"таблицы {name or '—'} нет в схеме"
    if name in PROTECTED_TABLES:
        return False, f"таблица {name} — каркас входа или оплаты, её удалять нельзя"
    doc.tables.pop(name)
    doc.touched.add(name)
    doc.removed.add(name)
    if name in doc.added:
        doc.added.remove(name)
    if name in state.access:
        state.drop_routes.add(name)
    return True, f"таблица {name} удалена"


def _op_route_add(doc: Doc, op: dict[str, Any], state: _State) -> tuple[bool, str]:
    table, name = _table_of(doc, op)
    if table is None:
        return False, name
    if not table.fields:
        return False, f"в {name} нет полей: сначала добавьте поле"
    access = str(op.get("access") or "auth").strip().lower()
    if access not in ACCESS:
        return False, f"правило доступа: одно из {', '.join(ACCESS)}"
    if access == "owner" and table.column("user_id") is None:
        return False, f"для owner нужна колонка user_id: добавьте поле {name}.user_id"
    state.access[name] = access
    state.rebuild.add(name)
    state.drop_routes.discard(name)
    return True, f"роуты {name}: /api/{name} (доступ {access})"


def _op_route_drop(doc: Doc, op: dict[str, Any], state: _State) -> tuple[bool, str]:
    name = _name(op.get("table"))
    if not name:
        return False, "нужно имя таблицы"
    if name not in state.access:
        return False, f"у {name} нет роутов конструктора"
    state.access.pop(name, None)
    state.rebuild.discard(name)
    state.drop_routes.add(name)
    return True, f"роуты {name} убраны"


def _op_rule_set(doc: Doc, op: dict[str, Any], state: _State) -> tuple[bool, str]:
    table, name = _table_of(doc, op)
    if table is None:
        return False, name
    access = str(op.get("access") or "").strip().lower()
    if access not in ACCESS:
        return False, f"правило доступа: одно из {', '.join(ACCESS)}"
    if name not in state.access:
        return False, f"у {name} ещё нет роутов: сначала route.add"
    if access == "owner" and table.column("user_id") is None:
        return False, f"для owner нужна колонка user_id: добавьте поле {name}.user_id"
    state.access[name] = access
    state.rebuild.add(name)
    return True, f"доступ {name}: {access}"


_HANDLERS = {
    "field.add": _op_field_add,
    "field.drop": _op_field_drop,
    "field.type": _op_field_type,
    "table.add": _op_table_add,
    "table.drop": _op_table_drop,
    "route.add": _op_route_add,
    "route.drop": _op_route_drop,
    "rule.set": _op_rule_set,
}


def apply_one(
    doc: Doc, kind: str, op: dict[str, Any], state: _State | None = None
) -> tuple[bool, str]:
    """Выполнить одну операцию над разобранной схемой."""
    handler = _HANDLERS.get(kind)
    if handler is None:
        return False, f"неизвестный вид «{kind or 'пусто'}»"
    return handler(doc, op, state if state is not None else _State())


# ----------------------------------------------------------------- генерация


def _model_fields(table: Table, access: str) -> list[Column]:
    """Поля, которые приходят от клиента: при `owner` без `user_id` (его даёт сессия)."""
    if access == "owner":
        return [column for column in table.fields if column.name != "user_id"]
    return list(table.fields)


def _model_lines(table: Table, access: str) -> str:
    lines = []
    for column in _model_fields(table, access):
        kind = column.kind
        py = TYPES.get(kind, ("TEXT", "str"))[1]
        lines.append(f"    {column.name}: {py} = {_py_default(kind)}")
    return "\n".join(lines) or "    pass"


def _guard_block(access: str) -> str:
    if access == "public":
        return "    return None"
    return (
        "    user = _user(request)\n"
        "    if user is None:\n"
        "        raise HTTPException(status_code=401, detail=\"нужен вход\")\n"
        "    return user"
    )


def _list_block(table: str, access: str) -> str:
    if access == "owner":
        return (
            "    user = _guard(request)\n"
            f"    rows = db.query(\"SELECT * FROM {table} WHERE user_id = ? "
            "ORDER BY id DESC LIMIT 100\", (user[\"id\"],))\n"
            "    return {\"items\": rows}"
        )
    return (
        "    _guard(request)\n"
        f"    rows = db.query(\"SELECT * FROM {table} ORDER BY id DESC LIMIT 100\")\n"
        "    return {\"items\": rows}"
    )


def _create_block(table: str, access: str) -> str:
    head = "    user = _guard(request)" if access == "owner" else "    _guard(request)"
    if access == "owner":
        columns = "    columns = [*FIELDS, \"user_id\"]"
        values = "    values = [payload.model_dump()[name] for name in FIELDS] + [user[\"id\"]]"
    else:
        columns = "    columns = list(FIELDS)"
        values = "    values = [payload.model_dump()[name] for name in FIELDS]"
    return "\n".join([
        head,
        columns,
        values,
        "    if not columns:",
        "        raise HTTPException(status_code=400, detail=\"в таблице нет полей\")",
        "    marks = \", \".join(\"?\" for _ in columns)",
        (
            f"    sql = \"INSERT INTO {table} (\" + \", \".join(columns)"
            " + \") VALUES (\" + marks + \")\""
        ),
        "    return {\"id\": db.execute(sql, tuple(values))}",
    ])


def _delete_block(table: str, access: str) -> str:
    if access != "owner":
        return (
            "    _guard(request)\n"
            f"    db.execute(\"DELETE FROM {table} WHERE id = ?\", (item_id,))\n"
            "    return {\"ok\": True}"
        )
    return "\n".join([
        "    user = _guard(request)",
        f"    rows = db.query(\"SELECT user_id FROM {table} WHERE id = ?\", (item_id,))",
        "    if not rows:",
        "        raise HTTPException(status_code=404, detail=\"записи нет\")",
        "    if rows[0][\"user_id\"] != user[\"id\"]:",
        "        raise HTTPException(status_code=404, detail=\"запись не ваша\")",
        f"    db.execute(\"DELETE FROM {table} WHERE id = ?\", (item_id,))",
        "    return {\"ok\": True}",
    ])


_ROUTES_TEMPLATE = '''"""Роуты `__TABLE__`: чтение и запись (L93).

Файл ведёт конструктор данных (L93): поля и правило доступа меняются в панели
«Данные и правила», руками здесь править не нужно.
Доступ: __ACCESS__ (public — всем, auth — вошедшим, owner — только свои записи).
"""

from __future__ import annotations

from fastapi import APIRouter, HTTPException, Request
from pydantic import BaseModel

from app import db
from app.auth import user_by_token

router = APIRouter(prefix="/api/__TABLE__", tags=["__TABLE__"])
ACCESS = "__ACCESS__"
FIELDS = __FIELDS__


class __CLASS__In(BaseModel):
__MODEL__


def _user(request: Request) -> dict | None:
    """Кто пришёл: сессия из cookie или токен из заголовка `Authorization`."""
    token = request.cookies.get("session") or ""
    header = request.headers.get("authorization") or ""
    if not token and header.lower().startswith("bearer "):
        token = header.split(" ", 1)[1].strip()
    return user_by_token(token) if token else None


def _guard(request: Request) -> dict | None:
    """Правило доступа роута: __ACCESS__."""
__GUARD__


@router.get("")
def list___TABLE__(request: Request) -> dict:
    """Список записей."""
__LIST__


@router.post("", status_code=201)
def create___TABLE__(payload: __CLASS__In, request: Request) -> dict:
    """Новая запись."""
__CREATE__


@router.delete("/{item_id}")
def delete___TABLE__(item_id: int, request: Request) -> dict:
    """Удалить запись."""
__DELETE__
'''


def routes_source(table: Table, access: str) -> str:
    """Файл роутов таблицы: целиком из шаблона, без свободной генерации."""
    fields = tuple(column.name for column in _model_fields(table, access))
    fields_repr = f"({fields[0]!r},)" if len(fields) == 1 else repr(fields)
    text = _ROUTES_TEMPLATE
    for key, value in (
        ("__TABLE__", table.name),
        ("__ACCESS__", access),
        ("__CLASS__", _class_name(table.name)),
        ("__FIELDS__", fields_repr),
        ("__MODEL__", _model_lines(table, access)),
        ("__GUARD__", _guard_block(access)),
        ("__LIST__", _list_block(table.name, access)),
        ("__CREATE__", _create_block(table.name, access)),
        ("__DELETE__", _delete_block(table.name, access)),
    ):
        text = text.replace(key, value)
    return text


_TESTS_TEMPLATE = '''"""Роуты `__TABLE__` (L93): запись и правило доступа `__ACCESS__`.

Тест изолирован: своя временная БД на прогон, файл в рабочем каталоге не нужен.
"""

from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from fastapi.testclient import TestClient  # noqa: E402

from app.main import app  # noqa: E402

EMAIL = "data@example.com"
PASSWORD = "secret123"
SAMPLE = __SAMPLE__


def test_records_are_written_and_read(tmp_path, monkeypatch):
    """Запись создаётся и возвращается в списке."""
    monkeypatch.setenv("DATABASE_URL", f"sqlite:///{tmp_path / 'data.db'}")
    with TestClient(app) as client:
__GUARD_CALL__        created = client.post("/api/__TABLE__", json=SAMPLE)
        assert created.status_code == 201
        assert created.json()["id"] >= 1
        listed = client.get("/api/__TABLE__")
        assert listed.status_code == 200
        assert listed.json()["items"]
__STRANGER__
'''


def _sample_of(table: Table, access: str) -> str:
    for column in _model_fields(table, access):
        if column.kind in SAMPLE:
            return "{" + f'"{column.name}": {SAMPLE[column.kind]}' + "}"
    return "{}"


def tests_source(table: Table, access: str) -> str:
    """Тест продукта на роут таблицы: запись и правило доступа."""
    guard = ""
    if access in ("auth", "owner"):
        guard = (
            "        client.post(\n"
            "            \"/api/auth/register\",\n"
            "            json={\"email\": EMAIL, \"password\": PASSWORD},\n"
            "        )\n"
        )
    stranger = ""
    if access in ("auth", "owner"):
        stranger = (
            "\n\ndef test_stranger_is_refused(tmp_path, monkeypatch):\n"
            f"    \"\"\"Без входа роут закрыт: правило `{access}`.\"\"\"\n"
            "    monkeypatch.setenv(\"DATABASE_URL\", f\"sqlite:///{tmp_path / 'data.db'}\")\n"
            "    with TestClient(app) as client:\n"
            f"        assert client.get(\"/api/{table.name}\").status_code == 401\n"
            f"        assert client.post(\"/api/{table.name}\", json=SAMPLE).status_code == 401\n"
        )
    text = _TESTS_TEMPLATE
    for key, value in (
        ("__TABLE__", table.name),
        ("__ACCESS__", access),
        ("__SAMPLE__", _sample_of(table, access)),
        ("__GUARD_CALL__", guard),
        ("__STRANGER__", stranger),
    ):
        text = text.replace(key, value)
    return text


def _main_tail(table: str) -> str:
    return (
        f"\n\n# --- L93: роуты `{table}` (конструктор данных; правьте как обычный код) ---\n"
        f"from app.{table}_routes import router as _l93_{table}_router  # noqa: E402\n\n"
        f"app.include_router(_l93_{table}_router)\n"
    )


def wire_main(text: str, table: str) -> str:
    """Подключить роут таблицы в `app/main.py` (одной строкой, без дублей)."""
    if not text:
        return text
    if f"_l93_{table}_router" in text:
        return text
    return text.rstrip("\n") + "\n" + _main_tail(table)


def unwire_main(text: str, table: str) -> str:
    """Убрать подключение роута таблицы из `app/main.py`."""
    if not text:
        return text
    marks = (f"_l93_{table}_router", f"L93: роуты `{table}`")
    kept = "".join(
        line for line in text.splitlines(keepends=True)
        if not any(mark in line for mark in marks)
    )
    if not kept.strip():
        return text
    return kept.rstrip("\n") + "\n"


# --------------------------------------------------------------- тесты продукта


def run_product_tests(workdir: Path | str, *, timeout: int = 120) -> dict[str, Any]:
    """Прогнать тесты продукта. Нет тестов или pytest — честный `skipped`.

    Это страховка правки: если до хода тесты были зелёными, а после покраснели,
    ход отменяется. Ошибки окружения (нет pytest, таймаут) — не приговор правке,
    а честная пометка в отчёте.
    """
    root = Path(workdir)
    tests = root / "tests"
    if not tests.is_dir() or not any(tests.glob("test_*.py")):
        return {"status": "skipped", "reason": "no_tests"}
    cmd = [sys.executable, "-m", "pytest", "-q", "-x", "--no-header", "tests"]
    try:
        done = subprocess.run(  # noqa: S603 — команда своя, без шелла
            cmd, cwd=str(root), capture_output=True, text=True, timeout=timeout,
            env={**os.environ, "PYTHONPATH": str(root)},
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        return {"status": "skipped", "reason": f"pytest не запустился: {exc}"}
    tail = ((done.stdout or "") + (done.stderr or "")).strip()[-600:]
    return {
        "status": "passed" if done.returncode == 0 else "failed",
        "returncode": done.returncode,
        "tail": tail,
    }


# ------------------------------------------------------------------ ход редактора


class BackendResult(chat_edit.ChatResult):
    """Итог хода конструктора данных: тот же `ChatResult` плюс операции и тесты."""

    ops: list[str] = Field(default_factory=list)
    tests: dict = Field(default_factory=dict)
    reverted: bool = False


def _stored(result: BackendResult) -> dict:
    """Ход для истории: диффы подрезаны, лишнего не храним (как в L82)."""
    turn = result.model_dump()
    for change in turn.get("changes") or []:
        diff = str(change.get("diff") or "")
        limit = chat_edit.MAX_STORED_DIFF
        change["diff"] = diff[:limit] + ("\n… (обрезано)" if len(diff) > limit else "")
    return turn


def _edits_for(
    root: Path, doc: Doc, db_text: str, state: _State, main_text: str,
) -> tuple[list[FileEdit], str]:
    """Что записать после операций: схема, роуты, тесты, подключение."""
    edits: list[FileEdit] = []
    new_db = _with_schema(db_text, render_schema(doc))
    if new_db != db_text:
        edits.append(FileEdit(path=DB_FILE, content=new_db, summary="схема данных"))
    for name in sorted(state.rebuild):
        table = doc.tables.get(name)
        if table is None or not table.fields:
            continue
        access = state.access.get(name, "auth")
        routes_rel = ROUTES_NAME.format(table=name)
        edits.append(FileEdit(
            path=routes_rel, content=routes_source(table, access),
            summary=f"роуты {name} (доступ {access})",
        ))
        edits.append(FileEdit(
            path=TEST_NAME.format(table=name), content=tests_source(table, access),
            summary=f"тест роутов {name}",
        ))
        main_text = wire_main(main_text, name)
    for name in sorted(state.drop_routes):
        for rel in (ROUTES_NAME.format(table=name), TEST_NAME.format(table=name)):
            if (root / rel).is_file():
                edits.append(FileEdit(path=rel, delete=True, summary=f"убрать {rel}"))
        main_text = unwire_main(main_text, name)
    return edits, main_text


def apply_ops(
    workdir_root: Path | str,
    project_id: str,
    ops: list[dict[str, Any]] | tuple[dict[str, Any], ...],
    *,
    deploy: bool = False,
    settings: Any = None,
    run_tests: bool = True,
) -> BackendResult:
    """Ход конструктора данных: операции → схема и роуты → проверки → превью.

    Модель не вызывается: поля, таблицы, роуты и правила доступа — шаблоны по
    белым спискам. Дальше как у чат-правок L82 и визуального редактора L92:
    файлы пишутся с «до-снимком», проверяются формат, импорты, связность и
    тесты продукта, история пополняется, откат — `revert_last`.
    """
    at = datetime.now(UTC).isoformat()
    root = Path(workdir_root) / project_id
    preview_url = quickstart.preview_url(project_id) if project_id else ""
    if not root.is_dir():
        return BackendResult(
            ok=False, project_id=project_id, at=at,
            errors=[f"проект {project_id} не найден в workdir_root"],
        )
    loaded = load_db(root)
    if loaded is None:
        return BackendResult(
            ok=False, project_id=project_id, preview_url=preview_url, at=at,
            errors=["в продукте нет app/db.py со схемой SCHEMA — сначала каркас L83"],
        )
    db_text, doc = loaded
    state = _State(access=_existing_routes(root))
    notes: list[str] = []
    errors: list[str] = []
    raw_ops = list(ops or [])
    if not raw_ops:
        errors.append("нет операций: перетащите поле или добавьте сущность")
    main_text = _read(root / MAIN_FILE)
    for index, op in enumerate(raw_ops[:MAX_OPS], start=1):
        if not isinstance(op, dict):
            errors.append(f"операция {index}: не объект")
            continue
        kind = str(op.get("op") or "").strip().lower()
        if kind not in OPS:
            errors.append(f"операция {index}: неизвестный вид «{kind or 'пусто'}»")
            continue
        if kind in ("route.add", "rule.set") and not main_text:
            errors.append(
                f"операция {index} ({kind}): нет {MAIN_FILE} — роуты не к чему подключить"
            )
            continue
        reason = _foreign_route(root, _name(op.get("table"))) if kind == "route.add" else ""
        if reason:
            errors.append(f"операция {index} ({kind}): {reason}")
            continue
        ok, note = apply_one(doc, kind, op, state)
        if ok:
            notes.append(f"{kind}: {note}")
        else:
            errors.append(f"операция {index} ({kind}): {note}")
    edits, main_text = _edits_for(root, doc, db_text, state, main_text)
    if main_text and main_text != _read(root / MAIN_FILE):
        edits.append(FileEdit(path=MAIN_FILE, content=main_text, summary="подключение роутов"))
    edits = edits[: chat_edit.MAX_EDITS * 2]
    has_python = any(Path(item.path).suffix.lower() == ".py" for item in edits)
    before_tests = (
        run_product_tests(root)
        if (run_tests and has_python) else {"status": "skipped", "reason": "no_python_edits"}
    )
    stamp = datetime.now(UTC).strftime("%Y%m%d-%H%M%S-%f")
    changes: list[Any] = []
    backup = ""
    if edits:
        changes, backup = chat_edit.apply_edits(root, edits, stamp=stamp)
    touched = [c.path for c in changes if c.action in ("created", "updated", "deleted")]
    format_errors, wiring = chat_edit.run_checks(root, touched)
    after_tests = (
        run_product_tests(root)
        if (run_tests and has_python and touched)
        else {"status": "skipped", "reason": "no_changes"}
    )
    reverted = False
    if before_tests.get("status") == "passed" and after_tests.get("status") == "failed":
        chat_edit.revert_last(root)
        reverted = True
        touched = []
        changes = []
        errors.append("тесты продукта упали после правки — ход отменён, файлы возвращены")
        errors.append(str(after_tests.get("tail") or "")[-300:])
    if deploy and touched:
        deploy_payload = chat_edit.deploy_now(settings, project_id)
    elif deploy:
        deploy_payload = {"status": "skipped", "reason": "no_changes"}
    else:
        deploy_payload = {"status": "skipped", "reason": "not_requested"}
    entry = quickstart.preview_entry(workdir_root, project_id)
    result = BackendResult(
        ok=not errors and not format_errors,
        project_id=project_id,
        message=f"операций: {len(raw_ops)}",
        reply="; ".join(notes)[: chat_edit.MAX_REPLY_CHARS],
        changes=changes,
        changed=touched,
        errors=errors + format_errors,
        wiring=wiring,
        entry=entry,
        preview_url=preview_url if entry else "",
        deploy=deploy_payload,
        backup=backup,
        at=at,
        ops=notes[:MAX_OPS],
        tests={"before": before_tests, "after": after_tests},
        reverted=reverted,
    )
    chat_edit.append_history(root, _stored(result))
    logger.info("%s", result.as_line())
    return result


# ------------------------------------------------------------------- снимок


def outline_payload(workdir_root: Path | str, project_id: str) -> dict[str, Any]:
    """Снимок для панели «Данные и правила»: таблицы, доступ, связность API."""
    root = Path(workdir_root) / project_id
    empty: dict[str, Any] = {
        "project_id": project_id, "ready": False, "db_file": DB_FILE, "tables": [],
        "routes": [], "calls": [], "missing": [], "ok": False, "reason": "",
    }
    if not root.is_dir():
        empty["reason"] = f"проект {project_id} не найден"
        return empty
    loaded = load_db(root)
    if loaded is None:
        empty["reason"] = f"нет {DB_FILE} со схемой SCHEMA"
        return empty
    _text, doc = loaded
    access = _existing_routes(root)
    report = api_wiring.check_api_wiring(root)
    tables: list[dict[str, Any]] = []
    for name in sorted(doc.tables)[:MAX_TABLES]:
        table = doc.tables[name]
        item = table.as_dict()
        item["access"] = access.get(name, "")
        item["routable"] = bool(table.fields)
        tables.append(item)
    empty.update({
        "ready": True,
        "tables": tables,
        "routes": list(report.routes),
        "calls": list(report.calls),
        "missing": list(report.missing),
        "ok": report.ok,
        "reason": "",
    })
    return empty


# -------------------------------------------------------------------- страница


_PAGE = """<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Data & rules — __PROJECT__</title>
<style>
  :root { color-scheme: light dark; }
  * { box-sizing: border-box; }
  body { margin: 0; font: 14px/1.45 -apple-system, Segoe UI, Roboto, sans-serif; }
  header { padding: 14px 20px; border-bottom: 1px solid #8884; display: flex; gap: 12px;
           align-items: center; flex-wrap: wrap; }
  main { display: grid; grid-template-columns: minmax(280px, 1fr) minmax(260px, 380px);
         gap: 16px; padding: 16px 20px; align-items: start; }
  .card { border: 1px solid #8884; border-radius: 10px; padding: 12px; margin-bottom: 12px; }
  .card h3 { margin: 0 0 8px; font-size: 15px; }
  .row { display: flex; gap: 8px; align-items: center; flex-wrap: wrap; }
  .muted { opacity: 0.65; font-size: 12px; }
  .chips { display: flex; gap: 6px; flex-wrap: wrap; }
  .chip { border: 1px dashed #8888; border-radius: 999px; padding: 3px 10px; cursor: grab;
          user-select: none; font-size: 12px; }
  .field { display: flex; gap: 8px; align-items: center; padding: 4px 6px; border-radius: 6px;
           cursor: grab; }
  .field:hover { background: #8882; }
  .field .name { font-weight: 600; }
  .field .type { opacity: 0.6; font-size: 12px; }
  .drop { border: 1px dashed #8886; border-radius: 8px; padding: 10px; margin-top: 8px;
          text-align: center; opacity: 0.85; }
  .drop.over { border-color: #3b82f6; background: #3b82f622; }
  button { border: 1px solid #8886; border-radius: 8px; padding: 5px 12px; cursor: pointer;
           background: transparent; color: inherit; }
  button.primary { border-color: #3b82f6; }
  pre { background: #8881; border-radius: 8px; padding: 10px; overflow: auto; max-height: 320px;
        font-size: 12px; }
  input, select { border: 1px solid #8886; border-radius: 6px; padding: 4px 8px;
                  background: transparent; color: inherit; }
  #note { font-size: 12px; opacity: 0.8; }
</style>
</head>
<body>
<header>
  <strong>Data & rules</strong>
  <span class="muted">project __PROJECT__</span>
  <span class="row" style="margin-left:auto">
    <button id="new-table">New table</button>
    <button id="save" class="primary">Apply</button>
  </span>
</header>
<main>
  <section>
    <div class="card">
      <h3>Drag a field type into a table</h3>
      <div class="chips" id="chips">
        <span class="chip" draggable="true" data-kind="text">text</span>
        <span class="chip" draggable="true" data-kind="integer">number</span>
        <span class="chip" draggable="true" data-kind="boolean">flag</span>
        <span class="chip" draggable="true" data-kind="timestamp">timestamp</span>
        <span class="chip" draggable="true" data-kind="real">real</span>
      </div>
      <p class="muted">Drop a type on a table to add a field. Drag a field onto the
        bin to remove it. Nothing is written until you press Apply.</p>
      <div class="drop" id="bin">Drop here to remove a field</div>
    </div>
    <div id="tables"></div>
  </section>
  <section>
    <div class="card">
      <h3>Pending operations</h3>
      <pre id="ops">[]</pre>
      <div id="note" class="muted"></div>
    </div>
    <div class="card">
      <h3>API wiring</h3>
      <pre id="wiring">…</pre>
    </div>
  </section>
</main>
<script>
var PROJECT = "__PROJECT__";
var state = { tables: [], access: {}, pending: [], missing: [] };
var dragging = null;

function q(id) { return document.getElementById(id); }

function addOp(op) {
  state.pending.push(op);
  renderOps();
}

function renderOps() {
  q("ops").textContent = JSON.stringify(state.pending, null, 2);
}

function renderWiring() {
  var data = { calls: state.calls || [], missing: state.missing || [], ok: !state.missing.length };
  q("wiring").textContent = JSON.stringify(data, null, 2);
}

function renderTables() {
  var box = q("tables");
  box.innerHTML = "";
  state.tables.forEach(function (table) {
    var card = document.createElement("div");
    card.className = "card";
    var head = document.createElement("div");
    head.className = "row";
    var title = document.createElement("h3");
    title.textContent = table.name;
    head.appendChild(title);
    var badge = document.createElement("span");
    badge.className = "muted";
    badge.textContent = table.protected ? "core table" : "";
    head.appendChild(badge);
    var access = document.createElement("select");
    ["public", "auth", "owner"].forEach(function (name) {
      var option = document.createElement("option");
      option.value = name;
      option.textContent = name;
      if ((state.access[table.name] || "") === name) { option.selected = true; }
      access.appendChild(option);
    });
    access.onchange = function () { state.access[table.name] = access.value; };
    head.appendChild(access);
    var route = document.createElement("button");
    route.textContent = "Route";
    route.onclick = function () {
      addOp({ op: "route.add", table: table.name, access: access.value });
    };
    head.appendChild(route);
    card.appendChild(head);
    table.columns.forEach(function (column) {
      var row = document.createElement("div");
      row.className = "field";
      row.draggable = true;
      row.ondragstart = function (event) {
        dragging = { table: table.name, field: column.name };
        event.dataTransfer.setData("text/plain", column.name);
      };
      var name = document.createElement("span");
      name.className = "name";
      name.textContent = column.name;
      var type = document.createElement("span");
      type.className = "type";
      type.textContent = column.type;
      row.appendChild(name);
      row.appendChild(type);
      row.ondblclick = function () {
        addOp({ op: "field.drop", table: table.name, name: column.name });
      };
      card.appendChild(row);
    });
    var drop = document.createElement("div");
    drop.className = "drop";
    drop.textContent = "Drop a type here to add a field";
    drop.ondragover = function (event) { event.preventDefault(); drop.classList.add("over"); };
    drop.ondragleave = function () { drop.classList.remove("over"); };
    drop.ondrop = function (event) {
      event.preventDefault();
      drop.classList.remove("over");
      var kind = event.dataTransfer.getData("text/plain");
      if (["text", "integer", "boolean", "timestamp", "real"].indexOf(kind) < 0) { return; }
      var name = window.prompt("Field name (" + kind + "):", "title");
      if (name) { addOp({ op: "field.add", table: table.name, name: name, type: kind }); }
    };
    card.appendChild(drop);
    box.appendChild(card);
  });
}

function render(data) {
  state.tables = data.tables || [];
  state.calls = data.calls || [];
  state.missing = data.missing || [];
  state.tables.forEach(function (table) {
    if (table.access) { state.access[table.name] = table.access; }
  });
  renderTables();
  renderWiring();
}

function load() {
  fetch("/api/backend/" + encodeURIComponent(PROJECT))
    .then(function (r) { return r.json(); })
    .then(function (data) {
      if (!data.ready) { q("note").textContent = data.reason || "not ready"; }
      render(data);
    });
}

function apply() {
  var body = { project_id: PROJECT, ops: state.pending, deploy: false };
  q("save").disabled = true;
  fetch("/api/backend/apply", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(body)
  }).then(function (r) { return r.json(); }).then(function (result) {
    q("save").disabled = false;
    state.pending = [];
    renderOps();
    q("note").textContent = result.reply || (result.errors || []).join("; ");
    load();
  }).catch(function (err) {
    q("save").disabled = false;
    q("note").textContent = String(err);
  });
}

document.querySelectorAll("#chips .chip").forEach(function (chip) {
  chip.ondragstart = function (event) {
    event.dataTransfer.setData("text/plain", chip.dataset.kind);
  };
});

q("bin").ondragover = function (event) { event.preventDefault(); q("bin").classList.add("over"); };
q("bin").ondragleave = function () { q("bin").classList.remove("over"); };
q("bin").ondrop = function (event) {
  event.preventDefault();
  q("bin").classList.remove("over");
  if (!dragging) { return; }
  addOp({ op: "field.drop", table: dragging.table, name: dragging.field });
  dragging = null;
};

q("save").onclick = apply;
q("new-table").onclick = function () {
  var name = window.prompt("Table name:", "tasks");
  if (!name) { return; }
  addOp({ op: "table.add", name: name, fields: [{ name: "title", type: "text" }] });
};

q("note").textContent = "__HINT__";
load();
</script>
</body>
</html>
"""


def page(workdir_root: Path | str, project_id: str) -> str:
    """Страница панели «Данные и правила» для проекта."""
    safe_project = re.sub(r"[^\w.:-]", "", project_id)[:80]
    hint = "Drag a field type into a table; then Apply."
    return _PAGE.replace("__PROJECT__", safe_project).replace("__HINT__", hint)
