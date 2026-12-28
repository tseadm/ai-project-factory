"""Журналы фабрики: файл на диске или Postgres — один слой на все (L74).

До L74 общее состояние фабрики (аккаунты, оплаты, приглашения, клики, отписки,
журнал отправок, продуктовые события) лежало файлами в `data/`. Для одного
владельца это правильно: ноль зависимостей, всё видно глазами. Для публичного
инстанса — нет: веб и воркер (а за балансировщиком и два инстанса) видят
**разные** файлы, а значит дважды начисляют кредиты за одну оплату и теряют
отказы от писем.

Здесь один слой, который выбирает носитель:

* `FACTORY_DATABASE_URL` не задан → файлы, ровно как раньше. Ни одного
  изменения поведения: весь набор тестов L1–L73 проходит без правок;
* задан → те же журналы в Postgres: `factory_journals` (документ JSONB по
  имени) и `factory_events` (строки-события воронки).

Честность важнее удобства: если Postgres **включён**, но недоступен, журнал не
утекает в локальный файл (иначе инстансы снова разъедутся) — запись отвечает
`False`, чтение бросает [`JournalUnavailable`](src/factory/services/journal.py),
а [`status()`](src/factory/services/journal.py) показывает `connected=false` и
причину. Пароль из URL не показывается и не логируется никогда.

Первый запуск с базой переносит существующие файлы в Postgres сам: строка в
`factory_journals` ещё не заведена, а файл на диске есть — значит его содержимое
становится первой версией документа. Это делает переезд «один `docker compose
up`» без ручных шагов и без потерянных оплат.
"""

from __future__ import annotations

import json
import logging
import threading
import time
from pathlib import Path
from typing import Any

logger = logging.getLogger("factory.journal")

# Имена журналов. Строкой в вызове легко опечататься, а опечатка в имени — это
# молча новый пустой журнал вместо старого: поэтому только константы.
ACCOUNTS = "accounts"
BILLING = "billing"
REFERRALS = "referrals"
CLICKS = "clicks"
OPTOUT = "optout"
SENTLOG = "outreach_sent"
PRODUCT_EVENTS = "product_events"
MAIL_ACCOUNTS = "mail_accounts"
# L76: шаги забега для «театра шагов» (узел графа, что изменилось).
RUN_EVENTS = "run_events"

# Схема. Создаётся при первом подключении: `docker compose up` поднимает пустую
# базу, и заводить таблицы руками — лишний шаг владельца.
SCHEMA: tuple[str, ...] = (
    """
    CREATE TABLE IF NOT EXISTS factory_journals (
        name TEXT PRIMARY KEY,
        data JSONB NOT NULL,
        updated_at TIMESTAMPTZ NOT NULL DEFAULT now()
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS factory_events (
        id BIGSERIAL PRIMARY KEY,
        name TEXT NOT NULL,
        payload JSONB NOT NULL,
        created_at TIMESTAMPTZ NOT NULL DEFAULT now()
    )
    """,
    "CREATE INDEX IF NOT EXISTS factory_events_name_id ON factory_events (name, id DESC)",
    # L75: общая очередь забегов. Не журнал, а рабочий стол воркеров: строку
    # забега забирает ровно один воркер (`FOR UPDATE SKIP LOCKED`), статус
    # `waiting_gate` освобождает слот, пока человек думает над гейтом.
    """
    CREATE TABLE IF NOT EXISTS factory_runs (
        id BIGSERIAL PRIMARY KEY,
        run_id TEXT NOT NULL UNIQUE,
        thread_id TEXT NOT NULL,
        tenant TEXT NOT NULL DEFAULT '',
        status TEXT NOT NULL DEFAULT 'queued',
        priority INTEGER NOT NULL DEFAULT 0,
        payload JSONB NOT NULL DEFAULT '{}'::jsonb,
        worker TEXT NOT NULL DEFAULT '',
        attempts INTEGER NOT NULL DEFAULT 0,
        gate_id TEXT NOT NULL DEFAULT '',
        error TEXT NOT NULL DEFAULT '',
        created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
        started_at TIMESTAMPTZ,
        finished_at TIMESTAMPTZ,
        heartbeat_at TIMESTAMPTZ
    )
    """,
    "CREATE INDEX IF NOT EXISTS factory_runs_queue ON factory_runs (status, priority DESC, id)",
)

