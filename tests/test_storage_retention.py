"""Ретеншен чекпоинт-БД (L31): отчёт, онлайн-бэкап с ротацией, сжатие.

Дыра, которую закрывает L31: чекпоинт-БД растёт монотонно (64 МБ на 16 живых
потоков, один real-10 — 29 МБ), бэкапа не было вообще, а «сколько весит поток»
неоткуда было узнать. Модуль [`services/storage.py`](src/factory/services/storage.py)
даёт отчёт, онлайн-бэкап через sqlite backup API (безопасен на работающем графе,
в отличие от copy) с ротацией и VACUUM; CLI — `factory storage report|backup|vacuum`.
"""

from __future__ import annotations

import json
import os
import sqlite3
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from typer.testing import CliRunner

from factory.services.storage import (
    DEFAULT_BACKUP_KEEP,
    backup_checkpoints,
    list_backups,
    storage_report,
    vacuum_checkpoints,
)

_SCHEMA = """
create table checkpoints (
    thread_id text, checkpoint_ns text, checkpoint_id text,
    checkpoint blob, metadata blob
);
create table writes (
    thread_id text, checkpoint_ns text, checkpoint_id text,
    task_id text, idx integer, channel text, value blob
);
"""


def _ckpt_db(path: Path, threads: dict[str, tuple[int, int]] | None = None) -> Path:
    """Синтетическая чекпоинт-БД: {thread_id: (сколько чекпоинтов, байт в каждом)}."""
    threads = threads or {"real-10": (3, 4096), "real-7": (1, 512)}
    conn = sqlite3.connect(str(path))
    try:
        conn.executescript(_SCHEMA)
        for thread_id, (count, size) in threads.items():
            for i in range(count):
                conn.execute(
                    "insert into checkpoints values (?,?,?,?,?)",
                    (thread_id, "", f"c-{thread_id}-{i}", b"x" * size, b"{}"),
                )
                conn.execute(
                    "insert into writes values (?,?,?,?,?,?,?)",
                    (thread_id, "", f"c-{thread_id}-{i}", "t1", 0, "messages", b"y" * 16),
                )
        conn.commit()
    finally:
        conn.close()
    return path


# ------------------------------------------------------------------- отчёт


def test_storage_report_groups_by_thread(tmp_path):
    db = _ckpt_db(tmp_path / "ckpt.sqlite3")
    report = storage_report(db)

    assert report.error == ""
    assert report.size_bytes == db.stat().st_size
    assert [t.thread_id for t in report.threads] == ["real-10", "real-7"]  # тяжёлый первым
    assert report.threads[0].checkpoints == 3
    assert report.threads[0].write_rows == 3
    assert report.threads[0].bytes > report.threads[1].bytes
    assert report.total_checkpoints == 4
    assert report.as_dict()["size_mb"] >= 0


def test_storage_report_missing_db_is_not_a_crash(tmp_path):
    report = storage_report(tmp_path / "нет.sqlite3")
    assert report.error
    assert report.threads == []
    assert report.as_dict()["total_checkpoints"] == 0


def test_storage_report_broken_db_reports_error_not_raises(tmp_path):
    broken = tmp_path / "broken.sqlite3"
    broken.write_bytes(b"this is not a sqlite file")
    report = storage_report(broken)
    assert report.error
    assert report.threads == []


# ------------------------------------------------------------------- бэкап


def test_backup_creates_a_readable_copy(tmp_path):
    db = _ckpt_db(tmp_path / "ckpt.sqlite3")
    result = backup_checkpoints(db, tmp_path / "backups", keep=5)

    assert result["ok"] is True
    copy = Path(result["path"])
    assert copy.exists() and result["kept"] == 1
    conn = sqlite3.connect(str(copy))
    try:
        rows = conn.execute("select count(*) from checkpoints").fetchone()[0]
    finally:
        conn.close()
    assert rows == 4


