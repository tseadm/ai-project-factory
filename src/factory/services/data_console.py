"""Консоль данных продукта (L99): таблицы, строки, политики и миграции.

L83/L84 дали продукту настоящую БД, вход и оплату, но владелец не мог посмотреть,
что лежит в базе, и не мог сказать, кому что можно. Опыт Supabase-класса — это
ровно две вещи: **видеть данные** и **правила доступа к ним**, причём так, чтобы
правила жили в продукте, а не в голове владельца.

Что здесь есть и как оно устроено:

* **где база** — `DATABASE_URL` из `.env` продукта (если это SQLite), иначе
  `data/app.db` в корне продукта — тот же путь, что у каркаса L83. Файл вне
  каталога продукта не открывается: консоль не смотрит за границу;
* **таблицы и строки** — `tables()` снимает схему с живой базы (`sqlite_master` +
  `PRAGMA table_info`), а не с текста кода; `rows()` отдаёт строки только по
  белому списку имён, никаких подстановок из запроса. Чтение — соединением
  `mode=ro`: консоль физически не может испортить данные чтением;
* **политики** — `data/policies.json` продукта и сгенерированный `app/policies.py`
  с `policy_of()`, `can()` и `require()`, который бросает `PolicyError`. Правила:
  `public`, `owner`, `service`, `nobody`. Политика — код продукта: продукт
  работает без фабрики;
* **запись** — `insert()` и `delete_row()` только для своих таблиц. `users`,
  `sessions`, `orders`, `subscriptions` в консоли **только на чтение**: их пишет
  продукт (вход и вебхук оплаты), а строка в `users` из консоли с открытым
  `password_hash` однажды уже ломала продукт;
* **миграция** — `add_column()` делает `ALTER TABLE ADD COLUMN` в базе и
  дописывает поле в `SCHEMA` `app/db.py`, чтобы схема и база не разъезжались;
* **честная граница** — консоль работает с SQLite-файлом продукта на этом Mac и с
  политиками как кодом. Это **не** управляемый Postgres с RLS: строковые политики
  на уровне СУБД, роли и ключи Supabase остаются за продуктом. Если продукт уже
  на Postgres, консоль так и говорит, а не показывает пустоту.
"""

from __future__ import annotations

import html as html_lib
import json
import logging
import re
import sqlite3
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from factory.services import backend_edit, ide

logger = logging.getLogger("factory.data_console")

#: Где по умолчанию лежит база продукта (тот же путь, что у каркаса L83).
DB_REL = "data/app.db"
#: Политики доступа: данные (таблица → правила) и сторож-код продукта.
POLICIES_JSON = "data/policies.json"
POLICIES_FILE = "app/policies.py"
#: Метка своего сторожа: чужой `app/policies.py` консоль не перетирает.
POLICIES_MARKER = "Политики доступа (L99)"
#: Правила и действия политики.
RULES = ("public", "owner", "service", "nobody")
ACTIONS = ("read", "write")
DEFAULT_RULES: dict[str, str] = {"read": "owner", "write": "owner"}
#: Таблицы, которые в консоли только читаются: их пишет сам продукт.
READ_ONLY_TABLES = frozenset({"users", "sessions", "orders", "subscriptions"})
#: Пределы: больше — это уже выгрузка базы, а не просмотр.
MAX_ROWS = 200
MAX_TABLES = 40
MAX_VALUE_CHARS = 400

_RE_NAME = re.compile(r"^[a-z][a-z0-9_]{0,30}$")
_RE_TABLE_NAME = re.compile(r"^[A-Za-z_][A-Za-z0-9_]{0,60}$")
_RE_SCHEMA_VAR = re.compile(
    r"""(?P<head>SCHEMA\s*=\s*)(?P<q>\"\"\"|''')(?P<body>.*?)(?P=q)""", re.DOTALL,
)


# --------------------------------------------------------------------- база


def _read(path: Path) -> str:
    """Текст файла (пустая строка, если не читается)."""
    try:
        return path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return ""


def _q(name: str) -> str:
    """Имя таблицы или колонки в кавычках SQLite (`"` удваивается внутри)."""
    return '"' + str(name).replace('"', '""') + '"'


def _env_db_url(root: Path) -> str:
    """`DATABASE_URL` из `.env` продукта (пусто — переменной нет)."""
    for line in _read(root / ".env").splitlines():
        item = line.strip()
        if not item or item.startswith("#") or "=" not in item:
            continue
        key, _, value = item.partition("=")
        if key.strip() == "DATABASE_URL":
            return value.strip().strip('"').strip("'")
    return ""


def _sqlite_rel(url: str) -> str:
    """Путь SQLite из строки подключения (`sqlite:///…` → путь)."""
    raw = (url or "").strip()
    for prefix in ("sqlite:///", "sqlite://"):
        if raw.startswith(prefix):
            return raw[len(prefix):].strip()
    return raw


def _infra_note(root: Path) -> str:
    """Есть ли у продукта управляемая инфраструктура (`infra.json` → Supabase)."""
    try:
        data = json.loads(_read(root / "infra.json") or "{}")
    except (ValueError, TypeError):
        data = {}
    api = str((data or {}).get("api_url") or "") if isinstance(data, dict) else ""
    if not api:
        return ""
    return (
        f"у продукта есть управляемая инфраструктура ({api}) — таблицы Postgres "
        "смотрите в панели провайдера: эта консоль про SQLite-файл продукта"
    )


