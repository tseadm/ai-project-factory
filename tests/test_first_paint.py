"""L86: первый пиксель — черновик превью из слов идеи, пока идёт забег.

Четыре вещи, которые обязаны быть верны:

* черновик пишется детерминированно и мгновенно — без LLM и без сети, и не
  попадает в каталог продукта (иначе проверки L80/L81/L83/L85 увидели бы его
  страницы, а деплой увёз бы его в свет);
* черновик помечен (`factory:first-paint`) и не вечен: устаревший не отдаётся;
* настоящий продукт всегда главнее черновика, и когда он собран — обещание
  снимается;
* замер честный: секунды до первого пикселя идут отдельным видом события,
  TTFV по-прежнему считает время до настоящего продукта.
"""

from __future__ import annotations

import html
import json
import os
import time
from contextlib import contextmanager
from pathlib import Path

import pytest

from factory.services import first_paint as fp
from factory.services import product_metrics as pm
from factory.services import quickstart as qs
from factory.services.mobile_layout import check_mobile

IDEA = "Страница записи для барбершопа. Три мастера, онлайн-запись и напоминания."


# ---------------------------------------------------------------------------
# Файл черновика
# ---------------------------------------------------------------------------

class TestDraftFile:
    def test_draft_dir_lives_next_to_projects(self, tmp_path):
        assert fp.draft_dir(tmp_path / "projects") == tmp_path / "first_paints"

    def test_draft_path_is_a_marked_html_file(self, tmp_path):
        path = fp.draft_path(tmp_path / "projects", "qs-5e19fb9f")
        assert path is not None
        assert path.name == "qs-5e19fb9f.html"
        assert path.parent == tmp_path / "first_paints"

    @pytest.mark.parametrize("bad", ["", "..", "../etc", "a/b", "p 1", "x" * 200, "p1\x00"])
    def test_a_bad_project_id_is_refused(self, tmp_path, bad):
        root = tmp_path / "projects"
        assert fp.draft_path(root, bad) is None
        assert fp.write_draft(root, bad, IDEA) is None
        assert fp.read_draft(root, bad) == ""
        assert fp.retire_draft(root, bad) is False

    def test_write_draft_creates_a_file_outside_the_product_dir(self, tmp_path):
        root = tmp_path / "projects"
        path = fp.write_draft(root, "qs-1", IDEA)
        assert path is not None and path.is_file()
        assert not (root / "qs-1").exists()
        assert fp.has_draft(root, "qs-1") is True

    def test_write_draft_overwrites_the_previous_draft(self, tmp_path):
        root = tmp_path / "projects"
        fp.write_draft(root, "qs-1", "Первая идея")
        fp.write_draft(root, "qs-1", "Вторая идея")
        text = fp.read_draft(root, "qs-1")
        assert "Вторая идея" in text
        assert "Первая идея" not in text

    def test_write_draft_never_raises_on_an_unwritable_path(self, tmp_path):
        blocker = tmp_path / "first_paints"
        blocker.write_text("файл, а не каталог", encoding="utf-8")
        assert fp.write_draft(tmp_path / "projects", "qs-1", IDEA) is None

    def test_read_draft_is_empty_without_a_file(self, tmp_path):
        root = tmp_path / "projects"
        assert fp.read_draft(root, "nope") == ""
        assert fp.has_draft(root, "nope") is False

    def test_read_draft_is_empty_when_the_file_is_not_utf8(self, tmp_path):
        root = tmp_path / "projects"
        path = fp.draft_path(root, "qs-1")
        assert path is not None
        path.parent.mkdir(parents=True)
        path.write_bytes(b"\xff\xfe\x00bad")
        assert fp.read_draft(root, "qs-1") == ""

    def test_a_stale_draft_stops_being_served(self, tmp_path):
        root = tmp_path / "projects"
        path = fp.write_draft(root, "qs-1", IDEA)
        assert path is not None
        old = time.time() - fp.STALE_SECONDS - 60
        os.utime(path, (old, old))
        assert fp.read_draft(root, "qs-1") == ""
        assert fp.has_draft(root, "qs-1") is False

    def test_max_age_none_ignores_the_age(self, tmp_path):
        root = tmp_path / "projects"
        path = fp.write_draft(root, "qs-1", IDEA)
        assert path is not None
        old = time.time() - fp.STALE_SECONDS - 60
        os.utime(path, (old, old))
        assert fp.read_draft(root, "qs-1", max_age=None) != ""

    def test_retire_draft_removes_the_promise(self, tmp_path):
        root = tmp_path / "projects"
        path = fp.write_draft(root, "qs-1", IDEA)
        assert path is not None
        assert fp.retire_draft(root, "qs-1") is True
        assert not path.exists()
        assert fp.retire_draft(root, "qs-1") is False

    def test_retire_draft_leaves_the_product_alone(self, tmp_path):
        root = tmp_path / "projects"
        product = root / "qs-1"
        product.mkdir(parents=True)
        page = product / "index.html"
        page.write_text("<h1>продукт</h1>", encoding="utf-8")
        assert fp.write_draft(root, "qs-1", IDEA) is not None
        assert fp.retire_draft(root, "qs-1") is True
        assert page.is_file()
        assert fp.has_draft(root, "qs-1") is False

    def test_as_dict_reports_the_draft_state(self, tmp_path):
        root = tmp_path / "projects"
        before = fp.as_dict(root, "qs-1")
        assert before["draft"] is False
        assert before["path"].endswith("qs-1.html")
        assert before["stale_s"] == fp.STALE_SECONDS
        assert fp.write_draft(root, "qs-1", IDEA) is not None
        assert fp.as_dict(root, "qs-1")["draft"] is True