# Недоступная база не должна вешать запрос на минуту: пять секунд — и честный
# отказ. Повторные попытки — не чаще раза в этот интервал.
CONNECT_TIMEOUT_SECONDS = 5
RECONNECT_COOLDOWN_SECONDS = 5.0

_lock = threading.RLock()
_conn: Any = None
_conn_url = ""
_failed_at = 0.0
_degraded_detail = ""


class JournalUnavailable(RuntimeError):
    """Postgres включён, но журнал сейчас недоступен (fail-closed)."""


# --------------------------------------------------------------- настройки


def database_url() -> str:
    """URL Postgres из настроек (`FACTORY_DATABASE_URL`). Пусто → журналы на файлах."""
    try:
        from factory.config import get_settings

        return str(getattr(get_settings(), "database_url", "") or "").strip()
    except Exception:  # noqa: BLE001 — настройки не собрались: журнал не должен падать
        return ""


def configured() -> bool:
    """`FACTORY_DATABASE_URL` задан: журналы идут в Postgres (или честно молчат)."""
    return bool(database_url())


def _driver() -> Any:
    """Модуль `psycopg` (v3) или None, если необязательный пакет не установлен."""
    try:
        import psycopg  # type: ignore[import-not-found]
    except Exception:  # noqa: BLE001 — драйвер необязателен
        return None
    return psycopg


def available() -> bool:
    """Есть и адрес базы, и драйвер."""
    return bool(database_url() and _driver() is not None)


# --------------------------------------------------------------- соединение


def reset() -> None:
    """Забыть соединение и состояние отказа (смена настроек, тесты)."""
    global _conn, _conn_url, _failed_at, _degraded_detail
    with _lock:
        _close(_conn)
        _conn, _conn_url, _failed_at, _degraded_detail = None, "", 0.0, ""


def _close(conn: Any) -> None:
    try:
        if conn is not None:
            conn.close()
    except Exception:  # noqa: BLE001 — закрытие не повод падать
        pass


def _fail(url: str, detail: str) -> None:
    """Запомнить отказ: пять секунд не долбим недоступную базу снова."""
    global _conn, _conn_url, _failed_at, _degraded_detail
    _close(_conn)
    _conn = None
    _conn_url = url
    _failed_at = time.monotonic()
    _degraded_detail = detail[:200]
    logger.warning("Журналы недоступны: %s", _degraded_detail)


def _create_schema(conn: Any) -> None:
    cur = conn.cursor()
    try:
        for statement in SCHEMA:
            cur.execute(statement)
    finally:
        try:
            cur.close()
        except Exception:  # noqa: BLE001
            pass


def _connect() -> Any | None:
    """Живое соединение или None (тогда — `JournalUnavailable`)."""
    global _conn, _conn_url, _failed_at, _degraded_detail
    url = database_url()
    if not url:
        return None
    mod = _driver()
    if mod is None:
        _fail(url, "нет пакета psycopg: pip install 'ai-project-factory[postgres]'")
        return None
    with _lock:
        if _conn is not None and _conn_url == url:
            return _conn
        if _conn_url == url and time.monotonic() - _failed_at < RECONNECT_COOLDOWN_SECONDS:
            return None
        try:
            conn = mod.connect(
                url,
                autocommit=True,
                connect_timeout=CONNECT_TIMEOUT_SECONDS,
                # Серверные prepared statements выключены намеренно: бесплатные
                # облачные Postgres (Neon `-pooler`, Supabase :6543) — это PgBouncer
                # в режиме транзакций, а он не держит prepared statement между
                # транзакциями (psycopg готовит запрос после 5 повторов одного SQL
                # и получает «prepared statement does not exist»). Одна лишняя
                # подготовка нам не нужна — цена ошибки выше выгоды.
                prepare_threshold=None,
            )
        except Exception as exc:  # noqa: BLE001 — сеть, пароль, нет сервера
            _fail(url, f"Postgres недоступен: {exc}")
            return None
        try:
            _create_schema(conn)
        except Exception as exc:  # noqa: BLE001
            _close(conn)
            _fail(url, f"схема не создана: {exc}")
            return None
        _conn, _conn_url, _failed_at, _degraded_detail = conn, url, 0.0, ""
        return conn


