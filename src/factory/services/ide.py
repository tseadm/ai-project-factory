"""IDE в браузере (L97): дерево файлов, редактор, проверки, git и превью.

Зачем: у фабрики уже были отдельные инструменты — панель блоков (L82), чат-правки
(L82), живое окружение с dev-сервером и таймлайном (L95), — но не было места, где
человек видит проект **целиком**: где какие файлы, что в них написано, что говорит
проверка и что изменилось в git. Эта IDE — такое место, и она работает поверх того
же каталога продукта, ничего не копируя и не переписывая.

Границы (важно, потому что это редактор с записью на диск):

* пишем только внутрь каталога проекта и только в текстовые файлы продукта
  (`chat_edit.is_editable`) размером не больше `MAX_SAVE_BYTES`;
* `..`, абсолютные пути, ссылки и служебные каталоги (`state`, `.git`,
  `node_modules`) отсекаются **до** чтения и записи, а не после;
* сети нет: проверки — локальные (`chat_edit.run_checks`, при `deep=True`
  ещё и `project_check.run_project_checks`), git — локальный;
* коммит и откат делает **только человек** (кнопка в IDE или команда CLI): IDE
  сама ничего не коммитит и не пушует — это чужая история.
"""

from __future__ import annotations

import html as html_lib
import logging
import re
from pathlib import Path
from typing import Any

from factory.services import chat_edit, live_dev, project_check, quickstart
from factory.services.file_plan import clean_relative_path
from factory.services.git_service import GitError, GitService

logger = logging.getLogger("factory.ide")

#: Идентификатор проекта — тот же, что у превью: буквы, цифры, `-`, `_`, точка.
PROJECT_ID_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,80}")
#: Сколько файлов показывать в дереве (остальное — честный `truncated`).
MAX_TREE = 400
#: Сколько символов файла отдаём редактору (больше — не текст, а свалка).
MAX_OPEN_CHARS = 200_000
#: Больше этого сохранение отклоняется: в продукте нет файлов на полмегабайта.
MAX_SAVE_BYTES = 512 * 1024
#: Сколько точек истории показывать в git-панели.
MAX_COMMITS = 20
#: Сообщение коммита по умолчанию — то же, что у таймлайна живого окружения.
DEFAULT_COMMIT = live_dev.DEFAULT_CHECKPOINT
_ENTRY = "index.html"
LANG_BY_SUFFIX: dict[str, str] = {
    ".html": "html",
    ".htm": "html",
    ".css": "css",
    ".js": "js",
    ".mjs": "js",
    ".svg": "svg",
    ".txt": "text",
    ".py": "python",
}


# ---------------------------------------------------------------- границы


def project_root(workdir_root: Path | str, project_id: str) -> Path | None:
    """Каталог проекта, если идентификатор безопасен и каталог есть."""
    ident = str(project_id or "")
    if not PROJECT_ID_RE.fullmatch(ident):
        return None
    root = Path(workdir_root) / ident
    return root if root.is_dir() else None


def lang_of(rel: str) -> str:
    """Язык файла по расширению — для подписи в редакторе."""
    return LANG_BY_SUFFIX.get(Path(str(rel or "")).suffix.lower(), "text")


def resolve_file(root: Path, rel: str) -> Path | None:
    """Путь внутри продукта или `None`: чужие пути и не-текстовые файлы наружу.

    Три замка подряд: чистый относительный путь, разрешённый суффикс
    (`chat_edit.is_editable`) и `resolve()` внутри каталога проекта — чтобы
    ссылка внутри продукта не вывела редактор за границу.
    """
    clean = clean_relative_path(rel)
    if not clean or not chat_edit.is_editable(clean):
        return None
    path = (root / clean).resolve()
    try:
        path.relative_to(root.resolve())
    except ValueError:
        return None
    return path


# ---------------------------------------------------------------- дерево


