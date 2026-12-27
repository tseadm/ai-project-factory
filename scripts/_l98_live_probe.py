"""Живой прогон «одного клика» (L98) — ручной пробник, не тест.

Что показывает: человек без инженерии получает всё с одного нажатия — суть и
выгоды словами, страницу-черновик, сборку и все ссылки; и рядом честный ответ,
что уже готово, что осталось и что в фабрике включено, а что требует токена.

Фазы:

  * **plan** — обещание до нажатия: пять шагов, пять выгод и набросок за
    миллисекунды, детерминированно и без сети;
  * **panel** — путь `idea → draft → product`: галочки закрываются по фактам на
    диске, процент растёт, ссылка появляется только с адресом фабрики, а
    выдуманного «всё готово» без продукта не бывает;
  * **page** — страница для человека: маркер фабрики, `noindex`,
    самообновление, ни одного скрипта, идентификатор проекта экранируется;
  * **http** — один вход через роуты: `POST /api/oneclick` отдаёт набросок,
    панель и все ссылки, `/done/<id>` открывается человеку;
  * **cli** — `factory oneclick --json` печатает то же самое из консоли.

    python scripts/_l98_live_probe.py [каталог_прогона]

Пробник работает в отдельном каталоге, сеть не нужна вовсе.
"""

from __future__ import annotations

import html
import json
import os
import sys
import tempfile
import time
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "src"))

from factory.services import first_paint as fp  # noqa: E402
from factory.services import one_click as oc  # noqa: E402

PROJECT = "l98-oneclick"
IDEA = "Приложение для записи в барбершоп с напоминаниями в WhatsApp"
BASE = "https://factory.example"


# ------------------------------------------------------------------- хелперы


def _product(workdir: Path, pid: str = PROJECT) -> Path:
    """Собранный продукт: вход превью, правимый файл и `pitch.json`."""
    base = workdir / pid
    base.mkdir(parents=True, exist_ok=True)
    (base / "index.html").write_text("<h1>Запись</h1>", encoding="utf-8")
    (base / "app.js").write_text("console.log(1);\n", encoding="utf-8")
    (base / "pitch.json").write_text(
        json.dumps({"product_name": "Запись", "one_liner": IDEA}, ensure_ascii=False),
        encoding="utf-8",
    )
    return base


# --------------------------------------------------------------------- фазы


def _plan_phase(_workdir: Path) -> dict[str, Any]:
    """Обещание до нажатия: пять шагов, пять выгод, набросок за миллисекунды."""
    started = time.monotonic()
    plan = oc.plan(IDEA)
    took_ms = (time.monotonic() - started) * 1000
    again = oc.plan(IDEA)
    empty = oc.plan("   ")
    sketch = plan["sketch"]
    checks: dict[str, Any] = {
        "steps": plan["steps"],
        "five_steps": plan["steps"] == ["sketch", "draft", "product", "link", "ide"],
        "promise": len(plan["promise"]),
        "essence": str(sketch.get("essence") or "")[:80],
        "benefits": len(sketch.get("benefits") or []),
        "ms": round(took_ms, 2),
        "fast": took_ms < 500,
        "deterministic": (
            sketch.get("essence") == again["sketch"].get("essence")
            and plan["title"] == again["title"]
        ),
        "empty_idea_ok": empty["sketch"] == {} and empty["idea"] == "",
    }
    ok = bool(
        checks["five_steps"]
        and checks["benefits"] >= 1
        and checks["fast"]
        and checks["deterministic"]
        and checks["empty_idea_ok"]
    )
    return {"ok": ok, "checks": checks}


