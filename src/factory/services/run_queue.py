"""Очередь забегов: общая таблица забегов вместо `max_parallel_projects` (L75).

До L75 потолок параллельности считался по локальным SQLite-чекпоинтам одного
процесса: забег, остановленный на гейте, занимал слот (он «не завершён»), а
второй инстанс фабрики о первом ничего не знал и запускал столько же забегов
сверх потолка. В итоге ожидание человека тратило процессор, а горизонтально
масштабировать фабрику было нельзя.

Здесь забег — строка общей таблицы `factory_runs` (Postgres из L74). Забрать
его может любой воркер (`factory worker`), и ровно один: выдача идёт запросом
`SELECT … FOR UPDATE SKIP LOCKED`, поэтому два воркера не возьмут один забег,
а второй не станет ждать первого. Сколько воркеров — столько параллельных
забегов; `FACTORY_MAX_PARALLEL_PROJECTS` при включённой очереди перестаёт быть
потолком процесса и становится подсказкой, сколько воркеров ставить.

Слот освобождается на гейте: забег, остановленный на решении человека,
переходит в `waiting_gate` и больше не `running`. Ожидание человека перестаёт
быть «занятым процессором» — воркер сразу берёт следующий забег. Решение гейта
(`resume`) возвращает забег в `queued` (`requeue`).

Выключенная очередь — это ровно прежнее поведение: без `FACTORY_DATABASE_URL`
`enabled()` ложно, `put()` честно отказывает, а веб-слой поднимает забег
потоком процесса, как до L75.
"""

from __future__ import annotations

import json
import logging
import uuid
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any

from factory.services import journal

logger = logging.getLogger("factory.services.run_queue")

# --------------------------------------------------------------- статусы
QUEUED = "queued"
RUNNING = "running"
WAITING_GATE = "waiting_gate"
DONE = "done"
ERROR = "error"
CANCELLED = "cancelled"

STATUSES: tuple[str, ...] = (QUEUED, RUNNING, WAITING_GATE, DONE, ERROR, CANCELLED)
# Слот занимает только тот, кто прямо сейчас выполняется. `waiting_gate`,
# `done`, `error` слот не держат — это и есть «слот освобождается на гейте».
SLOT_STATUSES: tuple[str, ...] = (RUNNING,)

RUN_ID_PREFIX = "run-"

# Статусы для тех, кто читает задания в формате `/api/jobs` (SPA, SSE).
# `waiting_gate` в этом формате — «задание остановилось»: поток SSE закрывается,
# а точный статус очереди остаётся в поле `run_status`.
_JOB_STATUS = {
    QUEUED: "queued",
    RUNNING: "running",
    WAITING_GATE: "done",
    DONE: "done",
    ERROR: "error",
    CANCELLED: "error",
}

# ------------------------------------------------------------------- SQL
# Вся работа с очередью — одиночные запросы: соединение журналов открыто с
# `autocommit=True`, поэтому «взять строку» обязано быть одним оператором.
# Classic-приём: UPDATE берёт строку подзапросом с `FOR UPDATE SKIP LOCKED`,
# и соседний воркер просто пропускает занятую строку, а не ждёт её.

_RUN_COLUMNS = (
    "run_id, thread_id, tenant, status, priority, worker, attempts, "
    "gate_id, error, payload, created_at, started_at, finished_at"
)

INSERT_SQL = (
    "INSERT INTO factory_runs (run_id, thread_id, tenant, priority, payload) "
    "VALUES (%s, %s, %s, %s, %s::jsonb) "
    f"RETURNING {_RUN_COLUMNS}"
)

CLAIM_SQL = (
    "UPDATE factory_runs "
    "SET status = 'running', worker = %s, started_at = now(), "
    "heartbeat_at = now(), attempts = attempts + 1 "
    "WHERE id = ("
    "  SELECT id FROM factory_runs WHERE status = 'queued' "
    "  ORDER BY priority DESC, id "
    "  LIMIT 1 FOR UPDATE SKIP LOCKED"
    ") "
    f"RETURNING {_RUN_COLUMNS}"
)

PARK_SQL = (
    "UPDATE factory_runs SET status = 'waiting_gate', gate_id = %s, "
    "heartbeat_at = now() "
    "WHERE run_id = %s AND status = 'running' "
    "RETURNING run_id"
)

FINISH_SQL = (
    "UPDATE factory_runs SET status = %s, error = %s, finished_at = now() "
    "WHERE run_id = %s "
    "RETURNING run_id"
)

