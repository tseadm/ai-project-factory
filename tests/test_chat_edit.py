"""L82: чат-правки продукта — слово → дифф → превью → деплой.

Петля проверяется по шагам: контекст (что видит модель), правка (что реально
пишется на диск и что отвергается), проверки (формат и связность), деплой (по
флагу и только с токеном) и история с откатом. Модель везде — заглушка: тесты
не должны зависеть от сети и денег.
"""

from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from factory.services import quickstart as qs
from factory.services.chat_edit import (
    MAX_EDITS,
    ChatResult,
    FileEdit,
    apply_edits,
    build_diff,
    chat_edit,
    chat_prompt,
    context_block,
    deploy_now,
    history_payload,
    is_editable,
    load_history,
    product_files,
    revert_last,
    run_checks,
)

PAGE = (
    '<!DOCTYPE html>\n<html lang="en"><head><meta charset="utf-8">\n'
    '<link rel="stylesheet" href="style.css">\n<title>Board</title></head>\n'
    '<body>\n<h1 id="title">Board</h1>\n<ul id="list"></ul>\n'
    '<script src="app.js"></script>\n</body></html>\n'
)
APP = "const list = document.getElementById('list');\n"
CSS = "body { font-family: system-ui; }\n"


# --------------------------------------------------------------------- хелперы


def _project(tmp_path: Path, name: str = "prod") -> Path:
    root = tmp_path / "projects" / name
    (root / "index.html").parent.mkdir(parents=True, exist_ok=True)
    (root / "index.html").write_text(PAGE, encoding="utf-8")
    (root / "app.js").write_text(APP, encoding="utf-8")
    (root / "style.css").write_text(CSS, encoding="utf-8")
    return root


class _StubLLM:
    """Заглушка модели: отдаёт заданный план и запоминает промпт."""

    def __init__(self, *, reply: str = "Готово", edits: list | None = None, boom=None) -> None:
        self.reply = reply
        self.edits = edits if edits is not None else []
        self.boom = boom
        self.prompt = ""
        self.schema_name = ""

    def complete_json(self, prompt: str, *, schema, provider=None, temperature=0.2, **_kw):
        self.prompt = prompt
        self.schema_name = getattr(schema, "__name__", "")
        if self.boom is not None:
            raise self.boom
        return schema.model_validate({"reply": self.reply, "edits": self.edits})


def _plain_settings(**overrides) -> SimpleNamespace:
    base = {"netlify_token": "", "vercel_token": "", "render_api_key": "", "hf_token": ""}
    base.update(overrides)
    return SimpleNamespace(**base)


# -------------------------------------------------------------------- контекст


def test_product_files_puts_the_preview_entry_first_and_skips_service_files(tmp_path):
    root = _project(tmp_path)
    (root / "state").mkdir()
    (root / "state" / "chat.json").write_text("{}", encoding="utf-8")
    (root / "state.json").write_text("{}", encoding="utf-8")
    (root / "node_modules").mkdir()
    (root / "node_modules" / "lib.js").write_text("x", encoding="utf-8")
    (root / ".git").mkdir()
    (root / ".git" / "config").write_text("x", encoding="utf-8")
    (root / "logo.png").write_bytes(b"\x89PNG")

    files = product_files(root)
    assert files[0] == "index.html"
    assert "app.js" in files and "style.css" in files
    assert all(not f.startswith(("state", "node_modules", ".git")) for f in files)
    assert "logo.png" not in files
    assert all(not f.endswith(".json") for f in files)


def test_only_product_static_is_editable():
    assert is_editable("index.html") is True
    assert is_editable("js/app.js") is True
    assert is_editable("style.css") is True
    # L93: код продукта тоже правится — бэкенд больше не «за кадром».
    assert is_editable("app/db.py") is True
    assert is_editable("app.py") is True
    for bad in (
        "", "state.json", "netlify.toml", "README.md", "logo.png",
        "node_modules/x.js", ".git/config", "state/chat.json", "venv/lib/x.py",
    ):
        assert is_editable(bad) is False, bad


def test_context_block_marks_a_file_that_did_not_fit(tmp_path):
    root = _project(tmp_path)
    (root / "big.css").write_text("a{}\n" * 4000, encoding="utf-8")
    block = context_block(root, ["index.html", "big.css"], max_chars=400)
    assert "### index.html" in block
    assert "не помещается в контекст" in block


def test_prompt_asks_for_whole_files_and_names_the_request(tmp_path):
    root = _project(tmp_path)
    prompt = chat_prompt(root, "Сделай кнопку синей")
    assert "Правка продукта словами" in prompt
    assert "Сделай кнопку синей" in prompt
    assert '"edits"' in prompt
    assert "ПОЛНОЕ новое содержимое" in prompt
    assert "### index.html" in prompt


