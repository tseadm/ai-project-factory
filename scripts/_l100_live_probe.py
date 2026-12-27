"""Живой прогон AI-агента внутри IDE (L100) — ручной пробник, не тест.

Что показывает: агент живёт там же, где файлы продукта, и работает **руками
IDE** — путь проверяет `ide.resolve_file`, пишет `ide.save_file`, проверяет
`ide.check`. За один ход он получает от модели план (какие файлы переписать),
пишет их, сравнивает проверки с тем, что было до правки, и при регрессии
возвращает файлы как было (`rolled_back`), удаляя созданные им файлы.

Фазы:

  * **boundaries** — чужие пути и служебные каталоги отклоняются, пустая задача
    и отсутствующий проект честно называются, без модели агент ничего не пишет
    (`skipped`);
  * **apply** — правка применяется через `ide.save_file`, проверки идут после
    записи, новых замечаний нет;
  * **rollback** — правка ломает связность (скрипт ссылается на несуществующий
    id) → файлы возвращаются, статус `rolled_back`;
  * **model** — модель упала: продукт не тронут, статус `failed`;
  * **history** — ходы агента пишутся в `state/agent_turns.json` проекта;
  * **http** — те же действия через `/api/ide/<id>/agent` (POST и GET);
  * **page** — страница IDE: поле агента на месте, внешних скриптов нет,
    сам агент по таймеру не запускается.

    python scripts/_l100_live_probe.py [каталог_прогона]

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
from factory.services import ide_agent as ia  # noqa: E402

PROJECT = "l100-agent"
INDEX = (
    '<!DOCTYPE html>\n<html lang="ru">\n<head><meta charset="utf-8">'
    "<title>Продукт</title></head>\n<body>\n"
    '  <button id="go">Записаться</button>\n'
    '  <script src="app.js"></script>\n'
    "</body>\n</html>\n"
)
APP_JS = 'document.getElementById("go").addEventListener("click", () => {});\n'
BROKEN_JS = 'document.getElementById("ghost").addEventListener("click", () => {});\n'


# ------------------------------------------------------------------- хелперы


class FakeLLM:
    """Модель-заглушка: отдаёт заданный план правок или падает."""

    def __init__(self, edits: list[dict[str, Any]] | None = None, *, error: str = "") -> None:
        self.edits = list(edits or [])
        self.error = error
        self.prompts: list[str] = []

    def complete_json(
        self, prompt: str, *, schema: Any = None, provider: str | None = None,
        temperature: float = 0.0,
    ) -> Any:
        self.prompts.append(prompt)
        if self.error:
            raise RuntimeError(self.error)
        return schema(
            reply="Правка внесена.",
            edits=[ia.AgentEdit(**item) for item in self.edits],
        )


def _product(workdir: Path, pid: str = PROJECT) -> Path:
    """Продукт прогона: страница, скрипт и служебный каталог `state`."""
    base = workdir / pid
    (base / "state").mkdir(parents=True, exist_ok=True)
    (base / "index.html").write_text(INDEX, encoding="utf-8")
    (base / "app.js").write_text(APP_JS, encoding="utf-8")
    stale = base / "state" / ia.HISTORY_NAME
    if stale.exists():
        stale.unlink()
    return base


# --------------------------------------------------------------------- фазы


def _boundaries_phase(workdir: Path) -> dict[str, Any]:
    """Границы агента: чужие пути, служебные каталоги, пустая задача, нет модели."""
    base = _product(workdir)
    missing = ia.run(workdir, "nope", "поправь", FakeLLM())
    empty = ia.run(workdir, PROJECT, "   ", FakeLLM())
    blind = ia.run(workdir, PROJECT, "поправь кнопку", None)
    outside = ia.run(
        workdir, PROJECT, "поправь",
        FakeLLM([{"path": "../outside.js", "content": "alert(1)\n"}]),
    )
    service = ia.run(
        workdir, PROJECT, "поправь",
        FakeLLM([{"path": "state/run.json", "content": "{}"}]),
    )
    checks: dict[str, Any] = {
        "missing_note": missing.get("note"),
        "empty_note": empty.get("note"),
        "blind_status": blind.get("status"),
        "blind_untouched": blind.get("touched") == [],
        "app_js_intact": (base / "app.js").read_text(encoding="utf-8") == APP_JS,
        "outside_step": outside["steps"][0].get("status"),
        "outside_file_absent": not (workdir / "outside.js").exists(),
        "service_step": service["steps"][0].get("status"),
    }
    ok = bool(
        checks["missing_note"] == "нет такого проекта"
        and "нужно сообщение" in str(checks["empty_note"])
        and checks["blind_status"] == "skipped"
        and checks["blind_untouched"]
        and checks["app_js_intact"]
        and checks["outside_step"] == "rejected"
        and checks["outside_file_absent"]
        and checks["service_step"] == "rejected"
    )
    return {"ok": ok, "checks": checks}


def _apply_phase(workdir: Path) -> dict[str, Any]:
    """Правка агента: запись через IDE, проверки после записи, без новых замечаний."""
    base = _product(workdir)
    llm = FakeLLM([{"path": "app.js", "content": APP_JS + "// правка агента\n"}])
    result = ia.run(workdir, PROJECT, "добавь комментарий в скрипт", llm)
    on_disk = (base / "app.js").read_text(encoding="utf-8")
    checks: dict[str, Any] = {
        "status": result.get("status"),
        "ok": result.get("ok"),
        "touched": result.get("touched"),
        "step_status": (result["steps"] or [{}])[0].get("status"),
        "checks_ran": (result.get("checks") or {}).get("ran"),
        "new_errors": (result.get("checks") or {}).get("new_errors"),
        "new_wiring": (result.get("checks") or {}).get("new_wiring"),
        "file_changed": "правка агента" in on_disk,
        "prompt_has_task": "добавь комментарий" in (llm.prompts[0] if llm.prompts else ""),
        "prompt_has_app": "app.js" in (llm.prompts[0] if llm.prompts else ""),
        "no_git": ide.git_state(workdir, PROJECT)["is_repo"] is False,
        "line": ia.as_line(result),
    }
    ok = bool(
        checks["status"] == "applied"
        and checks["ok"] is True
        and checks["touched"] == ["app.js"]
        and checks["step_status"] == "applied"
        and checks["checks_ran"] is True
        and checks["new_errors"] == []
        and checks["new_wiring"] == []
        and checks["file_changed"]
        and checks["prompt_has_task"]
        and checks["prompt_has_app"]
        and checks["no_git"]
    )
    return {"ok": ok, "checks": checks}


def _rollback_phase(workdir: Path) -> dict[str, Any]:
    """Правка ломает связность → файл возвращается, статус `rolled_back`."""
    base = _product(workdir)
    llm = FakeLLM([{"path": "app.js", "content": BROKEN_JS}])
    result = ia.run(workdir, PROJECT, "перепиши скрипт", llm)
    checks: dict[str, Any] = {
        "status": result.get("status"),
        "ok": result.get("ok"),
        "restored": result.get("restored"),
        "errors": result.get("errors"),
        "step_status": (result["steps"] or [{}])[0].get("status"),
        "file_back": (base / "app.js").read_text(encoding="utf-8") == APP_JS,
        "note": str(result.get("note", "")),
        "line": ia.as_line(result),
    }
    ok = bool(
        checks["status"] == "rolled_back"
        and checks["ok"] is False
        and checks["restored"] == ["app.js"]
        and checks["step_status"] == "rolled_back"
        and checks["file_back"]
        and "откат" in checks["note"]
        and checks["errors"]
    )
    return {"ok": ok, "checks": checks}


def _model_phase(workdir: Path) -> dict[str, Any]:
    """Модель упала: продукт не тронут, статус `failed` с причиной."""
    base = _product(workdir)
    result = ia.run(workdir, PROJECT, "поправь", FakeLLM(error="нет связи с моделью"))
    checks: dict[str, Any] = {
        "status": result.get("status"),
        "ok": result.get("ok"),
        "note": str(result.get("note", "")),
        "touched": result.get("touched"),
        "file_intact": (base / "app.js").read_text(encoding="utf-8") == APP_JS,
        "errors": result.get("errors"),
    }
    ok = bool(
        checks["status"] == "failed"
        and checks["ok"] is False
        and "модель не ответила" in checks["note"]
        and checks["touched"] == []
        and checks["file_intact"]
        and checks["errors"]
    )
    return {"ok": ok, "checks": checks}


def _history_phase(workdir: Path) -> dict[str, Any]:
    """Ходы агента: пишутся в проект, видны в сводке, битый файл — не падение."""
    base = _product(workdir)
    ia.run(workdir, PROJECT, "первый ход", FakeLLM([]))
    second = FakeLLM([{"path": "app.js", "content": APP_JS + "// 2\n"}])
    ia.run(workdir, PROJECT, "второй ход", second)
    turns = ia.load_history(base)
    payload = ia.history_payload(workdir, PROJECT)
    broken_base = _product(workdir, "l100-broken")
    (broken_base / "state" / ia.HISTORY_NAME).write_text("{не json", encoding="utf-8")
    checks: dict[str, Any] = {
        "turns": len(turns),
        "statuses": [item.get("status") for item in turns],
        "last_status": payload.get("last_status"),
        "ready": payload.get("ready"),
        "limit": payload.get("limit"),
        "missing_ready": ia.history_payload(workdir, "nope").get("ready"),
        "broken_is_empty": ia.load_history(broken_base) == [],
    }
    ok = bool(
        checks["turns"] == 2
        and checks["statuses"] == ["no_changes", "applied"]
        and checks["last_status"] == "applied"
        and checks["ready"] is True
        and checks["limit"] == ia.MAX_EDITS
        and checks["missing_ready"] is False
        and checks["broken_is_empty"]
    )
    return {"ok": ok, "checks": checks}


def _http_phase(workdir: Path) -> dict[str, Any]:
    """Те же действия через роуты: POST и GET агента, пустая задача — 422."""
    _product(workdir)
    os.environ.setdefault("FACTORY_ENV", "test")
    os.environ.setdefault("FACTORY_LLM_BACKEND", "mock")
    os.environ["FACTORY_WORKDIR_ROOT"] = str(workdir)
    from fastapi.testclient import TestClient

    from factory.config import clear_settings_cache
    from factory.web import app as web_app

    clear_settings_cache()
    with TestClient(web_app.app) as client:
        answer = client.post(f"/api/ide/{PROJECT}/agent", json={"message": "добавь подпись"})
        history = client.get(f"/api/ide/{PROJECT}/agent")
        empty = client.post(f"/api/ide/{PROJECT}/agent", json={"message": ""})
        missing = client.post("/api/ide/nope/agent", json={"message": "поправь"})
    body = answer.json()
    checks: dict[str, Any] = {
        "code": answer.status_code,
        "status": body.get("status"),
        "status_known": body.get("status") in ia.STATUSES,
        "project_id": body.get("project_id"),
        "has_checks": isinstance(body.get("checks"), dict),
        "history_code": history.status_code,
        "history_ready": history.json().get("ready"),
        "history_turns": len(history.json().get("turns") or []),
        "empty_code": empty.status_code,
        "missing_honest": missing.status_code == 200
        and missing.json().get("ok") is False,
    }
    ok = bool(
        checks["code"] == 200
        and checks["status_known"]
        and checks["project_id"] == PROJECT
        and checks["has_checks"]
        and checks["history_code"] == 200
        and checks["history_ready"] is True
        and checks["history_turns"] == 1
        and checks["empty_code"] == 422
        and checks["missing_honest"]
    )
    return {"ok": ok, "checks": checks}


def _page_phase(workdir: Path) -> dict[str, Any]:
    """Страница IDE: поле агента на месте, внешних скриптов нет, таймера нет."""
    _product(workdir)
    text = ide.page(workdir, PROJECT)
    panels = {
        name: marker in text
        for name, marker in {
            "field": 'id="ide-ask"',
            "button": 'data-action="ide-agent"',
            "output": 'id="ide-agent-out"',
            "api": "/agent",
        }.items()
    }
    checks: dict[str, Any] = {
        **panels,
        "no_external_scripts": "http://" not in text and "https://" not in text
        and "<script src" not in text,
        "no_timer": "setInterval" not in text,
    }
    ok = bool(
        all(panels.values())
        and checks["no_external_scripts"]
        and checks["no_timer"]
    )
    return {"ok": ok, "checks": checks}


# --------------------------------------------------------------------- сборка


def _line(report: dict[str, Any]) -> str:
    """Короткая строка отчёта: правка, откат, модель, история."""
    phases = report["phases"]
    applied = phases.get("apply", {}).get("checks", {})
    rollback = phases.get("rollback", {}).get("checks", {})
    model = phases.get("model", {}).get("checks", {})
    history = phases.get("history", {}).get("checks", {})
    return (
        f"правка: {applied.get('status', '?')} (новых замечаний: "
        f"{len(applied.get('new_errors') or [])}); откат: {rollback.get('status', '?')}; "
        f"сбой модели: {model.get('status', '?')}; ходов в истории: {history.get('turns', '?')}"
    )


def main() -> int:
    workdir = Path(sys.argv[1]) if len(sys.argv) > 1 else Path(tempfile.mkdtemp(prefix="l100-"))
    workdir.mkdir(parents=True, exist_ok=True)
    report: dict[str, Any] = {"workdir": str(workdir), "phases": {}}
    order = [
        ("boundaries", _boundaries_phase),
        ("apply", _apply_phase),
        ("rollback", _rollback_phase),
        ("model", _model_phase),
        ("history", _history_phase),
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