REQUEUE_SQL = (
    "UPDATE factory_runs SET status = 'queued', worker = '', gate_id = '', "
    "error = '' "
    "WHERE run_id = %s AND status = 'waiting_gate' "
    "RETURNING run_id"
)

HEARTBEAT_SQL = (
    "UPDATE factory_runs SET heartbeat_at = now() WHERE run_id = %s RETURNING run_id"
)

GET_SQL = f"SELECT {_RUN_COLUMNS} FROM factory_runs WHERE run_id = %s"

COUNTS_SQL = "SELECT status, count(*) FROM factory_runs GROUP BY status"

WORKERS_SQL = (
    "SELECT worker, count(*) FROM factory_runs "
    "WHERE status = 'running' AND worker <> '' "
    "GROUP BY worker ORDER BY worker"
)

RECENT_SQL = (
    "SELECT run_id, thread_id, tenant, status, worker, gate_id, created_at "
    "FROM factory_runs ORDER BY id DESC LIMIT %s"
)


class QueueUnavailable(RuntimeError):
    """Очередь включена, но взять её сейчас нечем (нет базы или драйвера)."""


# ---------------------------------------------------------------- модели


def _iso(value: Any) -> str:
    """Момент времени из базы -> ISO-строка (или пусто)."""
    if value is None:
        return ""
    if isinstance(value, datetime):
        return value.isoformat()
    return str(value)


def _payload(value: Any) -> dict[str, Any]:
    """JSONB приходит то словарём, то строкой (зависит от драйвера)."""
    if isinstance(value, dict):
        return value
    if isinstance(value, str):
        try:
            data = json.loads(value)
        except ValueError:
            return {}
        return data if isinstance(data, dict) else {}
    return {}


def job_status(status: str) -> str:
    """Статус очереди -> статус задания для `/api/jobs` (queued|running|done|error)."""
    return _JOB_STATUS.get(str(status or "").strip().lower(), "queued")


@dataclass(frozen=True)
class Run:
    """Один забег в очереди."""

    run_id: str
    thread_id: str
    tenant: str = ""
    status: str = QUEUED
    priority: int = 0
    worker: str = ""
    attempts: int = 0
    gate_id: str = ""
    error: str = ""
    payload: dict[str, Any] = field(default_factory=dict)
    created_at: str = ""
    started_at: str = ""
    finished_at: str = ""

    def as_dict(self) -> dict[str, Any]:
        """Забег для API: без `payload` (там бриф и идея владельца)."""
        return {
            "run_id": self.run_id,
            "thread_id": self.thread_id,
            "tenant": self.tenant,
            "status": self.status,
            "priority": self.priority,
            "worker": self.worker,
            "attempts": self.attempts,
            "gate_id": self.gate_id,
            "error": self.error,
            "mode": str(self.payload.get("mode") or "run"),
            "created_at": self.created_at,
            "started_at": self.started_at,
            "finished_at": self.finished_at,
        }

    def as_job_dict(self) -> dict[str, Any]:
        """То же в формате `Job.as_dict()` — SPA и SSE читают один и тот же вид."""
        return {
            "job_id": self.run_id,
            "thread_id": self.thread_id,
            "status": job_status(self.status),
            "created_at": self.created_at,
            "finished_at": self.finished_at,
            "error": self.error,
            "webhook_status": "",
            "result": None,
            "run_status": self.status,
            "gate_id": self.gate_id,
            "worker": self.worker,
        }


def _row_to_run(row: Any) -> Run | None:
    """Строка `factory_runs` -> `Run`. Мусор -> None (не падаем на чтении)."""
    try:
        return Run(
            run_id=str(row[0]),
            thread_id=str(row[1]),
            tenant=str(row[2] or ""),
            status=str(row[3] or QUEUED),
            priority=int(row[4] or 0),
            worker=str(row[5] or ""),
            attempts=int(row[6] or 0),
            gate_id=str(row[7] or ""),
            error=str(row[8] or ""),
            payload=_payload(row[9]),
            created_at=_iso(row[10]),
            started_at=_iso(row[11]),
            finished_at=_iso(row[12]),
        )
    except (TypeError, ValueError, IndexError):
        return None


# ------------------------------------------------------------- транспорт


