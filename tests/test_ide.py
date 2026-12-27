"""L97: настоящая IDE — дерево, редактор, проверки, git и превью в одном окне.

Проверяем четыре вещи, из которых две — про пользу, а две — про границы:

* **дерево и чтение**: человек видит файлы продукта, служебное (`state`, `.git`,
  `node_modules`) и чужие пути наружу не выходят;
* **запись с проверками**: правка сохраняется, а расхождение `id`, селекторов и
  вызовов `/api/…` ловится сразу, в тот же ответ;
* **git — только по воле человека**: `git_commit` и `git_restore` не вызываются
  сами, а точка таймлайна возвращает файл к прежнему содержимому;
* **страница**: идентификатор проекта экранируется, внешних скриптов нет,
  панели (дерево, редактор, проверки, git, превью) на месте.
"""

from __future__ import annotations

import json
from contextlib import contextmanager
from pathlib import Path

import pytest

from factory.services import first_paint as fp
from factory.services import ide

INDEX = (
    '<!DOCTYPE html>\n<html lang="ru">\n<head><meta charset="utf-8">'
    "<title>Продукт</title></head>\n<body>\n"
    '  <button id="go">Записаться</button>\n'
    '  <script src="app.js"></script>\n'
    "</body>\n</html>\n"
)
APP_JS = (
    'document.getElementById("go").addEventListener("click", () => {});\n'
)
PY = "VALUE = 1\n"


def _product(workdir: Path, pid: str = "p1") -> Path:
    """Продукт в каталоге прогона: страница, скрипт, питон и служебный `state`."""
    base = workdir / pid
    (base / "app").mkdir(parents=True, exist_ok=True)
    (base / "index.html").write_text(INDEX, encoding="utf-8")
    (base / "app.js").write_text(APP_JS, encoding="utf-8")
    (base / "app" / "main.py").write_text(PY, encoding="utf-8")
    (base / "state").mkdir(exist_ok=True)
    (base / "state" / "run.json").write_text("{}", encoding="utf-8")
    (base / "node_modules").mkdir(exist_ok=True)
    (base / "node_modules" / "lib.js").write_text("1\n", encoding="utf-8")
    return base


# ---------------------------------------------------------------------------
# Границы: что можно показать и куда можно писать
# ---------------------------------------------------------------------------

class TestBoundaries:
    def test_a_safe_id_gives_the_project_root(self, tmp_path):
        _product(tmp_path, "p1")
        assert ide.project_root(tmp_path, "p1") == tmp_path / "p1"

    @pytest.mark.parametrize("bad", ["", "..", "../etc", "a/b", "p 1", "x" * 200, "p1\x00"])
    def test_a_bad_project_id_is_refused(self, tmp_path, bad):
        assert ide.project_root(tmp_path, bad) is None

    def test_a_missing_project_is_none(self, tmp_path):
        assert ide.project_root(tmp_path, "nope") is None

    def test_a_text_file_inside_the_product_resolves(self, tmp_path):
        base = _product(tmp_path, "p1")
        assert ide.resolve_file(base, "app.js") == (base / "app.js").resolve()

    @pytest.mark.parametrize(
        "bad",
        ["", "../outside.txt", "/etc/passwd", "state/run.json", ".git/config",
         "node_modules/lib.js", "app.js/", "data.bin"],
    )
    def test_anything_outside_the_text_product_is_refused(self, tmp_path, bad):
        base = _product(tmp_path, "p1")
        (base / "data.bin").write_text("бинарник", encoding="utf-8")
        assert ide.resolve_file(base, bad) is None

    def test_a_symlink_out_of_the_product_is_refused(self, tmp_path):
        base = _product(tmp_path, "p1")
        outside = tmp_path / "outside.js"
        outside.write_text("alert(1)\n", encoding="utf-8")
        (base / "link.js").symlink_to(outside)
        assert ide.resolve_file(base, "link.js") is None

    def test_lang_of_knows_the_product_file_types(self):
        assert ide.lang_of("index.html") == "html"
        assert ide.lang_of("style.css") == "css"
        assert ide.lang_of("app.js") == "js"
        assert ide.lang_of("app/main.py") == "python"
        assert ide.lang_of("notes.unknown") == "text"


