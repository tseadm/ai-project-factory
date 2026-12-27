"""L98: один клик — всё включено, по-русски и без инженерных слов.

Проверяем то, ради чего это делалось:

* **обещание** (`plan`): до нажатия видно, что человек получит, и набросок уже
  готов — детерминированно и за миллисекунды;
* **«что включено»** (`included`): список честный — без токена хостинга пункт
  «публикация» выключен, и написано, что делать;
* **панель** (`checklist`): пять шагов человеческими словами, галочки по
  фактам на диске, подсказка «что дальше» и итоговая фраза; ничего не
  выдумывается — нет продукта, значит шаг не закрыт;
* **страница** (`page`): маркер фабрики, `noindex`, самообновление и ни одного
  внешнего скрипта;
* **один вход** (`POST /api/oneclick`): одна фраза — и в ответе набросок,
  сборка, панель и все ссылки; без идеи — честная 400.
"""

import html
import json
from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace

import pytest

from factory.services import first_paint as fp
from factory.services import one_click as oc

IDEA = "Приложение для записи в барбершоп с напоминаниями в WhatsApp"


def _product(workdir: Path, pid: str = "p1", *, slide: bool = True) -> Path:
    """Собранный продукт: вход превью и один правимый файл."""
    base = workdir / pid
    base.mkdir(parents=True, exist_ok=True)
    (base / "index.html").write_text("<h1>Запись</h1>", encoding="utf-8")
    (base / "app.js").write_text("console.log(1);\n", encoding="utf-8")
    if slide:
        (base / "pitch.json").write_text(
            json.dumps({"product_name": "Запись", "one_liner": IDEA}, ensure_ascii=False),
            encoding="utf-8",
        )
    return base


# ---------------------------------------------------------------------------
# Обещание: что человек получит
# ---------------------------------------------------------------------------

class TestPlan:
    def test_the_plan_names_all_five_steps(self):
        plan = oc.plan(IDEA)
        assert plan["steps"] == ["sketch", "draft", "product", "link", "ide"]

    def test_the_plan_answers_what_you_get_in_plain_words(self):
        titles = [item["title"] for item in oc.plan(IDEA)["promise"]]
        assert len(titles) == len(oc.PROMISE) == 5
        assert any("Суть и выгоды" in title for title in titles)
        assert any("Ссылка" in title for title in titles)

    def test_the_plan_already_carries_the_sketch(self):
        sketch = oc.plan(IDEA)["sketch"]
        assert sketch["essence"].startswith("Что это:")
        assert sketch["benefits"]

    def test_the_plan_is_deterministic(self):
        first = oc.plan(IDEA)
        second = oc.plan(IDEA)
        assert first["sketch"].get("essence") == second["sketch"].get("essence")
        assert first["title"] == second["title"]

    def test_an_empty_idea_gives_an_honest_empty_plan(self):
        plan = oc.plan("   ")
        assert plan["idea"] == ""
        assert plan["title"] == ""
        assert plan["sketch"] == {}
        assert len(plan["promise"]) == 5

    def test_a_long_idea_is_clipped(self):
        plan = oc.plan("слово " * 500)
        assert len(plan["idea"]) <= 401


# ---------------------------------------------------------------------------
# «Что включено»: честный список, без выдуманного «всё готово»
# ---------------------------------------------------------------------------

class TestIncluded:
    def _by_key(self, items):
        return {item["key"]: item for item in items}

    def test_the_always_on_parts_are_on(self):
        items = self._by_key(oc.included(None))
        assert items["sketch"]["on"] is True
        assert items["draft"]["on"] is True
        assert items["ide"]["on"] is True

    def test_a_demo_backend_does_not_pretend_to_have_a_model(self):
        items = self._by_key(oc.included(SimpleNamespace(llm_backend="mock")))
        assert items["llm"]["on"] is False
        assert "mock" in items["llm"]["note"]

    def test_a_real_model_is_named(self):
        items = self._by_key(oc.included(SimpleNamespace(llm_backend="real")))
        assert items["llm"]["on"] is True

    def test_publishing_is_off_without_a_token_and_says_why(self):
        items = self._by_key(oc.included(SimpleNamespace(netlify_token="")))
        assert items["publish"]["on"] is False
        assert "токен" in items["publish"]["note"].lower()

    def test_publishing_is_on_with_a_token(self):
        items = self._by_key(oc.included(SimpleNamespace(vercel_token="t")))
        assert items["publish"]["on"] is True

    def test_a_nice_link_needs_the_public_address(self):
        quiet = self._by_key(oc.included(SimpleNamespace(public_url="")))
        loud = self._by_key(oc.included(SimpleNamespace(public_url="https://f.example")))
        assert quiet["share"]["on"] is False
        assert loud["share"]["on"] is True

    def test_every_item_has_a_plain_note(self):
        for item in oc.included(None):
            assert item["title"]
            assert item["note"]


