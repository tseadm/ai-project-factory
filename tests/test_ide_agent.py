"""L100: AI-агент внутри IDE — план правок, запись, проверки и откат при регрессии.

Проверяем и пользу, и границы:

* **слово владельца** → план модели → запись файлов через `ide.save_file`
  (те же замки путей, что у кнопки Save), а не своим обходным путём;
* **проверки** сравниваются с тем, что было до правки, а не «вообще»: агент
  не выдаёт старые замечания продукта за свою вину и не прячет новые;
* **откат** — если замечаний стало больше, файлы возвращаются как было,
  созданные агентом — удаляются, и об этом сказано прямо (`rolled_back`);
* **границы** — без модели агент ничего не делает (`skipped`), чужие пути и
  служебные каталоги отклоняются, git и деплой агенту недоступны.
"""

from __future__ import annotations

import json
from contextlib import contextmanager
from pathlib import Path

import pytest

from factory.services import ide
from factory.services import ide_agent as ia

INDEX = (
    '<!DOCTYPE html>\n<html lang="ru">\n<head><meta charset="utf-8">'
    "<title>Продукт</title></head>\n<body>\n"
    '  <button id="go">Записаться</button>\n'
    '  <script src="app.js"></script>\n'
    "</body>\n</html>\n"
)
APP_JS = 'document.getElementById("go").addEventListener("click", () => {});\n'
BROKEN_JS = 'document.getElementById("ghost").addEventListener("click", () => {});\n'


def _product(workdir: Path, pid: str = "p1") -> Path:
    """Продукт прогона: страница, скрипт и служебный каталог `state`."""
    base = workdir / pid
    (base / "app").mkdir(parents=True, exist_ok=True)
    (base / "index.html").write_text(INDEX, encoding="utf-8")
    (base / "app.js").write_text(APP_JS, encoding="utf-8")
    (base / "state").mkdir(exist_ok=True)
    (base / "state" / "run.json").write_text("{}", encoding="utf-8")
    return base


class _FakeLLM:
    """Модель-заглушка: отдаёт заранее заданный план или падает."""

    def __init__(self, edits=None, *, reply="готово", error=""):
        self.edits = list(edits or [])
        self.reply = reply
        self.error = error
        self.prompts: list[str] = []

    def complete_json(self, prompt, *, schema=None, provider=None, temperature=0.0):
        self.prompts.append(prompt)
        if self.error:
            raise RuntimeError(self.error)
        return schema(
            reply=self.reply,
            edits=[ia.AgentEdit(**item) for item in self.edits],
        )


# ---------------------------------------------------------------------------
# Границы
# ---------------------------------------------------------------------------

class TestBoundaries:
    def test_a_missing_project_is_honest_not_a_crash(self, tmp_path):
        result = ia.run(tmp_path, "nope", "поправь", _FakeLLM())
        assert result["ok"] is False
        assert result["note"] == "нет такого проекта"

    def test_an_empty_task_is_refused(self, tmp_path):
        _product(tmp_path)
        result = ia.run(tmp_path, "p1", "   ", _FakeLLM())
        assert result["ok"] is False
        assert "нужно сообщение" in result["note"]

    def test_without_a_model_nothing_is_written(self, tmp_path):
        base = _product(tmp_path)
        result = ia.run(tmp_path, "p1", "поправь кнопку", None)
        assert result["status"] == "skipped"
        assert result["touched"] == []
        assert (base / "app.js").read_text(encoding="utf-8") == APP_JS

    def test_a_path_outside_the_product_is_rejected(self, tmp_path):
        _product(tmp_path)
        llm = _FakeLLM([{"path": "../outside.js", "content": "alert(1)\n"}])
        result = ia.run(tmp_path, "p1", "поправь", llm)
        assert result["status"] == "failed"
        assert result["steps"][0]["status"] == "rejected"
        assert not (tmp_path / "outside.js").exists()

    @pytest.mark.parametrize("path", ["state/run.json", ".git/config", "app.js/", ""])
    def test_service_paths_and_empties_are_rejected(self, tmp_path, path):
        _product(tmp_path)
        llm = _FakeLLM([{"path": path, "content": "x"}])
        result = ia.run(tmp_path, "p1", "поправь", llm)
        assert result["steps"][0]["status"] == "rejected"

    def test_the_prompt_carries_the_product_files(self, tmp_path):
        _product(tmp_path)
        llm = _FakeLLM()
        ia.run(tmp_path, "p1", "добавь подпись", llm)
        assert "добавь подпись" in llm.prompts[0]
        assert "app.js" in llm.prompts[0]
        assert "state/run.json" not in llm.prompts[0]

    def test_the_agent_never_commits(self, tmp_path):
        _product(tmp_path)
        llm = _FakeLLM([{"path": "app.js", "content": APP_JS + "// правка\n"}])
        result = ia.run(tmp_path, "p1", "поправь", llm)
        assert result["ok"] is True
        assert ide.git_state(tmp_path, "p1")["is_repo"] is False