def tree(workdir_root: Path | str, project_id: str, *, limit: int = MAX_TREE) -> dict[str, Any]:
    """Дерево файлов продукта: путь, размер, язык. Служебное не показываем."""
    ident = str(project_id or "")
    root = project_root(workdir_root, ident)
    if root is None:
        return {
            "project_id": ident, "exists": False, "files": [], "count": 0,
            "bytes": 0, "truncated": False,
        }
    files: list[dict[str, Any]] = []
    total = 0
    truncated = False
    try:
        candidates = sorted(root.rglob("*"))
    except OSError:  # noqa: PERF203 — обход каталога: сбой чтения не повод падать
        candidates = []
    for path in candidates:
        if len(files) >= max(1, int(limit)):
            truncated = True
            break
        rel = path.relative_to(root).as_posix()
        if path.is_symlink() or not path.is_file() or not chat_edit.is_editable(rel):
            continue
        try:
            size = path.stat().st_size
        except OSError:
            size = 0
        files.append(
            {"path": rel, "size": size, "lang": lang_of(rel), "entry": rel == _ENTRY},
        )
        total += size
    # Вход продукта — первым: с него человек и начинает смотреть.
    files.sort(key=lambda item: (0 if item["entry"] else 1, item["path"]))
    return {
        "project_id": ident, "exists": True, "files": files, "count": len(files),
        "bytes": total, "truncated": truncated,
    }


# ---------------------------------------------------------------- файл


def open_file(workdir_root: Path | str, project_id: str, rel: str) -> dict[str, Any]:
    """Прочитать файл продукта для редактора. Никогда не бросает."""
    clean = clean_relative_path(rel)
    payload: dict[str, Any] = {
        "path": clean, "text": "", "size": 0, "lines": 0, "lang": lang_of(clean),
        "truncated": False, "editable": chat_edit.is_editable(clean), "exists": False,
        "error": "",
    }
    root = project_root(workdir_root, project_id)
    if root is None:
        payload["error"] = "нет такого проекта"
        return payload
    path = resolve_file(root, rel)
    if path is None:
        payload["error"] = "путь вне продукта или файл не текстовый"
        return payload
    if not path.is_file():
        payload["error"] = "файла нет"
        return payload
    try:
        raw = path.read_bytes()
    except OSError as exc:
        payload["error"] = f"файл не читается: {type(exc).__name__}"
        return payload
    text = raw[:MAX_OPEN_CHARS].decode("utf-8", errors="replace")
    payload.update(
        {
            "text": text,
            "size": len(raw),
            "lines": text.count("\n") + 1 if text else 0,
            "truncated": len(raw) > MAX_OPEN_CHARS,
            "exists": True,
        },
    )
    return payload


def save_file(
    workdir_root: Path | str,
    project_id: str,
    rel: str,
    text: str,
    *,
    run_checks: bool = True,
) -> dict[str, Any]:
    """Записать файл продукта и сразу прогнать быстрые проверки.

    Проверки здесь не украшение: правка в IDE ловит расхождение `id`, селекторов
    и вызовов `/api/…` в тот же миг, а не через десять минут на вердикте.
    """
    clean = clean_relative_path(rel)
    payload: dict[str, Any] = {
        "ok": False, "saved": False, "changed": False, "path": clean, "bytes": 0,
        "lines": 0, "error": "", "checks": {"errors": [], "wiring": []},
    }
    root = project_root(workdir_root, project_id)
    if root is None:
        payload["error"] = "нет такого проекта"
        return payload
    path = resolve_file(root, rel)
    if path is None:
        payload["error"] = "путь вне продукта или файл не текстовый"
        return payload
    body = str(text if text is not None else "")
    data = body.encode("utf-8")
    if len(data) > MAX_SAVE_BYTES:
        payload["error"] = f"файл больше {MAX_SAVE_BYTES // 1024} КБ — не сохраняем"
        return payload
    try:
        before = path.read_text(encoding="utf-8", errors="replace") if path.is_file() else ""
    except OSError:
        before = ""
    if before == body:
        # Ничего не изменилось: честно `saved=false`, файл не трогаем.
        payload.update(
            {"ok": True, "saved": False, "changed": False, "bytes": len(data),
             "lines": body.count("\n") + 1 if body else 0},
        )
        return payload
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(body, encoding="utf-8")
    except OSError as exc:
        payload["error"] = f"файл не записался: {type(exc).__name__}"
        return payload
    payload.update(
        {"ok": True, "saved": True, "changed": True, "bytes": len(data),
         "lines": body.count("\n") + 1 if body else 0},
    )
    if run_checks:
        payload["checks"] = _checks_for(root, [clean])
    logger.info("IDE: сохранён %s (%s байт)", clean, len(data))
    return payload


