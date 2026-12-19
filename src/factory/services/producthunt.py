"""Публикация в Product Hunt (Фаза 4+).

Ограничение платформы: у Product Hunt API v2 нет mutation создания поста
(есть только чтение + webhook-подписки), поэтому «автопостинг» невозможен
по вине внешнего API, а не фабрики. Коннектор делает всё, что можно
автоматизировать, и оставляет владельцу ровно один ручной шаг:

1. детерминированно строит launch-пакет с валидацией лимитов PH
   (name ≤ 40, tagline ≤ 60, description ≤ 260, ≥ 1 тема);
2. пишет пакет рядом с проектом: `producthunt.json` + `producthunt.md`
   (текст для копипаста) — единственный источник правды для владельца;
3. проверяет токен реальным GraphQL-запросом `viewer` (если токен задан),
   чтобы владелец узнал о недействительном токене до запуска;
4. возвращает ссылку на форму `posts/new` с предзаполненными полями.

Fail-closed: `prepare()` вызывает `Gate.ensure_approved("publish:producthunt")`,
поэтому без APPROVED гейта PUBLIC_COMMUNICATION (и действия в `unlocks`)
публикация невозможна — ни через API, ни через пакет.
"""

from __future__ import annotations

import json
import logging
from datetime import UTC, datetime
from pathlib import Path
from urllib.parse import urlencode

import httpx
from pydantic import BaseModel, Field

from factory.domain.gate import Gate

logger = logging.getLogger("factory.services.producthunt")

# Лимиты Product Hunt (жёсткие: форма не принимает длиннее).
NAME_MAX = 40
TAGLINE_MAX = 60
DESCRIPTION_MAX = 260
MAKER_COMMENT_MAX = 1200

FORM_URL = "https://www.producthunt.com/posts/new"
# Запуск в 00:01 PST = 08:01 UTC: сутки голосования начинаются с этого момента.
LAUNCH_AT = "00:01 PST (08:01 UTC) — начало суток Product Hunt"

# Product Hunt: у типа Viewer единственное поле — user (проверено интроспекцией),
# поэтому id/name/username берутся через него.
VIEWER_QUERY = "{ viewer { user { id name username } } }"


class PHSubmission(BaseModel):
    """Launch-пакет поста Product Hunt (то, что владелец вставляет в форму)."""

    name: str
    tagline: str
    description: str
    url: str = ""
    topics: list[str] = Field(default_factory=list)
    maker_comment: str = ""
    launch_at: str = LAUNCH_AT
    ai_disclosure: bool = True

    def form_url(self) -> str:
        """Ссылка на форму с предзаполненными полями (то, что поддерживает PH)."""
        params = {"name": self.name, "tagline": self.tagline}
        if self.url:
            params["url"] = self.url
        return f"{FORM_URL}?{urlencode(params)}"


class ProductHuntPublisher:
    """Строит launch-пакет и проверяет токен. Постинг — шаг владельца."""

    def __init__(
        self,
        token: str = "",
        api_url: str = "https://api.producthunt.com/v2/api/graphql",
        timeout_seconds: float = 15.0,
    ):
        self.token = (token or "").strip()
        self.api_url = api_url or "https://api.producthunt.com/v2/api/graphql"
        self.timeout_seconds = timeout_seconds

    # ------------------------------------------------------------------ build

    def build(
        self,
        kit: dict,
        landing_url: str = "",
        topics: list[str] | None = None,
    ) -> PHSubmission:
        """Детерминированно собрать пакет из маркетингового комплекта.

        Ничего не выдумывает: только режет под лимиты PH и чистит пробелы.
        """
        name = _clip(kit.get("product_name") or kit.get("title") or "Продукт", NAME_MAX)
        tagline = _clip(kit.get("tagline") or "", TAGLINE_MAX)
        description = _clip(
            kit.get("producthunt_description") or kit.get("landing_subheadline") or tagline,
            DESCRIPTION_MAX,
        )
        maker_comment = _marker_comment(kit, name)
        return PHSubmission(
            name=name,
            tagline=tagline,
            description=description,
            url=(landing_url or "").strip(),
            topics=[t for t in (topics or []) if t],
            maker_comment=_clip(maker_comment, MAKER_COMMENT_MAX),
            ai_disclosure=True,
        )

    # ----------------------------------------------------------------- token

    def verify_token(self) -> dict:
        """Проверить токен запросом `viewer`. Ошибки изолированы (не роняют граф)."""
        if not self.token:
            return {
                "ok": False, "status": "no_token",
                "detail": "FACTORY_PRODUCTHUNT_TOKEN не задан",
            }
        try:
            with httpx.Client(timeout=self.timeout_seconds) as client:
                resp = client.post(
                    self.api_url,
                    json={"query": VIEWER_QUERY},
                    headers={
                        "Authorization": f"Bearer {self.token}",
                        "Content-Type": "application/json",
                    },
                )
        except httpx.HTTPError as exc:
            logger.warning("Product Hunt: проверка токена не удалась: %s", exc)
            return {"ok": False, "status": "network_error", "detail": str(exc)[:200]}
        if resp.status_code >= 400:
            logger.warning("Product Hunt: токен отклонён (%s)", resp.status_code)
            return {"ok": False, "status": "token_rejected", "detail": f"HTTP {resp.status_code}"}
        try:
            payload = resp.json()
        except ValueError:
            return {"ok": False, "status": "bad_response", "detail": "ответ не JSON"}
        username = _parse_viewer(payload)
        if not username:
            # GraphQL отвечает 200 и на ошибки авторизации — их надо разобрать.
            detail = _error_text(payload.get("errors")) or "viewer пуст"
            logger.warning("Product Hunt: токен не подтверждён: %s", detail)
            return {"ok": False, "status": "token_rejected", "detail": detail}
        return {"ok": True, "status": "token_verified", "detail": username}

    # ----------------------------------------------------------------- prepare

    def prepare(
        self,
        gate: Gate,
        project_id: str,
        workdir: Path,
        kit: dict,
        landing_url: str = "",
        topics: list[str] | None = None,
    ) -> dict:
        """Собрать пакет и записать его на диск. Требует APPROVED гейт."""
        # Единственная точка enforcement: тип гейта + статус/срок + unlocks.
        gate.ensure_approved("publish:producthunt")

        submission = self.build(kit, landing_url=landing_url, topics=topics)
        workdir = Path(workdir)
        workdir.mkdir(parents=True, exist_ok=True)
        json_path = workdir / "producthunt.json"
        md_path = workdir / "producthunt.md"
        json_path.write_text(
            json.dumps(
                {**submission.model_dump(), "gate_id": gate.gate_id, "project_id": project_id},
                indent=2,
                ensure_ascii=False,
            ),
            encoding="utf-8",
        )
        md_path.write_text(_render_markdown(submission, project_id, gate.gate_id), encoding="utf-8")

        token_state = self.verify_token()
        status = "token_verified" if token_state["ok"] else "manual_required"
        if token_state["status"] in ("token_rejected", "network_error", "bad_response"):
            status = "token_invalid"

        record = {
            "platform": "producthunt",
            "title": submission.name,
            "gate_id": gate.gate_id,
            "ai_disclosure": True,
            "published_at": datetime.now(UTC).isoformat(),
            # API v2 не умеет создавать пост: авто-публикации нет по определению.
            "dry_run": True,
            "external_id": "",
            "status": status,
            "launch_url": submission.form_url(),
            "package_json": str(json_path),
            "package_md": str(md_path),
            "token_check": token_state,
            "manual_step": "открыть launch_url, вставить текст из producthunt.md, Submit",
        }
        logger.info(
            "Product Hunt: launch-пакет проекта %s готов (%s), ручной шаг — Submit в форме",
            project_id, status,
        )
        return record


