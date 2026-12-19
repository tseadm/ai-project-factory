"""Приёмка макета внешним детерминированным судьёй (Design Contract Enforcer).

Контракт дизайн-системы (`tokens.json` + `rules.json`) и спека экрана
(`artifact.spec.schema.json`) строятся **кодом** из `DesignSpec`, который вернул
Design-агент: LLM не участвует в создании контракта, поэтому «договориться» с
ним нельзя. Дальше `dce` (aidesign) рендерит спеку, снимает эталон и судит
артефакт десятью чистыми гейтами: `forbidden`, `contrast`, `spacing`, `type`,
`content`, `overflow`, `alignment`, `a11y`, `visual-diff`, `states`.

Эталон `visual-diff` замораживается: `dce baseline` вызывается один раз, а
следующие прогоны сравнивают с ним актуальную спеку. Иначе гейт сравнивал бы
спеку саму с собой и не ловил бы визуальную регрессию макета. Принять
изменившийся макет — только явным `--rebaseline`.

Почему CLI, а не `dce run`: `run`/`eval` в DCE сами зовут модель-автора через
свой адаптер, а это второй, неучтённый расход LLM в обход `BudgetRouter`
(квоты free-tier, `llm_usage.json`, дневной лимит). Здесь используются только
`baseline` и `screens` — они работают без модели и без ключа. Автор спеки —
сама фабрика.

Изоляция отказов: нет бинаря, нет node, упал браузер, истёк таймаут — это
`verdict="skipped"` или `verdict="error"` с причиной, а не падение графа.
`error` при этом никогда не считается зелёным: непроверенное не принимается.
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import re
import shutil
import subprocess
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from factory.domain.design import DesignNode, DesignSpec
from factory.domain.design_contract import (
    DCE_STATUSES,
    DceDefect,
    DceGateResult,
    DceReport,
    DceStateReport,
)

logger = logging.getLogger("factory.services.design_contract")

# --- Версия формата контракта/спеки DCE (см. aidesign/packages/core) ---
SPEC_VERSION = "0.1.0"

# Что обязан закрыть экран. Первые четыре состояния harness DCE закрывает сам:
# `long-text`, `empty` и `rtl` он выводит из спеки, `overflow` — гейтом на 320px.
# `loading` и `error` harness вывести не может: их описывает автор в `spec.states`
# (`build_artifact_spec` кладёт туда варианты `loading` и `error`). Объявить
# состояние и не написать варианта — значит получить от гейта `states` отказ
# «состояние не проверено».
REQUIRED_STATES: tuple[dict[str, str], ...] = (
    {
        "id": "empty",
        "description": "Состояние без данных: что видит пользователь, когда контента нет.",
    },
    {
        "id": "overflow",
        "description": "Переполнение: нет горизонтального скролла и обрезанного текста.",
    },
    {
        "id": "long-text",
        "description": "Длинный текст: заголовок в 200 символов, имя без пробелов, эмодзи.",
    },
    {"id": "rtl", "description": "Локаль RTL: зеркалирование порядка и отступов."},
    {
        "id": "loading",
        "description": "Ожидание данных: пользователь видит, что запрос ещё идёт, а не пустоту.",
    },
    {
        "id": "error",
        "description": "Ошибка запроса: что случилось и каким действием это исправить.",
    },
)

PLACEHOLDERS: tuple[str, ...] = ("TODO", "TBD", "FIXME", "XXX", "???")

# Лимиты длины текста: без них гейт `content` отвечает `error` («в контракте
# нет лимита длины текста»), а не судит экран.
MAX_LENGTH: dict[str, int] = {
    "Badge": 24,
    "Button": 40,
    "Heading": 90,
    "Input": 60,
    "Link": 60,
    "Select": 60,
    "Text": 240,
}

# Шкалы контракта. Ступени и их имена заданы не макетом, а примитивами DCE:
# `Box` берёт `var(--space-sm)`, `Button` — `var(--radius-sm)` и `var(--fontSize-sm)`,
# `Card` — `var(--shadow-sm)`. Ступень, которой нет в контракте, оставляет примитив
# без значения, поэтому шкала всегда полная, а значения из макета переносятся в неё
# только там, где не нарушают обязательств гейтов `spacing` и `type`.
CANONICAL_SPACES: tuple[tuple[str, int], ...] = (("xs", 4), ("sm", 8), ("md", 16), ("lg", 24))
CANONICAL_SIZES: tuple[tuple[str, int], ...] = (("sm", 14), ("md", 16), ("lg", 24))
CANONICAL_RADII: tuple[tuple[str, int], ...] = (("sm", 4), ("md", 8))
CANONICAL_BREAKPOINTS: tuple[tuple[str, int], ...] = (("sm", 640), ("md", 1024))
SHADOW_LAYERS: dict[str, dict[str, str]] = {
    "sm": {
        "color": "#10151C1F",
        "offsetX": "0px",
        "offsetY": "1px",
        "blur": "2px",
        "spread": "0px",
    },
    "md": {
        "color": "#10151C29",
        "offsetX": "0px",
        "offsetY": "4px",
        "blur": "8px",
        "spread": "0px",
    },
}

# Роли палитры — пути токенов без префикса `color.`. Схема контракта требует
# двухступенчатого пути (`color.[группа].[имя]`), а примитивы DCE обращаются к
# конкретным переменным: `--color-text-primary`, `--color-accent-on` и т. д.
COLOR_ROLES: tuple[str, ...] = (
    "surface.default",
    "surface.raised",
    "surface.inverse",
    "text.primary",
    "text.secondary",
    "text.inverse",
    "text.danger",
    "border.subtle",
    "border.strong",
    "accent.surface",
    "accent.surfaceHover",
    "accent.on",
    "danger.surface",
    "danger.border",
    "focus.ring",
)

# WCAG AA: обычный текст и крупный текст / элементы интерфейса.
CONTRAST_TEXT = 4.5
CONTRAST_LARGE = 3.0

_LIGHT = "#FFFFFF"
_INK = "#10151C"
_DARK_INK = "#F3F5F8"

_HEX_RE = re.compile(r"^#(?:[0-9a-fA-F]{3}|[0-9a-fA-F]{6}|[0-9a-fA-F]{8})$")
_PX_RE = re.compile(r"^\s*(-?\d+(?:\.\d+)?)\s*(px)?\s*$", re.IGNORECASE)
_REM_RE = re.compile(r"^\s*(-?\d+(?:\.\d+)?)\s*(rem|em)\s*$", re.IGNORECASE)
_NUM_RE = re.compile(r"^\s*(-?\d+(?:\.\d+)?)\s*$")

# Виртуальные экраны: DCE рендерит React-примитивы контракта, поэтому в
# контракте объявлен закрытый белый список компонентов и их пропсов.
_COMPONENT_NAMES: tuple[str, ...] = (
    "Box",
    "Stack",
    "Inline",
    "Text",
    "Heading",
    "Button",
    "Input",
    "Select",
    "Card",
    "Badge",
    "Divider",
)
_CHILD_COMPONENTS: tuple[str, ...] = (
    "Stack",
    "Inline",
    "Text",
    "Heading",
    "Card",
    "Badge",
    "Divider",
    "Button",
    "Link",
    "Input",
    "Select",
)
FORBIDDEN_RULES: tuple[dict[str, str], ...] = (
    {
        "id": "raw-color",
        "description": "Сырой hex или иное значение цвета вне токенов контракта.",
    },
    {
        "id": "raw-spacing",
        "description": "Сырой px в margin или padding вне шкалы отступов, допуск 0px.",
    },
    {
        "id": "off-contract-component",
        "description": "Компонент, которого нет в списке components.",
    },
    {
        "id": "extra-font-weight",
        "description": "Вес шрифта вне набора regular, medium, semibold.",
    },
    {
        "id": "inline-style",
        "description": "Инлайн-стиль или проп вне белого списка пропсов компонента.",
    },
    {
        "id": "lorem-ipsum",
        "description": "Лорем-ипсум или плейсхолдерный текст вместо реального контента.",
    },
)


# --------------------------------------------------------------------------
# Нормализация значений токенов
# --------------------------------------------------------------------------


def _hex(value: str) -> str | None:
    """CSS-цвет -> `#RRGGBB`/`#RRGGBBAA` (то, что понимает контракт DCE)."""
    raw = (value or "").strip()
    if not _HEX_RE.match(raw):
        return None
    body = raw[1:].upper()
    if len(body) == 3:
        body = "".join(ch * 2 for ch in body)
    return f"#{body}"


def _dimension(value: str) -> str | None:
    """Размер -> `<число>px`. Ноль без единиц допустим (`0px`)."""
    raw = (value or "").strip()
    if not raw:
        return None
    m = _PX_RE.match(raw)
    if m:
        return f"{_trim(m.group(1))}px"
    m = _REM_RE.match(raw)
    if m:
        px = float(m.group(1)) * 16.0
        return f"{_trim(px)}px"
    return None


def _trim(number: str | float) -> str:
    value = float(number)
    return str(int(value)) if value == int(value) else f"{value:g}"


def _slug(name: str) -> str:
    """Имя токена -> ключ в контракте: `[A-Za-z0-9-]`, без пустых имён."""
    cleaned = re.sub(r"[^A-Za-z0-9]+", "-", (name or "").strip()).strip("-").lower()
    return cleaned or "token"


def _screen_slugs(design: DesignSpec) -> list[str]:
    """Слаг экрана: из него складываются имена спеки и каталога эталона."""
    return [
        _slug(screen.name or f"screen-{index + 1}")[:40]
        for index, screen in enumerate(design.screens)
    ]


# --------------------------------------------------------------------------
# Контракт дизайн-системы
# --------------------------------------------------------------------------


@dataclass
class DceContract:
    """`tokens.json` + `rules.json` + выбранные токены для сборки спеки."""

    tokens: dict[str, Any]
    rules: dict[str, Any]
    notes: list[str] = field(default_factory=list)
    picks: dict[str, str] = field(default_factory=dict)

    def digest(self) -> str:
        """Хеш содержимого контракта: видно, против чего судили спеку."""
        payload = json.dumps(
            {"tokens": self.tokens, "rules": self.rules},
            ensure_ascii=False, sort_keys=True, separators=(",", ":"),
        )
        return hashlib.sha256(payload.encode("utf-8")).hexdigest()[:16]


def build_contract(design: DesignSpec) -> DceContract:
    """Собрать контракт DCE из `DesignSpec` — детерминированно, без LLM.

    Макет задаёт палитру и, где это возможно, значения шкал. Имена групп и
    ступеней — нет: их диктуют JSON-схема контракта и примитивы DCE. Поэтому
    контракт собирается в канонический вид, а всё, что из макета перенести
    нельзя, попадает в `notes` и видно в отчёте приёмки.
    """
    notes: list[str] = []
    palette = _palette(_design_colors(design, notes), notes)
    scales = _scales(design, notes)
    picks = _picks()

    tokens: dict[str, Any] = {
        "version": SPEC_VERSION,
        "color": palette.tree(),
        "space": scales["space"],
        "fontSize": scales["fontSize"],
        "radius": scales["radius"],
        "shadow": {
            name: {"$type": "shadow", "$value": dict(layer)}
            for name, layer in SHADOW_LAYERS.items()
        },
        "breakpoint": scales["breakpoint"],
    }

    rules = {
        "version": SPEC_VERSION,
        "name": (design.title or "Design System")[:120],
        "components": _components(picks),
        "composition": [
            {
                "id": "screen-root",
                "parent": "$root",
                "children": ["Box", "Stack", "Inline", "Card"],
            },
            {"id": "box-children", "parent": "Box", "children": list(_CHILD_COMPONENTS)},
            {"id": "stack-children", "parent": "Stack", "children": list(_CHILD_COMPONENTS)},
            {
                "id": "inline-children",
                "parent": "Inline",
                "children": [
                    "Button",
                    "Link",
                    "Badge",
                    "Text",
                    "Heading",
                    "Divider",
                    "Input",
                    "Select",
                ],
            },
            {
                "id": "card-children",
                "parent": "Card",
                "children": [
                    "Stack",
                    "Inline",
                    "Heading",
                    "Text",
                    "Divider",
                    "Button",
                    "Link",
                    "Card",
                    "Badge",
                ],
            },
        ],
        "forbidden": [dict(rule) for rule in FORBIDDEN_RULES],
        "requiredStates": [dict(state) for state in REQUIRED_STATES],
        "content": {"maxLength": dict(MAX_LENGTH), "placeholders": list(PLACEHOLDERS)},
        "visual": {"maxDiffRatio": 0, "masks": []},
        "spacing": {"baseStep": picks["space_base"]},
    }
    return DceContract(tokens=tokens, rules=rules, notes=notes, picks=picks)


# --------------------------------------------------------------------------
# Палитра: цвета макета -> роли контракта
# --------------------------------------------------------------------------


def _design_colors(design: DesignSpec, notes: list[str]) -> list[tuple[str, str]]:
    """Цветовые токены макета в нормализованном виде `#RRGGBB[AA]`."""
    out: list[tuple[str, str]] = []
    for token in design.tokens:
        if token.kind != "color":
            continue
        color = _hex(token.value or "")
        if color is None:
            notes.append(f"цвет {token.name!r}={token.value!r} не hex — в контракт не попал")
            continue
        out.append((token.name, color))
    return out


def _rgb(color: str) -> tuple[int, int, int]:
    body = color[1:7].rjust(6, "0")
    return int(body[0:2], 16), int(body[2:4], 16), int(body[4:6], 16)


def _linear(value: int) -> float:
    channel = value / 255.0
    return channel / 12.92 if channel <= 0.03928 else ((channel + 0.055) / 1.055) ** 2.4


def _luminance(color: str) -> float:
    red, green, blue = _rgb(color)
    return 0.2126 * _linear(red) + 0.7152 * _linear(green) + 0.0722 * _linear(blue)


def _contrast(one: str, other: str) -> float:
    """Отношение контраста WCAG 2.x: 1.0 — неразличимо, 21.0 — чёрное на белом."""
    bright, dark = sorted((_luminance(one), _luminance(other)), reverse=True)
    return (bright + 0.05) / (dark + 0.05)


def _mix(one: str, other: str, share: float) -> str:
    """Смешать цвета в sRGB: `share` — доля `other` (0 — `one`, 1 — `other`)."""
    channels = [
        int(round(left + (right - left) * share))
        for left, right in zip(_rgb(one), _rgb(other), strict=True)
    ]
    return "#" + "".join(f"{min(255, max(0, channel)):02X}" for channel in channels)


def _best_extreme(backgrounds: list[str]) -> str:
    """Из белого и чернил — тот цвет, что читается на всех фонах лучше."""
    scores = {
        color: min(_contrast(color, bg) for bg in backgrounds) for color in (_LIGHT, _INK)
    }
    return max(scores, key=lambda color: scores[color])


def _ensure_contrast(
    color: str, backgrounds: list[str], threshold: float, notes: list[str], label: str
) -> str:
    """Довести цвет до порога контраста: гейт `contrast` не знает «примерно»."""
    if min(_contrast(color, bg) for bg in backgrounds) >= threshold:
        return color
    target = _best_extreme(backgrounds)
    for step in range(1, 11):
        candidate = _mix(color, target, step / 10)
        if min(_contrast(candidate, bg) for bg in backgrounds) >= threshold:
            notes.append(
                f"{label}: {color} не читается на {', '.join(backgrounds)} "
                f"(нужно {threshold}) — доведён до {candidate}"
            )
            return candidate
    notes.append(f"{label}: {color} не читается на {', '.join(backgrounds)} — взят {target}")
    return target


def _pair(fg: str, bg: str, threshold: float, notes: list[str], label: str) -> tuple[str, str]:
    """Пара «текст на фоне»: сперва правим текст, потом фон."""
    if _contrast(fg, bg) >= threshold:
        return fg, bg
    fixed = _ensure_contrast(fg, [bg], threshold, notes, label)
    if _contrast(fixed, bg) >= threshold:
        return fixed, bg
    return fixed, _ensure_contrast(bg, [fixed], threshold, notes, f"{label} (фон)")


_DANGER_HINTS = ("danger", "error", "critical", "destructive", "alert", "warning")
_BORDER_HINTS = ("border", "stroke", "outline", "divider", "rule")
_TEXT_HINTS = ("text", "ink", "fg", "foreground", "body", "copy")
_SURFACE_HINTS = ("surface", "bg", "background", "paper", "canvas")
_ACCENT_HINTS = ("accent", "primary", "brand", "cta", "action", "link")
_FOCUS_HINTS = ("focus", "ring")


def _has(key: str, hints: tuple[str, ...]) -> bool:
    return any(hint in key for hint in hints)


def _color_role(name: str) -> str | None:
    """Роль палитры по имени цветового токена макета (по словам, детерминированно)."""
    key = _slug(name)
    if key.startswith("on-") or key.endswith("-on") or key == "on":
        return "accent.on"
    if _has(key, _DANGER_HINTS):
        if _has(key, _BORDER_HINTS):
            return "danger.border"
        if _has(key, _SURFACE_HINTS):
            return "danger.surface"
        return "text.danger"
    if _has(key, _FOCUS_HINTS):
        return "focus.ring"
    if _has(key, _TEXT_HINTS):
        if "secondary" in key or "muted" in key or "subtle" in key:
            return "text.secondary"
        if "inverse" in key:
            return "text.inverse"
        return "text.primary"
    if _has(key, _BORDER_HINTS):
        if "strong" in key or "bold" in key or "heavy" in key:
            return "border.strong"
        return "border.subtle"
    if _has(key, _ACCENT_HINTS):
        if "hover" in key:
            return "accent.surfaceHover"
        return "accent.surface"
    if _has(key, _SURFACE_HINTS):
        if "raised" in key or "elevated" in key or "card" in key:
            return "surface.raised"
        if "inverse" in key:
            return "surface.inverse"
        return "surface.default"
    return None


@dataclass(frozen=True)
class DcePalette:
    """Палитра контракта: роли, приведённые к читаемым парам."""

    colors: dict[str, str]

    def __getitem__(self, role: str) -> str:
        return self.colors[role]

    def tree(self) -> dict[str, dict[str, Any]]:
        """`{role -> цвет}` -> вложенные группы DTCG `color.[группа].[имя]`."""
        groups: dict[str, dict[str, Any]] = {}
        for role in COLOR_ROLES:
            group, name = role.split(".", 1)
            groups.setdefault(group, {})[name] = {"$type": "color", "$value": self.colors[role]}
        return groups


def _accent(
    base: str, preferred_on: str | None, surfaces: list[str], notes: list[str]
) -> tuple[str, str]:
    """Акцент и текст на нём: акцент читается на фоне, текст — на акценте.

    Если цвет макета не проходит оба требования сразу (типичный случай —
    насыщенный синий на тёмной поверхности), акцент доводится по шагам, а не
    молча подменяется: каждое изменение попадает в `notes`.
    """
    target = _best_extreme(surfaces)
    for step in range(0, 11):
        candidate = base if step == 0 else _mix(base, target, step / 10)
        on = preferred_on or _best_extreme([candidate])
        if _contrast(on, candidate) < CONTRAST_TEXT:
            continue
        if min(_contrast(candidate, bg) for bg in surfaces) < CONTRAST_TEXT:
            continue
        if step:
            notes.append(
                f"акцент {base} не читается на фоне ({', '.join(surfaces)}) — "
                f"доведён до {candidate}, текст на нём {on}"
            )
        return candidate, on
    fixed_on, fixed_base = _pair(
        preferred_on or _best_extreme([base]), base, CONTRAST_TEXT, notes, "акцент"
    )
    notes.append(
        f"акцент {base} не удалось согласовать с фоном и текстом — оставлена пара "
        f"{fixed_on} на {fixed_base}"
    )
    return fixed_base, fixed_on


def _palette(design_colors: list[tuple[str, str]], notes: list[str]) -> DcePalette:
    """Цвета макета -> палитра контракта, читаемая по правилам WCAG AA."""
    mapped: dict[str, str] = {}
    for name, value in design_colors:
        role = _color_role(name)
        if role is None:
            notes.append(f"цвет {name!r}={value} не отнесён ни к одной роли палитры — пропущен")
            continue
        if role in mapped:
            if mapped[role] != value:
                notes.append(
                    f"цвет {name!r}={value} пропущен: роль {role} уже занята цветом {mapped[role]}"
                )
            continue
        mapped[role] = value

    surface_default = mapped.get("surface.default", _LIGHT)
    dark = _luminance(surface_default) < 0.35
    ink = _DARK_INK if dark else _INK
    opposite = _INK if dark else _LIGHT

    surface_raised = mapped.get("surface.raised") or _mix(surface_default, ink, 0.06)
    surfaces = [surface_default, surface_raised]

    text_primary = _ensure_contrast(
        mapped.get("text.primary") or ink, surfaces, CONTRAST_TEXT, notes, "основной текст"
    )
    text_secondary = _ensure_contrast(
        mapped.get("text.secondary") or _mix(text_primary, surface_default, 0.30),
        surfaces,
        CONTRAST_TEXT,
        notes,
        "второстепенный текст",
    )
    accent_surface, accent_on = _accent(
        mapped.get("accent.surface") or "#1B4DD8", mapped.get("accent.on"), surfaces, notes
    )
    danger_surface = mapped.get("danger.surface") or ("#3A1512" if dark else "#FDECEA")
    text_danger = _ensure_contrast(
        mapped.get("text.danger") or ("#FCA5A5" if dark else "#A4231C"),
        surfaces,
        CONTRAST_TEXT,
        notes,
        "текст ошибки на фоне",
    )
    text_danger, danger_surface = _pair(
        text_danger, danger_surface, CONTRAST_TEXT, notes, "текст ошибки"
    )
    danger_border = _ensure_contrast(
        mapped.get("danger.border") or ("#F87171" if dark else "#A4231C"),
        surfaces,
        CONTRAST_LARGE,
        notes,
        "рамка ошибки",
    )
    border_subtle = _ensure_contrast(
        mapped.get("border.subtle") or _mix(surface_default, text_primary, 0.45),
        surfaces,
        CONTRAST_LARGE,
        notes,
        "разделитель",
    )
    border_strong = _ensure_contrast(
        mapped.get("border.strong") or _mix(surface_default, text_primary, 0.65),
        surfaces,
        CONTRAST_LARGE,
        notes,
        "сильная рамка",
    )

    return DcePalette(
        colors={
            "surface.default": surface_default,
            "surface.raised": surface_raised,
            "surface.inverse": mapped.get("surface.inverse") or ink,
            "text.primary": text_primary,
            "text.secondary": text_secondary,
            "text.inverse": mapped.get("text.inverse") or opposite,
            "text.danger": text_danger,
            "border.subtle": border_subtle,
            "border.strong": border_strong,
            "accent.surface": accent_surface,
            "accent.surfaceHover": mapped.get("accent.surfaceHover")
            or _mix(accent_surface, _best_extreme([accent_surface]), 0.18),
            "accent.on": accent_on,
            "danger.surface": danger_surface,
            "danger.border": danger_border,
            "focus.ring": mapped.get("focus.ring") or accent_surface,
        }
    )


# --------------------------------------------------------------------------
# Шкалы: отступы, размеры шрифта, радиусы, брейкпоинты
# --------------------------------------------------------------------------


def _px_of(value: str) -> float | None:
    size = _dimension(value)
    if size is None:
        return None
    try:
        return float(size.removesuffix("px"))
    except ValueError:
        return None


def _scale_name(key: str, names: tuple[str, ...]) -> str | None:
    """`space-md` / `md` -> `md`: ступень шкалы по имени токена макета."""
    for name in names:
        if key == name or key.endswith(f"-{name}"):
            return name
    return None


def _dimension_token(px: int | float) -> dict[str, str]:
    return {"$type": "dimension", "$value": f"{_trim(px)}px"}


def _scales(design: DesignSpec, notes: list[str]) -> dict[str, dict[str, Any]]:
    """Шкалы контракта: ступени канонические, значения — из макета, где можно.

    Значение макета переносится, только если не ломает обязательств гейтов:
    отступы кратны базовому шагу (`spacing`), размеры шрифта целые и без
    дублей (`type`). Иначе остаётся ступень по умолчанию, и это видно в `notes`.
    """
    spaces = dict(CANONICAL_SPACES)
    sizes = dict(CANONICAL_SIZES)
    radii: dict[str, int | float] = dict(CANONICAL_RADII)
    breakpoints = dict(CANONICAL_BREAKPOINTS)
    base = spaces["xs"]

    for token in design.tokens:
        key = _slug(token.name)
        px = _px_of(token.value or "")
        if token.kind == "spacing":
            name = _scale_name(key, tuple(spaces))
            if name is None:
                notes.append(
                    f"отступ {token.name!r}={token.value!r} вне ступеней xs/sm/md/lg — пропущен"
                )
                continue
            if px is None or px <= 0 or px != int(px) or int(px) % base:
                notes.append(
                    f"отступ {token.name!r}={token.value!r} не кратен базовому шагу {base}px — "
                    f"оставлено {spaces[name]}px"
                )
                continue
            spaces[name] = int(px)
        elif token.kind == "size":
            name = _scale_name(key, tuple(sizes))
            if name is None:
                notes.append(
                    f"размер {token.name!r}={token.value!r} вне ступеней sm/md/lg — пропущен"
                )
                continue
            if px is None or px <= 0 or px != int(px):
                notes.append(
                    f"размер {token.name!r}={token.value!r} не целые пиксели — "
                    f"оставлено {sizes[name]}px"
                )
                continue
            if any(other == int(px) for step, other in sizes.items() if step != name):
                notes.append(
                    f"размер {token.name!r}={int(px)}px повторил бы ступень шкалы — "
                    f"оставлено {sizes[name]}px"
                )
                continue
            sizes[name] = int(px)
        elif token.kind == "radius":
            name = _scale_name(key, tuple(radii))
            if name is None or px is None or px < 0:
                notes.append(f"радиус {token.name!r}={token.value!r} в шкалу не лёг — пропущен")
                continue
            radii[name] = int(px) if px == int(px) else px
        elif token.kind == "color":
            # Цвет разбирает `_palette`: там имя токена решает, какую роль он займёт.
            continue
        elif token.kind == "font":
            notes.append(
                f"токен {token.name!r} (font) в контракт DCE не входит: "
                "гарнитуру задаёт рендер, а не токен контракта"
            )
        else:
            notes.append(f"токен {token.name!r} вида {token.kind!r} в контракт DCE не входит")

    return {
        "space": {name: _dimension_token(value) for name, value in spaces.items()},
        "fontSize": {name: _dimension_token(value) for name, value in sizes.items()},
        "radius": {name: _dimension_token(value) for name, value in radii.items()},
        "breakpoint": {name: _dimension_token(value) for name, value in breakpoints.items()},
    }


def _picks() -> dict[str, str]:
    """Что спека берёт из контракта.

    Цветовые пути полные (`color.[группа].[имя]`) — такими их ждут `colorPairs`
    в `rules.json`. Значения пропсов `tokenRef` в спеке идут без префикса группы:
    `validateSpec` сам приписывает `tokenGroup`, поэтому `tone: "text.primary"`,
    но `fg: "color.text.primary"`.
    """
    return {
        "color_text": "color.text.primary",
        "color_secondary": "color.text.secondary",
        "color_surface": "color.surface.default",
        "color_raised": "color.surface.raised",
        "color_accent": "color.accent.surface",
        "color_on": "color.accent.on",
        "color_danger": "color.text.danger",
        "color_danger_surface": "color.danger.surface",
        "color_border": "color.border.subtle",
        "space_base": "xs",
        "space_gap": "sm",
        "space_pad": "md",
        "size_body": "md",
        "size_title": "lg",
        "radius": "md",
    }


def _components(picks: dict[str, str]) -> list[dict[str, Any]]:
    """Белый список примитивов контракта с их пропсами и парами цветов.

    Имена и типы пропсов продиктованы React-примитивами DCE: `Stack` читает
    `gap` и `align`, `Text` — `size` и `tone`, `Card` — `surface`, `padding`,
    `radius`. Пары цветов заданы полными путями (`color.text.primary`) — этого
    требует схема `rules.json`; значения пропсов в спеке идут без префикса
    группы, потому что `validateSpec` приписывает `tokenGroup` сам.
    """
    radius: dict[str, Any] = {"radius": {"type": "tokenRef", "tokenGroup": "radius"}}
    return [
        {
            "name": "Box",
            "acceptsChildren": True,
            "layout": "column",
            "description": "Прямоугольный контейнер с фоном, отступами и радиусом.",
            "props": {
                "surface": {"type": "tokenRef", "tokenGroup": "color"},
                "padding": {"type": "tokenRef", "tokenGroup": "space"},
                **radius,
            },
        },
        {
            "name": "Stack",
            "acceptsChildren": True,
            "layout": "column",
            "description": "Вертикальный поток с фиксированным шагом между детьми.",
            "props": {
                "gap": {"type": "tokenRef", "tokenGroup": "space", "required": True},
                "align": {"type": "enum", "values": ["start", "center", "end", "stretch"]},
            },
        },
        {
            "name": "Inline",
            "acceptsChildren": True,
            "layout": "row",
            "description": "Горизонтальный поток с переносом.",
            "props": {
                "gap": {"type": "tokenRef", "tokenGroup": "space", "required": True},
                "align": {"type": "enum", "values": ["start", "center", "end"]},
                "wrap": {"type": "boolean"},
            },
        },
        {
            "name": "Text",
            "acceptsChildren": False,
            "description": "Основной текстовый примитив.",
            "props": {
                "value": {"type": "string", "required": True},
                "size": {"type": "tokenRef", "tokenGroup": "fontSize", "required": True},
                "tone": {"type": "tokenRef", "tokenGroup": "color", "required": True},
                "weight": {"type": "enum", "values": ["regular", "medium", "semibold"]},
            },
            "colorPairs": [{"fg": picks["color_text"], "bg": picks["color_surface"]}],
        },
        {
            "name": "Heading",
            "acceptsChildren": False,
            "description": "Заголовок. Уровень влияет только на семантику, не на размер.",
            "props": {
                "value": {"type": "string", "required": True},
                "level": {"type": "enum", "values": ["h1", "h2", "h3", "h4"], "required": True},
                "size": {"type": "tokenRef", "tokenGroup": "fontSize", "required": True},
                "tone": {"type": "tokenRef", "tokenGroup": "color"},
            },
            "colorPairs": [{"fg": picks["color_text"], "bg": picks["color_surface"]}],
        },
        {
            "name": "Button",
            "acceptsChildren": False,
            "description": "Действие. Состояния loading и disabled обязательны к отрисовке.",
            "props": {
                "label": {"type": "string", "required": True},
                "variant": {
                    "type": "enum",
                    "values": ["primary", "secondary", "ghost"],
                    "required": True,
                },
                "size": {"type": "enum", "values": ["sm", "md"]},
                "state": {"type": "enum", "values": ["default", "loading", "disabled"]},
            },
            "colorPairs": [
                {
                    "fg": picks["color_on"],
                    "bg": picks["color_accent"],
                    "when": {"variant": "primary"},
                },
                {
                    "fg": picks["color_text"],
                    "bg": picks["color_raised"],
                    "when": {"variant": "secondary"},
                },
                {
                    "fg": picks["color_text"],
                    "bg": picks["color_surface"],
                    "when": {"variant": "ghost"},
                },
            ],
        },
        {
            "name": "Link",
            "acceptsChildren": False,
            "description": "Навигация внутри текста.",
            "props": {
                "label": {"type": "string", "required": True},
                "tone": {"type": "tokenRef", "tokenGroup": "color"},
                "weight": {"type": "enum", "values": ["regular", "medium"]},
            },
            "colorPairs": [{"fg": picks["color_accent"], "bg": picks["color_surface"]}],
        },
        {
            "name": "Input",
            "acceptsChildren": False,
            "description": "Однострочное поле ввода с обязательной подписью.",
            "props": {
                "label": {"type": "string", "required": True},
                "value": {"type": "string"},
                "state": {"type": "enum", "values": ["idle", "error", "disabled"]},
                "message": {"type": "string"},
            },
            "colorPairs": [{"fg": picks["color_text"], "bg": picks["color_surface"]}],
        },
        {
            "name": "Select",
            "acceptsChildren": False,
            "description": "Выбор из списка опций.",
            "props": {
                "label": {"type": "string", "required": True},
                "options": {"type": "array", "required": True},
                "value": {"type": "string"},
                "state": {"type": "enum", "values": ["idle", "error", "disabled"]},
            },
            "colorPairs": [{"fg": picks["color_text"], "bg": picks["color_surface"]}],
        },
        {
            "name": "Badge",
            "acceptsChildren": False,
            "description": "Короткий статусный ярлык.",
            "props": {
                "label": {"type": "string", "required": True},
                "tone": {
                    "type": "enum",
                    "values": ["neutral", "accent", "danger"],
                    "required": True,
                },
                "size": {"type": "enum", "values": ["sm", "md"]},
            },
            "colorPairs": [
                {
                    "fg": picks["color_text"],
                    "bg": picks["color_raised"],
                    "when": {"tone": "neutral"},
                },
                {"fg": picks["color_on"], "bg": picks["color_accent"], "when": {"tone": "accent"}},
                {
                    "fg": picks["color_danger"],
                    "bg": picks["color_danger_surface"],
                    "when": {"tone": "danger"},
                },
            ],
        },
        {
            "name": "Card",
            "acceptsChildren": True,
            "layout": "column",
            "description": "Группа контента на приподнятой поверхности.",
            "props": {
                "surface": {"type": "tokenRef", "tokenGroup": "color", "required": True},
                "padding": {"type": "tokenRef", "tokenGroup": "space"},
                **radius,
            },
        },
        {
            "name": "Divider",
            "acceptsChildren": False,
            "description": "Разделитель. Только цвет из контракта, толщина фиксирована.",
            "props": {"tone": {"type": "tokenRef", "tokenGroup": "color", "required": True}},
        },
    ]


# --------------------------------------------------------------------------
# Спека экрана из макета
# --------------------------------------------------------------------------


def build_artifact_spec(
    design: DesignSpec,
    screen: DesignNode,
    index: int = 0,
    contract: DceContract | None = None,
) -> dict[str, Any]:
    """Детерминированный мост `DesignNode` -> спека DCE.

    Никакого CSS и никаких инлайн-стилей: только компоненты контракта, их
    пропсы из белого списка и текстовые данные. Значения пропсов-токенов идут
    без префикса группы (`tone: "text.primary"`): `validateSpec` приписывает
    `tokenGroup` сам, а гейт `contrast` читает пропс как `color.[значение]`.
    Текст обрезается до `content.maxLength`, иначе гейт `content` отказывает
    по делу. Корень экрана всегда `Box` — единственная форма, которую пропускает
    правило композиции `$root`.
    """
    picks = (contract or build_contract(design)).picks
    state = {"heading": 0}

    def bare(path: str) -> str:
        """Полный путь токена -> значение пропса: `color.text.primary` -> `text.primary`."""
        return path.split(".", 1)[1] if "." in path else path

    def truncate(component: str, text: str) -> str:
        limit = MAX_LENGTH.get(component, 240)
        clean = " ".join((text or "").split())
        return clean[:limit].strip() if clean else ""

    def payload(component: str, node: DesignNode) -> str:
        """Текст узла в пределах лимита контракта и заведомо не пустой."""
        fallback = node.name or design.title or "Содержимое экрана"
        return truncate(component, node.text) or truncate(component, fallback) or "Содержимое"

    def heading_node(node: DesignNode) -> dict[str, Any]:
        state["heading"] += 1
        first = state["heading"] == 1
        return {
            "component": "Heading",
            "intent": f"Заголовок макета «{(node.name or 'заголовок')[:60]}».",
            "props": {
                "value": payload("Heading", node),
                # У экрана ровно один главный заголовок: остальные — второго уровня.
                "level": "h1" if first else "h2",
                "size": picks["size_title"] if first else picks["size_body"],
                "tone": bare(picks["color_text"]),
            },
        }

    def text_node(node: DesignNode) -> dict[str, Any]:
        if node.font_size >= 24:
            return heading_node(node)
        return {
            "component": "Text",
            "intent": f"Текст макета «{(node.name or 'подпись')[:60]}».",
            "props": {
                "value": payload("Text", node),
                "size": picks["size_body"],
                "tone": bare(picks["color_text"]),
            },
        }

    def divider_node(intent: str) -> dict[str, Any]:
        return {
            "component": "Divider",
            "intent": intent,
            "props": {"tone": bare(picks["color_border"])},
        }

    def shell(intent: str, children: list[dict[str, Any]]) -> dict[str, Any]:
        """Корень варианта состояния: `Box` — единственная форма под правилом `$root`."""
        return {
            "component": "Box",
            "intent": intent,
            "props": {
                "surface": bare(picks["color_surface"]),
                "padding": picks["space_pad"],
                "radius": picks["radius"],
            },
            "slots": {"children": children},
        }

    def authored_states(screen_name: str) -> dict[str, dict[str, Any]]:
        """Состояния, которые harness вывести не может и которые пишет автор.

        `empty`, `long-text`, `rtl` и `overflow` DCE строит из спеки сам, а
        `loading` и `error` без варианта в `spec.states` дают гейту `states`
        нечего проверять. Деревья вариантов обязаны отличаться от основной спеки
        и друг от друга (`repeatOf` в aidesign), иначе вариант отвергается как
        «состояние не описано».
        """
        title = (screen_name or "экран")[:60]
        loading = shell(
            f"Состояние загрузки экрана «{title}».",
            [
                {
                    "component": "Text",
                    "intent": "Что происходит: данные ещё идут, экран не пустой.",
                    "props": {
                        "value": "Загружаем данные…",
                        "size": picks["size_body"],
                        "tone": bare(picks["color_text"]),
                    },
                },
                {
                    "component": "Text",
                    "intent": "Сколько ждать: ожидание ограничено по времени.",
                    "props": {
                        "value": "Это займёт несколько секунд.",
                        "size": picks["size_body"],
                        "tone": bare(picks["color_secondary"]),
                    },
                },
            ],
        )
        failure = shell(
            f"Состояние ошибки экрана «{title}».",
            [
                {
                    "component": "Heading",
                    "intent": "Что случилось: ошибка названа прямо.",
                    "props": {
                        "value": "Не удалось загрузить данные",
                        "level": "h2",
                        "size": picks["size_title"],
                        "tone": bare(picks["color_text"]),
                    },
                },
                {
                    "component": "Text",
                    "intent": "Почему и что сделать: понятная причина и следующий шаг.",
                    "props": {
                        "value": "Проверьте подключение и попробуйте снова.",
                        "size": picks["size_body"],
                        "tone": bare(picks["color_secondary"]),
                    },
                },
                {
                    "component": "Button",
                    "intent": "Выход из ошибки: повтор запроса одним действием.",
                    "props": {
                        "label": "Повторить",
                        "variant": "secondary",
                        "size": "md",
                    },
                },
            ],
        )
        return {
            "loading": {"name": f"{title}: загрузка", "root": loading},
            "error": {"name": f"{title}: ошибка", "root": failure},
        }

    def walk(node: DesignNode) -> dict[str, Any]:
        name = (node.name or "узел")[:60]
        intent = f"Узел макета «{name}»."
        if node.type == "TEXT":
            return text_node(node)
        if node.type in ("RECTANGLE", "ELLIPSE"):
            return divider_node(intent)

        children = [walk(child) for child in node.children]
        if node.type in ("COMPONENT", "INSTANCE"):
            return {
                "component": "Card",
                "intent": intent,
                "props": {
                    "surface": bare(picks["color_raised"]),
                    "padding": picks["space_pad"],
                    "radius": picks["radius"],
                },
                **({"slots": {"children": children}} if children else {}),
            }

        # Контейнер без `gap` в контракте не проверяется гейтом `alignment`:
        # ритм задаёт примитив (`Box` держит `var(--space-sm)` сам).
        return {
            "component": "Stack",
            "intent": intent,
            "props": {"gap": picks["space_gap"]},
            **({"slots": {"children": children}} if children else {}),
        }

    if screen.type == "TEXT":
        inner = [text_node(screen)]
    elif screen.type in ("RECTANGLE", "ELLIPSE"):
        inner = [divider_node(f"Разделитель экрана «{(screen.name or 'экран')[:60]}».")]
    else:
        inner = [walk(child) for child in screen.children]

    root: dict[str, Any] = {
        "component": "Box",
        "intent": f"Экран «{(screen.name or design.title or 'Экран')[:60]}».",
        "props": {
            "surface": bare(picks["color_surface"]),
            "padding": picks["space_pad"],
            "radius": picks["radius"],
        },
    }
    if inner:
        root["slots"] = {"children": inner}
    title = (screen.name or design.title or "Экран")[:160]
    name = f"{title} #{index + 1}"
    return {
        "version": SPEC_VERSION,
        "name": name,
        "states": authored_states(title),
        "root": root,
    }


# --------------------------------------------------------------------------
# Запуск dce
# --------------------------------------------------------------------------


def parse_report(
    raw: object,
    *,
    exit_code: int = 0,
    project_id: str = "",
    report_path: str = "",
) -> DceReport:
    """Разобрать отчёт `dce screens`/`dce check` в детерминированный вердикт.

    Понимает обе формы: `ScreensReport` (набор экранов) и `PassReport` (один
    экран). Незнакомые поля игнорируются — вердикт берётся только из гейтов.
    """
    data = raw if isinstance(raw, dict) else {}
    screens_out: list[str] = []
    gates: list[DceGateResult] = []
    states: list[DceStateReport] = []
    build_issues: list[str] = []

    screens = data.get("screens")
    parts: list[tuple[str, dict[str, Any]]] = []
    if isinstance(screens, list):
        for entry in screens:
            if not isinstance(entry, dict):
                continue
            name = str(entry.get("screen") or "")
            report = entry.get("report")
            if isinstance(report, dict):
                parts.append((name, report))
                if name:
                    screens_out.append(name)
    elif isinstance(data.get("gates"), dict):
        parts.append(("", data))
    elif isinstance(data.get("report"), dict):
        parts.append((str(data.get("screen") or ""), data["report"]))

    for name, part in parts:
        gates.extend(_gates_from(part, name))
        states.extend(_states_from(part))
        build_issues.extend(_issues_from(part))

    verdict = _aggregate(gates, build_issues)
    return DceReport(
        project_id=project_id,
        verdict=verdict,
        gates=gates,
        states=states,
        build_issues=build_issues[:50],
        screens=screens_out,
        exit_code=exit_code,
        contract_hash="",
        report_path=report_path,
        reason="" if parts else "в отчёте dce нет ни одного вердикта по гейтам",
    )


def _gates_from(report: dict[str, Any], screen: str) -> list[DceGateResult]:
    gates_obj = report.get("gates")
    if not isinstance(gates_obj, dict):
        return []
    results = gates_obj.get("results")
    if not isinstance(results, list):
        return []
    out: list[DceGateResult] = []
    for item in results:
        if not isinstance(item, dict):
            continue
        gate = str(item.get("gate") or "")
        if not gate:
            continue
        status = item.get("status") if item.get("status") in DCE_STATUSES else "error"
        defects = [
            DceDefect(
                pointer=str(d.get("pointer") or "/")[:500],
                message=str(d.get("message") or "")[:2000],
            )
            for d in (item.get("defects") or [])
            if isinstance(d, dict)
        ]
        blame = item.get("blame") if item.get("blame") in ("author", "harness") else ""
        out.append(
            DceGateResult(
                gate=gate[:64],
                status=status,
                defects=defects,
                blame=blame,
                screen=screen[:200],
            )
        )
    return out


def _states_from(report: dict[str, Any]) -> list[DceStateReport]:
    out: list[DceStateReport] = []
    for item in report.get("states") or []:
        if not isinstance(item, dict):
            continue
        status = item.get("status") if item.get("status") in DCE_STATUSES else "error"
        blame = item.get("blame") if item.get("blame") in ("author", "harness") else ""
        out.append(
            DceStateReport(
                state_id=str(item.get("id") or "")[:80],
                source=str(item.get("source") or "")[:20],
                status=status,
                defects=[
                    DceDefect(
                        pointer=str(d.get("pointer") or "/")[:500],
                        message=str(d.get("message") or "")[:2000],
                    )
                    for d in (item.get("defects") or [])
                    if isinstance(d, dict)
                ],
                blame=blame,
            )
        )
    return out


def _issues_from(report: dict[str, Any]) -> list[str]:
    out: list[str] = []
    for issue in report.get("buildIssues") or []:
        if isinstance(issue, dict):
            pointer = str(issue.get("pointer") or issue.get("path") or "")
            message = str(issue.get("message") or issue.get("detail") or "")
            out.append(f"{pointer}: {message}"[:500] if pointer else message[:500])
        else:
            out.append(str(issue)[:500])
    return out


def _aggregate(gates: list[DceGateResult], build_issues: list[str]) -> str:
    """Худший вердикт: `error` строже `fail`, оба не зелёные."""
    if not gates:
        return "error"
    statuses = {g.status for g in gates}
    if "error" in statuses:
        return "error"
    if "fail" in statuses:
        return "fail"
    return "pass"


class DceRunner:
    """Запуск `dce` как внешнего судьи: эталон + прогон гейтов по спеке.

    Эталон гейта `visual-diff` снимается **один раз**: пока он лежит в
    `design-contract/baseline`, каждый следующий прогон сравнивает актуальную
    спеку с ним, а не сам с собой. Переснять эталон можно только явно
    (`rebaseline=True`, в CLI — `--rebaseline`): иначе визуальная регрессия макета
    не проверялась бы вовсе.
    """

    CONTRACT_DIR = "design-contract"
    REPORT_NAME = "report.json"
    BASELINE_DIR = "baseline"
    FINGERPRINT_NAME = "fingerprint.json"
    # Отпечаток спек, с которых снят эталон: по нему видно, менялся ли макет.
    BASELINE_STAMP = "baseline.sha"
    SHOTS_DIR = "shots"
    SPECS_DIR = "specs"

    def __init__(
        self,
        binary: str | Path = "dce",
        widths: str = "320,768",
        timeout_seconds: float = 180.0,
        enabled: bool = True,
        rebaseline: bool = False,
    ):
        self.binary = str(binary or "dce").strip() or "dce"
        self.widths = (widths or "").strip()
        self.timeout_seconds = float(timeout_seconds or 180.0)
        self.enabled = bool(enabled)
        self.rebaseline = bool(rebaseline)

    # ------------------------------------------------------------------ avail

    def available(self) -> bool:
        """Есть ли `dce` в системе: путь или имя в PATH."""
        if os.sep in self.binary or self.binary.startswith("."):
            return Path(self.binary).exists()
        return shutil.which(self.binary) is not None

    # ------------------------------------------------------------------ run

    def run(self, workdir: str | Path, design: DesignSpec, project_id: str = "") -> DceReport:
        """Полный проход: контракт -> спеки -> эталон -> гейты -> вердикт."""
        root = Path(workdir)
        if not self.enabled:
            return DceReport(
                project_id=project_id,
                verdict="skipped",
                reason="приёмка макета выключена (FACTORY_DESIGN_CONTRACT_ENABLED=false)",
            )
        if not self.available():
            return DceReport(
                project_id=project_id,
                verdict="skipped",
                reason=f"dce не найден: {self.binary!r} (см. FACTORY_DCE_BIN)",
            )

        started = time.monotonic()
        try:
            contract = build_contract(design)
            contract_dir, manifest = self._write_inputs(root, design, contract)
            baseline_rc, baseline_error, baseline_note = self._ensure_baseline(
                root, contract_dir, manifest, design
            )
            if baseline_error:
                return DceReport(
                    project_id=project_id,
                    verdict="error",
                    reason=baseline_error[:2000],
                    exit_code=baseline_rc,
                    contract_hash=contract.digest(),
                    duration_ms=_ms(started),
                )

            out_path = contract_dir / self.REPORT_NAME
            rc, log = self._exec(
                [
                    "screens",
                    "--contract", str(contract_dir),
                    "--manifest", str(manifest),
                    "--out", str(out_path),
                    "--shots-dir", str(contract_dir / self.SHOTS_DIR),
                ]
                + self._widths_args(),
                root,
            )
            raw = _read_json(out_path)
            if raw is None:
                reason = f"отчёт dce не прочитан (код {rc}): {_tail(log)}"
                logger.warning("Приёмка макета не состоялась: %s", reason)
                return DceReport(
                    project_id=project_id,
                    verdict="error",
                    reason=reason[:2000],
                    exit_code=rc,
                    contract_hash=contract.digest(),
                    duration_ms=_ms(started),
                )
            report = parse_report(
                raw,
                exit_code=rc,
                project_id=project_id,
                report_path=str(out_path),
            )
            report.contract_hash = contract.digest()
            report.duration_ms = _ms(started)
            notes = ([baseline_note] if baseline_note else []) + contract.notes
            if notes:
                report.build_issues = (notes + report.build_issues)[:50]
            logger.info(
                "Приёмка макета %s: %s", project_id or "проект", report.summary_line()
            )
            return report
        except Exception as exc:  # noqa: BLE001 — приёмка не должна ронять граф
            logger.warning("Приёмка макета упала: %s", exc)
            return DceReport(
                project_id=project_id,
                verdict="error",
                reason=f"прогон dce не выполнен: {exc}"[:2000],
                duration_ms=_ms(started),
            )

    # ------------------------------------------------------------------ files

    def _ensure_baseline(
        self, root: Path, contract_dir: Path, manifest: Path, design: DesignSpec
    ) -> tuple[int, str, str]:
        """Эталон: снимаем при первом прогоне или по явному требованию.

        Возвращает `(код, ошибка, замечание)`: пустая ошибка — эталон на месте.
        Готовый эталон не переснимается: `dce screens` сравнит с ним актуальную
        спеку, и любое отличие макета станет дефектом гейта `visual-diff`.
        Чужой эталон `dce baseline` не перезаписывает — тогда ошибка говорит, что
        макет изменился и эталон надо переснять явно.
        """
        dirs = self._baseline_dirs(contract_dir, design)
        if self.rebaseline:
            for path in dirs:
                shutil.rmtree(path, ignore_errors=True)
        stamp = contract_dir / self.BASELINE_STAMP
        digest = self._specs_digest(contract_dir, design)
        if all((path / self.FINGERPRINT_NAME).is_file() for path in dirs):
            known = stamp.read_text(encoding="utf-8").strip() if stamp.is_file() else ""
            if known and known != digest:
                return 0, "", (
                    "макет изменился после снятия эталона: visual-diff сравнит актуальную спеку "
                    "со старым эталоном и покажет разницу; принять изменение — --rebaseline "
                    "(FACTORY_DCE_REBASELINE=true)"
                )
            return 0, "", (
                "эталон visual-diff взят из прошлого прогона: актуальная спека сравнивается "
                "с ним; переснять эталон — --rebaseline (FACTORY_DCE_REBASELINE=true)"
            )
        rc, log = self._exec(
            ["baseline", "--contract", str(contract_dir), "--manifest", str(manifest)]
            + self._widths_args(),
            root,
        )
        if rc != 0:
            hint = ""
            if "эталон другого" in log:
                hint = (
                    " — макет изменился: переснимите эталон (--rebaseline / "
                    "FACTORY_DCE_REBASELINE=true)"
                )
            return rc, f"эталон не снят (dce baseline, код {rc}): {_tail(log)}{hint}", ""
        try:
            stamp.write_text(digest, encoding="utf-8")
        except OSError as exc:  # эталон снят — отпечаток не критичен
            logger.warning("эталон DCE снят, но отпечаток спек не записан: %s", exc)
        return 0, "", "эталон visual-diff снят заново: с ним сверяются следующие прогоны"

    def _specs_digest(self, contract_dir: Path, design: DesignSpec) -> str:
        """Отпечаток спек экранов: по нему видно, менялся ли макет после эталона."""
        digest = hashlib.sha256()
        for index, slug in enumerate(_screen_slugs(design)):
            path = contract_dir / self.SPECS_DIR / f"{index + 1:02d}-{slug}.json"
            digest.update(path.read_bytes() if path.is_file() else b"\x00")
        return digest.hexdigest()

    def _baseline_dirs(self, contract_dir: Path, design: DesignSpec) -> list[Path]:
        """Каталоги эталона — те же пути, что уходят в манифест."""
        return [
            contract_dir / self.BASELINE_DIR / f"{index + 1:02d}-{slug}"
            for index, slug in enumerate(_screen_slugs(design))
        ]

    def _write_inputs(
        self, root: Path, design: DesignSpec, contract: DceContract
    ) -> tuple[Path, Path]:
        contract_dir = root / self.CONTRACT_DIR
        specs_dir = contract_dir / self.SPECS_DIR
        specs_dir.mkdir(parents=True, exist_ok=True)
        (contract_dir / "tokens.json").write_text(
            json.dumps(contract.tokens, ensure_ascii=False, indent=2), encoding="utf-8"
        )
        (contract_dir / "rules.json").write_text(
            json.dumps(contract.rules, ensure_ascii=False, indent=2), encoding="utf-8"
        )
        screens: list[dict[str, str]] = []
        slugs = _screen_slugs(design)
        for index, screen in enumerate(design.screens):
            slug = slugs[index]
            spec_name = f"{index + 1:02d}-{slug}.json"
            spec = build_artifact_spec(design, screen, index=index, contract=contract)
            (specs_dir / spec_name).write_text(
                json.dumps(spec, ensure_ascii=False, indent=2), encoding="utf-8"
            )
            screens.append(
                {
                    "spec": f"{self.SPECS_DIR}/{spec_name}",
                    "baseline": f"{self.BASELINE_DIR}/{index + 1:02d}-{slug}",
                }
            )
        manifest = contract_dir / "manifest.json"
        manifest.write_text(
            json.dumps({"screens": screens}, ensure_ascii=False, indent=2), encoding="utf-8"
        )
        return contract_dir, manifest

    # ------------------------------------------------------------------ exec

    def _widths_args(self) -> list[str]:
        return ["--widths", self.widths] if self.widths else []

    def _exec(self, args: list[str], cwd: Path) -> tuple[int, str]:
        try:
            result = subprocess.run(
                [self.binary, *args],
                cwd=str(cwd),
                capture_output=True,
                text=True,
                timeout=self.timeout_seconds,
            )
        except subprocess.TimeoutExpired:
            return -1, f"dce timeout: {self.timeout_seconds:.0f}s"
        except (OSError, subprocess.SubprocessError) as exc:
            return -2, f"dce не запустился: {exc}"
        return result.returncode, (result.stdout or "") + (result.stderr or "")


# --------------------------------------------------------------------------


def _read_json(path: Path) -> object | None:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None


def _tail(text: str, limit: int = 500) -> str:
    return " ".join((text or "").split())[-limit:]


def _ms(started: float) -> int:
    return max(0, int((time.monotonic() - started) * 1000))
