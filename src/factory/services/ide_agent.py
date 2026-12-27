"""AI-агент внутри IDE (L100): слово владельца → план правок → запись → проверки → откат.

Зачем: у фабрики уже есть IDE с деревом, редактором, проверками, git и превью (L97),
чат-правки (L82) и визуальный редактор (L92), но внутри самой IDE не было агента:
человек видел файлы и мог править их руками, а «сделай это за меня» приходилось
заказывать в другом окне. Здесь агент живёт там же, где файлы, и работает **руками
IDE**: путь проверяет `ide.resolve_file`, пишет `ide.save_file`, проверяет
`ide.check` — то есть те же границы и те же замки, что у кнопки «Save».

Что агент делает за один ход:

1. читает продукт (только текст по allowlist `chat_edit.product_files`);
2. получает от модели план — какие файлы переписать и их новое содержимое целиком;
3. записывает файлы через `ide.save_file` (с «до-снимком» каждого файла в памяти);
4. прогоняет проверки и **сравнивает с тем, что было до правки**;
5. если замечаний стало больше — возвращает файлы как было (`rolled_back`) и говорит
   об этом прямо, а не оставляет продукт сломанным.

Честные границы: без модели агент ничего не делает (`skipped`), удалять файлы не
умеет (только правки текстом), коммит и деплой по-прежнему за человеком — агент
не коммитит, не пушит и не публикует.
"""

from __future__ import annotations

import json
import logging
from collections.abc import Mapping
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from pydantic import BaseModel, Field

from factory.services import chat_edit, ide
from factory.services.file_plan import clean_relative_path

logger = logging.getLogger("factory.ide_agent")

#: Сколько файлов агент правит за один ход (остальное — человеку в редакторе).
MAX_EDITS = 6
#: Сколько символов ответа модели показываем человеку.
MAX_REPLY_CHARS = 600
#: Сколько ходов агента держим в истории проекта.
MAX_HISTORY = 20
#: Файл истории ходов агента (рядом с историей чат-правок).
HISTORY_NAME = "agent_turns.json"
#: Статусы хода: ими и только ими отвечает агент.
STATUSES = ("applied", "no_changes", "failed", "rolled_back", "skipped")


class AgentEdit(BaseModel):
    """Одна правка агента: путь и новое содержимое файла целиком."""

    path: str = Field(default="", max_length=200)
    content: str = ""
    summary: str = Field(default="", max_length=200)


class AgentPlan(BaseModel):
    """Ответ модели на задачу владельца: что сказать и какие файлы переписать."""

    reply: str = Field(default="", max_length=1000)
    edits: list[AgentEdit] = Field(default_factory=list)


# ------------------------------------------------------------------- промпт


def agent_prompt(root: Path, message: str, *, files: list[str] | None = None) -> str:
    """Промпт агента: задача владельца и файлы продукта (только текст по allowlist)."""
    wanted = files or chat_edit.product_files(root)
    context = chat_edit.context_block(root, wanted)
    return (
        "Ты — агент внутри IDE продукта. Владелец просит правку словами.\n"
        "Ответь JSON: reply — 1–2 фразы что сделано; edits — полные новые версии файлов.\n"
        "Правила: правь только файлы продукта (index.html, статика, app/…); служебные\n"
        "каталоги (state/, .git, node_modules/) не трогай; не выдумывай сеть и деплой;\n"
        "если правка не нужна — верни пустой edits; сохраняй существующие id и селекторы,\n"
        "чтобы проверки остались зелёными.\n\n"
        f"Задача владельца: {message}\n\n"
        "Файлы продукта:\n"
        f"{context}"
    )


# ------------------------------------------------------------------ хелперы


def _check_sets(result: Mapping[str, Any]) -> tuple[set[str], set[str]]:
    """Замечания проверки множествами: ошибки и связность."""
    return set(result.get("errors") or []), set(result.get("wiring") or [])


def _baseline(root: Path, rel: str) -> dict[str, Any]:
    """Что было в файле до правки: можно ли его править, существовал ли, какой текст."""
    path = ide.resolve_file(root, rel)
    if path is None:
        return {
            "ok": False, "existed": False, "text": "",
            "note": "путь вне продукта или файл не текстовый",
        }
    if not path.is_file():
        return {"ok": True, "existed": False, "text": "", "note": ""}
    try:
        size = path.stat().st_size
    except OSError:
        return {"ok": True, "existed": False, "text": "", "note": ""}
    if size > ide.MAX_SAVE_BYTES:
        return {
            "ok": False, "existed": True, "text": "",
            "note": f"файл больше {ide.MAX_SAVE_BYTES // 1024} КБ — агент его не правит",
        }
    try:
        text = path.read_text(encoding="utf-8", errors="replace")
    except OSError as exc:
        return {
            "ok": False, "existed": True, "text": "",
            "note": f"файл не читается: {type(exc).__name__}",
        }
    return {"ok": True, "existed": True, "text": text, "note": ""}