# ---------------------------------------------------------------------------
# Заголовок из слов идеи
# ---------------------------------------------------------------------------

class TestHeadline:
    def test_the_first_sentence_becomes_the_title(self):
        assert fp.headline(IDEA) == "Страница записи для барбершопа"

    def test_a_short_idea_is_kept_whole(self):
        assert fp.headline("Кофейная подписка") == "Кофейная подписка"

    def test_a_long_sentence_is_cut_by_words(self):
        title = fp.headline(" ".join(["слово"] * 40))
        assert title.endswith("…")
        assert len(title) <= fp.TITLE_LIMIT + 1
        assert not title[:-1].endswith(" ")

    def test_an_empty_idea_gets_a_placeholder(self):
        assert fp.headline("   \n  ") == fp.DEFAULT_TITLE

    def test_a_chinese_idea_stops_at_the_chinese_period(self):
        assert fp.headline("记账应用。三个页面和导出") == "记账应用"

    def test_extra_whitespace_collapses_into_one_line(self):
        assert fp.headline("  Кофейная   подписка \n на месяц ") == "Кофейная подписка на месяц"


# ---------------------------------------------------------------------------
# Страница-обещание
# ---------------------------------------------------------------------------

class TestDraftPage:
    def test_the_page_carries_the_words_of_the_idea(self):
        page = fp.draft_html(IDEA, "qs-1")
        assert "Страница записи для барбершопа" in page
        assert "Три мастера" in page

    def test_the_page_escapes_the_idea(self):
        page = fp.draft_html("<script>alert(1)</script> и всё", "qs-1")
        assert "<script>" not in page
        assert html.escape("<script>") in page

    def test_the_page_is_marked_as_a_draft_and_not_indexed(self):
        page = fp.draft_html(IDEA, "qs-1")
        assert fp.is_draft(page) is True
        assert '<meta name="robots" content="noindex">' in page

    def test_a_real_product_page_is_not_a_draft(self):
        assert fp.is_draft("<!DOCTYPE html><html><body><h1>Готовый продукт</h1>") is False

    def test_the_page_refreshes_itself(self):
        page = fp.draft_html(IDEA, "qs-1")
        assert f'http-equiv="refresh" content="{fp.REFRESH_SECONDS}"' in page
        assert "обновится сама" in page

    def test_the_page_opens_on_a_phone(self):
        page = fp.draft_html(IDEA, "qs-1")
        assert 'name="viewport"' in page
        assert "@media (max-width: 480px)" in page
        assert "@media (prefers-color-scheme: dark)" in page

    def test_the_page_names_the_project_and_the_steps(self):
        page = fp.draft_html(IDEA, "qs-1")
        assert "qs-1" in page
        assert "Идея принята" in page
        assert "Продукт в свете" in page

    def test_a_draft_of_an_empty_idea_is_still_a_page(self):
        page = fp.draft_html("", "qs-1")
        assert fp.is_draft(page) is True
        assert fp.DEFAULT_TITLE in page