def enabled() -> bool:
    """Очередь включена: задан `FACTORY_DATABASE_URL` и её не выключили (L105).

    До L105 очередь включалась самим фактом базы журналов. На serverless-стенде
    (Vercel) база есть, а воркера `factory worker` быть не может: забег ложился
    в `factory_runs` и ждал его вечно — клиент нажимал «старт» и не получал
    ничего. `FACTORY_RUN_QUEUE=false` оставляет журналы в Postgres, но снимает
    очередь: забег поднимает поток веб-процесса, ровно как до L75.
    """
    if not journal.configured():
        return False
    return _switch_on()


def _switch_on() -> bool:
    """Выключатель очереди из настроек (`FACTORY_RUN_QUEUE`), по умолчанию вкл.

    Настройки не собрались — считаем очередь включённой: это прежнее поведение,
    а решение «включать ли очередь» принимает не сломанная настройка, а наличие
    базы, которое уже проверено выше.
    """
    try:
        from factory.config import get_settings

        return bool(getattr(get_settings(), "run_queue", True))
    except Exception:  # noqa: BLE001 — настройки не собрались: как до L105
        return True


def _off_detail() -> str:
    """Почему очередь выключена — одной строкой и без URL базы (в нём пароль)."""
    if not journal.configured():
        return (
            "FACTORY_DATABASE_URL не задан — очередь выключена, "
            "забеги идут потоками процесса"
        )
    return (
        "FACTORY_RUN_QUEUE=false — очередь выключена при заданной базе: "
        "забеги идут потоками процесса (очередь ждала бы `factory worker`)"
    )


def _sql(sql: str, params: tuple = ()) -> list[tuple] | None:
    """Один запрос в базу фабрики. `None` — база не настроена или недоступна.

    Через эту функцию ходят все запросы очереди: её же подменяют тесты, чтобы
    проверить переходы статусов без живого Postgres.
    """
    return journal.execute(sql, params)


def _detail() -> str:
    return journal.last_error() or "Postgres недоступен"


# -------------------------------------------------------------- операции


def put(
    thread_id: str,
    *,
    tenant: str = "",
    payload: dict[str, Any] | None = None,
    priority: int = 0,
) -> Run:
    """Поставить забег в очередь. Бросает `QueueUnavailable` — врать не будем.

    Выключенная очередь (нет `FACTORY_DATABASE_URL`) — тоже отказ: вызывающая
    сторона обязана выбрать явный путь (поток процесса, как до L75), а не
    получить «вроде поставили».
    """
    if not enabled():
        raise QueueUnavailable(f"очередь выключена: {_off_detail()}")
    thread = str(thread_id or "").strip()
    if not thread:
        raise ValueError("thread_id обязателен")
    run_id = RUN_ID_PREFIX + uuid.uuid4().hex[:12]
    rows = _sql(
        INSERT_SQL,
        (
            run_id,
            thread,
            str(tenant or ""),
            int(priority or 0),
            json.dumps(payload or {}, ensure_ascii=False),
        ),
    )
    if rows is None:
        raise QueueUnavailable(_detail())
    if not rows:
        raise QueueUnavailable("забег не записан в очередь")
    run = _row_to_run(rows[0])
    if run is None:
        raise QueueUnavailable("очередь вернула нечитаемую строку")
    return run


def claim(worker: str) -> Run | None:
    """Взять один забег. `None` — брать нечего (или база недоступна).

    `FOR UPDATE SKIP LOCKED` в SQL — гарантия, что один забег не выполнят два
    воркера и что второй воркер не встанет в очередь за первым.
    """
    if not enabled():
        return None
    rows = _sql(CLAIM_SQL, (str(worker or "worker"),))
    if not rows:
        return None
    return _row_to_run(rows[0])


def get(run_id: str) -> Run | None:
    """Забег по id. `None` — нет такого (или очередь недоступна)."""
    if not enabled():
        return None
    key = str(run_id or "").strip()
    if not key:
        return None
    rows = _sql(GET_SQL, (key,))
    if not rows:
        return None
    return _row_to_run(rows[0])


def park(run_id: str, *, gate_id: str = "") -> bool:
    """Забег остановился на гейте: слот свободен, ждём человека.

    Возвращает `True`, если строка действительно перешла из `running`.
    """
    if not enabled():
        return False
    rows = _sql(PARK_SQL, (str(gate_id or ""), str(run_id or "")))
    return bool(rows)