def _query(sql: str, params: tuple = ()) -> list[tuple] | None:
    """Выполнить запрос. `None` — не вышло (журнал недоступен или ошибка)."""
    conn = _connect()
    if conn is None:
        return None
    try:
        cur = conn.cursor()
        try:
            cur.execute(sql, params)
            if cur.description is None:
                return []
            return list(cur.fetchall())
        finally:
            try:
                cur.close()
            except Exception:  # noqa: BLE001
                pass
    except Exception as exc:  # noqa: BLE001
        _fail(database_url(), f"запрос не выполнен: {exc}")
        return None


def ensure_schema() -> bool:
    """Создать таблицы (идемпотентно). `False` — база не настроена или недоступна."""
    if not configured():
        return False
    return _query("SELECT 1") is not None


def execute(sql: str, params: tuple = ()) -> list[tuple] | None:
    """Выполнить SQL в базе фабрики — для таблиц, которые не журналы (L75).

    Нужна очереди забегов (`factory_runs`): у неё свои запросы (`INSERT`,
    `UPDATE … RETURNING`, `SELECT … FOR UPDATE SKIP LOCKED`), но соединение,
    таймаут и пауза после отказа должны быть те же, что у журналов, — второй
    пул соединений фабрика не держит. `None` — база не настроена или недоступна.
    """
    if not configured():
        return None
    return _query(sql, params)


def last_error() -> str:
    """Причина последнего отказа базы — для честных сообщений (без URL и пароля)."""
    return _degraded_detail


# ------------------------------------------------------------ файл на диске


def _read_file(path: Path | str) -> Any | None:
    """Толерантное чтение JSON-файла: нет файла/битый JSON → None."""
    try:
        return json.loads(Path(path).read_text(encoding="utf-8"))
    except Exception:  # noqa: BLE001 — нет файла/битый JSON не повод падать
        return None


def _write_file(path: Path | str, data: Any) -> bool:
    """Атомарная запись файла целиком (`tmp` + `os.replace`)."""
    target = Path(path)
    try:
        target.parent.mkdir(parents=True, exist_ok=True)
        tmp = target.with_name(target.name + ".tmp")
        tmp.write_text(
            json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8",
        )
        tmp.replace(target)
        return True
    except OSError as exc:
        logger.warning("%s не записан: %s", target, exc)
        return False


def _append_file_row(path: Path | str, row: dict[str, Any]) -> bool:
    target = Path(path)
    try:
        target.parent.mkdir(parents=True, exist_ok=True)
        with target.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(row, ensure_ascii=False) + "\n")
        return True
    except OSError as exc:
        logger.warning("%s не записан: %s", target, exc)
        return False


def _read_file_rows(path: Path | str, limit: int = 0) -> list[dict[str, Any]]:
    try:
        lines = Path(path).read_text(encoding="utf-8").splitlines()
    except OSError:
        return []
    if limit and limit > 0:
        lines = lines[-int(limit):]
    out: list[dict[str, Any]] = []
    for line in lines:
        line = line.strip()
        if not line:
            continue
        try:
            data = json.loads(line)
        except ValueError:
            continue
        if isinstance(data, dict):
            out.append(data)
    return out


def _decode(value: Any) -> Any | None:
    """JSONB приходит то словарём, то строкой (зависит от драйвера)."""
    if isinstance(value, str):
        try:
            return json.loads(value)
        except ValueError:
            return None
    return value


# ------------------------------------------------------------------ публично


def read(name: str, path: Path | str) -> Any | None:
    """Прочитать журнал. `None` — записи нет (или битый файл).

    Бросает [`JournalUnavailable`](src/factory/services/journal.py), если
    Postgres включён, но недоступен: молча отдать пустоту значило бы «аккаунтов
    нет» и «оплат не было» — то есть соврать в самую дорогую сторону.
    """
    if not configured():
        return _read_file(path)
    rows = _query("SELECT data FROM factory_journals WHERE name = %s", (name,))
    if rows is None:
        raise JournalUnavailable(_degraded_detail or "Postgres недоступен")
    if not rows:
        return _migrate_from_file(name, path)
    return _decode(rows[0][0])