# ---------------------------------------------------------------------------
# Применение правок
# ---------------------------------------------------------------------------

class TestApply:
    def test_a_good_edit_lands_on_disk(self, tmp_path):
        base = _product(tmp_path)
        llm = _FakeLLM([
            {"path": "app.js", "content": APP_JS + "// подпись\n", "summary": "подпись"},
        ])
        result = ia.run(tmp_path, "p1", "добавь подпись", llm)
        assert result["ok"] is True
        assert result["status"] == "applied"
        assert result["touched"] == ["app.js"]
        assert result["steps"][0]["status"] == "applied"
        assert "// подпись" in (base / "app.js").read_text(encoding="utf-8")
        assert result["checks"]["ran"] is True
        assert result["checks"]["new_errors"] == []

    def test_the_same_content_is_not_a_change(self, tmp_path):
        _product(tmp_path)
        llm = _FakeLLM([{"path": "app.js", "content": APP_JS}])
        result = ia.run(tmp_path, "p1", "поправь", llm)
        assert result["status"] == "no_changes"
        assert result["touched"] == []
        assert result["steps"][0]["status"] == "unchanged"

    def test_an_empty_plan_is_no_changes(self, tmp_path):
        _product(tmp_path)
        result = ia.run(tmp_path, "p1", "поправь", _FakeLLM([]))
        assert result["ok"] is True
        assert result["status"] == "no_changes"

    def test_a_new_file_is_created(self, tmp_path):
        base = _product(tmp_path)
        llm = _FakeLLM([{"path": "style.css", "content": "body { color: #111; }\n"}])
        result = ia.run(tmp_path, "p1", "добавь стили", llm)
        assert result["ok"] is True
        assert (base / "style.css").is_file()
        assert result["steps"][0]["status"] == "applied"

    def test_the_reply_is_kept_short(self, tmp_path):
        _product(tmp_path)
        result = ia.run(tmp_path, "p1", "поправь", _FakeLLM([], reply="  сделано  "))
        assert result["reply"] == "сделано"
        assert len(result["reply"]) <= ia.MAX_REPLY_CHARS

    def test_checks_can_be_skipped_when_asked(self, tmp_path):
        _product(tmp_path)
        llm = _FakeLLM([{"path": "app.js", "content": APP_JS + "// без проверок\n"}])
        result = ia.run(tmp_path, "p1", "поправь", llm, run_checks=False)
        assert result["status"] == "applied"
        assert result["checks"]["ran"] is False
        assert "проверки не запускались" in result["note"]


# ---------------------------------------------------------------------------
# Откат при регрессии
# ---------------------------------------------------------------------------

