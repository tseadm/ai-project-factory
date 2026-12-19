"""Хранилище обратной связи (Фаза 6B): feedback.jsonl в workdir проекта.

Формат — построчный JSON (append-only, удобно для вебхуков и ручного ввода).
Дедупликация по `feedback_id`, потреблённые записи исключаются из следующего
цикла по списку `exclude_ids` (он живёт в report), чтобы один и тот же отзыв
не порождал изменения продукта дважды.
"""

from __future__ import annotations

import logging
from pathlib import Path

from factory.domain.feedback import UserFeedback

logger = logging.getLogger("factory.services.feedback")

_POSITIVE = ("спасибо", "удобно", "нравится", "отлично", "супер", "love", "great",
             "awesome", "полезно", "быстро")
_NEGATIVE = ("баг", "ошибка", "сломал", "не работает", "ужасно", "медленно", "crash",
             "bug", "broken", "slow", "hate", "непонятно")


def estimate_sentiment(text: str) -> float:
    """Простейший детерминированный sentiment [-1..1] без LLM."""
    low = text.lower()
    pos = sum(1 for w in _POSITIVE if w in low)
    neg = sum(1 for w in _NEGATIVE if w in low)
    if pos == neg == 0:
        return 0.0
    return round((pos - neg) / max(pos + neg, 1), 4)


class FeedbackStore:
    """Append-only JSONL-хранилище отзывов по проекту."""

    def __init__(self, workdir: str | Path):
        self.workdir = Path(workdir)
        self.path = self.workdir / "feedback.jsonl"

    def add(
        self,
        text: str,
        *,
        source: str = "api",
        rating: int | None = None,
        category: str = "general",
    ) -> UserFeedback:
        item = UserFeedback(
            text=text,
            source=source,
            rating=rating,
            category=category,
            sentiment=estimate_sentiment(text),
        )
        self.workdir.mkdir(parents=True, exist_ok=True)
        with self.path.open("a", encoding="utf-8") as fh:
            fh.write(item.model_dump_json() + "\n")
        return item

    def load(self, exclude_ids: set[str] | None = None) -> list[UserFeedback]:
        """Прочитать отзывы, пропуская уже потреблённые и битые строки."""
        if not self.path.exists():
            return []
        exclude = exclude_ids or set()
        out: list[UserFeedback] = []
        seen: set[str] = set()
        for line in self.path.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if not line:
                continue
            try:
                item = UserFeedback.model_validate_json(line)
            except Exception as exc:  # noqa: BLE001 — одна битая строка не ломает всё
                logger.warning("Битая запись feedback.jsonl пропущена: %s", exc)
                continue
            if item.feedback_id in exclude or item.feedback_id in seen:
                continue
            seen.add(item.feedback_id)
            out.append(item)
        return out

    @staticmethod
    def average_sentiment(items: list[UserFeedback]) -> float:
        if not items:
            return 0.0
        return round(sum(i.sentiment for i in items) / len(items), 4)