# ---------------------------------------------------------------------------
# Панель: пять шагов по фактам на диске
# ---------------------------------------------------------------------------

class TestChecklist:
    def _keys(self, panel, *, done: bool):
        return set(panel["done"] if done else panel["todo"])

    def test_an_idea_alone_closes_the_sketch_step(self, tmp_path):
        panel = oc.checklist(tmp_path, "p1", idea=IDEA)
        assert "sketch" in self._keys(panel, done=True)
        assert "draft" in self._keys(panel, done=False)
        assert panel["percent"] == 20
        assert panel["ready"] is False

    def test_the_panel_says_it_in_words_a_person_understands(self, tmp_path):
        panel = oc.checklist(tmp_path, "p1", idea=IDEA)
        assert "Пока ничего не собрано" in panel["summary"]
        assert all(step["title"] for step in panel["steps"])
        assert len(panel["steps"]) == 5

    def test_a_closed_step_has_no_hint_and_an_open_one_has(self, tmp_path):
        for step in oc.checklist(tmp_path, "p1", idea=IDEA)["steps"]:
            assert bool(step["hint"]) is (not step["done"])

    def test_the_draft_closes_the_draft_step(self, tmp_path):
        fp.write_draft(tmp_path, "p1", IDEA)
        panel = oc.checklist(tmp_path, "p1")
        assert "draft" in self._keys(panel, done=True)
        assert "sketch" in self._keys(panel, done=True)
        assert panel["percent"] == 40
        assert "Сборка идёт" in panel["summary"]

    def test_the_idea_comes_back_from_the_draft(self, tmp_path):
        fp.write_draft(tmp_path, "p1", IDEA)
        panel = oc.checklist(tmp_path, "p1")
        assert "барбершоп" in panel["idea"]
        assert panel["sketch"]["essence"].startswith("Что это:")

    def test_a_built_product_closes_the_product_and_ide_steps(self, tmp_path):
        _product(tmp_path, "p1")
        panel = oc.checklist(tmp_path, "p1", base_url="https://f.example")
        done = self._keys(panel, done=True)
        assert {"product", "ide", "link", "sketch"} <= done
        assert panel["ready"] is True
        assert panel["percent"] >= 80

    def test_the_link_needs_an_address_to_be_ready(self, tmp_path):
        _product(tmp_path, "p1")
        panel = oc.checklist(tmp_path, "p1")
        assert "link" in self._keys(panel, done=False)
        assert panel["ready"] is False
        assert "FACTORY_PUBLIC_URL" in panel["summary"]

    def test_a_draft_is_not_a_link_to_share(self, tmp_path):
        fp.write_draft(tmp_path, "p1", IDEA)
        panel = oc.checklist(tmp_path, "p1", base_url="https://f.example")
        assert "link" in self._keys(panel, done=False)

    def test_a_retired_draft_leaves_the_product_link(self, tmp_path):
        fp.write_draft(tmp_path, "p1", IDEA)
        _product(tmp_path, "p1")
        fp.retire_draft(tmp_path, "p1")
        panel = oc.checklist(tmp_path, "p1", base_url="https://f.example")
        assert "link" in self._keys(panel, done=True)
        assert panel["links"]["public"] == "https://f.example/preview/p1/"

    def test_the_idea_is_read_from_pitch_when_the_draft_is_gone(self, tmp_path):
        _product(tmp_path, "p1")
        panel = oc.checklist(tmp_path, "p1")
        assert "барбершоп" in panel["idea"]
        assert "sketch" in self._keys(panel, done=True)

    def test_without_any_idea_the_sketch_step_stays_open(self, tmp_path):
        _product(tmp_path, "p1", slide=False)
        panel = oc.checklist(tmp_path, "p1")
        assert "sketch" in self._keys(panel, done=False)
        assert panel["sketch"] == {}

    def test_the_panel_carries_the_ready_links(self, tmp_path):
        _product(tmp_path, "p1")
        links = oc.checklist(tmp_path, "p1", base_url="https://f.example")["links"]
        assert links["preview"] == "/preview/p1/"
        assert links["ide"] == "/ide/p1"
        assert links["done"] == "/done/p1"
        assert links["public"].startswith("https://f.example/")

    def test_a_bad_project_id_is_refused_with_words(self, tmp_path):
        panel = oc.checklist(tmp_path, "../etc")
        assert panel["steps"] == []
        assert "не найден" in panel["error"]
        assert panel["summary"] == panel["error"]
        assert panel["percent"] == 0
        assert panel["ready"] is False

    def test_the_panel_never_raises_on_a_missing_project(self, tmp_path):
        panel = oc.checklist(tmp_path, "no-such-project")
        assert panel["error"] == ""
        assert len(panel["steps"]) == 5
        assert panel["ready"] is False

    def test_the_line_for_the_logs_is_short(self, tmp_path):
        _product(tmp_path, "p1")
        line = oc.as_line(oc.checklist(tmp_path, "p1", idea=IDEA))
        assert line.startswith("сделано ")
        assert "осталось" in line
        assert len(line) < 200


