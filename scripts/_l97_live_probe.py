"""Живой прогон IDE (L97) — ручной пробник, не тест.

Что показывает: у продукта есть настоящее рабочее место — дерево файлов,
редактор с записью на диск, проверки в тот же ответ, git-панель с историей и
откатом, превью рядом. И одновременно — границы: служебные каталоги не видны,
пути наружу не выходят, коммит делает только человек.

Фазы:

  * **tree** — дерево продукта: вход первым, `state`/`node_modules`/`.git` не
    показываются, ссылка-наружу не читается, чужой путь отклоняется;
  * **edit** — сохранение файла: байты и строки на месте, а сломанный `id` и
    вызов несуществующего `/api/…` ловятся сразу в `checks`, не через минуты;
  * **git** — точка таймлайна: первый коммит создаёт репозиторий, правка даёт
    грязный статус, второй коммит — новую точку, откат возвращает содержимое;
  * **http** — те же действия через роуты `/api/ide/*` и страницу `/ide/<id>`;
  * **page** — страница IDE: панели на месте, внешних скриптов нет, коммит —
    только кнопкой.

    python scripts/_l97_live_probe.py [каталог_прогона]

Пробник работает в отдельном каталоге, сеть не нужна вовсе.
"""

from __future__ import annotations

import json
import os
import sys
import tempfile
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "src"))

from factory.services import ide  # noqa: E402

PROJECT = "l97-ide"
INDEX = (
    '<!DOCTYPE html>\n<html lang="ru">\n<head><meta charset="utf-8">'
    "<title>L97 probe</title></head>\n<body>\n"
    '  <button id="go">Записаться</button>\n'
    '  <script src="app.js"></script>\n'
    "</body>\n</html>\n"
)
APP_JS = 'document.getElementById("go").addEventListener("click", () => {});\n'
BROKEN_JS = (
    'document.getElementById("ghost").addEventListener("click", () => '
    'fetch("/api/nope"));\n'
)


# ------------------------------------------------------------------- хелперы


def _product(workdir: Path) -> Path:
    """Продукт прогона: страница, скрипт, питон и служебные каталоги."""
    base = workdir / PROJECT
    (base / "app").mkdir(parents=True, exist_ok=True)
    (base / "index.html").write_text(INDEX, encoding="utf-8")
    (base / "app.js").write_text(APP_JS, encoding="utf-8")
    (base / "app" / "main.py").write_text("VALUE = 1\n", encoding="utf-8")
    (base / "state").mkdir(exist_ok=True)
    (base / "state" / "run.json").write_text("{}", encoding="utf-8")
    (base / "node_modules").mkdir(exist_ok=True)
    (base / "node_modules" / "lib.js").write_text("1\n", encoding="utf-8")
    return base


# --------------------------------------------------------------------- фазы


def _tree_phase(workdir: Path) -> dict[str, Any]:
    """Дерево продукта и границы чтения."""
    base = _product(workdir)
    (workdir / "outside.txt").write_text("чужое\n", encoding="utf-8")
    result = ide.tree(workdir, PROJECT)
    paths = [item["path"] for item in result["files"]]
    opened = ide.open_file(workdir, PROJECT, "index.html")
    escape = ide.open_file(workdir, PROJECT, "../outside.txt")
    service = ide.open_file(workdir, PROJECT, "state/run.json")
    missing = ide.open_file(workdir, "nope", "index.html")
    checks: dict[str, Any] = {
        "files": paths,
        "entry_first": paths[0] == "index.html",
        "service_dirs_hidden": not any(
            p.startswith(("state/", "node_modules/", ".git/")) for p in paths
        ),
        "count": result["count"],
        "bytes": result["bytes"],
        "read_text": opened["text"] == INDEX,
        "read_lang": opened["lang"],
        "escape_refused": escape["text"] == "" and bool(escape["error"]),
        "service_refused": service["text"] == "" and bool(service["error"]),
        "missing_project_refused": missing["error"] == "нет такого проекта",
        "product_untouched": (base / "index.html").read_text(encoding="utf-8") == INDEX,
    }
    ok = bool(
        checks["entry_first"]
        and checks["service_dirs_hidden"]
        and checks["read_text"]
        and checks["escape_refused"]
        and checks["service_refused"]
        and checks["missing_project_refused"]
    )
    return {"ok": ok, "checks": checks}