def _panel_phase(workdir: Path) -> dict[str, Any]:
    """Путь человека: идея → черновик → продукт, и галочки по фактам."""
    pid = "l98-panel"
    with_idea = oc.checklist(workdir, pid, idea=IDEA, base_url=BASE)
    fp.write_draft(workdir, pid, IDEA)
    with_draft = oc.checklist(workdir, pid, base_url=BASE)
    _product(workdir, pid)
    fp.retire_draft(workdir, pid)
    with_product = oc.checklist(workdir, pid, base_url=BASE)
    no_base = oc.checklist(workdir, pid)
    bad = oc.checklist(workdir, "../etc")
    checks: dict[str, Any] = {
        "steps": len(with_idea["steps"]),
        "idea_percent": with_idea["percent"],
        "draft_percent": with_draft["percent"],
        "product_percent": with_product["percent"],
        "percent_grows": (
            with_idea["percent"] < with_draft["percent"] < with_product["percent"]
        ),
        "draft_closed": "draft" in with_draft["done"],
        "product_closed": "product" in with_product["done"],
        "ide_closed": "ide" in with_product["done"],
        "ready_with_base": with_product["ready"],
        "link_needs_base": "link" in no_base["todo"] and not no_base["ready"],
        "summary_ready": "Всё готово" in with_product["summary"],
        "summary_draft": "Сборка идёт" in with_draft["summary"],
        "links": with_product["links"]["public"],
        "bad_id_refused": bool(bad["error"]) and bad["steps"] == [],
        "line": oc.as_line(with_product),
        "included": {i["key"]: i["on"] for i in oc.included(None)},
    }
    checks["publish_honest"] = checks["included"].get("publish") is False
    ok = bool(
        checks["steps"] == 5
        and checks["percent_grows"]
        and checks["draft_closed"]
        and checks["product_closed"]
        and checks["ide_closed"]
        and checks["ready_with_base"]
        and checks["link_needs_base"]
        and checks["summary_ready"]
        and checks["summary_draft"]
        and checks["bad_id_refused"]
        and checks["publish_honest"]
    )
    return {"ok": ok, "checks": checks}


def _page_phase(workdir: Path) -> dict[str, Any]:
    """Страница для человека: маркер, самообновление, ни одного скрипта."""
    pid = "l98-page"
    fp.write_draft(workdir, pid, IDEA)
    page = oc.page(workdir, pid, base_url=BASE)
    quiet = oc.page(workdir, pid, idea=IDEA, refresh=False)
    raw = "<script>alert(1)</script> и барбершоп"
    escaped = oc.page(workdir, pid, idea=raw)
    odd = oc.page(workdir, '../x/"')
    checks: dict[str, Any] = {
        "marker": oc.MARKER in page,
        "noindex": 'name="robots" content="noindex"' in page,
        "refresh": "http-equiv=\"refresh\"" in page,
        "refresh_off": "http-equiv=\"refresh\"" not in quiet,
        "no_scripts": "<script" not in page,
        "no_iframes": "<iframe" not in page,
        "steps_shown": "Суть и выгоды" in page and "Настоящий продукт" in page,
        "included_shown": "Что включено" in page,
        "preview_link": f'href="/preview/{pid}/"' in page,
        "ide_link": f'href="/ide/{pid}"' in page,
        "idea_escaped": raw not in escaped and html.escape(raw) in escaped,
        "bad_id_safe": '../x/"' not in odd and "не найден" in odd,
    }
    ok = bool(
        checks["marker"]
        and checks["noindex"]
        and checks["refresh"]
        and checks["refresh_off"]
        and checks["no_scripts"]
        and checks["no_iframes"]
        and checks["steps_shown"]
        and checks["included_shown"]
        and checks["preview_link"]
        and checks["ide_link"]
        and checks["idea_escaped"]
        and checks["bad_id_safe"]
    )
    return {"ok": ok, "checks": checks}