def _checks_for(root: Path, paths: list[str]) -> dict[str, list[str]]:
    """Быстрые проверки правки: разметка, селекторы, импорты, вызовы API."""
    try:
        errors, wiring = chat_edit.run_checks(root, paths)
    except Exception as exc:  # noqa: BLE001 — проверка вторична, сохранение важнее
        logger.warning("IDE: проверки не отработали: %s", exc)
        return {"errors": [f"проверки не отработали: {type(exc).__name__}"], "wiring": []}
    return {"errors": list(errors), "wiring": list(wiring)}


def check(
    workdir_root: Path | str,
    project_id: str,
    *,
    paths: list[str] | None = None,
    deep: bool = False,
    timeout: float = 120.0,
) -> dict[str, Any]:
    """Проверки продукта из IDE: быстрые всегда, проектный CI — по просьбе.

    `paths` сужает пофайловые проверки (разметка, скрипты, импорты) до нужных
    файлов. Связность продукта (`id`, селекторы, ссылки на файлы, вызовы
    `/api/…`) остаётся общей: она и есть правда о продукте целиком, и
    умалчивать о ней из-за узкого списка было бы враньём.
    """
    root = project_root(workdir_root, project_id)
    if root is None:
        return {
            "ok": False, "errors": ["нет такого проекта"], "wiring": [], "files": 0,
            "deep": {},
        }
    wanted = [clean for clean in (clean_relative_path(p) for p in (paths or [])) if clean]
    if not wanted:
        wanted = [
            item["path"] for item in tree(workdir_root, project_id)["files"]
        ]
    outcome: dict[str, Any] = {
        "ok": True, "errors": [], "wiring": [], "files": len(wanted), "deep": {},
    }
    if not wanted:
        outcome["ok"] = False
        outcome["errors"] = ["в продукте нет текстовых файлов — проверять нечего"]
        return outcome
    checks = _checks_for(root, wanted)
    outcome["errors"] = checks["errors"]
    outcome["wiring"] = checks["wiring"]
    outcome["ok"] = not checks["errors"] and not checks["wiring"]
    if deep:
        result = project_check.run_project_checks(root, timeout=timeout)
        outcome["deep"] = {
            "ok": bool(result.ok),
            "kind": result.kind,
            "command": result.command,
            "detail": str(result.detail or "")[:400],
        }
        outcome["ok"] = outcome["ok"] and bool(result.ok)
    return outcome


# ---------------------------------------------------------------- git


def git_state(
    workdir_root: Path | str,
    project_id: str,
    *,
    commits: int = MAX_COMMITS,
) -> dict[str, Any]:
    """Что в git: ветка, голова, изменённые файлы и точки истории."""
    ident = str(project_id or "")
    root = project_root(workdir_root, ident)
    state: dict[str, Any] = {
        "project_id": ident, "is_repo": False, "branch": "", "head": "",
        "changed": [], "commits": [],
    }
    if root is None:
        return state
    git = GitService(root)
    if not git.is_repo():
        return state
    state["is_repo"] = True
    state["head"] = (git.head_sha() or "")[:12]
    try:
        state["branch"] = git._run("rev-parse", "--abbrev-ref", "HEAD", check=False).strip()
    except GitError:
        state["branch"] = ""
    try:
        state["changed"] = git.changed_paths()[:50]
        state["commits"] = [
            {"sha": item.get("sha", ""), "short": item.get("short", ""),
             "message": item.get("message", ""), "when": item.get("when", "")}
            for item in git.history(max(1, int(commits)))
        ]
    except GitError as exc:
        logger.warning("IDE: git-состояние не прочитано: %s", exc)
    return state


def git_commit(
    workdir_root: Path | str,
    project_id: str,
    message: str = "",
    *,
    paths: list[str] | None = None,
) -> dict[str, Any]:
    """Точка на таймлайне по просьбе человека: коммит изменений продукта."""
    root = project_root(workdir_root, project_id)
    if root is None:
        return {"ok": False, "created": False, "detail": "нет такого проекта"}
    text = " ".join(str(message or "").split())[:200] or DEFAULT_COMMIT
    wanted = paths or None
    return live_dev.checkpoint(root, text, paths=wanted)