class TestRollback:
    def test_worse_checks_roll_the_file_back(self, tmp_path):
        base = _product(tmp_path)
        llm = _FakeLLM([{"path": "app.js", "content": BROKEN_JS}])
        result = ia.run(tmp_path, "p1", "перепиши скрипт", llm)
        assert result["ok"] is False
        assert result["status"] == "rolled_back"
        assert result["errors"]
        assert result["restored"] == ["app.js"]
        assert result["steps"][0]["status"] == "rolled_back"
        assert (base / "app.js").read_text(encoding="utf-8") == APP_JS

    def test_a_created_file_is_removed_on_rollback(self, tmp_path):
        base = _product(tmp_path)
        page = INDEX.replace(
            '<script src="app.js"></script>',
            '<script src="app.js"></script>\n  <script src="extra.js"></script>',
        )
        llm = _FakeLLM([
            {"path": "index.html", "content": page},
            {"path": "extra.js", "content": BROKEN_JS},
        ])
        result = ia.run(tmp_path, "p1", "добавь скрипт", llm)
        assert result["status"] == "rolled_back"
        assert not (base / "extra.js").exists()
        assert sorted(result["restored"]) == ["extra.js", "index.html"]
        assert (base / "index.html").read_text(encoding="utf-8") == INDEX

    def test_rollback_can_be_switched_off_explicitly(self, tmp_path):
        base = _product(tmp_path)
        llm = _FakeLLM([{"path": "app.js", "content": BROKEN_JS}])
        result = ia.run(tmp_path, "p1", "перепиши скрипт", llm, rollback=False)
        assert result["status"] == "failed"
        assert result["restored"] == []
        assert (base / "app.js").read_text(encoding="utf-8") == BROKEN_JS

    def test_the_line_says_about_the_rollback(self, tmp_path):
        _product(tmp_path)
        result = ia.run(
            tmp_path, "p1", "перепиши скрипт", _FakeLLM([{"path": "app.js", "content": BROKEN_JS}]),
        )
        line = ia.as_line(result)
        assert "rolled_back" in line
        assert "откат: 1" in line

    def test_old_problems_are_not_blamed_on_the_agent(self, tmp_path):
        base = _product(tmp_path)
        (base / "app.js").write_text(BROKEN_JS, encoding="utf-8")
        llm = _FakeLLM([{"path": "index.html", "content": INDEX.replace("Записаться", "Идти")}])
        result = ia.run(tmp_path, "p1", "поправь подпись", llm)
        assert result["status"] == "applied"
        assert result["checks"]["before"]["wiring"] >= 1
        assert result["checks"]["new_wiring"] == []


# ---------------------------------------------------------------------------
# Сбой модели
# ---------------------------------------------------------------------------

class TestModelFailure:
    def test_a_model_error_leaves_the_product_as_it_was(self, tmp_path):
        base = _product(tmp_path)
        result = ia.run(tmp_path, "p1", "поправь", _FakeLLM([], error="нет связи"))
        assert result["ok"] is False
        assert result["status"] == "failed"
        assert "модель не ответила" in result["note"]
        assert (base / "app.js").read_text(encoding="utf-8") == APP_JS

    def test_an_empty_reply_is_not_invented(self, tmp_path):
        _product(tmp_path)
        result = ia.run(tmp_path, "p1", "поправь", _FakeLLM([], reply=""))
        assert result["reply"] == ""


# ---------------------------------------------------------------------------
# История ходов
# ---------------------------------------------------------------------------

class TestHistory:
    def test_every_turn_is_written_to_the_project(self, tmp_path):
        _product(tmp_path)
        llm = _FakeLLM([{"path": "app.js", "content": APP_JS + "// 1\n"}])
        ia.run(tmp_path, "p1", "поправь", llm)
        turns = ia.load_history(tmp_path / "p1")
        assert len(turns) == 1
        assert turns[0]["status"] == "applied"
        assert turns[0]["touched"] == ["app.js"]

    def test_the_payload_shows_the_last_status(self, tmp_path):
        _product(tmp_path)
        ia.run(tmp_path, "p1", "поправь", _FakeLLM([]))
        payload = ia.history_payload(tmp_path, "p1")
        assert payload["ready"] is True
        assert payload["last_status"] == "no_changes"
        assert payload["limit"] == ia.MAX_EDITS

    def test_a_missing_project_has_no_history(self, tmp_path):
        payload = ia.history_payload(tmp_path, "nope")
        assert payload["ready"] is False
        assert payload["turns"] == []

    def test_a_broken_history_file_is_empty_not_a_crash(self, tmp_path):
        base = _product(tmp_path)
        (base / "state" / ia.HISTORY_NAME).write_text("{не json", encoding="utf-8")
        assert ia.load_history(base) == []


# ---------------------------------------------------------------------------
# Страница IDE и SPA
# ---------------------------------------------------------------------------

