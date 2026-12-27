"""Выборочный пилот гейтов (L101): часть решений остаётся человеку, часть — ИИ.

Зачем: гейты — это страховка владельца (раздел 0), но «сидеть над каждым шагом»
не хочет никто. Раньше выбор был только бинарный: либо все решения человека
(`auto_approve_gates=false`), либо доверенный профиль быстрого старта (L69),
который снимал ровно два гейта — идею и траты. Здесь владелец **в самом начале**
говорит, какие гейты он оставляет себе, а какие передаёт ИИ:

    factory pilot p1 --all                      # всё, что можно, — ИИ
    factory pilot p1 --ai idea_approval,design_approval
    factory pilot p1 --all --human spend_approval   # всё ИИ, но деньги — человеку
    factory pilot p1 --none                     # снова всё человеку (файл снят)

Политика хранится по проекту (`<gates_dir>/pilot/<проект>.json`), а не в
глобальных настройках: пилот одного забега не должен молча решать за соседний.
Решение ИИ — не «модель подумала»: это политика владельца, применённая
детерминированно, с записью в аудит (`gate.pilot_ai_approved`, `decided_by`).
Так результат воспроизводим, а вопрос «кто одобрил этот гейт» всегда имеет ответ.

Честные границы: **публичные коммуникации с реальными клиентами** (раздел 0в)
пилот не пробивает никогда — их нельзя отменить после отправки. Такой гейт
остаётся человеку с явной причиной, даже если владелец попросил «всё ИИ».
Гейты, которых нет в политике, тоже остаются человеку: пилот снимает только
названное, а не «всё непонятное».
"""

from __future__ import annotations

import json
import logging
import re
from collections.abc import Mapping
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from factory.domain.gate import GateType

logger = logging.getLogger("factory.gate_pilot")

#: Кто одобрил гейт: попадает в решение и в аудит, чтобы «кто решил» было видно.
PILOT_DECIDED_BY = "ai_pilot (owner policy)"
#: Подкаталог политик пилота внутри `gates_dir`.
SUB_DIR = "pilot"
#: Безопасный id проекта: только он станет именем файла политики.
PROJECT_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")
#: Гейты, которые пилот не пробивает никогда (раздел 0в — внешнее действие).
ALWAYS_HUMAN = (GateType.PUBLIC_COMMUNICATION.value,)
#: Все известные типы гейтов (по ним считается «сколько у кого»).
KNOWN = tuple(item.value for item in GateType)
#: Сколько символов спека принимаем (остальное — отказ, а не молчание).
MAX_SPEC = 300


# ----------------------------------------------------------------- файл политики


def _safe_id(project_id: Any) -> str:
    """Id проекта, пригодный для имени файла (иначе пустая строка)."""
    ident = str(project_id or "").strip()
    return ident if PROJECT_RE.match(ident) else ""


def pilot_path(gates_dir: Path | str, project_id: str) -> Path | None:
    """Файл политики пилота проекта или `None`, если id небезопасен."""
    ident = _safe_id(project_id)
    if not ident:
        return None
    return Path(gates_dir) / SUB_DIR / f"{ident}.json"


def parse_spec(spec: Any) -> dict[str, str]:
    """Разобрать спек пилота: `all` | `none` | `ai:g1,g2` | `human:g1` (через `;`).

    Поздние куски перекрывают ранние, поэтому «всё ИИ, но деньги человеку» — это
    `all;human:spend_approval`. Неизвестный гейт или сторона — `ValueError`:
    опечатка в политике не должна молча отдавать гейт не тому.
    """
    text = " ".join(str(spec or "").split()).strip().lower()
    if len(text) > MAX_SPEC:
        raise ValueError(f"спец пилота длиннее {MAX_SPEC} символов")
    if not text or text in ("none", "off", "human"):
        return {}
    chosen: dict[str, str] = {}
    for segment in [item.strip() for item in text.split(";") if item.strip()]:
        if segment in ("all", "ai"):
            chosen.update({name: "ai" for name in KNOWN if name not in ALWAYS_HUMAN})
            continue
        if segment in ("none", "off", "human"):
            chosen = {}
            continue
        if ":" not in segment:
            raise ValueError(
                f"непонятный кусок «{segment}»: нужно all, none, ai:… или human:…"
            )
        side, raw_names = segment.split(":", 1)
        side = side.strip()
        if side not in ("ai", "human"):
            raise ValueError(f"неизвестная сторона «{side}»: нужно ai или human")
        names = [item.strip() for item in raw_names.split(",") if item.strip()]
        if not names:
            raise ValueError(f"пустой список гейтов после «{side}:»")
        for name in names:
            if name == "all":
                names_all = [item for item in KNOWN if item not in ALWAYS_HUMAN]
                chosen.update({item: side for item in names_all})
                continue
            if name not in KNOWN:
                raise ValueError(
                    f"неизвестный гейт «{name}»: известны {', '.join(KNOWN)}"
                )
            chosen[name] = side
    return chosen