# ---------------------------------------------------------------------------
# Черновик не попадает в проверки продукта
# ---------------------------------------------------------------------------

class TestDraftStaysOutOfTheProduct:
    def test_the_draft_never_lands_in_the_product_dir(self, tmp_path):
        root = tmp_path / "projects"
        path = fp.write_draft(root, "qs-1", IDEA)
        assert path is not None
        assert path.parent != root / "qs-1"
        assert not (root / "qs-1").exists()

    def test_product_checks_never_see_the_draft(self, tmp_path):
        root = tmp_path / "projects"
        product = root / "qs-1"
        product.mkdir(parents=True)
        (product / "index.html").write_text(
            '<!DOCTYPE html><html><head>'
            '<meta name="viewport" content="width=device-width, initial-scale=1">'
            "</head><body><h1>Продукт</h1></body></html>",
            encoding="utf-8",
        )
        assert fp.write_draft(root, "qs-1", IDEA) is not None
        report = check_mobile(product)
        assert report.pages == ("index.html",)
        assert report.no_viewport == ()


# ---------------------------------------------------------------------------
# Что показывать по адресу превью
# ---------------------------------------------------------------------------

class TestPreviewView:
    def test_nothing_is_shown_without_a_product_or_a_draft(self, tmp_path):
        assert qs.preview_view(tmp_path / "projects", "qs-1") == {
            "kind": "none", "entry": "", "url": "",
        }

    def test_the_draft_is_shown_while_there_is_no_product(self, tmp_path):
        root = tmp_path / "projects"
        assert fp.write_draft(root, "qs-1", IDEA) is not None
        view = qs.preview_view(root, "qs-1")
        assert view["kind"] == "draft"
        assert view["entry"] == ""
        assert view["url"] == "/preview/qs-1/"

    def test_the_product_wins_over_the_draft(self, tmp_path):
        root = tmp_path / "projects"
        product = root / "qs-1"
        product.mkdir(parents=True)
        (product / "index.html").write_text("<h1>настоящий</h1>", encoding="utf-8")
        assert fp.write_draft(root, "qs-1", IDEA) is not None
        view = qs.preview_view(root, "qs-1")
        assert view["kind"] == "product"
        assert view["entry"] == "index.html"

    def test_a_stale_draft_is_not_shown(self, tmp_path):
        root = tmp_path / "projects"
        path = fp.write_draft(root, "qs-1", IDEA)
        assert path is not None
        old = time.time() - fp.STALE_SECONDS - 60
        os.utime(path, (old, old))
        assert qs.preview_view(root, "qs-1")["kind"] == "none"

    def test_a_bad_project_id_shows_nothing(self, tmp_path):
        assert qs.preview_view(tmp_path / "projects", "../etc")["kind"] == "none"


# ---------------------------------------------------------------------------
# Метрика «первый пиксель» рядом с TTFV
# ---------------------------------------------------------------------------

