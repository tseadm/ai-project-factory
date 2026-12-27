"""Живое окружение разработки и git-цикл (L95).

До этого всё было «по кнопке» и «после забега»: чат-правка (L82) писала файлы,
визуальный редактор (L92) и конструктор данных (L93) применяли операции — но
увидеть результат можно было только перезагрузкой превью, а истории версий, из
которой можно вернуться, у продукта не было вовсе. Lovable и v0 держат человека
в другом режиме: **сохранение файла → страница сама перерисовалась**, и **любой
шаг откатывается кнопкой**.

Здесь три вещи, которых не хватало:

  * **dev-сервер продукта** (`LiveDev`) — настоящий HTTP-сервер на
    `127.0.0.1:<свободный порт>`: отдаёт статику продукта без кэша и
    подмешивает клиент живой перезагрузки в HTML **на лету** — файлы продукта
    не переписываются, вставка происходит в ответе;
  * **живая перезагрузка** — SSE-канал `/__factory/live`: наблюдатель сверяет
    снимок файлов (размер + `mtime`) и говорит браузеру `reload`; если
    изменились только `.css` — `css`, и клиент меняет `<link>` без
    перезагрузки страницы. Это **CSS hot-swap, а не полноценный HMR** с
    сохранением состояния приложения: обещать большее было бы враньём;
  * **git-цикл** — коммит как точка таймлайна (`checkpoint`), список точек
    (`timeline`) и возврат к любой из них (`restore`). История не
    переписывается: восстановление — новый коммит, поэтому откат отката тоже
    возможен.

Ничего не публикуется и не удаляется само: сервер слушает только loopback,
`restore` вызывается явно (кнопка или команда), `stop` доступен в любой момент.
"""

from __future__ import annotations

import contextlib
import json
import logging
import mimetypes
import os
import queue
import threading
import urllib.parse
from dataclasses import dataclass
from datetime import UTC, datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

from factory.services.git_service import GitService

logger = logging.getLogger("factory.live_dev")

LIVE_PREFIX = "/__factory"
LIVE_EVENT_PATH = "/__factory/live"
LIVE_JS_PATH = "/__factory/live.js"
LIVE_STATUS_PATH = "/__factory/status"

POLL_SECONDS = 0.5
HEARTBEAT_SECONDS = 15.0
MAX_FILES = 400
DEFAULT_CHECKPOINT = "checkpoint: правка из живого окружения"

# Мусор и артефакты фабрики: продукта они не описывают, а наблюдатель за ними
# гонялся бы каждые полсекунды (node_modules — это десятки тысяч файлов).
SKIP_DIRS = frozenset({
    ".git",
    "node_modules",
    "__pycache__",
    ".venv",
    "venv",
    "dist",
    "build",
    ".next",
    ".cache",
    "browser-verify",
})
WATCH_SUFFIXES = frozenset({
    ".html", ".htm", ".css", ".js", ".mjs", ".json", ".svg", ".txt", ".md",
})


class LiveDevError(Exception):
    pass


# --------------------------------------------------------------------- снимок


def snapshot_files(root: str | Path, limit: int = MAX_FILES) -> dict[str, tuple[int, int]]:
    """Отпечаток файлов продукта: `{путь: (размер, mtime_ns)}`.

    Хэши не считаем: снимок сверяется каждые полсекунды, а `mtime_ns` меняется
    и тогда, когда длина файла осталась прежней. Каталоги-мусор обрезаются на
    входе (`os.walk` не заходит в `node_modules`), скрытые — тоже.
    """
    base = Path(root)
    out: dict[str, tuple[int, int]] = {}
    if not base.is_dir():
        return out
    for dirpath, dirnames, filenames in os.walk(base):
        dirnames[:] = sorted(
            d for d in dirnames if d not in SKIP_DIRS and not d.startswith(".")
        )
        for name in sorted(filenames):
            if len(out) >= limit:
                return out
            path = Path(dirpath) / name
            if path.suffix.lower() not in WATCH_SUFFIXES:
                continue
            try:
                st = path.stat()
            except OSError:
                continue
            out[path.relative_to(base).as_posix()] = (st.st_size, st.st_mtime_ns)
    return out


# --------------------------------------------------------------------- события