def test_backup_rotates_to_keep(tmp_path):
    db = _ckpt_db(tmp_path / "ckpt.sqlite3")
    backups = tmp_path / "backups"
    base = datetime(2026, 1, 1, tzinfo=UTC)
    for i in range(4):
        result = backup_checkpoints(db, backups, keep=2, now=base + timedelta(minutes=i))
        assert result["ok"] is True

    kept = list_backups(backups)
    assert len(kept) == 2
    assert result["removed"]  # старые копии названы в отчёте, а не удалены молча
    assert kept[0].name == "checkpoints-20260101-000300.sqlite3"  # самая свежая первой


def test_rotation_removes_sidecar_files(tmp_path):
    """Копия наследует WAL источника: ротация не должна оставлять -wal/-shm сиротами."""
    db = _ckpt_db(tmp_path / "ckpt.sqlite3")
    backups = tmp_path / "backups"
    base = datetime(2026, 1, 1, tzinfo=UTC)
    first = backup_checkpoints(db, backups, keep=1, now=base)
    for suffix in ("-wal", "-shm"):  # как будто по копии прошёл читатель sqlite
        Path(first["path"] + suffix).write_bytes(b"")
    second = backup_checkpoints(db, backups, keep=1, now=base + timedelta(minutes=1))

    assert len(list_backups(backups)) == 1
    assert sorted(second["removed"]) == sorted([
        Path(first["path"]).name,
        Path(first["path"]).name + "-wal",
        Path(first["path"]).name + "-shm",
    ])
    assert list(backups.glob("*.sqlite3-*")) == []
    assert list(backups.glob("checkpoints-*.sqlite3")) == [Path(second["path"])]


def test_backup_keep_zero_disables_rotation(tmp_path):
    db = _ckpt_db(tmp_path / "ckpt.sqlite3")
    backups = tmp_path / "backups"
    base = datetime(2026, 1, 1, tzinfo=UTC)
    for i in range(4):
        backup_checkpoints(db, backups, keep=0, now=base + timedelta(minutes=i))
    assert len(list_backups(backups)) == 4


def test_backup_missing_db_refuses_honestly(tmp_path):
    result = backup_checkpoints(tmp_path / "нет.sqlite3", tmp_path / "backups")
    assert result["ok"] is False
    assert "не найдена" in result["error"]
    assert list_backups(tmp_path / "backups") == []


def test_backup_of_live_db_is_consistent(tmp_path):
    """backup API читает БД, которую прямо сейчас пишут: копия не битая."""
    db = tmp_path / "ckpt.sqlite3"
    writer = sqlite3.connect(str(db))
    try:
        writer.executescript(_SCHEMA)
        writer.execute(
            "insert into checkpoints values (?,?,?,?,?)",
            ("live", "", "c1", b"a" * 1024, b"{}"),
        )
        writer.commit()
        result = backup_checkpoints(db, tmp_path / "backups", keep=3)
        assert result["ok"] is True
        # пишем ещё — копия уже снята и не должна измениться
        writer.execute(
            "insert into checkpoints values (?,?,?,?,?)",
            ("live", "", "c2", b"b" * 1024, b"{}"),
        )
        writer.commit()
    finally:
        writer.close()
    conn = sqlite3.connect(result["path"])
    try:
        rows = conn.execute("select count(*) from checkpoints").fetchone()[0]
    finally:
        conn.close()
    assert rows == 1
    assert storage_report(db).threads[0].checkpoints == 2


def test_default_backup_keep_is_five(tmp_path):
    assert DEFAULT_BACKUP_KEEP == 5


# ------------------------------------------------------------------- vacuum


def test_vacuum_shrinks_db_after_delete(tmp_path):
    db = _ckpt_db(tmp_path / "ckpt.sqlite3", {"heavy": (20, 8192)})
    conn = sqlite3.connect(str(db))
    try:
        conn.execute("delete from checkpoints")
        conn.commit()
    finally:
        conn.close()
    result = vacuum_checkpoints(db)
    assert result["ok"] is True
    assert result["after_bytes"] < result["before_bytes"]
    assert result["saved_bytes"] == result["before_bytes"] - result["after_bytes"]


def test_vacuum_missing_db_refuses(tmp_path):
    result = vacuum_checkpoints(tmp_path / "нет.sqlite3")
    assert result["ok"] is False
    assert "не найдена" in result["error"]


# ------------------------------------------------------------------- конфиг