class TestFirstPaintMetric:
    def _settings(self, tmp_path: Path):
        from factory.config import Settings

        s = Settings(
            env="test",
            gates_dir=str(tmp_path / "gates"),
            workdir_root=str(tmp_path / "projects"),
            checkpoint_db_path=str(tmp_path / "ckpt.sqlite3"),
            product_events_path=str(tmp_path / "events.jsonl"),
            accounts_path=str(tmp_path / "accounts.json"),
            billing_path=str(tmp_path / "billing.json"),
        )
        s.ensure_dirs()
        return s

    def test_the_event_lands_in_the_journal(self, tmp_path):
        s = self._settings(tmp_path)
        assert pm.record_first_paint(s, "qs-1", 0.42, account="acme") is True
        events = pm.load(s)
        assert [e.kind for e in events] == [pm.FIRST_PAINT]
        assert events[0].value == 0.42
        assert events[0].account == "acme"

    def test_the_median_and_the_tail_are_reported(self, tmp_path):
        s = self._settings(tmp_path)
        for value in (0.2, 0.4, 0.6, 9.0):
            pm.record_first_paint(s, "qs-1", value)
        block = pm.first_paint(pm.load(s))
        assert block["runs"] == 4
        assert block["median_s"] == 0.5
        assert block["max_s"] == 9.0
        assert block["available"] is True

    def test_without_samples_the_metric_is_unavailable(self):
        block = pm.first_paint([])
        assert block == {
            "runs": 0, "median_s": None, "p90_s": None, "max_s": None, "available": False,
        }

    def test_ttfv_and_first_paint_are_counted_apart(self, tmp_path):
        s = self._settings(tmp_path)
        pm.record_first_paint(s, "qs-1", 0.3)
        pm.record_preview_ready(s, "qs-1", 120.0)
        events = pm.load(s)
        assert pm.first_paint(events)["median_s"] == 0.3
        assert pm.ttfv(events)["median_s"] == 120.0

    def test_the_snapshot_has_the_first_paint_block(self, tmp_path):
        s = self._settings(tmp_path)
        pm.record_first_paint(s, "qs-1", 0.5)
        snap = pm.snapshot(s)
        assert snap["first_paint"]["available"] is True
        assert snap["ttfv"]["available"] is False

    def test_the_report_prints_the_first_paint(self, tmp_path):
        s = self._settings(tmp_path)
        pm.record_first_paint(s, "qs-1", 0.5)
        text = "\n".join(pm.as_lines(pm.snapshot(s)))
        assert "Первый пиксель: медиана 0.5" in text

    def test_the_report_says_when_there_is_no_sample(self, tmp_path):
        s = self._settings(tmp_path)
        text = "\n".join(pm.as_lines(pm.snapshot(s)))
        assert "Первый пиксель: замеров нет" in text


# ---------------------------------------------------------------------------
# Роуты: черновик появляется сразу и уступает место продукту
# ---------------------------------------------------------------------------