@dataclass(frozen=True)
class LiveEvent:
    """Событие живой перезагрузки: что случилось и какие файлы изменились."""

    kind: str
    href: str = ""
    revision: int = 0
    files: tuple[str, ...] = ()

    def payload(self) -> dict[str, Any]:
        return {
            "kind": self.kind,
            "href": self.href,
            "revision": self.revision,
            "files": list(self.files),
        }

    def as_sse(self) -> str:
        data = json.dumps(self.payload(), ensure_ascii=False)
        return f"event: {self.kind}\ndata: {data}\n\n"


# --------------------------------------------------------------------- клиент

_CLIENT_JS = r"""
(function () {
  if (window.__factoryLive) { return; }
  window.__factoryLive = true;
  var badge = document.createElement('div');
  badge.style.cssText = 'position:fixed;right:8px;bottom:8px;z-index:2147483647;' +
    'font:11px/1.4 system-ui,sans-serif;background:#111;color:#7ef;padding:2px 6px;' +
    'border-radius:6px;opacity:.85';
  badge.textContent = 'live';
  function attach() { if (document.body) { document.body.appendChild(badge); } }
  if (document.readyState === 'loading') {
    document.addEventListener('DOMContentLoaded', attach);
  } else { attach(); }
  function swapCss(href) {
    var links = document.querySelectorAll('link[rel~="stylesheet"]');
    var done = false;
    for (var i = 0; i < links.length; i++) {
      var link = links[i];
      var url;
      try { url = new URL(link.getAttribute('href') || '', location.href); }
      catch (err) { continue; }
      if (url.pathname === href) {
        link.setAttribute('href', url.pathname + '?v=' + Date.now());
        done = true;
      }
    }
    if (done) { badge.textContent = 'css hot-swap'; } else { location.reload(); }
  }
  function parse(ev) {
    try { return JSON.parse(ev.data); } catch (err) { return {}; }
  }
  var es = new EventSource('/__factory/live');
  es.addEventListener('hello', function (ev) {
    badge.textContent = 'live r' + (parse(ev).revision || 0);
  });
  es.addEventListener('reload', function () { location.reload(); });
  es.addEventListener('css', function (ev) { swapCss(parse(ev).href || ''); });
})();
"""


def inject_live_client(html_text: str) -> str:
    """Вставить клиент живой перезагрузки в HTML (файл продукта не трогаем).

    Вставка живёт только в ответе dev-сервера: в рабочей копии продукта нет ни
    скрипта, ни ссылки на `/__factory/*`, поэтому деплой уезжает чистым.
    """
    tag = f'<script src="{LIVE_JS_PATH}" defer></script>'
    if tag in html_text:
        return html_text
    index = html_text.lower().rfind("</body>")
    if index == -1:
        return html_text + tag
    return html_text[:index] + tag + html_text[index:]


def resolve_product_file(root: Path, url_path: str) -> Path | None:
    """Файл продукта по URL-пути. Fail-closed: только внутри каталога проекта."""
    clean = urllib.parse.unquote(url_path)
    clean = clean.split("?", 1)[0].lstrip("/")
    if not clean or clean.endswith("/"):
        clean += "index.html"
    parts = [p for p in Path(clean).parts if p not in ("", ".")]
    if not parts:
        return None
    if any(p == ".." or p.startswith(".") for p in parts):
        return None
    if any(p in SKIP_DIRS for p in parts):
        return None
    target = (root / Path(*parts)).resolve()
    if target != root and root not in target.parents:
        return None
    if not target.is_file():
        return None
    return target


# --------------------------------------------------------------------- сервер