@dataclass(frozen=True)
class DbTarget:
    """Где база продукта: каталог, файл, вид и честная причина."""

    root: Path | None
    path: Path | None
    rel: str = ""
    kind: str = "none"
    note: str = ""

    @property
    def exists(self) -> bool:
        """Файл БД есть на диске."""
        return self.path is not None and self.path.is_file()


def db_target(workdir_root: Path | str, project_id: str) -> DbTarget:
    """Найти базу продукта: `DATABASE_URL` из `.env`, иначе `data/app.db`."""
    root = ide.project_root(workdir_root, project_id)
    if root is None:
        return DbTarget(root=None, path=None, note="нет такого проекта")
    url = _env_db_url(root)
    if url.lower().startswith(("postgres", "mysql")):
        return DbTarget(
            root=root, path=None, kind="postgres",
            note=(
                "продукт подключён к внешней БД (Postgres/MySQL): эта консоль "
                "работает только с SQLite-файлом продукта"
            ),
        )
    rel = _sqlite_rel(url) or DB_REL
    path = Path(rel)
    if not path.is_absolute():
        path = root / rel
    try:
        path.resolve().relative_to(root.resolve())
    except (ValueError, OSError):
        return DbTarget(
            root=root, path=None,
            note="база вне каталога продукта — консоль не смотрит наружу",
        )
    if not path.is_file():
        note = "базы ещё нет: продукт её не создавал"
        infra = _infra_note(root)
        if infra:
            note = f"{note}; {infra}"
        return DbTarget(root=root, path=path, rel=rel, kind="sqlite", note=note)
    return DbTarget(root=root, path=path, rel=rel, kind="sqlite", note="")


def _connect_ro(path: Path) -> sqlite3.Connection:
    """Соединение только на чтение: смотреть данные и не мочь их испортить."""
    conn = sqlite3.connect(f"{path.resolve().as_uri()}?mode=ro", uri=True)
    conn.row_factory = sqlite3.Row
    return conn


def _table_names(conn: sqlite3.Connection) -> list[str]:
    """Имена таблиц продукта (служебные `sqlite_*` не показываем)."""
    sql = (
        "SELECT name FROM sqlite_master WHERE type = 'table' "
        "AND name NOT LIKE 'sqlite_%' ORDER BY name"
    )
    return [str(row[0]) for row in conn.execute(sql)]


def _columns_of(conn: sqlite3.Connection, table: str) -> list[dict[str, Any]]:
    """Колонки таблицы по `PRAGMA table_info`."""
    out: list[dict[str, Any]] = []
    for row in conn.execute(f"PRAGMA table_info({_q(table)})"):
        out.append(
            {
                "name": str(row[1]),
                "type": str(row[2] or ""),
                "notnull": bool(row[3]),
                "default": "" if row[4] is None else str(row[4]),
                "pk": bool(row[5]),
            },
        )
    return out


def _count(conn: sqlite3.Connection, table: str) -> int:
    """Сколько строк в таблице (сбой чтения — ноль, не падаем)."""
    try:
        row = conn.execute(f"SELECT COUNT(*) FROM {_q(table)}").fetchone()
    except sqlite3.Error:
        return 0
    return int(row[0] or 0) if row else 0


def _value(raw: Any) -> Any:
    """Значение ячейки для JSON: blob не выгружаем, длинный текст подрезаем."""
    if isinstance(raw, bytes):
        return f"‹blob {len(raw)} байт›"
    if isinstance(raw, str) and len(raw) > MAX_VALUE_CHARS:
        return raw[:MAX_VALUE_CHARS] + f"… (ещё {len(raw) - MAX_VALUE_CHARS} зн.)"
    if isinstance(raw, bool):
        return int(raw)
    return raw


def _guard_table(raw: Any, known: list[str]) -> str:
    """Имя таблицы из запроса — только если оно есть в базе."""
    name = str(raw or "").strip()
    if not name or not _RE_TABLE_NAME.fullmatch(name):
        return ""
    return name if name in known else ""


# ------------------------------------------------------------------ таблицы


def tables(
    workdir_root: Path | str,
    project_id: str,
    *,
    limit: int = MAX_TABLES,
) -> dict[str, Any]:
    """Таблицы продукта: колонки, число строк, политика. Никогда не бросает."""
    ident = str(project_id or "")
    target = db_target(workdir_root, ident)
    payload: dict[str, Any] = {
        "project_id": ident, "ok": False, "kind": target.kind, "db": target.rel,
        "exists": target.exists, "tables": [], "count": 0, "truncated": False,
        "error": target.note,
    }
    if target.path is None or not target.exists:
        return payload
    try:
        conn = _connect_ro(target.path)
    except sqlite3.Error as exc:
        payload["error"] = f"база не открылась: {type(exc).__name__}"
        return payload
    try:
        names = _table_names(conn)
        policies = _policies_data(target.root)
        items: list[dict[str, Any]] = []
        for name in names[: max(1, int(limit))]:
            rules = _rules_for(policies, name)
            items.append(
                {
                    "name": name,
                    "rows": _count(conn, name),
                    "columns": _columns_of(conn, name),
                    "readonly": name in READ_ONLY_TABLES,
                    "policy": dict(rules),
                },
            )
    except sqlite3.Error as exc:
        payload["error"] = f"база не читается: {type(exc).__name__}"
        return payload
    finally:
        conn.close()
    payload.update(
        {
            "ok": True,
            "tables": items,
            "count": len(items),
            "truncated": len(names) > len(items),
        },
    )
    return payload


