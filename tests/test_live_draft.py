"""L87: живой черновик — пока граф идёт, превью показывает ход работы.

Три вещи, которые обязаны быть верны:

* черновик не застывает обещанием: каждый узел графа дописывает шаг в мету
  `first_paints/<id>.json` и перерисовывает страницу — по адресу превью видно,
  что фабрика реально делает (идея → макет → код → проверка), а не только
  лестницу из L86;
* шаг — правда из обновления состояния, без выдумок: пустое обновление даёт
  пустую строку, длинное обрезается, чужой текст экранируется;
* черновик по-прежнему смертен: `retire_draft` снимает и мету, а поздний шаг
  после сборки продукта страницу-обещание не воскрешает. Лента ограничена
  `MAX_LIVE_STEPS`, чтобы превью не превращалось в архив.
"""

from __future__ import annotations

import html
import json
import time
from contextlib import contextmanager
from pathlib import Path

import pytest

from factory.services import first_paint as fp

IDEA = "Страница записи для барбершопа. Три мастера, онлайн-запись и напоминания."
ROOT = "projects"


def _root(tmp_path: Path) -> Path:
    return tmp_path / ROOT


# ---------------------------------------------------------------------------
# Мета черновика
# ---------------------------------------------------------------------------

class TestMeta:
    def test_meta_lives_next_to_the_draft(self, tmp_path):
        path = fp.meta_path(_root(tmp_path), "qs-5e19fb9f")
        assert path is not None
        assert path.name == "qs-5e19fb9f.json"
        assert path.parent == tmp_path / "first_paints"

    @pytest.mark.parametrize("bad", ["", "..", "../etc", "a/b", "p 1", "x" * 200])
    def test_a_bad_project_id_has_no_meta(self, tmp_path, bad):
        assert fp.meta_path(_root(tmp_path), bad) is None

    def test_write_draft_records_the_idea_and_an_empty_feed(self, tmp_path):
        fp.write_draft(_root(tmp_path), "qs-1", IDEA)
        meta = fp.meta_path(_root(tmp_path), "qs-1")
        assert meta is not None and meta.is_file()
        data = json.loads(meta.read_text(encoding="utf-8"))
        assert data["idea"] == IDEA
        assert data["steps"] == []

    def test_a_broken_meta_reads_as_empty(self, tmp_path):
        fp.write_draft(_root(tmp_path), "qs-2", IDEA)
        meta = fp.meta_path(_root(tmp_path), "qs-2")
        assert meta is not None
        meta.write_text("{ не json", encoding="utf-8")
        assert fp.steps_of(_root(tmp_path), "qs-2") == []
        assert fp._read_meta(_root(tmp_path), "qs-2") == {}

    def test_a_meta_that_is_not_an_object_reads_as_empty(self, tmp_path):
        fp.write_draft(_root(tmp_path), "qs-3", IDEA)
        meta = fp.meta_path(_root(tmp_path), "qs-3")
        assert meta is not None
        meta.write_text("[1, 2, 3]", encoding="utf-8")
        assert fp._read_meta(_root(tmp_path), "qs-3") == {}

    def test_retire_draft_removes_the_meta_too(self, tmp_path):
        fp.write_draft(_root(tmp_path), "qs-4", IDEA)
        meta = fp.meta_path(_root(tmp_path), "qs-4")
        assert meta is not None and meta.is_file()
        assert fp.retire_draft(_root(tmp_path), "qs-4") is True
        assert not meta.exists()

    def test_as_dict_counts_the_steps(self, tmp_path):
        fp.write_draft(_root(tmp_path), "qs-5", IDEA)
        assert fp.as_dict(_root(tmp_path), "qs-5")["steps"] == 0
        fp.record_step(_root(tmp_path), "qs-5", "ideation", {"phase": "ideation"})
        assert fp.as_dict(_root(tmp_path), "qs-5")["steps"] == 1


# ---------------------------------------------------------------------------
# Что узел сделал (без выдумок)
# ---------------------------------------------------------------------------