def _clean_map(raw: Mapping[str, Any] | None) -> dict[str, str]:
    """Проверить готовую карту `гейт → сторона` (то же, что спек, но словарём)."""
    out: dict[str, str] = {}
    for key, value in dict(raw or {}).items():
        name = str(key or "").strip().lower()
        if name not in KNOWN:
            raise ValueError(f"неизвестный гейт «{name}»: известны {', '.join(KNOWN)}")
        side = str(value or "").strip().lower()
        if side not in ("ai", "human"):
            raise ValueError(f"гейт {name}: сторона «{side}» — нужно ai или human")
        out[name] = side
    return out


def _read(path: Path) -> dict[str, Any]:
    """Прочитать файл политики; битый файл читается как «политики нет»."""
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def _state(
    gates_dir: Path | str, project_id: str, default: str = "",
) -> tuple[dict[str, str], str, str, str]:
    """Действующая политика проекта: карта, источник, спек и время правки.

    Порядок: файл проекта → глобальный спек из настроек (`FACTORY_GATE_PILOT`)
    → пусто (все гейты человеку). Файл проекта сильнее глобального спека.
    """
    path = pilot_path(gates_dir, project_id)
    if path is not None and path.exists():
        data = _read(path)
        if not data:
            logger.warning("Политика пилота %s не читается: пустой или битый файл", path)
            return {}, "битый файл политики — все гейты человеку", "", ""
        try:
            gates = _clean_map(data.get("gates") if "gates" in data else data)
        except ValueError:
            logger.warning("Политика пилота %s не читается: %s", path, "битая карта гейтов")
            return {}, "битый файл политики — все гейты человеку", "", ""
        return gates, "файл проекта", str(data.get("spec") or ""), str(
            data.get("updated_at") or ""
        )
    if default:
        try:
            gates = parse_spec(default)
        except ValueError as exc:
            logger.warning("Глобальный спек пилота не разобран: %s", exc)
            return {}, "", "", ""
        return gates, "настройки фабрики", str(default), ""
    return {}, "", "", ""


# ------------------------------------------------------------------- чтение/запись


def payload(gates_dir: Path | str, project_id: str, *, default: str = "") -> dict[str, Any]:
    """Снимок пилота проекта: кто что решает и откуда взялась политика."""
    ident = _safe_id(project_id)
    gates, source, spec, updated = _state(gates_dir, ident, default) if ident else ({}, "", "", "")
    ai_gates = [name for name in KNOWN if gates.get(name) == "ai" and name not in ALWAYS_HUMAN]
    human_gates = [name for name in KNOWN if name not in ALWAYS_HUMAN and name not in ai_gates]
    path = pilot_path(gates_dir, ident) if ident else None
    return {
        "ok": bool(ident),
        "project_id": ident or str(project_id or "")[:80],
        "ready": bool(ident),
        "file": str(path) if path is not None else "",
        "has_policy": source == "файл проекта",
        "source": source,
        "spec": spec,
        "gates": gates,
        "ai_gates": ai_gates,
        "human_gates": human_gates,
        "always_human": list(ALWAYS_HUMAN),
        "known": list(KNOWN),
        "default_spec": str(default or ""),
        "updated_at": updated,
        "note": "" if ident else "нужен безопасный id проекта (латиница, цифры, ._-)",
    }


