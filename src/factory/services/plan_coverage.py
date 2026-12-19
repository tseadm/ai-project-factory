"""Покрытие идеи планом задач: детерминированная сверка (fail-closed).

LLM-критик планировщика субъективен: текст плана выглядит убедительно, но
ключевая функция идеи могла не попасть ни в одну задачу — и продукт выходит
без неё (ровно это случилось на `real-7`: половина заявленных функций не
имела задачи). Здесь сверка детерминированная и предсказуемая:

  * требование = одна строка `Idea.core_features` (функция MVP);
  * слова сравниваются по нормализованной основе (нижний регистр, первые
    5 символов), поэтому «Напоминания» и «напоминание» — одно слово;
  * требование покрыто, если в тексте задач (title + description +
    acceptance_criteria) нашлось >= MIN_COVERAGE значимых слов; для
    однословного требования достаточно этого слова;
  * требование без значимых слов не проверяется — сверять нечего.

Модуль ничего не знает про LLM и сеть: только строки и доменные модели.
"""

from __future__ import annotations

import re

from factory.domain.idea import Idea
from factory.domain.task import TaskGraph

# Минимальная доля значимых слов функции, которая должна найтись в плане.
MIN_COVERAGE = 0.6
STEM_LEN = 5

_WORD = re.compile(r"[A-Za-zА-Яа-яЁё0-9]{3,}")

_STOPWORDS = frozenset({
    # русские служебные
    "для", "без", "при", "или", "как", "что", "это", "все", "его", "она", "они",
    "оно", "так", "уже", "еще", "ещё", "над", "под", "про", "через", "чтобы",
    "если", "когда", "только", "можно", "нужно", "также", "этого", "будет",
    "есть", "свои", "свой", "всех", "весь", "них", "него", "нее", "неё", "тем",
    "кто", "чем", "этом", "этой", "этих", "быть", "было", "были", "один",
    "одна", "одно", "пользователь", "пользователи", "пользователей",
    # английские служебные
    "the", "and", "for", "with", "that", "this", "from", "have", "will", "your",
    "into", "are", "not", "but", "can", "may", "all", "any", "per", "via", "its",
    "users", "user",
})


def _stems(text: str) -> set[str]:
    """Нормализованные основы значимых слов текста."""
    out: set[str] = set()
    for raw in _WORD.findall(str(text or "").lower()):
        if raw.isdigit() or raw in _STOPWORDS:
            continue
        out.add(raw[:STEM_LEN])
    return out


def core_features(idea: Idea | None) -> list[str]:
    """Функции MVP из идеи (без пустых строк и дублей)."""
    if idea is None:
        return []
    out: list[str] = []
    seen: set[str] = set()
    for item in idea.core_features or []:
        text = " ".join(str(item or "").split())
        if not text:
            continue
        key = text.lower()
        if key in seen:
            continue
        seen.add(key)
        out.append(text)
    return out


def task_haystack(graph: TaskGraph | None) -> set[str]:
    """Все значимые слова плана: title + description + acceptance_criteria."""
    if graph is None:
        return set()
    parts: list[str] = []
    for task in graph.tasks:
        parts.append(task.title)
        parts.append(task.description)
        parts.extend(task.acceptance_criteria or [])
    return _stems(" ".join(parts))


def is_covered(feature: str, haystack: set[str]) -> bool:
    """Покрыта ли функция планом (по пересечению основ слов)."""
    need = _stems(feature)
    if not need:
        return True
    matched = need & haystack
    if len(need) == 1:
        return bool(matched)
    return len(matched) / len(need) >= MIN_COVERAGE


def uncovered_features(idea: Idea | None, graph: TaskGraph | None) -> list[str]:
    """Функции идеи, под которые в плане нет ни одной задачи."""
    haystack = task_haystack(graph)
    return [f for f in core_features(idea) if not is_covered(f, haystack)]


def coverage_feedback(idea: Idea | None, graph: TaskGraph | None) -> str:
    """Текст замечания для планировщика (пусто = все функции покрыты)."""
    missing = uncovered_features(idea, graph)
    if not missing:
        return ""
    lines = "\n".join(f" - {item}" for item in missing)
    return (
        "ФУНКЦИИ ИДЕИ НЕ ПОКРЫТЫ ЗАДАЧАМИ (нужна задача или явное упоминание "
        "функции в title/description/acceptance_criteria):\n" + lines
    )