# ---------------------------------------------------------------------- правки


def test_build_diff_is_empty_for_the_same_content():
    assert build_diff("index.html", "<h1>x</h1>", "<h1>x</h1>") == ""


def test_build_diff_marks_the_changed_line():
    diff = build_diff("index.html", "<h1>Старое</h1>", "<h1>Новое</h1>")
    assert "a/index.html" in diff and "b/index.html" in diff
    assert "-<h1>Старое</h1>" in diff
    assert "+<h1>Новое</h1>" in diff


def test_apply_edits_writes_the_file_and_keeps_a_snapshot(tmp_path):
    root = _project(tmp_path)
    changes, backup = apply_edits(
        root,
        [FileEdit(path="index.html", content=PAGE.replace('id="title">Board',
                                                         'id="title">Kanban — новое'),
                  summary="заголовок")],
        stamp="20240101-120000",
    )
    assert changes[0].action == "updated"
    assert changes[0].added == 1 and changes[0].removed == 1
    assert "Kanban — новое" in (root / "index.html").read_text(encoding="utf-8")
    assert backup == "state/chat-backup/20240101-120000"
    manifest = json.loads(
        (root / backup / "manifest.json").read_text(encoding="utf-8"),
    )
    assert manifest["files"][0]["path"] == "index.html"
    assert "Board" in manifest["files"][0]["before"]


def test_apply_edits_creates_and_deletes_files(tmp_path):
    root = _project(tmp_path)
    changes, _ = apply_edits(root, [FileEdit(path="about.html", content=PAGE)], stamp="s1")
    assert changes[0].action == "created"
    assert (root / "about.html").is_file()
    changes, _ = apply_edits(root, [FileEdit(path="about.html", delete=True)], stamp="s2")
    assert changes[0].action == "deleted"
    assert changes[0].removed == len(PAGE.splitlines())
    assert not (root / "about.html").exists()


def test_apply_edits_rejects_paths_outside_the_product(tmp_path):
    root = _project(tmp_path)
    outside = tmp_path / "outside.js"
    changes, backup = apply_edits(
        root,
        [
            FileEdit(path="../outside.js", content="x"),
            FileEdit(path="state.json", content="{}"),
            FileEdit(path="logo.png", content="x"),
        ],
        stamp="s3",
    )
    assert all(c.action == "rejected" for c in changes)
    assert all(c.reason for c in changes)
    assert not outside.exists()
    assert not (root / "state.json").exists()
    assert backup == ""


def test_apply_edits_does_not_touch_a_file_whose_content_is_the_same(tmp_path):
    root = _project(tmp_path)
    before = (root / "app.js").read_text(encoding="utf-8")
    changes, backup = apply_edits(root, [FileEdit(path="app.js", content=APP)], stamp="s4")
    assert changes[0].action == "unchanged"
    assert (root / "app.js").read_text(encoding="utf-8") == before
    assert backup == ""


def test_apply_edits_rejects_deleting_a_missing_file(tmp_path):
    root = _project(tmp_path)
    changes, _ = apply_edits(root, [FileEdit(path="ghost.js", delete=True)], stamp="s5")
    assert changes[0].action == "rejected"
    assert changes[0].reason == "файла нет"


# --------------------------------------------------------------------- проверки


def test_run_checks_reports_an_id_the_markup_does_not_have(tmp_path):
    root = _project(tmp_path)
    (root / "app.js").write_text("const x = document.getElementById('nope');\n", encoding="utf-8")
    errors, wiring = run_checks(root, ["app.js"])
    assert errors == []
    assert any("nope" in line for line in wiring)


def test_run_checks_reports_broken_html(tmp_path):
    root = _project(tmp_path)
    (root / "index.html").write_text("<html><body><div>без закрытия", encoding="utf-8")
    errors, _ = run_checks(root, ["index.html"])
    assert any("index.html" in line for line in errors)


def test_a_clean_product_passes_the_checks_quietly(tmp_path):
    root = _project(tmp_path)
    errors, wiring = run_checks(root, ["index.html", "app.js"])
    assert errors == []
    assert wiring == []


# ------------------------------------------------------------------------ деплой


def test_deploy_now_skips_without_a_hosting_token():
    out = deploy_now(_plain_settings(), "prod")
    assert out == {"status": "skipped", "reason": "no_hosting_token"}


