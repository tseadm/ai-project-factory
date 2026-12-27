"""L99: консоль данных продукта — таблицы, строки, политики и миграция.

Проверяем и пользу, и границы:

* **где база** — `data/app.db` или `DATABASE_URL` из `.env`; Postgres и путь
  наружу честно называются, а не показываются пустой таблицей;
* **чтение** — схема снимается с живой базы, имена таблиц берутся только из
  базы, соединение открыто `mode=ro`: чтение не может испортить данные;
* **запись** — `insert`/`delete_row` только для своих таблиц; `users`,
  `sessions`, `orders`, `subscriptions` в консоли только на чтение;
* **политики** — пишутся в `data/policies.json` и `app/policies.py`, и
  сгенерированный сторож действительно работает (`can`, `require`, `PolicyError`);
* **миграция** — поле появляется и в базе, и в `SCHEMA` `app/db.py`.
"""

from __future__ import annotations

import json
import sqlite3
from contextlib import contextmanager
from pathlib import Path

import pytest

from factory.services import data_console as dc

INDEX = (
    '<!DOCTYPE html>\n<html lang="ru"><head><meta charset="utf-8">'
    "</head><body>ok</body></html>\n"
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


def _sqlite(path: Path) -> None:
    """Создать базу продукта: служебные таблицы каркаса и свою `notes`."""
    path.parent.mkdir(parents=True, exist_ok=True)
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


def _product(workdir: Path, pid: str = "p1", *, db: bool = True) -> Path:
    """Продукт в каталоге прогона: страница, `app/db.py` и база."""
    base = workdir / pid
    (base / "app").mkdir(parents=True, exist_ok=True)
    (base / "index.html").write_text(INDEX, encoding="utf-8")
    (base / "app" / "db.py").write_text(DB_PY, encoding="utf-8")
    if db:
        _sqlite(base / "data" / "app.db")
    return base


# ---------------------------------------------------------------------------
# Где база продукта
# ---------------------------------------------------------------------------

class TestDbTarget:
    def test_the_scaffold_database_is_found_by_default(self, tmp_path):
        _product(tmp_path, "p1")
        target = dc.db_target(tmp_path, "p1")
        assert target.kind == "sqlite"
        assert target.rel == "data/app.db"
        assert target.exists is True

    def test_database_url_from_dot_env_is_honoured(self, tmp_path):
        base = _product(tmp_path, "p1")
        _sqlite(base / "data" / "other.db")
        (base / ".env").write_text("DATABASE_URL=sqlite:///data/other.db\n", encoding="utf-8")
        target = dc.db_target(tmp_path, "p1")
        assert target.rel == "data/other.db"
        assert target.exists is True

    def test_a_postgres_product_is_named_not_ignored(self, tmp_path):
        base = _product(tmp_path, "p1")
        (base / ".env").write_text(
            "DATABASE_URL=postgresql://user:pass@db.example.com/app\n", encoding="utf-8",
        )
        target = dc.db_target(tmp_path, "p1")
        assert target.kind == "postgres"
        assert target.path is None
        assert "Postgres" in target.note

    def test_a_path_outside_the_product_is_refused(self, tmp_path):
        base = _product(tmp_path, "p1")
        (base / ".env").write_text("DATABASE_URL=sqlite:///../../outside.db\n", encoding="utf-8")
        target = dc.db_target(tmp_path, "p1")
        assert target.path is None
        assert "вне каталога" in target.note

    def test_an_absolute_path_outside_the_product_is_refused(self, tmp_path):
        base = _product(tmp_path, "p1")
        outside = tmp_path / "outside.db"
        outside.write_text("", encoding="utf-8")
        (base / ".env").write_text(f"DATABASE_URL=sqlite:///{outside}\n", encoding="utf-8")
        assert dc.db_target(tmp_path, "p1").path is None

    def test_a_missing_project_says_so(self, tmp_path):
        target = dc.db_target(tmp_path, "nope")
        assert target.root is None
        assert target.note == "нет такого проекта"

    @pytest.mark.parametrize("bad", ["", "..", "../etc", "a/b", "p 1", "x" * 200])
    def test_a_bad_project_id_is_refused(self, tmp_path, bad):
        assert dc.db_target(tmp_path, bad).path is None

    def test_a_product_without_a_database_is_honest(self, tmp_path):
        _product(tmp_path, "p1", db=False)
        target = dc.db_target(tmp_path, "p1")
        assert target.exists is False
        assert "базы ещё нет" in target.note

    def test_supabase_infra_is_named_in_the_note(self, tmp_path):
        base = _product(tmp_path, "p1", db=False)
        (base / "infra.json").write_text(
            json.dumps({"api_url": "https://ref.supabase.co", "env": ["DATABASE_URL"]}),
            encoding="utf-8",
        )
        assert "supabase.co" in dc.db_target(tmp_path, "p1").note

    def test_a_blank_dot_env_value_falls_back_to_the_scaffold_path(self, tmp_path):
        base = _product(tmp_path, "p1")
        (base / ".env").write_text("DATABASE_URL=\nOTHER=1\n", encoding="utf-8")
        assert dc.db_target(tmp_path, "p1").rel == "data/app.db"


# ---------------------------------------------------------------------------
# Таблицы и строки
# ---------------------------------------------------------------------------

class TestTables:
    def test_the_tables_are_read_from_the_live_database(self, tmp_path):
        _product(tmp_path, "p1")
        body = dc.tables(tmp_path, "p1")
        assert body["ok"] is True
        names = [item["name"] for item in body["tables"]]
        assert names == ["notes", "sessions", "users"]

    def test_row_counts_are_real(self, tmp_path):
        _product(tmp_path, "p1")
        by_name = {item["name"]: item for item in dc.tables(tmp_path, "p1")["tables"]}
        assert by_name["notes"]["rows"] == 2
        assert by_name["users"]["rows"] == 1

    def test_columns_come_with_types_and_the_primary_key(self, tmp_path):
        _product(tmp_path, "p1")
        by_name = {item["name"]: item for item in dc.tables(tmp_path, "p1")["tables"]}
        columns = {c["name"]: c for c in by_name["notes"]["columns"]}
        assert set(columns) == {"id", "title", "body"}
        assert columns["id"]["pk"] is True
        assert columns["title"]["type"].upper() == "TEXT"

    def test_service_tables_are_read_only(self, tmp_path):
        _product(tmp_path, "p1")
        by_name = {item["name"]: item for item in dc.tables(tmp_path, "p1")["tables"]}
        assert by_name["users"]["readonly"] is True
        assert by_name["sessions"]["readonly"] is True
        assert by_name["notes"]["readonly"] is False

    def test_a_default_policy_is_owner_for_read_and_write(self, tmp_path):
        _product(tmp_path, "p1")
        by_name = {item["name"]: item for item in dc.tables(tmp_path, "p1")["tables"]}
        assert by_name["notes"]["policy"] == {"read": "owner", "write": "owner"}

    def test_the_limit_is_honest_about_truncation(self, tmp_path):
        _product(tmp_path, "p1")
        body = dc.tables(tmp_path, "p1", limit=2)
        assert len(body["tables"]) == 2
        assert body["truncated"] is True

    def test_a_missing_database_is_not_called_empty(self, tmp_path):
        _product(tmp_path, "p1", db=False)
        body = dc.tables(tmp_path, "p1")
        assert body["ok"] is False
        assert "базы ещё нет" in body["error"]

    def test_a_missing_project_is_answered_with_a_reason(self, tmp_path):
        body = dc.tables(tmp_path, "nope")
        assert body["ok"] is False
        assert body["error"] == "нет такого проекта"

    def test_a_corrupt_database_never_raises(self, tmp_path):
        base = _product(tmp_path, "p1", db=False)
        (base / "data").mkdir(parents=True, exist_ok=True)
        (base / "data" / "app.db").write_text("это не база", encoding="utf-8")
        body = dc.tables(tmp_path, "p1")
        assert body["ok"] is False
        assert body["error"]

    def test_reading_works_on_a_read_only_file(self, tmp_path):
        base = _product(tmp_path, "p1")
        (base / "data" / "app.db").chmod(0o444)
        try:
            assert dc.tables(tmp_path, "p1")["ok"] is True
        finally:
            (base / "data" / "app.db").chmod(0o644)

    def test_sqlite_internal_tables_are_hidden(self, tmp_path):
        base = _product(tmp_path, "p1")
        conn = sqlite3.connect(str(base / "data" / "app.db"))
        conn.execute("VACUUM")
        conn.close()
        names = [item["name"] for item in dc.tables(tmp_path, "p1")["tables"]]
        assert all(not name.startswith("sqlite_") for name in names)


class TestRows:
    def test_the_rows_of_a_table_are_shown(self, tmp_path):
        _product(tmp_path, "p1")
        body = dc.rows(tmp_path, "p1", "notes")
        assert body["ok"] is True
        assert body["columns"] == ["id", "title", "body"]
        assert [row["title"] for row in body["rows"]] == ["Первая", "Вторая"]
        assert body["total"] == 2

    def test_the_limit_and_offset_work(self, tmp_path):
        _product(tmp_path, "p1")
        page = dc.rows(tmp_path, "p1", "notes", limit=1, offset=1)
        assert [row["title"] for row in page["rows"]] == ["Вторая"]
        assert page["truncated"] is False

    def test_truncation_is_reported(self, tmp_path):
        _product(tmp_path, "p1")
        body = dc.rows(tmp_path, "p1", "notes", limit=1)
        assert body["truncated"] is True

    def test_an_unknown_table_is_refused(self, tmp_path):
        _product(tmp_path, "p1")
        body = dc.rows(tmp_path, "p1", "nope")
        assert body["ok"] is False
        assert "такой таблицы" in body["error"]

    @pytest.mark.parametrize(
        "bad", ["notes; DROP TABLE notes", 'notes" OR 1=1', "sqlite_master", "../app.db", ""],
    )
    def test_a_table_name_from_the_request_is_not_trusted(self, tmp_path, bad):
        _product(tmp_path, "p1")
        assert dc.rows(tmp_path, "p1", bad)["ok"] is False

    def test_reading_with_a_service_table_still_works(self, tmp_path):
        _product(tmp_path, "p1")
        body = dc.rows(tmp_path, "p1", "users")
        assert body["ok"] is True
        assert body["readonly"] is True
        assert body["rows"][0]["email"] == "a@b.c"

    def test_a_blob_is_not_dumped_into_json(self, tmp_path):
        base = _product(tmp_path, "p1")
        conn = sqlite3.connect(str(base / "data" / "app.db"))
        conn.execute("INSERT INTO notes (title, body) VALUES ('Третья', ?)", (b"\x00\x01\x02",))
        conn.commit()
        conn.close()
        rows = dc.rows(tmp_path, "p1", "notes")["rows"]
        assert rows[2]["body"].startswith("‹blob")

    def test_a_long_text_is_clipped(self, tmp_path):
        base = _product(tmp_path, "p1")
        conn = sqlite3.connect(str(base / "data" / "app.db"))
        conn.execute("INSERT INTO notes (title, body) VALUES ('Длинная', ?)", ("я" * 900,))
        conn.commit()
        conn.close()
        rows = dc.rows(tmp_path, "p1", "notes")["rows"]
        assert len(rows[2]["body"]) < 900

    def test_a_missing_database_is_reported_not_raised(self, tmp_path):
        _product(tmp_path, "p1", db=False)
        body = dc.rows(tmp_path, "p1", "notes")
        assert body["ok"] is False
        assert body["error"]


# ---------------------------------------------------------------------------
# Запись: только свои таблицы
# ---------------------------------------------------------------------------

class TestWrite:
    def test_a_row_is_inserted_into_an_own_table(self, tmp_path):
        _product(tmp_path, "p1")
        body = dc.insert(tmp_path, "p1", "notes", {"title": "Третья", "body": "ещё"})
        assert body["ok"] is True
        assert body["id"] == 3
        assert dc.rows(tmp_path, "p1", "notes")["total"] == 3

    def test_service_tables_refuse_writes(self, tmp_path):
        _product(tmp_path, "p1")
        body = dc.insert(
            tmp_path, "p1", "users", {"email": "x@y.z", "password_hash": "plain"},
        )
        assert body["ok"] is False
        assert "только на чтение" in body["error"]

    def test_columns_that_do_not_exist_are_not_guessed(self, tmp_path):
        _product(tmp_path, "p1")
        body = dc.insert(tmp_path, "p1", "notes", {"nope": "1"})
        assert body["ok"] is False
        assert "ни одно поле" in body["error"]

    def test_an_unknown_table_refuses_the_insert(self, tmp_path):
        _product(tmp_path, "p1")
        assert dc.insert(tmp_path, "p1", "nope", {"title": "x"})["ok"] is False

    def test_a_row_is_deleted_by_its_id(self, tmp_path):
        _product(tmp_path, "p1")
        body = dc.delete_row(tmp_path, "p1", "notes", "1")
        assert body["ok"] is True
        assert body["deleted"] == 1
        assert dc.rows(tmp_path, "p1", "notes")["total"] == 1

    def test_deleting_from_a_service_table_is_refused(self, tmp_path):
        _product(tmp_path, "p1")
        body = dc.delete_row(tmp_path, "p1", "users", "1")
        assert body["ok"] is False
        assert "только на чтение" in body["error"]

    def test_deleting_without_an_id_is_refused(self, tmp_path):
        _product(tmp_path, "p1")
        assert dc.delete_row(tmp_path, "p1", "notes", "")["ok"] is False

    def test_writing_without_a_database_is_honest(self, tmp_path):
        _product(tmp_path, "p1", db=False)
        assert dc.insert(tmp_path, "p1", "notes", {"title": "x"})["ok"] is False


# ---------------------------------------------------------------------------
# Политики доступа — как код продукта
# ---------------------------------------------------------------------------

class TestPolicies:
    def test_the_payload_lists_tables_with_defaults(self, tmp_path):
        _product(tmp_path, "p1")
        body = dc.policies_payload(tmp_path, "p1")
        assert body["ok"] is True
        assert body["tables"]["notes"] == {"read": "owner", "write": "owner"}
        assert body["guard_exists"] is False

    def test_setting_a_policy_writes_the_data_and_the_guard(self, tmp_path):
        base = _product(tmp_path, "p1")
        body = dc.set_policy(tmp_path, "p1", "notes", read="public", write="owner")
        assert body["ok"] is True
        assert set(body["written"]) == {dc.POLICIES_JSON, dc.POLICIES_FILE}
        data = json.loads((base / dc.POLICIES_JSON).read_text(encoding="utf-8"))
        assert data["tables"]["notes"] == {"read": "public", "write": "owner"}
        assert (base / dc.POLICIES_FILE).is_file()

    def test_the_generated_guard_really_guards(self, tmp_path):
        base = _product(tmp_path, "p1")
        dc.set_policy(tmp_path, "p1", "notes", read="public", write="owner")
        dc.set_policy(tmp_path, "p1", "users", read="nobody", write="service")
        scope: dict[str, object] = {}
        exec((base / dc.POLICIES_FILE).read_text(encoding="utf-8"), scope)  # noqa: S102
        can = scope["can"]
        policy_of = scope["policy_of"]
        assert policy_of("notes", "read") == "public"
        assert can("notes", "read") is True
        assert can("notes", "write", user_id=7, owner_id=7) is True
        assert can("notes", "write", user_id=7, owner_id=8) is False
        assert can("notes", "write") is False
        assert can("users", "write", service=True) is True
        assert can("users", "write", user_id=1) is False
        assert can("users", "read", service=True) is False
        with pytest.raises(Exception):
            scope["require"]("users", "read")

    def test_a_public_rule_opens_reading_to_anyone(self, tmp_path):
        base = _product(tmp_path, "p1")
        dc.set_policy(tmp_path, "p1", "notes", read="public")
        scope: dict[str, object] = {}
        exec((base / dc.POLICIES_FILE).read_text(encoding="utf-8"), scope)  # noqa: S102
        assert scope["can"]("notes", "read") is True

    def test_an_unknown_rule_is_refused(self, tmp_path):
        _product(tmp_path, "p1")
        body = dc.set_policy(tmp_path, "p1", "notes", read="everyone")
        assert body["ok"] is False
        assert "неизвестно" in body["error"]

    def test_an_unknown_table_is_refused(self, tmp_path):
        _product(tmp_path, "p1")
        body = dc.set_policy(tmp_path, "p1", "nope", read="public")
        assert body["ok"] is False
        assert "нет в продукте" in body["error"]

    def test_a_bad_table_name_is_refused(self, tmp_path):
        _product(tmp_path, "p1")
        assert dc.set_policy(tmp_path, "p1", "notes; DROP", read="public")["ok"] is False

    def test_a_foreign_guard_file_is_not_overwritten(self, tmp_path):
        base = _product(tmp_path, "p1")
        (base / dc.POLICIES_FILE).write_text("# свои правила\n", encoding="utf-8")
        body = dc.set_policy(tmp_path, "p1", "notes", read="public")
        assert body["ok"] is False
        assert "написан не консолью" in body["error"]
        assert (base / dc.POLICIES_FILE).read_text(encoding="utf-8") == "# свои правила\n"

    def test_a_broken_policies_file_reads_as_defaults(self, tmp_path):
        base = _product(tmp_path, "p1")
        (base / dc.POLICIES_JSON).parent.mkdir(parents=True, exist_ok=True)
        (base / dc.POLICIES_JSON).write_text("{это не json", encoding="utf-8")
        body = dc.policies_payload(tmp_path, "p1")
        assert body["tables"]["notes"] == {"read": "owner", "write": "owner"}

    def test_the_guard_matches_after_a_change(self, tmp_path):
        _product(tmp_path, "p1")
        dc.set_policy(tmp_path, "p1", "notes", read="public")
        assert dc.policies_payload(tmp_path, "p1")["guard_matches"] is True

    def test_rules_survive_a_reload(self, tmp_path):
        _product(tmp_path, "p1")
        dc.set_policy(tmp_path, "p1", "notes", read="public", write="service")
        tables = {item["name"]: item for item in dc.tables(tmp_path, "p1")["tables"]}
        assert tables["notes"]["policy"] == {"read": "public", "write": "service"}

    def test_the_guard_has_no_calls_back_to_the_factory(self, tmp_path):
        base = _product(tmp_path, "p1")
        dc.set_policy(tmp_path, "p1", "notes", read="public")
        text = (base / dc.POLICIES_FILE).read_text(encoding="utf-8")
        assert "factory" not in text
        assert "import sqlite3" not in text


# ---------------------------------------------------------------------------
# Миграция: поле в базе и в SCHEMA
# ---------------------------------------------------------------------------

class TestMigration:
    def test_a_column_is_added_to_the_database_and_the_schema(self, tmp_path):
        base = _product(tmp_path, "p1")
        body = dc.add_column(tmp_path, "p1", "notes", "priority", kind="integer", default="1")
        assert body["ok"] is True
        assert body["schema_updated"] is True
        assert "priority" in {c["name"] for c in dc.tables(tmp_path, "p1")["tables"][0]["columns"]}
        text = (base / "app" / "db.py").read_text(encoding="utf-8")
        assert "priority INTEGER" in text

    def test_the_schema_still_parses_after_the_migration(self, tmp_path):
        from factory.services import backend_edit

        _product(tmp_path, "p1")
        dc.add_column(tmp_path, "p1", "notes", "priority", kind="integer")
        loaded = backend_edit.load_db(tmp_path / "p1")
        assert loaded is not None
        assert loaded[1].tables["notes"].column("priority") is not None

    def test_a_new_row_gets_the_default(self, tmp_path):
        _product(tmp_path, "p1")
        dc.add_column(tmp_path, "p1", "notes", "priority", kind="integer", default="5")
        dc.insert(tmp_path, "p1", "notes", {"title": "Третья"})
        rows = dc.rows(tmp_path, "p1", "notes")["rows"]
        assert rows[-1]["priority"] == 5

    def test_adding_the_same_column_twice_is_not_an_error(self, tmp_path):
        _product(tmp_path, "p1")
        dc.add_column(tmp_path, "p1", "notes", "priority", kind="integer")
        body = dc.add_column(tmp_path, "p1", "notes", "priority", kind="integer")
        assert body["ok"] is True
        assert body["already"] is True

    def test_a_bad_field_name_is_refused(self, tmp_path):
        _product(tmp_path, "p1")
        assert dc.add_column(tmp_path, "p1", "notes", "Priority; DROP")["ok"] is False

    def test_an_unknown_kind_is_refused(self, tmp_path):
        _product(tmp_path, "p1")
        body = dc.add_column(tmp_path, "p1", "notes", "priority", kind="blob")
        assert body["ok"] is False
        assert "неизвестный тип" in body["error"]

    def test_an_unknown_table_is_refused(self, tmp_path):
        _product(tmp_path, "p1")
        assert dc.add_column(tmp_path, "p1", "nope", "priority")["ok"] is False

    def test_a_text_column_with_a_default_is_written(self, tmp_path):
        _product(tmp_path, "p1")
        body = dc.add_column(tmp_path, "p1", "notes", "status", kind="text", default="new")
        assert body["ok"] is True
        assert "DEFAULT 'new'" in body["sql"]

    def test_without_app_db_py_the_database_is_migrated_alone(self, tmp_path):
        base = _product(tmp_path, "p1")
        (base / "app" / "db.py").unlink()
        body = dc.add_column(tmp_path, "p1", "notes", "priority", kind="integer")
        assert body["ok"] is True
        assert body["schema_updated"] is False
        assert "схему не правили" in body["note"]

    def test_a_table_missing_from_the_schema_is_named(self, tmp_path):
        base = _product(tmp_path, "p1")
        text = (base / "app" / "db.py").read_text(encoding="utf-8")
        (base / "app" / "db.py").write_text(
            text.split("CREATE TABLE IF NOT EXISTS notes")[0] + '"""\n', encoding="utf-8",
        )
        body = dc.add_column(tmp_path, "p1", "notes", "priority", kind="integer")
        assert body["ok"] is True
        assert body["schema_updated"] is False
        assert "notes" in body["note"]

    def test_migrating_without_a_database_is_honest(self, tmp_path):
        _product(tmp_path, "p1", db=False)
        assert dc.add_column(tmp_path, "p1", "notes", "priority")["ok"] is False


# ---------------------------------------------------------------------------
# Сводка и страница
# ---------------------------------------------------------------------------

class TestConsole:
    def test_the_console_answers_with_tables_and_policies(self, tmp_path):
        _product(tmp_path, "p1")
        body = dc.console(tmp_path, "p1")
        assert body["ok"] is True
        assert body["db"] == "data/app.db"
        assert body["count"] == 3
        assert body["policies"]["notes"] == {"read": "owner", "write": "owner"}

    def test_the_console_names_the_service_tables_as_read_only(self, tmp_path):
        _product(tmp_path, "p1")
        assert "users" in dc.console(tmp_path, "p1")["readonly"]

    def test_a_missing_project_never_raises(self, tmp_path):
        body = dc.console(tmp_path, "nope")
        assert body["ok"] is False
        assert body["error"] == "нет такого проекта"

    def test_the_line_for_the_logs_is_short_and_counts(self, tmp_path):
        _product(tmp_path, "p1")
        line = dc.as_line(dc.console(tmp_path, "p1"))
        assert "data/app.db" in line
        assert "3 таблиц" in line
        assert "\n" not in line

    def test_the_line_says_when_the_database_is_missing(self, tmp_path):
        _product(tmp_path, "p1", db=False)
        assert "базы нет" in dc.as_line(dc.console(tmp_path, "p1"))


class TestPage:
    def test_the_page_is_the_data_console(self, tmp_path):
        page = dc.page(tmp_path, "p1")
        assert 'data-project="p1"' in page
        assert 'id="db-tables"' in page
        assert "/api/db/" in page

    def test_the_page_has_policy_and_migration_controls(self, tmp_path):
        page = dc.page(tmp_path, "p1")
        assert 'data-action="db-column"' in page
        assert 'data-action="db-reload"' in page
        assert "db-policies" in page

    def test_the_page_does_not_load_external_scripts(self, tmp_path):
        page = dc.page(tmp_path, "p1")
        assert "http://" not in page
        assert "https://" not in page
        assert "<script src" not in page

    def test_the_project_id_is_escaped(self, tmp_path):
        page = dc.page(tmp_path, "<script>alert(1)</script>")
        assert "<script>alert(1)</script>" not in page

    def test_the_page_works_without_any_settings(self, tmp_path):
        assert "Данные" in dc.page(tmp_path, "")


# ---------------------------------------------------------------------------
# Роуты
# ---------------------------------------------------------------------------

def _prepare_env(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setenv("FACTORY_ENV", "test")
    monkeypatch.setenv("FACTORY_LLM_BACKEND", "mock")
    monkeypatch.setenv("FACTORY_AUTO_APPROVE_GATES", "false")
    monkeypatch.setenv("FACTORY_CHECKPOINT_DB_PATH", str(tmp_path / "ckpt.sqlite3"))
    monkeypatch.setenv("FACTORY_WORKDIR_ROOT", str(tmp_path / "projects"))
    monkeypatch.setenv("FACTORY_GATES_DIR", str(tmp_path / "gates"))
    monkeypatch.setenv("FACTORY_PRODUCT_EVENTS_PATH", str(tmp_path / "events.jsonl"))
    monkeypatch.chdir(tmp_path)


@contextmanager
def _client(tmp_path: Path, monkeypatch):
    _prepare_env(tmp_path, monkeypatch)
    from factory.config import clear_settings_cache

    clear_settings_cache()
    from fastapi.testclient import TestClient

    from factory.web import app as web_app

    try:
        with TestClient(web_app.app) as tc:
            yield tc
    finally:
        clear_settings_cache()


@pytest.fixture()
def client(tmp_path, monkeypatch):
    with _client(tmp_path, monkeypatch) as tc:
        yield tc


class TestDbRoutes:
    def test_the_page_opens(self, client):
        r = client.get("/db/p1")
        assert r.status_code == 200
        assert "db-tables" in r.text

    def test_the_overview_lists_the_tables(self, client, tmp_path):
        _product(tmp_path / "projects", "p1")
        r = client.get("/api/db/p1")
        assert r.status_code == 200
        body = r.json()
        assert body["ok"] is True
        assert [item["name"] for item in body["tables"]] == ["notes", "sessions", "users"]

    def test_rows_come_back_with_columns(self, client, tmp_path):
        _product(tmp_path / "projects", "p1")
        r = client.get("/api/db/p1/rows", params={"table": "notes"})
        assert r.status_code == 200
        assert r.json()["rows"][0]["title"] == "Первая"

    def test_an_unknown_table_is_a_200_with_a_reason(self, client, tmp_path):
        _product(tmp_path / "projects", "p1")
        r = client.get("/api/db/p1/rows", params={"table": "nope"})
        assert r.status_code == 200
        assert r.json()["ok"] is False

    def test_a_row_is_inserted_through_the_route(self, client, tmp_path):
        _product(tmp_path / "projects", "p1")
        r = client.post("/api/db/p1/rows", json={"table": "notes", "values": {"title": "Третья"}})
        assert r.status_code == 200
        assert r.json()["ok"] is True
        after = client.get("/api/db/p1/rows", params={"table": "notes"}).json()
        assert after["total"] == 3

    def test_a_row_is_deleted_through_the_route(self, client, tmp_path):
        _product(tmp_path / "projects", "p1")
        r = client.post("/api/db/p1/delete", json={"table": "notes", "row_id": 1})
        assert r.status_code == 200
        assert r.json()["deleted"] == 1

    def test_a_policy_is_saved_through_the_route(self, client, tmp_path):
        base = _product(tmp_path / "projects", "p1")
        r = client.post(
            "/api/db/p1/policy", json={"table": "notes", "read": "public", "write": "owner"},
        )
        assert r.status_code == 200
        assert r.json()["ok"] is True
        assert (base / dc.POLICIES_FILE).is_file()

    def test_a_column_is_added_through_the_route(self, client, tmp_path):
        _product(tmp_path / "projects", "p1")
        r = client.post(
            "/api/db/p1/column", json={"table": "notes", "name": "priority", "kind": "integer"},
        )
        assert r.status_code == 200
        assert r.json()["ok"] is True

    def test_a_missing_project_is_answered_honestly(self, client):
        r = client.get("/api/db/nope")
        assert r.status_code == 200
        assert r.json()["ok"] is False


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------

def _json_out(text: str) -> dict:
    """JSON из вывода CLI: аудит пишется в тот же поток, ответ — с первой `{`."""
    return json.loads(text[text.index("{"):])


class TestDbCli:
    def _run(self, tmp_path, monkeypatch, args: list[str]):
        from typer.testing import CliRunner

        from factory.cli import app as cli_app

        _prepare_env(tmp_path, monkeypatch)
        from factory.config import clear_settings_cache

        clear_settings_cache()
        return CliRunner().invoke(cli_app, args)

    def test_the_command_prints_the_tables(self, tmp_path, monkeypatch):
        _product(tmp_path / "projects", "p1")
        result = self._run(tmp_path, monkeypatch, ["db", "p1", "--json"])
        assert result.exit_code == 0, result.output
        payload = _json_out(result.stdout)
        assert payload["console"]["count"] == 3
        assert payload["page_url"] == "/db/p1"

    def test_the_rows_are_shown_only_when_asked(self, tmp_path, monkeypatch):
        _product(tmp_path / "projects", "p1")
        without = self._run(tmp_path, monkeypatch, ["db", "p1", "--json"])
        assert "rows" not in _json_out(without.stdout)
        with_rows = self._run(
            tmp_path, monkeypatch, ["db", "p1", "--table", "notes", "--json"],
        )
        payload = _json_out(with_rows.stdout)
        assert payload["rows"]["total"] == 2

    def test_a_policy_is_applied_from_the_command(self, tmp_path, monkeypatch):
        base = _product(tmp_path / "projects", "p1")
        result = self._run(
            tmp_path, monkeypatch,
            ["db", "p1", "--policy", "notes:read=public,write=owner", "--json"],
        )
        assert result.exit_code == 0, result.output
        payload = _json_out(result.stdout)
        assert payload["applied"][0]["ok"] is True
        assert payload["console"]["policies"]["notes"]["read"] == "public"
        assert (base / dc.POLICIES_JSON).is_file()

    def test_a_column_is_added_from_the_command(self, tmp_path, monkeypatch):
        _product(tmp_path / "projects", "p1")
        result = self._run(
            tmp_path, monkeypatch,
            ["db", "p1", "--add-column", "notes:priority:integer", "--json"],
        )
        assert result.exit_code == 0, result.output
        assert _json_out(result.stdout)["applied"][0]["ok"] is True

    def test_a_row_is_inserted_from_the_command(self, tmp_path, monkeypatch):
        _product(tmp_path / "projects", "p1")
        result = self._run(
            tmp_path, monkeypatch,
            ["db", "p1", "--insert", "notes:title=Третья,body=текст", "--json"],
        )
        assert result.exit_code == 0, result.output
        assert _json_out(result.stdout)["applied"][0]["ok"] is True

    def test_a_row_is_deleted_from_the_command(self, tmp_path, monkeypatch):
        _product(tmp_path / "projects", "p1")
        result = self._run(tmp_path, monkeypatch, ["db", "p1", "--delete", "notes:2", "--json"])
        assert result.exit_code == 0, result.output
        assert _json_out(result.stdout)["applied"][0]["deleted"] == 1

    def test_the_human_output_prints_the_tables(self, tmp_path, monkeypatch):
        _product(tmp_path / "projects", "p1")
        result = self._run(tmp_path, monkeypatch, ["db", "p1"])
        assert result.exit_code == 0, result.output
        assert "notes" in result.output

    def test_a_missing_project_is_reported_honestly(self, tmp_path, monkeypatch):
        result = self._run(tmp_path, monkeypatch, ["db", "nope", "--json"])
        assert result.exit_code == 0, result.output
        assert _json_out(result.stdout)["console"]["ok"] is False

    def test_the_project_argument_is_required(self, tmp_path, monkeypatch):
        result = self._run(tmp_path, monkeypatch, ["db"])
        assert result.exit_code == 2