def _apply(
    root: Path,
    workdir_root: Path | str,
    project_id: str,
    edits: list[Any],
) -> tuple[list[dict[str, Any]], dict[str, dict[str, Any]]]:
    """Применить правки агента через `ide.save_file` и запомнить «до» для отката."""
    steps: list[dict[str, Any]] = []
    before_map: dict[str, dict[str, Any]] = {}
    for raw in edits:
        raw_path = str(getattr(raw, "path", "") or "")
        rel = clean_relative_path(raw_path)
        summary = " ".join(str(getattr(raw, "summary", "") or "").split())[:200]
        content = str(getattr(raw, "content", "") or "")
        step: dict[str, Any] = {
            "path": rel or raw_path[:120], "status": "", "summary": summary, "note": "",
        }
        if not rel:
            step.update({"status": "rejected", "note": "нужен относительный путь файла продукта"})
            steps.append(step)
            continue
        base = _baseline(root, rel)
        if not base["ok"]:
            step.update({"status": "rejected", "note": base["note"]})
            steps.append(step)
            continue
        saved = ide.save_file(workdir_root, project_id, rel, content, run_checks=False)
        if not saved.get("ok"):
            note = str(saved.get("error") or "файл не записался")
            step.update({"status": "failed", "note": note})
            steps.append(step)
            continue
        if not saved.get("changed"):
            step.update({"status": "unchanged", "note": "содержимое не изменилось"})
            steps.append(step)
            continue
        before_map[rel] = base
        step.update({"status": "applied", "note": f"{saved.get('lines', 0)} строк"})
        steps.append(step)
    return steps, before_map


def _restore(
    root: Path,
    workdir_root: Path | str,
    project_id: str,
    before_map: Mapping[str, dict[str, Any]],
    steps: list[dict[str, Any]],
) -> list[str]:
    """Вернуть файлы как было: текст обратно, созданные агентом — удалить."""
    restored: list[str] = []
    for rel, base in before_map.items():
        if base.get("existed"):
            out = ide.save_file(
                workdir_root, project_id, rel, base.get("text", ""), run_checks=False,
            )
            if out.get("ok"):
                restored.append(rel)
            continue
        path = ide.resolve_file(root, rel)
        if path is not None and path.is_file():
            try:
                path.unlink()
                restored.append(rel)
            except OSError as exc:
                logger.warning("Агент: %s не удалился при откате: %s", rel, exc)
    for step in steps:
        if step.get("status") == "applied" and step.get("path") in restored:
            step["status"] = "rolled_back"
            step["note"] = "правка откатилась: проверки стали хуже"
    return restored


# --------------------------------------------------------------------- ход


def run(
    workdir_root: Path | str,
    project_id: str,
    message: str,
    llm: Any = None,
    *,
    provider: str | None = None,
    run_checks: bool = True,
    rollback: bool = True,
) -> dict[str, Any]:
    """Ход агента: задача словами → план → запись → проверки → откат при регрессии.

    Никогда не бросает: любой сбой (нет модели, нет проекта, пустая задача, плохой
    путь) возвращается честным статусом с причиной, а продукт остаётся целым.
    """
    ident = str(project_id or "")
    text = " ".join(str(message or "").split())[:2000]
    at = datetime.now(UTC).isoformat()
    payload: dict[str, Any] = {
        "project_id": ident, "ok": False, "status": "skipped", "message": text,
        "reply": "", "steps": [], "touched": [], "restored": [], "errors": [],
        "checks": {
            "ran": False,
            "before": {"errors": 0, "wiring": 0},
            "after": {"errors": 0, "wiring": 0},
            "new_errors": [], "new_wiring": [],
        },
        "note": "", "at": at,
    }
    root = ide.project_root(workdir_root, ident)
    if root is None:
        payload.update({"note": "нет такого проекта", "errors": [f"проект {ident} не найден"]})
        return payload
    if not text:
        payload.update({
            "note": "нужно сообщение: что изменить в продукте", "errors": ["пустая задача"],
        })
        return payload
    if llm is None:
        payload["note"] = "модель недоступна: агент без модели ничего не правит"
        return payload
    base_errors: set[str] = set()
    base_wiring: set[str] = set()
    if run_checks:
        base_errors, base_wiring = _check_sets(ide.check(workdir_root, ident))
    try:
        plan = llm.complete_json(
            agent_prompt(root, text), schema=AgentPlan, provider=provider, temperature=0.2,
        )
    except Exception as exc:  # noqa: BLE001 — сбой модели не должен ломать IDE
        logger.warning("Агент %s: модель не ответила: %s", ident, exc)
        reason = f"модель не ответила: {str(exc)[:300]}"
        payload.update({"status": "failed", "note": reason, "errors": [reason]})
        append_history(root, _stored(payload))
        return payload
    payload["reply"] = " ".join(str(getattr(plan, "reply", "") or "").split())[:MAX_REPLY_CHARS]
    edits = list(getattr(plan, "edits", None) or [])[:MAX_EDITS]
    steps, before_map = _apply(root, workdir_root, ident, edits)
    payload["steps"] = steps
    payload["touched"] = list(before_map)
    if not before_map:
        problems = [step for step in steps if step.get("status") in ("rejected", "failed")]
        payload["ok"] = not problems
        payload["status"] = "failed" if problems else "no_changes"
        payload["note"] = (
            "агент не смог применить правки" if problems else "правок нет: файлы не изменились"
        )
        payload["errors"] = [f"{step['path']}: {step.get('note', '')}" for step in problems]
        append_history(root, _stored(payload))
        return payload
    if not run_checks:
        payload.update({
            "ok": True, "status": "applied",
            "note": "проверки не запускались: правка применена без них",
        })
        append_history(root, _stored(payload))
        return payload
    after_errors, after_wiring = _check_sets(ide.check(workdir_root, ident, paths=list(before_map)))
    new_errors = sorted(after_errors - base_errors)
    new_wiring = sorted(after_wiring - base_wiring)
    payload["checks"] = {
        "ran": True,
        "before": {"errors": len(base_errors), "wiring": len(base_wiring)},
        "after": {"errors": len(after_errors), "wiring": len(after_wiring)},
        "new_errors": new_errors[:20],
        "new_wiring": new_wiring[:20],
    }
    problems = (new_errors + new_wiring)[:20]
    if problems and rollback:
        payload["restored"] = _restore(root, workdir_root, ident, before_map, steps)
        payload.update({
            "ok": False, "status": "rolled_back", "errors": problems,
            "note": "откат: после правки проверки стали хуже — файлы возвращены как были",
        })
        append_history(root, _stored(payload))
        logger.info("Агент %s: откат, замечаний %s", ident, len(problems))
        return payload
    payload.update({
        "ok": not problems,
        "status": "applied" if not problems else "failed",
        "errors": problems,
        "note": "" if not problems else "проверки хуже после правки, откат выключен",
    })
    append_history(root, _stored(payload))
    logger.info("Агент %s: %s", ident, as_line(payload))
    return payload


