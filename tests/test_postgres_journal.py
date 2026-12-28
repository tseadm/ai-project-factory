"""Тесты публичного инстанса (L74): журналы в Postgres и `docker compose up`.

Проверяем главное обещание шага: **по умолчанию ничего не меняется** (журналы
остаются файлами в `data/`, весь набор L1–L73 проходит без правок), а при
`FACTORY_DATABASE_URL` те же журналы уезжают в Postgres — причём честно:

* недоступная база — это отказ журнала (fail-closed), а не тихая запись в
  локальный файл: иначе веб и воркер снова разъедутся;
* пароль из URL не попадает ни в `/api/config`, ни в текст причины отказа;
* первый запуск с базой переносит существующий файл в Postgres сам.

Настоящего Postgres в тестах нет и быть не должно: драйвер `psycopg`
подменяется фейковым модулем, который помнит документы и строки-события и
отвечает на те же SQL-запросы, что задаёт `journal.py`.
"""

from __future__ import annotations

import json
import types
from pathlib import Path

import pytest

from factory.services import journal

URL = "postgresql://factory:secret-pw@db:5432/factory"
SECRET = "secret-pw"


# --------------------------------------------------------------- фейковый psycopg


class FakeDB:
    """Крошечная имитация Postgres: документы `factory_journals` + `factory_events`."""

    def __init__(self) -> None:
        self.journals: dict[str, str] = {}
        self.events: list[tuple[int, str, str]] = []
        self.sql: list[str] = []
        self.connects = 0
        self.last_kwargs: dict = {}
        self.fail: Exception | None = None
        self._next_id = 1

    # --- подключение
    def connect(self, url: str, **kwargs: object) -> _Conn:
        self.connects += 1
        self.last_kwargs = dict(kwargs)
        if self.fail is not None:
            raise self.fail
        return _Conn(self, url, kwargs)

    # --- запросы
    def run(self, sql: str, params: tuple) -> tuple[list[tuple], bool]:
        """Вернуть (строки, есть ли описание результата)."""
        self.sql.append(sql)
        q = " ".join(sql.split())
        if q.startswith("CREATE"):
            return [], False
        if q.startswith("SELECT 1"):
            return [(1,)], True
        if q.startswith("SELECT data FROM factory_journals"):
            name = str(params[0])
            if name not in self.journals:
                return [], True
            return [(self.journals[name],)], True
        if q.startswith("INSERT INTO factory_journals"):
            name, payload = str(params[0]), str(params[1])
            self.journals[name] = payload
            return [], False
        if q.startswith("INSERT INTO factory_events"):
            name, payload = str(params[0]), str(params[1])
            row_id = self._next_id
            self._next_id += 1
            self.events.append((row_id, name, payload))
            return [(row_id,)], True
        if q.startswith("SELECT payload FROM factory_events"):
            name = str(params[0])
            limit = int(params[1]) if len(params) > 1 else 0
            rows = [p for (_i, n, p) in sorted(self.events, reverse=True) if n == name]
            if limit > 0:
                rows = rows[:limit]
            return [(p,) for p in rows], True
        raise AssertionError(f"неождаемый запрос в тесте: {q}")


class _Cursor:
    def __init__(self, db: FakeDB) -> None:
        self._db = db
        self.description: list | None = None
        self._rows: list[tuple] = []

    def execute(self, sql: str, params: tuple = ()) -> None:
        rows, has = self._db.run(sql, tuple(params or ()))
        self._rows = rows
        self.description = [("col",)] if has else None

    def fetchall(self) -> list[tuple]:
        return list(self._rows)

    def close(self) -> None:
        return None


class _Conn:
    def __init__(self, db: FakeDB, url: str, kwargs: dict) -> None:
        self._db = db
        self.url = url
        self.kwargs = kwargs
        self.closed = False

    def cursor(self) -> _Cursor:
        return _Cursor(self._db)

    def close(self) -> None:
        self.closed = True


@pytest.fixture(autouse=True)
def _clean_journal_state():
    """Соединение и «отказ» — состояние модуля: между тестами его надо забыть."""
    journal.reset()
    try:
        yield
    finally:
        journal.reset()


@pytest.fixture()
def fake_pg(tmp_path, monkeypatch):
    """Postgres включён, драйвер — фейковый (никакой сети)."""
    db = FakeDB()
    monkeypatch.setattr(journal, "_driver", lambda: types.SimpleNamespace(connect=db.connect))
    monkeypatch.setenv("FACTORY_DATABASE_URL", URL)
    return db


