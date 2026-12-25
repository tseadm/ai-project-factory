"""Театр шагов забега: какой узел графа сработал и что изменилось (L76).

До L76 у владельца было два состояния: «идёт» и «готово». Между ними — 14 узлов
графа (`ideation → pitch → design → planning → execution → qa → verification →
ops → growth → publish → release → reporting → feedback → strategy`), и человек
не видел ни одного. SSE-поток `/api/jobs/{id}/events` слал только статус
задания, а граф исполнялся одним `invoke`: секунда «вау» на живом LLM
превращалась в минуту пустого экрана.

Здесь появляется журнал шагов (`data/run_events.jsonl`, одна строка — один шаг):
узел, заголовок по-английски (SPA — английский интерфейс, L68), что изменилось
(`detail`), какие поля состояния тронуты (`changed`), фаза, гейт и прогресс по
задачам. Пишут его те, кто запускает забег — веб-задание, воркер очереди
(L75) или быстрый старт; читают — `/api/jobs/{id}/steps` и SSE.

Почему журнал, а не память процесса: забег в очереди выполняет **другой**
процесс (`factory worker`), и веб-процесс о его шагах ничего не знает. Журнал
один на всех — файл или Postgres (L74), как и остальные журналы фабрики.

Честность: шаг — это факт работы узла, а не украшение. Узел, который ничего не
сделал (ранний выход «гейт не одобрен»), даёт шаг с пустым `detail` — и это
правда: «Design: awaiting approval», а не выдуманный прогресс. Молчащий
зритель не роняет забег: ошибка записи шага — это потерянная строка ленты, а не
отказ продукта.
"""

from __future__ import annotations

import json
import logging
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from factory.services import journal

logger = logging.getLogger("factory.run_trace")

DEFAULT_PATH = Path("data/run_events.jsonl")

# Виды строк журнала: начало забега, шаг узла, конец забега.
RUN_STARTED = "run_started"
NODE_STEP = "node"
RUN_FINISHED = "run_finished"
KINDS = (RUN_STARTED, NODE_STEP, RUN_FINISHED)

# Сколько шагов отдаём наружу: у забега 14 узлов + циклы исполнения и QA, но
# лента в браузере — не архив. Хвост длиннее этого читать всё равно никто не станет.
MAX_STEPS = 200
MAX_FIELD = 300
MAX_CHANGED = 12

# Заголовки узлов — по-английски: их видит человек в SPA (L68), а не только
# разработчик в логах. Незнакомый узел показывается своим именем.
NODE_TITLES: dict[str, str] = {
    "ideation": "Ideation",
    "pitch": "Pitch deck",
    "design": "Design",
    "planning": "Planning",
    "execution": "Execution",
    "qa": "QA",
    "verification": "Verification",
    "ops": "Ops",
    "growth": "Growth",
    "publish": "Publish",
    "release": "Release",
    "reporting": "Reporting",
    "feedback": "Feedback",
    "strategy": "Strategy",
}


def path_of(settings: Any) -> Path:
    """Файл журнала шагов из настроек (по умолчанию `data/run_events.jsonl`)."""
    raw = getattr(settings, "run_events_path", "") or DEFAULT_PATH
    return Path(raw)


def _now() -> datetime:
    return datetime.now(UTC)


def _text(value: Any, limit: int = MAX_FIELD) -> str:
    """Терпимое приведение к короткой строке: ledger не должен ломаться на мусоре."""
    try:
        return " ".join(str(value or "").split())[:limit]
    except Exception:  # noqa: BLE001 — __str__ тестового дабл-а может бросать
        return ""


def _int(value: Any) -> int:
    try:
        return int(value or 0)
    except Exception:  # noqa: BLE001 — «три» вместо числа не должно ронять шаг
        return 0


def _count(value: Any) -> int:
    """Длина коллекции; всё остальное — 0."""
    if isinstance(value, (list, tuple, set, frozenset, dict)):
        return len(value)
    return 0


def _progress(project_state: Any) -> tuple[int, int]:
    """(сделано, всего) по задачам проекта: `tasks` — словарь `id -> {"status": …}`."""
    if not isinstance(project_state, dict):
        return 0, 0
    tasks = project_state.get("tasks")
    if not isinstance(tasks, dict):
        return 0, 0
    done = sum(
        1
        for item in tasks.values()
        if isinstance(item, dict) and _text(item.get("status")) == "done"
    )
    return done, len(tasks)