# ---------------------------------------------------------------------------
# Дерево
# ---------------------------------------------------------------------------

class TestTree:
    def test_the_entry_file_comes_first(self, tmp_path):
        _product(tmp_path, "p1")
        files = ide.tree(tmp_path, "p1")["files"]
        assert files[0]["path"] == "index.html"
        assert files[0]["entry"] is True

    def test_service_dirs_are_not_shown(self, tmp_path):
        _product(tmp_path, "p1")
        paths = [item["path"] for item in ide.tree(tmp_path, "p1")["files"]]
        assert "app/main.py" in paths
        assert not any(p.startswith(("state/", "node_modules/", ".git/")) for p in paths)

    def test_a_missing_project_is_not_an_error(self, tmp_path):
        result = ide.tree(tmp_path, "nope")
        assert result["exists"] is False
        assert result["files"] == []

    def test_the_tree_reports_sizes_and_truncation(self, tmp_path):
        _product(tmp_path, "p1")
        result = ide.tree(tmp_path, "p1", limit=1)
        assert result["count"] == 1
        assert result["truncated"] is True
        assert result["bytes"] > 0

    def test_symlinks_are_not_listed(self, tmp_path):
        base = _product(tmp_path, "p1")
        (base / "link.js").symlink_to(base / "app.js")
        paths = [item["path"] for item in ide.tree(tmp_path, "p1")["files"]]
        assert "link.js" not in paths


# ---------------------------------------------------------------------------
# Чтение и запись
# ---------------------------------------------------------------------------

class TestOpenFile:
    def test_a_file_is_read_with_lang_and_lines(self, tmp_path):
        _product(tmp_path, "p1")
        payload = ide.open_file(tmp_path, "p1", "index.html")
        assert payload["exists"] is True
        assert payload["lang"] == "html"
        assert payload["text"] == INDEX
        assert payload["lines"] == INDEX.count("\n") + 1

    def test_a_missing_file_says_so(self, tmp_path):
        _product(tmp_path, "p1")
        payload = ide.open_file(tmp_path, "p1", "app.js")
        assert payload["exists"] is True
        missing = ide.open_file(tmp_path, "p1", "nope.js")
        assert missing["exists"] is False
        assert missing["error"] == "файла нет"

    def test_a_path_outside_the_product_is_refused(self, tmp_path):
        _product(tmp_path, "p1")
        (tmp_path / "outside.txt").write_text("чужое\n", encoding="utf-8")
        payload = ide.open_file(tmp_path, "p1", "../outside.txt")
        assert payload["text"] == ""
        assert "путь вне продукта" in payload["error"]

    def test_a_missing_project_is_refused(self, tmp_path):
        assert ide.open_file(tmp_path, "nope", "index.html")["error"] == "нет такого проекта"

    def test_a_big_file_is_cut_honestly(self, tmp_path, monkeypatch):
        base = _product(tmp_path, "p1")
        (base / "big.js").write_text("x" * 50, encoding="utf-8")
        monkeypatch.setattr(ide, "MAX_OPEN_CHARS", 10)
        payload = ide.open_file(tmp_path, "p1", "big.js")
        assert payload["truncated"] is True
        assert payload["size"] == 50
        assert len(payload["text"]) == 10