def rows(
    workdir_root: Path | str,
    project_id: str,
    table: str,
    *,
    limit: int = 50,
    offset: int = 0,
) -> dict[str, Any]:
    """Строки таблицы продукта. Только по имени из базы, только на чтение."""
    ident = str(project_id or "")
    size = max(1, min(int(limit or 50), MAX_ROWS))
    start = max(0, int(offset or 0))
    payload: dict[str, Any] = {
        "project_id": ident, "ok": False, "table": "", "columns": [], "rows": [],
        "total": 0, "limit": size, "offset": start, "truncated": False,
        "readonly": False, "error": "",
    }
    target = db_target(workdir_root, ident)
    if target.path is None or not target.exists:
        payload["error"] = target.note or "базы нет"
        return payload
    try:
        conn = _connect_ro(target.path)
    except sqlite3.Error as exc:
        payload["error"] = f"база не открылась: {type(exc).__name__}"
        return payload
    try:
        name = _guard_table(table, _table_names(conn))
        if not name:
            payload["error"] = "такой таблицы в базе нет"
            return payload
        columns = [item["name"] for item in _columns_of(conn, name)]
        order = f" ORDER BY {_q('id' if 'id' in columns else columns[0])}" if columns else ""
        cursor = conn.execute(
            f"SELECT * FROM {_q(name)}{order} LIMIT ? OFFSET ?", (size, start),
        )
        got = [dict(row) for row in cursor.fetchall()]
        total = _count(conn, name)
    except sqlite3.Error as exc:
        payload["error"] = f"таблица не читается: {type(exc).__name__}"
        return payload
    finally:
        conn.close()
    payload.update(
        {
            "ok": True,
            "table": name,
            "columns": columns,
            "rows": [{key: _value(val) for key, val in item.items()} for item in got],
            "total": total,
            "truncated": total > start + len(got),
            "readonly": name in READ_ONLY_TABLES,
        },
    )
    return payload


# -------------------------------------------------------------------- запись


def _literal(kind: str, default: Any) -> tuple[bool, Any]:
    """Значение по умолчанию для SQLite (`None` — DEFAULT не пишем)."""
    text = "" if default is None else str(default).strip()
    if text == "":
        return False, None
    if kind == "integer" or kind == "boolean":
        try:
            return True, int(text)
        except ValueError:
            return False, None
    if kind == "real":
        try:
            return True, float(text)
        except ValueError:
            return False, None
    return True, text


def _cell(raw: Any) -> Any:
    """Значение для вставки: только простые типы, которые понимает SQLite."""
    if raw is None or isinstance(raw, (int, float)):
        return raw
    if isinstance(raw, bool):
        return int(raw)
    return str(raw)


def insert(
    workdir_root: Path | str,
    project_id: str,
    table: str,
    values: Mapping[str, Any],
) -> dict[str, Any]:
    """Добавить строку в свою таблицу продукта (служебные таблицы — только чтение)."""
    ident = str(project_id or "")
    payload: dict[str, Any] = {
        "project_id": ident, "ok": False, "table": "", "id": None, "error": "",
    }
    target = db_target(workdir_root, ident)
    if target.path is None or not target.exists:
        payload["error"] = target.note or "базы нет"
        return payload
    clean: dict[str, Any] = {}
    try:
        with sqlite3.connect(str(target.path)) as conn:
            conn.row_factory = sqlite3.Row
            name = _guard_table(table, _table_names(conn))
            if not name:
                payload["error"] = "такой таблицы в базе нет"
                return payload
            payload["table"] = name
            if name in READ_ONLY_TABLES:
                payload["error"] = (
                    f"таблица {name} только на чтение: её пишет сам продукт "
                    "(вход, сессия, вебхук оплаты), а не консоль"
                )
                return payload
            columns = [item["name"] for item in _columns_of(conn, name)]
            clean = {
                str(key): _cell(val) for key, val in dict(values or {}).items()
                if str(key) in columns
            }
            if not clean:
                payload["error"] = "нечего записать: ни одно поле не подходит таблице"
                return payload
            names = ", ".join(_q(key) for key in clean)
            marks = ", ".join("?" for _ in clean)
            cursor = conn.execute(
                f"INSERT INTO {_q(name)} ({names}) VALUES ({marks})",
                list(clean.values()),
            )
            conn.commit()
            payload.update({"ok": True, "id": cursor.lastrowid})
    except sqlite3.Error as exc:
        payload["error"] = f"запись не удалась: {type(exc).__name__}"
        return payload
    logger.info("AUDIT %s", audit_line("data.insert", ident, table=payload["table"]))
    return payload


def audit_line(action: str, project_id: str, **extra: Any) -> str:
    """Строка аудита консоли данных (короткая, без значений ячеек)."""
    parts = [f"action={action}", f"project={project_id}"]
    parts += [f"{key}={value}" for key, value in sorted(extra.items())]
    return " ".join(parts)


