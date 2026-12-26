"""Живой прогон визуального редактора (L92) — ручной пробник, не тест.

Что показывает: продукт правится **мышью**, а не только словами в чате —
перетащить блок, переписать текст, покрасить, клонировать, удалить, вставить —
и получить тот же путь «дифф → превью → история → откат», что у чат-правок L82.
Модель при этом не вызывается: ни токенов, ни задержки.

Фазы:

  * **parser** — своё дерево разметки помнит исходные куски: настоящая страница
    продукта после `parse_html` → `render` совпадает байт в байт; скрипт с
    `if (a < b)` не ломает разбор; `outline` выдаёт блоки с однозначными
    селекторами (`#add`, `section.card:nth(1)`), а `find_element` их находит;
  * **ops** — шесть операций на живой странице: `move` переставляет секции,
    `text` пишет «Order now», `style` кладёт `background-color: #4f46e5`,
    `duplicate` даёт `#add-copy`, `insert` добавляет абзац, `delete` убирает
    копию; рядом — отказы: `<script>`, `onclick=`, `javascript:`-ссылка,
    `url(...)` в CSS и свойство не из белого списка;
  * **turn** — ход редактора на диске: `apply_ops` пишет файл с «до-снимком»,
    возвращает дифф и адрес превью, кладёт ход в историю `state/chat.json`,
    связность JS↔HTML ловит удалённую кнопку, а `revert_last` возвращает
    страницу как было; повторный тот же ход ничего не меняет (честный `no_changes`);
  * **server** — настоящий uvicorn: `/api/visual/<id>` отдаёт блоки,
    `POST /api/visual/apply` переписывает продукт, `/preview/<id>/` сразу
    показывает новый порядок секций, `/edit/<id>` отдаёт панель с iframe,
    `/api/chat/<id>` показывает ход в истории, `POST /api/chat/<id>/revert`
    возвращает исходную страницу, а в SPA есть карточка «Open visual editor».

    python scripts/_l92_live_probe.py [каталог_прогона]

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

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "src"))

from factory.config import Settings  # noqa: E402
from factory.services import chat_edit as ce  # noqa: E402
from factory.services import visual_edit as ve  # noqa: E402

PROJECT = "veprod"

PAGE = """<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8">
<title>Parts shop</title>
</head>
<body>
<main id="root">
  <section class="card" id="first">
    <h2>One</h2>
    <p>text one</p>
  </section>
  <section class="card" id="second">
    <h2>Two</h2>
    <p>text two</p>
  </section>
  <button id="add" class="primary">Add</button>
