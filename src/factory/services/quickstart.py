"""Быстрый старт (L69): один ввод → живой превью → авто-деплой.

Это «воронка вау»: владелец пишет идею своими словами, а фабрика ведёт забег
без ручных гейтов на идею и траты (доверенный профиль). Публикация, макет и
изменения продукта остаются человеку — политика их не пробивает (раздел 0в).

Почему это не `auto_approve_gates` (демо/тесты): тот флаг отключает
human-in-the-loop целиком и запрещён в prod. Доверенный профиль — осознанная
политика владельца («я нажал старт, значит идею и траты этого забега решаю
заранее»), и каждое такое решение пишется в аудит (`gate.trusted_auto_approved`).

Модуль держит три вещи, нужные и веб-слою, и тестам:

* описание доверенного профиля (`trusted_profile`) — что решается политикой, а
  что человеком;
* живой превью (`preview_entry`, `preview_asset`) — что из собранного продукта
  можно показать в браузере и по каким путям;
* авто-деплой (`auto_deploy`) — если продукт вышел в свет, деплой идёт сам, без
  ожидания кнопки; без токена хостинга — честный `skipped`, а не выдуманный URL.

С L86 к превью добавился черновик-обещание (`first_paint`): пока продукт не
собран, по тому же адресу показывается страница из слов идеи. Что показывать
сейчас, решает `preview_view` — настоящий продукт всегда главнее черновика.
"""

from __future__ import annotations

import logging
import re
from pathlib import Path
from typing import Any
from uuid import uuid4

from factory.services import first_paint
from factory.services.permissions import TRUSTED_ALWAYS_HUMAN, TRUSTED_AUTO_GATES

logger = logging.getLogger("factory.quickstart")

# Куда смотрим «вход» превью: сначала собранное приложение, потом макет.
# Порядок важен: как только появляется настоящий `index.html`, показываем его,
# а не макет.
PREVIEW_ENTRIES = (
    "index.html",
    "public/index.html",
    "dist/index.html",
    "frontend/dist/index.html",
    "frontend/index.html",
    "design-preview.html",
)

# Что можно отдавать в превью: только статика продукта. Служебные файлы
# фабрики (`state.json`, `release.json`, `*.py`, `.factory_patch.diff`) и любые
# `*.json`/`.env`/`.toml` в allowlist не входят — значит не отдаются никогда.
PREVIEW_EXTENSIONS = frozenset({
    ".html", ".htm", ".css", ".js", ".mjs", ".svg", ".png", ".jpg", ".jpeg",
    ".gif", ".webp", ".ico", ".woff", ".woff2", ".ttf", ".otf", ".eot",
    ".mp4", ".webm", ".map", ".txt", ".wasm",
})
PREVIEW_DENY_NAMES = frozenset({
    "state.json", "release.json", "figma.json", "design.json", "netlify.toml",
    "render.yaml", "Procfile", "requirements.txt", "README.md",
})
# Каталоги, которые в превью не нужны: зависимости, кеши тестов, миграции.
_PREVIEW_SKIP_DIRS = frozenset({"node_modules", "__pycache__", "migrations"})

# Идентификатор проекта: то же самое, что допускает API (`crypto-1`, `real-e2e_01`).
_SAFE_PROJECT_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,80}")

# Двери, которые доверенный профиль не открывает никогда (раздел 0в).
HUMAN_DECISION = (
    "Публикация и изменения продукта остаются человеку: доверенный профиль "
    "их не пробивает."
)


def trusted_profile(settings: Any) -> dict:
    """Что доверяем политике, а что остаётся человеку (витрина и аудит)."""
    return {
        "trusted_gates": bool(getattr(settings, "trusted_gates", False)),
        "auto": sorted(g.value for g in TRUSTED_AUTO_GATES),
        "human": sorted(g.value for g in TRUSTED_ALWAYS_HUMAN),
        "note": HUMAN_DECISION,
    }


def new_thread_id() -> str:
    """Идентификатор забега быстрого старта: `qs-<hex8>`."""
    return f"qs-{uuid4().hex[:8]}"


