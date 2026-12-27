"""Живой прогон консоли данных (L99) — ручной пробник, не тест.

Что показывает: у продукта есть свой «Supabase-класс» без облака — таблицы
живой SQLite-базы снимаются схемой, строки читаются на соединении `mode=ro`,
своя таблица правится, служебные (`users`, `sessions`, `orders`,
`subscriptions`) в консоли только на чтение, правила доступа пишутся и в
`data/policies.json`, и в код продукта `app/policies.py` (сгенерированный
сторож реально работает), а миграция поля попадает и в базу, и в `SCHEMA`.

Фазы:

  * **target** — где база: `data/app.db`, `DATABASE_URL` из `.env`; Postgres и
    путь наружу честно называются, а не показываются пустой таблицей;
  * **tables** — таблицы продукта: колонки, число строк, признак «только
    чтение», правило по умолчанию;
  * **rows** — строки таблицы: порядок, лимит и честное «обрезано», чужая
    таблица отклоняется;
  * **write** — добавление и удаление строки в своей таблице; попытка
    записать в `users` отклоняется с причиной;
  * **policy** — правило `read/write` → `data/policies.json` +
    `app/policies.py`; сторож исполняется и правда запрещает;
  * **migrate** — `add_column` → поле в базе и в `SCHEMA` `app/db.py`;
  * **http** — те же действия через роуты `/db/<id>` и `/api/db/*`;
  * **page** — страница консоли: панели на месте, внешних скриптов нет.

    python scripts/_l99_live_probe.py [каталог_прогона]

Пробник работает в отдельном каталоге, сеть не нужна вовсе.
"""

from __future__ import annotations

import json
import os
import sqlite3
import sys
import tempfile
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "src"))

from factory.services import data_console as dc  # noqa: E402

PROJECT = "l99-data"
INDEX = (
    '<!DOCTYPE html>\n<html lang="ru"><head><meta charset="utf-8"></head>'
    "<body>ok</body></html>\n"
)
DB_PY = '''"""Данные продукта: настоящая БД (каркас L83)."""

DEFAULT_PATH = "data/app.db"
SCHEMA = """
CREATE TABLE IF NOT EXISTS users (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    email TEXT NOT NULL UNIQUE,
    password_hash TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS sessions (
    token TEXT PRIMARY KEY,
    user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE
);
CREATE TABLE IF NOT EXISTS notes (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    title TEXT NOT NULL,
    body TEXT
);
"""
'''


# ------------------------------------------------------------------- хелперы


def _sqlite(path: Path) -> None:
    """Создать базу продукта: служебные таблицы каркаса и свою `notes`."""
    path.parent.mkdir(parents=True, exist_ok=True)
    if path.exists():
        path.unlink()
    conn = sqlite3.connect(str(path))
    conn.executescript(
        "CREATE TABLE users (id INTEGER PRIMARY KEY AUTOINCREMENT, "
        "email TEXT NOT NULL, password_hash TEXT NOT NULL);"
        "CREATE TABLE sessions (token TEXT PRIMARY KEY, user_id INTEGER NOT NULL);"
        "CREATE TABLE notes (id INTEGER PRIMARY KEY AUTOINCREMENT, "
        "title TEXT NOT NULL, body TEXT);"
        "INSERT INTO users (email, password_hash) VALUES ('a@b.c', 'pbkdf2$x');"
        "INSERT INTO notes (title, body) VALUES ('Первая', 'текст'), ('Вторая', NULL);",
    )
    conn.commit()
    conn.close()


def _product(workdir: Path, pid: str = PROJECT, *, db: bool = True) -> Path:
    """Продукт прогона: страница, `app/db.py` и база."""
    base = workdir / pid
    (base / "app").mkdir(parents=True, exist_ok=True)
    (base / "index.html").write_text(INDEX, encoding="utf-8")
    (base / "app" / "db.py").write_text(DB_PY, encoding="utf-8")
    for stale in (base / dc.POLICIES_FILE, base / dc.POLICIES_JSON):
        if stale.exists():
            stale.unlink()
    if db:
        _sqlite(base / "data" / "app.db")
    return base


