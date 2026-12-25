"""Тесты «театра шагов» (L76): журнал шагов, лента по SSE и настоящий граф.

Три обещания шага:

* **шаг — это факт**, а не украшение: узел, который ничего не сделал (ранний
  выход «гейт не одобрен»), даёт честную строку «awaiting approval», а не
  выдуманный прогресс;
* **журнал не роняет забег**: недоступный диск или отвалившаяся база теряют
  строку ленты, но не забег и не запрос;
* **итог забега не меняется**: без зрителя граф идёт одним `invoke`, со
  зрителем — потоком, и последний `values` равен прежнему результату.

Отдельно проверяем то, ради чего шаг и делался: **настоящий граф** (mock-LLM)
под быстрым стартом действительно даёт ленту узлов в `/api/jobs/{id}/steps`,
а SSE-поток задания несёт кадры `event: step`.
"""

from __future__ import annotations

import json
import time
from pathlib import Path

import pytest

from factory.config import Settings
from factory.services import journal, run_trace


def _settings(tmp_path: Path) -> Settings:
    """Настройки с журналом шагов в tmp: рабочий `data/` тесты не трогают."""
    s = Settings(
        env="test",
        gates_dir=str(tmp_path / "gates"),
        workdir_root=str(tmp_path / "projects"),
        checkpoint_db_path=str(tmp_path / "ckpt.sqlite3"),
        run_events_path=str(tmp_path / "run_events.jsonl"),
    )
    s.ensure_dirs()
    return s


# ---------------------------------------------------------------- сам журнал


def test_record_and_read_round_trip(tmp_path):
    s = _settings(tmp_path)
    assert run_trace.record(
        s, run_id="job-1", thread_id="t-1", node="ideation", title="Ideation",
        detail="3 ideas, 1 to build", changed=["ideas", "shortlisted"], phase="ideation",
        gate_id="gate-1",
    )
    steps = run_trace.read(s, "job-1")
    assert len(steps) == 1
    step = steps[0]
    assert step.node == "ideation"
    assert step.title == "Ideation"
    assert step.detail == "3 ideas, 1 to build"
    assert step.changed == ("ideas", "shortlisted")
    assert step.phase == "ideation"
    assert step.gate_id == "gate-1"
    assert step.thread_id == "t-1"
    assert step.ts.startswith("20")


def test_steps_of_one_run_do_not_mix(tmp_path):
    """Шаги читаются по забегу: иначе лента второго забега была бы чужой."""
    s = _settings(tmp_path)
    run_trace.record(s, run_id="job-a", node="ideation", detail="a")
    run_trace.record(s, run_id="job-b", node="pitch", detail="b")
    run_trace.record(s, run_id="job-a", node="planning", detail="a2")
    first = [step.node for step in run_trace.read(s, "job-a")]
    second = [step.node for step in run_trace.read(s, "job-b")]
    assert first == ["ideation", "planning"]
    assert second == ["pitch"]


def test_record_rejects_unknown_kind_and_empty_run(tmp_path):
    s = _settings(tmp_path)
    assert run_trace.record(s, run_id="job-1", kind="выдумка", node="x") is False
    assert run_trace.record(s, run_id="", node="x") is False
    assert run_trace.read(s, "job-1") == []


def test_broken_journal_loses_a_row_but_not_the_run(tmp_path, monkeypatch):
    """Диск отвалился: шаг не записан, но и исключения наружу нет."""
    s = _settings(tmp_path)

    def boom(*args, **kwargs):  # noqa: ANN002, ANN003
        raise OSError("диск кончился")

    monkeypatch.setattr(journal, "append_row", boom)
    assert run_trace.record(s, run_id="job-1", node="ideation") is False


def test_read_survives_an_unavailable_base(tmp_path, monkeypatch):
    s = _settings(tmp_path)

    def down(*args, **kwargs):  # noqa: ANN002, ANN003
        raise journal.JournalUnavailable("Postgres недоступен")

    monkeypatch.setattr(journal, "read_rows_where", down)
    assert run_trace.read(s, "job-1") == []
    assert run_trace.steps_payload(s, "job-1")["count"] == 0