@pytest.fixture()
def file_state(tmp_path, monkeypatch):
    """По умолчанию: `FACTORY_DATABASE_URL` не задан — журналы на файлах."""
    monkeypatch.delenv("FACTORY_DATABASE_URL", raising=False)
    return tmp_path


# ------------------------------------------------------------------ по умолчанию


def test_file_backend_is_the_default(file_state):
    """Без `FACTORY_DATABASE_URL` журналы — файлы: поведение L1–L73 не меняется."""
    assert journal.configured() is False
    assert journal.available() is False
    status = journal.status()
    assert status["backend"] == "file"
    assert status["configured"] is False

    path = file_state / "accounts.json"
    assert journal.write(journal.ACCOUNTS, path, {"accounts": {}, "tokens": {}}) is True
    assert path.is_file()
    assert journal.read(journal.ACCOUNTS, path) == {"accounts": {}, "tokens": {}}


def test_events_stay_jsonl_without_database(file_state):
    """Строки-события без базы дописываются в JSONL, как раньше."""
    path = file_state / "product_events.jsonl"
    assert journal.append_row(journal.PRODUCT_EVENTS, path, {"kind": "run_started"}) is True
    assert journal.append_row(journal.PRODUCT_EVENTS, path, {"kind": "released"}) is True
    rows = journal.read_rows(journal.PRODUCT_EVENTS, path)
    assert [r["kind"] for r in rows] == ["run_started", "released"]
    assert journal.read_rows(journal.PRODUCT_EVENTS, path, limit=1) == [{"kind": "released"}]


def test_missing_journal_reads_as_none(file_state):
    """Пустой журнал — `None`, а не исключение: «аккаунтов просто нет»."""
    assert journal.read(journal.ACCOUNTS, file_state / "нет-такого.json") is None


# ------------------------------------------------------------- включённый Postgres


def test_documents_go_to_the_table_not_the_disk(fake_pg, tmp_path):
    """Запись уходит в `factory_journals`; локальный файл не создаётся."""
    path = tmp_path / "accounts.json"
    assert journal.write(journal.ACCOUNTS, path, {"accounts": {"a": 1}}) is True
    assert not path.exists(), "журнал не должен утекать в локальный файл при включённой базе"
    assert journal.ACCOUNTS in fake_pg.journals
    assert journal.read(journal.ACCOUNTS, path) == {"accounts": {"a": 1}}
    assert any("ON CONFLICT" in " ".join(sql.split()) for sql in fake_pg.sql)


def test_events_go_to_the_table_and_keep_chronological_order(fake_pg, tmp_path):
    """События воронки — строки `factory_events`; выборка снова в хронологии."""
    path = tmp_path / "product_events.jsonl"
    for kind in ("run_started", "preview_ready", "released"):
        assert journal.append_row(journal.PRODUCT_EVENTS, path, {"kind": kind}) is True
    rows = journal.read_rows(journal.PRODUCT_EVENTS, path)
    assert [r["kind"] for r in rows] == ["run_started", "preview_ready", "released"]
    assert journal.read_rows(journal.PRODUCT_EVENTS, path, limit=2) == [
        {"kind": "preview_ready"},
        {"kind": "released"},
    ]


def test_first_run_moves_the_existing_file_into_the_base(fake_pg, tmp_path):
    """Переезд «один `docker compose up`»: файл на диске становится первой версией."""
    path = tmp_path / "billing.json"
    path.write_text(json.dumps({"sessions": {"cs_1": {"credits": 5}}}), encoding="utf-8")

    assert journal.read(journal.BILLING, path) == {"sessions": {"cs_1": {"credits": 5}}}
    assert journal.BILLING in fake_pg.journals, "первый запуск обязан перенести файл в базу"


def test_status_reports_a_connected_base(fake_pg):
    """`journal.status()` — «да, Postgres, и он отвечает», без адреса и пароля."""
    status = journal.status()
    assert status["backend"] == "postgres"
    assert status["configured"] is True
    assert status["connected"] is True
    assert status["detail"] == ""
    assert SECRET not in json.dumps(status)


# ------------------------------------------------------------------- честный отказ


def test_unavailable_base_fails_closed_instead_of_writing_a_file(fake_pg, tmp_path):
    """База включена, но недоступна: запись — `False`, чтение — `JournalUnavailable`."""
    fake_pg.fail = RuntimeError("connection refused")
    path = tmp_path / "accounts.json"

    assert journal.write(journal.ACCOUNTS, path, {"accounts": {}}) is False
    assert not path.exists(), "fail-closed: локальная копия разошлась бы с базой"
    with pytest.raises(journal.JournalUnavailable):
        journal.read(journal.ACCOUNTS, path)
    with pytest.raises(journal.JournalUnavailable):
        journal.read_rows(journal.PRODUCT_EVENTS, tmp_path / "events.jsonl")


