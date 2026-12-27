"""Чат-правки продукта (L82): слово владельца → дифф → живой превью → деплой.

Конвейер собирает продукт один раз. Дальше владелец хочет не «пересобрать всё
заново», а сказать словами: «сделай кнопку синей», «добавь фильтр по статусу» —
и увидеть результат в превью через секунды. Это и есть интерактивная петля, без
которой фабрика — генератор одного выстрела.

Модуль держит четыре шага петли, и каждый проверяется отдельно:

* контекст (`product_files`, `context_block`, `chat_prompt`) — что модель видит
  из продукта: только текста по allowlist, без `state.json`, `.git`, `node_modules`;
* правка (`ChatPlan`, `build_diff`, `apply_edits`) — модель возвращает файлы
  целиком, мы считаем unified-дифф, пишем с «до-снимком» в `state/chat-backup/`
  и отбрасываем то, что трогать нельзя (служебные файлы, бинарники, выход за
  каталог проекта);
* проверка (`run_checks`) — `code_validation` по изменённым файлам и сверка
  связности `dom_wiring` (L80/L81): правка, которая ломает селектор, видна
  сразу, а не после деплоя;
* деплой (`deploy_now`) — тот же `Deployer`, что у `factory deploy`, но только
  по флагу и только при наличии токена хостинга; иначе честный `skipped`.

История — `state/chat.json` (`.json` в превью не отдаётся: allowlist его не
пускает). Откат последней правки — `revert_last()` по «до-снимку».
"""

from __future__ import annotations

import difflib
import json
import logging
from collections.abc import Iterable
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from pydantic import BaseModel, Field

from factory.services import api_wiring, import_audit, quickstart
from factory.services.code_validation import validate_text
from factory.services.dom_wiring import check_wiring
from factory.services.file_plan import clean_relative_path

logger = logging.getLogger("factory.chat_edit")

#: Файл истории правок внутри каталога проекта (`state/chat.json`).
CHAT_HISTORY_NAME = "chat.json"
#: Каталог «до-снимков» для отката.
BACKUP_DIR = "chat-backup"

#: Сколько файлов продукта показать модели и сколько символов на файл.
MAX_FILES_READ = 24
MAX_FILE_CHARS = 6000
MAX_CONTEXT_CHARS = 24_000
#: Больше восьми правок за один ход — это уже переписывание продукта, не правка.
MAX_EDITS = 8
MAX_REPLY_CHARS = 1200
#: Сколько ходов истории держим в `state/chat.json`.
MAX_HISTORY = 20
#: Дифф в истории не раздуваем: он для человека, а не для доказательства.
MAX_STORED_DIFF = 4000

#: Что правим словами: только текст продукта. Бинарники и `.json` — нет.
_TEXT_SUFFIXES = frozenset({".html", ".htm", ".css", ".js", ".mjs", ".svg", ".txt"})
#: Код продукта (L93): бэкенд открыт для правок, но только с проверками —
#: синтаксис, отсутствующие имена импортов и связность «скрипт ↔ API».
_PY_SUFFIXES = frozenset({".py"})
#: Всё, что вообще можно править: фронт и код бэкенда.
_EDITABLE_SUFFIXES = _TEXT_SUFFIXES | _PY_SUFFIXES
#: Каталоги, в которые правка не заходит (зависимости, кеши, служебное).
_SKIP_DIRS = frozenset({
    "node_modules", "__pycache__", "migrations", ".git", "state",
    "venv", "env", "dist", "build",
})


class FileEdit(BaseModel):
    """Один файл после правки: путь и новое содержимое целиком."""

    path: str = ""
    content: str = ""
    delete: bool = False
    summary: str = ""


class ChatPlan(BaseModel):
    """Ответ модели на слово владельца: что сказать и какие файлы переписать."""

    reply: str = ""
    edits: list[FileEdit] = Field(default_factory=list)


class Change(BaseModel):
    """Что случилось с одним файлом после правки."""

    path: str = ""
    action: str = "unchanged"  # created | updated | deleted | unchanged | rejected
    added: int = 0
    removed: int = 0
    summary: str = ""
    reason: str = ""
    diff: str = ""