def test_backup_dir_follows_the_tenant(tmp_path):
    from factory.config import Settings

    settings = Settings(tenant_id="beta", llm_backend="mock")
    assert settings.backup_dir.parts[-2:] == ("beta", "backups")
    assert settings.checkpoint_backup_keep == 5
    assert Settings(llm_backend="mock").backup_dir.parts[-1] == "backups"


# --------------------------------------------------------------------- CLI

_ENV_KEYS = (
    "FACTORY_ENV",
    "FACTORY_LLM_BACKEND",
    "FACTORY_CHECKPOINT_DB_PATH",
    "FACTORY_BACKUP_DIR",
    "FACTORY_CHECKPOINT_BACKUP_KEEP",
    "FACTORY_GATES_DIR",
    "FACTORY_WORKDIR_ROOT",
)


@pytest.fixture()
def storage_env(tmp_path):
    for key in _ENV_KEYS:
        os.environ.pop(key, None)
    os.environ["FACTORY_ENV"] = "test"
    os.environ["FACTORY_LLM_BACKEND"] = "mock"
    os.environ["FACTORY_CHECKPOINT_DB_PATH"] = str(tmp_path / "ckpt.sqlite3")
    os.environ["FACTORY_BACKUP_DIR"] = str(tmp_path / "backups")
    os.environ["FACTORY_GATES_DIR"] = str(tmp_path / "gates")
    os.environ["FACTORY_WORKDIR_ROOT"] = str(tmp_path / "projects")
    from factory.config import clear_settings_cache

    clear_settings_cache()
    _ckpt_db(tmp_path / "ckpt.sqlite3")
    yield tmp_path
    for key in _ENV_KEYS:
        os.environ.pop(key, None)
    clear_settings_cache()


def test_cli_storage_report_json(storage_env):
    from factory.cli import app

    result = CliRunner().invoke(app, ["storage", "report", "--json"])
    assert result.exit_code == 0, result.output
    payload = json.loads(result.stdout)
    assert payload["total_checkpoints"] == 4
    assert payload["threads"][0]["thread_id"] == "real-10"


def test_cli_storage_report_human(storage_env):
    from factory.cli import app

    result = CliRunner().invoke(app, ["storage", "report"])
    assert result.exit_code == 0, result.output
    assert "real-10" in result.stdout
    assert "копий нет" in result.stdout  # честно про отсутствие бэкапа


def test_cli_storage_backup_then_report_sees_copy(storage_env):
    from factory.cli import app

    backup = CliRunner().invoke(app, ["storage", "backup", "--json"])
    assert backup.exit_code == 0, backup.output
    assert json.loads(backup.stdout)["ok"] is True

    report = CliRunner().invoke(app, ["storage", "report"])
    assert report.exit_code == 0, report.output
    assert "копий в" in report.stdout


def test_cli_storage_backup_rotates_through_keep(storage_env):
    from factory.cli import app

    runner = CliRunner()
    for _ in range(3):
        assert runner.invoke(app, ["storage", "backup", "--keep", "1"]).exit_code == 0
    kept = list_backups(storage_env / "backups")
    assert len(kept) == 1


def test_cli_storage_vacuum_json(storage_env):
    from factory.cli import app

    result = CliRunner().invoke(app, ["storage", "vacuum", "--json"])
    assert result.exit_code == 0, result.output
    payload = json.loads(result.stdout)
    assert payload["ok"] is True
    assert payload["saved_bytes"] >= 0


def test_cli_storage_backup_without_db_exits_nonzero(tmp_path, monkeypatch):
    from factory.cli import app
    from factory.config import clear_settings_cache

    monkeypatch.setenv("FACTORY_CHECKPOINT_DB_PATH", str(tmp_path / "нет.sqlite3"))
    monkeypatch.setenv("FACTORY_BACKUP_DIR", str(tmp_path / "backups"))
    monkeypatch.setenv("FACTORY_LLM_BACKEND", "mock")
    clear_settings_cache()
    try:
        result = CliRunner().invoke(app, ["storage", "backup"])
        assert result.exit_code == 1
    finally:
        clear_settings_cache()
