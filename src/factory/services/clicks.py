"""Счётчик переходов по короткой ссылке `/r/<project_id>` (L62).

Петля B («каждый релиз — рекламный носитель») до L62 была неизмерима: бейдж
вёл на фабрику, но сколько людей реально пришло с конкретного релиза и с какой
площадки — не знал никто. Здесь детерминированный счётчик на диске: один JSON
(`data/clicks.json`), ни сети, ни LLM, ни базы.

Формат файла::

    {"projects": {"<project_id>": {"clicks": 3,
                                   "by_channel": {"x": 2, "direct": 1},
                                   "last_at": "2026-01-01T00:00:00+00:00"}}}

Канал (`?c=x`, `?c=tiktok`) показывает, какая площадка привела человека, —
именно это замыкает петлю: видно, какой текст сработал.

Счётчик никогда не роняет переход: битый файл, чужие права, мусор в поле —
статистика не важнее редиректа, поэтому `record` возвращает то, что осталось
на диске, а не исключение.
"""

from __future__ import annotations

import json
import os
import re
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from factory.services.showcase import valid_project_id

CLICKS_FILE = "clicks.json"
DEFAULT_PATH = Path("data/clicks.json")
# Потолки файла: счётчик не должен расти бесконечно от перебора адресов.
MAX_PROJECTS = 500
MAX_CHANNELS = 16
# Канал приходит из query-строки, поэтому только безопасный slug.
CHANNEL_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,23}$")
DEFAULT_CHANNEL = "direct"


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


@dataclass(frozen=True)
class ClickStats:
    """Сколько раз переходили по короткой ссылке проекта и с каких каналов."""

    project_id: str
    clicks: int = 0
    by_channel: tuple[tuple[str, int], ...] = ()
    last_at: str = ""

    def channels(self) -> dict[str, int]:
        return dict(self.by_channel)

    def as_dict(self) -> dict[str, Any]:
        return {
            "project_id": self.project_id,
            "clicks": self.clicks,
            "by_channel": dict(self.by_channel),
            "last_at": self.last_at,
        }

    def as_line(self) -> str:
        if not self.clicks:
            return f"переходов по /r/{self.project_id} нет"
        parts = ", ".join(f"{name}: {count}" for name, count in self.by_channel)
        return f"переходов {self.clicks} ({parts})"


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
    """Весь файл счётчика: `{project_id: {...}}`. Битый файл — пустой словарь."""
    try:
        data = json.loads(Path(path).read_text(encoding="utf-8"))
    except Exception:  # noqa: BLE001 — нет файла/битый JSON не повод падать
        return {}
    projects = data.get("projects") if isinstance(data, dict) else None
    if not isinstance(projects, dict):
        return {}
    out: dict[str, dict[str, Any]] = {}
    for pid, row in projects.items():
        if not isinstance(row, dict) or not valid_project_id(str(pid)):
            continue
        out[str(pid)] = {
            "clicks": _int(row.get("clicks")),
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
    )


def total(path: Path | str = DEFAULT_PATH) -> int:
    """Сколько переходов набрали все релизы вместе."""
    return sum(_int(row.get("clicks")) for row in read_all(path).values())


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
    row = data.get(pid) or {"clicks": 0, "by_channel": {}, "last_at": ""}
    by_channel = dict(row.get("by_channel") or {})
    by_channel[slug] = by_channel.get(slug, 0) + 1
    row["clicks"] = _int(row.get("clicks")) + 1
    row["by_channel"] = _trim_channels(by_channel)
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
    """Записать файл целиком, атомарно (`tmp` + `os.replace`)."""
    target = Path(path)
    payload = {"projects": projects}
    try:
        target.parent.mkdir(parents=True, exist_ok=True)
        tmp = target.with_name(target.name + ".tmp")
        tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
        os.replace(tmp, target)
        return True
    except OSError:
        return False


def clicks_line(stats: ClickStats) -> str:
    """Строка для отчёта: сколько переходов и по каким каналам."""
    return stats.as_line()
