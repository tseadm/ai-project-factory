"""Живое окружение разработки и git-цикл (L95).

Три слоя, которые проверяются без браузера:

  * **dev-сервер** — настоящий HTTP на loopback: статика продукта отдаётся без
    кэша, клиент живой перезагрузки подмешивается в HTML **в ответе** (файл
    продукта остаётся чистым), `/__factory/*` — свои эндпоинты, выход из
    каталога и скрытые файлы не отдаются;
  * **живая перезагрузка** — наблюдатель сверяет снимок файлов: правка только
    CSS даёт событие `css` (подмена на месте), любая другая — `reload`, без
    правок событий нет; SSE отдаёт `hello` и `close`;
  * **git-цикл** — `checkpoint` (точка), `timeline` (список точек), `restore`
    (возврат без переписывания истории: лишние файлы удаляются, откат сам
    становится коммитом).

Сеть — только loopback; git-репозитории создаются в `tmp_path`.
"""

from __future__ import annotations

import json
import queue
import socket
import threading
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any

import pytest

from factory.services import live_dev as ld

PAGE = "<!DOCTYPE html><html><body><h1>Привет</h1><script src='app.js'></script></body></html>"


# ------------------------------------------------------------------- хелперы


def _product(root: Path) -> Path:
    root.mkdir(parents=True, exist_ok=True)
    (root / "index.html").write_text(PAGE, encoding="utf-8")
    (root / "style.css").write_text("body { color: #222; }\n", encoding="utf-8")
    (root / "app.js").write_text("console.log('v1');\n", encoding="utf-8")
    return root


def _get(url: str) -> tuple[int, dict[str, str], str]:
    try:
        with urllib.request.urlopen(url, timeout=10) as resp:  # noqa: S310 — loopback
            return (
                int(resp.status),
                dict(resp.headers.items()),
                resp.read().decode("utf-8", "replace"),
            )
    except urllib.error.HTTPError as exc:
        return int(exc.code), dict(exc.headers.items()), exc.read().decode("utf-8", "replace")


def _wait_event(q: queue.Queue[ld.LiveEvent], timeout: float = 5.0) -> ld.LiveEvent | None:
    try:
        return q.get(timeout=timeout)
    except queue.Empty:
        return None


# --------------------------------------------------------------------- снимок


def test_snapshot_skips_junk_and_counts_asset_files(tmp_path: Path) -> None:
    root = _product(tmp_path)
    (root / "node_modules" / "pkg").mkdir(parents=True)
    (root / "node_modules" / "pkg" / "index.js").write_text("// мусор", encoding="utf-8")
    (root / ".hidden").write_text("секрет", encoding="utf-8")
    (root / "logo.png").write_bytes(b"\x89PNG\r\n")
    snap = ld.snapshot_files(root)
    assert sorted(snap) == ["app.js", "index.html", "style.css"]
    assert all(isinstance(size, int) and size > 0 for size, _ in snap.values())


def test_snapshot_of_missing_dir_is_empty(tmp_path: Path) -> None:
    assert ld.snapshot_files(tmp_path / "nope") == {}


def test_snapshot_respects_the_file_limit(tmp_path: Path) -> None:
    root = tmp_path
    for i in range(5):
        (root / f"f{i}.txt").write_text("x", encoding="utf-8")
    assert len(ld.snapshot_files(root, limit=2)) == 2


# ------------------------------------------------------------- клиент и файлы


def test_injection_lands_before_closing_body() -> None:
    html = ld.inject_live_client(PAGE)
    assert ld.LIVE_JS_PATH in html
    assert html.index(ld.LIVE_JS_PATH) < html.index("</body>")
    # Повторная вставка не дублирует тег.
    assert ld.inject_live_client(html) == html


def test_injection_appends_when_there_is_no_body() -> None:
    html = ld.inject_live_client("<h1>фрагмент</h1>")
    assert html.endswith("</script>")


def test_resolve_product_file_blocks_escapes(tmp_path: Path) -> None:
    root = _product(tmp_path / "proj")
    (tmp_path / "secret.txt").write_text("чужое", encoding="utf-8")
    (root / ".env").write_text("KEY=1", encoding="utf-8")
    (root / "node_modules").mkdir()
    (root / "node_modules" / "lib.js").write_text("x", encoding="utf-8")
    assert ld.resolve_product_file(root, "/") == root / "index.html"
    assert ld.resolve_product_file(root, "/app.js") == root / "app.js"
    assert ld.resolve_product_file(root, "/../secret.txt") is None
    assert ld.resolve_product_file(root, "/.env") is None
    assert ld.resolve_product_file(root, "/node_modules/lib.js") is None
    assert ld.resolve_product_file(root, "/nope.html") is None
    assert ld.resolve_product_file(root, "/%2e%2e/secret.txt") is None