def _guard_namespace(path: Path) -> dict[str, Any]:
    """Исполнить сгенерированный сторож продукта как обычный python-файл."""
    namespace: dict[str, Any] = {"__name__": "policies_guard"}
    exec(compile(path.read_text(encoding="utf-8"), str(path), "exec"), namespace)  # noqa: S102
    return namespace


# --------------------------------------------------------------------- фазы


def _target_phase(workdir: Path) -> dict[str, Any]:
    """Где база продукта и что консоль честно отказывается смотреть."""
    base = _product(workdir)
    default = dc.db_target(workdir, PROJECT)

    url = _product(workdir, "p-url")
    _sqlite(url / "data" / "other.db")
    (url / ".env").write_text("DATABASE_URL=sqlite:///data/other.db\n", encoding="utf-8")
    by_url = dc.db_target(workdir, "p-url")

    pg = _product(workdir, "p-pg")
    (pg / ".env").write_text(
        "DATABASE_URL=postgresql://user:pass@db.example.com/app\n", encoding="utf-8",
    )
    postgres = dc.db_target(workdir, "p-pg")

    outside = _product(workdir, "p-out")
    (outside / ".env").write_text("DATABASE_URL=sqlite:///../../outside.db\n", encoding="utf-8")
    escaped = dc.db_target(workdir, "p-out")

    empty = _product(workdir, "p-nodb", db=False)
    missing = dc.db_target(workdir, "p-nodb")
    no_project = dc.db_target(workdir, "nope")

    checks: dict[str, Any] = {
        "default_kind": default.kind,
        "default_rel": default.rel,
        "default_exists": default.exists,
        "url_rel": by_url.rel,
        "url_exists": by_url.exists,
        "postgres_kind": postgres.kind,
        "postgres_path_is_none": postgres.path is None,
        "postgres_note": bool(postgres.note),
        "outside_refused": escaped.path is None,
        "outside_note": bool(escaped.note),
        "missing_db_honest": missing.exists is False and bool(missing.note),
        "missing_project_honest": no_project.root is None and bool(no_project.note),
        "unused_dir": (empty / "data").exists(),
    }
    ok = bool(
        checks["default_kind"] == "sqlite"
        and checks["default_rel"] == "data/app.db"
        and checks["default_exists"]
        and checks["url_rel"] == "data/other.db"
        and checks["url_exists"]
        and checks["postgres_kind"] == "postgres"
        and checks["postgres_path_is_none"]
        and checks["postgres_note"]
        and checks["outside_refused"]
        and checks["outside_note"]
        and checks["missing_db_honest"]
        and checks["missing_project_honest"]
        and base.is_dir()
    )
    return {"ok": ok, "checks": checks}


def _tables_phase(workdir: Path) -> dict[str, Any]:
    """Таблицы продукта: колонки, строки, «только чтение», правило по умолчанию."""
    _product(workdir)
    overview = dc.tables(workdir, PROJECT)
    by_name = {item["name"]: item for item in overview["tables"]}
    notes = by_name.get("notes") or {}
    users = by_name.get("users") or {}
    empty = dc.tables(workdir, "nope")

    checks: dict[str, Any] = {
        "ok": overview["ok"],
        "names": sorted(by_name),
        "count": overview["count"],
        "notes_columns": sorted(col["name"] for col in notes.get("columns") or []),
        "notes_rows": notes.get("rows"),
        "notes_readonly": notes.get("readonly"),
        "users_readonly": users.get("readonly"),
        "notes_policy": notes.get("policy"),
        "no_service_tables": all(
            name not in by_name for name in ("sqlite_sequence", "sqlite_master")
        ),
        "missing_project_honest": empty["ok"] is False and bool(empty["error"]),
    }
    ok = bool(
        checks["ok"]
        and checks["names"] == ["notes", "sessions", "users"]
        and checks["count"] == 3
        and checks["notes_columns"] == ["body", "id", "title"]
        and checks["notes_rows"] == 2
        and checks["notes_readonly"] is False
        and checks["users_readonly"] is True
        and checks["notes_policy"] == {"read": "owner", "write": "owner"}
        and checks["no_service_tables"]
        and checks["missing_project_honest"]
    )
    return {"ok": ok, "checks": checks}