def _prepare_env(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setenv("FACTORY_ENV", "test")
    monkeypatch.setenv("FACTORY_LLM_BACKEND", "mock")
    monkeypatch.setenv("FACTORY_AUTO_APPROVE_GATES", "false")
    monkeypatch.setenv("FACTORY_CHECKPOINT_DB_PATH", str(tmp_path / "ckpt.sqlite3"))
    monkeypatch.setenv("FACTORY_WORKDIR_ROOT", str(tmp_path / "projects"))
    monkeypatch.setenv("FACTORY_GATES_DIR", str(tmp_path / "gates"))
    monkeypatch.setenv("FACTORY_PRODUCT_EVENTS_PATH", str(tmp_path / "events.jsonl"))
    monkeypatch.chdir(tmp_path)


@contextmanager
def _client(tmp_path: Path, monkeypatch, *, stub_jobs: bool = True):
    _prepare_env(tmp_path, monkeypatch)
    from factory.config import clear_settings_cache

    clear_settings_cache()
    from fastapi.testclient import TestClient

    from factory.web import app as web_app

    if stub_jobs:
        # Забег в потоке — не предмет этих тестов: черновик пишется до него.
        monkeypatch.setattr(web_app._jobs, "start", lambda job, fn, webhook_url="": None)
    try:
        with TestClient(web_app.app) as tc:
            yield tc
    finally:
        clear_settings_cache()


@pytest.fixture()
def client(tmp_path, monkeypatch):
    with _client(tmp_path, monkeypatch) as tc:
        yield tc


@pytest.fixture()
def live_client(tmp_path, monkeypatch):
    with _client(tmp_path, monkeypatch, stub_jobs=False) as tc:
        yield tc


class TestFirstPaintRoutes:
    def test_quickstart_writes_the_draft_at_once(self, client, tmp_path):
        r = client.post("/api/quickstart", json={"idea": IDEA})
        assert r.status_code == 202
        body = r.json()
        assert body["draft"] is True
        text = fp.read_draft(tmp_path / "projects", body["thread_id"])
        assert fp.is_draft(text) is True
        assert "Страница записи для барбершопа" in text

    def test_the_preview_url_opens_the_draft_immediately(self, client):
        body = client.post("/api/quickstart", json={"idea": IDEA}).json()
        page = client.get(f"/preview/{body['thread_id']}")
        assert page.status_code == 200
        assert fp.is_draft(page.text) is True
        assert "Страница записи для барбершопа" in page.text

    def test_the_status_tells_the_draft_from_the_product(self, client):
        body = client.post("/api/quickstart", json={"idea": IDEA}).json()
        status = client.get(f"/api/quickstart/{body['thread_id']}").json()
        assert status["draft"] is True
        assert status["ready"] is False
        assert status["entry"] == ""
        assert status["preview_url"] == f"/preview/{body['thread_id']}/"

    def test_the_product_replaces_the_draft_at_the_same_url(self, client, tmp_path):
        client.post("/api/quickstart", json={"idea": IDEA, "thread_id": "fp-2"})
        product = tmp_path / "projects" / "fp-2"
        product.mkdir(parents=True)
        (product / "index.html").write_text("<h1>Настоящий продукт</h1>", encoding="utf-8")

        r = client.get("/preview/fp-2", follow_redirects=False)
        assert r.status_code == 307
        assert r.headers["location"] == "/preview/fp-2/index.html"
        status = client.get("/api/quickstart/fp-2").json()
        assert status["ready"] is True
        assert status["draft"] is False

    def test_an_expired_draft_gives_the_honest_404(self, client, tmp_path):
        client.post("/api/quickstart", json={"idea": IDEA, "thread_id": "fp-3"})
        path = fp.draft_path(tmp_path / "projects", "fp-3")
        assert path is not None
        old = time.time() - fp.STALE_SECONDS - 60
        os.utime(path, (old, old))

        r = client.get("/preview/fp-3")
        assert r.status_code == 404
        assert "ещё не собрано" in r.text
        status = client.get("/api/quickstart/fp-3").json()
        assert status["draft"] is False
        assert status["preview_url"] == ""

    def test_nothing_here_is_still_a_404_and_no_draft(self, client):
        assert client.get("/preview/nothing-here").status_code == 404
        assert client.get("/api/quickstart/nothing-here").json()["draft"] is False

    def test_a_bad_thread_id_writes_no_draft(self, client, tmp_path):
        r = client.post("/api/quickstart", json={"idea": IDEA, "thread_id": "../evil"})
        assert r.status_code == 202
        assert r.json()["draft"] is False
        assert not (tmp_path / "evil.html").exists()
        assert not (tmp_path / "first_paints").exists()

    def test_the_first_paint_is_measured_in_the_journal(self, client, tmp_path):
        client.post("/api/quickstart", json={"idea": IDEA, "thread_id": "fp-m"})
        path = tmp_path / "events.jsonl"
        rows = [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line]
        kinds = [row["kind"] for row in rows]
        assert "run_started" in kinds
        assert "first_paint" in kinds
        paint = next(row for row in rows if row["kind"] == "first_paint")
        assert paint["project_id"] == "fp-m"
        assert 0.0 <= paint["value"] < 5.0

    def test_the_draft_is_retired_when_the_real_product_is_built(
        self, live_client, tmp_path, monkeypatch,
    ):
        # Mock-LLM не пишет настоящий index.html, поэтому вход превью подменяем:
        # проверяем именно то, что забег снимает обещание, когда продукт собран.
        monkeypatch.setattr(qs, "preview_entry", lambda root, pid: "index.html")
        r = live_client.post("/api/quickstart", json={"idea": IDEA, "thread_id": "fp-live"})
        assert r.status_code == 202
        assert r.json()["draft"] is True
        job_id = r.json()["job_id"]

        job: dict = {}
        for _ in range(240):
            job = live_client.get(f"/api/jobs/{job_id}").json()
            if job["status"] in ("done", "error"):
                break
            time.sleep(0.25)
        assert job["status"] == "done", job
        assert fp.has_draft(tmp_path / "projects", "fp-live") is False