# --------------------------------------------------------------------- сервер


@pytest.fixture
def server(tmp_path: Path):
    root = _product(tmp_path / "proj")
    dev = ld.LiveDev(root, project_id="proj", poll_seconds=0.05)
    status = dev.start()
    try:
        yield dev, status
    finally:
        dev.stop()


def test_server_serves_the_page_with_the_client_in_the_response(server: Any) -> None:
    dev, status = server
    assert status["running"] is True
    assert str(status["url"]).startswith("http://127.0.0.1:")
    code, headers, html = _get(str(status["url"]))
    assert code == 200
    assert ld.LIVE_JS_PATH in html
    assert headers.get("Cache-Control") == "no-store"
    # Рабочая копия продукта осталась чистой: вставка живёт только в ответе.
    assert ld.LIVE_JS_PATH not in (dev.root / "index.html").read_text("utf-8")


def test_server_serves_status_and_client_script(server: Any) -> None:
    _, status = server
    base = str(status["url"])
    code, _, body = _get(base + ld.LIVE_STATUS_PATH.lstrip("/"))
    payload = json.loads(body)
    assert code == 200
    assert payload["project_id"] == "proj"
    assert payload["running"] is True
    assert payload["endpoints"] == [
        ld.LIVE_EVENT_PATH, ld.LIVE_JS_PATH, ld.LIVE_STATUS_PATH,
    ]
    js_code, js_headers, js = _get(base + ld.LIVE_JS_PATH.lstrip("/"))
    assert js_code == 200
    assert "EventSource" in js
    assert "javascript" in js_headers.get("Content-Type", "")
    assert payload["files"] == 3


def test_server_returns_404_for_missing_and_outside_files(server: Any, tmp_path: Path) -> None:
    _, status = server
    (tmp_path / "secret.txt").write_text("чужое", encoding="utf-8")
    base = str(status["url"])
    assert _get(base + "nope.html")[0] == 404
    assert _get(base + "../secret.txt")[0] == 404


def test_stop_closes_the_port_and_clears_the_url(tmp_path: Path) -> None:
    dev = ld.LiveDev(_product(tmp_path / "proj"), project_id="proj")
    started = dev.start()
    assert dev.port > 0
    stopped = dev.stop()
    assert stopped["running"] is False
    assert stopped["url"] == ""
    assert dev.port == 0
    # Второй start после stop поднимает сервер заново.
    again = dev.start()
    try:
        assert again["running"] is True
    finally:
        dev.stop()
    assert str(started["url"]).startswith("http://127.0.0.1:")


def test_wrong_port_is_an_error_not_a_silent_fallback(tmp_path: Path) -> None:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        busy = sock.getsockname()[1]
        with pytest.raises(OSError):
            ld.LiveDev(_product(tmp_path / "proj"), port=busy).start()


def test_start_on_missing_dir_raises(tmp_path: Path) -> None:
    with pytest.raises(ld.LiveDevError):
        ld.LiveDev(tmp_path / "nope").start()


# ------------------------------------------------------------ живая перезагрузка


def test_css_change_is_a_hot_swap_and_the_rest_is_a_reload(tmp_path: Path) -> None:
    root = _product(tmp_path / "proj")
    dev = ld.LiveDev(root, project_id="proj", poll_seconds=0.05)
    dev.start()
    q = dev.subscribe()
    try:
        css = root / "style.css"
        css.write_text(css.read_text("utf-8") + "h1 { color: #0a7; }\n", encoding="utf-8")
        first = _wait_event(q)
        assert first is not None
        assert first.kind == "css"
        assert first.href == "/style.css"
        assert first.revision == 1

        (root / "app.js").write_text("console.log('v2');\n", encoding="utf-8")
        second = _wait_event(q)
        assert second is not None
        assert second.kind == "reload"
        assert second.revision == 2
        assert "app.js" in second.files

        # Ничего не меняли — событий нет.
        assert _wait_event(q, timeout=0.5) is None
    finally:
        dev.unsubscribe(q)
        dev.stop()