class ChatResult(BaseModel):
    """Итог одного хода петли «слово → дифф → превью → деплой»."""

    ok: bool = False
    project_id: str = ""
    message: str = ""
    reply: str = ""
    changes: list[Change] = Field(default_factory=list)
    changed: list[str] = Field(default_factory=list)
    errors: list[str] = Field(default_factory=list)
    wiring: list[str] = Field(default_factory=list)
    entry: str = ""
    preview_url: str = ""
    deploy: dict = Field(default_factory=dict)
    backup: str = ""
    at: str = ""

    def as_line(self) -> str:
        """Короткая строка для лога и отчёта."""
        files = ", ".join(self.changed) or "нет изменений"
        extra = []
        if self.errors:
            extra.append(f"ошибок: {len(self.errors)}")
        if self.wiring:
            extra.append(f"связность: {len(self.wiring)}")
        status = (self.deploy or {}).get("status") or "-"
        return f"правка {self.project_id}: {files} · деплой {status}" + (
            f" · {' · '.join(extra)}" if extra else ""
        )


# --------------------------------------------------------------------- контекст


def _read(path: Path, limit: int = 0) -> str:
    """Текст файла (пустая строка, если не читается)."""
    try:
        text = path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return ""
    if limit and len(text) > limit:
        return text[:limit]
    return text


def is_editable(rel: str) -> bool:
    """Можно ли править этот путь: статика и код продукта, без служебного.

    С L93 под правки попадает и Python-код бэкенда (`app/db.py`, роуты) —
    за него отвечают проверки `run_checks`: синтаксис, имена импортов и
    связность вызовов API с роутами.
    """
    parts = [p for p in str(rel or "").replace("\\", "/").split("/") if p]
    if not parts or any(p.startswith(".") for p in parts):
        return False
    if any(p in _SKIP_DIRS for p in parts):
        return False
    if parts[-1] in quickstart.PREVIEW_DENY_NAMES:
        return False
    return Path(parts[-1]).suffix.lower() in _EDITABLE_SUFFIXES


def product_files(workdir: Path | str, limit: int = MAX_FILES_READ) -> list[str]:
    """Файлы продукта, которые имеет смысл показать модели (вход превью — первым)."""
    root = Path(workdir)
    if not root.is_dir():
        return []
    out: list[str] = []
    try:
        for path in sorted(root.rglob("*")):
            rel = path.relative_to(root)
            if not path.is_file() or not is_editable(rel.as_posix()):
                continue
            out.append(rel.as_posix())
    except OSError:  # noqa: PERF203 — обход каталога: сбой чтения не должен ронять ход
        return out
    out.sort(key=lambda r: (0 if Path(r).name == "index.html" else 1, len(r), r))
    return out[:limit]


def context_block(
    workdir: Path | str, files: Iterable[str] | None = None, *, max_chars: int = MAX_CONTEXT_CHARS,
) -> str:
    """Текущее содержимое продукта для промпта (обрезано по объёму, честно)."""
    root = Path(workdir)
    names = list(files) if files is not None else product_files(root)
    parts: list[str] = []
    used = 0
    for rel in names:
        text = _read(root / rel, MAX_FILE_CHARS)
        if not text:
            continue
        block = f"### {rel}\n```\n{text}\n```"
        if used + len(block) > max_chars:
            parts.append(f"### {rel}\n(не помещается в контекст — правь по смыслу)")
            continue
        parts.append(block)
        used += len(block)
    return "\n\n".join(parts)


def chat_prompt(workdir: Path | str, message: str, *, files: Iterable[str] | None = None) -> str:
    """Промпт правки продукта словами владельца.

    Модель обязана вернуть файлы целиком (не патчи): так правка не зависит от
    точности контекстных строк, а дифф мы считаем сами — он и показывается
    человеку. Пустой `edits` — законный ответ: «менять нечего».
    """
    context = context_block(workdir, files)
    return (
        "Правка продукта словами (чат-правка).\n"
        "Продукт уже собран и открыт в превью. Владелец просит изменить его — "
        "верни JSON строго по схеме: {\"reply\": \"...\", \"edits\": [{\"path\": \"...\", "
        "\"content\": \"...\", \"delete\": false, \"summary\": \"...\"}]}.\n\n"
        "Правила:\n"
        "1. `content` — ПОЛНОЕ новое содержимое файла, не патч и не фрагмент.\n"
        "2. Меняй только то, что просили; остальные строки файла сохраняй как были.\n"
        "3. Не ломай id и классы, на которые опираются JS и CSS продукта: сверка "
        "связности выполняется сразу после правки.\n"
        "4. Можно создать новый файл, указав путь; удалить файл — `delete: true`.\n"
        "5. Нельзя трогать служебные файлы (`state.json`, `netlify.toml`, `.git`).\n"
        "6. Если по просьбе менять нечего — верни `edits: []` и объясни в `reply`.\n"
        "7. `reply` — одна-две фразы на языке владельца: что именно изменено.\n\n"
        f"Просьба владельца:\n{message}\n\n"
        f"Файлы продукта сейчас:\n{context or '(файлов нет)'}\n"
    )