def _rows_phase(workdir: Path) -> dict[str, Any]:
    """Строки таблицы: порядок, лимит, чужая таблица отклоняется."""
    _product(workdir)
    page = dc.rows(workdir, PROJECT, "notes")
    cut = dc.rows(workdir, PROJECT, "notes", limit=1)
    shifted = dc.rows(workdir, PROJECT, "notes", limit=1, offset=1)
    unknown = dc.rows(workdir, PROJECT, "nope")
    users = dc.rows(workdir, PROJECT, "users")
    missing = dc.rows(workdir, "nope", "notes")

    checks: dict[str, Any] = {
        "ok": page["ok"],
        "columns": page["columns"],
        "total": page["total"],
        "titles": [item.get("title") for item in page["rows"]],
        "first_row": page["rows"][0] if page["rows"] else {},
        "truncated_full": page["truncated"],
        "truncated_cut": cut["truncated"],
        "cut_rows": len(cut["rows"]),
        "offset_title": (shifted["rows"] or [{}])[0].get("title"),
        "unknown_refused": unknown["ok"] is False and bool(unknown["error"]),
        "users_readonly": users["readonly"],
        "missing_project_honest": missing["ok"] is False and bool(missing["error"]),
    }
    ok = bool(
        checks["ok"]
        and checks["columns"] == ["id", "title", "body"]
        and checks["total"] == 2
        and checks["titles"] == ["Первая", "Вторая"]
        and checks["first_row"].get("id") == 1
        and checks["truncated_full"] is False
        and checks["truncated_cut"] is True
        and checks["cut_rows"] == 1
        and checks["offset_title"] == "Вторая"
        and checks["unknown_refused"]
        and checks["users_readonly"] is True
        and checks["missing_project_honest"]
    )
    return {"ok": ok, "checks": checks}


def _write_phase(workdir: Path) -> dict[str, Any]:
    """Своя таблица пишется, служебная — только читается."""
    _product(workdir)
    added = dc.insert(workdir, PROJECT, "notes", {"title": "Третья", "body": "текст"})
    rows_after = dc.rows(workdir, PROJECT, "notes")
    user_add = dc.insert(workdir, PROJECT, "users", {"email": "x@y.z"})
    empty_add = dc.insert(workdir, PROJECT, "notes", {"nope": 1})
    unknown_add = dc.insert(workdir, PROJECT, "ghost", {"title": "x"})
    removed = dc.delete_row(workdir, PROJECT, "notes", added.get("id"))
    rows_end = dc.rows(workdir, PROJECT, "notes")
    users_del = dc.delete_row(workdir, PROJECT, "users", 1)
    audit = dc.audit_line("data.insert", PROJECT, table="notes")

    checks: dict[str, Any] = {
        "insert_ok": added["ok"],
        "insert_id": added["id"],
        "total_after_insert": rows_after["total"],
        "last_title": (rows_after["rows"] or [{}])[-1].get("title"),
        "users_insert_refused": user_add["ok"] is False and bool(user_add["error"]),
        "empty_values_refused": empty_add["ok"] is False and bool(empty_add["error"]),
        "unknown_table_refused": unknown_add["ok"] is False and bool(unknown_add["error"]),
        "delete_ok": removed["deleted"],
        "total_after_delete": rows_end["total"],
        "users_delete_refused": users_del["ok"] is False and bool(users_del["error"]),
        "audit_line": audit,
    }
    ok = bool(
        checks["insert_ok"]
        and checks["insert_id"] == 3
        and checks["total_after_insert"] == 3
        and checks["last_title"] == "Третья"
        and checks["users_insert_refused"]
        and checks["empty_values_refused"]
        and checks["unknown_table_refused"]
        and checks["delete_ok"] == 1
        and checks["total_after_delete"] == 2
        and checks["users_delete_refused"]
        and "action=data.insert" in checks["audit_line"]
    )
    return {"ok": ok, "checks": checks}