def _changed(update: Any) -> list[str]:
    """Поля состояния, которые узел реально тронул (для ленты — «что изменилось»)."""
    if not isinstance(update, dict):
        return []
    keys = [
        str(key)
        for key, value in update.items()
        if value not in (None, "", [], ())
    ]
    return sorted(keys)[:MAX_CHANGED]


@dataclass(frozen=True)
class Step:
    """Один шаг забега: когда, что и чем это закончилось."""

    ts: str
    run_id: str
    thread_id: str = ""
    kind: str = NODE_STEP
    node: str = ""
    title: str = ""
    detail: str = ""
    changed: tuple[str, ...] = ()
    phase: str = ""
    gate_id: str = ""
    tasks_done: int = 0
    tasks_total: int = 0

    def as_dict(self) -> dict[str, Any]:
        return {
            "ts": self.ts,
            "run_id": self.run_id,
            "thread_id": self.thread_id,
            "kind": self.kind,
            "node": self.node,
            "title": self.title,
            "detail": self.detail,
            "changed": list(self.changed),
            "phase": self.phase,
            "gate_id": self.gate_id,
            "tasks_done": self.tasks_done,
            "tasks_total": self.tasks_total,
        }

    @classmethod
    def from_dict(cls, data: Any) -> Step | None:
        """Строка журнала -> шаг. Мусор и незнакомый вид -> None (не падаем)."""
        if not isinstance(data, dict):
            return None
        kind = _text(data.get("kind"))
        if kind not in KINDS:
            return None
        changed = data.get("changed")
        return cls(
            ts=_text(data.get("ts"), 40),
            run_id=_text(data.get("run_id"), 120),
            thread_id=_text(data.get("thread_id"), 120),
            kind=kind,
            node=_text(data.get("node"), 64),
            title=_text(data.get("title"), 80),
            detail=_text(data.get("detail")),
            changed=tuple(
                _text(item, 64) for item in (changed if isinstance(changed, list) else [])
            )[:MAX_CHANGED],
            phase=_text(data.get("phase"), 64),
            gate_id=_text(data.get("gate_id"), 120),
            tasks_done=_int(data.get("tasks_done")),
            tasks_total=_int(data.get("tasks_total")),
        )


# ------------------------------------------------------------------ описание


def describe(node: str, update: Any) -> dict[str, Any]:
    """Что узел сказал о своей работе: `detail`, `changed`, фаза, гейт, прогресс.

    Никогда не бросает: пишет зритель, а не участник забега.
    """
    upd = update if isinstance(update, dict) else {}
    done, total = _progress(upd.get("project_state"))
    out: dict[str, Any] = {
        "node": node,
        "title": NODE_TITLES.get(node, node.replace("_", " ").title()),
        "detail": "",
        "changed": _changed(upd),
        "phase": _text(upd.get("phase"), 64),
        "gate_id": "",
        "tasks_done": done,
        "tasks_total": total,
    }
    try:
        _describe_body(out, node, upd)
    except Exception as exc:  # noqa: BLE001 — зритель не должен ронять забег
        logger.warning("Шаг узла %s не описан: %s", node, exc)
    return out