def _handler_for(dev: LiveDev) -> type[BaseHTTPRequestHandler]:
    """Обработчик запросов, привязанный к конкретному живому серверу."""

    class Handler(BaseHTTPRequestHandler):
        server_version = "FactoryLive/1.0"

        def log_message(self, fmt: str, *args: Any) -> None:  # noqa: A003
            return  # тихий dev-сервер: браузер тянет favicon, и это не событие

        def do_GET(self) -> None:  # noqa: N802 — имя задаёт BaseHTTPRequestHandler
            path = urllib.parse.urlparse(self.path).path
            if path == LIVE_EVENT_PATH:
                with contextlib.suppress(BrokenPipeError, ConnectionResetError, OSError):
                    self._sse()
                return
            if path == LIVE_JS_PATH:
                self._send(_CLIENT_JS.encode("utf-8"), "text/javascript; charset=utf-8")
                return
            if path == LIVE_STATUS_PATH:
                body = json.dumps(dev.status(), ensure_ascii=False, indent=2)
                self._send(body.encode("utf-8"), "application/json; charset=utf-8")
                return
            target = resolve_product_file(dev.root, path)
            if target is None:
                text = f"нет файла: {urllib.parse.unquote(path)}"
                self._send(text.encode("utf-8"), "text/plain; charset=utf-8", code=404)
                return
            ctype = mimetypes.guess_type(target.name)[0] or "application/octet-stream"
            try:
                if ctype in ("text/html", "application/xhtml+xml"):
                    ctype = "text/html; charset=utf-8"
                    body = inject_live_client(
                        target.read_text(encoding="utf-8", errors="replace")
                    ).encode("utf-8")
                else:
                    body = target.read_bytes()
            except OSError as exc:
                self._send(
                    f"файл не прочитан: {exc}".encode(),
                    "text/plain; charset=utf-8", code=500,
                )
                return
            self._send(body, ctype)

        # -------------------------------------------------------------- ответы

        def _send(self, body: bytes, ctype: str, code: int = 200) -> None:
            self.send_response(code)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(body)))
            # dev-сервер не кэширует: иначе браузер покажет прошлую вёрстку
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            with contextlib.suppress(BrokenPipeError, ConnectionResetError):
                self.wfile.write(body)

        def _write_sse(self, text: str) -> None:
            self.wfile.write(text.encode("utf-8"))
            self.wfile.flush()

        def _sse(self) -> None:
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream; charset=utf-8")
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Accel-Buffering", "no")
            self.end_headers()
            queue_in = dev.subscribe()
            try:
                hello = json.dumps({"revision": dev.revision}, ensure_ascii=False)
                self._write_sse(f"event: hello\ndata: {hello}\n\n")
                while not dev.stopping():
                    try:
                        event = queue_in.get(timeout=HEARTBEAT_SECONDS)
                    except queue.Empty:
                        self._write_sse(": ping\n\n")
                        continue
                    if event.kind == "close":
                        return
                    self._write_sse(event.as_sse())
            finally:
                dev.unsubscribe(queue_in)

    return Handler