def delete_row(
    workdir_root: Path | str,
    project_id: str,
    table: str,
    row_id: Any,
) -> dict[str, Any]:
    """Удалить строку своей таблицы по `id` или `rowid`."""
    ident = str(project_id or "")
    payload: dict[str, Any] = {
        "project_id": ident, "ok": False, "table": "", "deleted": 0, "error": "",
    }
    target = db_target(workdir_root, ident)
    if target.path is None or not target.exists:
        payload["error"] = target.note or "базы нет"
        return payload
    key = str(row_id if row_id is not None else "").strip()
    if not key:
        payload["error"] = "нужно указать id строки"
        return payload
    try:
        with sqlite3.connect(str(target.path)) as conn:
            name = _guard_table(table, _table_names(conn))
            if not name:
                payload["error"] = "такой таблицы в базе нет"
                return payload
            payload["table"] = name
            if name in READ_ONLY_TABLES:
                payload["error"] = (
                    f"таблица {name} только на чтение: её данные принадлежат продукту"
                )
                return payload
            columns = [item["name"] for item in _columns_of(conn, name)]
            sql = (
                f"DELETE FROM {_q(name)} WHERE {_q('id')} = ?" if "id" in columns
                else f"DELETE FROM {_q(name)} WHERE rowid = ?"
            )
            try:
                numeric: Any = int(key)
            except ValueError:
                numeric = key
            cursor = conn.execute(sql, (numeric,))
            conn.commit()
            payload.update({"ok": True, "deleted": int(cursor.rowcount or 0)})
    except sqlite3.Error as exc:
        payload["error"] = f"удаление не удалось: {type(exc).__name__}"
        return payload
    logger.info("AUDIT %s", audit_line("data.delete", ident, table=payload["table"]))
    return payload


# ------------------------------------------------------------------ политики


def _rules_for(policies: Mapping[str, Any], table: str) -> dict[str, str]:
    """Правила таблицы с умолчаниями (`owner` на чтение и запись)."""
    raw = policies.get(table) if isinstance(policies, Mapping) else None
    out = dict(DEFAULT_RULES)
    if isinstance(raw, Mapping):
        for action in ACTIONS:
            value = str(raw.get(action) or "").strip().lower()
            if value in RULES:
                out[action] = value
    return out


def _policies_data(root: Path | None) -> dict[str, dict[str, str]]:
    """Политики из `data/policies.json` продукта (битый файл читается как пустой)."""
    if root is None:
        return {}
    try:
        data = json.loads(_read(root / POLICIES_JSON) or "{}")
    except (ValueError, TypeError):
        data = {}
    raw = data.get("tables") if isinstance(data, dict) else None
    out: dict[str, dict[str, str]] = {}
    if isinstance(raw, dict):
        for name, rules in raw.items():
            if _RE_TABLE_NAME.fullmatch(str(name)) and isinstance(rules, dict):
                out[str(name)] = _rules_for(raw, str(name))
    return out


def _guard_code(policies: Mapping[str, Mapping[str, str]]) -> str:
    """Текст `app/policies.py`: правила как код продукта, без ссылок на фабрику."""
    body = json.dumps(
        {name: dict(rules) for name, rules in sorted(policies.items())},
        ensure_ascii=False, indent=4,
    )
    return _GUARD_TEMPLATE.replace("__POLICIES__", body)


def _schema_tables(root: Path | None) -> list[str]:
    """Таблицы из `SCHEMA` `app/db.py` — на случай, если базы ещё нет."""
    if root is None:
        return []
    loaded = backend_edit.load_db(root)
    if loaded is None:
        return []
    return sorted(loaded[1].tables)


def policies_payload(workdir_root: Path | str, project_id: str) -> dict[str, Any]:
    """Политики продукта: правила по таблицам и состояние сторожа-кода."""
    ident = str(project_id or "")
    target = db_target(workdir_root, ident)
    stored = _policies_data(target.root)
    known = list(stored)
    tables_overview = tables(workdir_root, ident)
    for item in tables_overview.get("tables") or []:
        if item["name"] not in known:
            known.append(item["name"])
    for name in _schema_tables(target.root):
        if name not in known:
            known.append(name)
    guard_path = (target.root / POLICIES_FILE) if target.root else None
    guard_text = _read(guard_path) if guard_path else ""
    return {
        "project_id": ident,
        "ok": True,
        "file": POLICIES_JSON,
        "guard": POLICIES_FILE,
        "guard_exists": bool(guard_text),
        "guard_matches": bool(guard_text) and guard_text == _guard_code(
            {name: _rules_for(stored, name) for name in sorted(stored)},
        ),
        "rules": list(RULES),
        "actions": list(ACTIONS),
        "defaults": dict(DEFAULT_RULES),
        "readonly": sorted(READ_ONLY_TABLES),
        "tables": {name: _rules_for(stored, name) for name in sorted(known)},
        "note": target.note,
    }