class TestDetailOf:
    def test_an_empty_update_says_nothing(self):
        assert fp._detail_of(None) == ("", None)
        assert fp._detail_of({}) == ("", None)

    def test_junk_become_an_empty_detail(self):
        assert fp._detail_of("строка") == ("", None)
        assert fp._detail_of(42) == ("", None)

    def test_the_phase_is_quoted(self):
        assert fp._detail_of({"phase": "execution"}) == ("фаза execution", None)

    def test_tasks_become_done_over_total_and_progress(self):
        update = {
            "phase": "execution",
            "tasks": {
                "t1": {"status": "done"},
                "t2": {"status": "done"},
                "t3": {"status": "pending"},
            },
        }
        detail, progress = fp._detail_of(update)
        assert progress == (2, 3)
        assert "задачи 2/3" in detail

    def test_an_empty_task_map_is_not_progress(self):
        detail, progress = fp._detail_of({"tasks": {}})
        assert progress is None
        assert detail == ""

    def test_verification_passed_is_honest_both_ways(self):
        assert "проверка пройдена" in fp._detail_of({"verification_passed": True})[0]
        assert "проверка не пройдена" in fp._detail_of({"verification_passed": False})[0]

    def test_release_is_honest_both_ways(self):
        assert "релиз есть" in fp._detail_of({"release": {"released": True}})[0]
        assert "релиза нет" in fp._detail_of({"release": {"released": False}})[0]

    def test_the_deploy_url_is_shown(self):
        detail, _ = fp._detail_of({"deploy_result": {"url": "https://x.example/p"}})
        assert "деплой https://x.example/p" in detail

    def test_a_long_detail_is_cut_to_the_limit(self):
        detail, _ = fp._detail_of(
            {"phase": "x" * 500, "deploy_result": {"url": "https://a.example/" + "y" * 300}},
        )
        assert len(detail) <= 200


# ---------------------------------------------------------------------------
# Шаг в живом черновике
# ---------------------------------------------------------------------------

class TestRecordStep:
    def test_a_step_lands_on_the_page(self, tmp_path):
        root = _root(tmp_path)
        fp.write_draft(root, "qs-10", IDEA)
        path = fp.record_step(root, "qs-10", "ideation", {"phase": "ideation"})
        assert path is not None
        page = fp.read_draft(root, "qs-10")
        assert "Ход работы" in page
        assert "Идея" in page
        assert "фаза ideation" in page

    def test_steps_accumulate_in_order(self, tmp_path):
        root = _root(tmp_path)
        fp.write_draft(root, "qs-11", IDEA)
        fp.record_step(root, "qs-11", "ideation", {"phase": "ideation"})
        fp.record_step(root, "qs-11", "design", {"phase": "design"})
        fp.record_step(root, "qs-11", "execution", {"phase": "execution"})
        steps = fp.steps_of(root, "qs-11")
        assert [s["node"] for s in steps] == ["ideation", "design", "execution"]
        page = fp.read_draft(root, "qs-11")
        assert page.index("Идея") < page.index("Макет") < page.index("Код")

    def test_the_promise_ladder_stays(self, tmp_path):
        root = _root(tmp_path)
        fp.write_draft(root, "qs-12", IDEA)
        fp.record_step(root, "qs-12", "design", {})
        page = fp.read_draft(root, "qs-12")
        assert '<ol class="steps">' in page
        assert '<ol class="live">' in page
        assert fp.is_draft(page) is True

    def test_an_unknown_node_keeps_its_name(self, tmp_path):
        root = _root(tmp_path)
        fp.write_draft(root, "qs-13", IDEA)
        fp.record_step(root, "qs-13", "custom-node", {})
        assert fp.steps_of(root, "qs-13")[0]["title"] == "custom-node"
        assert "custom-node" in fp.read_draft(root, "qs-13")

    def test_the_progress_is_kept_in_the_meta(self, tmp_path):
        root = _root(tmp_path)
        fp.write_draft(root, "qs-14", IDEA)
        fp.record_step(root, "qs-14", "execution", {"tasks": {"a": {"status": "done"}}})
        step = fp.steps_of(root, "qs-14")[0]
        assert step["progress"] == [1, 1]

    def test_the_feed_is_bounded(self, tmp_path):
        root = _root(tmp_path)
        fp.write_draft(root, "qs-15", IDEA)
        for i in range(fp.MAX_LIVE_STEPS + 5):
            fp.record_step(root, "qs-15", f"n{i}", {"phase": f"ф{i}"})
        steps = fp.steps_of(root, "qs-15")
        assert len(steps) == fp.MAX_LIVE_STEPS
        assert steps[-1]["node"] == f"n{fp.MAX_LIVE_STEPS + 4}"
        page = fp.read_draft(root, "qs-15")
        assert page.count("<li><b>") == fp.MAX_LIVE_STEPS

    def test_the_idea_survives_every_step(self, tmp_path):
        root = _root(tmp_path)
        fp.write_draft(root, "qs-16", IDEA)
        fp.record_step(root, "qs-16", "planning", {})
        page = fp.read_draft(root, "qs-16")
        assert "Страница записи для барбершопа" in page
        assert fp.is_draft(page) is True

    def test_the_step_text_is_escaped(self, tmp_path):
        root = _root(tmp_path)
        fp.write_draft(root, "qs-17", IDEA)
        fp.record_step(root, "qs-17", "design", {"phase": "<b>x</b>"})
        page = fp.read_draft(root, "qs-17")
        assert html.escape("<b>x</b>") in page
        assert "<b>x</b>" not in page

    def test_without_a_draft_there_is_no_step(self, tmp_path):
        assert fp.record_step(_root(tmp_path), "qs-nothing", "ideation", {}) is None

    def test_a_step_after_retire_does_not_revive_the_draft(self, tmp_path):
        root = _root(tmp_path)
        fp.write_draft(root, "qs-18", IDEA)
        fp.retire_draft(root, "qs-18")
        assert fp.record_step(root, "qs-18", "release", {"release": {"released": True}}) is None
        assert fp.has_draft(root, "qs-18") is False
        assert fp.steps_of(root, "qs-18") == []

    def test_a_bad_project_id_is_refused(self, tmp_path):
        assert fp.record_step(_root(tmp_path), "../evil", "ideation", {}) is None

    def test_a_failed_redraw_returns_none_not_an_exception(self, tmp_path, monkeypatch):
        root = _root(tmp_path)
        fp.write_draft(root, "qs-19", IDEA)

        def _boom(*args, **kwargs):
            raise OSError("диск полон")

        monkeypatch.setattr(fp, "draft_html", _boom)
        assert fp.record_step(root, "qs-19", "design", {}) is None

    def test_a_failed_meta_write_returns_none(self, tmp_path, monkeypatch):
        root = _root(tmp_path)
        fp.write_draft(root, "qs-20", IDEA)
        monkeypatch.setattr(fp, "_write_meta", lambda *a, **k: False)
        assert fp.record_step(root, "qs-20", "design", {}) is None

    def test_the_step_carries_a_timestamp(self, tmp_path):
        root = _root(tmp_path)
        fp.write_draft(root, "qs-21", IDEA)
        before = time.time()
        fp.record_step(root, "qs-21", "design", {})
        at = fp.steps_of(root, "qs-21")[0]["at"]
        assert before - 1 <= at <= time.time() + 1