def git_restore(workdir_root: Path | str, project_id: str, sha: str) -> dict[str, Any]:
    """Вернуться к точке таймлайна (история не переписывается, откат — новый коммит)."""
    root = project_root(workdir_root, project_id)
    if root is None:
        return {"ok": False, "detail": "нет такого проекта"}
    return live_dev.restore(root, sha)


# ---------------------------------------------------------------- превью


def preview_of(workdir_root: Path | str, project_id: str) -> dict[str, Any]:
    """Что показывать в панели превью: продукт, черновик-обещание или ничего."""
    view = quickstart.preview_view(workdir_root, project_id)
    return {"kind": view["kind"], "url": view["url"], "entry": view["entry"]}


# ---------------------------------------------------------------- страница


def page(workdir_root: Path | str, project_id: str) -> str:
    """Страница `/ide/<project_id>`: дерево, редактор, проверки, git, превью."""
    ident = str(project_id or "")
    view = quickstart.preview_view(workdir_root, ident)
    preview = view["url"] if view["kind"] != "none" else ""
    hint = (
        ""
        if preview
        else "Превью пока нет: продукт ещё не собран, а набросок-обещание уже можно "
        "смотреть по адресу превью."
    )
    text = _PAGE.replace("__PROJECT__", html_lib.escape(ident, quote=True))
    text = text.replace("__ID__", html_lib.escape(ident, quote=True))
    text = text.replace("__PREVIEW_URL__", html_lib.escape(preview, quote=True))
    return text.replace("__HINT__", html_lib.escape(hint, quote=False))