def _http_phase(workdir: Path) -> dict[str, Any]:
    """Один вход: POST /api/oneclick, панель и страница «готово»."""
    os.environ["FACTORY_ENV"] = "test"
    os.environ["FACTORY_LLM_BACKEND"] = "mock"
    os.environ["FACTORY_AUTO_APPROVE_GATES"] = "false"
    os.environ["FACTORY_CHECKPOINT_DB_PATH"] = str(workdir / "ckpt.sqlite3")
    os.environ["FACTORY_WORKDIR_ROOT"] = str(workdir / "projects")
    os.environ["FACTORY_GATES_DIR"] = str(workdir / "gates")
    os.environ["FACTORY_PRODUCT_EVENTS_PATH"] = str(workdir / "events.jsonl")
    from factory.config import clear_settings_cache

    clear_settings_cache()
    from fastapi.testclient import TestClient

    from factory.web import app as web_app

    original = web_app._jobs.start
    web_app._jobs.start = lambda job, fn, webhook_url="": None
    try:
        with TestClient(web_app.app) as tc:
            started = tc.post("/api/oneclick", json={"idea": IDEA})
            body = started.json()
            pid = str(body.get("thread_id") or "")
            panel = tc.get(f"/api/oneclick/{pid}").json()
            done = tc.get(f"/done/{pid}")
            refused = tc.post("/api/oneclick", json={"idea": "   "})
    finally:
        web_app._jobs.start = original
        clear_settings_cache()
    checks: dict[str, Any] = {
        "post_code": started.status_code,
        "thread_id": pid,
        "one_click": body.get("one_click") is True,
        "sketch_essence": str((body.get("sketch") or {}).get("essence") or "")[:60],
        "promise": len(body.get("promise") or []),
        "panel_steps": len((body.get("panel") or {}).get("steps") or []),
        "draft_closed": "draft" in (body.get("panel") or {}).get("done", []),
        "ide_url": body.get("ide_url"),
        "done_url": body.get("done_url"),
        "included": len(body.get("included") or []),
        "panel_code": panel.get("project_id") == pid,
        "panel_todo": panel.get("todo"),
        "done_code": done.status_code,
        "done_marker": oc.MARKER in done.text,
        "empty_idea_code": refused.status_code,
    }
    ok = bool(
        checks["post_code"] == 202
        and checks["one_click"]
        and checks["sketch_essence"]
        and checks["promise"] == 5
        and checks["panel_steps"] == 5
        and checks["draft_closed"]
        and checks["panel_code"]
        and checks["done_code"] == 200
        and checks["done_marker"]
        and checks["empty_idea_code"] == 400
    )
    return {"ok": ok, "checks": checks}


def _cli_phase(workdir: Path) -> dict[str, Any]:
    """Та же панель из консоли: `factory oneclick --json`."""
    os.environ["FACTORY_ENV"] = "test"
    os.environ["FACTORY_LLM_BACKEND"] = "mock"
    os.environ["FACTORY_WORKDIR_ROOT"] = str(workdir / "cli-projects")
    os.environ["FACTORY_GATES_DIR"] = str(workdir / "cli-gates")
    os.environ["FACTORY_CHECKPOINT_DB_PATH"] = str(workdir / "cli-ckpt.sqlite3")
    from typer.testing import CliRunner

    from factory.cli import app as cli_app
    from factory.config import clear_settings_cache

    clear_settings_cache()
    _product(workdir / "cli-projects", PROJECT)
    result = CliRunner().invoke(cli_app, ["oneclick", "--project", PROJECT, "--json"])
    stopped = CliRunner().invoke(cli_app, ["oneclick"])
    clear_settings_cache()
    payload: dict[str, Any] = {}
    if "{" in result.stdout:
        payload = json.loads(result.stdout[result.stdout.index("{") :])
    panel = payload.get("panel") or {}
    checks: dict[str, Any] = {
        "exit_code": result.exit_code,
        "project": payload.get("project_id"),
        "done": panel.get("done"),
        "percent": panel.get("percent"),
        "included": len(payload.get("included") or []),
        "note_empty": payload.get("note") == "",
        "stops_without_idea": stopped.exit_code == 2,
    }
    ok = bool(
        checks["exit_code"] == 0
        and checks["project"] == PROJECT
        and "product" in (checks["done"] or [])
        and checks["included"] >= 4
        and checks["stops_without_idea"]
    )
    return {"ok": ok, "checks": checks}


# --------------------------------------------------------------------- сборка


def _line(report: dict[str, Any]) -> str:
    """Короткая строка отчёта: шаги, путь и ответ одного клика."""
    phases = report["phases"]
    plan = phases.get("plan", {}).get("checks", {})
    panel = phases.get("panel", {}).get("checks", {})
    http = phases.get("http", {}).get("checks", {})
    return (
        f"шагов: {len(plan.get('steps') or [])}; "
        f"путь: {panel.get('idea_percent', '?')}→{panel.get('draft_percent', '?')}"
        f"→{panel.get('product_percent', '?')}%; "
        f"один клик: {http.get('post_code', '?')}; "
        f"страница: {phases.get('page', {}).get('ok', '?')}"
    )


def main() -> int:
    workdir = Path(sys.argv[1]) if len(sys.argv) > 1 else Path(tempfile.mkdtemp(prefix="l98-"))
    workdir.mkdir(parents=True, exist_ok=True)
    report: dict[str, Any] = {"workdir": str(workdir), "phases": {}}
    order = [
        ("plan", _plan_phase),
        ("panel", _panel_phase),
        ("page", _page_phase),
        ("http", _http_phase),
        ("cli", _cli_phase),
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