def test_steps_are_filtered_by_run_inside_the_base(tmp_path, monkeypatch):
    """В Postgres фильтр делает SQL — иначе «последние N строк» были бы чужими."""
    seen: dict = {}
    row = {"ts": "2026-01-01T00:00:00+00:00", "run_id": "job-pg", "kind": "node",
           "node": "ideation", "title": "Ideation", "detail": "1 idea"}

    def fake_query(sql: str, params: tuple = ()) -> list[tuple]:
        seen["sql"] = sql
        seen["params"] = params
        return [(json.dumps(row, ensure_ascii=False),)]

    monkeypatch.setattr(journal, "configured", lambda: True)
    monkeypatch.setattr(journal, "_query", fake_query)
    rows = journal.read_rows_where(
        journal.RUN_EVENTS, tmp_path / "run_events.jsonl", "run_id", "job-pg", limit=5,
    )
    assert rows == [row]
    assert "payload ->> %s = %s" in seen["sql"]
    assert "ORDER BY id DESC LIMIT %s" in seen["sql"]
    assert seen["params"] == (journal.RUN_EVENTS, "run_id", "job-pg", 5)


def test_read_rows_where_fails_closed_when_the_base_is_down(tmp_path, monkeypatch):
    monkeypatch.setattr(journal, "configured", lambda: True)
    monkeypatch.setattr(journal, "_query", lambda sql, params=(): None)
    with pytest.raises(journal.JournalUnavailable):
        journal.read_rows_where(journal.RUN_EVENTS, tmp_path / "x.jsonl", "run_id", "job-1")


# ------------------------------------------------------------ что видно людям


def test_describe_ideation_counts_ideas_and_names_the_gate():
    info = run_trace.describe(
        "ideation",
        {"ideas": [{"title": "a"}, {"title": "b"}], "shortlisted": [{"title": "a"}],
         "idea_gate_id": "gate-7", "phase": "ideation"},
    )
    assert info["title"] == "Ideation"
    assert info["detail"] == "2 ideas, 1 to build"
    assert info["gate_id"] == "gate-7"
    assert "ideas" in info["changed"]


def test_describe_execution_counts_done_tasks():
    info = run_trace.describe(
        "execution",
        {"project_state": {"tasks": {
            "t1": {"status": "done"}, "t2": {"status": "done"}, "t3": {"status": "pending"},
        }}, "phase": "execution"},
    )
    assert info["detail"] == "2 of 3 tasks done"
    assert info["tasks_done"] == 2
    assert info["tasks_total"] == 3


def test_describe_planning_counts_planned_tasks():
    info = run_trace.describe(
        "planning", {"task_graph": {"tasks": [{"task_id": "t1"}, {"task_id": "t2"}]}},
    )
    assert info["detail"] == "2 tasks planned"


def test_describe_design_says_approved_or_awaiting():
    assert run_trace.describe("design", {"design_approved": True})["detail"] == "design approved"
    assert run_trace.describe(
        "design", {"design_approved": False},
    )["detail"] == "awaiting approval"


def test_describe_verification_says_passed_or_failed():
    assert run_trace.describe(
        "verification", {"verification_passed": True},
    )["detail"] == "verification passed"
    assert run_trace.describe(
        "verification", {"verification_passed": False},
    )["detail"] == "verification failed"


def test_describe_release_says_whether_the_product_is_in_the_light():
    ok = run_trace.describe(
        "release", {"release": {"released": True, "live_url": "https://x.dev/p"}},
    )
    assert ok["detail"] == "in the light: https://x.dev/p"
    bad = run_trace.describe(
        "release", {"release": {"released": False, "reason": "нет канала"}},
    )
    assert bad["detail"].startswith("not in the light")