def test_deploy_now_uses_the_same_deployer_as_the_cli(monkeypatch):
    calls: list[str] = []

    class _Deployer:
        @classmethod
        def from_settings(cls, settings):  # noqa: ANN001, ANN206 — тестовый дабл
            return cls()

        def deploy(self, project_id: str):  # noqa: ANN201 — тестовый дабл
            calls.append(project_id)
            return SimpleNamespace(
                ok=True, reason="", url="https://prod.netlify.app", dry_run=False,
            )

    monkeypatch.setattr("factory.services.deployer.Deployer", _Deployer)
    out = deploy_now(_plain_settings(netlify_token="t"), "prod")
    assert calls == ["prod"]
    assert out["status"] == "ok"
    assert out["url"] == "https://prod.netlify.app"


def test_a_failed_deploy_is_reported_not_hidden(monkeypatch):
    class _Deployer:
        @classmethod
        def from_settings(cls, settings):  # noqa: ANN001, ANN206 — тестовый дабл
            return cls()

        def deploy(self, project_id: str):  # noqa: ANN201 — тестовый дабл
            raise RuntimeError("хостинг лёг")

    monkeypatch.setattr("factory.services.deployer.Deployer", _Deployer)
    out = deploy_now(_plain_settings(netlify_token="t"), "prod")
    assert out["status"] == "failed"
    assert "хостинг лёг" in out["reason"]


# -------------------------------------------------------------------------- ход


def test_chat_edit_rewrites_the_file_and_reports_the_preview(tmp_path):
    root = _project(tmp_path)
    llm = _StubLLM(
        reply="Заголовок изменён.",
        edits=[{"path": "index.html", "content": PAGE.replace("Board", "Мой продукт"),
                "summary": "заголовок"}],
    )
    out = chat_edit(tmp_path / "projects", "prod", "Переименуй заголовок", llm)
    assert llm.schema_name == "ChatPlan"
    assert "Переименуй заголовок" in llm.prompt
    assert out.ok is True
    assert out.changed == ["index.html"]
    assert out.entry == "index.html"
    assert out.preview_url == "/preview/prod/"
    assert out.reply == "Заголовок изменён."
    assert out.deploy == {"status": "skipped", "reason": "not_requested"}
    assert "Мой продукт" in (root / "index.html").read_text(encoding="utf-8")
    assert len(load_history(root)) == 1


def test_chat_edit_history_keeps_the_diff_and_the_reply(tmp_path):
    _project(tmp_path)
    llm = _StubLLM(edits=[{"path": "style.css", "content": "body{color:red}\n"}])
    chat_edit(tmp_path / "projects", "prod", "сделай красный текст", llm)
    turn = load_history(tmp_path / "projects" / "prod")[-1]
    assert turn["message"] == "сделай красный текст"
    assert turn["changed"] == ["style.css"]
    assert "-body { font-family: system-ui; }" in turn["changes"][0]["diff"]


def test_chat_edit_keeps_the_product_when_the_model_fails(tmp_path):
    root = _project(tmp_path)
    before = (root / "index.html").read_text(encoding="utf-8")
    out = chat_edit(tmp_path / "projects", "prod", "что-нибудь", _StubLLM(boom=RuntimeError("402")))
    assert out.ok is False
    assert "модель не ответила" in out.errors[0]
    assert (root / "index.html").read_text(encoding="utf-8") == before
    assert load_history(root) == []


def test_chat_edit_reports_a_missing_project(tmp_path):
    out = chat_edit(tmp_path / "projects", "ghost", "что-нибудь", _StubLLM())
    assert out.ok is False
    assert "не найден" in out.errors[0]
    assert out.preview_url == ""


def test_chat_edit_needs_a_message(tmp_path):
    with pytest.raises(ValueError):
        chat_edit(tmp_path / "projects", "prod", "   ", _StubLLM())


def test_chat_edit_with_deploy_and_no_changes_skips_the_deploy(tmp_path):
    _project(tmp_path)
    out = chat_edit(
        tmp_path / "projects", "prod", "ничего не меняй", _StubLLM(),
        settings=_plain_settings(netlify_token="t"), deploy=True,
    )
    assert out.deploy == {"status": "skipped", "reason": "no_changes"}


def test_chat_edit_deploys_when_asked_and_a_token_exists(tmp_path, monkeypatch):
    _project(tmp_path)
    calls: list[str] = []

    class _Deployer:
        @classmethod
        def from_settings(cls, settings):  # noqa: ANN001, ANN206 — тестовый дабл
            return cls()

        def deploy(self, project_id: str):  # noqa: ANN201 — тестовый дабл
            calls.append(project_id)
            return SimpleNamespace(ok=True, reason="", url="https://p.netlify.app", dry_run=False)

    monkeypatch.setattr("factory.services.deployer.Deployer", _Deployer)
    out = chat_edit(
        tmp_path / "projects", "prod", "переименуй", _StubLLM(
            edits=[{"path": "index.html", "content": PAGE.replace("Board", "Новое")}],
        ),
        settings=_plain_settings(netlify_token="t"), deploy=True,
    )
    assert calls == ["prod"]
    assert out.deploy["status"] == "ok"
    assert out.deploy["url"] == "https://p.netlify.app"