def test_missing_driver_is_named_in_the_reason(monkeypatch, tmp_path):
    """Без пакета `psycopg` владелец видит, что именно установить."""
    monkeypatch.setattr(journal, "_driver", lambda: None)
    monkeypatch.setenv("FACTORY_DATABASE_URL", URL)

    assert journal.configured() is True
    assert journal.available() is False
    status = journal.status()
    assert status["backend"] == "postgres"
    assert status["connected"] is False
    assert "psycopg" in status["detail"]
    assert SECRET not in json.dumps(status), "пароль не показываем даже в причине отказа"


def test_failed_connect_is_not_hammered_on_every_call(fake_pg, tmp_path):
    """Недоступную базу не долбим на каждый запрос: пауза между попытками."""
    fake_pg.fail = RuntimeError("нет сервера")
    path = tmp_path / "accounts.json"
    for _ in range(3):
        assert journal.write(journal.ACCOUNTS, path, {"accounts": {}}) is False
    assert fake_pg.connects == 1, "повторные попытки должны упираться в паузу"


def test_schema_is_created_on_connect(fake_pg, tmp_path):
    """Схему заводит сама фабрика: `docker compose up` не требует ручных шагов."""
    assert journal.ensure_schema() is True
    joined = " ".join(" ".join(sql.split()) for sql in fake_pg.sql)
    assert "CREATE TABLE IF NOT EXISTS factory_journals" in joined
    assert "CREATE TABLE IF NOT EXISTS factory_events" in joined
    assert "factory_events_name_id" in joined


def test_connections_never_prepare_statements(fake_pg):
    """Пулер (Neon `-pooler`, Supabase :6543) — PgBouncer в режиме транзакций.

    Он не держит серверный prepared statement между транзакциями, поэтому
    psycopg не должен их готовить (по умолчанию — после 5 повторов одного SQL,
    а платить за это «prepared statement does not exist» в бою).
    """
    assert journal.ensure_schema() is True
    assert "prepare_threshold" in fake_pg.last_kwargs
    assert fake_pg.last_kwargs["prepare_threshold"] is None
    assert fake_pg.last_kwargs["autocommit"] is True
    assert fake_pg.last_kwargs["connect_timeout"] == journal.CONNECT_TIMEOUT_SECONDS


# ------------------------------------------------- журналы фабрики через новый слой


def test_accounts_and_billing_use_the_shared_journal(fake_pg, tmp_path):
    """Аккаунты и оплаты идут через общий носитель: это и есть смысл L74."""
    from factory.services.accounts import AccountStore
    from factory.services.billing import BillingLedger

    accounts_path = tmp_path / "accounts.json"
    store = AccountStore(accounts_path)
    made = store.ensure("Owner@Example.com", credits=3)
    assert made is not None
    assert not accounts_path.exists()
    assert journal.ACCOUNTS in fake_pg.journals
    assert store.get(made.slug) is not None, "аккаунт читается из базы другим процессом"

    billing_path = tmp_path / "billing.json"
    ledger = BillingLedger(billing_path)
    assert ledger.record("cs_1", slug=made.slug, credits=5, amount_total=1900) is True
    assert not billing_path.exists()
    assert ledger.seen("cs_1") is True
    assert ledger.get("cs_1")["credits"] == 5


def test_product_metrics_events_land_in_the_events_table(fake_pg, monkeypatch, tmp_path):
    """Продуктовые события L73 — в `factory_events`, чтение метрик их видит."""
    from factory.services import product_metrics

    monkeypatch.setenv("FACTORY_PRODUCT_EVENTS_PATH", str(tmp_path / "product_events.jsonl"))

    class _S:
        product_events_path = tmp_path / "product_events.jsonl"

    settings = _S()
    assert product_metrics.record_run_started(settings, "p-l74", account="owner") is True
    assert product_metrics.record_released(settings, "p-l74", account="owner") is True
    assert not (tmp_path / "product_events.jsonl").exists()
    assert [e.kind for e in product_metrics.load(settings)] == ["run_started", "released"]


def test_sent_log_refuses_to_pretend_a_letter_was_tracked(fake_pg, tmp_path):
    """Письмо не считается отправленным, если журнал отправок не прочитался."""
    from factory.services.sentlog import LedgerError, SentLedger

    fake_pg.fail = RuntimeError("база пропала")
    ledger = SentLedger(tmp_path / "outreach_sent.json")
    with pytest.raises(LedgerError):
        ledger.record("owner@shop.ru", subject="привет")
    # Недоступная база — не «битый файл»: спасать в .broken нечего.
    assert not (tmp_path / "outreach_sent.json.broken").exists()


