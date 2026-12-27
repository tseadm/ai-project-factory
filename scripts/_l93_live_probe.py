"""Живой прогон «конструктор данных и правил» (L93) — ручной пробник, не тест.

Что показывает: бэкенд продукта действительно перестал быть «чёрным ящиком» —
бизнес-логику можно менять перетаскиванием, а не только текстом в чате.

Фазы:

  * **schema** — разбор настоящего `app/db.py` каркаса L83: таблицы, колонки,
    ограничения; обратная сборка совпадает с исходником **байт в байт** (пока
    ничего не меняли), а сверка «скрипт ↔ API» (`api_wiring`) находит вызов
    `fetch('/api/orders')` без роута и молчит, когда роут есть;
  * **ops** — восемь операций конструктора на разобранной схеме: `table.add`
    (id + created_at), `field.add` со связью `REFERENCES`, `field.type`,
    `field.drop`, `route.add` (правило `owner` требует `user_id`),
    `rule.set`, `route.drop`, `table.drop` (каркасные таблицы не удаляются);
  * **turn** — полный ход на настоящем продукте: `table.add` + `field.add` +
    `route.add` пишут `app/db.py`, `app/<table>_routes.py`, `tests/test_<table>.py`
    и подключение в `app/main.py`, **тесты продукта остаются зелёными**, ход
    ложится в историю L82; отдельно показан откат: если тесты продукта были
    зелёными и покраснели после правки, файлы возвращаются как были;
  * **server** — настоящий uvicorn: `GET /api/backend/<id>` отдаёт таблицы и
    связность, `POST /api/backend/apply` пишет роуты, панель
    `/edit/<id>/backend` открывается; в конце — живой продукт отвечает на
    созданный роут (`uvicorn` продукта поднимается пробником отдельно).

    python scripts/_l93_live_probe.py [каталог_прогона]

Пробник работает в отдельном каталоге: `data/real` не меняется, токенов не
нужно, сеть наружу не используется.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from typing import Any
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "src"))

from factory.config import Settings  # noqa: E402
from factory.domain.idea import Idea, RevenueEstimate  # noqa: E402
from factory.services import (  # noqa: E402
    api_wiring,
    app_scaffold,
    backend_edit,
    chat_edit,
)

PROJECT = "l93-app"


# ------------------------------------------------------------------- хелперы


def _free_port(start: int = 8290) -> int:
    """Свободный порт для живого сервера (пробник не должен падать на занятом)."""
    import socket

    for port in range(start, start + 40):
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
            if sock.connect_ex(("127.0.0.1", port)) != 0:
                return port
    return start


def _settings(root: Path, **over: Any) -> Settings:
    """Настройки фабрики в отдельном каталоге: свой workdir, гейты и журнал."""
    base: dict[str, Any] = {
        "env": "test",
        "gates_dir": str(root / "gates"),
        "workdir_root": str(root / "projects"),
        "checkpoint_db_path": str(root / "ckpt.sqlite3"),
    }
    base.update(over)
    s = Settings(**base)
    s.ensure_dirs()
    return s


def _idea() -> Idea:
    """Идея с аккаунтами и БД: такой продукт получает каркас L83."""
    return Idea(
        title="Запись клиентов BarberPro",
        description="Приложение для барбершопа: онлайн-запись, личный кабинет и вход",
        target_market="Малый бизнес",
        revenue_estimate_monthly_usd=RevenueEstimate(low=100, mid=500, high=2000),
        effort_estimate_days=10,
        competition_score=0.3,
        confidence=0.7,
        core_features=["онлайн-запись", "авторизация", "база данных"],
    )


def _product(workdir_root: Path) -> Path:
    """Настоящий продукт в `workdir_root`: каркас L83 (app/db.py, main.py, тесты)."""
    project = workdir_root / PROJECT
    project.mkdir(parents=True, exist_ok=True)
    (project / "index.html").write_text(
        "<!DOCTYPE html>\n<html lang=\"en\"><body><h1 id=\"title\">BarberPro</h1></body></html>\n",
        encoding="utf-8",
    )
    app_scaffold.ensure(project, _idea())
    return project


# --------------------------------------------------------------------- фазы


def _schema_phase(root: Path) -> dict[str, Any]:
    """Разбор схемы продукта и сверка «скрипт ↔ API»."""
    s = _settings(root / "schema")
    project = _product(s.workdir_root)
    loaded = backend_edit.load_db(project)
    text, doc = loaded if loaded else ("", backend_edit.Doc())
    body = backend_edit.parse_schema(
        backend_edit._RE_SCHEMA_VAR.search(text).group("body") if text else "",
    )
    roundtrip = backend_edit.render_schema(body) == (
        backend_edit._RE_SCHEMA_VAR.search(text).group("body") if text else ""
    )
    checks: dict[str, Any] = {
        "tables": sorted(doc.tables),
        "roundtrip_byte_for_byte": roundtrip,
        "users_columns": [c.name for c in doc.tables["users"].columns]
        if "users" in doc.tables else [],
    }
    (project / "app.js").write_text(
        "fetch('/api/orders');\nfetch('/api/auth/me');\n", encoding="utf-8",
    )
    report = api_wiring.check_api_wiring(project)
    checks["calls"] = list(report.calls)
    checks["missing"] = list(report.missing)
    checks["routes_known"] = "POST /api/auth/register" in report.routes
    ok, note = backend_edit.apply_one(
        backend_edit.parse_schema("CREATE TABLE IF NOT EXISTS x (\n"
                                  "    id INTEGER PRIMARY KEY\n);"),
        "table.add",
        {"name": "orders", "fields": [{"name": "total", "type": "real"}]},
    )
    checks["table_add_on_small_schema"] = ok and "orders" in note
    checks["ok"] = bool(
        checks["roundtrip_byte_for_byte"] is True
        and "users" in checks["tables"]
        and checks["users_columns"][:2] == ["id", "email"]
        and checks["missing"] == ["GET /api/orders"]
        and checks["routes_known"] is True
        and checks["table_add_on_small_schema"] is True
    )
    return checks


def _ops_phase(root: Path) -> dict[str, Any]:
    """Восемь операций конструктора на разобранной схеме продукта."""
    s = _settings(root / "ops")
    project = _product(s.workdir_root)
    loaded = backend_edit.load_db(project)
    _text, doc = loaded if loaded else ("", backend_edit.Doc())
    state = backend_edit._State()
    steps: list[str] = []
    for kind, op in (
        ("table.add", {"name": "orders",
                       "fields": [{"name": "total", "type": "real"},
                                  {"name": "note", "type": "text"}]}),
        ("field.add", {"table": "orders", "name": "user_id", "type": "integer",
                       "link": "users"}),
        ("field.type", {"table": "orders", "name": "note", "type": "timestamp"}),
        ("field.drop", {"table": "orders", "name": "note"}),
        ("route.add", {"table": "orders", "access": "owner"}),
        ("rule.set", {"table": "orders", "access": "auth"}),
    ):
        ok, note = backend_edit.apply_one(doc, kind, op, state)
        steps.append(f"{'ok' if ok else 'нет'}: {note}")
    orders = doc.tables.get("orders")
    sql = backend_edit.render_schema(doc)
    refused_owner, _ = backend_edit.apply_one(
        doc, "route.add", {"table": "users", "access": "owner"}, state,
    )
    refused_drop, _ = backend_edit.apply_one(doc, "table.drop", {"name": "users"}, state)
    refused_locked, _ = backend_edit.apply_one(
        doc, "field.drop", {"table": "users", "name": "email"}, state,
    )
    routes = backend_edit.routes_source(orders, "auth") if orders else ""
    tests = backend_edit.tests_source(orders, "auth") if orders else ""
    checks: dict[str, Any] = {
        "steps": steps,
        "columns": [c.name for c in orders.columns] if orders else [],
        "schema_has_orders": "CREATE TABLE IF NOT EXISTS orders" in sql,
        "schema_has_link": "REFERENCES users(id)" in sql,
        "rules_refused": [
            refused_owner is False,
            refused_drop is False,
            refused_locked is False,
        ],
        "routes_source_ok": "APIRouter(prefix=\"/api/orders\"" in routes
        and backend_edit.ROUTES_MARKER in routes,
        "tests_source_ok": "test_stranger_is_refused" in tests,
    }
    ok_drop, _ = backend_edit.apply_one(doc, "route.drop", {"table": "orders"}, state)
    checks["route_drop_marks_files"] = ok_drop and "orders" in state.drop_routes
    checks["ok"] = bool(
        checks["columns"] == ["id", "total", "created_at", "user_id"]
        and checks["schema_has_orders"] is True
        and checks["schema_has_link"] is True
        and all(checks["rules_refused"])
        and checks["routes_source_ok"] is True
        and checks["tests_source_ok"] is True
        and checks["route_drop_marks_files"] is True
    )
    return checks


def _turn_phase(root: Path) -> dict[str, Any]:
    """Полный ход на настоящем продукте: правка → тесты продукта → превью."""
    s = _settings(root / "turn")
    project = _product(s.workdir_root)
    before_tests = backend_edit.run_product_tests(project)
    result = backend_edit.apply_ops(s.workdir_root, PROJECT, [
        {"op": "table.add", "name": "orders",
         "fields": [{"name": "total", "type": "real"}]},
        {"op": "field.add", "table": "orders", "name": "user_id", "type": "integer",
         "link": "users"},
        {"op": "route.add", "table": "orders", "access": "owner"},
    ])
    history = chat_edit.load_history(project)
    outline = backend_edit.outline_payload(s.workdir_root, PROJECT)
    main_text = (project / "app" / "main.py").read_text(encoding="utf-8")
    checks: dict[str, Any] = {
        "before_tests": before_tests.get("status"),
        "apply_ok": result.ok,
        "reverted": result.reverted,
        "errors": result.errors,
        "changed": result.changed,
        "ops": result.ops,
        "after_tests": (result.tests or {}).get("after", {}).get("status"),
        "files_created": sorted(p.name for p in (project / "app").glob("*_routes.py")),
        "tests_created": sorted(p.name for p in (project / "tests").glob("test_orders*.py")),
        "wired": "_l93_orders_router" in main_text,
        "history_ops": (history[-1] if history else {}).get("ops"),
        "outline_routes": [r for r in outline["routes"] if "orders" in r],
        "outline_access": next(
            (t["access"] for t in outline["tables"] if t["name"] == "orders"), "",
        ),
        "wiring_missing": outline["missing"],
    }

    # Откат: тесты продукта были зелёными и покраснели после правки.
    db_before = (project / "app" / "db.py").read_text(encoding="utf-8")
    calls: list[int] = []

    def fake_tests(_workdir: Any, *, timeout: int = 120) -> dict[str, Any]:
        calls.append(1)
        if len(calls) == 1:
            return {"status": "passed", "returncode": 0, "tail": "5 passed"}
        return {"status": "failed", "returncode": 1, "tail": "FAILED tests/test_x.py"}

    with mock.patch.object(backend_edit, "run_product_tests", fake_tests):
        broken = backend_edit.apply_ops(s.workdir_root, PROJECT, [
            {"op": "table.add", "name": "broken_items",
             "fields": [{"name": "title", "type": "text"}]},
        ])
    checks["revert_turn"] = {
        "ok": broken.ok,
        "reverted": broken.reverted,
        "changed": broken.changed,
        "errors": broken.errors[:2],
    }
    checks["rollback_restores_db"] = (
        (project / "app" / "db.py").read_text(encoding="utf-8") == db_before
    )
    checks["rollback_removes_routes"] = not (
        project / "app" / "broken_items_routes.py"
    ).exists()
    checks["ok"] = bool(
        checks["apply_ok"] is True
        and checks["before_tests"] in ("passed", "skipped")
        and checks["reverted"] is False
        and checks["after_tests"] in ("passed", "skipped")
        and "orders_routes.py" in checks["files_created"]
        and checks["tests_created"] == ["test_orders.py"]
        and checks["wired"] is True
        and checks["history_ops"]
        and "GET /api/orders" in checks["outline_routes"]
        and checks["outline_access"] == "owner"
        and checks["wiring_missing"] == []
        and checks["revert_turn"]["reverted"] is True
        and checks["revert_turn"]["ok"] is False
        and checks["rollback_restores_db"] is True
        and checks["rollback_removes_routes"] is True
    )
    return checks


def _server_phase(root: Path) -> dict[str, Any]:
    """Настоящий uvicorn: панель, снимок схемы и применение пачки операций."""
    import httpx

    srv = root / "srv"
    s = _settings(srv)
    project = _product(s.workdir_root)

    env = dict(os.environ)
    env.update({
        "PYTHONPATH": str(ROOT / "src"),
        "FACTORY_ENV": "test",
        "FACTORY_LLM_BACKEND": "mock",
        "FACTORY_AUTO_APPROVE_GATES": "false",
        "FACTORY_WORKDIR_ROOT": str(srv / "projects"),
        "FACTORY_GATES_DIR": str(srv / "gates"),
        "FACTORY_CHECKPOINT_DB_PATH": str(srv / "ckpt.sqlite3"),
    })
    port = _free_port()
    proc = subprocess.Popen(
        [
            sys.executable, "-m", "uvicorn", "factory.web.app:app",
            "--host", "127.0.0.1", "--port", str(port), "--log-level", "warning",
        ],
        cwd=str(ROOT), env=env,
        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
    )
    checks: dict[str, Any] = {"port": port}
    try:
        client = httpx.Client(base_url=f"http://127.0.0.1:{port}", timeout=180.0)
        deadline = time.time() + 60
        healthy = False
        while time.time() < deadline:
            if proc.poll() is not None:
                raise RuntimeError("сервер упал при старте")
            try:
                healthy = client.get("/api/health").status_code == 200
            except Exception:  # noqa: BLE001 — сервер ещё поднимается
                healthy = False
            if healthy:
                break
            time.sleep(0.3)
        checks["health"] = healthy

        outline = client.get(f"/api/backend/{PROJECT}").json()
        checks["outline_ready"] = outline.get("ready")
        checks["outline_tables"] = sorted(t["name"] for t in outline.get("tables", []))
        checks["outline_routes_before"] = [
            r for r in outline.get("routes", []) if "orders" in r
        ]

        applied = client.post("/api/backend/apply", json={
            "project_id": PROJECT,
            "ops": [
                {"op": "table.add", "name": "orders",
                 "fields": [{"name": "total", "type": "real"}]},
                {"op": "route.add", "table": "orders", "access": "auth"},
            ],
            "deploy": False,
        })
        body = applied.json()
        checks["apply_status"] = applied.status_code
        checks["apply_ok"] = body.get("ok")
        checks["apply_changed"] = body.get("changed")
        checks["apply_tests_after"] = (body.get("tests") or {}).get("after", {}).get("status")

        after = client.get(f"/api/backend/{PROJECT}").json()
        checks["outline_routes_after"] = [
            r for r in after.get("routes", []) if "orders" in r
        ]
        checks["outline_ok"] = after.get("ok")

        panel = client.get(f"/edit/{PROJECT}/backend")
        checks["panel_status"] = panel.status_code
        checks["panel_has_project"] = f'var PROJECT = "{PROJECT}"' in panel.text
        checks["panel_has_apply"] = '"/api/backend/apply"' in panel.text

        page = client.get(f"/edit/{PROJECT}")
        checks["visual_page_status"] = page.status_code

        checks["product_route_works"] = _product_answers(project)
        checks["ok"] = bool(
            checks["health"] is True
            and checks["outline_ready"] is True
            and checks["outline_tables"] == ["sessions", "users"]
            and checks["outline_routes_before"] == []
            and checks["apply_status"] == 200
            and checks["apply_ok"] is True
            and checks["apply_tests_after"] in ("passed", "skipped")
            and "GET /api/orders" in checks["outline_routes_after"]
            and "POST /api/orders" in checks["outline_routes_after"]
            and checks["outline_ok"] is True
            and checks["panel_status"] == 200
            and checks["panel_has_project"] is True
            and checks["panel_has_apply"] is True
            and checks["visual_page_status"] == 200
            and checks["product_route_works"] is True
        )
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=10)
        except subprocess.TimeoutExpired:
            proc.kill()
    return checks


def _product_answers(project: Path) -> bool:
    """Продукт отвечает на созданный конструктором роут: свой uvicorn и curl-запрос."""
    port = _free_port(8330)
    env = dict(os.environ)
    env.update({
        "PYTHONPATH": str(project),
        "DATABASE_URL": f"sqlite:///{project / 'data' / 'probe.db'}",
    })
    (project / "data").mkdir(parents=True, exist_ok=True)
    proc = subprocess.Popen(
        [
            sys.executable, "-m", "uvicorn", "app.main:app",
            "--host", "127.0.0.1", "--port", str(port), "--log-level", "warning",
        ],
        cwd=str(project), env=env,
        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
    )
    try:
        import httpx

        client = httpx.Client(base_url=f"http://127.0.0.1:{port}", timeout=30.0)
        deadline = time.time() + 45
        while time.time() < deadline:
            if proc.poll() is not None:
                return False
            try:
                if client.get("/health").status_code == 200:
                    break
            except Exception:  # noqa: BLE001 — продукт ещё поднимается
                pass
            time.sleep(0.3)
        else:
            return False
        entered = client.post(
            "/api/auth/register",
            json={"email": "probe@example.com", "password": "secret123"},
        )
        if entered.status_code != 201:
            return False
        listed = client.get("/api/orders")
        if listed.status_code != 200:
            return False
        created = client.post("/api/orders", json={"total": 42.5})
        if created.status_code != 201:
            return False
        return bool(client.get("/api/orders").json().get("items"))
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=10)
        except subprocess.TimeoutExpired:
            proc.kill()


# ---------------------------------------------------------------------- сборка


def _line(report: dict[str, Any]) -> str:
    """Короткая строка отчёта: схема, операции и живой сервер."""
    schema = report["phases"].get("schema", {})
    turn = report["phases"].get("turn", {})
    server = report["phases"].get("server", {})
    return (
        f"таблицы: {', '.join(schema.get('tables', []) or ['?'])}; "
        f"вызов без роута: {', '.join(schema.get('missing', []) or ['—'])}; "
        f"ход: {', '.join(turn.get('changed', []) or ['—'])}; "
        f"роуты: {', '.join(server.get('outline_routes_after', []) or ['—'])}"
    )


def main() -> int:
    workdir = Path(sys.argv[1]) if len(sys.argv) > 1 else Path(
        tempfile.mkdtemp(prefix="l93-"),
    )
    workdir.mkdir(parents=True, exist_ok=True)
    report: dict[str, Any] = {"workdir": str(workdir), "phases": {}}
    order = [
        ("schema", _schema_phase),
        ("ops", _ops_phase),
        ("turn", _turn_phase),
        ("server", _server_phase),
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