def set_policy(
    gates_dir: Path | str, project_id: str, spec: Any = "",
    *, gates: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Записать политику пилота: спек строкой или карта `гейт → сторона`.

    Никогда не бросает: плохой спек, небезопасный id и сбой диска возвращаются
    честным `ok=false` с причиной — политика либо записана целиком, либо нет.
    """
    ident = _safe_id(project_id)
    if not ident:
        return {
            "ok": False, "project_id": str(project_id or "")[:80],
            "note": "нужен безопасный id проекта (латиница, цифры, ._-)",
        }
    try:
        chosen = _clean_map(gates) if gates is not None else parse_spec(spec)
    except ValueError as exc:
        return {"ok": False, "project_id": ident, "note": str(exc)}
    path = pilot_path(gates_dir, ident)
    assert path is not None  # id уже проверен выше
    data = {
        "project_id": ident,
        "spec": str(spec or ""),
        "gates": dict(sorted(chosen.items())),
        "updated_at": datetime.now(UTC).isoformat(),
        "decided_by": PILOT_DECIDED_BY,
    }
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(data, ensure_ascii=False, indent=1), encoding="utf-8")
    except OSError as exc:
        logger.warning("Политика пилота %s не записана: %s", path, exc)
        return {"ok": False, "project_id": ident, "note": f"политика не записана: {exc}"}
    logger.info(
        "Пилот гейтов %s: ИИ решает %s", ident,
        ", ".join(sorted(name for name, side in chosen.items() if side == "ai")) or "—",
    )
    out = payload(gates_dir, ident)
    out["note"] = (
        "пилот включён: ИИ решает "
        f"{len(out['ai_gates'])} из {len(out['known']) - len(out['always_human'])} гейтов"
        if out["ai_gates"] else "пилот выключен: все гейты решает человек"
    )
    return out


def clear_policy(gates_dir: Path | str, project_id: str) -> dict[str, Any]:
    """Снять политику проекта — все гейты снова решает человек."""
    ident = _safe_id(project_id)
    if not ident:
        return {
            "ok": False, "project_id": str(project_id or "")[:80],
            "note": "нужен безопасный id проекта (латиница, цифры, ._-)",
        }
    path = pilot_path(gates_dir, ident)
    cleared = False
    if path is not None and path.exists():
        try:
            path.unlink()
            cleared = True
        except OSError as exc:
            return {"ok": False, "project_id": ident, "note": f"файл не удалился: {exc}"}
    out = payload(gates_dir, ident)
    out["cleared"] = cleared
    out["note"] = (
        "политика пилота снята: все гейты снова человеку"
        if cleared else "политики пилота у проекта не было"
    )
    return out


# --------------------------------------------------------------------- решение


def decide(
    gates_dir: Path | str, project_id: str, gate_type: Any, *, default: str = "",
) -> tuple[str, str]:
    """Кто решает этот гейт: `ai`, `human` или `blocked` (раздел 0в) — и почему."""
    ident = _safe_id(project_id)
    gates: dict[str, str] = {}
    source = ""
    if ident:
        gates, source, _spec, _updated = _state(gates_dir, ident, default)
    if not gates:
        return "human", "пилот не настроен: решает человек"
    name = str(getattr(gate_type, "value", gate_type) or "")
    if name in ALWAYS_HUMAN:
        return "blocked", (
            "публичные коммуникации с клиентами (раздел 0в): пилот их не пробивает"
        )
    side = gates.get(name, "human")
    if side == "ai":
        return "ai", f"политика владельца ({source}): гейт {name} у ИИ"
    return "human", f"политика владельца ({source}): гейт {name} у человека"


def as_line(panel: Mapping[str, Any]) -> str:
    """Короткая строка для CLI и лога: сколько гейтов у ИИ, сколько у человека."""
    ai_gates = panel.get("ai_gates") or []
    human_gates = panel.get("human_gates") or []
    always = panel.get("always_human") or []
    if not panel.get("ok"):
        return f"пилот: {panel.get('note', 'не настроен')}"
    return (
        f"пилот {panel.get('project_id', '?')}: ИИ решает {len(ai_gates)}"
        f" ({', '.join(ai_gates) or '—'}); человеку {len(human_gates)};"
        f" всегда человеку {len(always)} ({', '.join(always) or '—'})"
    )