class TestAgentUi:
    def test_the_ide_page_has_the_agent_field(self, tmp_path):
        _product(tmp_path)
        page = ide.page(tmp_path, "p1")
        assert 'id="ide-ask"' in page
        assert 'data-action="ide-agent"' in page
        assert 'id="ide-agent-out"' in page
        assert "/agent" in page

    def test_the_ide_page_still_loads_no_external_scripts(self, tmp_path):
        _product(tmp_path)
        page = ide.page(tmp_path, "p1")
        assert "http://" not in page
        assert "https://" not in page
        assert "<script src" not in page

    def test_the_ide_page_does_not_ask_the_agent_on_its_own(self, tmp_path):
        _product(tmp_path)
        page = ide.page(tmp_path, "p1")
        assert "setInterval" not in page

    def test_the_spa_has_the_agent_card(self):
        html = (
            Path(__file__).resolve().parent.parent / "src" / "factory" / "web" / "static"
            / "index.html"
        ).read_text(encoding="utf-8")
        assert 'id="ia-project"' in html
        assert 'data-action="ia-run"' in html
        assert "/agent" in html


# ---------------------------------------------------------------------------
# Роуты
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

    try:
        with TestClient(web_app.app) as tc:
            yield tc
    finally:
        clear_settings_cache()


@pytest.fixture()
def client(tmp_path, monkeypatch):
    with _client(tmp_path, monkeypatch) as tc:
        yield tc


class TestAgentRoutes:
    def test_the_agent_answers_over_http(self, client, tmp_path):
        _product(tmp_path / "projects", "p1")
        r = client.post("/api/ide/p1/agent", json={"message": "добавь подпись"})
        assert r.status_code == 200
        body = r.json()
        assert body["project_id"] == "p1"
        assert body["status"] in ia.STATUSES
        assert "checks" in body

    def test_the_history_route_answers(self, client, tmp_path):
        _product(tmp_path / "projects", "p1")
        client.post("/api/ide/p1/agent", json={"message": "добавь подпись"})
        r = client.get("/api/ide/p1/agent")
        assert r.status_code == 200
        assert r.json()["ready"] is True
        assert r.json()["turns"]

    def test_an_empty_message_is_refused_by_the_schema(self, client, tmp_path):
        _product(tmp_path / "projects", "p1")
        r = client.post("/api/ide/p1/agent", json={"message": ""})
        assert r.status_code == 422

    def test_a_missing_project_is_answered_honestly(self, client):
        r = client.post("/api/ide/nope/agent", json={"message": "поправь"})
        assert r.status_code == 200
        assert r.json()["ok"] is False
        assert r.json()["note"] == "нет такого проекта"


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------

class TestAgentCli:
    def _run(self, tmp_path, monkeypatch, args: list[str]):
        from typer.testing import CliRunner

        from factory.cli import app as cli_app

        _prepare_env(tmp_path, monkeypatch)
        from factory.config import clear_settings_cache

        clear_settings_cache()
        return CliRunner().invoke(cli_app, args)

    def test_the_ask_option_runs_the_agent(self, tmp_path, monkeypatch):
        _product(tmp_path / "projects", "p1")
        result = self._run(
            tmp_path, monkeypatch, ["ide", "p1", "--ask", "добавь подпись", "--json"],
        )
        assert result.exit_code == 0, result.output
        payload = json.loads(result.stdout[result.stdout.index("{"):])
        assert payload["agent"]["status"] in ia.STATUSES
        assert payload["agent"]["project_id"] == "p1"

    def test_without_ask_there_is_no_agent_in_the_answer(self, tmp_path, monkeypatch):
        _product(tmp_path / "projects", "p1")
        result = self._run(tmp_path, monkeypatch, ["ide", "p1", "--json"])
        assert result.exit_code == 0, result.output
        payload = json.loads(result.stdout[result.stdout.index("{"):])
        assert "agent" not in payload

    def test_the_human_output_prints_the_agent_line(self, tmp_path, monkeypatch):
        _product(tmp_path / "projects", "p1")
        result = self._run(tmp_path, monkeypatch, ["ide", "p1", "--ask", "добавь подпись"])
        assert result.exit_code == 0, result.output
        assert "агент:" in result.output
