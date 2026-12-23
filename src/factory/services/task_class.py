"""Класс задачи: обычная фича или инфраструктура (L52).

Разбор «почему фабрика делает простые продукты, но не делает сложные» упёрся в
третью стену — **бюджет попыток**. Он был один на все задачи: три захода
исполнителя, две попытки на файл, один раунд эскалации. Для задачи «добавить
кнопку» этого хватает, а для задачи «идемпотентность записи и журнал аудита»
(real-11, T8) — нет: она трогает схему БД, роут, модель и тесты, и первые два
захода почти всегда уходят на то, чтобы выяснить контракт, а не на код. Такие
задачи — **инфраструктурные**, и им нужен свой бюджет.

Ответ «инфраструктура это или фича» — детерминированный (LLM-судья здесь вреден:
от класса зависит только бюджет попыток, а не вкусовые решения), по тексту задачи:
title + description + acceptance_criteria + test_spec.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field

from factory.domain.task import Task

FEATURE = "feature"
INFRASTRUCTURE = "infrastructure"

# Признаки инфраструктурной задачи: сквозные контракты проекта, которые нельзя
# реализовать «в одном файле» — схема данных, доступ, идемпотентность, ретраи,
# конкурентность, очереди, журнал изменений, окружение.
INFRA_SIGNALS: tuple[tuple[str, str], ...] = (
    (
        "миграции",
        r"миграц|alter table|схем[аы] бд|схем[аы] базы|"
        r"добав\w+ (?:таблиц|колонк|столбц|пол[ея] в таблиц)|backfill|"
        r"перенос\w* данн",
    ),
    (
        "идемпотентность",
        r"идемпотентн|idempotenc\w*|повторн\w+ (?:запрос|отправк|вызов)|"
        r"дубл\w+ (?:запис|заявк|платеж|заказ)|двойн\w+ (?:списан|бронир|запис)",
    ),
    (
        "доступ и роли",
        r"\bрол[ьеий]\b|рол(?:ь|и|ей|ям) пользов|прав[ао] доступа|разграничен|"
        r"permission\w*|\brbac\b|\bacl\b|админ\w* доступ",
    ),
    (
        "ретраи и таймауты",
        r"ретра[йяев]|retry|backoff|повторн\w+ попытк|таймаут\w*|timeout\w*|"
        r"отказоустойчив",
    ),
    (
        "транзакции и блокировки",
        r"транзакц|блокировк|\block\b|конкурентн|гонк[аи]\b|race condition|"
        r"сериализац",
    ),
    (
        "очереди и фоновая работа",
        r"очеред[ьи] задач|шедулер|\bcron\b|фоновая задача|воркер|\bworker\b|"
        r"брокер сообщен|celery|\brq\b",
    ),
    (
        "журнал и аудит",
        r"журнал аудит|аудит\w*|\baudit\b|лог изменений|истори[яю] изменений|"
        r"версионир",
    ),
    (
        "конфигурация окружения",
        r"переменн\w+ окружения|\.env\b|dockerfile|docker compose|"
        r"конфиг\w* приложени|настройк\w+ окружения",
    ),
)

# Эти признаки сами по себе делают задачу инфраструктурной: без них продукт не
# «работает чуть хуже», а теряет данные или падает под нагрузкой.
INFRA_STRONG = frozenset({
    "миграции",
    "идемпотентность",
    "доступ и роли",
    "транзакции и блокировки",
})
# Слабые признаки (журнал, ретраи, конфиг, очереди) складываются: одного мало,
# двух достаточно — иначе «настроить .env» превращалось бы в инфраструктуру.
INFRA_THRESHOLD = 2

# Бюджет инфраструктурной задачи. Шесть заходов вместо трёх: первые обычно
# уходят на выяснение контракта, дальше — на код и его починку.
INFRA_PATCH_ATTEMPTS = 6
# Попыток на один файл в пофайловом режиме: инфраструктурный файл (миграция,
# модель, схема) чаще требует ремонта.
INFRA_PER_FILE_ATTEMPTS = 3

_WORD_SEP = re.compile(r"\s+")


@dataclass(frozen=True)
class TaskClass:
    """Класс задачи с основаниями — решение должно быть объяснимо в отчёте."""

    kind: str = FEATURE
    signals: list[str] = field(default_factory=list)

    @property
    def is_infrastructure(self) -> bool:
        return self.kind == INFRASTRUCTURE

    def reason(self) -> str:
        found = ", ".join(self.signals) or "нет"
        if self.is_infrastructure:
            return f"инфраструктура (признаки: {found})"
        return f"фича (признаки инфраструктуры: {found})"


def task_text(task: Task | None) -> str:
    """Всё, что известно о задаче на этапе исполнения."""
    if task is None:
        return ""
    parts = [
        getattr(task, "title", "") or "",
        getattr(task, "description", "") or "",
        *[str(item or "") for item in (getattr(task, "acceptance_criteria", None) or [])],
        getattr(task, "test_spec", "") or "",
    ]
    return "\n".join(parts)


def classify_task(task: Task | None) -> TaskClass:
    """Классифицировать задачу: инфраструктурная она или обычная фича."""
    text = _WORD_SEP.sub(" ", task_text(task).lower())
    if not text.strip():
        return TaskClass()
    signals = [name for name, pattern in INFRA_SIGNALS if re.search(pattern, text)]
    if not signals:
        return TaskClass()
    strong = [name for name in signals if name in INFRA_STRONG]
    if strong or len(signals) >= INFRA_THRESHOLD:
        return TaskClass(kind=INFRASTRUCTURE, signals=signals)
    return TaskClass(signals=signals)


def is_infrastructure(task: Task | None) -> bool:
    """Инфраструктурная ли задача (миграции, доступ, идемпотентность, ретраи)."""
    return classify_task(task).is_infrastructure


def patch_attempts(
    task: Task | None,
    base: int,
    infra_attempts: int = INFRA_PATCH_ATTEMPTS,
) -> int:
    """Сколько заходов дать исполнителю: инфраструктурной задаче — больше."""
    base = max(1, base)
    if not is_infrastructure(task):
        return base
    return max(base, max(1, infra_attempts))


def per_file_attempts(task: Task | None, base: int) -> int:
    """Сколько попыток дать одному файлу: инфраструктурному — с запасом."""
    base = max(1, base)
    if not is_infrastructure(task):
        return base
    return max(base, INFRA_PER_FILE_ATTEMPTS)