def test_new_file_and_delete_are_events_too(tmp_path: Path) -> None:
    root = _product(tmp_path / "proj")
    dev = ld.LiveDev(root, project_id="proj", poll_seconds=60.0)
    try:
        (root / "page2.html").write_text("<h1>вторая</h1>", encoding="utf-8")
        added = dev.rescan()
        assert added is not None and added.kind == "reload"
        assert "page2.html" in added.files
        (root / "page2.html").unlink()
        removed = dev.rescan()
        assert removed is not None and "page2.html" in removed.files
        assert dev.rescan() is None
    finally:
        dev.stop()


def test_css_and_js_together_is_a_full_reload(tmp_path: Path) -> None:
    root = _product(tmp_path / "proj")
    dev = ld.LiveDev(root, project_id="proj", poll_seconds=60.0)
    try:
        (root / "style.css").write_text("body { color: red; }\n", encoding="utf-8")
        (root / "app.js").write_text("console.log('v3');\n", encoding="utf-8")
        event = dev.rescan()
        assert event is not None and event.kind == "reload"
        assert dev.revision == 1
    finally:
        dev.stop()


def test_status_reports_the_last_event_and_revision(tmp_path: Path) -> None:
    root = _product(tmp_path / "proj")
    dev = ld.LiveDev(root, project_id="proj", poll_seconds=60.0)
    try:
        (root / "style.css").write_text("body { color: #333; }\n", encoding="utf-8")
        dev.rescan()
        status = dev.status()
        assert status["revision"] == 1
        assert status["last_event"] == "css"
        assert status["changed"] == ["style.css"]
        assert status["root"].endswith("proj")
    finally:
        dev.stop()


def test_event_serialises_to_a_sse_frame() -> None:
    event = ld.LiveEvent("css", href="/style.css", revision=3, files=("style.css",))
    frame = event.as_sse()
    assert frame.startswith("event: css\n")
    assert frame.endswith("\n\n")
    payload = json.loads(frame.split("data: ", 1)[1])
    assert payload == {
        "kind": "css", "href": "/style.css", "revision": 3, "files": ["style.css"],
    }


def test_sse_stream_sends_hello_and_closes_on_stop(tmp_path: Path) -> None:
    """Настоящий SSE-поток: `hello` сразу, `close` при остановке сервера."""
    root = _product(tmp_path / "proj")
    dev = ld.LiveDev(root, project_id="proj", poll_seconds=0.05)
    status = dev.start()
    base = str(status["url"])
    frames: list[str] = []

    def _read() -> None:
        try:
            with urllib.request.urlopen(  # noqa: S310 — loopback
                base + ld.LIVE_EVENT_PATH.lstrip("/"), timeout=10,
            ) as resp:
                for _ in range(4):
                    line = resp.readline().decode("utf-8", "replace")
                    if not line:
                        return
                    frames.append(line.strip())
                    if line.startswith("event: close"):
                        return
        except Exception:  # noqa: BLE001 — поток закрывается вместе с сервером
            return

    reader = threading.Thread(target=_read, daemon=True)
    reader.start()
    deadline = time.monotonic() + 5.0
    while time.monotonic() < deadline and not any("hello" in f for f in frames):
        time.sleep(0.05)
    assert any("hello" in f for f in frames), "SSE не отдал hello"
    (root / "style.css").write_text("body { color: #444; }\n", encoding="utf-8")
    dev.stop()
    reader.join(timeout=5.0)
    assert any(f.startswith("event: hello") for f in frames)


# -------------------------------------------------------------------- реестр


def test_registry_keeps_one_server_per_project(tmp_path: Path) -> None:
    _product(tmp_path / "proj")
    try:
        first = ld.start_server(tmp_path, "proj")
        again = ld.start_server(tmp_path, "proj")
        assert first["url"] == again["url"]
        assert "proj" in ld.running_servers()
        assert ld.server_status("proj")["running"] is True
        stopped = ld.stop_server("proj")
        assert stopped["stopped"] is True
        assert ld.server_status("proj")["running"] is False
        assert ld.running_servers() == []
    finally:
        ld.stop_all()


def test_registry_requires_a_project_id(tmp_path: Path) -> None:
    with pytest.raises(ld.LiveDevError):
        ld.start_server(tmp_path, "")


def test_stop_unknown_project_is_quiet() -> None:
    result = ld.stop_server("такого-проекта-нет")
    assert result["stopped"] is False
    assert result["running"] is False


def test_stop_all_reports_how_many(tmp_path: Path) -> None:
    _product(tmp_path / "a")
    _product(tmp_path / "b")
    try:
        ld.start_server(tmp_path, "a")
        ld.start_server(tmp_path, "b")
        assert ld.stop_all() >= 2
        assert ld.running_servers() == []
    finally:
        ld.stop_all()


# ------------------------------------------------------------------ git-цикл