def test_describe_reporting_shows_quality_and_money():
    info = run_trace.describe(
        "reporting",
        {"quality_score": 0.8, "llm_spend": 0.12, "kill_continue_gate_id": "gate-k"},
    )
    assert "quality 0.8" in info["detail"]
    assert "$0.12" in info["detail"]
    assert info["gate_id"] == "gate-k"


def test_describe_strategy_and_feedback():
    cycles = run_trace.describe("strategy", {"strategy_cycles": [{"n": 1}, {"n": 2}]})
    assert cycles["detail"] == "2 strategy cycles"
    applied = run_trace.describe("feedback", {"feedback_applied": True})
    assert applied["detail"] == "feedback applied"


def test_describe_unknown_node_keeps_its_name():
    info = run_trace.describe("some_new_node", {"audit_log": ["сделано: 1"]})
    assert info["title"] == "Some New Node"
    assert info["detail"] == "сделано: 1"


def test_describe_never_raises_on_garbage():
    for update in (None, "строка", 42, ["список"], {"errors": ["беда"], "tasks": "не словарь"}):
        info = run_trace.describe("execution", update)
        assert isinstance(info["detail"], str)
    # Узел без данных честно молчит, а не выдумывает прогресс.
    assert run_trace.describe("verification", {})["detail"] == "verification failed"


# ------------------------------------------------------------------ зритель


def test_watch_writes_start_steps_and_finish(tmp_path):
    s = _settings(tmp_path)
    with run_trace.watch(s, run_id="job-w", thread_id="t-w") as on_step:
        on_step("ideation", {"ideas": [{"title": "a"}], "phase": "ideation",
                             "idea_gate_id": "gate-1"})
        on_step("planning", {"phase": "planning"})
    kinds = [step.kind for step in run_trace.read(s, "job-w")]
    assert kinds == [
        run_trace.RUN_STARTED, run_trace.NODE_STEP, run_trace.NODE_STEP,
        run_trace.RUN_FINISHED,
    ]
    last = run_trace.read(s, "job-w")[-1]
    assert last.title == "Run finished"
    assert last.phase == "planning"
    assert last.gate_id == "gate-1"


def test_watch_marks_a_crashed_run_and_reraises(tmp_path):
    s = _settings(tmp_path)
    with pytest.raises(RuntimeError):
        with run_trace.watch(s, run_id="job-e") as on_step:
            on_step("ideation", {"phase": "ideation"})
            raise RuntimeError("граф упал")
    last = run_trace.read(s, "job-e")[-1]
    assert last.title == "Run failed"
    assert "граф упал" in last.detail


def test_watch_skips_service_nodes(tmp_path):
    """`__interrupt__` и прочие метки LangGraph — не шаг работы."""
    s = _settings(tmp_path)
    with run_trace.watch(s, run_id="job-s") as on_step:
        assert on_step("__interrupt__", {"x": 1}) is None
    nodes = [step.node for step in run_trace.read(s, "job-s")]
    assert "__interrupt__" not in nodes


def test_sse_frame_carries_the_event_name_and_json(tmp_path):
    s = _settings(tmp_path)
    run_trace.record(s, run_id="job-sse", node="ideation", title="Ideation", detail="1 idea")
    frame = run_trace.sse(run_trace.read(s, "job-sse")[0])
    assert frame.startswith("event: step\n")
    assert frame.endswith("\n\n")
    body = json.loads(frame.split("data: ", 1)[1].strip())
    assert body["node"] == "ideation"
    assert body["kind"] == run_trace.NODE_STEP


def test_step_from_dict_rejects_garbage():
    assert run_trace.Step.from_dict(None) is None
    assert run_trace.Step.from_dict({"kind": "выдумка"}) is None
    assert run_trace.Step.from_dict("строка") is None
    step = run_trace.Step.from_dict({"kind": "node", "run_id": "r", "changed": "не список"})
    assert step is not None
    assert step.changed == ()