class TestSaveFile:
    def test_a_saved_file_lands_on_disk(self, tmp_path):
        base = _product(tmp_path, "p1")
        result = ide.save_file(tmp_path, "p1", "app.js", "console.log(1);\n")
        assert result["ok"] is True
        assert result["saved"] is True
        assert result["changed"] is True
        assert (base / "app.js").read_text(encoding="utf-8") == "console.log(1);\n"
        assert result["bytes"] == len("console.log(1);\n")

    def test_the_same_text_is_not_a_save(self, tmp_path):
        _product(tmp_path, "p1")
        result = ide.save_file(tmp_path, "p1", "app.js", APP_JS)
        assert result["ok"] is True
        assert result["saved"] is False
        assert result["changed"] is False

    def test_a_new_file_gets_its_directories(self, tmp_path):
        base = _product(tmp_path, "p1")
        result = ide.save_file(tmp_path, "p1", "docs/readme.txt", "привет\n")
        assert result["ok"] is True
        assert (base / "docs" / "readme.txt").read_text(encoding="utf-8") == "привет\n"

    def test_a_broken_markup_wiring_is_reported_at_once(self, tmp_path):
        _product(tmp_path, "p1")
        result = ide.save_file(
            tmp_path, "p1", "app.js",
            'document.getElementById("ghost").addEventListener("click", () => '
            'fetch("/api/nope"));\n',
        )
        assert result["ok"] is True
        wiring = result["checks"]["wiring"]
        assert any("ghost" in line for line in wiring)
        assert any("/api/nope" in line for line in wiring)

    def test_writing_outside_the_product_is_refused(self, tmp_path):
        _product(tmp_path, "p1")
        result = ide.save_file(tmp_path, "p1", "../outside.js", "alert(1)\n")
        assert result["ok"] is False
        assert result["saved"] is False
        assert not (tmp_path / "outside.js").exists()

    def test_a_binary_name_is_refused(self, tmp_path):
        _product(tmp_path, "p1")
        result = ide.save_file(tmp_path, "p1", "payload.bin", "x")
        assert result["ok"] is False
        assert "не текстовый" in result["error"]

    def test_too_big_a_file_is_refused(self, tmp_path, monkeypatch):
        _product(tmp_path, "p1")
        monkeypatch.setattr(ide, "MAX_SAVE_BYTES", 10)
        result = ide.save_file(tmp_path, "p1", "app.js", "x" * 50)
        assert result["ok"] is False
        assert "больше" in result["error"]

    def test_a_missing_project_writes_nothing(self, tmp_path):
        result = ide.save_file(tmp_path, "nope", "app.js", "1")
        assert result["ok"] is False
        assert result["error"] == "нет такого проекта"

    def test_checks_can_be_skipped_when_asked(self, tmp_path):
        _product(tmp_path, "p1")
        result = ide.save_file(
            tmp_path, "p1", "app.js", 'fetch("/api/nope");\n', run_checks=False,
        )
        assert result["ok"] is True
        assert result["checks"] == {"errors": [], "wiring": []}


class TestChecks:
    def test_a_clean_product_is_green(self, tmp_path):
        _product(tmp_path, "p1")
        result = ide.check(tmp_path, "p1")
        assert result["ok"] is True
        assert result["errors"] == []
        assert result["wiring"] == []
        assert result["files"] == 3

    def test_a_broken_link_is_red(self, tmp_path):
        base = _product(tmp_path, "p1")
        (base / "index.html").write_text(
            '<!DOCTYPE html><html><body><script src="ghost.js"></script></body></html>',
            encoding="utf-8",
        )
        assert ide.check(tmp_path, "p1")["ok"] is False

    def test_the_scope_narrows_the_files_but_not_the_wiring(self, tmp_path):
        base = _product(tmp_path, "p1")
        (base / "index.html").write_text(
            '<!DOCTYPE html><html><body><script src="ghost.js"></script></body></html>',
            encoding="utf-8",
        )
        scoped = ide.check(tmp_path, "p1", paths=["app.js"])
        # Пофайловые проверки сужены до одного файла, но связность продукта
        # (`index.html` → `ghost.js`) — общая правда, и молчать о ней нельзя.
        assert scoped["files"] == 1
        assert any("ghost.js" in line for line in scoped["wiring"])
        assert scoped["ok"] is False

    def test_a_missing_project_is_red_not_a_crash(self, tmp_path):
        result = ide.check(tmp_path, "nope")
        assert result["ok"] is False
        assert result["errors"] == ["нет такого проекта"]

    def test_an_empty_product_says_so(self, tmp_path):
        (tmp_path / "empty").mkdir()
        result = ide.check(tmp_path, "empty")
        assert result["ok"] is False
        assert "нечего" in result["errors"][0]

    def test_deep_runs_the_project_ci(self, tmp_path, monkeypatch):
        _product(tmp_path, "p1")
        seen: dict[str, object] = {}

        def _fake(workdir, timeout=0.0):
            seen["called"] = True
            return ide.project_check.ProjectCheckResult(
                ok=False, kind="pytest", command="pytest", returncode=1,
                detail="1 failed",
            )

        monkeypatch.setattr(ide.project_check, "run_project_checks", _fake)
        result = ide.check(tmp_path, "p1", deep=True)
        assert seen.get("called") is True
        assert result["ok"] is False
        assert result["deep"]["kind"] == "pytest"
        assert "1 failed" in result["deep"]["detail"]


