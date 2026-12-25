"""Счётчик переходов по короткой ссылке `/r/<project_id>` (L62) и показов витрин (L78).

Петля B («каждый релиз — рекламный носитель») до L62 была неизмерима: бейдж
вёл на фабрику, но сколько людей реально пришло с конкретного релиза и с какой
площадки — не знал никто. Здесь детерминированный счётчик на диске: один JSON
(`data/clicks.json`), ни сети, ни LLM, ни базы.

Формат файла::

    {"projects": {"<project_id>": {"clicks": 3,
                                   "views": 10,
                                   "by_channel": {"x": 2, "direct": 1},
                                   "last_at": "2026-01-01T00:00:00+00:00"}}}

Канал (`?c=x`, `?c=tiktok`) показывает, какая площадка привела человека, —
именно это замыкает петлю: видно, какой текст сработал.

`views` (L78) — сколько раз открыли саму витрину `/p/<id>`. Показ считает
`record_view`, и он честный: краулер и монитор ссылок (`is_bot` по
`User-Agent`) в счётчик не попадают — иначе поиск накрутил бы «посещаемость»
без единого человека. Канала у показа нет: без скриптов на странице источник
не отличить, а выдумывать его — значит врать в отчёте владельцу.

Счётчик никогда не роняет переход: битый файл, чужие права, мусор в поле —
статистика не важнее редиректа, поэтому `record` возвращает то, что осталось
на диске, а не исключение.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from factory.services import journal
from factory.services.showcase import valid_project_id

CLICKS_FILE = "clicks.json"
DEFAULT_PATH = Path("data/clicks.json")
# Потолки файла: счётчик не должен расти бесконечно от перебора адресов.
MAX_PROJECTS = 500
MAX_CHANNELS = 16
# Канал приходит из query-строки, поэтому только безопасный slug.
CHANNEL_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,23}$")
DEFAULT_CHANNEL = "direct"
# Краулеры и мониторы ссылок в показы витрин не считаются (L78): иначе поиск
# накрутил бы «посещаемость» без единого человека. Пустой `User-Agent` — не бот:
# это либо человек с обрезанным заголовком, либо локальный тест.
BOT_TOKENS = (
    "bot", "crawler", "spider", "slurp", "curl", "wget", "httpie",
    "python-requests", "python-httpx", "python-urllib", "httpx", "testclient", "headless",
    "lighthouse", "validator", "preview", "monitor", "facebookexternalhit",
    "whatsapp", "telegrambot", "slackbot", "discordbot", "bingpreview",
)


def _now() -> str:
    return datetime.now(UTC).isoformat(timespec="seconds")


def _int(value: Any) -> int:
    """Неотрицательное целое из чего угодно (битый файл не повод падать)."""
    try:
        return max(0, int(value or 0))
    except (TypeError, ValueError):
        return 0


def channel_slug(value: Any) -> str:
    """Канал перехода из `?c=…`: пусто, если это не похоже на имя площадки."""
    raw = str(value or "").strip().lower()
    return raw if CHANNEL_RE.match(raw) else ""


def is_bot(user_agent: Any) -> bool:
    """Краулер или скрипт по `User-Agent` — его показ витрины не считается (L78)."""
    ua = str(user_agent or "").strip().lower()
    if not ua:
        return False
    return any(token in ua for token in BOT_TOKENS)


@dataclass(frozen=True)
class ClickStats:
    """Сколько раз переходили по короткой ссылке и открывали витрину (L62, L78)."""

    project_id: str
    clicks: int = 0
    by_channel: tuple[tuple[str, int], ...] = ()
    last_at: str = ""
    views: int = 0

    def channels(self) -> dict[str, int]:
        return dict(self.by_channel)

    def as_dict(self) -> dict[str, Any]:
        return {
            "project_id": self.project_id,
            "clicks": self.clicks,
            "views": self.views,
            "by_channel": dict(self.by_channel),
            "last_at": self.last_at,
        }

    def as_line(self) -> str:
        tail = f", показов витрины {self.views}" if self.views else ""
        if not self.clicks:
            return f"переходов по /r/{self.project_id} нет{tail}"
        parts = ", ".join(f"{name}: {count}" for name, count in self.by_channel)
        return f"переходов {self.clicks} ({parts}){tail}"


def _channels(value: Any) -> dict[str, int]:
    """Каналы из файла: мусорные имена сводятся к «прямому» переходу."""
    if not isinstance(value, dict):
        return {}
    out: dict[str, int] = {}
    for name, count in value.items():
        slug = channel_slug(name) or DEFAULT_CHANNEL
        number = _int(count)
        if number:
            out[slug] = out.get(slug, 0) + number
    return out


def read_all(path: Path | str = DEFAULT_PATH) -> dict[str, dict[str, Any]]:
    """Весь счётчик: `{project_id: {...}}`. Битый журнал — пустой словарь (L74)."""
    data = journal.read(journal.CLICKS, path)
    projects = data.get("projects") if isinstance(data, dict) else None
    if not isinstance(projects, dict):
        return {}
    out: dict[str, dict[str, Any]] = {}
    for pid, row in projects.items():
        if not isinstance(row, dict) or not valid_project_id(str(pid)):
            continue
        out[str(pid)] = {
            "clicks": _int(row.get("clicks")),
            "views": _int(row.get("views")),
            "by_channel": _channels(row.get("by_channel")),
            "last_at": str(row.get("last_at") or ""),
        }
    return out


def read(project_id: str, path: Path | str = DEFAULT_PATH) -> ClickStats:
    """Статистика одного проекта (нули, если его ещё не считали)."""
    pid = str(project_id or "").strip()
    row = read_all(path).get(pid) or {}
    by_channel = row.get("by_channel") or {}
    ordered = tuple(sorted(by_channel.items(), key=lambda kv: (-kv[1], kv[0])))
    return ClickStats(
        project_id=pid,
        clicks=_int(row.get("clicks")),
        by_channel=ordered,
        last_at=str(row.get("last_at") or ""),
        views=_int(row.get("views")),
    )


def total(path: Path | str = DEFAULT_PATH) -> int:
    """Сколько переходов набрали все релизы вместе."""
    return sum(_int(row.get("clicks")) for row in read_all(path).values())


def views_total(path: Path | str = DEFAULT_PATH) -> int:
    """Сколько показов витрин набрали все релизы вместе (L78)."""
    return sum(_int(row.get("views")) for row in read_all(path).values())


def summary(path: Path | str = DEFAULT_PATH) -> dict[str, int]:
    """Сводка счётчика для отчёта владельцу: показы, переходы, релизы (L78)."""
    rows = read_all(path)
    return {
        "views": sum(_int(row.get("views")) for row in rows.values()),
        "clicks": sum(_int(row.get("clicks")) for row in rows.values()),
        "projects": len(rows),
    }


def record(
    project_id: str,
    *,
    channel: str = "",
    path: Path | str = DEFAULT_PATH,
    at: str = "",
) -> ClickStats:
    """Засчитать переход по короткой ссылке и вернуть новое состояние счётчика."""
    pid = str(project_id or "").strip()
    if not valid_project_id(pid):
        return ClickStats(project_id=pid)
    slug = channel_slug(channel) or DEFAULT_CHANNEL
    data = read_all(path)
    row = data.get(pid) or {"clicks": 0, "views": 0, "by_channel": {}, "last_at": ""}
    by_channel = dict(row.get("by_channel") or {})
    by_channel[slug] = by_channel.get(slug, 0) + 1
    row["clicks"] = _int(row.get("clicks")) + 1
    row["by_channel"] = _trim_channels(by_channel)
    row["last_at"] = at or _now()
    data[pid] = row
    _write(path, _trim_projects(data))
    return read(pid, path)


def record_view(
    project_id: str,
    *,
    path: Path | str = DEFAULT_PATH,
    at: str = "",
    user_agent: Any = "",
) -> ClickStats:
    """Засчитать показ витрины `/p/<id>` — только человеку (L78).

    Краулер и монитор ссылок (`is_bot`) не считаются: поисковик, обходящий
    витрину, — не посетитель, и накрученные им «показы» в отчёте владельцу
    были бы обманом. Клики этот счётчик не трогает: показ витрины и переход
    по короткой ссылке — разные вещи, поэтому в отчёте они идут по отдельности.
    """
    pid = str(project_id or "").strip()
    if not valid_project_id(pid):
        return ClickStats(project_id=pid)
    if is_bot(user_agent):
        return read(pid, path)
    data = read_all(path)
    row = data.get(pid) or {"clicks": 0, "views": 0, "by_channel": {}, "last_at": ""}
    row["views"] = _int(row.get("views")) + 1
    row["last_at"] = at or _now()
    data[pid] = row
    _write(path, _trim_projects(data))
    return read(pid, path)


def _trim_channels(by_channel: dict[str, int]) -> dict[str, int]:
    """Оставить самые крупные каналы: длинный хвост `?c=` файл не раздувает."""
    if len(by_channel) <= MAX_CHANNELS:
        return by_channel
    ordered = sorted(by_channel.items(), key=lambda kv: (-kv[1], kv[0]))
    return dict(ordered[:MAX_CHANNELS])


def _trim_projects(data: dict[str, dict[str, Any]]) -> dict[str, dict[str, Any]]:
    """Оставить самые свежие релизы: старые записи не нужны вечно."""
    if len(data) <= MAX_PROJECTS:
        return data
    ordered = sorted(
        data.items(), key=lambda kv: str(kv[1].get("last_at") or ""), reverse=True,
    )
    return dict(ordered[:MAX_PROJECTS])


def _write(path: Path | str, projects: dict[str, dict[str, Any]]) -> bool:
    """Записать счётчик целиком: файл или Postgres (L74)."""
    return journal.write(journal.CLICKS, path, {"projects": projects})


def clicks_line(stats: ClickStats) -> str:
    """Строка для отчёта: сколько переходов и по каким каналам."""
    return stats.as_line()