# ---------------------------------------------------------------------------
# Страница с лентой
# ---------------------------------------------------------------------------

class TestDraftPageSteps:
    def test_without_steps_there_is_no_feed(self):
        page = fp.draft_html(IDEA, "qs-30")
        assert "Ход работы" not in page
        assert '<ol class="live">' not in page

    def test_an_empty_step_list_is_not_a_feed(self):
        page = fp.draft_html(IDEA, "qs-30", steps=[])
        assert "Ход работы" not in page

    def test_steps_are_rendered_as_a_feed(self):
        page = fp.draft_html(
            IDEA, "qs-31",
            steps=[{"node": "design", "title": "Макет", "detail": "фаза design"}],
        )
        assert "<h2>Ход работы</h2>" in page
        assert "<b>Макет</b>" in page
        assert "фаза design" in page

    def test_a_step_without_a_title_falls_back_to_its_node(self):
        page = fp.draft_html(IDEA, "qs-32", steps=[{"node": "qa"}])
        assert "<b>qa</b>" in page

    def test_a_junk_step_is_skipped(self):
        page = fp.draft_html(IDEA, "qs-33", steps=["мусор"])  # type: ignore[list-item]
        assert "Ход работы" not in page


# ---------------------------------------------------------------------------
# Сквозной путь: quickstart → граф идёт → превью показывает ход работы
# ---------------------------------------------------------------------------

class _FakeGraph:
    """Фейковый граф: зовёт `on_step` по списку шагов и закрывается."""

    def __init__(self, steps: list[tuple[str, dict]]):
        self.steps = steps
        self.closed = False

    def run(self, thread_id: str, initial: dict | None = None, on_step=None) -> dict:
        for node, update in self.steps:
            if on_step is not None:
                on_step(node, update)
        return {"phase": "design"}

    def close(self) -> None:
        self.closed = True


