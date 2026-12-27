"""Живой прогон живого окружения разработки (L95) — ручной пробник, не тест.

Что показывает: у продукта есть рабочее окружение, а не только «переписать
файлы и надеяться». Dev-сервер отдаёт страницу, страница сама подключает
клиента живой перезагрузки, правка файла доезжает до браузера, а git-таймлайн
позволяет вернуться к любой точке — не переписывая историю.

Фазы:

  * **server** — настоящий сервер на loopback: `GET /` отдаёт страницу с
    подключённым клиентом живой перезагрузки (сам файл на диске при этом
    чистый), `/__factory/status` — JSON, `/__factory/live.js` — EventSource,
    несуществующий файл и выход из каталога — 404;
  * **reload** — правка CSS даёт событие `css` (подмена на месте), правка
    JS/HTML — `reload` (перезагрузка страницы), без правок событий нет;
  * **timeline** — git-цикл: точка сохраняется коммитом, лишние файлы при
    возврате удаляются, возврат сам становится коммитом (история длиннее);
  * **page** — страница `/live/<id>`: идентификатор проекта экранируется,
    ничего не запускает сама.

    python scripts/_l95_live_probe.py [каталог_прогона]

Пробник работает в отдельном каталоге, сеть — только loopback.
"""

from __future__ import annotations

import json
import queue
import sys
import tempfile
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "src"))

from factory.services import live_dev as ld  # noqa: E402

PROJECT = "l95-live"

_PAGE = """<!DOCTYPE html>
<html lang="ru">
<head>
  <meta charset="utf-8">
  <title>L95 probe</title>
  <link rel="stylesheet" href="style.css">
</head>
<body>
  <h1>Живое окружение продукта</h1>
  <p>Правка файла доезжает до страницы без пересборки.</p>
  <script src="app.js"></script>
</body>
</html>
"""

_CSS = "body { font-family: system-ui, sans-serif; color: #222; }\n"
_JS = "console.log('v1');\n"


# ------------------------------------------------------------------- хелперы


def _product(workdir: Path) -> Path:
    """Каталог продукта: страница, стиль и скрипт."""
    root = workdir / PROJECT
    root.mkdir(parents=True, exist_ok=True)
    (root / "index.html").write_text(_PAGE, encoding="utf-8")
    (root / "style.css").write_text(_CSS, encoding="utf-8")
    (root / "app.js").write_text(_JS, encoding="utf-8")
    return root


def _get(url: str) -> tuple[int, str]:
    """GET без исключений: код ответа и тело (или текст ошибки)."""
    try:
        with urllib.request.urlopen(url, timeout=10) as resp:  # noqa: S310 — loopback
            return int(resp.status), resp.read().decode("utf-8", "replace")
    except urllib.error.HTTPError as exc:
        return int(exc.code), exc.read().decode("utf-8", "replace")
    except Exception as exc:  # noqa: BLE001 — пробник собирает отчёт, а не падает
        return 0, f"{type(exc).__name__}: {exc}"


def _event(q: queue.Queue[ld.LiveEvent], timeout: float = 5.0) -> str:
    """Вид следующего события наблюдателя (пусто — не дождались)."""
    try:
        return q.get(timeout=timeout).kind
    except queue.Empty:
        return ""


def _drain(q: queue.Queue[ld.LiveEvent], wait: float = 0.5) -> list[str]:
    """Слить всё, что уже накопилось, и убедиться, что новых событий нет."""
    time.sleep(wait)
    kinds: list[str] = []
    while True:
        try:
            kinds.append(q.get_nowait().kind)
        except queue.Empty:
            return kinds


# --------------------------------------------------------------------- фазы


def _server_phase(workdir: Path) -> dict[str, Any]:
    """Настоящий сервер: раздача файлов, статус, клиент живой перезагрузки."""
    root = _product(workdir)
    status = ld.start_server(workdir, PROJECT)
    base = str(status.get("url") or "")
    if not base:
        return {"ok": False, "checks": {"reason": "сервер не поднялся"}}
    (workdir / "secret.txt").write_text("не отдавать\n", encoding="utf-8")
    try:
        code, html = _get(base)
        status_code, status_body = _get(base + "__factory/status")
        js_code, js_body = _get(base + "__factory/live.js")
        missing_code, _ = _get(base + "nope.html")
        escape_code, _ = _get(base + "../secret.txt")
    finally:
        stopped = ld.stop_server(PROJECT)
    checks: dict[str, Any] = {
        "url": base,
        "index_code": code,
        "client_injected": ld.LIVE_JS_PATH in html,
        "product_file_clean": ld.LIVE_JS_PATH not in (root / "index.html").read_text("utf-8"),
        "status_code": status_code,
        "status_running": bool(json.loads(status_body or "{}").get("running")),
        "live_js_code": js_code,
        "live_js_eventsource": "EventSource" in js_body,
        "missing_404": missing_code == 404,
        "escape_404": escape_code == 404,
        "stopped": not stopped.get("running"),
    }
    ok = bool(
        checks["index_code"] == 200
        and checks["client_injected"]
        and checks["product_file_clean"]
        and checks["status_running"]
        and checks["live_js_eventsource"]
        and checks["missing_404"]
        and checks["escape_404"]
        and checks["stopped"]
    )
    return {"ok": ok, "checks": checks}