def set_policy(
    workdir_root: Path | str,
    project_id: str,
    table: str,
    *,
    read: str = "",
    write: str = "",
) -> dict[str, Any]:
    """Задать правило доступа к таблице: `data/policies.json` + `app/policies.py`."""
    ident = str(project_id or "")
    payload: dict[str, Any] = {
        "project_id": ident, "ok": False, "table": "", "policy": {},
        "written": [], "error": "",
    }
    target = db_target(workdir_root, ident)
    if target.root is None:
        payload["error"] = "нет такого проекта"
        return payload
    name = str(table or "").strip()
    if not _RE_TABLE_NAME.fullmatch(name):
        payload["error"] = "нужно имя таблицы: латинские буквы, цифры и _"
        return payload
    stored = _policies_data(target.root)
    known = set(stored) | set(_schema_tables(target.root))
    known |= {item["name"] for item in tables(workdir_root, ident).get("tables") or []}
    if name not in known:
        payload["error"] = f"таблицы {name} нет в продукте"
        return payload
    rules = _rules_for(stored, name)
    for action, raw in (("read", read), ("write", write)):
        value = str(raw or "").strip().lower()
        if not value:
            continue
        if value not in RULES:
            payload["error"] = (
                f"правило {value!r} неизвестно: можно " + ", ".join(RULES)
            )
            return payload
        rules[action] = value
    guard_path = target.root / POLICIES_FILE
    if guard_path.is_file() and POLICIES_MARKER not in _read(guard_path):
        payload["error"] = (
            f"файл {POLICIES_FILE} написан не консолью — политику в него не пишем"
        )
        return payload
    stored[name] = rules
    payload.update({"ok": True, "table": name, "policy": dict(rules)})
    data_path = target.root / POLICIES_JSON
    written: list[str] = []
    if _write_json(data_path, {"tables": dict(sorted(stored.items()))}):
        written.append(POLICIES_JSON)
    guard_text = _guard_code(stored)
    if _write_text(guard_path, guard_text):
        written.append(POLICIES_FILE)
    payload["written"] = written
    if not written:
        payload["error"] = "не удалось записать политику на диск"
        payload["ok"] = False
    logger.info(
        "AUDIT %s",
        audit_line("data.policy", ident, table=name, read=rules["read"], write=rules["write"]),
    )
    return payload


def _write_json(path: Path, data: dict[str, Any]) -> bool:
    """Атомарно записать JSON; сбой диска не роняет консоль."""
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(path.suffix + ".tmp")
        tmp.write_text(
            json.dumps(data, ensure_ascii=False, indent=2, sort_keys=True) + "\n",
            encoding="utf-8",
        )
        tmp.replace(path)
    except OSError:
        return False
    return True


def _write_text(path: Path, text: str) -> bool:
    """Записать текст файла продукта; сбой диска не роняет консоль."""
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
    except OSError:
        return False
    return True


# ------------------------------------------------------------------ миграция


def _kind_of(raw: Any) -> str:
    """Вид поля по белому списку конструктора данных L93 (`""` — неизвестный)."""
    text = str(raw or "").strip().lower()
    if text in backend_edit.TYPES:
        return text
    return backend_edit.TYPE_ALIASES.get(text, "")


def add_column(
    workdir_root: Path | str,
    project_id: str,
    table: str,
    name: str,
    *,
    kind: str = "text",
    default: Any = "",
) -> dict[str, Any]:
    """Миграция: `ALTER TABLE ADD COLUMN` в базе и поле в `SCHEMA` `app/db.py`."""
    ident = str(project_id or "")
    payload: dict[str, Any] = {
        "project_id": ident, "ok": False, "table": "", "column": "", "type": "",
        "sql": "", "schema_updated": False, "already": False, "error": "", "note": "",
    }
    target = db_target(workdir_root, ident)
    if target.path is None or not target.exists:
        payload["error"] = target.note or "базы нет"
        return payload
    field = str(name or "").strip().lower()
    if not _RE_NAME.fullmatch(field):
        payload["error"] = "нужно имя поля: строчные латинские буквы, цифры и _"
        return payload
    field_kind = _kind_of(kind)
    if not field_kind:
        payload["error"] = "неизвестный тип поля: " + ", ".join(sorted(backend_edit.TYPES))
        return payload
    sql_type = backend_edit.TYPES[field_kind][0]
    try:
        with sqlite3.connect(str(target.path)) as conn:
            table_name = _guard_table(table, _table_names(conn))
            if not table_name:
                payload["error"] = "такой таблицы в базе нет"
                return payload
            payload["table"] = table_name
            payload["column"] = field
            payload["type"] = field_kind
            existing = {item["name"] for item in _columns_of(conn, table_name)}
            if field in existing:
                payload.update(
                    {"ok": True, "already": True, "note": "поле уже есть в базе"},
                )
                return payload
            has_default, value = _literal(field_kind, default)
            tail = f"DEFAULT {value!r}" if has_default and isinstance(value, str) else (
                f"DEFAULT {value}" if has_default else ""
            )
            statement = (
                f"ALTER TABLE {_q(table_name)} ADD COLUMN {_q(field)} {sql_type}"
                + (f" {tail}" if tail else "")
            )
            conn.execute(statement)
            conn.commit()
            payload["sql"] = statement
    except sqlite3.Error as exc:
        payload["error"] = f"миграция не удалась: {type(exc).__name__}"
        return payload
    updated, note = _schema_add_column(target.root, payload["table"], field, sql_type)
    payload.update({"ok": True, "schema_updated": updated, "note": note})
    logger.info(
        "AUDIT %s",
        audit_line(
            "data.column", ident, table=payload["table"], column=field, type=field_kind,
        ),
    )
    return payload