def _prepare_env(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setenv("FACTORY_ENV", "test")
    monkeypatch.setenv("FACTORY_LLM_BACKEND", "mock")
    monkeypatch.setenv("FACTORY_AUTO_APPROVE_GATES", "false")
    monkeypatch.setenv("FACTORY_CHECKPOINT_DB_PATH", str(tmp_path / "ckpt.sqlite3"))
    monkeypatch.setenv("FACTORY_WORKDIR_ROOT", str(tmp_path / ROOT))
    monkeypatch.setenv("FACTORY_GATES_DIR", str(tmp_path / "gates"))
    monkeypatch.setenv("FACTORY_PRODUCT_EVENTS_PATH", str(tmp_path / "events.jsonl"))
    monkeypatch.setenv("FACTORY_RUN_EVENTS_PATH", str(tmp_path / "run_events.jsonl"))
    monkeypatch.chdir(tmp_path)


@contextmanager
def _client(tmp_path: Path, monkeypatch, graph: _FakeGraph):
    _prepare_env(tmp_path, monkeypatch)
    from factory.config import clear_settings_cache

    clear_settings_cache()
    from fastapi.testclient import TestClient

    from factory.web import app as web_app

    monkeypatch.setattr(web_app, "create_factory_graph", lambda *a, **k: graph)
    # Забег выполняется сразу и в этом же потоке: предмет теста — шаги в черновике.
    monkeypatch.setattr(web_app._jobs, "start", lambda job, fn, webhook_url="": fn())
    try:
        with TestClient(web_app.app) as tc:
            yield tc
    finally:
        clear_settings_cache()


class TestLiveDraftInQuickstart:
    def test_the_draft_shows_the_steps_of_the_run(self, tmp_path, monkeypatch):
        graph = _FakeGraph([
            ("ideation", {"phase": "ideation"}),
            ("design", {"phase": "design"}),
            ("execution", {"phase": "execution", "tasks": {
                "t1": {"status": "done"}, "t2": {"status": "pending"},
            }}),
        ])
        with _client(tmp_path, monkeypatch, graph) as tc:
            r = tc.post("/api/quickstart", json={"idea": IDEA, "thread_id": "ld-1"})
            assert r.status_code == 202
            assert r.json()["draft"] is True
            page = tc.get("/preview/ld-1")
            assert page.status_code == 200
            assert fp.is_draft(page.text) is True
            assert "Ход работы" in page.text
            assert "фаза ideation" in page.text
            assert "задачи 1/2" in page.text

    def test_the_steps_are_the_ones_the_graph_reported(self, tmp_path, monkeypatch):
        graph = _FakeGraph([
            ("ideation", {"phase": "ideation"}),
            ("planning", {"phase": "planning"}),
        ])
        with _client(tmp_path, monkeypatch, graph) as tc:
            tc.post("/api/quickstart", json={"idea": IDEA, "thread_id": "ld-2"})
            steps = fp.steps_of(_root(tmp_path), "ld-2")
            assert [s["node"] for s in steps] == ["ideation", "planning"]
            assert graph.closed is True

    def test_the_live_step_still_writes_the_journal(self, tmp_path, monkeypatch):
        graph = _FakeGraph([("ideation", {"phase": "ideation"})])
        with _client(tmp_path, monkeypatch, graph) as tc:
            tc.post("/api/quickstart", json={"idea": IDEA, "thread_id": "ld-3"})
        rows = [
            json.loads(line)
            for line in (tmp_path / "run_events.jsonl").read_text(encoding="utf-8").splitlines()
            if line
        ]
        assert any(row.get("kind") == "node" and row.get("node") == "ideation" for row in rows)

    def test_a_released_product_retires_the_draft_and_its_feed(self, tmp_path, monkeypatch):
        graph = _FakeGraph([("ideation", {"phase": "ideation"})])
        with _client(tmp_path, monkeypatch, graph) as tc:
            product = tmp_path / ROOT / "ld-4"
            product.mkdir(parents=True)
            (product / "index.html").write_text("<h1>Настоящий продукт</h1>", encoding="utf-8")
            tc.post("/api/quickstart", json={"idea": IDEA, "thread_id": "ld-4"})
            status = tc.get("/api/quickstart/ld-4").json()
            assert status["ready"] is True
            assert status["draft"] is False
            assert fp.has_draft(_root(tmp_path), "ld-4") is False