# ---------------------------------------------------------------------------
# Git
# ---------------------------------------------------------------------------

class TestGit:
    def test_a_plain_folder_is_not_a_repo_yet(self, tmp_path):
        _product(tmp_path, "p1")
        state = ide.git_state(tmp_path, "p1")
        assert state["is_repo"] is False
        assert state["commits"] == []

    def test_the_first_commit_creates_the_repo(self, tmp_path):
        _product(tmp_path, "p1")
        made = ide.git_commit(tmp_path, "p1", "первый коммит")
        assert made["ok"] is True
        state = ide.git_state(tmp_path, "p1")
        assert state["is_repo"] is True
        assert state["commits"]
        assert state["branch"]

    def test_an_edit_then_a_commit_is_a_new_point(self, tmp_path):
        _product(tmp_path, "p1")
        ide.git_commit(tmp_path, "p1", "старт")
        first = ide.git_state(tmp_path, "p1")["commits"][0]["sha"]
        ide.save_file(tmp_path, "p1", "app.js", "console.log(2);\n", run_checks=False)
        assert ide.git_state(tmp_path, "p1")["changed"]
        made = ide.git_commit(tmp_path, "p1", "правка кнопки")
        assert made["created"] is True
        assert made["message"] == "правка кнопки"
        commits = ide.git_state(tmp_path, "p1")["commits"]
        assert len(commits) >= 2
        assert commits[0]["sha"] != first
        assert ide.git_state(tmp_path, "p1")["changed"] == []

    def test_nothing_changed_means_no_empty_commit(self, tmp_path):
        _product(tmp_path, "p1")
        ide.git_commit(tmp_path, "p1", "старт")
        again = ide.git_commit(tmp_path, "p1", "ещё раз")
        assert again["ok"] is True
        assert again["created"] is False

    def test_restore_brings_the_file_back(self, tmp_path):
        base = _product(tmp_path, "p1")
        ide.git_commit(tmp_path, "p1", "старт")
        start = ide.git_state(tmp_path, "p1")["commits"][0]["sha"]
        ide.save_file(tmp_path, "p1", "app.js", "console.log(2);\n", run_checks=False)
        ide.git_commit(tmp_path, "p1", "правка")
        back = ide.git_restore(tmp_path, "p1", start)
        assert back["ok"] is True
        assert (base / "app.js").read_text(encoding="utf-8") == APP_JS

    def test_a_made_up_commit_is_refused(self, tmp_path):
        _product(tmp_path, "p1")
        ide.git_commit(tmp_path, "p1", "старт")
        back = ide.git_restore(tmp_path, "p1", "deadbeef")
        assert back["ok"] is False

    def test_an_empty_message_falls_back_to_the_default(self, tmp_path):
        _product(tmp_path, "p1")
        made = ide.git_commit(tmp_path, "p1", "   ")
        assert made.get("message", "") or made.get("detail")

    def test_a_missing_project_has_no_git(self, tmp_path):
        assert ide.git_state(tmp_path, "nope")["is_repo"] is False
        assert ide.git_commit(tmp_path, "nope", "м")["ok"] is False
        assert ide.git_restore(tmp_path, "nope", "abc1234")["ok"] is False