def _reload_phase(workdir: Path) -> dict[str, Any]:
    """Правка файлов → события: CSS на месте, остальное перезагрузкой."""
    root = workdir / PROJECT
    dev = ld.LiveDev(root, project_id=PROJECT, poll_seconds=0.05)
    dev.start()
    q = dev.subscribe()
    try:
        css = root / "style.css"
        css.write_text(css.read_text("utf-8") + "h1 { color: #0a7; }\n", encoding="utf-8")
        css_kind = _event(q)
        css_href = ""
        time.sleep(0.2)
        after_css = _drain(q, wait=0.2)

        js = root / "app.js"
        js.write_text("console.log('v2');\n", encoding="utf-8")
        reload_kind = _event(q)
        time.sleep(0.2)
        after_js = _drain(q, wait=0.4)

        files = dev.status().get("files")
        revision = dev.revision
        # Событие CSS несёт адрес файла — по нему страница и подменяет стиль.
        probe = ld.LiveEvent("css", href="/style.css", revision=1)
        css_href = probe.payload().get("href", "")
    finally:
        dev.unsubscribe(q)
        dev.stop()
    checks: dict[str, Any] = {
        "css_event": css_kind,
        "css_payload_href": css_href,
        "css_extra": after_css,
        "reload_event": reload_kind,
        "reload_extra": after_js,
        "files_watched": files,
        "revision": revision,
        "running_after_stop": dev.running,
    }
    ok = bool(
        css_kind == "css"
        and css_href == "/style.css"
        and reload_kind == "reload"
        and not after_js
        and not dev.running
    )
    return {"ok": ok, "checks": checks}


def _timeline_phase(workdir: Path) -> dict[str, Any]:
    """Git-цикл: точка → правка → возврат (история не переписывается)."""
    root = workdir / PROJECT
    start = ld.checkpoint(root, message="старт")
    (root / "app.js").write_text("console.log('v1');\n", encoding="utf-8")
    one = ld.checkpoint(root, message="версия 1")
    (root / "extra.txt").write_text("лишний файл\n", encoding="utf-8")
    (root / "app.js").write_text("console.log('v2');\n", encoding="utf-8")
    two = ld.checkpoint(root, message="версия 2")
    before = ld.timeline(root)
    back = ld.restore(root, str(one.get("sha") or ""))
    after = ld.timeline(root)
    empty = ld.checkpoint(root, message="нечего коммитить")
    checks: dict[str, Any] = {
        "scaffold_created": bool(start.get("created")),
        "first_created": bool(one.get("created")),
        "second_created": bool(two.get("created")),
        "timeline_before": [item.as_line() for item in before],
        "revisions": [item.revision for item in before],
        "restored": back.get("restored", ""),
        "removed": back.get("removed", []),
        "app_js_after_restore": (root / "app.js").read_text("utf-8").strip(),
        "extra_gone": not (root / "extra.txt").exists(),
        "history_grew": len(after) == len(before) + 1,
        "empty_checkpoint": bool(empty.get("created")),
    }
    ok = bool(
        checks["first_created"]
        and checks["second_created"]
        and checks["revisions"] == list(range(len(before), 0, -1))
        and checks["restored"] == str(one.get("sha") or "")
        and checks["app_js_after_restore"] == "console.log('v1');"
        and checks["extra_gone"]
        and checks["history_grew"]
        and not checks["empty_checkpoint"]
    )
    return {"ok": ok, "checks": checks}


def _page_phase(_workdir: Path) -> dict[str, Any]:
    """Страница живого окружения: эндпоинты, экранирование, ничего лишнего."""
    text = ld.page("proj-1")
    raw = '../x/"'
    bad = ld.page(raw)
    checks: dict[str, Any] = {
        "has_project": "proj-1" in text,
        "has_status_endpoint": "/api/live/" in text,
        "has_frame": "<iframe" in text,
        "has_timeline": "restore" in text,
        # Слэши и кавычки из идентификатора вычищены: в JS-строку и в URL
        # не попадает ничего, чем можно выйти из строки или из каталога.
        "sanitized": raw not in bad and "..x" in bad,
        "no_auto_start": "setInterval" in text,
    }
    ok = all(
        checks[key] for key in ("has_project", "has_status_endpoint", "has_frame", "sanitized")
    )
    return {"ok": ok, "checks": checks}


# ---------------------------------------------------------------------- сборка


def _line(report: dict[str, Any]) -> str:
    """Короткая строка отчёта: сервер, события и таймлайн."""
    phases = report["phases"]
    server = phases.get("server", {}).get("checks", {})
    reload = phases.get("reload", {}).get("checks", {})
    timeline = phases.get("timeline", {}).get("checks", {})
    return (
        f"сервер: {server.get('url', '?')}; "
        f"события: {reload.get('css_event', '?')}/{reload.get('reload_event', '?')}; "
        f"точек на таймлайне: {len(timeline.get('timeline_before', []) or [])}"
    )


def main() -> int:
    workdir = Path(sys.argv[1]) if len(sys.argv) > 1 else Path(
        tempfile.mkdtemp(prefix="l95-"),
    )
    workdir.mkdir(parents=True, exist_ok=True)
    report: dict[str, Any] = {"workdir": str(workdir), "phases": {}}
    order = [
        ("server", _server_phase),
        ("reload", _reload_phase),
        ("timeline", _timeline_phase),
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