class LiveDev:
    """Живое окружение одного продукта: сервер + наблюдатель + git-цикл."""

    def __init__(
        self,
        workdir: str | Path,
        project_id: str = "",
        host: str = "127.0.0.1",
        port: int = 0,
        poll_seconds: float = POLL_SECONDS,
        git_enabled: bool = True,
    ):
        self.root = Path(workdir).expanduser().resolve()
        self.project_id = project_id
        self.host = host
        self.requested_port = int(port or 0)
        self.poll_seconds = max(0.05, float(poll_seconds))
        self.git_enabled = bool(git_enabled)
        self.port = 0
        self._lock = threading.RLock()
        self._clients: list[queue.Queue[LiveEvent]] = []
        self._files: dict[str, tuple[int, int]] = snapshot_files(self.root)
        self._revision = 0
        self._changed: list[str] = []
        self._last_event = ""
        self._server: ThreadingHTTPServer | None = None
        self._thread: threading.Thread | None = None
        self._watcher: threading.Thread | None = None
        self._stop = threading.Event()
        self._started_at = ""

    # ------------------------------------------------------------- свойства

    @property
    def running(self) -> bool:
        return self._server is not None

    @property
    def url(self) -> str:
        return f"http://{self.host}:{self.port}/" if self.port else ""

    @property
    def revision(self) -> int:
        with self._lock:
            return self._revision

    def stopping(self) -> bool:
        return self._stop.is_set()

    # ------------------------------------------------------------- запуск

    def start(self) -> dict[str, Any]:
        """Поднять сервер и наблюдатель (идемпотентно: второй вызов — статус)."""
        if self._server is not None:
            return self.status()
        if not self.root.is_dir():
            raise LiveDevError(f"нет каталога продукта: {self.root}")
        server = ThreadingHTTPServer((self.host, self.requested_port), _handler_for(self))
        server.daemon_threads = True
        self._server = server
        self.port = int(server.server_address[1])
        self._stop.clear()
        self._thread = threading.Thread(
            target=server.serve_forever, name="factory-live-http", daemon=True
        )
        self._thread.start()
        self._watcher = threading.Thread(
            target=self._watch, name="factory-live-watch", daemon=True
        )
        self._watcher.start()
        self._started_at = datetime.now(UTC).isoformat()
        logger.info("Живой сервер %s: %s", self.project_id or self.root.name, self.url)
        return self.status()

    def stop(self) -> dict[str, Any]:
        """Остановить сервер и наблюдатель; подписчики SSE закрываются."""
        self._stop.set()
        server, self._server = self._server, None
        if server is not None:
            with contextlib.suppress(Exception):
                server.shutdown()
            with contextlib.suppress(Exception):
                server.server_close()
        self.port = 0
        with self._lock:
            clients = list(self._clients)
            self._clients.clear()
        for client in clients:
            with contextlib.suppress(Exception):
                client.put_nowait(LiveEvent("close"))
        return self.status()

    # ------------------------------------------------------------- подписка

    def subscribe(self) -> queue.Queue[LiveEvent]:
        q: queue.Queue[LiveEvent] = queue.Queue()
        with self._lock:
            self._clients.append(q)
        return q

    def unsubscribe(self, q: queue.Queue[LiveEvent]) -> None:
        with self._lock:
            if q in self._clients:
                self._clients.remove(q)

    def broadcast(self, event: LiveEvent) -> int:
        """Разослать событие всем подключённым страницам (возвращает число)."""
        self._last_event = event.kind
        with self._lock:
            clients = list(self._clients)
        for client in clients:
            with contextlib.suppress(Exception):
                client.put_nowait(event)
        return len(clients)

    # ------------------------------------------------------------- наблюдатель

    def _watch(self) -> None:
        while not self._stop.wait(self.poll_seconds):
            try:
                self.rescan()
            except Exception as exc:  # noqa: BLE001 — наблюдатель не должен умирать
                logger.debug("наблюдатель %s: %s", self.project_id, exc)

    def rescan(self) -> LiveEvent | None:
        """Сверить файлы со снимком и разослать событие, если что-то изменилось."""
        files = snapshot_files(self.root)
        changed = sorted(
            p for p in set(files) | set(self._files) if files.get(p) != self._files.get(p)
        )
        self._files = files
        if not changed:
            return None
        with self._lock:
            self._revision += 1
            self._changed = changed[:20]
            revision = self._revision
        css_only = [p for p in changed if p.lower().endswith(".css")]
        if css_only and len(css_only) == len(changed):
            event = LiveEvent(
                "css", href="/" + css_only[0], revision=revision,
                files=tuple(self._changed),
            )
        else:
            event = LiveEvent("reload", revision=revision, files=tuple(self._changed))
        self.broadcast(event)
        return event

    # ------------------------------------------------------------- статус

    def status(self) -> dict[str, Any]:
        with self._lock:
            revision = self._revision
            changed = list(self._changed)
            clients = len(self._clients)
        return {
            "project_id": self.project_id,
            "running": self.running,
            "url": self.url,
            "revision": revision,
            "changed": changed,
            "last_event": self._last_event,
            "clients": clients,
            "files": len(self._files),
            "started_at": self._started_at,
            "root": str(self.root),
            "poll_seconds": self.poll_seconds,
            "endpoints": [LIVE_EVENT_PATH, LIVE_JS_PATH, LIVE_STATUS_PATH],
        }


# --------------------------------------------------------------------- реестр

_SERVERS: dict[str, LiveDev] = {}
_REGISTRY_LOCK = threading.RLock()


def _key(project_id: str) -> str:
    return (project_id or "").strip()[:120]


def start_server(
    workdir_root: str | Path, project_id: str, **options: Any
) -> dict[str, Any]:
    """Поднять живой сервер продукта: один сервер на проект (идемпотентно)."""
    key = _key(project_id)
    if not key:
        raise LiveDevError("не указан проект")
    with _REGISTRY_LOCK:
        dev = _SERVERS.get(key)
        if dev is not None and dev.running:
            return dev.status()
        root = Path(workdir_root) / key
        dev = LiveDev(root, project_id=key, **options)
        status = dev.start()
        _SERVERS[key] = dev
        return status


def stop_server(project_id: str) -> dict[str, Any]:
    """Остановить живой сервер проекта (если он был)."""
    key = _key(project_id)
    with _REGISTRY_LOCK:
        dev = _SERVERS.pop(key, None)
    if dev is None:
        return {"project_id": key, "running": False, "url": "", "stopped": False}
    status = dev.stop()
    status["stopped"] = True
    return status