def finish(run_id: str, *, status: str = DONE, error: str = "") -> bool:
    """Закрыть забег (`done` / `error` / `cancelled`)."""
    if not enabled():
        return False
    value = str(status or DONE).strip().lower()
    if value not in (DONE, ERROR, CANCELLED):
        raise ValueError(f"недопустимый итоговый статус забега: {status}")
    rows = _sql(FINISH_SQL, (value, str(error or "")[:1000], str(run_id or "")))
    return bool(rows)


def requeue(run_id: str) -> bool:
    """Вернуть забег из `waiting_gate` в очередь (решение гейта принято)."""
    if not enabled():
        return False
    rows = _sql(REQUEUE_SQL, (str(run_id or ""),))
    return bool(rows)


def requeue_thread(thread_id: str) -> bool:
    """Вернуть в очередь ждущий забег потока (гейт решён, поток продолжается)."""
    if not enabled():
        return False
    thread = str(thread_id or "").strip()
    if not thread:
        return False
    rows = _sql(
        "UPDATE factory_runs SET status = 'queued', worker = '', gate_id = '', "
        "error = '' "
        "WHERE thread_id = %s AND status = 'waiting_gate' "
        "RETURNING run_id",
        (thread,),
    )
    return bool(rows)


def heartbeat(run_id: str) -> bool:
    """Отметить, что воркер жив (долгий забег не выглядит брошенным)."""
    if not enabled():
        return False
    rows = _sql(HEARTBEAT_SQL, (str(run_id or ""),))
    return bool(rows)


# ------------------------------------------------------------- статус


def counts() -> dict[str, int]:
    """Сколько забегов в каждом статусе. Пусто — очередь выключена или молчит."""
    if not enabled():
        return {}
    rows = _sql(COUNTS_SQL)
    if rows is None:
        return {}
    out = {name: 0 for name in STATUSES}
    for row in rows:
        try:
            name, number = str(row[0]), int(row[1])
        except (TypeError, ValueError, IndexError):
            continue
        out[name] = number
    return out


def workers() -> list[dict[str, Any]]:
    """Кто прямо сейчас держит слот: имя воркера и сколько забегов у него."""
    if not enabled():
        return []
    rows = _sql(WORKERS_SQL)
    if rows is None:
        return []
    out: list[dict[str, Any]] = []
    for row in rows:
        try:
            out.append({"worker": str(row[0]), "running": int(row[1])})
        except (TypeError, ValueError, IndexError):
            continue
    return out


def recent(limit: int = 10) -> list[dict[str, Any]]:
    """Последние забеги очереди — чтобы видеть, что происходило, без SQL-консоли."""
    if not enabled():
        return []
    rows = _sql(RECENT_SQL, (max(1, min(int(limit or 10), 50)),))
    if rows is None:
        return []
    out: list[dict[str, Any]] = []
    for row in rows:
        try:
            out.append(
                {
                    "run_id": str(row[0]),
                    "thread_id": str(row[1]),
                    "tenant": str(row[2] or ""),
                    "status": str(row[3] or ""),
                    "worker": str(row[4] or ""),
                    "gate_id": str(row[5] or ""),
                    "created_at": _iso(row[6]),
                }
            )
        except (TypeError, ValueError, IndexError):
            continue
    return out


def status() -> dict[str, Any]:
    """Что видно владельцу: включена ли очередь, глубина, кто держит слоты.

    URL базы (в нём пароль) не показывается никогда — только «задан/не задан».
    """
    if not enabled():
        return {
            "enabled": False,
            "backend": "file",
            "connected": False,
            "detail": _off_detail(),
            "counts": {},
            "queued": 0,
            "running": 0,
            "waiting_gate": 0,
            "slots_busy": 0,
            "workers": [],
            "recent": [],
        }
    connected = _sql("SELECT 1") is not None
    by_status = counts() if connected else {}
    busy = sum(by_status.get(name, 0) for name in SLOT_STATUSES)
    return {
        "enabled": True,
        "backend": "postgres",
        "connected": connected,
        "detail": "" if connected else _detail(),
        "counts": by_status,
        "queued": int(by_status.get(QUEUED, 0)),
        "running": int(by_status.get(RUNNING, 0)),
        # Эти забеги ждут человека и слот НЕ занимают — главный смысл L75.
        "waiting_gate": int(by_status.get(WAITING_GATE, 0)),
        "slots_busy": busy,
        "workers": workers() if connected else [],
        "recent": recent() if connected else [],
    }