# --------------------------------------------------------------------------
# helpers
# --------------------------------------------------------------------------

def _parse_viewer(payload: dict) -> str:
    """username из ответа `viewer { user { username } }` (PH: Viewer -> user)."""
    data = (payload or {}).get("data") or {}
    user = ((data.get("viewer") or {}).get("user")) or {}
    return str(user.get("username") or user.get("name") or "")


def _error_text(errors: object) -> str:
    """Текст первой GraphQL-ошибки (у PH: error_description)."""
    if not errors:
        return ""
    first = errors[0] if isinstance(errors, list) else errors
    if isinstance(first, dict):
        return str(first.get("error_description") or first.get("message") or first)[:200]
    return str(first)[:200]


def _clip(value: object, limit: int) -> str:
    """Обрезать по лимиту PH, не разрывая слово и схлопнув пробелы."""
    text = " ".join(str(value or "").split())
    if len(text) <= limit:
        return text
    cut = text[:limit].rstrip()
    if " " in cut:
        cut = cut[: cut.rfind(" ")].rstrip()
    return cut or text[:limit]


def _marker_comment(kit: dict, name: str) -> str:
    """Первый комментарий мейкера: раскрытие ИИ + кто мы и зачем."""
    audience = _clip(kit.get("target_audience") or "", 120)
    tagline = _clip(kit.get("tagline") or "", TAGLINE_MAX).rstrip(".")
    parts = [f"Привет, Product Hunt! Мы — {name}."]
    if tagline:
        parts.append(f"{tagline}.")
    if audience:
        parts.append(f"Сделали для: {audience.rstrip('.')}.")
    parts.append("Первую версию собрал наш AI-агент — раскрываем это честно (AI disclosure).")
    parts.append("Будем рады фидбеку: что улучшить в первую очередь?")
    return " ".join(parts)


def _render_markdown(submission: PHSubmission, project_id: str, gate_id: str) -> str:
    topics = ", ".join(f"`{t}`" for t in submission.topics) or "— (выбрать 1–3 темы в форме)"
    return (
        f"# Product Hunt launch — {submission.name}\n\n"
        f"- Проект: `{project_id}`\n"
        f"- Гейт: `{gate_id}` (PUBLIC_COMMUNICATION, APPROVED)\n"
        f"- Рекомендуемый запуск: {submission.launch_at}\n"
        f"- Сайт: {submission.url or '— (указать URL лендинга)'}\n"
        f"- Темы: {topics}\n\n"
        f"## Name ({len(submission.name)}/{NAME_MAX})\n\n{submission.name}\n\n"
        f"## Tagline ({len(submission.tagline)}/{TAGLINE_MAX})\n\n{submission.tagline}\n\n"
        f"## Description ({len(submission.description)}/{DESCRIPTION_MAX})\n\n"
        f"{submission.description}\n\n"
        f"## Первый комментарий мейкера\n\n{submission.maker_comment}\n\n"
        "## Ручной шаг (API v2 не создаёт посты)\n\n"
        f"1. Открыть {submission.form_url()}\n"
        "2. Вставить поля выше, выбрать темы, добавить галерею.\n"
        "3. Submit — и только после этого пост существует.\n"
    )