def _policy_phase(workdir: Path) -> dict[str, Any]:
    """Правило доступа → JSON и код продукта; сторож исполняется и правда стережёт."""
    base = _product(workdir)
    applied = dc.set_policy(workdir, PROJECT, "notes", read="public", write="owner")
    payload = dc.policies_payload(workdir, PROJECT)
    guard_path = base / dc.POLICIES_FILE
    guard = _guard_namespace(guard_path) if guard_path.is_file() else {}
    allow_read = guard.get("can", lambda *a, **k: None)("notes", "read")
    deny_write = guard.get("can", lambda *a, **k: None)("notes", "write")
    owner_write = guard.get("can", lambda *a, **k: None)(
        "notes", "write", user_id=7, owner_id=7,
    )
    foreign_write = guard.get("can", lambda *a, **k: None)(
        "notes", "write", user_id=7, owner_id=9,
    )
    require_error = ""
    try:
        guard.get("require", lambda *a, **k: None)("notes", "write")
    except Exception as exc:  # noqa: BLE001 — ждём именно PolicyError
        require_error = type(exc).__name__
    bad_rule = dc.set_policy(workdir, PROJECT, "notes", read="everyone")
    unknown_table = dc.set_policy(workdir, PROJECT, "ghost", read="public")

    other = _product(workdir, "p-foreign")
    (other / "app" / "policies.py").write_text("# чужой файл\n", encoding="utf-8")
    foreign_guard = dc.set_policy(workdir, "p-foreign", "notes", read="public")

    checks: dict[str, Any] = {
        "applied_ok": applied["ok"],
        "written": applied["written"],
        "policy": applied["policy"],
        "json_exists": (base / dc.POLICIES_JSON).is_file(),
        "guard_exists": guard_path.is_file(),
        "guard_matches": payload["guard_matches"],
        "guard_marker": dc.POLICIES_MARKER in guard_path.read_text(encoding="utf-8"),
        "guard_policy_of": guard.get("policy_of", lambda *a, **k: None)("notes", "read"),
        "allow_read": allow_read,
        "deny_write": deny_write,
        "owner_write": owner_write,
        "foreign_write": foreign_write,
        "require_error": require_error,
        "bad_rule_refused": bad_rule["ok"] is False and bool(bad_rule["error"]),
        "unknown_table_refused": unknown_table["ok"] is False and bool(unknown_table["error"]),
        "foreign_guard_refused": foreign_guard["ok"] is False and bool(foreign_guard["error"]),
        "payload_tables": payload["tables"].get("notes"),
    }
    ok = bool(
        checks["applied_ok"]
        and set(checks["written"]) == {dc.POLICIES_JSON, dc.POLICIES_FILE}
        and checks["policy"] == {"read": "public", "write": "owner"}
        and checks["json_exists"]
        and checks["guard_exists"]
        and checks["guard_matches"]
        and checks["guard_marker"]
        and checks["guard_policy_of"] == "public"
        and checks["allow_read"] is True
        and checks["deny_write"] is False
        and checks["owner_write"] is True
        and checks["foreign_write"] is False
        and checks["require_error"] == "PolicyError"
        and checks["bad_rule_refused"]
        and checks["unknown_table_refused"]
        and checks["foreign_guard_refused"]
        and checks["payload_tables"] == {"read": "public", "write": "owner"}
    )
    return {"ok": ok, "checks": checks}