def test_optout_store_refuses_to_pretend_it_suppressed(fake_pg, tmp_path):
    """Список отказов недоступен — отказ записи виден, а не «забыли»."""
    from factory.services.optout import OptOutStore, OptOutStoreError

    fake_pg.fail = RuntimeError("база пропала")
    store = OptOutStore(tmp_path / "optout.json")
    with pytest.raises(OptOutStoreError):
        store.suppress("owner@shop.ru")


def test_mail_pool_registry_reads_the_same_journal(fake_pg, tmp_path):
    """Реестр ящиков тоже в журнале: иначе у веб-инстанса был бы свой пул."""
    from factory.services.mail import load_accounts

    path = tmp_path / "mail_accounts.json"
    assert journal.write(
        journal.MAIL_ACCOUNTS,
        path,
        [{"from": "sender@example.com", "host": "smtp.example.com", "password": "pw"}],
    )
    assert not path.exists()
    accounts = load_accounts(path)
    assert [a.sender for a in accounts] == ["sender@example.com"]


# ------------------------------------------------------------------- веб-слой


def _client(tmp_path, monkeypatch):
    """Изолированный TestClient (как в `test_web.py`), но со своим окружением."""
    monkeypatch.setenv("FACTORY_ENV", "test")
    monkeypatch.setenv("FACTORY_LLM_BACKEND", "mock")
    monkeypatch.setenv("FACTORY_AUTO_APPROVE_GATES", "true")
    monkeypatch.setenv("FACTORY_CHECKPOINT_DB_PATH", str(tmp_path / "ckpt.sqlite3"))
    monkeypatch.setenv("FACTORY_WORKDIR_ROOT", str(tmp_path / "projects"))
    monkeypatch.setenv("FACTORY_GATES_DIR", str(tmp_path / "gates"))
    monkeypatch.chdir(tmp_path)

    from factory.config import clear_settings_cache

    clear_settings_cache()
    from fastapi.testclient import TestClient

    from factory.web.app import app

    return TestClient(app)


def test_api_config_shows_the_file_backend_by_default(tmp_path, monkeypatch):
    """Владелец видит в `/api/config`, куда пишутся журналы."""
    monkeypatch.delenv("FACTORY_DATABASE_URL", raising=False)
    with _client(tmp_path, monkeypatch) as client:
        resp = client.get("/api/config")
    assert resp.status_code == 200
    body = resp.json()
    assert body["journal"]["backend"] == "file"
    assert body["journal"]["configured"] is False


def test_api_config_shows_postgres_without_leaking_the_password(tmp_path, monkeypatch):
    """С базой `/api/config` показывает «postgres, подключён», но не адрес с паролем."""
    db = FakeDB()
    monkeypatch.setattr(journal, "_driver", lambda: types.SimpleNamespace(connect=db.connect))
    monkeypatch.setenv("FACTORY_DATABASE_URL", URL)
    with _client(tmp_path, monkeypatch) as client:
        resp = client.get("/api/config")
    assert resp.status_code == 200
    body = resp.json()
    assert body["journal"]["backend"] == "postgres"
    assert body["journal"]["connected"] is True
    assert SECRET not in resp.text, "пароль базы не должен попасть в публичный конфиг"


# --------------------------------------------------------------- обвязка запуска


def _text(name: str) -> str:
    root = Path(__file__).resolve().parent.parent
    return (root / name).read_text(encoding="utf-8")


def test_compose_brings_up_the_factory_with_a_base():
    """Один `docker compose up`: Postgres + фабрика, ждущая готовности базы."""
    compose = _text("compose.yaml")
    assert "postgres" in compose
    assert "FACTORY_DATABASE_URL" in compose
    assert "service_healthy" in compose, "фабрика не должна стартовать раньше базы"
    assert "docker compose up" in compose, "инструкция запуска — в самом файле"
    assert "factory-data:" in compose, "данные (чекпоинты, проекты) остаются на volume"


def test_compose_is_documented_in_the_env_example():
    """Переменная объяснена там, где владелец ищет настройки."""
    env_example = _text(".env.example")
    assert "FACTORY_DATABASE_URL" in env_example
    assert "[postgres]" in env_example, "владелец должен знать, какой extra поставить"


def test_docker_image_carries_the_postgres_driver():
    """В образе драйвер уже есть: compose не должен доустанавливать пакеты руками."""
    dockerfile = _text("Dockerfile")
    assert '".[postgres]"' in dockerfile