# ----------------------------------------------------------------------- правки


def build_diff(path: str, before: str, after: str) -> str:
    """Unified-дифф одного файла (пустая строка, если содержимое не изменилось)."""
    if before == after:
        return ""
    lines = difflib.unified_diff(
        before.splitlines(),
        after.splitlines(),
        fromfile=f"a/{path}",
        tofile=f"b/{path}",
        lineterm="",
    )
    return "\n".join(lines)


def _count(diff: str, sign: str) -> int:
    return sum(
        1
        for line in diff.splitlines()
        if line.startswith(sign) and not line.startswith(f"{sign}{sign}{sign}")
    )


def _backup_manifest(root: Path, stamp: str) -> Path:
    return root / "state" / BACKUP_DIR / stamp / "manifest.json"


def _write_backup(root: Path, stamp: str, snapshot: list[dict]) -> str:
    """«До-снимок» хода: чем откатывать, если правка не понравилась."""
    if not stamp or not snapshot:
        return ""
    path = _backup_manifest(root, stamp)
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = {"stamp": stamp, "at": datetime.now(UTC).isoformat(), "files": snapshot}
    path.write_text(json.dumps(payload, ensure_ascii=False, indent=1), encoding="utf-8")
    return f"state/{BACKUP_DIR}/{stamp}"


def apply_edits(
    workdir: Path | str, edits: Iterable[Any], *, stamp: str = "",
) -> tuple[list[Change], str]:
    """Применить правки модели: проверка пути, бэкап, запись, дифф.

    Возвращает изменения по файлам и путь «до-снимка» (пусто, если писать было
    нечего). Непригодные пути и служебные файлы не правятся — они попадают в
    отчёт как `rejected` с причиной, а не молча.
    """
    root = Path(workdir)
    changes: list[Change] = []
    snapshot: list[dict] = []
    for raw_edit in list(edits)[: MAX_EDITS * 2]:
        raw_path = str(getattr(raw_edit, "path", "") or "")
        summary = " ".join(str(getattr(raw_edit, "summary", "") or "").split())[:200]
        rel = clean_relative_path(raw_path)
        if not rel or not is_editable(rel):
            changes.append(Change(
                path=raw_path[:160], action="rejected", summary=summary,
                reason="файл вне статики продукта (служебный, бинарный или путь наружу)",
            ))
            continue
        target = root / rel
        before = _read(target) if target.is_file() else ""
        if bool(getattr(raw_edit, "delete", False)):
            if not target.is_file():
                changes.append(Change(
                    path=rel, action="rejected", summary=summary, reason="файла нет",
                ))
                continue
            snapshot.append({"path": rel, "action": "deleted", "before": before})
            target.unlink()
            changes.append(Change(
                path=rel, action="deleted", removed=len(before.splitlines()), summary=summary,
            ))
            continue
        after = str(getattr(raw_edit, "content", "") or "")
        if after == before:
            changes.append(Change(path=rel, action="unchanged", summary=summary))
            continue
        snapshot.append({"path": rel, "action": "updated", "before": before or None})
        try:
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(after, encoding="utf-8")
        except OSError as exc:
            changes.append(Change(
                path=rel, action="rejected", summary=summary, reason=f"запись не удалась: {exc}",
            ))
            continue
        diff = build_diff(rel, before, after)
        changes.append(Change(
            path=rel, action="updated" if before else "created",
            added=_count(diff, "+"), removed=_count(diff, "-"),
            summary=summary, diff=diff,
        ))
    return changes, _write_backup(root, stamp, snapshot)


