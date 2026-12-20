"""Хранилище чекпоинтов: сколько занимает, бэкап и сжатие (L31).

Чекпоинт-БД растёт монотонно: в LangGraph на каждый шаг узла пишется полный
снимок состояния, включая сообщения и аудит. На живом проекте это 64 МБ на
16 потоков (один только real-10 — 29 МБ). Ни бэкапа, ни ретеншена не было:
упавший диск = потеря всех потоков, а «сколько весит поток» неоткуда узнать.

Модуль даёт три вещи без внешних зависимостей:
  * отчёт `storage_report()` — размер БД и вес каждого потока;
  * `backup_checkpoints()` — онлайн-бэкап через sqlite3 backup API (безопасно
    на живой БД, в отличие от copy) + ротация: держим последние `keep` копий;
  * `vacuum_checkpoints()` — сжатие файла (`VACUUM`), если БД разрослась.
"""
from __future__ import annotations

import sqlite3
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path

DEFAULT_BACKUP_KEEP = 5
BACKUP_PREFIX = "checkpoints-"
BACKUP_SUFFIX = ".sqlite3"


@dataclass
class ThreadStorage:
    """Сколько места занял один поток в чекпоинт-БД."""

    thread_id: str
    checkpoints: int
    write_rows: int
    bytes: int

    def as_dict(self) -> dict:
        return {
            "thread_id": self.thread_id,
            "checkpoints": self.checkpoints,
            "write_rows": self.write_rows,
            "bytes": self.bytes,
        }


@dataclass
class StorageReport:
    """Отчёт по чекпоинт-БД: файл целиком + разбивка по потокам."""

    path: Path
    size_bytes: int
    threads: list[ThreadStorage] = field(default_factory=list)
    error: str = ""

    @property
    def total_checkpoints(self) -> int:
        return sum(t.checkpoints for t in self.threads)

    @property
    def total_writes(self) -> int:
        return sum(t.write_rows for t in self.threads)

    def as_dict(self) -> dict:
        return {
            "path": str(self.path),
            "size_bytes": self.size_bytes,
            "size_mb": round(self.size_bytes / (1024 * 1024), 2),
            "total_checkpoints": self.total_checkpoints,
            "total_writes": self.total_writes,
            "threads": [t.as_dict() for t in self.threads],
            "error": self.error,
        }


def _connect_ro(db_path: Path | str) -> sqlite3.Connection:
    """Только чтение: отчёт не должен блокировать живой граф и менять файл."""
    return sqlite3.connect(f"file:{Path(db_path).as_posix()}?mode=ro", uri=True)


def storage_report(db_path: Path | str) -> StorageReport:
    """Размер БД и вес каждого потока. Отсутствующая/битая БД — не падение."""
    p = Path(db_path)
    if not p.exists():
        return StorageReport(path=p, size_bytes=0, error="файл чекпоинт-БД не найден")
    size = p.stat().st_size
    try:
        conn = _connect_ro(p)
    except sqlite3.Error as exc:  # pragma: no cover - защита от экзотики ФС
        return StorageReport(path=p, size_bytes=size, error=str(exc))
    try:
        rows = conn.execute(
            """
            select c.thread_id,
                   count(distinct c.checkpoint_id) as checkpoints,
                   sum(length(c.checkpoint) + coalesce(length(c.metadata), 0)) as bytes
              from checkpoints c
             group by c.thread_id
             order by bytes desc
            """
        ).fetchall()
        writes: dict[str, int] = {
            str(tid): int(cnt)
            for tid, cnt in conn.execute(
                "select thread_id, count(*) from writes group by thread_id"
            ).fetchall()
        }
    except sqlite3.Error as exc:
        return StorageReport(path=p, size_bytes=size, error=str(exc))
    finally:
        conn.close()

    threads = [
        ThreadStorage(
            thread_id=str(tid),
            checkpoints=int(cnt or 0),
            write_rows=writes.get(str(tid), 0),
            bytes=int(size or 0),
        )
        for tid, cnt, size in rows
    ]
    return StorageReport(path=p, size_bytes=size, threads=threads)


