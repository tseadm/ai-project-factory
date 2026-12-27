"""L93: конструктор данных и правил — перетащить поле → роут → превью.

Тесты идут по слоям: сверка «скрипт ↔ API» (`api_wiring`), разбор схемы,
операции над сущностями, генераторы роутов и тестов, полный ход `apply_ops`
(включая откат при покрасневших тестах продукта), снимок для панели и веб-слой.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from factory.domain.idea import Idea, RevenueEstimate
from factory.services import api_wiring as aw
from factory.services import app_scaffold, chat_edit
from factory.services import backend_edit as be

SCHEMA_BODY = """
CREATE TABLE IF NOT EXISTS users (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    email TEXT NOT NULL UNIQUE,
    password_hash TEXT NOT NULL,
    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
);

CREATE TABLE IF NOT EXISTS notes (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    title TEXT NOT NULL,
    done INTEGER NOT NULL DEFAULT 0
);

CREATE INDEX IF NOT EXISTS idx_notes_title ON notes(title);
"""

DB = f'''"""Данные продукта."""

SCHEMA = """{SCHEMA_BODY}"""


def init_db() -> None:
    pass
'''

MAIN = '''"""Точка входа продукта."""

from fastapi import FastAPI

app = FastAPI()


@app.get("/health")
def health() -> dict:
    return {"status": "ok"}
'''


# --------------------------------------------------------------------- хелперы


def _product(tmp_path: Path, name: str = "prod") -> Path:
    """Мини-продукт с настоящей схемой и точкой входа."""
    root = tmp_path / "projects" / name
    (root / "app").mkdir(parents=True, exist_ok=True)
    (root / "app" / "__init__.py").write_text("", encoding="utf-8")
    (root / "app" / "db.py").write_text(DB, encoding="utf-8")
    (root / "app" / "main.py").write_text(MAIN, encoding="utf-8")
    (root / "index.html").write_text(
        "<!DOCTYPE html>\n<html><body><h1 id='t'>x</h1></body></html>\n", encoding="utf-8",
    )
    return root


def _wd(tmp_path: Path) -> Path:
    """Корень рабочих каталогов: продукты лежат в `projects/<id>`."""
    return tmp_path / "projects"


def _doc() -> be.Doc:
    return be.parse_schema(SCHEMA_BODY)


def _idea() -> Idea:
    return Idea(
        title="Запись клиентов",
        description="приложение с базой данных и входом",
        target_market="Малый бизнес",
        revenue_estimate_monthly_usd=RevenueEstimate(low=100, mid=500, high=2000),
        effort_estimate_days=10,
        competition_score=0.3,
        confidence=0.7,
        core_features=["онлайн-запись", "авторизация", "база данных"],
    )


# ------------------------------------------------------- сверка «скрипт ↔ API»


def test_normalize_path_drops_the_query_and_turns_placeholders_into_one_shape():
    assert aw.normalize_path("/api/orders?limit=5") == "/api/orders"
    assert aw.normalize_path("/api/orders#top") == "/api/orders"
    assert aw.normalize_path("api/orders/") == "/api/orders"
    assert aw.normalize_path("/api/orders/<int:order_id>") == "/api/orders/{}"
    assert aw.normalize_path("/api/orders/${id}") == "/api/orders/{}"


def test_paths_match_treats_a_placeholder_as_any_segment():
    assert aw.paths_match("/api/orders/7", "/api/orders/{item_id}")
    assert aw.paths_match("/api/orders/{id}", "/api/orders/{item_id}")
    assert not aw.paths_match("/api/orders", "/api/orders/{item_id}")
    assert not aw.paths_match("/api/orders/7/items", "/api/orders/{item_id}")


def test_js_calls_read_fetch_axios_and_xhr():
    text = (
        "fetch('/api/orders');\n"
        "fetch('/api/orders', { method: 'POST', body: pay });\n"
        "fetch('/api/orders?limit=5');\n"
        "axios.post('/api/pay/checkout');\n"
        "const x = new XMLHttpRequest(); x.open('DELETE', '/api/orders/7');\n"
        "fetch('/not-api/thing');\n"
    )
    calls = aw.js_api_calls(text)
    assert ("GET", "/api/orders") in calls
    assert ("POST", "/api/orders") in calls
    assert ("POST", "/api/pay/checkout") in calls
    assert ("DELETE", "/api/orders/7") in calls
    assert all(path.startswith("/api") for _method, path in calls)
    assert len(calls) == len(set(calls))


def test_py_routes_follow_the_router_prefix():
    text = (
        "from fastapi import APIRouter\n"
        'router = APIRouter(prefix="/api/orders")\n\n\n'
        '@router.get("")\ndef index():\n    return {}\n\n\n'
        '@router.post("/{order_id}/pay")\ndef pay(order_id: int):\n    return {}\n\n\n'
        '@router.delete("/{order_id}")\ndef drop(order_id: int):\n    return {}\n'
    )
    routes = aw.py_routes(text)
    assert routes == [
        "GET /api/orders",
        "POST /api/orders/{order_id}/pay",
        "DELETE /api/orders/{order_id}",
    ]


def test_py_routes_ignore_non_api_pages_and_broken_files():
    assert aw.py_routes('@app.get("/health")\ndef health():\n    return {}\n') == []
    assert aw.py_routes("def broken(:\n") == []


def test_check_api_wiring_finds_a_call_without_a_route(tmp_path):
    root = tmp_path / "p"
    (root / "app").mkdir(parents=True)
    (root / "app" / "api.py").write_text(
        "from fastapi import APIRouter\n"
        'router = APIRouter(prefix="/api/orders")\n\n\n'
        '@router.get("")\ndef index():\n    return {}\n',
        encoding="utf-8",
    )
    (root / "app.js").write_text(
        "fetch('/api/orders');\nfetch('/api/payments');\n", encoding="utf-8",
    )
    report = aw.check_api_wiring(root)
    assert report.ok is False
    assert report.missing == ("GET /api/payments",)
    assert "GET /api/orders" in report.routes
    assert aw.as_lines(report) == ["вызов без роута: GET /api/payments"]


def test_check_api_wiring_is_quiet_when_the_script_matches_the_backend(tmp_path):
    root = tmp_path / "p"
    (root / "app").mkdir(parents=True)
    (root / "app" / "api.py").write_text(
        "from fastapi import APIRouter\n"
        'router = APIRouter(prefix="/api/tasks")\n\n\n'
        '@router.get("")\ndef index():\n    return {}\n\n\n'
        '@router.post("")\ndef create():\n    return {}\n',
        encoding="utf-8",
    )
    (root / "app.js").write_text(
        "fetch('/api/tasks');\nfetch('/api/tasks', { method: 'POST' });\n", encoding="utf-8",
    )
    report = aw.check_api_wiring(root)
    assert report.ok is True
    assert report.missing == ()
    assert report.unused == ()
    assert aw.as_lines(report) == []


def test_an_unused_route_is_a_hint_not_an_error(tmp_path):
    root = tmp_path / "p"
    (root / "app").mkdir(parents=True)
    (root / "app" / "api.py").write_text(
        "from fastapi import APIRouter\n"
        'router = APIRouter(prefix="/api/seed")\n\n\n'
        '@router.post("")\ndef seed():\n    return {}\n',
        encoding="utf-8",
    )
    report = aw.check_api_wiring(root)
    assert report.ok is True
    assert report.unused == ("POST /api/seed",)


def test_vendors_and_caches_are_not_read_by_the_wiring_check(tmp_path):
    root = tmp_path / "p"
    (root / "node_modules" / "left-pad").mkdir(parents=True)
    (root / "node_modules" / "left-pad" / "index.js").write_text(
        "fetch('/api/from-a-vendor');\n", encoding="utf-8",
    )
    assert aw.frontend_calls(root) == []


# ------------------------------------------------------------------- разбор схемы


def test_parse_schema_reads_tables_columns_and_constraints():
    doc = _doc()
    assert sorted(doc.tables) == ["notes", "users"]
    users = doc.tables["users"]
    assert [c.name for c in users.columns] == ["id", "email", "password_hash", "created_at"]
    assert users.column("id").tail == "PRIMARY KEY AUTOINCREMENT"
    assert users.column("created_at").kind == "timestamp"
    assert users.column("email").kind == "text"
    assert doc.tables["notes"].column("done").kind == "integer"


@pytest.mark.parametrize(
    ("sql_type", "tail", "expected"),
    [
        ("INTEGER", "", "integer"),
        ("REAL", "", "real"),
        ("TEXT", "NOT NULL DEFAULT CURRENT_TIMESTAMP", "timestamp"),
        ("TEXT", "NOT NULL", "text"),
    ],
)
def test_column_kind_is_what_the_panel_shows(sql_type, tail, expected):
    assert be.Column(name="x", sql_type=sql_type, tail=tail).kind == expected


def test_render_schema_keeps_untouched_text_byte_for_byte():
    doc = _doc()
    assert be.render_schema(doc) == SCHEMA_BODY


def test_a_touched_table_is_rendered_again_and_the_rest_stays_as_it_was():
    doc = _doc()
    doc.tables["notes"].columns.append(be.Column(name="author", sql_type="TEXT", tail="NOT NULL"))
    doc.touched.add("notes")
    text = be.render_schema(doc)
    assert text.count("idx_notes_title") == 1
    assert "    author TEXT NOT NULL" in text
    assert be.parse_schema(text).tables["notes"].column("author") is not None


def test_a_constraint_keeps_its_commas_inside_brackets():
    body = (
        "CREATE TABLE IF NOT EXISTS pairs (\n"
        "    id INTEGER PRIMARY KEY AUTOINCREMENT,\n"
        "    a TEXT NOT NULL,\n"
        "    CHECK (a IN ('x', 'y'))\n"
        ");"
    )
    table = be.parse_schema(body).tables["pairs"]
    assert [c.name for c in table.columns] == ["id", "a"]
    assert table.constraints == ["CHECK (a IN ('x', 'y'))"]


def test_load_db_reports_a_product_without_a_schema(tmp_path):
    root = tmp_path / "p"
    (root / "app").mkdir(parents=True)
    (root / "app" / "db.py").write_text('"""пусто"""\n', encoding="utf-8")
    assert be.load_db(root) is None


# -------------------------------------------------------------------- операции


def test_field_add_writes_the_column_and_marks_the_table_changed():
    doc = _doc()
    ok, note = be.apply_one(doc, "field.add", {"table": "notes", "name": "due_at", "type": "text"})
    assert ok is True
    assert "due_at" in note
    assert doc.tables["notes"].column("due_at").sql_type == "TEXT"
    assert "notes" in doc.touched


def test_field_add_with_required_and_with_a_link_to_another_table():
    doc = _doc()
    assert be.apply_one(
        doc, "field.add", {"table": "notes", "name": "slug", "type": "text", "required": True},
    )[0]
    assert doc.tables["notes"].column("slug").tail == "NOT NULL"
    assert be.apply_one(
        doc, "field.add",
        {"table": "notes", "name": "user_id", "type": "integer", "link": "users"},
    )[0]
    assert doc.tables["notes"].column("user_id").tail == "REFERENCES users(id) NOT NULL"


def test_field_add_refuses_a_unknown_link_table_and_a_duplicate():
    doc = _doc()
    ok, note = be.apply_one(
        doc, "field.add", {"table": "notes", "name": "x_link", "type": "integer", "link": "ghosts"},
    )
    assert ok is False
    assert "ghosts" in note
    ok, note = be.apply_one(doc, "field.add", {"table": "notes", "name": "title", "type": "text"})
    assert ok is False
    assert "уже есть" in note


def test_field_add_refuses_a_name_outside_the_white_list_and_a_unknown_type():
    doc = _doc()
    bad = be.apply_one(doc, "field.add", {"table": "notes", "name": "1bad", "type": "text"})
    assert bad[0] is False
    blob = be.apply_one(doc, "field.add", {"table": "notes", "name": "ok", "type": "blob"})
    assert blob[0] is False
    ghost = be.apply_one(doc, "field.add", {"table": "ghosts", "name": "ok", "type": "text"})
    assert ghost[0] is False


def test_field_drop_removes_the_column_but_not_the_core_ones():
    doc = _doc()
    assert be.apply_one(doc, "field.drop", {"table": "notes", "name": "done"})[0]
    assert doc.tables["notes"].column("done") is None
    ok, note = be.apply_one(doc, "field.drop", {"table": "users", "name": "email"})
    assert ok is False
    assert "нельзя" in note
    ok, note = be.apply_one(doc, "field.drop", {"table": "notes", "name": "ghost"})
    assert ok is False
    assert "нет" in note


def test_field_type_switches_the_sql_type_and_keeps_the_default_of_a_stamp():
    doc = _doc()
    assert be.apply_one(doc, "field.type", {"table": "notes", "name": "done", "type": "real"})[0]
    assert doc.tables["notes"].column("done").sql_type == "REAL"
    locked = be.apply_one(doc, "field.type", {"table": "users", "name": "email", "type": "text"})
    assert locked[0] is False
    assert be.apply_one(
        doc, "field.type", {"table": "notes", "name": "title", "type": "timestamp"},
    )[0]
    assert doc.tables["notes"].column("title").tail == "NOT NULL DEFAULT CURRENT_TIMESTAMP"


def test_table_add_gives_an_id_and_a_created_at():
    doc = _doc()
    ok, note = be.apply_one(
        doc, "table.add",
        {"name": "tasks", "fields": [
            {"name": "title", "type": "text"}, {"name": "count_items", "type": "integer"},
        ]},
    )
    assert ok is True
    assert "2" in note
    tasks = doc.tables["tasks"]
    assert [c.name for c in tasks.columns] == ["id", "title", "count_items", "created_at"]
    assert "tasks" in doc.added


def test_table_add_needs_at_least_one_field_and_a_free_name():
    doc = _doc()
    assert be.apply_one(doc, "table.add", {"name": "tasks", "fields": []})[0] is False
    no_fields = be.apply_one(
        doc, "table.add", {"name": "notes", "fields": [{"name": "a", "type": "text"}]},
    )
    assert no_fields[0] is False
    bad_name = be.apply_one(doc, "table.add", {"name": "Bad-Name", "fields": [{"name": "a"}]})
    assert bad_name[0] is False


def test_table_drop_refuses_core_tables_and_removes_a_new_one_from_the_chunks():
    doc = _doc()
    ok, note = be.apply_one(doc, "table.drop", {"name": "users"})
    assert ok is False
    assert "нельзя" in note
    assert be.apply_one(
        doc, "table.add", {"name": "tasks", "fields": [{"name": "title", "type": "text"}]},
    )[0]
    assert be.apply_one(doc, "table.drop", {"name": "tasks"})[0]
    text = be.render_schema(doc)
    assert "tasks" not in text


def test_route_add_defaults_to_auth_and_requires_user_id_for_owner():
    doc = _doc()
    state = be._State()
    ok, note = be.apply_one(doc, "route.add", {"table": "notes"}, state)
    assert ok is True
    assert "auth" in note
    assert state.access["notes"] == "auth"
    ok, note = be.apply_one(doc, "route.add", {"table": "notes", "access": "owner"}, state)
    assert ok is False
    assert "user_id" in note
    ok, note = be.apply_one(doc, "route.add", {"table": "notes", "access": "root"}, state)
    assert ok is False
    assert "public" in note


def test_route_add_for_owner_works_once_the_column_exists():
    doc = _doc()
    state = be._State()
    assert be.apply_one(
        doc, "field.add", {"table": "notes", "name": "user_id", "type": "integer"}, state,
    )[0]
    assert be.apply_one(doc, "route.add", {"table": "notes", "access": "owner"}, state)[0]
    assert state.access["notes"] == "owner"
    assert "notes" in state.rebuild


def test_route_drop_and_rule_set_move_only_existing_routes():
    doc = _doc()
    state = be._State()
    assert be.apply_one(doc, "rule.set", {"table": "notes", "access": "public"}, state)[0] is False
    assert be.apply_one(doc, "route.drop", {"table": "notes"}, state)[0] is False
    assert be.apply_one(doc, "route.add", {"table": "notes", "access": "public"}, state)[0]
    assert be.apply_one(doc, "rule.set", {"table": "notes", "access": "auth"}, state)[0]
    assert state.access["notes"] == "auth"
    assert be.apply_one(doc, "route.drop", {"table": "notes"}, state)[0]
    assert "notes" in state.drop_routes
    assert "notes" not in state.access


def test_an_unknown_operation_is_refused_by_name():
    doc = _doc()
    ok, note = be.apply_one(doc, "field.rename", {"table": "notes"})
    assert ok is False
    assert "field.rename" in note


# ----------------------------------------------------------------- генерация


def test_routes_source_is_a_working_fastapi_module_with_an_access_marker():
    doc = _doc()
    text = be.routes_source(doc.tables["notes"], "auth")
    assert be.ROUTES_MARKER in text
    assert 'ACCESS = "auth"' in text
    assert 'router = APIRouter(prefix="/api/notes"' in text
    assert "FIELDS = ('title', 'done')" in text
    assert "__" not in text.replace("__future__", "")
    compile(text, "app/notes_routes.py", "exec")


def test_owner_routes_take_user_id_from_the_session_not_from_the_payload():
    doc = _doc()
    assert be.apply_one(
        doc, "field.add", {"table": "notes", "name": "user_id", "type": "integer"},
    )[0]
    text = be.routes_source(doc.tables["notes"], "owner")
    assert "FIELDS = ('title', 'done')" in text
    assert 'columns = [*FIELDS, "user_id"]' in text
    assert 'WHERE user_id = ?' in text
    assert "запись не ваша" in text
    compile(text, "app/notes_routes.py", "exec")


def test_public_routes_do_not_ask_for_a_session():
    doc = _doc()
    text = be.routes_source(doc.tables["notes"], "public")
    assert "raise HTTPException(status_code=401" not in text
    assert "def _guard(request: Request)" in text


def test_tests_source_names_the_table_and_covers_the_stranger():
    doc = _doc()
    text = be.tests_source(doc.tables["notes"], "owner")
    assert be.TESTS_MARKER in text
    assert '"/api/notes"' in text
    assert "test_stranger_is_refused" in text
    assert "__TABLE__" not in text
    assert 'SAMPLE = {"title": "Тест"}' in text
    compile(text, "tests/test_notes.py", "exec")


def test_public_tests_have_no_stranger_case():
    doc = _doc()
    text = be.tests_source(doc.tables["notes"], "public")
    assert "test_stranger_is_refused" not in text
    assert "/api/auth/register" not in text


def test_wire_main_adds_the_router_once_and_unwire_removes_it():
    wired = be.wire_main(MAIN, "notes")
    assert wired.count("_l93_notes_router") == 2
    assert be.wire_main(wired, "notes") == wired
    back = be.unwire_main(wired, "notes")
    assert "_l93_notes_router" not in back
    assert back.rstrip("\n") == MAIN.rstrip("\n")


def test_wire_main_leaves_an_empty_file_alone():
    assert be.wire_main("", "notes") == ""
    assert be.unwire_main("", "notes") == ""


def test_run_product_tests_is_skipped_when_the_product_has_no_tests(tmp_path):
    root = _product(tmp_path)
    assert be.run_product_tests(root) == {"status": "skipped", "reason": "no_tests"}


# ------------------------------------------------------------- полный ход


def test_a_new_table_and_its_routes_land_in_the_product(tmp_path):
    root = _product(tmp_path)
    result = be.apply_ops(_wd(tmp_path), "prod", [
        {"op": "table.add", "name": "tasks", "fields": [{"name": "title", "type": "text"}]},
        {"op": "route.add", "table": "tasks", "access": "auth"},
    ], run_tests=False)
    assert result.ok is True, result.errors
    assert result.reverted is False
    assert sorted(result.changed) == [
        "app/db.py", "app/main.py", "app/tasks_routes.py", "tests/test_tasks.py",
    ]
    assert result.ops == [
        "table.add: таблица tasks добавлена (полей: 1)",
        "route.add: роуты tasks: /api/tasks (доступ auth)",
    ]
    assert "CREATE TABLE IF NOT EXISTS tasks" in (root / "app" / "db.py").read_text(
        encoding="utf-8",
    )
    assert "_l93_tasks_router" in (root / "app" / "main.py").read_text(encoding="utf-8")
    assert result.tests["after"]["status"] == "skipped"
    assert result.deploy == {"status": "skipped", "reason": "not_requested"}


def test_the_turn_is_kept_in_the_history_with_its_operations(tmp_path):
    _product(tmp_path)
    be.apply_ops(_wd(tmp_path), "prod", [
        {"op": "field.add", "table": "notes", "name": "slug", "type": "text"},
    ], run_tests=False)
    history = chat_edit.load_history(_wd(tmp_path) / "prod")
    assert history
    assert history[-1]["ops"] == ["field.add: поле notes.slug (text) добавлено"]


def test_a_second_turn_keeps_the_first_table(tmp_path):
    root = _product(tmp_path)
    be.apply_ops(_wd(tmp_path), "prod", [
        {"op": "table.add", "name": "tasks", "fields": [{"name": "title", "type": "text"}]},
    ], run_tests=False)
    be.apply_ops(_wd(tmp_path), "prod", [
        {"op": "table.add", "name": "events", "fields": [{"name": "name", "type": "text"}]},
    ], run_tests=False)
    text = (root / "app" / "db.py").read_text(encoding="utf-8")
    assert "tasks" in text
    assert "events" in text


def test_dropping_the_route_removes_the_generated_files_and_the_wiring(tmp_path):
    root = _product(tmp_path)
    be.apply_ops(_wd(tmp_path), "prod", [
        {"op": "table.add", "name": "tasks", "fields": [{"name": "title", "type": "text"}]},
        {"op": "route.add", "table": "tasks", "access": "auth"},
    ], run_tests=False)
    result = be.apply_ops(_wd(tmp_path), "prod", [
        {"op": "route.drop", "table": "tasks"},
    ], run_tests=False)
    assert result.ok is True, result.errors
    assert not (root / "app" / "tasks_routes.py").exists()
    assert not (root / "tests" / "test_tasks.py").exists()
    assert "_l93_tasks_router" not in (root / "app" / "main.py").read_text(encoding="utf-8")


def test_an_own_route_file_is_never_overwritten(tmp_path):
    root = _product(tmp_path)
    (root / "app" / "notes_routes.py").write_text("# мой роут, руками\n", encoding="utf-8")
    result = be.apply_ops(_wd(tmp_path), "prod", [
        {"op": "route.add", "table": "notes", "access": "auth"},
    ], run_tests=False)
    assert result.ok is False
    assert any("написан не конструктором" in err for err in result.errors)
    assert (root / "app" / "notes_routes.py").read_text(encoding="utf-8") == "# мой роут, руками\n"


def test_a_missing_project_and_a_missing_schema_are_reported(tmp_path):
    result = be.apply_ops(_wd(tmp_path), "ghost", [{"op": "field.add"}], run_tests=False)
    assert result.ok is False
    assert "не найден" in result.errors[0]
    root = tmp_path / "projects" / "empty"
    root.mkdir(parents=True)
    result = be.apply_ops(_wd(tmp_path), "empty", [{"op": "field.add"}], run_tests=False)
    assert result.ok is False
    assert "SCHEMA" in result.errors[0]


def test_an_empty_turn_says_so_and_writes_nothing(tmp_path):
    root = _product(tmp_path)
    before = (root / "app" / "db.py").read_text(encoding="utf-8")
    result = be.apply_ops(_wd(tmp_path), "prod", [], run_tests=False)
    assert result.ok is False
    assert "нет операций" in result.errors[0]
    assert result.changed == []
    assert (root / "app" / "db.py").read_text(encoding="utf-8") == before


def test_routes_without_a_main_file_are_refused_honestly(tmp_path):
    root = _product(tmp_path)
    (root / "app" / "main.py").unlink()
    result = be.apply_ops(_wd(tmp_path), "prod", [
        {"op": "route.add", "table": "notes", "access": "auth"},
    ], run_tests=False)
    assert result.ok is False
    assert any("app/main.py" in err for err in result.errors)


def test_the_batch_is_capped_and_the_bad_operation_does_not_sink_the_good_ones(tmp_path):
    _product(tmp_path)
    ops = [{"op": "field.add", "table": "notes", "name": f"field_{i}", "type": "text"}
           for i in range(be.MAX_OPS + 3)]
    result = be.apply_ops(_wd(tmp_path), "prod", ops, run_tests=False)
    assert len(result.ops) == be.MAX_OPS
    assert result.ok is True, result.errors


def test_a_regressed_product_test_rolls_the_whole_turn_back(tmp_path, monkeypatch):
    root = _product(tmp_path)
    before = (root / "app" / "db.py").read_text(encoding="utf-8")
    calls: list[str] = []

    def fake(_workdir, *, timeout=120):
        calls.append("run")
        if len(calls) == 1:
            return {"status": "passed", "returncode": 0, "tail": "3 passed"}
        return {"status": "failed", "returncode": 1, "tail": "FAILED tests/test_tasks.py"}

    monkeypatch.setattr(be, "run_product_tests", fake)
    result = be.apply_ops(_wd(tmp_path), "prod", [
        {"op": "table.add", "name": "tasks", "fields": [{"name": "title", "type": "text"}]},
    ])
    assert result.ok is False
    assert result.reverted is True
    assert result.changed == []
    assert result.changes == []
    assert "отменён" in " ".join(result.errors)
    assert (root / "app" / "db.py").read_text(encoding="utf-8") == before
    assert not (root / "app" / "tasks_routes.py").exists()
    assert result.tests["before"]["status"] == "passed"
    assert result.tests["after"]["status"] == "failed"


def test_the_turn_passes_on_a_real_scaffolded_product_and_its_tests_stay_green(tmp_path):
    root = _wd(tmp_path) / "live"
    root.mkdir(parents=True)
    (root / "index.html").write_text(
        "<!DOCTYPE html>\n<html><body><h1 id='t'>x</h1></body></html>\n", encoding="utf-8",
    )
    app_scaffold.ensure(root, _idea())
    result = be.apply_ops(_wd(tmp_path), "live", [
        {"op": "table.add", "name": "bookings", "fields": [{"name": "title", "type": "text"}]},
        {"op": "field.add", "table": "bookings", "name": "user_id", "type": "integer",
         "link": "users"},
        {"op": "route.add", "table": "bookings", "access": "owner"},
    ])
    assert result.ok is True, result.errors
    assert result.reverted is False
    assert result.tests["before"]["status"] == "passed"
    assert result.tests["after"]["status"] == "passed"


# ------------------------------------------------------------------ снимок панели


def test_outline_payload_reports_tables_access_and_wiring(tmp_path):
    _product(tmp_path)
    be.apply_ops(_wd(tmp_path), "prod", [
        {"op": "route.add", "table": "notes", "access": "auth"},
    ], run_tests=False)
    payload = be.outline_payload(_wd(tmp_path), "prod")
    assert payload["ready"] is True
    assert payload["db_file"] == "app/db.py"
    tables = {item["name"]: item for item in payload["tables"]}
    assert tables["notes"]["access"] == "auth"
    assert tables["notes"]["routable"] is True
    assert tables["users"]["protected"] is True
    assert "GET /api/notes" in payload["routes"]
    assert payload["ok"] is True
    assert payload["reason"] == ""


def test_outline_payload_reports_a_missing_project_and_a_missing_schema(tmp_path):
    payload = be.outline_payload(_wd(tmp_path), "ghost")
    assert payload["ready"] is False
    assert "не найден" in payload["reason"]
    root = tmp_path / "projects" / "empty"
    root.mkdir(parents=True)
    payload = be.outline_payload(_wd(tmp_path), "empty")
    assert payload["ready"] is False
    assert "app/db.py" in payload["reason"]


# ------------------------------------------------------------------- страница


def test_page_is_a_working_panel_with_the_drag_handlers():
    html = be.page(Path("."), "prod-1")
    assert "Data & rules" in html
    assert 'var PROJECT = "prod-1"' in html
    assert 'data-kind="text"' in html
    assert 'id="bin"' in html
    assert '"/api/backend/"' in html
    assert '"/api/backend/apply"' in html
    assert "field.add" in html
    assert "field.drop" in html
    assert "table.add" in html


def test_page_cleans_the_project_id_it_prints():
    html = be.page(Path("."), 'x"><script>alert(1)</script>')
    assert "<script>alert(1)</script>" not in html


# -------------------------------------------------------------------- веб-слой


@pytest.fixture()
def client(tmp_path, monkeypatch):
    """Изолированный TestClient: свой workdir и никаких внешних сервисов."""
    monkeypatch.setenv("FACTORY_ENV", "test")
    monkeypatch.setenv("FACTORY_LLM_BACKEND", "mock")
    monkeypatch.setenv("FACTORY_CHECKPOINT_DB_PATH", str(tmp_path / "ckpt.sqlite3"))
    monkeypatch.setenv("FACTORY_WORKDIR_ROOT", str(tmp_path / "projects"))
    monkeypatch.setenv("FACTORY_GATES_DIR", str(tmp_path / "gates"))
    monkeypatch.chdir(tmp_path)

    from factory.config import clear_settings_cache

    clear_settings_cache()
    from fastapi.testclient import TestClient

    from factory.web.app import app

    with TestClient(app) as tc:
        yield tc
    clear_settings_cache()


def test_backend_outline_endpoint_returns_the_tables(client, tmp_path):
    _product(tmp_path)
    r = client.get("/api/backend/prod")
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["ready"] is True
    assert {item["name"] for item in body["tables"]} == {"notes", "users"}


def test_backend_apply_endpoint_writes_the_route_and_answers_with_the_turn(client, tmp_path):
    _product(tmp_path)
    r = client.post("/api/backend/apply", json={
        "project_id": "prod",
        "ops": [
            {"op": "table.add", "name": "tasks", "fields": [{"name": "title", "type": "text"}]},
            {"op": "route.add", "table": "tasks", "access": "auth"},
        ],
        "deploy": False,
    })
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["ok"] is True
    assert "app/tasks_routes.py" in body["changed"]
    assert body["deploy"]["status"] == "skipped"

    outline = client.get("/api/backend/prod").json()
    assert "GET /api/tasks" in outline["routes"]


def test_backend_apply_endpoint_reports_a_missing_project(client):
    r = client.post("/api/backend/apply", json={
        "project_id": "ghost", "ops": [{"op": "field.add"}],
    })
    assert r.status_code == 200
    body = r.json()
    assert body["ok"] is False
    assert "не найден" in body["errors"][0]


def test_backend_apply_endpoint_caps_the_batch(client, tmp_path):
    _product(tmp_path)
    ops = [{"op": "field.add", "table": "notes", "name": f"f{i}", "type": "text"}
           for i in range(be.MAX_OPS + 5)]
    r = client.post("/api/backend/apply", json={"project_id": "prod", "ops": ops})
    assert r.status_code == 422


def test_the_page_route_serves_the_panel(client, tmp_path):
    _product(tmp_path)
    r = client.get("/edit/prod/backend")
    assert r.status_code == 200
    assert "Data & rules" in r.text
    assert 'var PROJECT = "prod"' in r.text


# ---------------------------------------------------- правки .py в чат-петле


def test_a_python_file_is_editable_for_the_chat_loop():
    assert chat_edit.is_editable("app/db.py") is True
    assert chat_edit.is_editable("app/main.py") is True


def test_run_checks_reports_a_broken_python_file(tmp_path):
    root = _product(tmp_path)
    (root / "app" / "broken.py").write_text("def broken(:\n", encoding="utf-8")
    errors, _wiring = chat_edit.run_checks(root, ["app/broken.py"])
    assert any("broken.py" in err for err in errors)


def test_run_checks_reports_a_script_call_without_a_route(tmp_path):
    root = _product(tmp_path)
    (root / "app.js").write_text("fetch('/api/payments');\n", encoding="utf-8")
    _errors, wiring = chat_edit.run_checks(root, ["app.js"])
    assert "вызов без роута: GET /api/payments" in wiring


def test_run_checks_stays_quiet_when_the_call_has_a_route(tmp_path):
    root = _product(tmp_path)
    (root / "app.js").write_text("fetch('/api/orders');\n", encoding="utf-8")
    (root / "app" / "orders_api.py").write_text(
        "from fastapi import APIRouter\n"
        'router = APIRouter(prefix="/api/orders")\n\n\n'
        '@router.get("")\ndef index():\n    return {}\n',
        encoding="utf-8",
    )
    _errors, wiring = chat_edit.run_checks(root, ["app.js"])
    assert wiring == []


def test_run_checks_names_a_missing_import_in_an_edited_file(tmp_path):
    root = _product(tmp_path)
    (root / "app" / "reader.py").write_text(
        "from app.db import db_path\n", encoding="utf-8",
    )
    errors, _wiring = chat_edit.run_checks(root, ["app/reader.py"])
    assert any("db_path" in err for err in errors)