def _migrate_phase(workdir: Path) -> dict[str, Any]:
    """Миграция поля: `ALTER TABLE` в базе и поле в `SCHEMA` продукта."""
    base = _product(workdir)
    added = dc.add_column(workdir, PROJECT, "notes", "priority", kind="integer", default="1")
    again = dc.add_column(workdir, PROJECT, "notes", "priority", kind="integer")
    schema = (base / "app" / "db.py").read_text(encoding="utf-8")
    columns = [
        col for item in dc.tables(workdir, PROJECT)["tables"] if item["name"] == "notes"
        for col in item["columns"]
    ]
    bad_kind = dc.add_column(workdir, PROJECT, "notes", "weird", kind="картинка")
    bad_name = dc.add_column(workdir, PROJECT, "notes", "Имя", kind="text")
    unknown = dc.add_column(workdir, PROJECT, "ghost", "field", kind="text")

    checks: dict[str, Any] = {
        "ok": added["ok"],
        "table": added["table"],
        "column": added["column"],
        "type": added["type"],
        "sql": added["sql"],
        "schema_updated": added["schema_updated"],
        "already": again["already"],
        "in_db": any(col["name"] == "priority" for col in columns),
        "in_schema": "priority INTEGER" in schema,
        "bad_kind_refused": bad_kind["ok"] is False and bool(bad_kind["error"]),
        "bad_name_refused": bad_name["ok"] is False and bool(bad_name["error"]),
        "unknown_table_refused": unknown["ok"] is False and bool(unknown["error"]),
    }
    ok = bool(
        checks["ok"]
        and checks["table"] == "notes"
        and checks["column"] == "priority"
        and checks["type"] == "integer"
        and "ALTER TABLE" in checks["sql"]
        and checks["schema_updated"] is True
        and checks["already"] is True
        and checks["in_db"]
        and checks["in_schema"]
        and checks["bad_kind_refused"]
        and checks["bad_name_refused"]
        and checks["unknown_table_refused"]
    )
    return {"ok": ok, "checks": checks}


def _http_phase(workdir: Path) -> dict[str, Any]:
    """Те же действия через роуты: страница, сводка, строки, политика, миграция."""
    _product(workdir)
    os.environ.setdefault("FACTORY_ENV", "test")
    os.environ.setdefault("FACTORY_LLM_BACKEND", "mock")
    os.environ["FACTORY_WORKDIR_ROOT"] = str(workdir)
    from fastapi.testclient import TestClient

    from factory.config import clear_settings_cache
    from factory.web import app as web_app

    clear_settings_cache()
    with TestClient(web_app.app) as client:
        page = client.get(f"/db/{PROJECT}")
        overview = client.get(f"/api/db/{PROJECT}")
        rows = client.get(f"/api/db/{PROJECT}/rows", params={"table": "notes"})
        unknown = client.get(f"/api/db/{PROJECT}/rows", params={"table": "nope"})
        added = client.post(
            f"/api/db/{PROJECT}/rows", json={"table": "notes", "values": {"title": "Третья"}},
        )
        after = client.get(f"/api/db/{PROJECT}/rows", params={"table": "notes"})
        policy = client.post(
            f"/api/db/{PROJECT}/policy",
            json={"table": "notes", "read": "public", "write": "owner"},
        )
        column = client.post(
            f"/api/db/{PROJECT}/column",
            json={"table": "notes", "name": "priority", "kind": "integer"},
        )
        missing = client.get("/api/db/nope")
    checks: dict[str, Any] = {
        "page_code": page.status_code,
        "page_has_console": "db-tables" in page.text,
        "overview_code": overview.status_code,
        "overview_ok": overview.json().get("ok"),
        "overview_tables": sorted(item["name"] for item in overview.json().get("tables") or []),
        "rows_code": rows.status_code,
        "rows_total": rows.json().get("total"),
        "unknown_is_200": unknown.status_code == 200 and unknown.json().get("ok") is False,
        "insert_ok": added.json().get("ok"),
        "total_after_insert": after.json().get("total"),
        "policy_ok": policy.status_code == 200 and policy.json().get("ok") is True,
        "column_ok": column.json().get("ok"),
        "missing_project_honest": missing.status_code == 200
        and missing.json().get("ok") is False,
    }
    ok = bool(
        checks["page_code"] == 200
        and checks["page_has_console"]
        and checks["overview_code"] == 200
        and checks["overview_ok"] is True
        and checks["overview_tables"] == ["notes", "sessions", "users"]
        and checks["rows_code"] == 200
        and checks["rows_total"] == 2
        and checks["unknown_is_200"]
        and checks["insert_ok"] is True
        and checks["total_after_insert"] == 3
        and checks["policy_ok"]
        and checks["column_ok"] is True
        and checks["missing_project_honest"]
    )
    return {"ok": ok, "checks": checks}


