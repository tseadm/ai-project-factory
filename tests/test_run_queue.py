"""Тесты очереди забегов (L75): общая таблица, `SKIP LOCKED` и воркер.

Главное обещание шага: **пока `FACTORY_DATABASE_URL` не задан, всё как раньше**
— потолок `max_parallel_projects` считает потоки процесса, забег поднимает веб.
Как только база задана, забег становится строкой `factory_runs`: веб его только
ставит в очередь, а выполняет воркер (`factory worker`), причём ровно один.

Отдельно проверяем то, ради чего шаг и делался: **забег на гейте слот не
занимает**. Он паркуется (`waiting_gate`), и воркер сразу берёт следующий;
решение гейта возвращает забег в очередь.

Настоящего Postgres в тестах нет: SQL-транспорт очереди (`run_queue._sql`)
подменяется фейком, который ведёт те же строки и переходы статусов.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from factory.services import journal, run_queue

URL = "postgresql://factory:secret-pw@db:5432/factory"
SECRET = "secret-pw"


# ------------------------------------------------------- фейковая база очереди


def _row_tuple(row: dict) -> tuple:
    """Строка `factory_runs` в порядке колонок `_RUN_COLUMNS`."""
    return (
        row["run_id"],
        row["thread_id"],
        row["tenant"],
        row["status"],
        row["priority"],
        row["worker"],
        row["attempts"],
        row["gate_id"],
        row["error"],
        json.dumps(row["payload"], ensure_ascii=False),
        row["created_at"],
        row["started_at"],
        row["finished_at"],
    )


class FakeRuns:
    """Очередь в памяти: те же переходы статусов, что делают SQL-запросы очереди."""

    def __init__(self) -> None:
        self.rows: list[dict] = []
        self.sql: list[str] = []
        self.fail = False

    def __call__(self, sql: str, params: tuple = ()) -> list[tuple] | None:
        self.sql.append(sql)
        if self.fail:
            return None
        q = " ".join(sql.split())
        if q.startswith("SELECT 1"):
            return [(1,)]
        if q.startswith("INSERT INTO factory_runs"):
            run_id, thread_id, tenant, priority, payload = params
            row = {
                "id": len(self.rows) + 1,
                "run_id": str(run_id),
                "thread_id": str(thread_id),
                "tenant": str(tenant),
                "status": run_queue.QUEUED,
                "priority": int(priority),
                "worker": "",
                "attempts": 0,
                "gate_id": "",
                "error": "",
                "payload": json.loads(str(payload)),
                "created_at": "2024-01-01T00:00:00+00:00",
                "started_at": "",
                "finished_at": "",
            }
            self.rows.append(row)
            return [_row_tuple(row)]
        if "FOR UPDATE SKIP LOCKED" in q:
            worker = str(params[0])
            for row in sorted(self.rows, key=lambda r: (-r["priority"], r["id"])):
                if row["status"] != run_queue.QUEUED:
                    continue
                row["status"] = run_queue.RUNNING
                row["worker"] = worker
                row["attempts"] += 1
                row["started_at"] = "2024-01-01T00:00:01+00:00"
                return [_row_tuple(row)]
            return []
        if "SET status = 'waiting_gate'" in q:
            gate_id, run_id = str(params[0]), str(params[1])
            for row in self.rows:
                if row["run_id"] == run_id and row["status"] == run_queue.RUNNING:
                    row["status"] = run_queue.WAITING_GATE
                    row["gate_id"] = gate_id
                    return [(run_id,)]
            return []
        if "SET status = 'queued', worker = ''" in q:
            if "WHERE thread_id = %s" in q:
                thread_id = str(params[0])
                keys = [
                    r["run_id"] for r in self.rows
                    if r["thread_id"] == thread_id and r["status"] == run_queue.WAITING_GATE
                ]
                for row in self.rows:
                    if row["run_id"] in keys:
                        row.update(
                            status=run_queue.QUEUED, worker="", gate_id="", error="",
                        )
                return [(key,) for key in keys]
            run_id = str(params[0])
            for row in self.rows:
                if row["run_id"] == run_id and row["status"] == run_queue.WAITING_GATE:
                    row.update(status=run_queue.QUEUED, worker="", gate_id="", error="")
                    return [(run_id,)]
            return []
        if "SET heartbeat_at" in q:
            run_id = str(params[0])
            return [(run_id,)] if any(r["run_id"] == run_id for r in self.rows) else []
        if q.startswith("UPDATE factory_runs SET status = %s"):
            status, error, run_id = str(params[0]), str(params[1]), str(params[2])
            for row in self.rows:
                if row["run_id"] == run_id:
                    row["status"] = status
                    row["error"] = error
                    row["finished_at"] = "2024-01-01T00:00:02+00:00"
                    return [(run_id,)]
            return []
        if "GROUP BY status" in q:
            counts: dict[str, int] = {}
            for row in self.rows:
                counts[row["status"]] = counts.get(row["status"], 0) + 1
            return [(name, number) for name, number in counts.items()]
        if "GROUP BY worker" in q:
            workers: dict[str, int] = {}
            for row in self.rows:
                if row["status"] == run_queue.RUNNING and row["worker"]:
                    workers[row["worker"]] = workers.get(row["worker"], 0) + 1
            return [(name, number) for name, number in sorted(workers.items())]
        if "ORDER BY id DESC LIMIT" in q:
            limit = int(params[0])
            rows = sorted(self.rows, key=lambda r: -r["id"])[:limit]
            return [
                (
                    r["run_id"], r["thread_id"], r["tenant"], r["status"],
                    r["worker"], r["gate_id"], r["created_at"],
                )
                for r in rows
            ]
        if "FROM factory_runs WHERE run_id = %s" in q:
            run_id = str(params[0])
            for row in self.rows:
                if row["run_id"] == run_id:
                    return [_row_tuple(row)]
            return []
        raise AssertionError(f"неожиданный запрос очереди: {q}")


@pytest.fixture()
def fake_queue(monkeypatch):
    """Очередь включена (URL задан), а SQL уходит в фейк вместо Postgres."""
    from factory.config import clear_settings_cache

    db = FakeRuns()
    monkeypatch.setenv("FACTORY_DATABASE_URL", URL)
    clear_settings_cache()
    monkeypatch.setattr(run_queue, "_sql", db)
    yield db
    clear_settings_cache()


# ------------------------------------------------------------- выключенная очередь


def test_queue_is_off_without_a_database(monkeypatch):
    """Без `FACTORY_DATABASE_URL` очередь выключена — ровно как до L75."""
    from factory.config import clear_settings_cache

    monkeypatch.delenv("FACTORY_DATABASE_URL", raising=False)
    clear_settings_cache()
    assert run_queue.enabled() is False
    snapshot = run_queue.status()
    assert snapshot["enabled"] is False
    assert snapshot["backend"] == "file"
    assert snapshot["slots_busy"] == 0
    assert snapshot["queued"] == 0


def test_put_refuses_when_the_queue_is_off(monkeypatch):
    """Выключенная очередь не делает вид, что забег поставлен."""
    from factory.config import clear_settings_cache

    monkeypatch.delenv("FACTORY_DATABASE_URL", raising=False)
    clear_settings_cache()
    with pytest.raises(run_queue.QueueUnavailable):
        run_queue.put("t-off")


def test_claim_is_silent_when_the_queue_is_off(monkeypatch):
    from factory.config import clear_settings_cache

    monkeypatch.delenv("FACTORY_DATABASE_URL", raising=False)
    clear_settings_cache()
    assert run_queue.claim("w1") is None
    assert run_queue.get("run-anything") is None


def test_switch_off_takes_the_queue_down_with_a_database(fake_queue, monkeypatch):
    """L105: база есть, воркера нет — `FACTORY_RUN_QUEUE=false` снимает очередь.

    Ради этого выключатель и появился: на serverless-стенде `factory worker`
    жить не может, и забег, положенный в таблицу, ждал бы его вечно — клиент
    нажал «старт» и не получил ничего.
    """
    from factory.config import clear_settings_cache

    monkeypatch.setenv("FACTORY_RUN_QUEUE", "false")
    clear_settings_cache()
    assert run_queue.enabled() is False
    snapshot = run_queue.status()
    assert snapshot["enabled"] is False
    assert snapshot["backend"] == "file"
    assert "FACTORY_RUN_QUEUE" in snapshot["detail"], "видно, ЧЕМ очередь выключена"
    with pytest.raises(run_queue.QueueUnavailable):
        run_queue.put("t-stand")
    assert fake_queue.rows == [], "в таблицу ничего не легло — забег пойдёт потоком"


def test_the_switch_does_not_hide_itself_in_status(fake_queue, monkeypatch):
    """`status()` не показывает URL базы, даже когда очередь снята флагом."""
    from factory.config import clear_settings_cache

    monkeypatch.setenv("FACTORY_RUN_QUEUE", "false")
    clear_settings_cache()
    text = json.dumps(run_queue.status(), ensure_ascii=False)
    assert SECRET not in text


def test_default_keeps_the_queue_working(fake_queue, monkeypatch):
    """Без выключателя поведение L75 прежнее: база задана — очередь работает."""
    from factory.config import clear_settings_cache

    monkeypatch.delenv("FACTORY_RUN_QUEUE", raising=False)
    clear_settings_cache()
    assert run_queue.enabled() is True
    assert run_queue.status()["enabled"] is True
    assert run_queue.put("t-on").status == run_queue.QUEUED


# ------------------------------------------------------------------ постановка


def test_put_creates_a_queued_run(fake_queue):
    run = run_queue.put("thread-1", tenant="owner", payload={"mode": "run", "initial": {}})
    assert run.run_id.startswith(run_queue.RUN_ID_PREFIX)
    assert run.thread_id == "thread-1"
    assert run.tenant == "owner"
    assert run.status == run_queue.QUEUED
    assert len(fake_queue.rows) == 1


def test_put_writes_json_into_the_jsonb_column(fake_queue):
    run_queue.put("thread-2", payload={"mode": "quickstart", "idea": "привет"})
    sql = fake_queue.sql[0]
    assert "INSERT INTO factory_runs" in sql
    assert "%s::jsonb" in sql, "payload обязан уходить в JSONB, а не строкой-наугад"
    assert fake_queue.rows[0]["payload"]["idea"] == "привет"


def test_put_requires_a_thread(fake_queue):
    with pytest.raises(ValueError):
        run_queue.put("   ")


def test_put_refuses_when_the_base_is_down(fake_queue):
    """База задана, но молчит — отказ, а не «поставили и забыли»."""
    fake_queue.fail = True
    with pytest.raises(run_queue.QueueUnavailable):
        run_queue.put("thread-3")


# ---------------------------------------------------------------- выдача задач


def test_claim_sql_takes_one_row_and_skips_locked_ones():
    """`SKIP LOCKED` — главная гарантия шага: два воркера не возьмут один забег."""
    sql = " ".join(run_queue.CLAIM_SQL.split())
    assert "FOR UPDATE SKIP LOCKED" in sql
    assert "ORDER BY priority DESC, id" in sql
    assert "LIMIT 1" in sql
    assert "status = 'queued'" in sql, "брать можно только ждущие забеги"


def test_claim_marks_the_run_running_and_counting_attempts(fake_queue):
    run_queue.put("thread-a")
    claimed = run_queue.claim("worker-1")
    assert claimed is not None
    assert claimed.status == run_queue.RUNNING
    assert claimed.worker == "worker-1"
    assert claimed.attempts == 1


def test_claim_gives_different_runs_to_different_workers(fake_queue):
    first = run_queue.put("thread-a")
    second = run_queue.put("thread-b")
    got_a = run_queue.claim("worker-1")
    got_b = run_queue.claim("worker-2")
    assert {got_a.run_id, got_b.run_id} == {first.run_id, second.run_id}
    assert run_queue.claim("worker-3") is None


def test_claim_respects_priority(fake_queue):
    run_queue.put("thread-low", priority=0)
    urgent = run_queue.put("thread-high", priority=5)
    claimed = run_queue.claim("worker-1")
    assert claimed is not None
    assert claimed.run_id == urgent.run_id


def test_claim_returns_none_when_the_queue_is_empty(fake_queue):
    assert run_queue.claim("worker-1") is None


def test_claim_returns_none_when_the_base_is_down(fake_queue):
    run_queue.put("thread-a")
    fake_queue.fail = True
    assert run_queue.claim("worker-1") is None


# ---------------------------------------------------- слот освобождается на гейте


def test_parking_on_a_gate_frees_the_slot(fake_queue):
    """Ради этого шаг и делался: ожидание человека не занимает воркер."""
    run_queue.put("thread-a")
    run = run_queue.claim("worker-1")
    assert run_queue.counts()[run_queue.RUNNING] == 1

    assert run_queue.park(run.run_id, gate_id="gate-1") is True
    by_status = run_queue.counts()
    assert by_status[run_queue.RUNNING] == 0
    assert by_status[run_queue.WAITING_GATE] == 1

    snapshot = run_queue.status()
    assert snapshot["slots_busy"] == 0, "забег на гейте слот не держит"
    assert snapshot["waiting_gate"] == 1
    assert snapshot["workers"] == []


def test_park_only_takes_a_running_run(fake_queue):
    run = run_queue.put("thread-a")
    assert run_queue.park(run.run_id, gate_id="gate-1") is False


def test_park_keeps_the_gate_id(fake_queue):
    run_queue.put("thread-a")
    run = run_queue.claim("worker-1")
    run_queue.park(run.run_id, gate_id="gate-7")
    stored = run_queue.get(run.run_id)
    assert stored is not None
    assert stored.gate_id == "gate-7"
    assert stored.status == run_queue.WAITING_GATE


def test_requeue_returns_the_waiting_run_to_the_queue(fake_queue):
    run_queue.put("thread-a")
    run = run_queue.claim("worker-1")
    run_queue.park(run.run_id, gate_id="gate-1")
    assert run_queue.requeue(run.run_id) is True
    stored = run_queue.get(run.run_id)
    assert stored is not None
    assert stored.status == run_queue.QUEUED
    assert stored.gate_id == ""
    assert run_queue.claim("worker-2") is not None, "забег снова берётся воркером"


def test_requeue_thread_finds_the_waiting_run(fake_queue):
    run_queue.put("thread-a", payload={"mode": "run"})
    run = run_queue.claim("worker-1")
    run_queue.park(run.run_id, gate_id="gate-1")
    assert run_queue.requeue_thread("thread-a") is True
    assert run_queue.requeue_thread("thread-a") is False, "второй раз возвращать нечего"
    assert run_queue.counts()[run_queue.QUEUED] == 1


def test_finish_closes_the_run(fake_queue):
    run_queue.put("thread-a")
    run = run_queue.claim("worker-1")
    assert run_queue.finish(run.run_id) is True
    stored = run_queue.get(run.run_id)
    assert stored is not None
    assert stored.status == run_queue.DONE
    assert stored.finished_at, "время завершения должно быть записано"


def test_finish_records_the_error(fake_queue):
    run_queue.put("thread-a")
    run = run_queue.claim("worker-1")
    assert run_queue.finish(run.run_id, status=run_queue.ERROR, error="упал") is True
    stored = run_queue.get(run.run_id)
    assert stored is not None
    assert stored.status == run_queue.ERROR
    assert stored.error == "упал"


def test_finish_rejects_an_unknown_status(fake_queue):
    with pytest.raises(ValueError):
        run_queue.finish("run-1", status="waiting_gate")


def test_heartbeat_marks_a_live_worker(fake_queue):
    run_queue.put("thread-a")
    run = run_queue.claim("worker-1")
    assert run_queue.heartbeat(run.run_id) is True
    assert run_queue.heartbeat("run-нет-такого") is False


# ------------------------------------------------------------------- статус


def test_status_summarises_the_queue(fake_queue):
    run_queue.put("thread-a")
    run_queue.put("thread-b")
    first = run_queue.claim("worker-1")
    run_queue.park(first.run_id, gate_id="gate-1")
    run_queue.claim("worker-2")

    snapshot = run_queue.status()
    assert snapshot["enabled"] is True
    assert snapshot["backend"] == "postgres"
    assert snapshot["connected"] is True
    assert snapshot["queued"] == 0
    assert snapshot["running"] == 1
    assert snapshot["waiting_gate"] == 1
    assert snapshot["slots_busy"] == 1
    assert snapshot["workers"] == [{"worker": "worker-2", "running": 1}]
    assert len(snapshot["recent"]) == 2


def test_status_never_shows_the_database_password(fake_queue):
    run_queue.put("thread-a")
    text = json.dumps(run_queue.status(), ensure_ascii=False)
    assert SECRET not in text
    assert URL not in text


def test_status_reports_an_unreachable_base(fake_queue):
    fake_queue.fail = True
    snapshot = run_queue.status()
    assert snapshot["enabled"] is True
    assert snapshot["connected"] is False
    assert snapshot["detail"], "причина отказа должна быть названа"
    assert SECRET not in json.dumps(snapshot, ensure_ascii=False)


def test_counts_and_workers_are_empty_when_the_base_is_down(fake_queue):
    fake_queue.fail = True
    assert run_queue.counts() == {}
    assert run_queue.workers() == []
    assert run_queue.recent() == []


# ------------------------------------------------- формат задания для SPA и SSE


def test_job_status_maps_the_queue_states():
    assert run_queue.job_status(run_queue.QUEUED) == "queued"
    assert run_queue.job_status(run_queue.RUNNING) == "running"
    assert run_queue.job_status(run_queue.WAITING_GATE) == "done"
    assert run_queue.job_status(run_queue.DONE) == "done"
    assert run_queue.job_status(run_queue.ERROR) == "error"
    assert run_queue.job_status("что-то незнакомое") == "queued"


def test_as_job_dict_speaks_the_job_format(fake_queue):
    run_queue.put("thread-a")
    run = run_queue.claim("worker-1")
    payload = run.as_job_dict()
    assert payload["job_id"] == run.run_id
    assert payload["thread_id"] == "thread-a"
    assert payload["status"] == "running"
    assert payload["run_status"] == run_queue.RUNNING
    assert payload["worker"] == "worker-1"
    for key in ("created_at", "finished_at", "error", "result"):
        assert key in payload


def test_as_dict_hides_the_owner_payload(fake_queue):
    run = run_queue.put("thread-a", payload={"mode": "quickstart", "initial": {"brief": "секрет"}})
    body = run.as_dict()
    assert "payload" not in body
    assert body["mode"] == "quickstart"
    assert "секрет" not in json.dumps(body, ensure_ascii=False)


# ------------------------------------------------------------------ веб-слой


def _client(tmp_path, monkeypatch):
    """Изолированный TestClient со своим окружением (как в `test_web.py`)."""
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


def test_api_config_reports_the_queue_off_by_default(tmp_path, monkeypatch):
    monkeypatch.delenv("FACTORY_DATABASE_URL", raising=False)
    with _client(tmp_path, monkeypatch) as client:
        resp = client.get("/api/config")
    assert resp.status_code == 200
    queue = resp.json()["queue"]
    assert queue["enabled"] is False
    assert queue["backend"] == "file"


def test_api_queue_endpoint_shows_the_depth(tmp_path, monkeypatch):
    monkeypatch.setenv("FACTORY_DATABASE_URL", URL)
    db = FakeRuns()
    monkeypatch.setattr(run_queue, "_sql", db)
    run_queue.put("thread-a")
    with _client(tmp_path, monkeypatch) as client:
        resp = client.get("/api/queue")
    assert resp.status_code == 200
    body = resp.json()
    assert body["queued"] == 1
    assert SECRET not in resp.text


def test_run_async_enqueues_instead_of_spawning_a_thread(tmp_path, monkeypatch):
    """Очередь включена: веб только ставит забег, граф не запускает."""
    monkeypatch.setenv("FACTORY_DATABASE_URL", URL)
    db = FakeRuns()
    monkeypatch.setattr(run_queue, "_sql", db)
    with _client(tmp_path, monkeypatch) as client:
        resp = client.post(
            "/api/threads/run-async",
            json={"thread_id": "q-1", "brief": "проверка очереди"},
        )
        job = client.get(f"/api/jobs/{resp.json()['job_id']}")
        events = client.get(f"/api/jobs/{resp.json()['job_id']}").json()
    assert resp.status_code == 202, resp.text
    body = resp.json()
    assert body["queue"] == "postgres"
    assert body["status"] == "queued"
    assert body["run_id"] == body["job_id"]
    assert len(db.rows) == 1, "забег должен лежать в общей очереди"
    assert db.rows[0]["thread_id"] == "q-1"
    assert db.rows[0]["payload"]["mode"] == "run"
    assert db.rows[0]["payload"]["initial"]["brief"] == "проверка очереди"
    assert job.status_code == 200
    assert job.json()["run_status"] == run_queue.QUEUED
    assert events["status"] == "queued"


def test_run_async_returns_503_when_the_queue_is_down(tmp_path, monkeypatch):
    monkeypatch.setenv("FACTORY_DATABASE_URL", URL)
    db = FakeRuns()
    db.fail = True
    monkeypatch.setattr(run_queue, "_sql", db)
    with _client(tmp_path, monkeypatch) as client:
        resp = client.post("/api/threads/run-async", json={"thread_id": "q-2"})
    assert resp.status_code == 503
    assert "Очередь забегов недоступна" in resp.text


def test_quickstart_enqueues_the_run_with_the_trusted_profile(tmp_path, monkeypatch):
    monkeypatch.setenv("FACTORY_DATABASE_URL", URL)
    db = FakeRuns()
    monkeypatch.setattr(run_queue, "_sql", db)
    with _client(tmp_path, monkeypatch) as client:
        resp = client.post("/api/quickstart", json={"idea": "учёт заявок для автосервиса"})
    assert resp.status_code == 202, resp.text
    body = resp.json()
    assert body["queue"] == "postgres"
    assert len(db.rows) == 1
    payload = db.rows[0]["payload"]
    assert payload["mode"] == "quickstart"
    assert payload["initial"]["user_idea"] == "учёт заявок для автосервиса"
    assert payload["enqueued_at"], "время постановки нужно для секундомера TTFV"


def test_resume_requeues_the_waiting_run(tmp_path, monkeypatch):
    monkeypatch.setenv("FACTORY_DATABASE_URL", URL)
    db = FakeRuns()
    monkeypatch.setattr(run_queue, "_sql", db)
    run_queue.put("thread-r")
    run = run_queue.claim("worker-1")
    run_queue.park(run.run_id, gate_id="gate-1")
    with _client(tmp_path, monkeypatch) as client:
        resp = client.post("/api/threads/resume", json={"thread_id": "thread-r"})
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["queued"] is True
    assert body["requeued"] is True
    assert run_queue.get(run.run_id).status == run_queue.QUEUED


def test_resume_enqueues_a_new_run_when_nothing_was_waiting(tmp_path, monkeypatch):
    monkeypatch.setenv("FACTORY_DATABASE_URL", URL)
    db = FakeRuns()
    monkeypatch.setattr(run_queue, "_sql", db)
    with _client(tmp_path, monkeypatch) as client:
        resp = client.post("/api/threads/resume", json={"thread_id": "thread-old"})
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["requeued"] is False
    assert body["run_id"].startswith(run_queue.RUN_ID_PREFIX)
    assert len(db.rows) == 1


def test_run_view_returns_404_without_the_queue(tmp_path, monkeypatch):
    monkeypatch.delenv("FACTORY_DATABASE_URL", raising=False)
    with _client(tmp_path, monkeypatch) as client:
        resp = client.get("/api/runs/run-нет")
    assert resp.status_code == 404


def test_run_view_returns_the_run(tmp_path, monkeypatch):
    monkeypatch.setenv("FACTORY_DATABASE_URL", URL)
    db = FakeRuns()
    monkeypatch.setattr(run_queue, "_sql", db)
    run = run_queue.put("thread-a")
    with _client(tmp_path, monkeypatch) as client:
        resp = client.get(f"/api/runs/{run.run_id}")
    assert resp.status_code == 200
    assert resp.json()["thread_id"] == "thread-a"


def test_parallel_limit_is_not_enforced_when_the_queue_is_on(fake_queue, tmp_path):
    """Потолок процесса при очереди не применяется: параллельность — это воркеры."""

    class _S:
        max_parallel_projects = 1
        checkpoint_db_path = tmp_path / "нет.sqlite3"

    from factory.web.app import _enforce_global_parallelism

    _enforce_global_parallelism(_S(), "thread-new")  # не бросает 429


# ---------------------------------------------------------------- воркер (L75)


def test_work_once_parks_the_run_when_it_stops_on_a_gate(fake_queue, monkeypatch):
    from factory.services import worker

    run_queue.put("thread-g", payload={"mode": "run"})
    monkeypatch.setattr(
        worker, "execute", lambda run, **kw: {"thread_id": run.thread_id, "gate_id": "gate-1"},
    )
    outcome = worker.work_once("w-1")
    assert outcome is not None
    assert outcome["status"] == run_queue.WAITING_GATE
    stored = run_queue.get(outcome["run_id"])
    assert stored is not None
    assert stored.status == run_queue.WAITING_GATE
    assert stored.gate_id == "gate-1"
    assert run_queue.counts()[run_queue.RUNNING] == 0, "слот освобождён"


def test_work_once_finishes_a_run_without_a_gate(fake_queue, monkeypatch):
    from factory.services import worker

    run_queue.put("thread-d")
    monkeypatch.setattr(
        worker, "execute", lambda run, **kw: {"thread_id": run.thread_id, "gate_id": ""},
    )
    outcome = worker.work_once("w-1")
    assert outcome is not None
    assert outcome["status"] == run_queue.DONE
    assert run_queue.get(outcome["run_id"]).status == run_queue.DONE


def test_work_once_records_the_error_instead_of_crashing(fake_queue, monkeypatch):
    from factory.services import worker

    run_queue.put("thread-e")
    monkeypatch.setattr(
        worker, "execute", lambda run, **kw: (_ for _ in ()).throw(RuntimeError("боль")),
    )
    outcome = worker.work_once("w-1")
    assert outcome is not None
    assert outcome["status"] == run_queue.ERROR
    assert "боль" in outcome["error"]
    stored = run_queue.get(outcome["run_id"])
    assert stored.status == run_queue.ERROR
    assert "боль" in stored.error


def test_work_once_returns_none_on_an_empty_queue(fake_queue):
    from factory.services import worker

    assert worker.work_once("w-1") is None


def test_work_once_delivers_the_requested_webhook(fake_queue, monkeypatch):
    from factory.services import jobs, worker

    sent: list[tuple[str, dict]] = []
    monkeypatch.setattr(
        jobs, "deliver_webhook", lambda url, payload: sent.append((url, payload)) or "http 200",
    )
    monkeypatch.setattr(
        worker, "execute", lambda run, **kw: {"thread_id": run.thread_id, "gate_id": ""},
    )
    run_queue.put("thread-w", payload={"webhook_url": "https://example.com/hook"})
    worker.work_once("w-1")
    assert sent, "вебхук, заказанный при постановке, должен уйти"
    url, body = sent[0]
    assert url == "https://example.com/hook"
    assert body["thread_id"] == "thread-w"
    assert body["status"] == run_queue.DONE


def test_work_once_skips_a_rejected_webhook(fake_queue, monkeypatch):
    """SSRF-фильтр общий с заданиями: localhost не получит ничего."""
    from factory.services import worker

    monkeypatch.setattr(
        worker, "execute", lambda run, **kw: {"thread_id": run.thread_id, "gate_id": ""},
    )
    webhook_url = "http://127.0.0.1:9/hook"
    calls: list[str] = []
    import factory.services.jobs as jobs_module

    monkeypatch.setattr(
        jobs_module, "httpx", _NoNet(calls), raising=False,
    )
    run_queue.put("thread-w2", payload={"webhook_url": webhook_url})
    outcome = worker.work_once("w-1")
    assert outcome["status"] == run_queue.DONE
    assert calls == [], "локальный адрес не должен получать запрос"


class _NoNet:
    """Подстава вместо httpx: любой вызов — ошибка теста."""

    def __init__(self, calls: list[str]) -> None:
        self.calls = calls

    def post(self, url: str, **kwargs: object):  # noqa: ANN201
        self.calls.append(url)
        raise AssertionError("запрос к webhook не должен был уйти")


def test_serve_once_takes_exactly_one_run(fake_queue, monkeypatch):
    from factory.services import worker

    monkeypatch.setattr(
        worker, "execute", lambda run, **kw: {"thread_id": run.thread_id, "gate_id": ""},
    )
    run_queue.put("thread-1")
    run_queue.put("thread-2")
    results = worker.serve(workers=1, once=True, name="w")
    assert len(results) == 1
    by_status = run_queue.counts()
    assert by_status[run_queue.DONE] == 1
    assert by_status[run_queue.QUEUED] == 1


def test_serve_drain_processes_the_whole_queue(fake_queue, monkeypatch):
    from factory.services import worker

    monkeypatch.setattr(
        worker, "execute", lambda run, **kw: {"thread_id": run.thread_id, "gate_id": ""},
    )
    for index in range(3):
        run_queue.put(f"thread-{index}")
    results = worker.serve(workers=3, drain=True, name="w")
    assert len(results) == 3
    assert run_queue.counts()[run_queue.DONE] == 3
    assert run_queue.counts()[run_queue.QUEUED] == 0


def test_two_workers_do_not_take_the_same_run(fake_queue, monkeypatch):
    """`SKIP LOCKED` в деле: два воркера — два разных забега, без дублей."""
    from factory.services import worker

    taken: list[str] = []
    lock = __import__("threading").Lock()

    def _execute(run, **kwargs):
        import time

        with lock:
            taken.append(run.run_id)
        time.sleep(0.01)
        return {"thread_id": run.thread_id, "gate_id": ""}

    monkeypatch.setattr(worker, "execute", _execute)
    run_queue.put("thread-1")
    run_queue.put("thread-2")
    worker.serve(workers=2, drain=True, name="w")
    assert sorted(taken) == sorted(row["run_id"] for row in fake_queue.rows)
    assert len(set(taken)) == 2


def test_worker_name_defaults_to_host_and_pid():
    from factory.services import worker

    name = worker.default_worker_name()
    assert "-" in name
    assert name.strip() == name


def test_execute_of_a_plain_run_asks_the_graph(fake_queue, monkeypatch):
    """`execute` обычного забега: граф получает поток и начальное состояние."""
    from factory.services import worker

    seen: dict = {}

    class _Graph:
        # `on_step` (L76) — зритель «театра шагов»: воркер отдаёт его графу.
        def run(self, thread_id: str, initial=None, on_step=None):  # noqa: ANN001
            seen["thread_id"] = thread_id
            seen["initial"] = initial
            seen["on_step"] = on_step
            return {"phase": "verification", "idea_gate_id": "gate-9"}

        def close(self) -> None:
            seen["closed"] = True

    monkeypatch.setattr(worker, "create_factory_graph", lambda *a, **kw: _Graph())
    run = run_queue.put("thread-x", payload={"initial": {"brief": "бриф"}})
    outcome = worker.execute(run)
    assert seen["thread_id"] == "thread-x"
    assert seen["initial"] == {"brief": "бриф"}
    assert callable(seen["on_step"]), "шаги забега должен писать зритель (L76)"
    assert seen["closed"] is True
    assert outcome["gate_id"] == "gate-9"


# --------------------------------------------------------------------- CLI


def test_cli_worker_without_a_base_refuses_honestly(monkeypatch):
    from typer.testing import CliRunner

    from factory.cli import app as cli_app
    from factory.config import clear_settings_cache

    monkeypatch.delenv("FACTORY_DATABASE_URL", raising=False)
    clear_settings_cache()
    result = CliRunner().invoke(cli_app, ["worker"])
    assert result.exit_code == 1
    assert "FACTORY_DATABASE_URL" in result.output
    clear_settings_cache()


def test_cli_worker_once_processes_a_run(fake_queue, monkeypatch):
    from typer.testing import CliRunner

    from factory.cli import app as cli_app
    from factory.services import worker

    monkeypatch.setattr(
        worker, "execute", lambda run, **kw: {"thread_id": run.thread_id, "gate_id": ""},
    )
    run_queue.put("thread-cli")
    result = CliRunner().invoke(cli_app, ["worker", "--once", "--workers", "1", "--json"])
    assert result.exit_code == 0, result.output
    assert run_queue.counts()[run_queue.DONE] == 1


def test_cli_worker_rejects_zero_workers(fake_queue):
    from typer.testing import CliRunner

    from factory.cli import app as cli_app

    result = CliRunner().invoke(cli_app, ["worker", "--workers", "0", "--once"])
    assert result.exit_code == 2


# ------------------------------------------------------------------- обвязка


def _text(name: str) -> str:
    root = Path(__file__).resolve().parent.parent
    return (root / name).read_text(encoding="utf-8")


def test_compose_runs_a_worker_service():
    compose = _text("compose.yaml")
    assert "worker:" in compose
    assert "factory worker" in compose or '"worker"' in compose
    assert "FACTORY_WORKERS" in compose


def test_env_example_explains_the_queue():
    env_example = _text(".env.example")
    assert "FACTORY_WORKERS" in env_example
    assert "factory_runs" in env_example or "factory worker" in env_example


def test_journal_schema_creates_the_runs_table():
    """Таблицу очереди создаёт та же схема, что и журналы: `compose up` без рук."""
    assert any("factory_runs" in statement for statement in journal.SCHEMA)
    assert any("factory_runs_queue" in statement for statement in journal.SCHEMA)