def test_steps_payload_is_ready_for_the_api(tmp_path):
    s = _settings(tmp_path)
    run_trace.record(s, run_id="job-p", node="pitch", detail="1 slide")
    body = run_trace.steps_payload(s, "job-p")
    assert body["run_id"] == "job-p"
    assert body["count"] == 1
    assert body["steps"][0]["node"] == "pitch"


# ------------------------------------------- граф: поток вместо одного invoke


def test_streamed_graph_gives_the_same_result_as_invoke():
    """Последний `values` потока равен результату `invoke` — итог не меняется."""
    from factory.graph.builder import _streamed

    class _Graph:
        def invoke(self, payload, config):  # noqa: ANN001, ANN201
            return {"phase": "done", "ideas": []}

        def stream(self, payload, config, stream_mode=None):  # noqa: ANN001, ANN201
            assert stream_mode == ["updates", "values"]
            yield ("updates", {"ideation": {"ideas": [{"title": "a"}], "phase": "ideation"}})
            yield ("values", {"ideas": [{"title": "a"}], "phase": "ideation"})
            yield ("updates", {"planning": {"task_graph": {"tasks": []}}})
            yield ("values", {"ideas": [{"title": "a"}], "phase": "done"})

    seen: list[str] = []

    def watcher(node, update):  # noqa: ANN001, ANN201
        seen.append(node)

    out = _streamed(_Graph(), {"brief": "x"}, {"configurable": {}}, watcher)
    assert seen == ["ideation", "planning"]
    assert out == {"ideas": [{"title": "a"}], "phase": "done"}


def test_streamed_graph_falls_back_to_invoke_without_stream():
    """Граф-дабл без `stream` исполняется обычным `invoke`."""
    from factory.graph.builder import _streamed

    class _Graph:
        def invoke(self, payload, config):  # noqa: ANN001, ANN201
            return {"phase": "done"}

    seen: list[str] = []
    out = _streamed(_Graph(), {"brief": "x"}, {}, lambda node, upd: seen.append(node))
    assert out == {"phase": "done"}
    assert seen == []


def test_a_broken_watcher_does_not_break_the_run():
    from factory.graph.builder import _streamed

    class _Graph:
        def stream(self, payload, config, stream_mode=None):  # noqa: ANN001, ANN201
            yield ("values", {"phase": "done"})

    def watcher(node, update):  # noqa: ANN001, ANN201
        raise RuntimeError("зритель сломался")

    out = _streamed(_Graph(), {}, {}, watcher)
    assert out == {"phase": "done"}


def test_base_run_without_a_watcher_still_uses_invoke(tmp_path, monkeypatch):
    """Без зрителя поведение прежнее: один `invoke`, ни одного `stream`."""
    from factory.graph import builder as builder_mod

    calls: list[str] = []

    class _Graph:
        def get_state(self, config):  # noqa: ANN001, ANN201
            return None

        def invoke(self, payload, config):  # noqa: ANN001, ANN201
            calls.append("invoke")
            return {"phase": "done"}

        def stream(self, *args, **kwargs):  # noqa: ANN002, ANN003, ANN201
            calls.append("stream")
            yield ("values", {"phase": "done"})

    g = builder_mod.create_factory_graph("", _settings(tmp_path))
    try:
        g.graph = _Graph()
        out = g.run("thread-plain")
    finally:
        g.close()
    assert out == {"phase": "done"}
    assert calls == ["invoke"]


# ------------------------------------------------------------------ веб-слой