def _describe_body(out: dict[str, Any], node: str, upd: dict[str, Any]) -> None:
    """Тело `describe` по узлам: одна короткая строка факта на узел."""
    if node == "ideation":
        ideas = _count(upd.get("ideas"))
        short = _count(upd.get("shortlisted"))
        out["detail"] = f"{ideas} ideas, {short} to build"
        out["gate_id"] = _text(upd.get("idea_gate_id") or upd.get("spend_gate_id"), 120)
    elif node == "pitch":
        deck = upd.get("pitch") if isinstance(upd.get("pitch"), dict) else {}
        name = _text(deck.get("product_name"), 80)
        slides = _count(deck.get("slides"))
        if slides:
            out["detail"] = f"{name}: {slides} slides" if name else f"{slides} slides"
        else:
            out["detail"] = _text(upd.get("pitch_path"), 120)
    elif node == "design":
        out["detail"] = "design approved" if upd.get("design_approved") else "awaiting approval"
    elif node == "planning":
        tasks = upd.get("task_graph")
        rows = tasks.get("tasks") if isinstance(tasks, dict) else None
        count = _count(rows)
        out["detail"] = f"{count} tasks planned" if count else "no tasks yet"
        out["gate_id"] = _text(upd.get("plan_gate_id"), 120)
    elif node == "execution":
        done, total = _progress(upd.get("project_state"))
        out["detail"] = f"{done} of {total} tasks done" if total else "no tasks"
        out["gate_id"] = _text(upd.get("spend_gate_id"), 120)
    elif node == "qa":
        outcomes = upd.get("qa_outcomes")
        fails = sum(
            1
            for item in (outcomes if isinstance(outcomes, list) else [])
            if isinstance(item, dict) and _text(item.get("all")) == "fail"
        )
        count = _count(outcomes)
        out["detail"] = f"{count} checks, {fails} failed" if count else "no checks"
    elif node == "verification":
        passed = upd.get("verification_passed")
        out["detail"] = "verification passed" if passed else "verification failed"
    elif node == "ops":
        variables = upd.get("variables")
        out["detail"] = f"{_count(variables)} variables" if variables else _first_line(upd)
    elif node == "growth":
        out["detail"] = "content kit drafted"
        out["gate_id"] = _text(upd.get("publish_gate_id"), 120)
    elif node == "publish":
        published = _count(upd.get("published"))
        out["detail"] = f"{published} channels published" if published else "nothing sent"
    elif node == "release":
        rel = upd.get("release") if isinstance(upd.get("release"), dict) else {}
        url = _text(rel.get("live_url"), 120)
        if rel.get("released"):
            out["detail"] = f"in the light: {url}" if url else "in the light"
        else:
            out["detail"] = f"not in the light: {_text(rel.get('reason'), 120)}".strip()
    elif node == "reporting":
        parts: list[str] = []
        score = upd.get("quality_score")
        if score is not None:
            parts.append(f"quality {_text(score, 16)}")
        spend = upd.get("llm_spend")
        if spend is not None:
            parts.append(f"LLM ${_text(spend, 16)}")
        out["detail"] = ", ".join(parts)
        out["gate_id"] = _text(upd.get("kill_continue_gate_id"), 120)
    elif node == "feedback":
        out["detail"] = (
            "feedback applied" if upd.get("feedback_applied") else "awaiting feedback"
        )
        out["gate_id"] = _text(upd.get("feedback_gate_id"), 120)
    elif node == "strategy":
        cycles = _count(upd.get("strategy_cycles"))
        out["detail"] = f"{cycles} strategy cycles" if cycles else "strategy updated"
    if not out["detail"]:
        out["detail"] = _first_line(upd)


def _first_line(upd: dict[str, Any]) -> str:
    """Последняя честная попытка описать шаг: первая строка аудита узла."""
    log = upd.get("audit_log")
    if isinstance(log, list):
        for item in reversed(log):
            text = _text(item, 120)
            if text:
                return text
    errors = upd.get("errors")
    if isinstance(errors, list):
        for item in errors:
            text = _text(item, 120)
            if text:
                return f"error: {text}"
    return ""


# --------------------------------------------------------------------- запись


def record(
    settings: Any,
    *,
    run_id: str,
    thread_id: str = "",
    kind: str = NODE_STEP,
    node: str = "",
    title: str = "",
    detail: str = "",
    changed: tuple[str, ...] | list[str] = (),
    phase: str = "",
    gate_id: str = "",
    tasks_done: int = 0,
    tasks_total: int = 0,
    moment: datetime | None = None,
) -> bool:
    """Дописать шаг в журнал. `False` — не записалось (или вид неизвестен).

    Никогда не бросает: журнал шагов не должен ломать забег. Потерянная строка
    ленты — это потерянная строка ленты, а не отказ продукта.
    """
    if kind not in KINDS:
        logger.warning("Неизвестный вид шага забега: %r", kind)
        return False
    run = _text(run_id, 120)
    if not run:
        return False
    step = Step(
        ts=(moment or _now()).isoformat(timespec="seconds"),
        run_id=run,
        thread_id=_text(thread_id, 120),
        kind=kind,
        node=_text(node, 64),
        title=_text(title, 80),
        detail=_text(detail),
        changed=tuple(_text(item, 64) for item in (changed or ()))[:MAX_CHANGED],
        phase=_text(phase, 64),
        gate_id=_text(gate_id, 120),
        tasks_done=_int(tasks_done),
        tasks_total=_int(tasks_total),
    )
    try:
        # L74: журнал шагов — файл или Postgres (journal.py), один слой на всё.
        return journal.append_row(journal.RUN_EVENTS, path_of(settings), step.as_dict())
    except Exception as exc:  # noqa: BLE001 — зритель не должен ронять забег
        logger.warning("Шаг забега %s не записан: %s", run, exc)
        return False