def _backup_name(now: datetime) -> str:
    return f"{BACKUP_PREFIX}{now.strftime('%Y%m%d-%H%M%S')}{BACKUP_SUFFIX}"


def _remove_backup(path: Path) -> list[str]:
    """Удалить копию вместе с её `-wal`/`-shm` (L31, живая проверка).

    Копия наследует WAL-режим источника, поэтому рядом с ней живут
    `*.sqlite3-wal` и `*.sqlite3-shm`. Если удалить только сам файл, в каталоге
    бэкапов остаётся осиротевший журнал: место занято, `list_backups` его не
    видит, а восстановление из такой пары может подтянуть чужое состояние.
    """
    removed: list[str] = []
    for suffix in ("-wal", "-shm", ""):
        target = path.with_name(path.name + suffix) if suffix else path
        if not target.exists():
            continue
        try:
            target.unlink()
        except OSError:  # pragma: no cover - защита от прав/ФС
            continue
        removed.append(target.name)
    return removed


def list_backups(backup_dir: Path | str) -> list[Path]:
    """Копии от самой свежей к самой старой (по имени — в нём дата и время)."""
    d = Path(backup_dir)
    if not d.exists():
        return []
    files = [p for p in d.glob(f"{BACKUP_PREFIX}*{BACKUP_SUFFIX}") if p.is_file()]
    return sorted(files, key=lambda p: p.name, reverse=True)


def backup_checkpoints(
    db_path: Path | str,
    backup_dir: Path | str,
    keep: int = DEFAULT_BACKUP_KEEP,
    now: datetime | None = None,
) -> dict:
    """Онлайн-бэкап чекпоинт-БД + ротация старых копий.

    `sqlite3.Connection.backup()` — это не copy: он согласован с открытыми
    транзакциями, поэтому копию можно снимать на работающем графе. `keep <= 0`
    отключает ротацию (копии копятся, ничего не удаляем).
    """
    src = Path(db_path)
    if not src.exists():
        return {
            "ok": False,
            "error": f"чекпоинт-БД не найдена: {src}",
            "backup_dir": str(backup_dir),
        }
    out_dir = Path(backup_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    stamp = now or datetime.now(UTC)
    dest = out_dir / _backup_name(stamp)
    try:
        with sqlite3.connect(f"file:{src.as_posix()}?mode=ro", uri=True) as src_conn:
            with sqlite3.connect(str(dest)) as dst_conn:
                src_conn.backup(dst_conn)
    except sqlite3.Error as exc:
        return {
            "ok": False,
            "error": f"бэкап не удался: {exc}",
            "backup_dir": str(out_dir),
            "path": str(dest),
        }

    removed: list[str] = []
    if keep > 0:
        for old in list_backups(out_dir)[keep:]:
            removed.extend(_remove_backup(old))
    return {
        "ok": True,
        "path": str(dest),
        "size_bytes": dest.stat().st_size,
        "source_bytes": src.stat().st_size,
        "kept": len(list_backups(out_dir)),
        "removed": removed,
        "backup_dir": str(out_dir),
    }


def vacuum_checkpoints(db_path: Path | str) -> dict:
    """Сжать файл после чистки. Занятая БД (живой граф) — честный отказ, не падение."""
    p = Path(db_path)
    if not p.exists():
        return {"ok": False, "error": f"чекпоинт-БД не найдена: {p}"}
    before = p.stat().st_size
    conn = sqlite3.connect(str(p), timeout=5.0)
    try:
        conn.execute("VACUUM")
    except sqlite3.Error as exc:
        return {
            "ok": False,
            "error": f"VACUUM не выполнен: {exc}",
            "before_bytes": before,
        }
    finally:
        conn.close()
    after = p.stat().st_size
    return {
        "ok": True,
        "before_bytes": before,
        "after_bytes": after,
        "saved_bytes": max(0, before - after),
    }