def server_status(project_id: str) -> dict[str, Any]:
    """Статус живого сервера проекта, даже если его не запускали."""
    key = _key(project_id)
    with _REGISTRY_LOCK:
        dev = _SERVERS.get(key)
    if dev is None:
        return {
            "project_id": key, "running": False, "url": "", "revision": 0,
            "changed": [], "clients": 0, "files": 0, "last_event": "",
        }
    return dev.status()


def running_servers() -> list[str]:
    """Проекты, у которых сейчас поднят живой сервер."""
    with _REGISTRY_LOCK:
        return sorted(key for key, dev in _SERVERS.items() if dev.running)


def stop_all() -> int:
    """Погасить все живые серверы (вызывается при остановке процесса/в тестах)."""
    with _REGISTRY_LOCK:
        keys = list(_SERVERS)
    for key in keys:
        stop_server(key)
    return len(keys)


# --------------------------------------------------------------------- git-цикл


@dataclass(frozen=True)
class TimelineEntry:
    """Точка на таймлайне продукта: коммит, из которого можно вернуться."""

    sha: str
    short: str
    message: str
    when: str
    revision: int = 0

    def as_dict(self) -> dict[str, Any]:
        return {
            "sha": self.sha,
            "short": self.short,
            "message": self.message,
            "when": self.when,
            "revision": self.revision,
        }

    def as_line(self) -> str:
        when = self.when.replace("T", " ")[:16]
        return f"#{self.revision} {self.short} {when} {self.message[:70]}"


def timeline(workdir: str | Path, limit: int = 20) -> list[TimelineEntry]:
    """История коммитов продукта — новый сверху. Пусто, если репозитория нет."""
    root = Path(workdir)
    if not root.is_dir():
        return []
    commits = GitService(root).history(limit)
    total = len(commits)
    return [
        TimelineEntry(
            sha=str(item.get("sha") or ""),
            short=str(item.get("short") or ""),
            message=str(item.get("message") or ""),
            when=str(item.get("when") or ""),
            revision=total - index,
        )
        for index, item in enumerate(commits)
    ]


def checkpoint(
    workdir: str | Path,
    message: str = "",
    paths: list[str] | None = None,
) -> dict[str, Any]:
    """Закоммитить текущее состояние продукта — точка на таймлайне.

    Без изменений коммит не создаётся (честно `created=false`), иначе таймлайн
    забивался бы пустыми точками.
    """
    root = Path(workdir)
    if not root.is_dir():
        return {"ok": False, "created": False, "detail": f"нет каталога продукта: {root}"}
    git = GitService(root)
    if not git.is_repo():
        git.init()
    changed = git.changed_paths()
    if not changed and not paths:
        return {
            "ok": True, "created": False, "detail": "изменений нет — коммит не нужен",
            "changed": [], "head": git.head_sha(),
        }
    text = (message or DEFAULT_CHECKPOINT).strip()[:200]
    sha = git.commit_all(text, paths=paths)
    logger.info("Точка таймлайна %s: %s (%s)", root.name, text[:60], sha[:8])
    return {
        "ok": True, "created": True, "sha": sha, "short": sha[:8], "message": text,
        "changed": changed[:20], "head": sha,
    }


def restore(workdir: str | Path, sha: str) -> dict[str, Any]:
    """Вернуть файлы продукта к точке таймлайна (история не переписывается).

    Файлы, появившиеся после той точки, удаляются — иначе «вернулись к версии»
    означало бы «вернули часть файлов». Восстановление само становится новым
    коммитом, поэтому откат отката тоже возможен.
    """
    root = Path(workdir)
    git = GitService(root)
    target = (sha or "").strip()
    if not root.is_dir() or not git.is_repo():
        return {"ok": False, "detail": "продукт не под git — откатывать нечего"}
    if not target or not _is_commit(git, target):
        return {"ok": False, "detail": f"такого коммита нет: {target[:12]}"}

    restored = git.checkout_tree(target)
    extra = sorted(set(git.ls_files()) - set(git.tree_files(target)))
    removed = git.remove_files(extra)[:20] if extra else []
    message = f"restore: вернулись к {target[:8]}"
    new_sha = git.commit_all(message)
    logger.info("Откат %s к %s -> %s", root.name, target[:8], new_sha[:8])
    return {
        "ok": True, "restored": target, "head": new_sha, "message": message,
        "removed": removed, "detail": restored[:200],
    }