# ---------------------------------------------------------------------------
# Превью и страница
# ---------------------------------------------------------------------------

class TestPreview:
    def test_a_built_product_wins(self, tmp_path):
        _product(tmp_path, "p1")
        assert ide.preview_of(tmp_path, "p1")["kind"] == "product"

    def test_a_draft_is_shown_while_there_is_no_product(self, tmp_path):
        fp.write_draft(tmp_path, "qs-draft", "Страница записи для барбершопа")
        view = ide.preview_of(tmp_path, "qs-draft")
        assert view["kind"] == "draft"
        assert view["url"] == "/preview/qs-draft/"

    def test_nothing_when_there_is_nothing(self, tmp_path):
        assert ide.preview_of(tmp_path, "nope")["kind"] == "none"


class TestIdePage:
    def test_the_page_has_every_panel(self, tmp_path):
        _product(tmp_path, "p1")
        page = ide.page(tmp_path, "p1")
        for marker in ("ide-files", "ide-code", "ide-result", "ide-git", "ide-frame",
                       "ide-commit", "ide-save", "ide-check"):
            assert marker in page

    def test_the_page_talks_to_the_ide_api(self, tmp_path):
        _product(tmp_path, "p1")
        page = ide.page(tmp_path, "p1")
        assert "/api/ide/" in page
        assert "encodeURIComponent" in page

    def test_the_page_loads_no_external_scripts(self, tmp_path):
        _product(tmp_path, "p1")
        page = ide.page(tmp_path, "p1")
        assert "http://" not in page
        assert "https://" not in page
        assert "<script src" not in page

    def test_the_project_id_is_escaped(self, tmp_path):
        page = ide.page(tmp_path, '../x/"')
        assert '../x/"' not in page

    def test_the_preview_panel_points_at_the_product(self, tmp_path):
        _product(tmp_path, "p1")
        page = ide.page(tmp_path, "p1")
        assert 'src="/preview/p1/"' in page

    def test_the_page_hints_when_there_is_no_preview(self, tmp_path):
        (tmp_path / "empty").mkdir()
        page = ide.page(tmp_path, "empty")
        assert "Превью пока нет" in page

    def test_the_page_never_commits_on_its_own(self, tmp_path):
        _product(tmp_path, "p1")
        page = ide.page(tmp_path, "p1")
        # Коммит и откат — только по нажатию: в разметке это кнопки, а не автозапуск.
        assert 'data-action="ide-commit"' in page
        assert 'data-action="ide-restore"' not in page
        assert "setInterval" not in page


# ---------------------------------------------------------------------------
# Роуты: /ide/<id> и /api/ide/*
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