def _page_phase(workdir: Path) -> dict[str, Any]:
    """Страница консоли: панели на месте, внешних скриптов нет, id экранируется."""
    _product(workdir)
    text = dc.page(workdir, PROJECT)
    raw = dc.page(workdir, '<script>alert(1)</script>')
    panels = {
        name: marker in text
        for name, marker in {
            "tables": 'id="db-tables"',
            "rows": 'id="db-table"',
            "policies": 'id="db-policies"',
            "status": 'id="db-status"',
            "note": 'id="db-note"',
            "add_column": 'data-action="db-column"',
            "reload": 'data-action="db-reload"',
        }.items()
    }
    checks: dict[str, Any] = {
        **panels,
        "api_prefix": "/api/db/" in text,
        "project_attr": f'data-project="{PROJECT}"' in text,
        "no_external_scripts": "http://" not in text and "https://" not in text
        and "<script src" not in text,
        "id_escaped": "<script>alert(1)</script>" not in raw,
    }
    ok = bool(
        all(panels.values())
        and checks["api_prefix"]
        and checks["project_attr"]
        and checks["no_external_scripts"]
        and checks["id_escaped"]
    )
    return {"ok": ok, "checks": checks}


# --------------------------------------------------------------------- сборка


def _line(report: dict[str, Any]) -> str:
    """Короткая строка отчёта: таблицы, строки, правило и миграция."""
    phases = report["phases"]
    tables = phases.get("tables", {}).get("checks", {})
    rows = phases.get("rows", {}).get("checks", {})
    policy = phases.get("policy", {}).get("checks", {})
    migrate = phases.get("migrate", {}).get("checks", {})
    return (
        f"таблиц: {tables.get('count', '?')}; строк: {rows.get('total', '?')}; "
        f"правило notes.read={policy.get('guard_policy_of', '?')}; "
        f"миграция: notes.{migrate.get('column', '?')} (схема: {migrate.get('schema_updated')})"
    )


def main() -> int:
    workdir = Path(sys.argv[1]) if len(sys.argv) > 1 else Path(tempfile.mkdtemp(prefix="l99-"))
    workdir.mkdir(parents=True, exist_ok=True)
    report: dict[str, Any] = {"workdir": str(workdir), "phases": {}}
    order = [
        ("target", _target_phase),
        ("tables", _tables_phase),
        ("rows", _rows_phase),
        ("write", _write_phase),
        ("policy", _policy_phase),
        ("migrate", _migrate_phase),
        ("http", _http_phase),
        ("page", _page_phase),
    ]
    failed: list[str] = []
    for name, fn in order:
        try:
            result = fn(workdir)
        except Exception as exc:  # noqa: BLE001 — пробник обязан дойти до отчёта
            result = {"ok": False, "error": f"{type(exc).__name__}: {exc}"[:400]}
        report["phases"][name] = result
        if not result.get("ok"):
            failed.append(name)
    report["ok"] = not failed
    report["failed"] = failed
    report["line"] = _line(report)
    print(json.dumps(report, ensure_ascii=False, indent=2))
    return 0 if report["ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