</main>
<script src="app.js"></script>
</body>
</html>
"""

APP = 'document.getElementById("add").addEventListener("click", function () {});\n'


# ------------------------------------------------------------------- хелперы


def _free_port(start: int = 8280) -> int:
    """Свободный порт для живого сервера (пробник не должен падать на занятом)."""
    import socket

    for port in range(start, start + 40):
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
            if sock.connect_ex(("127.0.0.1", port)) != 0:
                return port
    return start


def _settings(root: Path, **over: Any) -> Settings:
    """Настройки фабрики в отдельном каталоге: без токенов провайдеров."""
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


def _product(root: Path, project_id: str = PROJECT) -> Path:
    """Продукт на диске: страница с двумя секциями и кнопкой, к которой цепляется JS."""
    work = root / "projects" / project_id
    work.mkdir(parents=True, exist_ok=True)
    (work / "index.html").write_text(PAGE, encoding="utf-8")
    (work / "app.js").write_text(APP, encoding="utf-8")
    return work


# --------------------------------------------------------------------- фазы


def _parser_phase(root: Path) -> dict[str, Any]:
    """Разбор: страница возвращается байт в байт, блоки и селекторы однозначны."""
    doc = ve.parse_html(PAGE)
    blocks = ve.outline(doc)
    selectors = [b.selector for b in blocks]
    script = '<div><script>if (a < b && c > d) { x = "<p>"; }</script></div>'
    script_doc = ve.parse_html(script)
    checks: dict[str, Any] = {
        "roundtrip": ve.render(doc) == PAGE,
        "blocks": len(blocks),
        "has_root": "#root" in selectors,
        "has_add": "#add" in selectors,
        "order": selectors.index("#first") < selectors.index("#second"),
        "numbered": "h2:nth(0)" in selectors and "p:nth(1)" in selectors,
        "by_id": ve.find_element(doc, "#second")[0].attrs.get("id") == "second",
        "by_selector": ve.find_element(doc, "section.card:nth(1)")[0].attrs.get("id")
        == "second",
        "script_roundtrip": ve.render(script_doc) == script,
        "script_is_text": len(ve.find_element(script_doc, "script")[0].children) == 1,
        "role": next(b.role for b in blocks if b.id == "add") == "button",
    }
    checks["ok"] = bool(
        checks["roundtrip"]
        and checks["has_root"]
        and checks["has_add"]
        and checks["order"]
        and checks["numbered"]
        and checks["by_id"]
        and checks["by_selector"]
        and checks["script_roundtrip"]
        and checks["script_is_text"]
        and checks["role"] is True
    )
    return checks


def _ops_phase(root: Path) -> dict[str, Any]:
    """Шесть операций на живой странице и пять отказов на опасную разметку."""
    doc = ve.parse_html(PAGE)
    notes: list[str] = []
    results: dict[str, bool] = {}
    for kind, op in (
        ("move", {"target": "#first", "after": "#second"}),
        ("text", {"target": "#add", "value": "Order now"}),
        ("style", {"target": "#add", "set": {"background-color": "#4f46e5"}}),
        ("duplicate", {"target": "#add"}),
        ("insert", {"after": "#add", "html": '<p id="hint">Hi</p>'}),
        ("delete", {"target": "#add-copy"}),
    ):
        ok, note = ve.apply_one(doc, kind, op)
        results[kind] = ok
        notes.append(f"{kind}: {note}")
    text = ve.render(doc)
    refusals: dict[str, str] = {}
    for name, op in (
        ("script", {"after": "#add", "html": "<script>alert(1)</script>"}),
        ("on-handler", {"after": "#add", "html": '<button onclick="steal()">x</button>'}),
        ("js-link", {"after": "#add", "html": '<a href="javascript:alert(1)">x</a>'}),
        ("unclosed", {"after": "#add", "html": "<div><p>open"}),
    ):
        refusals[name] = ve.apply_one(ve.parse_html(PAGE), "insert", op)[1]
    bad_css = ve.apply_one(
        ve.parse_html(PAGE), "style",
        {"target": "#add", "set": {"color": "red; background-image: url(//evil/x.png)"}},
    )
    bad_prop = ve.apply_one(
        ve.parse_html(PAGE), "style", {"target": "#add", "set": {"content": "x"}},
    )
    checks: dict[str, Any] = {
        "ops": results,
        "notes": notes,
        "moved": text.index('id="second"') < text.index('id="first"'),
        "text_written": "Order now" in text,
        "styled": 'style="background-color: #4f46e5"' in text,
        "inserted": text.index('id="add"') < text.index('id="hint"'),
        "copy_removed": "#add-copy" not in text,
        "refusals": refusals,
        "bad_css": bad_css[1],
        "bad_prop": bad_prop[1],
    }
    checks["ok"] = bool(
        all(results.values())
        and checks["moved"]
        and checks["text_written"]
        and checks["styled"]
        and checks["inserted"]
        and checks["copy_removed"]
        and bad_css[0] is False
        and "недопустимо" in bad_css[1]
        and bad_prop[0] is False
        and "белого списка" in bad_prop[1]
        and all(refusals.values())
    )
    return checks


def _turn_phase(root: Path) -> dict[str, Any]:
    """Ход редактора на диске: дифф, «до-снимок», история, связность и откат."""
    work = _product(root / "turn")
    settings = _settings(root / "turn")
    moved = ve.apply_ops(
        settings.workdir_root, PROJECT,
        [{"op": "move", "target": "#first", "after": "#second"},
         {"op": "text", "target": "#add", "value": "Order now"}],
        settings=settings,
    )
    after_move = (work / "index.html").read_text(encoding="utf-8")
    turns = ce.load_history(work)
    checks: dict[str, Any] = {
        "move_ok": moved.ok,
        "changed": moved.changed,
        "preview_url": moved.preview_url,
        "deploy": moved.deploy.get("status"),
        "ops": len(moved.ops),
        "diff": (moved.changes[0].diff if moved.changes else "").splitlines()[:3],
        "backup": bool(moved.backup),
        "history_turns": len(turns),
        "history_file": (turns[0]["file"] if turns else ""),
        "reordered": after_move.index('id="second"') < after_move.index('id="first"'),
        "titled": "Order now" in after_move,
    }
    undone = ce.revert_last(work)
    checks["restored"] = undone.get("restored")
    checks["back_to_original"] = (work / "index.html").read_text(encoding="utf-8") == PAGE

    # Тот же ход второй раз: файл не меняется, деплой честно «нечего делать».
    op = {"op": "style", "target": "#add", "set": {"color": "#111111"}}
    one = ve.apply_ops(settings.workdir_root, PROJECT, [op], settings=settings)
    two = ve.apply_ops(
        settings.workdir_root, PROJECT, [op], deploy=True, settings=settings,
    )
    checks["first_changed"] = one.changed
    checks["second_changed"] = two.changed
    checks["second_deploy"] = two.deploy

    # Связность: удалили кнопку, к которой цепляется JS — сверка это называет.
    removed = ve.apply_ops(
        settings.workdir_root, PROJECT, [{"op": "delete", "target": "#add"}],
        settings=settings,
    )
    checks["wiring"] = removed.wiring[:3]
    checks["wiring_caught"] = any("add" in line for line in removed.wiring)
    checks["ok"] = bool(
        checks["move_ok"] is True
        and checks["changed"] == ["index.html"]
        and checks["preview_url"] == f"/preview/{PROJECT}/"
        and checks["deploy"] == "skipped"
        and checks["ops"] == 2
        and checks["backup"] is True
        and checks["history_turns"] == 1
        and checks["history_file"] == "index.html"
        and checks["reordered"] is True
        and checks["titled"] is True
        and checks["restored"] == ["index.html"]
        and checks["back_to_original"] is True
        and checks["wiring_caught"] is True
        and checks["first_changed"] == ["index.html"]
        and checks["second_changed"] == []
        and checks["second_deploy"] == {"status": "skipped", "reason": "no_changes"}
    )
    return checks


def _server_phase(root: Path) -> dict[str, Any]:
    """Настоящий uvicorn: блоки, применение операций, превью, редактор и откат."""
    import httpx

    srv = root / "srv"
    _settings(srv)
    work = _product(srv)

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
        client = httpx.Client(base_url=f"http://127.0.0.1:{port}", timeout=60.0)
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

        outline = client.get(f"/api/visual/{PROJECT}").json()
        checks["ready"] = outline.get("ready")
        checks["blocks"] = len(outline.get("blocks") or [])
        checks["has_add"] = "#add" in [b["selector"] for b in outline.get("blocks") or []]
        checks["preview_url"] = outline.get("preview_url")

        applied = client.post("/api/visual/apply", json={
            "project_id": PROJECT,
            "ops": [
                {"op": "move", "target": "#first", "after": "#second"},
                {"op": "text", "target": "#add", "value": "Order now"},
                {"op": "style", "target": "#add", "set": {"background-color": "#4f46e5"}},
            ],
        })
        body = applied.json()
        checks["apply_ok"] = body.get("ok")
        checks["apply_changed"] = body.get("changed")
        checks["apply_ops"] = len(body.get("ops") or [])
        checks["apply_preview"] = body.get("preview_url")

        preview = client.get(f"/preview/{PROJECT}/index.html").text
        checks["preview_reordered"] = preview.index('id="second"') < preview.index('id="first"')
        checks["preview_text"] = "Order now" in preview
        checks["preview_style"] = 'style="background-color: #4f46e5"' in preview

        editor = client.get(f"/edit/{PROJECT}")
        checks["editor_status"] = editor.status_code
        page = editor.text
        checks["editor_panel"] = 'id="ve-list"' in page
        checks["editor_frame"] = f'src="/preview/{PROJECT}/"' in page
        checks["editor_api"] = "/api/visual/apply" in page

        spa = client.get("/").text
        checks["spa_card"] = 'data-action="ve-open"' in spa

        history = client.get(f"/api/chat/{PROJECT}").json()
        turns = history.get("turns") or history.get("history") or []
        checks["history_turns"] = len(turns)
        checks["history_has_ops"] = bool(turns and turns[0].get("ops"))

        unsafe = client.post("/api/visual/apply", json={
            "project_id": PROJECT,
            "ops": [{"op": "insert", "after": "#add", "html": "<script>alert(1)</script>"}],
        }).json()
        checks["unsafe_ok"] = unsafe.get("ok")
        checks["unsafe_error"] = (unsafe.get("errors") or [""])[0]
        checks["unsafe_left_alone"] = (
            client.get(f"/preview/{PROJECT}/index.html").text == preview
        )

        reverted = client.post(f"/api/chat/{PROJECT}/revert").json()
        checks["revert_restored"] = reverted.get("restored")
        checks["page_back"] = (work / "index.html").read_text(encoding="utf-8") == PAGE

        checks["ok"] = bool(
            checks["health"] is True
            and checks["ready"] is True
            and checks["has_add"] is True
            and checks["preview_url"] == f"/preview/{PROJECT}/"
            and checks["apply_ok"] is True
            and checks["apply_changed"] == ["index.html"]
            and checks["apply_ops"] == 3
            and checks["preview_reordered"] is True
            and checks["preview_text"] is True
            and checks["preview_style"] is True
            and checks["editor_status"] == 200
            and checks["editor_panel"] is True
            and checks["editor_frame"] is True
            and checks["editor_api"] is True
            and checks["spa_card"] is True
            and checks["history_turns"] == 1
            and checks["history_has_ops"] is True
            and checks["unsafe_ok"] is False
            and "вне разрешённых" in checks["unsafe_error"]
            and checks["unsafe_left_alone"] is True
            and checks["revert_restored"] == ["index.html"]
            and checks["page_back"] is True
        )
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=10)
        except subprocess.TimeoutExpired:
            proc.kill()
    return checks


# ---------------------------------------------------------------------- сборка


def _line(report: dict[str, Any]) -> str:
    """Короткая строка отчёта: блоки, операции и порядок секций в превью."""
    parser = report["phases"].get("parser", {})
    ops = report["phases"].get("ops", {})
    server = report["phases"].get("server", {})
    return (
        f"блоков: {parser.get('blocks', '?')}, операций: "
        f"{sum(1 for v in (ops.get('ops') or {}).values() if v)}/6, "
        f"превью переставило секции: {server.get('preview_reordered', '?')}, "
        f"страница редактора: {server.get('editor_status', '?')}"
    )


def main() -> int:
    workdir = Path(sys.argv[1]) if len(sys.argv) > 1 else Path(
        tempfile.mkdtemp(prefix="l92-"),
    )
    workdir.mkdir(parents=True, exist_ok=True)
    report: dict[str, Any] = {"workdir": str(workdir), "phases": {}}
    order = [
        ("parser", _parser_phase),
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