def _edit_phase(workdir: Path) -> dict[str, Any]:
    """Сохранение файла и проверки в тот же ответ."""
    base = _product(workdir)
    broken = ide.save_file(workdir, PROJECT, "app.js", BROKEN_JS)
    wiring = broken.get("checks", {}).get("wiring", [])
    fixed = ide.save_file(workdir, PROJECT, "app.js", APP_JS)
    same = ide.save_file(workdir, PROJECT, "app.js", APP_JS)
    outside = ide.save_file(workdir, PROJECT, "../outside.js", "alert(1)\n")
    checks: dict[str, Any] = {
        "broken_saved": broken["ok"] and broken["saved"],
        "broken_wiring": wiring[:4],
        "ghost_caught": any("ghost" in line for line in wiring),
        "api_caught": any("/api/nope" in line for line in wiring),
        "fix_is_green": fixed["ok"] and not fixed["checks"]["wiring"],
        "same_text_is_not_a_save": same["ok"] and not same["saved"],
        "outside_refused": not outside["ok"],
        "outside_absent": not (workdir / "outside.js").exists(),
        "disk_has_fix": (base / "app.js").read_text(encoding="utf-8") == APP_JS,
        "bytes": fixed["bytes"],
        "lines": fixed["lines"],
    }
    ok = bool(
        checks["broken_saved"]
        and checks["ghost_caught"]
        and checks["api_caught"]
        and checks["fix_is_green"]
        and checks["same_text_is_not_a_save"]
        and checks["outside_refused"]
        and checks["outside_absent"]
        and checks["disk_has_fix"]
    )
    return {"ok": ok, "checks": checks}


def _git_phase(workdir: Path) -> dict[str, Any]:
    """Точка таймлайна: коммит, правка, второй коммит, возврат."""
    base = _product(workdir)
    ide.git_commit(workdir, PROJECT, "старт IDE-прогона")
    state = ide.git_state(workdir, PROJECT)
    first = state["commits"][0]["sha"] if state["commits"] else ""
    ide.save_file(workdir, PROJECT, "app.js", "console.log('v2');\n", run_checks=False)
    dirty = ide.git_state(workdir, PROJECT)
    second = ide.git_commit(workdir, PROJECT, "правка скрипта")
    after = ide.git_state(workdir, PROJECT)
    back = ide.git_restore(workdir, PROJECT, first) if first else {"ok": False}
    checks: dict[str, Any] = {
        "is_repo": state["is_repo"],
        "branch": state["branch"],
        "first_commit": bool(first),
        "dirty_after_edit": bool(dirty["changed"]),
        "second_commit": bool(second.get("created")),
        "commits_after": len(after["commits"]),
        "clean_after_commit": not after["changed"],
        "restore_ok": bool(back.get("ok")),
        "file_back": (base / "app.js").read_text(encoding="utf-8") == APP_JS,
        "made_up_commit_refused": not ide.git_restore(workdir, PROJECT, "deadbeef").get("ok"),
    }
    ok = bool(
        checks["is_repo"]
        and checks["first_commit"]
        and checks["dirty_after_edit"]
        and checks["second_commit"]
        and checks["clean_after_commit"]
        and checks["restore_ok"]
        and checks["file_back"]
        and checks["made_up_commit_refused"]
    )
    return {"ok": ok, "checks": checks}