_PAGE = """<!DOCTYPE html>
<html lang="ru">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>IDE — __PROJECT__</title>
<style>
  :root { color-scheme: dark light; }
  * { box-sizing: border-box; }
  body { margin: 0; font: 14px/1.45 system-ui, -apple-system, Segoe UI, sans-serif;
    background: #0f1115; color: #e6e8ee; }
  header { display: flex; gap: 10px; align-items: center; flex-wrap: wrap;
    padding: 10px 14px; border-bottom: 1px solid #8884; }
  header h1 { margin: 0; font-size: 15px; font-weight: 600; }
  header .grow { flex: 1 1 auto; }
  button { font: inherit; padding: 6px 10px; border-radius: 8px; min-height: 32px;
    border: 1px solid #8886; background: #1b1f27; color: inherit; cursor: pointer; }
  button.primary { background: #4f46e5; border-color: #4f46e5; color: #fff; }
  a.muted { opacity: .75; font-size: 12px; }
  main { display: grid; grid-template-columns: 260px minmax(360px, 1fr) minmax(280px, 34%);
    height: calc(100vh - 53px); }
  aside, .panel { overflow: auto; padding: 10px; }
  aside { border-right: 1px solid #8884; }
  .panel { border-left: 1px solid #8884; }
  h2 { font-size: 12px; text-transform: uppercase; letter-spacing: .06em;
    opacity: .65; margin: 0 0 8px; }
  .muted { opacity: .65; font-size: 12px; }
  #ide-files { list-style: none; margin: 0 0 16px; padding: 0; }
  #ide-files li { padding: 4px 8px; border-radius: 6px; cursor: pointer;
    font: 12px/1.5 ui-monospace, SFMono-Regular, Menlo, monospace;
    display: flex; gap: 8px; justify-content: space-between; }
  #ide-files li:hover { background: #8883; }
  #ide-files li.on { background: #4f46e555; }
  #ide-files li .sz { opacity: .5; }
  #ide-files li.entry .p { font-weight: 600; }
  #ide-editor-wrap { display: flex; flex-direction: column; height: 100%; }
  #ide-bar { display: flex; gap: 8px; align-items: center; flex-wrap: wrap;
    padding: 8px 12px; border-bottom: 1px solid #8884; }
  #ide-path { font: 12px/1.4 ui-monospace, Menlo, monospace; opacity: .85; }
  #ide-dirty { color: #f59e0b; font-size: 12px; }
  #ide-code { flex: 1 1 auto; width: 100%; border: 0; outline: 0; resize: none;
    padding: 10px 12px; background: #0b0d11; color: #e6e8ee;
    font: 13px/1.55 ui-monospace, SFMono-Regular, Menlo, monospace; tab-size: 2; }
  #ide-result { margin: 0; padding: 8px 12px; max-height: 150px; overflow: auto;
    border-top: 1px solid #8884; white-space: pre-wrap;
    font: 12px/1.45 ui-monospace, Menlo, monospace; }
  #ide-result.ok { color: #34d399; }
  #ide-result.bad { color: #f87171; }
  #ide-git ul { list-style: none; margin: 0 0 10px; padding: 0;
    font: 12px/1.5 ui-monospace, Menlo, monospace; }
  #ide-git li { display: flex; gap: 8px; justify-content: space-between;
    padding: 3px 0; border-bottom: 1px dashed #8883; }
  #ide-git button { min-height: 24px; padding: 2px 6px; font-size: 11px; }
  #ide-msg { width: 100%; font: inherit; padding: 6px 8px; border-radius: 8px;
    border: 1px solid #8886; background: #0b0d11; color: inherit; margin-bottom: 6px; }
  #ide-ask { width: 100%; font: inherit; padding: 6px 8px; border-radius: 8px;
    border: 1px solid #8886; background: #0b0d11; color: inherit; margin-bottom: 6px; }
  #ide-agent-out { margin: 8px 0 0; padding: 8px; max-height: 170px; overflow: auto;
    border: 1px solid #8884; border-radius: 8px; white-space: pre-wrap;
    font: 12px/1.45 ui-monospace, SFMono-Regular, Menlo, monospace; }
  #ide-frame { width: 100%; height: 58%; border: 1px solid #8884; border-radius: 8px;
    background: #fff; }
  #ide-hint { margin: 0; padding: 8px 14px; font-size: 12px; border-bottom: 1px solid #8884; }
  @media (max-width: 1000px) {
    main { grid-template-columns: 1fr; height: auto; }
    aside, .panel { border: 0; border-bottom: 1px solid #8884; max-height: 45vh; }
    #ide-code { min-height: 50vh; }
    #ide-frame { height: 40vh; }
  }
</style>
</head>
<body data-project="__ID__">
<header>
  <h1>IDE · __PROJECT__</h1>
  <span class="grow"></span>
  <button class="primary" data-action="ide-save" title="Ctrl/Cmd+S">Save</button>
  <button data-action="ide-check" title="Быстрые проверки правок">Run checks</button>
  <button data-action="ide-reload" title="Перечитать дерево и файл">Reload</button>
  <a class="muted" href="__PREVIEW_URL__" target="_blank" rel="noopener">Open preview</a>
</header>
<p id="ide-hint" hidden>__HINT__</p>
<main>
  <aside>
    <h2>Files</h2>
    <ul id="ide-files"></ul>
    <p class="muted" id="ide-tree-note">Загрузка…</p>
  </aside>
  <section id="ide-editor-wrap">
    <div id="ide-bar">
      <span id="ide-path">—</span>
      <span id="ide-dirty"></span>
      <span class="grow"></span>
      <span class="muted" id="ide-lang"></span>
    </div>
    <textarea id="ide-code" spellcheck="false" placeholder="Выберите файл слева"></textarea>
    <pre id="ide-result" hidden></pre>
  </section>
  <section class="panel">
    <h2>Agent</h2>
    <div id="ide-agent">
      <input id="ide-ask" placeholder="Что поправить в продукте?" maxlength="500">
      <button data-action="ide-agent" title="Агент: правки, проверки, откат">Ask agent</button>
      <pre id="ide-agent-out" hidden></pre>
    </div>
    <h2 style="margin-top:14px">Git</h2>
    <div id="ide-git">
      <p class="muted" id="ide-git-state">Загрузка…</p>
      <ul id="ide-changes"></ul>
      <input id="ide-msg" placeholder="Сообщение коммита" maxlength="120">
      <button data-action="ide-commit">Commit changes</button>
      <h2 style="margin-top:14px">History</h2>
      <ul id="ide-commits"></ul>
    </div>
    <h2>Preview</h2>
    <iframe id="ide-frame" src="__PREVIEW_URL__" title="Product preview"></iframe>
  </section>
</main>
<script>
(function () {
  "use strict";
  var body = document.body;
  var project = body.getAttribute("data-project") || "";
  var api = "/api/ide/" + encodeURIComponent(project);
  var list = document.getElementById("ide-files");
  var note = document.getElementById("ide-tree-note");
  var code = document.getElementById("ide-code");
  var pathBox = document.getElementById("ide-path");
  var langBox = document.getElementById("ide-lang");
  var dirtyBox = document.getElementById("ide-dirty");
  var result = document.getElementById("ide-result");
  var hint = document.getElementById("ide-hint");
  var frame = document.getElementById("ide-frame");
  var changes = document.getElementById("ide-changes");
  var commits = document.getElementById("ide-commits");
  var gitState = document.getElementById("ide-git-state");
  var msg = document.getElementById("ide-msg");
  var ask = document.getElementById("ide-ask");
  var agentOut = document.getElementById("ide-agent-out");
  var current = "";
  var saved = "";
  var dirty = false;

  function el(tag, text, cls) {
    var node = document.createElement(tag);
    if (text !== undefined && text !== null) { node.textContent = String(text); }
    if (cls) { node.className = cls; }
    return node;
  }

  function say(text, ok) {
    result.hidden = !text;
    result.textContent = text || "";
    result.className = ok ? "ok" : "bad";
  }

  function setDirty(value) {
    dirty = !!value;
    dirtyBox.textContent = dirty ? "не сохранено" : "";
  }

  function get(url) {
    return fetch(url, { headers: { Accept: "application/json" } }).then(function (r) {
      return r.json();
    });
  }

  function post(url, data) {
    return fetch(url, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(data || {})
    }).then(function (r) { return r.json(); });
  }

  function openFile(path) {
    get(api + "/file?path=" + encodeURIComponent(path)).then(function (data) {
      if (data.error) { say(data.error, false); return; }
      current = data.path || path;
      saved = data.text || "";
      code.value = saved;
      pathBox.textContent = current;
      langBox.textContent = data.lang || "";
      setDirty(false);
      var extra = data.truncated ? " (файл большой — показана часть)" : "";
      say("", true);
      if (extra) { say(extra, true); }
      Array.prototype.forEach.call(list.children, function (item) {
        item.classList.toggle("on", item.getAttribute("data-path") === current);
      });
    }).catch(function () { say("файл не открылся", false); });
  }

  function renderTree(data) {
    list.textContent = "";
    var files = data.files || [];
    if (!files.length) {
      note.textContent = data.exists
        ? "В продукте пока нет текстовых файлов."
        : "Такого проекта нет — сначала соберите продукт.";
      return;
    }
    files.forEach(function (item) {
      var li = el("li", null, item.entry ? "entry" : "");
      li.setAttribute("data-path", item.path);
      li.appendChild(el("span", item.path, "p"));
      li.appendChild(el("span", Math.max(1, Math.round((item.size || 0) / 1024)) + "K", "sz"));
      li.addEventListener("click", function () { openFile(item.path); });
      list.appendChild(li);
    });
    note.textContent = files.length + " файлов" + (data.truncated ? " (список обрезан)" : "");
  }

  function loadTree() {
    get(api + "/tree").then(renderTree).catch(function () {
      note.textContent = "дерево не загрузилось";
    });
  }

  function renderGit(data) {
    changes.textContent = "";
    commits.textContent = "";
    if (!data.is_repo) {
      gitState.textContent = "Проект ещё не под git — первый коммит создаст репозиторий.";
      return;
    }
    gitState.textContent = "ветка " + (data.branch || "—") + " · " + (data.head || "—");
    (data.changed || []).forEach(function (path) {
      changes.appendChild(el("li", path));
    });
    if (!(data.changed || []).length) {
      changes.appendChild(el("li", "изменений нет", "muted"));
    }
    (data.commits || []).forEach(function (item) {
      var li = el("li");
      li.appendChild(el("span", (item.short || "") + " " + (item.message || "")));
      var btn = el("button", "Restore");
      btn.addEventListener("click", function () {
        post(api + "/git/restore", { sha: item.sha }).then(function (out) {
          say(out.ok ? "Возврат к " + (item.short || "") : (out.detail || "не вышло"), out.ok);
          loadGit();
          loadTree();
          refreshPreview();
        });
      });
      li.appendChild(btn);
      commits.appendChild(li);
    });
  }

  function loadGit() {
    get(api + "/git").then(renderGit).catch(function () {
      gitState.textContent = "git-состояние не загрузилось";
    });
  }

  function refreshPreview() {
    if (!frame.getAttribute("src")) { return; }
    frame.src = frame.src.split("?")[0] + "?t=" + Date.now();
  }

  function save() {
    if (!current) { say("Сначала выберите файл", false); return; }
    post(api + "/file", { path: current, text: code.value }).then(function (data) {
      if (!data.ok) { say(data.error || "не сохранилось", false); return; }
      saved = code.value;
      setDirty(false);
      var checks = data.checks || {};
      var lines = (checks.errors || []).concat(checks.wiring || []);
      if (lines.length) {
        say(lines.join("\\n"), false);
      } else {
        say("Сохранено" + (data.changed ? "" : " (без изменений)") + " · проверки зелёные", true);
      }
      loadTree();
      loadGit();
      refreshPreview();
    }).catch(function () { say("сохранение не удалось", false); });
  }

  function runChecks() {
    post(api + "/check", { paths: current ? [current] : [] }).then(function (data) {
      var lines = (data.errors || []).concat(data.wiring || []);
      var deep = data.deep && data.deep.detail ? "\\nCI: " + data.deep.detail : "";
      var green = "Проверки зелёные (" + (data.files || 0) + " файлов)";
      say(lines.length ? lines.join("\\n") + deep : green + deep, data.ok);
    }).catch(function () { say("проверки не отработали", false); });
  }

  function runAgent() {
    var text = ask.value.trim();
    if (!text) { say("Напишите, что поправить в продукте", false); return; }
    agentOut.hidden = false;
    agentOut.textContent = "Агент думает…";
    post(api + "/agent", { message: text }).then(function (data) {
      var lines = [(data.status || "?") + " · " + (data.reply || data.note || "")];
      (data.steps || []).forEach(function (step) {
        lines.push((step.status || "") + " " + (step.path || "") +
          (step.note ? " — " + step.note : ""));
      });
      (data.errors || []).forEach(function (err) { lines.push("! " + err); });
      agentOut.textContent = lines.join("\\n");
      say(data.ok ? "Агент применил правку" : (data.note || "агент не смог"), !!data.ok);
      ask.value = "";
      loadTree();
      loadGit();
      refreshPreview();
    }).catch(function () { agentOut.textContent = "агент не ответил"; });
  }

  function commit() {
    post(api + "/git/commit", { message: msg.value || "" }).then(function (data) {
      if (!data.ok) { say(data.detail || "коммит не вышел", false); return; }
      var saved = "Точка сохранена: " + (data.short || "");
      say(data.created ? saved : (data.detail || "нечего коммитить"), true);
      msg.value = "";
      loadGit();
    }).catch(function () { say("коммит не удался", false); });
  }

  code.addEventListener("input", function () { setDirty(code.value !== saved); });
  code.addEventListener("keydown", function (event) {
    var meta = event.metaKey || event.ctrlKey;
    if (meta && event.key.toLowerCase() === "s") {
      event.preventDefault();
      save();
      return;
    }
    if (event.key === "Tab") {
      event.preventDefault();
      var start = code.selectionStart;
      var end = code.selectionEnd;
      code.value = code.value.slice(0, start) + "  " + code.value.slice(end);
      code.selectionStart = code.selectionEnd = start + 2;
      setDirty(code.value !== saved);
    }
  });

  document.addEventListener("click", function (event) {
    var target = event.target;
    var action = target && target.getAttribute ? target.getAttribute("data-action") : "";
    if (action === "ide-save") { save(); }
    else if (action === "ide-check") { runChecks(); }
    else if (action === "ide-agent") { runAgent(); }
    else if (action === "ide-commit") { commit(); }
    else if (action === "ide-reload") { loadTree(); loadGit(); refreshPreview(); }
  });

  if (hint.textContent.trim()) { hint.hidden = false; }
  loadTree();
  loadGit();
  if (!frame.getAttribute("src")) { frame.hidden = true; }
})();
</script>
</body>
</html>
"""