def _schema_add_column(
    root: Path | None,
    table: str,
    field: str,
    sql_type: str,
) -> tuple[bool, str]:
    """Дописать поле в `SCHEMA` `app/db.py` (схема и база не разъезжаются)."""
    if root is None:
        return False, "схему не правили: нет каталога продукта"
    loaded = backend_edit.load_db(root)
    if loaded is None:
        return False, "схему не правили: в app/db.py нет SCHEMA"
    text, doc = loaded
    target_table = doc.tables.get(table)
    if target_table is None:
        return False, f"схему не правили: таблицы {table} нет в SCHEMA"
    if target_table.column(field) is not None:
        return False, "схему не правили: поле уже есть в SCHEMA"
    target_table.columns.append(backend_edit.Column(name=field, sql_type=sql_type))
    doc.touched.add(table)
    body = backend_edit.render_schema(doc)
    match = _RE_SCHEMA_VAR.search(text)
    if not match:
        return False, "схему не правили: SCHEMA не нашлась в app/db.py"
    new_text = f"{text[:match.start('body')]}{body}{text[match.end('body'):]}"
    if not _write_text(root / backend_edit.DB_FILE, new_text):
        return False, "схему не правили: app/db.py не записался"
    return True, ""


# -------------------------------------------------------------------- сводка


def console(workdir_root: Path | str, project_id: str) -> dict[str, Any]:
    """Сводка консоли: где база, таблицы со строками и политики (одним ответом)."""
    ident = str(project_id or "")
    target = db_target(workdir_root, ident)
    overview = tables(workdir_root, ident)
    policies = policies_payload(workdir_root, ident)
    return {
        "project_id": ident,
        "ok": bool(overview.get("ok")),
        "kind": target.kind,
        "db": target.rel,
        "db_exists": target.exists,
        "tables": overview.get("tables") or [],
        "count": overview.get("count") or 0,
        "truncated": bool(overview.get("truncated")),
        "policies": policies.get("tables") or {},
        "policy_file": POLICIES_JSON,
        "guard": POLICIES_FILE,
        "guard_exists": bool(policies.get("guard_exists")),
        "rules": list(RULES),
        "readonly": sorted(READ_ONLY_TABLES),
        "error": overview.get("error") or "",
        "note": target.note,
    }


def as_line(panel: Mapping[str, Any]) -> str:
    """Короткая строка для лога: база, таблицы, сколько правил задано."""
    items = panel.get("tables") or []
    total_rows = sum(int(item.get("rows") or 0) for item in items)
    rules = panel.get("policies") or {}
    named = sum(
        1 for name, pair in rules.items()
        if isinstance(pair, Mapping) and dict(pair) != dict(DEFAULT_RULES)
    )
    db = panel.get("db") or "нет базы"
    state = "" if panel.get("db_exists") else " (базы нет)"
    return (
        f"данные: {db}{state} — {len(items)} таблиц, {total_rows} строк; "
        f"правил изменено: {named} из {len(rules)}"
    )


# ------------------------------------------------------------------- страница


def page(workdir_root: Path | str, project_id: str) -> str:
    """Страница `/db/<project_id>`: таблицы, строки, политики и миграция."""
    ident = str(project_id or "")
    html = _PAGE.replace("__PROJECT__", html_lib.escape(ident, quote=True))
    return html.replace("__ID__", html_lib.escape(ident, quote=True))


_GUARD_TEMPLATE = '''"""Политики доступа (L99): правила к таблицам данных как код продукта.

Файл собран из `data/policies.json` консолью данных фабрики. Правило задаётся на
таблицу и действие: `read` — читать, `write` — писать.

* `public` — любой посетитель, вход не нужен;
* `owner` — только вошедший пользователь и только свои строки;
* `service` — только серверный код продукта, не браузер;
* `nobody` — закрыто всем.

Продукт работает без фабрики: здесь только stdlib.
"""

from __future__ import annotations

POLICIES = __POLICIES__

RULES = ("public", "owner", "service", "nobody")


class PolicyError(PermissionError):
    """Доступ к таблице запрещён её политикой."""


def policy_of(table, action="read"):
    """Правило для таблицы и действия; неизвестное — `nobody` (закрыто)."""
    rules = POLICIES.get(str(table or "")) or {}
    rule = str(rules.get(str(action or "read")) or "nobody")
    return rule if rule in RULES else "nobody"


def can(table, action="read", *, user_id=None, owner_id=None, service=False):
    """Можно ли это действие: True — можно, False — нельзя."""
    rule = policy_of(table, action)
    if rule == "public":
        return True
    if rule == "service":
        return bool(service)
    if rule == "owner":
        if user_id is None or str(user_id) == "":
            return False
        return owner_id is None or str(owner_id) == str(user_id)
    return False


def require(table, action="read", *, user_id=None, owner_id=None, service=False):
    """Пропустить действие или бросить `PolicyError` с причиной."""
    if can(table, action, user_id=user_id, owner_id=owner_id, service=service):
        return True
    raise PolicyError(
        f"таблица {table}: действие {action} закрыто политикой {policy_of(table, action)}"
    )
'''