class TestIdeRoutes:
    def test_the_page_opens(self, client):
        r = client.get("/ide/p1")
        assert r.status_code == 200
        assert "ide-code" in r.text

    def test_the_tree_lists_the_files(self, client, tmp_path):
        _product(tmp_path / "projects", "p1")
        r = client.get("/api/ide/p1/tree")
        assert r.status_code == 200
        body = r.json()
        assert body["exists"] is True
        assert [item["path"] for item in body["files"]][0] == "index.html"

    def test_a_file_round_trips(self, client, tmp_path):
        base = _product(tmp_path / "projects", "p1")
        r = client.get("/api/ide/p1/file", params={"path": "app.js"})
        assert r.status_code == 200
        assert r.json()["text"] == APP_JS
        saved = client.post("/api/ide/p1/file", json={"path": "app.js", "text": "var x = 1;\n"})
        assert saved.status_code == 200
        assert saved.json()["saved"] is True
        assert (base / "app.js").read_text(encoding="utf-8") == "var x = 1;\n"

    def test_a_traversal_request_is_refused_with_200_and_a_reason(self, client, tmp_path):
        _product(tmp_path / "projects", "p1")
        r = client.get("/api/ide/p1/file", params={"path": "../../etc/passwd"})
        assert r.status_code == 200
        assert r.json()["text"] == ""
        assert r.json()["error"]

    def test_an_empty_path_is_a_validation_error(self, client):
        assert client.post("/api/ide/p1/file", json={"path": "", "text": "x"}).status_code == 422

    def test_checks_answer_over_http(self, client, tmp_path):
        _product(tmp_path / "projects", "p1")
        r = client.post("/api/ide/p1/check", json={"paths": ["app.js"], "deep": False})
        assert r.status_code == 200
        assert r.json()["ok"] is True

    def test_git_answers_and_commits(self, client, tmp_path):
        _product(tmp_path / "projects", "p1")
        first = client.get("/api/ide/p1/git")
        assert first.status_code == 200
        assert first.json()["is_repo"] is False
        made = client.post("/api/ide/p1/git/commit", json={"message": "старт"})
        assert made.status_code == 200
        assert made.json()["ok"] is True
        after = client.get("/api/ide/p1/git").json()
        assert after["is_repo"] is True
        assert after["commits"]

    def test_a_restore_needs_a_real_commit(self, client, tmp_path):
        _product(tmp_path / "projects", "p1")
        client.post("/api/ide/p1/git/commit", json={"message": "старт"})
        r = client.post("/api/ide/p1/git/restore", json={"sha": "deadbeef"})
        assert r.status_code == 200
        assert r.json()["ok"] is False

    def test_a_short_sha_is_a_validation_error(self, client):
        assert client.post("/api/ide/p1/git/restore", json={"sha": "ab"}).status_code == 422

    def test_the_preview_answer_names_the_product(self, client, tmp_path):
        _product(tmp_path / "projects", "p1")
        r = client.get("/api/ide/p1/preview")
        assert r.status_code == 200
        assert r.json()["kind"] == "product"
        assert r.json()["url"] == "/preview/p1/"


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------

class TestIdeCli:
    def _run(self, tmp_path, monkeypatch, args: list[str]):
        from typer.testing import CliRunner

        from factory.cli import app as cli_app

        _prepare_env(tmp_path, monkeypatch)
        from factory.config import clear_settings_cache

        clear_settings_cache()
        return CliRunner().invoke(cli_app, args)

    def test_the_command_prints_the_tree_and_git(self, tmp_path, monkeypatch):
        _product(tmp_path / "projects", "p1")
        result = self._run(tmp_path, monkeypatch, ["ide", "p1", "--json"])
        assert result.exit_code == 0, result.output
        payload = json.loads(result.stdout)
        assert payload["tree"]["exists"] is True
        assert payload["tree"]["files"][0]["path"] == "index.html"
        assert payload["git"]["is_repo"] is False
        assert payload["page_url"] == "/ide/p1"

    def test_checks_and_commit_run_only_when_asked(self, tmp_path, monkeypatch):
        _product(tmp_path / "projects", "p1")
        result = self._run(
            tmp_path, monkeypatch,
            ["ide", "p1", "--check", "--commit", "точка из консоли", "--json"],
        )
        assert result.exit_code == 0, result.output
        payload = json.loads(result.stdout)
        assert payload["checks"]["ok"] is True
        assert payload["commit"]["ok"] is True
        assert payload["git"]["is_repo"] is True

    def test_without_checks_nothing_is_claimed(self, tmp_path, monkeypatch):
        _product(tmp_path / "projects", "p1")
        result = self._run(tmp_path, monkeypatch, ["ide", "p1", "--json"])
        payload = json.loads(result.stdout)
        assert "checks" not in payload
        assert "commit" not in payload

    def test_the_project_argument_is_required(self, tmp_path, monkeypatch):
        result = self._run(tmp_path, monkeypatch, ["ide"])
        assert result.exit_code == 2

    def test_a_missing_project_is_reported_honestly(self, tmp_path, monkeypatch):
        result = self._run(tmp_path, monkeypatch, ["ide", "nope", "--json"])
        assert result.exit_code == 0, result.output
        payload = json.loads(result.stdout)
        assert payload["tree"]["exists"] is False