def step_recorder(
    settings: Any, *, run_id: str, thread_id: str = "",
) -> Callable[[str, Any], dict[str, Any] | None]:
    """Функция-зритель для `FactoryGraph.run(..., on_step=…)`: узел -> строка ленты.

    Возвращает описание шага (его же кладёт в журнал) — вызывающему коду удобно
    помнить последнюю фазу и гейт, чтобы закрыть забег честной строкой.
    """

    def on_step(node: str, update: Any) -> dict[str, Any] | None:
        name = _text(node, 64)
        if not name or name.startswith("__"):
            # `__interrupt__` и служебные метки LangGraph — не шаг работы.
            return None
        info = describe(name, update)
        record(
            settings,
            run_id=run_id,
            thread_id=thread_id,
            kind=NODE_STEP,
            node=name,
            title=str(info["title"]),
            detail=str(info["detail"]),
            changed=info["changed"],
            phase=str(info["phase"]),
            gate_id=str(info["gate_id"]),
            tasks_done=int(info["tasks_done"]),
            tasks_total=int(info["tasks_total"]),
        )
        return info

    return on_step


@contextmanager
def watch(
    settings: Any, *, run_id: str, thread_id: str = "",
) -> Iterator[Callable[[str, Any], dict[str, Any] | None]]:
    """Контекст «театр шагов»: `run_started`, шаги узлов, `run_finished`.

    Зритель открывается один раз на забег и закрывается честно: упавший забег
    тоже даёт свою строку — «Run failed» с причиной, а не тишину.
    """
    record(
        settings, run_id=run_id, thread_id=thread_id, kind=RUN_STARTED,
        title="Run started",
    )
    on_step = step_recorder(settings, run_id=run_id, thread_id=thread_id)
    last: dict[str, str] = {"phase": "", "gate_id": ""}

    def _seen(node: str, update: Any) -> dict[str, Any] | None:
        info = on_step(node, update)
        if info:
            last["phase"] = str(info.get("phase") or last["phase"])
            last["gate_id"] = str(info.get("gate_id") or last["gate_id"])
        return info

    try:
        yield _seen
    except Exception as exc:
        record(
            settings, run_id=run_id, thread_id=thread_id, kind=RUN_FINISHED,
            title="Run failed", detail=_text(exc, 200), phase=last["phase"],
            gate_id=last["gate_id"],
        )
        raise
    else:
        record(
            settings, run_id=run_id, thread_id=thread_id, kind=RUN_FINISHED,
            title="Run finished", phase=last["phase"], gate_id=last["gate_id"],
        )


# -------------------------------------------------------------------- чтение


def read(settings: Any, run_id: str, *, limit: int = MAX_STEPS) -> list[Step]:
    """Шаги одного забега в хронологическом порядке. Недоступный журнал -> пусто."""
    run = _text(run_id, 120)
    if not run:
        return []
    try:
        # L76: шаги именно этого забега, а не последние N строк вообще.
        rows = journal.read_rows_where(
            journal.RUN_EVENTS, path_of(settings), "run_id", run,
            limit=min(int(limit or MAX_STEPS), MAX_STEPS),
        )
    except journal.JournalUnavailable as exc:
        logger.warning("Шаги забега %s не прочитаны: %s", run, exc)
        return []
    steps: list[Step] = []
    for row in rows:
        step = Step.from_dict(row)
        if step is not None:
            steps.append(step)
    return steps


def steps_payload(settings: Any, run_id: str, *, limit: int = MAX_STEPS) -> dict[str, Any]:
    """Ответ `/api/jobs/{id}/steps`: тот же шаг, что уходит в браузер по SSE."""
    steps = read(settings, run_id, limit=limit)
    return {
        "run_id": _text(run_id, 120),
        "count": len(steps),
        "steps": [step.as_dict() for step in steps],
    }


def sse(step: Step) -> str:
    """SSE-кадр шага: `event: step` + JSON. Отдельное имя события, чтобы SPA
    различала «статус задания» и «шаг графа» в одном потоке."""
    data = json.dumps(step.as_dict(), ensure_ascii=False)
    return f"event: step\ndata: {data}\n\n"