def test_a_change_that_breaks_the_wiring_is_shown_but_does_not_fail_the_turn(tmp_path):
    _project(tmp_path)
    out = chat_edit(
        tmp_path / "projects", "prod", "убери список", _StubLLM(
            edits=[{"path": "app.js", "content": "document.getElementById('list');\n"}],
        ),
    )
    # разметку не меняли — связность в порядке; ломаем её правкой страницы
    assert out.ok is True
    assert out.wiring == []

    out = chat_edit(
        tmp_path / "projects", "prod", "убери список", _StubLLM(
            edits=[{"path": "index.html", "content": PAGE.replace(' id="list"', "")}],
        ),
    )
    assert out.ok is True
    assert any("list" in line for line in out.wiring)


def test_chat_edit_caps_the_number_of_files_per_turn(tmp_path):
    _project(tmp_path)
    edits = [{"path": f"page{i}.html", "content": PAGE} for i in range(MAX_EDITS + 4)]
    out = chat_edit(tmp_path / "projects", "prod", "наплоди страниц", _StubLLM(edits=edits))
    assert len(out.changes) == MAX_EDITS


def test_history_never_serves_the_chat_file_in_the_preview(tmp_path):
    _project(tmp_path)
    chat_edit(tmp_path / "projects", "prod", "переименуй", _StubLLM(
        edits=[{"path": "index.html", "content": PAGE.replace("Board", "Новое")}],
    ))
    root = tmp_path / "projects" / "prod"
    assert (root / "state" / "chat.json").is_file()
    assert qs.preview_asset(tmp_path / "projects", "prod", "state/chat.json") is None


def test_history_survives_a_broken_file(tmp_path):
    root = _project(tmp_path)
    (root / "state").mkdir(exist_ok=True)
    (root / "state" / "chat.json").write_text("{не json", encoding="utf-8")
    assert load_history(root) == []
    chat_edit(tmp_path / "projects", "prod", "переименуй", _StubLLM(
        edits=[{"path": "index.html", "content": PAGE.replace("Board", "Новое")}],
    ))
    assert len(load_history(root)) == 1


def test_history_payload_reports_preview_readiness(tmp_path):
    _project(tmp_path)
    payload = history_payload(tmp_path / "projects", "prod")
    assert payload["ready"] is True
    assert payload["entry"] == "index.html"
    assert payload["preview_url"] == "/preview/prod/"
    assert payload["turns"] == []
    assert history_payload(tmp_path / "projects", "ghost")["ready"] is False


def test_result_line_names_the_files_and_the_deploy_status():
    result = ChatResult(project_id="prod", changed=["index.html"],
                        deploy={"status": "skipped"})
    line = result.as_line()
    assert "index.html" in line and "деплой skipped" in line


# ------------------------------------------------------------------------- откат


def test_revert_last_restores_the_previous_content(tmp_path):
    root = _project(tmp_path)
    chat_edit(tmp_path / "projects", "prod", "переименуй", _StubLLM(
        edits=[{"path": "index.html", "content": PAGE.replace("Board", "Новое")}],
    ))
    assert "Новое" in (root / "index.html").read_text(encoding="utf-8")

    out = revert_last(root)
    assert out["ok"] is True
    assert out["restored"] == ["index.html"]
    assert (root / "index.html").read_text(encoding="utf-8") == PAGE


def test_a_second_revert_has_nothing_left_to_undo(tmp_path):
    root = _project(tmp_path)
    chat_edit(tmp_path / "projects", "prod", "переименуй", _StubLLM(
        edits=[{"path": "index.html", "content": PAGE.replace("Board", "Новое")}],
    ))
    assert revert_last(root)["ok"] is True
    second = revert_last(root)
    assert second["ok"] is False
    assert second["reason"] == "no_backup"


def test_revert_last_removes_a_file_that_an_edit_created(tmp_path):
    root = _project(tmp_path)
    chat_edit(tmp_path / "projects", "prod", "добавь страницу", _StubLLM(
        edits=[{"path": "about.html", "content": PAGE}],
    ))
    assert (root / "about.html").is_file()
    out = revert_last(root)
    assert out["restored"] == ["about.html"]
    assert not (root / "about.html").exists()