def test_timeline_is_empty_before_the_first_commit(tmp_path: Path) -> None:
    assert ld.timeline(_product(tmp_path / "proj")) == []


def test_checkpoint_commits_and_timeline_numbers_points(tmp_path: Path) -> None:
    root = _product(tmp_path / "proj")
    first = ld.checkpoint(root, message="старт")
    assert first["created"] is False  # каркас уже закоммичен init'ом
    (root / "app.js").write_text("console.log('v2');\n", encoding="utf-8")
    second = ld.checkpoint(root, message="версия 2")
    assert second["created"] is True
    assert second["changed"] == ["app.js"]
    items = ld.timeline(root)
    assert len(items) == 2
    assert items[0].message == "версия 2"
    assert items[1].message == "chore: initial scaffold"
    # Нумерация от старых к новым: последняя точка имеет больший номер.
    assert [item.revision for item in items] == [2, 1]
    assert items[0].short and items[0].sha.startswith(items[0].short)


def test_checkpoint_without_changes_creates_nothing(tmp_path: Path) -> None:
    root = _product(tmp_path / "proj")
    ld.checkpoint(root, message="старт")
    again = ld.checkpoint(root, message="нечего")
    assert again["created"] is False
    assert again["detail"] == "изменений нет — коммит не нужен"


def test_checkpoint_on_missing_dir_fails_honestly(tmp_path: Path) -> None:
    result = ld.checkpoint(tmp_path / "nope")
    assert result["ok"] is False
    assert "нет каталога продукта" in result["detail"]


def test_restore_returns_files_without_rewriting_history(tmp_path: Path) -> None:
    root = _product(tmp_path / "proj")
    ld.checkpoint(root, message="старт")
    (root / "app.js").write_text("console.log('v2');\n", encoding="utf-8")
    one = ld.checkpoint(root, message="версия 1")
    (root / "extra.txt").write_text("лишний файл\n", encoding="utf-8")
    (root / "app.js").write_text("console.log('v3');\n", encoding="utf-8")
    ld.checkpoint(root, message="версия 2")
    before = len(ld.timeline(root))

    back = ld.restore(root, str(one["sha"]))
    assert back["ok"] is True
    assert back["restored"] == str(one["sha"])
    assert (root / "app.js").read_text("utf-8").strip() == "console.log('v2');"
    assert not (root / "extra.txt").exists(), "файл, появившийся после точки, уходит"
    assert "extra.txt" in back["removed"]
    # Возврат — новый коммит: история длиннее, старые точки на месте.
    assert len(ld.timeline(root)) == before + 1
    assert back["message"].startswith("restore: вернулись к ")


def test_restore_rejects_unknown_or_broken_refs(tmp_path: Path) -> None:
    root = _product(tmp_path / "proj")
    ld.checkpoint(root, message="старт")
    assert ld.restore(root, "deadbeef")["ok"] is False
    assert ld.restore(root, "не-sha")["ok"] is False
    assert ld.restore(root, "")["ok"] is False
    assert "такого коммита нет" in ld.restore(root, "0" * 12)["detail"]


def test_restore_needs_a_repository(tmp_path: Path) -> None:
    root = _product(tmp_path / "proj")
    result = ld.restore(root, "HEAD")
    assert result["ok"] is False
    assert "не под git" in result["detail"]


def test_undo_of_undo_is_possible(tmp_path: Path) -> None:
    """Восстановление — коммит, поэтому можно вернуться и к «до возврата»."""
    root = _product(tmp_path / "proj")
    ld.checkpoint(root, message="старт")
    (root / "app.js").write_text("console.log('v2');\n", encoding="utf-8")
    one = ld.checkpoint(root, message="версия 1")
    (root / "app.js").write_text("console.log('v3');\n", encoding="utf-8")
    two = ld.checkpoint(root, message="версия 2")
    ld.restore(root, str(one["sha"]))
    assert (root / "app.js").read_text("utf-8").strip() == "console.log('v2');"
    ld.restore(root, str(two["sha"]))
    assert (root / "app.js").read_text("utf-8").strip() == "console.log('v3');"


# -------------------------------------------------------------------- страница


def test_page_is_sanitised_and_does_not_start_anything_by_itself() -> None:
    text = ld.page("proj-1")
    assert "proj-1" in text
    assert "/api/live/" in text
    assert "<iframe" in text
    raw = '../x/"'
    bad = ld.page(raw)
    assert raw not in bad
    assert "..x" in bad
    # Сервер поднимается кнопкой, а не открытием страницы.
    assert "btn-start" in text