def _http_phase(workdir: Path) -> dict[str, Any]:
    """Те же действия через роуты: дерево, файл, проверки, git, превью."""
    _product(workdir)
    os.environ.setdefault("FACTORY_ENV", "test")
    os.environ.setdefault("FACTORY_LLM_BACKEND", "mock")
    os.environ["FACTORY_WORKDIR_ROOT"] = str(workdir)
    from fastapi.testclient import TestClient

    from factory.config import clear_settings_cache
    from factory.web import app as web_app

    clear_settings_cache()
    with TestClient(web_app.app) as client:
        page = client.get(f"/ide/{PROJECT}")
        tree = client.get(f"/api/ide/{PROJECT}/tree")
        opened = client.get(f"/api/ide/{PROJECT}/file", params={"path": "app.js"})
        saved = client.post(
            f"/api/ide/{PROJECT}/file", json={"path": "app.js", "text": APP_JS},
        )
        escaped = client.get(f"/api/ide/{PROJECT}/file", params={"path": "../../etc/passwd"})
        checked = client.post(f"/api/ide/{PROJECT}/check", json={"paths": ["app.js"]})
        committed = client.post(f"/api/ide/{PROJECT}/git/commit", json={"message": "старт"})
        git = client.get(f"/api/ide/{PROJECT}/git")
        preview = client.get(f"/api/ide/{PROJECT}/preview")
    checks: dict[str, Any] = {
        "page_code": page.status_code,
        "page_has_editor": "ide-code" in page.text,
        "tree_code": tree.status_code,
        "tree_entry": (tree.json().get("files") or [{}])[0].get("path"),
        "file_code": opened.status_code,
        "file_text_matches": opened.json().get("text") == APP_JS,
        "save_code": saved.status_code,
        "save_ok": saved.json().get("ok"),
        "escape_refused": escaped.json().get("text") == "",
        "check_code": checked.status_code,
        "check_ok": checked.json().get("ok"),
        "commit_code": committed.status_code,
        "commit_ok": committed.json().get("ok"),
        "git_is_repo": git.json().get("is_repo"),
        "preview_kind": preview.json().get("kind"),
        "preview_url": preview.json().get("url"),
    }
    ok = bool(
        checks["page_code"] == 200
        and checks["page_has_editor"]
        and checks["tree_entry"] == "index.html"
        and checks["file_text_matches"]
        and checks["save_ok"]
        and checks["escape_refused"]
        and checks["check_ok"]
        and checks["commit_ok"]
        and checks["git_is_repo"]
        and checks["preview_kind"] == "product"
    )
    return {"ok": ok, "checks": checks}


def _page_phase(workdir: Path) -> dict[str, Any]:
    """Страница IDE: панели, отсутствие внешних скриптов, коммит — только кнопкой."""
    _product(workdir)
    text = ide.page(workdir, PROJECT)
    raw = ide.page(workdir, '../x/"')
    panels = {
        name: marker in text
        for name, marker in {
            "tree": "ide-files",
            "editor": "ide-code",
            "result": "ide-result",
            "git": "ide-git",
            "history": "ide-commits",
            "preview": "ide-frame",
            "commit_button": 'data-action="ide-commit"',
            "save_button": 'data-action="ide-save"',
            "check_button": 'data-action="ide-check"',
        }.items()
    }
    checks: dict[str, Any] = {
        **panels,
        "api_prefix": "/api/ide/" in text,
        "no_external_scripts": "http://" not in text and "https://" not in text
        and "<script src" not in text,
        "id_escaped": '../x/"' not in raw,
        "no_auto_commit": "setInterval" not in text,
        "preview_points_at_product": f'src="/preview/{PROJECT}/"' in text,
    }
    ok = bool(all(panels.values()) and checks["api_prefix"] and checks["no_external_scripts"]
              and checks["id_escaped"] and checks["no_auto_commit"])
    return {"ok": ok, "checks": checks}


# --------------------------------------------------------------------- сборка


def _line(report: dict[str, Any]) -> str:
    """Короткая строка отчёта: файлы, проверки и точки истории."""
    phases = report["phases"]
    tree = phases.get("tree", {}).get("checks", {})
    edit = phases.get("edit", {}).get("checks", {})
    git = phases.get("git", {}).get("checks", {})
    return (
        f"файлов: {tree.get('count', '?')}; "
        f"предупреждений правки: {len(edit.get('broken_wiring') or [])}; "
        f"точек истории: {git.get('commits_after', '?')}; откат: {git.get('restore_ok', '?')}"
    )


def main() -> int:
    workdir = Path(sys.argv[1]) if len(sys.argv) > 1 else Path(tempfile.mkdtemp(prefix="l97-"))
    workdir.mkdir(parents=True, exist_ok=True)
    report: dict[str, Any] = {"workdir": str(workdir), "phases": {}}
    order = [
        ("tree", _tree_phase),
        ("edit", _edit_phase),
        ("git", _git_phase),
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