def test_revert_without_a_backup_is_an_honest_refusal(tmp_path):
    root = _project(tmp_path)
    assert revert_last(root) == {"ok": False, "reason": "no_backup", "restored": []}


def test_two_turns_in_a_row_keep_two_snapshots(tmp_path):
    """Метка хода уникальна: две правки подряд не перетирают «до-снимок»."""
    root = _project(tmp_path)
    for title in ("Первое", "Второе"):
        chat_edit(tmp_path / "projects", "prod", f"заголовок {title}", _StubLLM(
            edits=[{"path": "index.html",
                    "content": PAGE.replace('id="title">Board', f'id="title">{title}')}],
        ))
    stamps = sorted(p.name for p in (root / "state" / "chat-backup").iterdir())
    assert len(stamps) == 2
    assert revert_last(root)["restored"] == ["index.html"]
    assert "Первое" in (root / "index.html").read_text(encoding="utf-8")
    assert revert_last(root)["restored"] == ["index.html"]
    assert (root / "index.html").read_text(encoding="utf-8") == PAGE


# -------------------------------------------------------------------- веб-слой


@pytest.fixture()
def client(tmp_path, monkeypatch):
    """Изолированный TestClient: mock-LLM и свой workdir."""
    monkeypatch.setenv("FACTORY_ENV", "test")
    monkeypatch.setenv("FACTORY_LLM_BACKEND", "mock")
    monkeypatch.setenv("FACTORY_CHECKPOINT_DB_PATH", str(tmp_path / "ckpt.sqlite3"))
    monkeypatch.setenv("FACTORY_WORKDIR_ROOT", str(tmp_path / "projects"))
    monkeypatch.setenv("FACTORY_GATES_DIR", str(tmp_path / "gates"))
    monkeypatch.chdir(tmp_path)

    from factory.config import clear_settings_cache

    clear_settings_cache()
    from fastapi.testclient import TestClient

    from factory.web.app import app

    with TestClient(app) as tc:
        yield tc
    clear_settings_cache()


def _seed(tmp_path: Path, name: str = "chatprod") -> Path:
    root = tmp_path / "projects" / name
    root.mkdir(parents=True, exist_ok=True)
    (root / "index.html").write_text(PAGE, encoding="utf-8")
    (root / "app.js").write_text(APP, encoding="utf-8")
    return root


def test_chat_endpoint_edits_the_product_and_returns_the_preview(client, tmp_path):
    _seed(tmp_path)
    r = client.post("/api/chat", json={"project_id": "chatprod", "message": "добавь маркер"})
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["ok"] is True
    assert body["changed"] == ["index.html"]
    assert body["preview_url"] == "/preview/chatprod/"
    assert body["deploy"]["status"] == "skipped"
    assert body["errors"] == []

    page = client.get("/preview/chatprod/index.html")
    assert page.status_code == 200
    assert "chat-edit: L82" in page.text


def test_chat_history_endpoint_returns_the_turns(client, tmp_path):
    _seed(tmp_path)
    client.post("/api/chat", json={"project_id": "chatprod", "message": "добавь маркер"})
    r = client.get("/api/chat/chatprod")
    assert r.status_code == 200
    body = r.json()
    assert body["ready"] is True
    assert body["preview_url"] == "/preview/chatprod/"
    assert len(body["turns"]) == 1
    assert body["turns"][0]["message"] == "добавь маркер"


def test_chat_revert_endpoint_puts_the_page_back(client, tmp_path):
    _seed(tmp_path)
    client.post("/api/chat", json={"project_id": "chatprod", "message": "добавь маркер"})
    assert "chat-edit: L82" in (tmp_path / "projects" / "chatprod" / "index.html").read_text(
        encoding="utf-8",
    )
    r = client.post("/api/chat/chatprod/revert")
    assert r.status_code == 200
    assert r.json()["ok"] is True
    assert "chat-edit: L82" not in (tmp_path / "projects" / "chatprod" / "index.html").read_text(
        encoding="utf-8",
    )


def test_chat_endpoint_validates_the_request(client):
    assert client.post("/api/chat", json={"project_id": "p", "message": ""}).status_code == 422
    assert client.post("/api/chat", json={"message": "привет"}).status_code == 422


def test_chat_endpoint_reports_a_missing_project_honestly(client, tmp_path):
    _seed(tmp_path)
    r = client.post("/api/chat", json={"project_id": "ghost", "message": "привет"})
    assert r.status_code == 200
    assert r.json()["ok"] is False
    assert "не найден" in r.json()["errors"][0]