# ---------------------------------------------------------------------------
# Страница «всё готово»: по-русски, без скриптов
# ---------------------------------------------------------------------------

class TestPage:
    def test_the_page_is_marked_as_the_factory_s_panel(self, tmp_path):
        page = oc.page(tmp_path, "p1", idea=IDEA)
        assert oc.MARKER in page
        assert 'name="robots" content="noindex"' in page

    def test_the_page_refreshes_itself_while_the_build_runs(self, tmp_path):
        assert "http-equiv=\"refresh\"" in oc.page(tmp_path, "p1", idea=IDEA)
        assert "http-equiv=\"refresh\"" not in oc.page(
            tmp_path, "p1", idea=IDEA, refresh=False
        )

    def test_the_page_loads_no_scripts_at_all(self, tmp_path):
        page = oc.page(tmp_path, "p1", idea=IDEA)
        assert "<script" not in page

    def test_the_page_tells_the_five_steps(self, tmp_path):
        page = oc.page(tmp_path, "p1", idea=IDEA)
        for title in ("Суть и выгоды", "Страница-черновик", "Настоящий продукт"):
            assert title in page

    def test_the_page_shows_what_is_included(self, tmp_path):
        page = oc.page(tmp_path, "p1", idea=IDEA, settings=SimpleNamespace(llm_backend="mock"))
        assert "Что включено" in page
        assert "Набросок: суть и выгоды за секунды" in page

    def test_the_page_shows_the_link_when_the_product_is_ready(self, tmp_path):
        _product(tmp_path, "p1")
        page = oc.page(tmp_path, "p1", base_url="https://f.example")
        assert "https://f.example/preview/p1/" in page
        assert 'href="/ide/p1"' in page

    def test_the_page_escapes_the_idea(self, tmp_path):
        raw = "<script>alert(1)</script> и барбершоп"
        page = oc.page(tmp_path, "p1", idea=raw)
        assert raw not in page
        assert html.escape(raw) in page

    def test_a_bad_project_id_never_lands_in_the_page(self, tmp_path):
        page = oc.page(tmp_path, '../x/"')
        assert '../x/"' not in page
        assert "не найден" in page

    def test_the_page_works_without_any_settings(self, tmp_path):
        page = oc.page(tmp_path, "no-such-project")
        assert oc.MARKER in page
        assert "Пока ничего не собрано" in page


# ---------------------------------------------------------------------------
# Роуты: один вход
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
def _client(tmp_path: Path, monkeypatch):
    _prepare_env(tmp_path, monkeypatch)
    from factory.config import clear_settings_cache

    clear_settings_cache()
    from fastapi.testclient import TestClient

    from factory.web import app as web_app

    # Забег в потоке — не предмет этих тестов: набросок и панель считаются до него.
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