def _migrate_from_file(name: str, path: Path | str) -> Any | None:
    """Первый запуск с базой: файл на диске становится первой версией журнала."""
    data = _read_file(path)
    if data is None:
        return None
    if write(name, path, data):
        logger.info("Журнал %s перенесён из файла в Postgres", name)
    return data


def write(name: str, path: Path | str, data: Any) -> bool:
    """Записать журнал целиком. `False` — не записалось (тогда и не притворяемся)."""
    if not configured():
        return _write_file(path, data)
    rows = _query(
        "INSERT INTO factory_journals (name, data, updated_at) VALUES (%s, %s::jsonb, now()) "
        "ON CONFLICT (name) DO UPDATE SET data = EXCLUDED.data, updated_at = now()",
        (name, json.dumps(data, ensure_ascii=False)),
    )
    return rows is not None


def append_row(name: str, path: Path | str, row: dict[str, Any]) -> bool:
    """Дописать строку-событие (JSONL в файле, строка в `factory_events`)."""
    if not configured():
        return _append_file_row(path, row)
    rows = _query(
        "INSERT INTO factory_events (name, payload) VALUES (%s, %s::jsonb) RETURNING id",
        (name, json.dumps(row, ensure_ascii=False)),
    )
    return rows is not None


def read_rows_where(
    name: str, path: Path | str, field: str, value: str, limit: int = 0,
) -> list[dict[str, Any]]:
    """Строки-события, у которых поле `field` равно `value` (L76).

    Нужно «театру шагов»: шаги одного забега, а не последние N строк вообще.
    В базе фильтр делает SQL (`payload ->> 'run_id'`), в файле — проход по
    JSONL: иначе при двух забегах подряд шаги первого уже не попали бы в
    выборку «последних N».
    """
    if not configured():
        rows = _read_file_rows(path, 0)
        found = [row for row in rows if str(row.get(field) or "") == str(value)]
        return found[-int(limit):] if limit and limit > 0 else found
    sql = "SELECT payload FROM factory_events WHERE name = %s AND payload ->> %s = %s"
    params: tuple = (name, str(field), str(value))
    if limit and limit > 0:
        sql += " ORDER BY id DESC LIMIT %s"
        params = (name, str(field), str(value), int(limit))
    else:
        sql += " ORDER BY id"
    rows = _query(sql, params)
    if rows is None:
        raise JournalUnavailable(_degraded_detail or "Postgres недоступен")
    out: list[dict[str, Any]] = []
    for item in rows:
        data = _decode(item[0])
        if isinstance(data, dict):
            out.append(data)
    if limit and limit > 0:
        out.reverse()
    return out


def read_rows(name: str, path: Path | str, limit: int = 0) -> list[dict[str, Any]]:
    """Последние строки-события в хронологическом порядке."""
    if not configured():
        return _read_file_rows(path, limit)
    sql = "SELECT payload FROM factory_events WHERE name = %s ORDER BY id DESC"
    params: tuple = (name,)
    if limit and limit > 0:
        sql += " LIMIT %s"
        params = (name, int(limit))
    rows = _query(sql, params)
    if rows is None:
        raise JournalUnavailable(_degraded_detail or "Postgres недоступен")
    out: list[dict[str, Any]] = []
    for item in rows:
        data = _decode(item[0])
        if isinstance(data, dict):
            out.append(data)
    out.reverse()
    return out


def status() -> dict[str, Any]:
    """Что видно владельцу: носитель, доступность, причина отказа.

    URL базы (в нём пароль) не показывается никогда — только «задан/не задан».
    """
    url = database_url()
    if not url:
        return {
            "backend": "file",
            "configured": False,
            "connected": False,
            "detail": "FACTORY_DATABASE_URL не задан — журналы лежат файлами в data/",
        }
    connected = _query("SELECT 1") is not None
    return {
        "backend": "postgres",
        "configured": True,
        "connected": connected,
        "detail": "" if connected else (_degraded_detail or "Postgres недоступен"),
        "tables": ["factory_journals", "factory_events"],
    }