def run_checks(workdir: Path | str, paths: Iterable[str]) -> tuple[list[str], list[str]]:
    """Проверки сразу после правки: формат, имена импортов и связность.

    Это тот же набор, что у верификатора (L80/L81/L93), только здесь он ловит
    ошибку в момент правки, а не через десять минут на вердикте: разметка и
    скрипты сверяются по id и селекторам, Python-код — по именам импортов, а
    вызовы `fetch("/api/…")` — по роутам бэкенда.
    """
    root = Path(workdir)
    rels = [str(rel) for rel in paths]
    errors: list[str] = []
    for rel in rels:
        path = root / rel
        if not path.is_file():
            continue
        errors.extend(f"{rel}: {err}" for err in validate_text(rel, _read(path)))
    py_paths = {rel for rel in rels if Path(rel).suffix.lower() in _PY_SUFFIXES}
    if py_paths:
        for gap in import_audit.missing_imports(root):
            if gap.split(" -> ", 1)[0] in py_paths:
                errors.append(gap)
    report = check_wiring(root)
    wiring = [f"id без разметки: {name}" for name in sorted(report.missing)[:10]]
    wiring.extend(
        f"селектор без разметки: {name}" for name in sorted(report.selectors_missing)[:10]
    )
    wiring.extend(f"битая ссылка на файл: {name}" for name in sorted(report.broken)[:10])
    wiring.extend(api_wiring.as_lines(api_wiring.check_api_wiring(root)))
    return errors, wiring


def revert_last(workdir: Path | str) -> dict:
    """Откатить последнюю правку по «до-снимку» (один ход за один вызов)."""
    root = Path(workdir)
    base = root / "state" / BACKUP_DIR
    if not base.is_dir():
        return {"ok": False, "reason": "no_backup", "restored": []}
    stamps = sorted(p for p in base.iterdir() if p.is_dir())
    for stamp_dir in reversed(stamps):
        manifest = _load_json(stamp_dir / "manifest.json")
        if not isinstance(manifest, dict):
            continue
        restored: list[str] = []
        for item in manifest.get("files") or []:
            rel = clean_relative_path(str((item or {}).get("path") or ""))
            if not rel or not is_editable(rel):
                continue
            target = root / rel
            before = (item or {}).get("before")
            try:
                if before is None:
                    if target.is_file():
                        target.unlink()
                else:
                    target.parent.mkdir(parents=True, exist_ok=True)
                    target.write_text(str(before), encoding="utf-8")
            except OSError as exc:  # noqa: PERF203 — один сбой не отменяет остальные файлы
                logger.warning("Откат %s не удался: %s", rel, exc)
                continue
            restored.append(rel)
        if restored:
            # Снимок израсходован: следующий откат вернёт предыдущий ход.
            try:
                (stamp_dir / "manifest.json").unlink()
            except OSError:
                logger.warning("Не удалось погасить снимок %s", stamp_dir.name)
        return {"ok": bool(restored), "stamp": stamp_dir.name, "restored": restored}
    return {"ok": False, "reason": "no_backup", "restored": []}


# ------------------------------------------------------------------------ деплой


def deploy_now(settings: Any, project_id: str) -> dict:
    """Деплой после правки: только по флагу и только с токеном хостинга.

    Без токена — честный `skipped`, а не выдуманный адрес: «опубликовано» без
    публикации хуже, чем честное «некуда».
    """
    if not quickstart.has_hosting_token(settings):
        return {"status": "skipped", "reason": "no_hosting_token"}
    from factory.services.deployer import Deployer

    try:
        result = Deployer.from_settings(settings).deploy(project_id)
    except Exception as exc:  # noqa: BLE001 — деплой не должен ронять ход правки
        logger.warning("Деплой после правки %s не удался: %s", project_id, exc)
        return {"status": "failed", "reason": str(exc)[:300]}
    logger.info(
        "Деплой после правки %s: ok=%s url=%s", project_id, result.ok, result.url or "-",
    )
    return {
        "status": "ok" if result.ok else "failed",
        "reason": result.reason,
        "url": result.url,
        "dry_run": result.dry_run,
    }


# ----------------------------------------------------------------------- история


def _load_json(path: Path) -> Any:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None


def history_path(workdir: Path | str) -> Path:
    """Файл истории правок проекта."""
    return Path(workdir) / "state" / CHAT_HISTORY_NAME


def load_history(workdir: Path | str, limit: int = MAX_HISTORY) -> list[dict]:
    """Прошлые ходы правок (свежие в конце); битый файл — пустая история."""
    data = _load_json(history_path(workdir))
    turns = data.get("turns") if isinstance(data, dict) else data
    if not isinstance(turns, list):
        return []
    return [t for t in turns if isinstance(t, dict)][-limit:]