class TestOneClickRoutes:
    def test_one_click_answers_with_the_sketch_and_the_panel(self, client):
        r = client.post("/api/oneclick", json={"idea": IDEA})
        assert r.status_code == 202
        body = r.json()
        assert body["one_click"] is True
        assert body["thread_id"].startswith("qs-")
        assert body["sketch"]["essence"].startswith("Что это:")
        assert len(body["promise"]) == 5
        assert len(body["panel"]["steps"]) == 5
        assert body["summary"] == body["panel"]["summary"]

    def test_one_click_gives_every_link_in_one_answer(self, client):
        body = client.post("/api/oneclick", json={"idea": IDEA}).json()
        pid = body["thread_id"]
        assert body["preview_url"] == f"/preview/{pid}/"
        assert body["ide_url"] == f"/ide/{pid}"
        assert body["done_url"] == f"/done/{pid}"
        assert body["status_url"].startswith("/api/jobs/")

    def test_one_click_tells_what_is_included(self, client):
        items = {i["key"]: i for i in client.post(
            "/api/oneclick", json={"idea": IDEA},
        ).json()["included"]}
        assert items["sketch"]["on"] is True
        assert items["publish"]["on"] is False

    def test_one_click_writes_the_draft_that_the_preview_opens(self, client, tmp_path):
        body = client.post("/api/oneclick", json={"idea": IDEA}).json()
        text = fp.read_draft(tmp_path / "projects", body["thread_id"])
        assert fp.is_draft(text) is True
        assert "барбершоп" in text

    def test_the_draft_step_is_closed_right_after_the_click(self, client):
        body = client.post("/api/oneclick", json={"idea": IDEA}).json()
        assert "draft" in body["panel"]["done"]
        assert body["panel"]["percent"] >= 40

    def test_an_empty_idea_is_refused(self, client):
        assert client.post("/api/oneclick", json={"idea": ""}).status_code == 422
        assert client.post("/api/oneclick", json={"idea": "  \n "}).status_code == 400

    def test_the_panel_endpoint_says_what_is_left(self, client):
        body = client.post("/api/oneclick", json={"idea": IDEA}).json()
        panel = client.get(f"/api/oneclick/{body['thread_id']}").json()
        assert panel["project_id"] == body["thread_id"]
        assert "product" in panel["todo"]
        assert panel["included"]

    def test_the_done_page_opens_for_a_person(self, client):
        body = client.post("/api/oneclick", json={"idea": IDEA}).json()
        page = client.get(f"/done/{body['thread_id']}")
        assert page.status_code == 200
        assert oc.MARKER in page.text
        assert "Что включено" in page.text

    def test_the_done_page_is_self_contained(self, client):
        page = client.get("/done/whatever-id").text
        assert "<script" not in page
        assert "<iframe" not in page
        assert "<style>" in page

    def test_a_rebuilt_product_closes_the_panel(self, client, tmp_path):
        body = client.post("/api/oneclick", json={"idea": IDEA}).json()
        pid = body["thread_id"]
        base = _product(tmp_path / "projects", pid)
        fp.retire_draft(tmp_path / "projects", pid)
        panel = client.get(f"/api/oneclick/{pid}").json()
        assert panel["ready"] is True
        assert "product" in panel["done"]
        assert "ide" in panel["done"]
        assert "Всё готово" in panel["summary"]
        assert (base / "index.html").is_file()


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------

class TestOneClickCli:
    def test_the_command_prints_the_sketch_and_the_panel(self, tmp_path, monkeypatch):
        from typer.testing import CliRunner

        from factory.cli import app as cli_app

        _prepare_env(tmp_path, monkeypatch)
        from factory.config import clear_settings_cache

        clear_settings_cache()
        result = CliRunner().invoke(cli_app, ["oneclick", IDEA, "--json"])
        assert result.exit_code == 0, result.output
        payload = json.loads(result.stdout[result.stdout.index("{") :])
        assert payload["draft"] is True
        assert payload["sketch"]["essence"].startswith("Что это:")
        assert payload["panel"]["project_id"] == payload["project_id"]
        assert len(payload["included"]) >= 4
        assert payload["note"]

    def test_the_command_shows_the_panel_of_a_project(self, tmp_path, monkeypatch):
        from typer.testing import CliRunner

        from factory.cli import app as cli_app

        _prepare_env(tmp_path, monkeypatch)
        _product(tmp_path / "projects", "p1")
        from factory.config import clear_settings_cache

        clear_settings_cache()
        result = CliRunner().invoke(cli_app, ["oneclick", "--project", "p1", "--json"])
        assert result.exit_code == 0, result.output
        payload = json.loads(result.stdout[result.stdout.index("{") :])
        panel = payload["panel"]
        assert "product" in panel["done"]
        assert "ide" in panel["done"]
        assert payload["note"] == ""

    def test_without_an_idea_the_command_stops(self, tmp_path, monkeypatch):
        from typer.testing import CliRunner

        from factory.cli import app as cli_app

        _prepare_env(tmp_path, monkeypatch)
        from factory.config import clear_settings_cache

        clear_settings_cache()
        result = CliRunner().invoke(cli_app, ["oneclick"])
        assert result.exit_code == 2