def _is_commit(git: GitService, sha: str) -> bool:
    """Есть ли такой коммит в репозитории продукта."""
    if not sha or len(sha) < 4 or any(c not in "0123456789abcdefABCDEF" for c in sha):
        return False
    return git.object_kind(sha) == "commit"


# --------------------------------------------------------------------- страница

_PAGE = """<!DOCTYPE html>
<html lang="ru">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Живая разработка — __PROJECT__</title>
<style>
:root { color-scheme: dark; }
body { margin:0; font:14px/1.5 system-ui,-apple-system,sans-serif;
  background:#0b0d10; color:#e6e9ef; }
header { display:flex; gap:10px; align-items:center; padding:10px 16px;
  border-bottom:1px solid #1e2530; flex-wrap:wrap; }
h1 { font-size:15px; margin:0; font-weight:600; }
.mut { color:#8b97a8; font-size:12px; }
button { background:#1b2430; color:#e6e9ef; border:1px solid #2b3644; border-radius:8px;
  padding:6px 12px; cursor:pointer; font:inherit; }
button.primary { background:#2f6feb; border-color:#2f6feb; }
button:disabled { opacity:.55; cursor:default; }
main { display:grid; grid-template-columns:1fr 380px; height:calc(100vh - 52px); }
.frame-wrap { border-right:1px solid #1e2530; background:#fff; }
iframe { width:100%; height:100%; border:0; }
aside { padding:12px; overflow:auto; display:flex; flex-direction:column; gap:10px; }
.card { border:1px solid #1e2530; border-radius:10px; padding:10px; }
.row { display:flex; gap:8px; align-items:center; justify-content:space-between; padding:4px 0;
  border-bottom:1px solid #161c25; }
.row:last-child { border-bottom:0; }
input, textarea { width:100%; box-sizing:border-box; background:#121821; color:#e6e9ef;
  border:1px solid #2b3644; border-radius:8px; padding:6px 8px; font:inherit; }
pre { white-space:pre-wrap; word-break:break-word; margin:6px 0 0; font-size:12px; }
</style>
</head>
<body>
<header>
  <h1>Живая разработка · __PROJECT__</h1>
  <button class="primary" id="btn-start">▶ Запустить dev-сервер</button>
  <button id="btn-reload">↻ Перезагрузить</button>
  <button id="btn-stop">■ Остановить</button>
  <span class="mut" id="status">…</span>
</header>
<main>
  <div class="frame-wrap"><iframe id="frame" title="live product"></iframe></div>
  <aside>
    <div class="card">
      <div class="mut">Правка словом (L82): файлы меняются — страница перезагружается сама</div>
      <textarea id="msg" rows="3" placeholder="сделай заголовок синим"></textarea>
      <div class="row">
        <button class="primary" id="btn-edit">Применить правку</button>
        <span class="mut" id="edit-note"></span>
      </div>
    </div>
    <div class="card">
      <div class="mut">Git-цикл: точка сохранения и возврат к любой версии</div>
      <input id="cp-msg" placeholder="что изменилось (необязательно)">
      <div class="row">
        <button class="primary" id="btn-checkpoint">Сохранить точку</button>
        <span class="mut" id="cp-note"></span>
      </div>
      <div id="timeline" style="margin-top:8px"></div>
    </div>
    <div class="card"><div class="mut">dev-сервер</div><pre id="raw">—</pre></div>
  </aside>
</main>
<script>
const P = "__PROJECT__";
const $ = (id) => document.getElementById(id);
let frameUrl = "";
function esc(s) {
  const box = document.createElement("div");
  box.textContent = s == null ? "" : String(s);
  return box.innerHTML;
}
async function api(path, body) {
  const opts = body === undefined ? {} : {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(body),
  };
  const res = await fetch(path, opts);
  if (!res.ok) { throw new Error("HTTP " + res.status); }
  return await res.json();
}
function paint(st) {
  $("status").textContent = (st.running ? "работает" : "остановлен") +
    " · ревизия " + (st.revision || 0) + " · файлов " + (st.files || 0) +
    (st.url ? " · " + st.url : "");
  $("raw").textContent = JSON.stringify(st, null, 2);
  if (st.running && st.url && st.url !== frameUrl) { frameUrl = st.url; $("frame").src = st.url; }
  if (!st.running) { frameUrl = ""; }
}
function renderTimeline(items) {
  const box = $("timeline");
  box.innerHTML = "";
  if (!items.length) {
    box.innerHTML = '<div class="mut">Точек пока нет: продукт ещё не коммитился.</div>';
    return;
  }
  items.forEach((it) => {
    const row = document.createElement("div");
    row.className = "row";
    const left = document.createElement("div");
    left.innerHTML = "<b>#" + esc(it.revision) + "</b> " + esc(it.short) +
      ' <span class="mut">' + esc(it.message.slice(0, 60)) + "</span>";
    const btn = document.createElement("button");
    btn.textContent = "↩";
    btn.title = "Вернуть продукт к этому коммиту";
    btn.onclick = () => restorePoint(it.sha);
    row.appendChild(left);
    row.appendChild(btn);
    box.appendChild(row);
  });
}
async function refresh() {
  try {
    paint(await api("/api/live/" + encodeURIComponent(P) + "/status"));
    const tl = await api("/api/live/" + encodeURIComponent(P) + "/timeline");
    renderTimeline(tl.items || []);
  } catch (e) {
    $("status").textContent = "нет связи с фабрикой: " + e.message;
  }
}
async function startServer() {
  $("btn-start").disabled = true;
  try {
    paint(await api("/api/live/" + encodeURIComponent(P) + "/start", {}));
  } catch (e) {
    $("status").textContent = "не запустился: " + e.message;
  } finally { $("btn-start").disabled = false; }
}
async function stopServer() {
  try { paint(await api("/api/live/" + encodeURIComponent(P) + "/stop", {})); }
  catch (e) { $("status").textContent = "ошибка: " + e.message; }
}
function reloadFrame() {
  if (!frameUrl) { toast("Сначала запустите dev-сервер"); return; }
  $("frame").src = frameUrl + "?t=" + Date.now();
}
function toast(text) { $("status").textContent = text; }
async function applyEdit() {
  const message = ($("msg").value || "").trim();
  if (!message) { $("edit-note").textContent = "опишите правку"; return; }
  $("btn-edit").disabled = true;
  $("edit-note").textContent = "применяю…";
  try {
    const res = await api("/api/chat", { project_id: P, message: message, deploy: false });
    $("edit-note").textContent = (res.ok ? "готово: " : "с замечаниями: ") +
      ((res.changed || []).join(", ") || "файлы не менялись");
  } catch (e) {
    $("edit-note").textContent = "ошибка: " + e.message;
  } finally { $("btn-edit").disabled = false; }
}
async function savePoint() {
  $("btn-checkpoint").disabled = true;
  try {
    const res = await api("/api/live/" + encodeURIComponent(P) + "/checkpoint",
      { message: ($("cp-msg").value || "").trim() });
    $("cp-note").textContent = res.created
      ? ("точка " + (res.short || ""))
      : (res.detail || "нечего сохранять");
    await refresh();
  } catch (e) {
    $("cp-note").textContent = "ошибка: " + e.message;
  } finally { $("btn-checkpoint").disabled = false; }
}
async function restorePoint(sha) {
  try {
    const res = await api("/api/live/" + encodeURIComponent(P) + "/restore", { sha: sha });
    $("cp-note").textContent = res.ok
      ? ("вернулись к " + sha.slice(0, 8))
      : (res.detail || "не вышло");
    await refresh();
    reloadFrame();
  } catch (e) {
    $("cp-note").textContent = "ошибка: " + e.message;
  }
}
$("btn-start").onclick = startServer;
$("btn-stop").onclick = stopServer;
$("btn-reload").onclick = reloadFrame;
$("btn-edit").onclick = applyEdit;
$("btn-checkpoint").onclick = savePoint;
refresh();
setInterval(refresh, 2500);
</script>
</body>
</html>
"""


def page(project_id: str) -> str:
    """Страница `/live/<project_id>`: dev-сервер, превью и git-цикл рядом.

    Ничего не запускает сама: сервер поднимается кнопкой (`/api/live/.../start`)
    — страница только показывает состояние и даёт нажать.
    """
    import re

    safe_project = re.sub(r"[^\w.:-]", "", project_id)[:80]
    return _PAGE.replace("__PROJECT__", safe_project)