def _stored_turn(result: ChatResult) -> dict:
    """Ход для истории: диффы подрезаны, лишнего не храним."""
    turn = result.model_dump()
    for change in turn.get("changes") or []:
        diff = str(change.get("diff") or "")
        change["diff"] = diff[:MAX_STORED_DIFF] + ("\n… (обрезано)" if len(diff) > MAX_STORED_DIFF
                                                   else "")
    return turn


def append_history(workdir: Path | str, turn: dict) -> None:
    """Дописать ход в историю (без исключений: история — не причина падать)."""
    path = history_path(workdir)
    turns = load_history(workdir, limit=MAX_HISTORY)
    turns.append(turn)
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(
            json.dumps({"turns": turns}, ensure_ascii=False, indent=1), encoding="utf-8",
        )
    except OSError as exc:
        logger.warning("История правок %s не записана: %s", path, exc)


# ------------------------------------------------------------------------- ход


def chat_edit(
    workdir_root: Path | str,
    project_id: str,
    message: str,
    llm: Any,
    *,
    settings: Any = None,
    deploy: bool = False,
    provider: str | None = None,
) -> ChatResult:
    """Один ход петли: слово владельца → правки файлов → проверки → превью/деплой.

    Продукт уже собран, поэтому модель получает его файлы и возвращает их новые
    версии целиком. Мы считаем дифф, пишем с «до-снимком», прогоняем проверки
    (формат + связность JS и разметки) и отдаём адрес превью: он открывается
    сразу, без пересборки конвейера. Деплой — только по флагу.

    Ошибку модели не глотаем молча: она возвращается как `ok=false` с причиной,
    а продукт остаётся ровно таким, каким был.
    """
    text = " ".join(str(message or "").split())
    if not text:
        raise ValueError("нужно сообщение: что изменить в продукте")
    root = Path(workdir_root) / project_id
    preview_url = quickstart.preview_url(project_id) if project_id else ""
    at = datetime.now(UTC).isoformat()
    if not root.is_dir():
        return ChatResult(
            ok=False, project_id=project_id, message=text, preview_url="",
            errors=[f"проект {project_id} не найден в workdir_root"], at=at,
        )
    prompt = chat_prompt(root, text)
    try:
        plan = llm.complete_json(prompt, schema=ChatPlan, provider=provider, temperature=0.2)
    except Exception as exc:  # noqa: BLE001 — сбой модели не должен ломать продукт
        logger.warning("Правка %s: модель не ответила: %s", project_id, exc)
        return ChatResult(
            ok=False, project_id=project_id, message=text, preview_url=preview_url,
            errors=[f"модель не ответила: {str(exc)[:300]}"], at=at,
        )
    reply = " ".join(str(getattr(plan, "reply", "") or "").split())[:MAX_REPLY_CHARS]
    edits = list(getattr(plan, "edits", None) or [])[:MAX_EDITS]
    # Метка с микросекундами: два хода в одну секунду не должны перетереть
    # «до-снимок» друг друга — иначе откат вернёт не тот ход.
    stamp = datetime.now(UTC).strftime("%Y%m%d-%H%M%S-%f")
    changes, backup = apply_edits(root, edits, stamp=stamp)
    touched = [c.path for c in changes if c.action in ("created", "updated", "deleted")]
    errors, wiring = run_checks(root, touched)
    if deploy and touched:
        deploy_payload = deploy_now(settings, project_id)
    elif deploy:
        deploy_payload = {"status": "skipped", "reason": "no_changes"}
    else:
        deploy_payload = {"status": "skipped", "reason": "not_requested"}
    entry = quickstart.preview_entry(workdir_root, project_id)
    result = ChatResult(
        ok=not errors, project_id=project_id, message=text, reply=reply,
        changes=changes, changed=touched, errors=errors, wiring=wiring,
        entry=entry, preview_url=preview_url if entry else "", deploy=deploy_payload,
        backup=backup, at=at,
    )
    append_history(root, _stored_turn(result))
    logger.info("%s", result.as_line())
    return result


def history_payload(workdir_root: Path | str, project_id: str, *, limit: int = MAX_HISTORY) -> dict:
    """Снимок для SPA: готов ли превью и что уже правили."""
    root = Path(workdir_root) / project_id
    entry = quickstart.preview_entry(workdir_root, project_id)
    return {
        "project_id": project_id,
        "ready": bool(entry),
        "entry": entry,
        "preview_url": quickstart.preview_url(project_id) if entry else "",
        "turns": load_history(root, limit=limit),
    }