def as_line(payload: Mapping[str, Any]) -> str:
    """Короткая строка для лога и CLI: статус, правки, проверки, откат."""
    steps = payload.get("steps") or []
    applied = sum(1 for item in steps if item.get("status") == "applied")
    checks = payload.get("checks") or {}
    new = (checks.get("new_errors") or []) + (checks.get("new_wiring") or [])
    tail = f"новых замечаний: {len(new)}" if checks.get("ran") else "проверки не запускались"
    restored = payload.get("restored") or []
    back = f"; откат: {len(restored)} файл(ов)" if restored else ""
    return (
        f"агент: {payload.get('status', '?')} — правок {applied} из {len(steps)}; {tail}{back}"
    )


# -------------------------------------------------------------------- история


def history_path(root: Path | str) -> Path:
    """Файл истории ходов агента проекта."""
    return Path(root) / "state" / HISTORY_NAME


def _stored(payload: Mapping[str, Any]) -> dict[str, Any]:
    """Ход для истории: только сухое, без длинных текстов."""
    return {
        "at": payload.get("at", ""),
        "message": str(payload.get("message", ""))[:300],
        "status": payload.get("status", ""),
        "ok": bool(payload.get("ok")),
        "reply": str(payload.get("reply", ""))[:300],
        "touched": list(payload.get("touched") or [])[:MAX_EDITS],
        "steps": [
            {
                "path": item.get("path", ""), "status": item.get("status", ""),
                "note": str(item.get("note", ""))[:160],
            }
            for item in (payload.get("steps") or [])[:MAX_EDITS]
        ],
        "errors": [str(item)[:200] for item in (payload.get("errors") or [])[:10]],
    }


def load_history(root: Path | str, limit: int = MAX_HISTORY) -> list[dict[str, Any]]:
    """Прошлые ходы агента (свежие в конце); битый файл — пустая история."""
    try:
        data = json.loads(history_path(root).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return []
    turns = data.get("turns") if isinstance(data, dict) else data
    if not isinstance(turns, list):
        return []
    return [item for item in turns if isinstance(item, dict)][-limit:]


def append_history(root: Path | str, turn: dict[str, Any]) -> None:
    """Дописать ход агента в историю (без исключений: история — не повод падать)."""
    path = history_path(root)
    turns = load_history(root, limit=MAX_HISTORY)
    turns.append(turn)
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(
            json.dumps({"turns": turns}, ensure_ascii=False, indent=1), encoding="utf-8",
        )
    except OSError as exc:
        logger.warning("История агента %s не записана: %s", path, exc)


def history_payload(
    workdir_root: Path | str, project_id: str, *, limit: int = MAX_HISTORY,
) -> dict[str, Any]:
    """Снимок для SPA и CLI: что агент делал в проекте и что из этого вышло."""
    ident = str(project_id or "")
    root = ide.project_root(workdir_root, ident)
    turns = load_history(root, limit=limit) if root is not None else []
    last = turns[-1] if turns else {}
    return {
        "project_id": ident,
        "ready": root is not None,
        "statuses": list(STATUSES),
        "limit": MAX_EDITS,
        "turns": turns,
        "last_status": str(last.get("status") or ""),
    }