_PAGE = """<!DOCTYPE html>
<html lang="ru">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Данные — __PROJECT__</title>
<style>
  :root { color-scheme: dark light; }
  * { box-sizing: border-box; }
  body { margin: 0; font: 14px/1.45 system-ui, -apple-system, Segoe UI, sans-serif;
    background: #0f1115; color: #e6e8ee; }
  header { display: flex; gap: 10px; align-items: center; flex-wrap: wrap;
    padding: 10px 14px; border-bottom: 1px solid #8884; }
  header h1 { margin: 0; font-size: 15px; font-weight: 600; }
  header .grow { flex: 1 1 auto; }
  button { font: inherit; padding: 6px 10px; border-radius: 8px; min-height: 32px;
    border: 1px solid #8886; background: #1b1f27; color: inherit; cursor: pointer; }
  button.primary { background: #4f46e5; border-color: #4f46e5; color: #fff; }
  a.muted { opacity: .75; font-size: 12px; }
  input, select { font: inherit; padding: 5px 8px; border-radius: 8px;
    border: 1px solid #8886; background: #0b0d11; color: inherit; }
  main { display: grid; grid-template-columns: 240px minmax(360px, 1fr) minmax(300px, 32%);
    height: calc(100vh - 53px); }
  aside, .panel, #db-rows-wrap { overflow: auto; padding: 10px; }
  aside { border-right: 1px solid #8884; }
  .panel { border-left: 1px solid #8884; }
  h2 { font-size: 12px; text-transform: uppercase; letter-spacing: .06em;
    opacity: .65; margin: 0 0 8px; }
  .muted { opacity: .65; font-size: 12px; }
  #db-tables { list-style: none; margin: 0 0 16px; padding: 0; }
  #db-tables li { padding: 5px 8px; border-radius: 6px; cursor: pointer;
    font: 12px/1.5 ui-monospace, SFMono-Regular, Menlo, monospace;
    display: flex; gap: 8px; justify-content: space-between; }
  #db-tables li:hover { background: #8883; }
  #db-tables li.on { background: #4f46e555; }
  #db-tables li .n { opacity: .55; }
  #db-table { border-collapse: collapse; width: 100%;
    font: 12px/1.5 ui-monospace, Menlo, monospace; }
  #db-table th, #db-table td { border: 1px solid #8883; padding: 4px 6px; text-align: left;
    max-width: 320px; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
  #db-table th { position: sticky; top: 0; background: #171b22; }
  #db-status { margin: 0 0 8px; font-size: 12px; min-height: 18px; }
  #db-status.bad { color: #f87171; }
  #db-status.ok { color: #34d399; }
  .prow { display: flex; gap: 6px; align-items: center; margin-bottom: 6px;
    font: 12px/1.5 ui-monospace, Menlo, monospace; }
  .prow .name { flex: 1 1 auto; }
  .prow select { min-height: 26px; padding: 2px 4px; font-size: 11px; }
  .prow button { min-height: 24px; padding: 2px 6px; font-size: 11px; }
  #db-col { display: flex; gap: 6px; flex-wrap: wrap; align-items: center; margin-top: 8px; }
  #db-col input { width: 130px; }
  #db-note { margin: 0; padding: 8px 14px; font-size: 12px; border-bottom: 1px solid #8884;
    color: #fbbf24; }
  @media (max-width: 1000px) {
    main { grid-template-columns: 1fr; height: auto; }
    aside, .panel, #db-rows-wrap { border: 0; border-bottom: 1px solid #8884; }
  }
</style>
</head>
<body data-project="__ID__">
<header>
  <h1>Данные · __PROJECT__</h1>
  <span class="grow"></span>
  <button data-action="db-reload">Обновить</button>
  <a class="muted" href="/ide/__ID__">IDE</a>
</header>
<p id="db-note" hidden></p>
<main>
  <aside>
    <h2>Таблицы</h2>
    <ul id="db-tables"></ul>
    <p class="muted" id="db-tables-note">Загрузка…</p>
  </aside>
  <section id="db-rows-wrap">
    <p id="db-status"></p>
    <table id="db-table">
      <thead id="db-head"></thead>
      <tbody id="db-body"></tbody>
    </table>
    <p class="muted" id="db-rows-note"></p>
  </section>
  <section class="panel">
    <h2>Политики доступа</h2>
    <p class="muted">Правило на таблицу: кто читает и кто пишет. Пишется в
      <code>data/policies.json</code> и <code>app/policies.py</code>.</p>
    <div id="db-policies"></div>
    <h2 style="margin-top:16px">Новое поле</h2>
    <div id="db-col">
      <input id="db-col-name" placeholder="имя поля" maxlength="31">
      <select id="db-col-kind">
        <option value="text">text</option>
        <option value="integer">integer</option>
        <option value="real">real</option>
        <option value="boolean">boolean</option>
        <option value="timestamp">timestamp</option>
      </select>
      <button class="primary" data-action="db-column">Добавить</button>
    </div>
    <p class="muted" id="db-col-note">Поле появится в базе и в <code>app/db.py</code>.</p>
  </section>
</main>
<script>
(function () {
  "use strict";
  var body = document.body;
  var project = body.getAttribute("data-project") || "";
  var api = "/api/db/" + encodeURIComponent(project);
  var list = document.getElementById("db-tables");
  var tablesNote = document.getElementById("db-tables-note");
  var statusBox = document.getElementById("db-status");
  var head = document.getElementById("db-head");
  var rowsBody = document.getElementById("db-body");
  var rowsNote = document.getElementById("db-rows-note");
  var policiesBox = document.getElementById("db-policies");
  var note = document.getElementById("db-note");
  var colName = document.getElementById("db-col-name");
  var colKind = document.getElementById("db-col-kind");
  var colNote = document.getElementById("db-col-note");
  var current = "";

  function el(tag, text, cls) {
    var node = document.createElement(tag);
    if (text !== undefined && text !== null) { node.textContent = String(text); }
    if (cls) { node.className = cls; }
    return node;
  }

  function say(text, ok) {
    statusBox.textContent = text || "";
    statusBox.className = text ? (ok ? "ok" : "bad") : "";
  }

  function get(url) {
    return fetch(url, { headers: { Accept: "application/json" } }).then(function (r) {
      return r.json();
    });
  }

  function post(url, data) {
    return fetch(url, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(data || {})
    }).then(function (r) { return r.json(); });
  }

  function renderTables(data) {
    list.textContent = "";
    var items = data.tables || [];
    if (data.note) { note.hidden = false; note.textContent = data.note; }
    if (!items.length) {
      tablesNote.textContent = data.db_exists
        ? "В базе пока нет таблиц."
        : "Базы ещё нет — продукт её не создавал.";
      return;
    }
    items.forEach(function (item) {
      var li = el("li", null, "");
      li.setAttribute("data-table", item.name);
      li.appendChild(el("span", item.name, "name"));
      li.appendChild(el("span", item.rows + (item.readonly ? " · чт" : ""), "n"));
      li.addEventListener("click", function () { loadRows(item.name); });
      list.appendChild(li);
    });
    tablesNote.textContent = items.length + " таблиц" + (data.truncated ? " (список обрезан)" : "");
  }

  function renderRows(data) {
    head.textContent = "";
    rowsBody.textContent = "";
    if (!data.ok) { say(data.error || "таблица не открылась", false); return; }
    var tr = document.createElement("tr");
    (data.columns || []).forEach(function (name) { tr.appendChild(el("th", name)); });
    head.appendChild(tr);
    (data.rows || []).forEach(function (row) {
      var line = document.createElement("tr");
      (data.columns || []).forEach(function (name) {
        var cell = row[name];
        line.appendChild(el("td", cell === null || cell === undefined ? "—" : cell));
      });
      rowsBody.appendChild(line);
    });
    var noteText = "строк: " + (data.rows || []).length + " из " + (data.total || 0);
    if (data.readonly) { noteText += " · таблица только на чтение"; }
    rowsNote.textContent = noteText;
    say("", true);
  }

  function loadRows(name) {
    current = name;
    Array.prototype.forEach.call(list.children, function (item) {
      item.classList.toggle("on", item.getAttribute("data-table") === name);
    });
    get(api + "/rows?table=" + encodeURIComponent(name) + "&limit=50")
      .then(renderRows)
      .catch(function () { say("строки не загрузились", false); });
  }

  function renderPolicies(data) {
    policiesBox.textContent = "";
    var tables = data.tables || {};
    var names = Object.keys(tables).sort();
    if (!names.length) {
      policiesBox.appendChild(el("p", "Пока нечего настраивать: таблиц нет.", "muted"));
      return;
    }
    names.forEach(function (name) {
      var row = el("div", null, "prow");
      row.appendChild(el("span", name, "name"));
      var readBox = el("select", null, "");
      var writeBox = el("select", null, "");
      (data.rules || []).forEach(function (rule) {
        var a = el("option", rule); a.value = rule; readBox.appendChild(a);
        var b = el("option", rule); b.value = rule; writeBox.appendChild(b);
      });
      readBox.value = (tables[name] || {}).read || "owner";
      writeBox.value = (tables[name] || {}).write || "owner";
      row.appendChild(readBox);
      row.appendChild(writeBox);
      var btn = el("button", "OK");
      btn.addEventListener("click", function () {
        post(api + "/policy", { table: name, read: readBox.value, write: writeBox.value })
          .then(function (out) {
            say(out.ok ? "Политика сохранена: " + name : (out.error || "не сохранилось"), out.ok);
            if (out.ok) { loadOverview(); }
          });
      });
      row.appendChild(btn);
      policiesBox.appendChild(row);
    });
  }

  function loadOverview() {
    get(api).then(function (data) {
      renderTables(data);
      renderPolicies(data);
      if (current) {
        get(api + "/rows?table=" + encodeURIComponent(current) + "&limit=50")
          .then(renderRows);
      }
    }).catch(function () { tablesNote.textContent = "консоль не загрузилась"; });
  }

  function addColumn() {
    var name = (colName.value || "").trim().toLowerCase();
    if (!current) { say("Сначала выберите таблицу слева", false); return; }
    if (!name) { colNote.textContent = "нужно имя поля"; return; }
    post(api + "/column", { table: current, name: name, kind: colKind.value })
      .then(function (out) {
        if (!out.ok) { colNote.textContent = out.error || "поле не добавилось"; return; }
        colNote.textContent = out.already
          ? "Поле уже было в базе."
          : "Поле " + name + " добавлено" + (out.schema_updated ? " (и в SCHEMA)" : "") +
            (out.note ? " · " + out.note : "");
        colName.value = "";
        loadOverview();
      })
      .catch(function () { colNote.textContent = "поле не добавилось"; });
  }

  document.addEventListener("click", function (event) {
    var target = event.target;
    var action = target && target.getAttribute ? target.getAttribute("data-action") : "";
    if (action === "db-reload") { loadOverview(); }
    else if (action === "db-column") { addColumn(); }
  });

  loadOverview();
})();
</script>
</body>
</html>
"""