@pytest.fixture()
def client(tmp_path, monkeypatch):
    monkeypatch.setenv("FACTORY_ENV", "test")
    monkeypatch.setenv("FACTORY_LLM_BACKEND", "mock")
    monkeypatch.setenv("FACTORY_AUTO_APPROVE_GATES", "false")
    monkeypatch.setenv("FACTORY_CHECKPOINT_DB_PATH", str(tmp_path / "ckpt.sqlite3"))
    monkeypatch.setenv("FACTORY_WORKDIR_ROOT", str(tmp_path / "projects"))
    monkeypatch.setenv("FACTORY_GATES_DIR", str(tmp_path / "gates"))
    monkeypatch.setenv("FACTORY_RUN_EVENTS_PATH", str(tmp_path / "run_events.jsonl"))
    monkeypatch.setenv("FACTORY_PRODUCT_EVENTS_PATH", str(tmp_path / "events.jsonl"))
    monkeypatch.setenv("FACTORY_ACCOUNTS_PATH", str(tmp_path / "accounts.json"))
    monkeypatch.setenv("FACTORY_BILLING_PATH", str(tmp_path / "billing.json"))
    monkeypatch.chdir(tmp_path)

    from factory.config import clear_settings_cache

    clear_settings_cache()
    from fastapi.testclient import TestClient

    from factory.web.app import app

    with TestClient(app) as tc:
        yield tc
    clear_settings_cache()


def _wait_done(client, job_id: str, seconds: float = 40.0) -> dict:
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        job = client.get(f"/api/jobs/{job_id}").json()
        if job.get("status") in ("done", "error"):
            return job
        time.sleep(0.1)
    raise AssertionError(f"задание {job_id} не завершилось за {seconds} с")


def test_a_real_run_leaves_a_trail_of_steps(client):
    """Настоящий граф (mock-LLM) под быстрым стартом пишет ленту узлов."""
    resp = client.post("/api/quickstart", json={"idea": "Страница записи", "thread_id": "st-1"})
    assert resp.status_code == 202, resp.text
    job_id = resp.json()["job_id"]
    job = _wait_done(client, job_id)
    assert job["status"] == "done", job

    body = client.get(f"/api/jobs/{job_id}/steps").json()
    assert body["run_id"] == job_id
    assert body["count"] >= 3, body
    steps = body["steps"]
    kinds = [step["kind"] for step in steps]
    assert kinds[0] == run_trace.RUN_STARTED
    assert kinds[-1] == run_trace.RUN_FINISHED
    nodes = [step["node"] for step in steps if step["kind"] == run_trace.NODE_STEP]
    assert nodes, "граф должен был отработать хотя бы один узел"
    assert nodes[0] == "ideation", "вход в граф — узел идеи"
    assert all(step["thread_id"] == "st-1" for step in steps)
    assert all(step["title"] for step in steps), "у каждого шага есть заголовок"


def test_job_events_stream_carries_step_frames(client):
    """SSE задания несёт и статус, и шаги: `event: step` рядом с `data:`."""
    resp = client.post("/api/quickstart", json={"idea": "Учёт заявок", "thread_id": "st-2"})
    job_id = resp.json()["job_id"]
    _wait_done(client, job_id)
    stream = client.get(f"/api/jobs/{job_id}/events")
    assert stream.status_code == 200
    text = stream.text
    assert "event: step" in text
    frames = [chunk for chunk in text.split("\n\n") if chunk.startswith("event: step")]
    assert frames, "поток должен был отдать хотя бы один кадр шага"
    step = json.loads(frames[0].split("data: ", 1)[1])
    assert step["run_id"] == job_id
    assert step["kind"] in run_trace.KINDS


def test_steps_endpoint_is_honest_about_an_unknown_job(client):
    resp = client.get("/api/jobs/job-does-not-exist/steps")
    assert resp.status_code == 404
    assert "не найдено" in resp.text


def test_steps_of_another_process_are_still_visible(client, tmp_path):
    """Забег исполнил воркер (L75): задания в памяти веба нет, а шаги — есть."""
    run_trace.record(
        _settings(tmp_path), run_id="run-77", thread_id="t-77", node="ideation",
        title="Ideation", detail="2 ideas, 1 to build",
    )
    body = client.get("/api/jobs/run-77/steps").json()
    assert body["count"] == 1
    assert body["steps"][0]["title"] == "Ideation"


def test_the_spa_shows_the_step_theater(client):
    html = client.get("/").text
    assert "Step theater (L76)" in html
    assert "step-list" in html
    assert "openStepStream" in html
    assert "new EventSource(" in html
    assert "/events" in html
