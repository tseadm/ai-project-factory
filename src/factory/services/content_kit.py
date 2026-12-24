"""Контент-кит релиза: тред для X, описание для TikTok и короткая ссылка (L62).

Витрина (L59) показывает продукт, кнопка «хочу такой же» (L60) ведёт в забег,
бейдж (L61) рекламирует фабрику в футере — но текст для площадок владелец всё
равно писал руками. Здесь он собирается детерминированно, из тех же фактов,
что уже лежат на диске (`showcase.json`, `release.json`, метрики aicon):

* **тред для X** — несколько твитов до 280 знаков: крючок, «как собрано»,
  призыв со ссылкой, ролик (если он уже опубликован);
* **описание для TikTok** — одна длинная подпись под вертикальный ролик;
* **короткая ссылка** `/r/<project_id>` (`?c=x|tiktok|…`) — её считает
  `services.clicks`, поэтому видно, какая площадка привела человека.

Ни одного выдуманного слова и ни одной выдуманной ссылки: нет адреса фабрики
(`FACTORY_PUBLIC_URL`) — короткой ссылки нет; продукт ещё не в свете — ссылки в
текстах нет вовсе, чтобы не вести людей в 404.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from urllib.parse import quote

from factory.services import branding, showcase
from factory.services.clicks import ClickStats

KIT_FILE = "content_kit.json"
SHORT_PATH = "/r"
MAX_TWEET_CHARS = 280
MAX_TIKTOK_CHARS = 2200
MAX_HASHTAGS = 5
MAX_TITLE_CHARS = 120
# Порядок площадок aicon: чей пост показываем в ките первым.
PROMO_PLATFORM_ORDER: tuple[str, ...] = ("tiktok", "instagram", "linkedin", "youtube", "x")

PROMISE = "Собрано одним забегом AI Factory: идея → код → тесты → релиз."
CALL_TO_ACTION = "Хочешь такой же продукт под свою идею? Фабрика соберёт его сама."
FIXED_TAGS: tuple[str, ...] = ("#aifactory", "#buildinpublic")
_STOP_WORDS = frozenset(
    {
        "the", "and", "for", "with", "that", "this", "from", "your", "you", "are",
        "not", "but", "pro", "app", "new", "all", "can", "its", "это", "как", "для",
    },
)


def _now() -> str:
    return datetime.now(UTC).isoformat(timespec="seconds")


def _one_line(value: Any, limit: int) -> str:
    """Однострочник: пробелы схлопнуты, длина ограничена."""
    text = " ".join(str(value or "").split())
    if len(text) <= limit:
        return text
    return text[: max(0, limit - 1)].rstrip() + "…"


def _fit(text: str, limit: int) -> str:
    """Обрезать готовый текст по лимиту площадки (многоточие вместо обрыва)."""
    clean = str(text or "").strip()
    if len(clean) <= limit:
        return clean
    return clean[: max(0, limit - 1)].rstrip() + "…"


def hashtags(*texts: Any, limit: int = MAX_HASHTAGS) -> tuple[str, ...]:
    """Хэштеги: латинские слова названия и описания плюс подпись фабрики."""
    blob = " ".join(str(t or "") for t in texts)
    words: list[str] = []
    for raw in re.findall(r"[A-Za-z][A-Za-z0-9]{2,}", blob):
        tag = raw.lower()
        if tag in _STOP_WORDS or tag in words:
            continue
        words.append(tag)
    room = max(0, int(limit) - len(FIXED_TAGS))
    out: list[str] = []
    for tag in [f"#{w}" for w in words[:room]] + list(FIXED_TAGS):
        if tag not in out:
            out.append(tag)
    return tuple(out[: max(0, int(limit))])


def short_link(project_id: str, factory_url: object = "") -> str:
    """Короткая ссылка релиза: `<фабрика>/r/<project_id>`. Пусто без адреса."""
    root = branding.base_url(factory_url)
    pid = str(project_id or "").strip()
    if not root or not showcase.valid_project_id(pid):
        return ""
    link = f"{root}{SHORT_PATH}/{quote(pid, safe='')}"
    return link if len(link) <= showcase.MAX_LINK_CHARS else ""


def channel_link(project_id: str, factory_url: object = "", channel: str = "") -> str:
    """Короткая ссылка с меткой площадки: `?c=x`, `?c=tiktok` (см. `clicks`)."""
    link = short_link(project_id, factory_url)
    if not link:
        return ""
    slug = re.sub(r"[^a-z0-9_-]+", "", str(channel or "").strip().lower())[:24]
    if not slug:
        return link
    return f"{link}?c={slug}"


def thread(
    title: Any,
    description: Any,
    *,
    url: str = "",
    short_link: str = "",
    promo_post: str = "",
    tags: tuple[str, ...] = (),
) -> tuple[str, ...]:
    """Тред для X: крючок → как собрано → призыв со ссылкой (→ ролик)."""
    head = _one_line(title, MAX_TITLE_CHARS)
    body = _one_line(description, showcase.DESCRIPTION_LIMIT)
    if not head and not body:
        return ()
    tweets = [_fit("\n\n".join(p for p in (head, body) if p), MAX_TWEET_CHARS)]
    tweets.append(_fit(PROMISE, MAX_TWEET_CHARS))
    link = showcase.safe_url(short_link) or showcase.safe_url(url)
    tweets.append(_fit(f"{CALL_TO_ACTION}\n{link}" if link else CALL_TO_ACTION, MAX_TWEET_CHARS))
    post = showcase.safe_url(promo_post)
    if post:
        tweets.append(_fit(f"Ролик о продукте: {post}", MAX_TWEET_CHARS))
    line = " ".join(t for t in tags if t)
    if line and len(tweets[-1]) + 1 + len(line) <= MAX_TWEET_CHARS:
        tweets[-1] = f"{tweets[-1]}\n{line}"
    return tuple(tweets)


def tiktok_caption(
    title: Any,
    description: Any,
    *,
    url: str = "",
    short_link: str = "",
    promo_post: str = "",
    tags: tuple[str, ...] = (),
) -> str:
    """Подпись под вертикальный ролик: одна длинная строка (лимит TikTok 2200)."""
    head = _one_line(title, MAX_TITLE_CHARS)
    body = _one_line(description, showcase.DESCRIPTION_LIMIT)
    if not head and not body:
        return ""
    link = showcase.safe_url(short_link) or showcase.safe_url(url)
    blocks = [head, body, f"{PROMISE} {CALL_TO_ACTION}", link, " ".join(t for t in tags if t)]
    post = showcase.safe_url(promo_post)
    if post:
        blocks.append(f"Ролик: {post}")
    return _fit("\n\n".join(b for b in blocks if b), MAX_TIKTOK_CHARS)


def promo_post_of(promo: Any) -> str:
    """Ссылка на уже опубликованный ролик из сводки aicon (`metrics_summary`)."""
    if not isinstance(promo, dict):
        return ""
    platforms = promo.get("platforms")
    if not isinstance(platforms, dict):
        return ""
    order = [
        *PROMO_PLATFORM_ORDER,
        *sorted(str(k) for k in platforms if k not in PROMO_PLATFORM_ORDER),
    ]
    for name in order:
        row = platforms.get(name)
        if not isinstance(row, dict):
            continue
        url = showcase.safe_url(row.get("url"))
        if url:
            return url
    return ""


@dataclass(frozen=True)
class Kit:
    """Контент-кит одного релиза: тексты и ссылки, готовые к копированию."""

    project_id: str
    title: str
    description: str = ""
    url: str = ""
    short_link: str = ""
    promo_post: str = ""
    hashtags: tuple[str, ...] = ()
    thread: tuple[str, ...] = ()
    tiktok: str = ""
    public: bool = False
    built_at: str = ""

    def as_dict(self) -> dict[str, Any]:
        return {
            "project_id": self.project_id,
            "title": self.title,
            "description": self.description,
            "url": self.url,
            "short_link": self.short_link,
            "promo_post": self.promo_post,
            "hashtags": list(self.hashtags),
            "thread": list(self.thread),
            "tiktok": self.tiktok,
            "public": self.public,
            "built_at": self.built_at or _now(),
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> Kit:
        return cls(
            project_id=str(data.get("project_id") or ""),
            title=_one_line(data.get("title"), MAX_TITLE_CHARS),
            description=_one_line(data.get("description"), showcase.DESCRIPTION_LIMIT),
            url=showcase.safe_url(data.get("url")),
            short_link=showcase.safe_url(data.get("short_link")),
            promo_post=showcase.safe_url(data.get("promo_post")),
            hashtags=tuple(str(t) for t in (data.get("hashtags") or [])),
            thread=tuple(str(t) for t in (data.get("thread") or [])),
            tiktok=str(data.get("tiktok") or ""),
            public=bool(data.get("public")),
            built_at=str(data.get("built_at") or ""),
        )

    def as_text(self, clicks: ClickStats | None = None) -> str:
        """Кит для человека: копируется в X и TikTok как есть."""
        lines: list[str] = [f"Контент-кит: {self.title}", f"Проект: {self.project_id}"]
        if self.url:
            lines.append(f"Живой адрес: {self.url}")
        if self.short_link:
            lines.append(f"Короткая ссылка: {self.short_link}")
        else:
            lines.append("Короткая ссылка: — (продукт ещё не в свете или адрес фабрики не задан)")
        if clicks is not None:
            lines.append(f"Переходы: {clicks.as_line()}")
        if self.promo_post:
            lines.append(f"Ролик: {self.promo_post}")
        lines.append("")
        lines.append(f"Тред для X ({len(self.thread)} твита, до {MAX_TWEET_CHARS} знаков):")
        for index, tweet in enumerate(self.thread, start=1):
            lines.append(f"{index}/ {tweet}")
            lines.append("")
        lines.append("Описание для TikTok:")
        lines.append(self.tiktok)
        lines.append("")
        lines.append("Хэштеги: " + " ".join(self.hashtags))
        return "\n".join(lines)


def kit_path(project_dir: Path | str) -> Path:
    return Path(project_dir) / KIT_FILE


def build(
    project_dir: Path | str,
    project_id: str,
    *,
    factory_url: object = "",
    promo: Any = None,
    channel: str = "",
) -> Kit | None:
    """Кит из фактов на диске: `showcase.json` / `release.json` / `pitch.json`."""
    pid = str(project_id or "").strip()
    if not showcase.valid_project_id(pid):
        return None
    card = showcase.read_card(project_dir)
    if card is None:
        return None
    public = showcase.is_public(card)
    link = channel_link(pid, factory_url, channel) if public else ""
    post = promo_post_of(promo)
    tags = hashtags(card.title, card.description, pid)
    live = card.live_url if public else ""
    return Kit(
        project_id=pid,
        title=card.title,
        description=card.description,
        url=live,
        short_link=link,
        promo_post=post,
        hashtags=tags,
        thread=thread(
            card.title, card.description, url=live, short_link=link, promo_post=post, tags=tags,
        ),
        tiktok=tiktok_caption(
            card.title, card.description, url=live, short_link=link, promo_post=post, tags=tags,
        ),
        public=public,
        built_at=_now(),
    )


def write_kit(project_dir: Path | str, kit: Kit) -> Path:
    """Записать кит в `content_kit.json` проекта."""
    path = kit_path(project_dir)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(kit.as_dict(), ensure_ascii=False, indent=2), encoding="utf-8")
    return path


def read_kit(project_dir: Path | str) -> Kit | None:
    """Кит с диска (нет файла или битый JSON -> None)."""
    try:
        data = json.loads(kit_path(project_dir).read_text(encoding="utf-8"))
    except Exception:  # noqa: BLE001 — нет файла/битый JSON не повод падать
        return None
    if not isinstance(data, dict) or not data:
        return None
    return Kit.from_dict(data)


def kit_line(kit: Kit, clicks: ClickStats | None = None) -> str:
    """Одна строка для отчёта и логов."""
    parts = [
        f"кит {kit.project_id}: тред {len(kit.thread)} твита",
        f"TikTok {len(kit.tiktok)} знаков",
        f"ссылка {kit.short_link}" if kit.short_link else "ссылки нет (не в свете)",
    ]
    if clicks is not None:
        parts.append(clicks.as_line())
    return ", ".join(parts)