def preview_url(project_id: str) -> str:
    """Адрес живого превью в браузере."""
    return f"/preview/{project_id}/"


def preview_entry(workdir_root: Path | str, project_id: str) -> str:
    """Первый существующий «вход» превью (posix-путь) или пустая строка."""
    if not _SAFE_PROJECT_ID.fullmatch(project_id or ""):
        return ""
    root = Path(workdir_root) / project_id
    if not root.is_dir():
        return ""
    for rel in PREVIEW_ENTRIES:
        if (root / rel).is_file():
            return rel
    return ""


def preview_view(workdir_root: Path | str, project_id: str) -> dict[str, Any]:
    """Что сейчас показывать по адресу превью: продукт, черновик или ничего (L86).

    Порядок важен и он же — честность: настоящий продукт главнее черновика.
    Как только появился вход (`preview_entry`), обещание больше не показывают,
    даже если файл черновика ещё не успели снять.
    """
    entry = preview_entry(workdir_root, project_id)
    if entry:
        return {"kind": "product", "entry": entry, "url": preview_url(project_id)}
    if first_paint.has_draft(workdir_root, project_id):
        return {"kind": "draft", "entry": "", "url": preview_url(project_id)}
    return {"kind": "none", "entry": "", "url": ""}


def preview_asset(workdir_root: Path | str, project_id: str, rel: str) -> Path | None:
    """Файл превью, если он безопасен и это статика продукта. Иначе — None.

    Fail-closed: выход за каталог проекта (в том числе через `..` и симлинк),
    скрытые части пути, служебные имена и любое расширение вне allowlist — отказ.
    """
    if not _SAFE_PROJECT_ID.fullmatch(project_id or ""):
        return None
    base = Path(workdir_root) / project_id
    if not base.is_dir():
        return None
    root = base.resolve()
    wanted = (root / (rel or "")).resolve()
    try:
        parts = wanted.relative_to(root).parts
    except ValueError:
        return None
    if not parts or any(p.startswith(".") for p in parts):
        return None
    if any(p in _PREVIEW_SKIP_DIRS for p in parts):
        return None
    if wanted.name in PREVIEW_DENY_NAMES:
        return None
    if wanted.suffix.lower() not in PREVIEW_EXTENSIONS:
        return None
    if not wanted.is_file():
        return None
    return wanted


def released(state: dict) -> bool:
    """Вышел ли продукт в свет по вердикту `release_node` (`release.json`)."""
    block = (state or {}).get("release") or {}
    if not isinstance(block, dict):
        return False
    return bool(block.get("released"))


def has_hosting_token(settings: Any) -> bool:
    """Есть ли чем деплоить: Netlify, Vercel, Render или Hugging Face Spaces."""
    return bool(
        getattr(settings, "netlify_token", "")
        or getattr(settings, "vercel_token", "")
        or getattr(settings, "render_api_key", "")
        or getattr(settings, "hf_token", "")
    )


def auto_deploy(settings: Any, project_id: str, state: dict) -> dict:
    """Авто-деплой быстрого старта: продукт вышел в свет — деплой идёт сам.

    Без токена хостинга ничего не выдумываем: честный `skipped` с причиной
    (иначе владелец получил бы «опубликовано», которого нет).
    """
    if not released(state):
        return {"status": "skipped", "reason": "not_released"}
    if not has_hosting_token(settings):
        return {"status": "skipped", "reason": "no_hosting_token"}
    from factory.services.deployer import Deployer

    try:
        result = Deployer.from_settings(settings).deploy(project_id)
    except Exception as exc:  # noqa: BLE001 — деплой не должен ронять забег
        logger.warning("Авто-деплой %s не удался: %s", project_id, exc)
        return {"status": "failed", "reason": str(exc)[:300]}
    payload = result.as_dict()
    logger.info(
        "Авто-деплой %s: ok=%s platform=%s url=%s reason=%s",
        project_id, result.ok, result.platform, result.url or "-", result.reason or "-",
    )
    return {
        "status": "ok" if result.ok else "failed",
        "reason": result.reason,
        "url": result.url,
        "dry_run": result.dry_run,
        "deploy": payload,
    }
