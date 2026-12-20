"""Окно наблюдения после запуска продукта (L23).

Инцидент real-10: продукт задеплоен только что, метрики dau=0, conversion=0,
mrr=10.0 — и LLM-интерпретатор отчёта рекомендовал «kill» с уверенностью 0.85.
Причина не в модели, а в отсутствии контекста: у рекомендации не было окна
наблюдения, то есть срока, за который цифры вообще успели бы появиться.

Здесь окно считается детерминированно (по маркеру первого запуска в каталоге
проекта), а вердикт LLM ограничивается предохранителем: пока окно не набрано,
«kill» понижается до «continue» с явной пометкой и низкой уверенностью.
Модель по-прежнему интерпретирует цифры — она просто не может закрыть проект,
которому неоткуда набрать статистику.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path

logger = logging.getLogger("factory.services.observation")

# Сколько дней продукт должен прожить после запуска, прежде чем метрики
# (dau/conversion/mrr) вообще можно считать основанием для решения kill.
MIN_OBSERVATION_DAYS = 7
# Файл-маркер первого запуска в каталоге проекта (не перезаписывается деплоями).
LAUNCH_MARKER = ".factory_launched_at"
# Уверенность, выше которой предохранитель не пропускает «kill» вне окна.
GUARDED_CONFIDENCE_CAP = 0.2


@dataclass(frozen=True)
class ObservationWindow:
    """Сколько дней проект живёт после запуска и хватает ли этого для вывода."""

    days_live: int | None = None
    min_days: int = MIN_OBSERVATION_DAYS
    launched_at: str = ""

    @property
    def mature(self) -> bool:
        """Окно набрано: метрики успели бы что-то показать.

        Отсутствие маркера запуска считается НЕзрелым окном: без даты запуска
        нельзя утверждать, что нули — это приговор, а не первый час работы.
        """
        return self.days_live is not None and self.days_live >= self.min_days

    @property
    def days_left(self) -> int:
        """Сколько дней наблюдения ещё осталось (0 — окно набрано)."""
        if self.days_live is None:
            return self.min_days
        return max(0, self.min_days - self.days_live)

    def as_dict(self) -> dict:
        return {
            "days_live": self.days_live,
            "min_days": self.min_days,
            "mature": self.mature,
            "days_left": self.days_left,
            "launched_at": self.launched_at,
        }

    def as_line(self) -> str:
        if self.days_live is None:
            return (
                f"окно наблюдения не подтверждено (дата запуска неизвестна, "
                f"нужно {self.min_days} дн.)"
            )
        if self.mature:
            return f"{self.days_live} дн. после запуска — окно наблюдения набрано"
        return (
            f"{self.days_live} дн. после запуска из {self.min_days} — окно наблюдения "
            f"не набрано, осталось {self.days_left} дн."
        )


def _parse(value: str | None) -> datetime | None:
    """Разобрать ISO-дату из state/маркера. Мусор -> None (не падаем)."""
    if not value:
        return None
    try:
        parsed = datetime.fromisoformat(str(value).strip().replace("Z", "+00:00"))
    except ValueError:
        return None
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=UTC)


def observe(
    launched_at: str | None,
    now: datetime | None = None,
    min_days: int = MIN_OBSERVATION_DAYS,
) -> ObservationWindow:
    """Чистая функция окна наблюдения (без файловой системы) — для тестов."""
    start = _parse(launched_at)
    if start is None:
        return ObservationWindow(days_live=None, min_days=min_days)
    current = now or datetime.now(UTC)
    days = max(0, (current - start).days)
    return ObservationWindow(days_live=days, min_days=min_days, launched_at=str(launched_at))


def read_launch(project_dir: str | Path) -> str | None:
    """Дата первого запуска проекта (None — маркера ещё нет)."""
    marker = Path(project_dir) / LAUNCH_MARKER
    try:
        if marker.is_file():
            return marker.read_text(encoding="utf-8").strip() or None
    except OSError as exc:  # pragma: no cover - защита от прав/ФС
        logger.warning("маркер запуска не прочитан (%s): %s", marker, exc)
    return None


def mark_launch(
    project_dir: str | Path,
    launched_at: str | None = None,
    now: datetime | None = None,
) -> str:
    """Зафиксировать первый запуск проекта. Идемпотентно: второй раз не перезаписывает."""
    existing = read_launch(project_dir)
    if existing:
        return existing
    value = launched_at or (now or datetime.now(UTC)).isoformat()
    marker = Path(project_dir) / LAUNCH_MARKER
    try:
        marker.parent.mkdir(parents=True, exist_ok=True)
        marker.write_text(value, encoding="utf-8")
    except OSError as exc:  # pragma: no cover - защита от прав/ФС
        logger.warning("маркер запуска не записан (%s): %s", marker, exc)
    return value


def window_for(
    project_dir: str | Path,
    fallback: str | None = None,
    now: datetime | None = None,
    min_days: int = MIN_OBSERVATION_DAYS,
) -> ObservationWindow:
    """Окно наблюдения проекта: маркер запуска, иначе fallback (например created_at деплоя)."""
    return observe(read_launch(project_dir) or fallback, now=now, min_days=min_days)


def guard_recommendation(rec: dict, window: ObservationWindow) -> dict:
    """Не дать LLM вынести «kill», пока окно наблюдения не набрано.

    Возвращает новый словарь (исходный не мутируется) с пометкой `guarded=True`,
    если вердикт пришлось понизить. Рекомендация «continue», равно как и любой
    вердикт при набранном окне, проходит без изменений.
    """
    verdict = str(rec.get("recommendation", "")).strip().lower()
    if window.mature or verdict != "kill":
        return rec
    try:
        confidence = float(rec.get("confidence") or 0.0)
    except (TypeError, ValueError):
        confidence = 0.0
    return {
        **rec,
        "recommendation": "continue",
        "confidence": min(confidence, GUARDED_CONFIDENCE_CAP),
        "rationale": (
            f"{str(rec.get('rationale') or '').strip()} "
            f"[предохранитель окна наблюдения: {window.as_line()}; "
            f"kill преждевременный]"
        ).strip(),
        "guarded": True,
    }
