"""Живой прогон чат-правок продукта (L82) — ручной пробник, не тест.

Показывает то, чего до L82 не было: **продукт правится словами и это видно
сразу** — без пересборки конвейера. Шесть фаз на настоящем продукте real-13 и
на настоящем сервере:

  * **real13** — `chat_edit` поверх `data/real/projects/real-13`: правка
    `index.html` и `style.css`, диффы посчитаны, превью то же самое
    (`/preview/real-13/`), проверки формата и связности чистые, история
    записана в `state/chat.json`;
  * **wiring** — правка, которая ломает связность JS и разметки (L80/L81):
    она применяется, но `wiring` её называет — видно сразу, а не на вердикте;
  * **revert** — откат по «до-снимку»: файлы вернулись байт в байт к real-13,
    второй откат честно отвечает `no_backup`;
  * **deploy** — без токена хостинга деплой честно `skipped`
    (`no_hosting_token`), а без изменений — `no_changes`;
  * **history** — `state/chat.json` в превью не отдаётся (`preview_asset` → None),
    `history_payload` показывает готовность превью и ходы;
  * **web** — настоящий `factory web` с mock-LLM: `POST /api/chat` меняет файл,
    `GET /preview/<id>/index.html` отдаёт страницу с маркером правки,
    `GET /api/chat/<id>` возвращает ход, `POST /api/chat/<id>/revert` его убирает.

    python scripts/_l82_live_probe.py [каталог_прогона]

Пробник ничего не создаёт во внешних сервисах: работа идёт в копии продукта,
сети наружу нет, деплой не вызывается (нет токена хостинга).
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "src"))

REAL = ROOT / "data" / "real" / "projects" / "real-13"
MARK = '<p id="chat-note">чат-правка L82</p>'
CSS_LINE = ".chat-note { color: #2563EB; }"


# ------------------------------------------------------------------- хелперы


def _free_port(start: int) -> int:
    import socket

    for port in range(start, start + 40):
        with socket.socket() as sock:
            if sock.connect_ex(("127.0.0.1", port)) != 0:
                return port
    raise RuntimeError("нет свободного порта")


def _copy_real(dst: Path) -> Path:
    """Копия живого продукта: пробник не имеет права менять оригинал."""
    if dst.is_dir():
        shutil.rmtree(dst)
    dst.parent.mkdir(parents=True, exist_ok=True)
    shutil.copytree(REAL, dst)
    return dst


def _request(base: str, path: str, *, method: str = "GET",
             payload: dict | None = None) -> tuple[int, str]:
    data = json.dumps(payload).encode("utf-8") if payload is not None else None
    req = urllib.request.Request(base + path, data=data, method=method)
    if data is not None:
        req.add_header("Content-Type", "application/json")
    try:
        with urllib.request.urlopen(req, timeout=60) as resp:  # noqa: S310 — свой сервер
            return resp.status, resp.read().decode("utf-8", "replace")
    except urllib.error.HTTPError as err:
        return err.code, err.read().decode("utf-8", "replace")


class _Server:
    """Настоящий `factory web` в отдельном каталоге и со своим окружением."""

    def __init__(self, workdir: Path, port: int, env: dict[str, str]) -> None:
        self.base = f"http://127.0.0.1:{port}"
        full = dict(os.environ)
        full.update(env)
        full["PYTHONPATH"] = str(ROOT / "src")
        self.proc = subprocess.Popen(
            [
                sys.executable, "-m", "uvicorn", "factory.web.app:app",
                "--host", "127.0.0.1", "--port", str(port), "--log-level", "warning",
            ],
            cwd=str(workdir),
            env=full,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )

    def wait(self, seconds: float = 60.0) -> None:
        deadline = time.time() + seconds
        while time.time() < deadline:
            if self.proc.poll() is not None:
                raise RuntimeError("сервер упал при старте")
            try:
                code, _ = _request(self.base, "/api/health")
            except Exception:  # noqa: BLE001
                time.sleep(0.3)
                continue
            if code == 200:
                return
            time.sleep(0.3)
        raise RuntimeError("сервер не ответил за отведённое время")

    def stop(self) -> None:
        self.proc.terminate()
        try:
            self.proc.wait(timeout=10)
        except subprocess.TimeoutExpired:
            self.proc.kill()


def _env(workdir: Path) -> dict[str, str]:
    """Окружение прогона: mock-LLM, свои пути, никаких токенов хостинга."""
    return {
        "FACTORY_ENV": "test",
        "FACTORY_LLM_BACKEND": "mock",
        "FACTORY_AUTO_APPROVE_GATES": "false",
        "FACTORY_WORKDIR_ROOT": str(workdir / "projects"),
        "FACTORY_CHECKPOINT_DB_PATH": str(workdir / "ckpt.sqlite3"),
        "FACTORY_GATES_DIR": str(workdir / "gates"),
        "FACTORY_PRODUCT_EVENTS_PATH": str(workdir / "events.jsonl"),
        "FACTORY_ACCOUNTS_PATH": str(workdir / "accounts.json"),
        "FACTORY_BILLING_PATH": str(workdir / "billing.json"),
        "FACTORY_NETLIFY_TOKEN": "",
        "FACTORY_VERCEL_TOKEN": "",
        "FACTORY_RENDER_API_KEY": "",
        "FACTORY_HF_TOKEN": "",
        "PYTHONPATH": str(ROOT / "src"),
    }


class _StubLLM:
    """Детерминированная заглушка модели: без сети, без денег, без сюрпризов."""

    def __init__(self, edits: list[dict]) -> None:
        self.edits = edits
        self.prompt = ""
        self.schema_name = ""

    def complete_json(self, prompt: str, *, schema: Any, provider: Any = None,
                      temperature: float = 0.2, **_kw: Any) -> Any:
        self.prompt = prompt
        self.schema_name = getattr(schema, "__name__", "")
        return schema.model_validate({"reply": "правка внесена", "edits": self.edits})


# --------------------------------------------------------------------- фазы


def _real13_phase(workdir: Path) -> dict[str, Any]:
    """Фаза 1: правка настоящего продукта двумя файлами и честные диффы."""
    from factory.services import chat_edit as ce

    projects = workdir / "projects"
    root = _copy_real(projects / "real-13")
    page = (root / "index.html").read_text(encoding="utf-8")
    css = (root / "style.css").read_text(encoding="utf-8")
    page_new = page.replace("</body>", f"{MARK}\n</body>", 1)
    llm = _StubLLM([
        {"path": "index.html", "content": page_new, "summary": "сноска чат-правки"},
        {"path": "style.css", "content": css + CSS_LINE + "\n", "summary": "стиль сноски"},
    ])
    out = ce.chat_edit(projects, "real-13", "Добавь сноску и её стиль", llm)
    checks: dict[str, Any] = {
        "schema": llm.schema_name,
        "prompt_has_context": "### index.html" in llm.prompt,
        "ok": out.ok,
        "changed": out.changed,
        "entry": out.entry,
        "preview_url": out.preview_url,
        "errors": out.errors,
        "wiring": out.wiring,
        "deploy": out.deploy,
        "backup": out.backup,
        "mark_in_file": MARK in (root / "index.html").read_text(encoding="utf-8"),
        "diff_lines": sum(len(c.diff.splitlines()) for c in out.changes),
        "history_file": (root / "state" / "chat.json").is_file(),
    }
    checks["ok"] = bool(
        checks["schema"] == "ChatPlan"
        and checks["prompt_has_context"]
        and out.ok
        and out.changed == ["index.html", "style.css"]
        and out.entry == "index.html"
        and out.preview_url == "/preview/real-13/"
        and not out.errors
        and not out.wiring
        and out.deploy == {"status": "skipped", "reason": "not_requested"}
        and checks["mark_in_file"]
        and checks["diff_lines"] >= 4
        and checks["history_file"]
    )
    return checks


def _wiring_phase(workdir: Path) -> dict[str, Any]:
    """Фаза 2: правка ломает связность JS и разметки — её видно сразу."""
    from factory.services import chat_edit as ce

    projects = workdir / "projects"
    root = projects / "real-13"
    app = (root / "app.js").read_text(encoding="utf-8")
    broken = "const missing = document.getElementById('chat-nonexistent');\n" + app
    out = ce.chat_edit(
        projects, "real-13", "Обратись к несуществующему элементу",
        _StubLLM([{"path": "app.js", "content": broken, "summary": "битый id"}]),
    )
    checks: dict[str, Any] = {
        "ok_turn": out.ok,
        "changed": out.changed,
        "wiring": out.wiring,
        "applied": "chat-nonexistent" in (root / "app.js").read_text(encoding="utf-8"),
    }
    checks["ok"] = bool(
        out.ok
        and out.changed == ["app.js"]
        and any("chat-nonexistent" in line for line in out.wiring)
        and checks["applied"]
    )
    return checks


def _revert_phase(workdir: Path) -> dict[str, Any]:
    """Фаза 3: откат возвращает файлы байт в байт к оригиналу."""
    from factory.services import chat_edit as ce

    root = workdir / "projects" / "real-13"
    first = ce.revert_last(root)
    second = ce.revert_last(root)
    checks: dict[str, Any] = {
        "first": first,
        "second": second,
        "app_back": (root / "app.js").read_text(encoding="utf-8")
        == (REAL / "app.js").read_text(encoding="utf-8"),
        "page_back": (root / "index.html").read_text(encoding="utf-8")
        == (REAL / "index.html").read_text(encoding="utf-8"),
        "css_back": (root / "style.css").read_text(encoding="utf-8")
        == (REAL / "style.css").read_text(encoding="utf-8"),
        "third": ce.revert_last(root),
    }
    checks["ok"] = bool(
        first.get("ok") and first.get("restored") == ["app.js"]
        and second.get("ok") and second.get("restored") == ["index.html", "style.css"]
        and checks["app_back"] and checks["page_back"] and checks["css_back"]
        and checks["third"].get("ok") is False
    )
    return checks


def _deploy_phase(workdir: Path) -> dict[str, Any]:
    """Фаза 4: без токена хостинга деплой честно `skipped`, без правок — тоже."""
    from factory.config import Settings
    from factory.services import chat_edit as ce

    settings = Settings(
        env="test",
        workdir_root=str(workdir / "projects"),
        checkpoint_db_path=str(workdir / "ckpt.sqlite3"),
        gates_dir=str(workdir / "gates"),
        netlify_token="",
        vercel_token="",
        render_api_key="",
        hf_token="",
    )
    projects = workdir / "projects"
    no_token = ce.chat_edit(
        projects, "real-13", "Переименуй кнопку",
        _StubLLM([{"path": "index.html", "content": (REAL / "index.html").read_text(
            encoding="utf-8").replace("</body>", f"{MARK}\n</body>", 1)}]),
        settings=settings, deploy=True,
    )
    no_changes = ce.chat_edit(
        projects, "real-13", "Ничего не меняй", _StubLLM([]), settings=settings, deploy=True,
    )
    ce.revert_last(projects / "real-13")
    checks: dict[str, Any] = {
        "no_token": no_token.deploy,
        "no_changes": no_changes.deploy,
        "direct": ce.deploy_now(settings, "real-13"),
    }
    checks["ok"] = bool(
        checks["no_token"] == {"status": "skipped", "reason": "no_hosting_token"}
        and checks["no_changes"] == {"status": "skipped", "reason": "no_changes"}
        and checks["direct"] == {"status": "skipped", "reason": "no_hosting_token"}
    )
    return checks


def _history_phase(workdir: Path) -> dict[str, Any]:
    """Фаза 5: история правок есть, но в превью её не видно."""
    from factory.services import chat_edit as ce
    from factory.services import quickstart as qs

    projects = workdir / "projects"
    root = projects / "real-13"
    payload = ce.history_payload(projects, "real-13")
    turns = payload.get("turns") or []
    checks: dict[str, Any] = {
        "ready": payload.get("ready"),
        "entry": payload.get("entry"),
        "preview_url": payload.get("preview_url"),
        "turns": len(turns),
        "messages": [t.get("message") for t in turns],
        "served_chat_json": qs.preview_asset(projects, "real-13", "state/chat.json"),
        "served_backup": qs.preview_asset(projects, "real-13", "state/chat-backup/x/manifest.json"),
        "chat_file": (root / "state" / "chat.json").is_file(),
    }
    checks["ok"] = bool(
        checks["ready"] is True
        and checks["entry"] == "index.html"
        and checks["preview_url"] == "/preview/real-13/"
        and checks["turns"] >= 4
        and checks["served_chat_json"] is None
        and checks["served_backup"] is None
        and checks["chat_file"]
    )
    return checks


def _web_phase(workdir: Path) -> dict[str, Any]:
    """Фаза 6: настоящий сервер — чат правит продукт, превью отдаёт новое."""
    projects = workdir / "projects"
    root = _copy_real(projects / "webprod")
    page = (root / "index.html").read_text(encoding="utf-8")
    if "</body>" not in page:
        page += "\n</body>\n"
    (root / "index.html").write_text(page, encoding="utf-8")
    port = _free_port(8790)
    server = _Server(workdir, port, _env(workdir))
    checks: dict[str, Any] = {"base": server.base}
    try:
        server.wait()
        code, body = _request(
            server.base, "/api/chat", method="POST",
            payload={"project_id": "webprod", "message": "добавь маркер правки"},
        )
        parsed = json.loads(body) if code == 200 else {}
        checks["post_code"] = code
        checks["post"] = {
            "ok": parsed.get("ok"),
            "changed": parsed.get("changed"),
            "preview_url": parsed.get("preview_url"),
            "deploy": parsed.get("deploy"),
            "errors": parsed.get("errors"),
        }
        code_page, page_text = _request(server.base, "/preview/webprod/index.html")
        checks["page_code"] = code_page
        checks["marker_served"] = "chat-edit: L82" in page_text
        code_hist, hist_body = _request(server.base, "/api/chat/webprod")
        turns = json.loads(hist_body).get("turns") or [] if code_hist == 200 else []
        checks["history_code"] = code_hist
        checks["history_turns"] = len(turns)
        code_rev, rev_body = _request(
            server.base, "/api/chat/webprod/revert", method="POST", payload={},
        )
        checks["revert_code"] = code_rev
        checks["revert"] = json.loads(rev_body) if code_rev == 200 else {}
        _, page_after = _request(server.base, "/preview/webprod/index.html")
        checks["marker_removed"] = "chat-edit: L82" not in page_after
        code_bad, _ = _request(
            server.base, "/api/chat", method="POST",
            payload={"project_id": "webprod", "message": ""},
        )
        checks["empty_message_code"] = code_bad
    finally:
        server.stop()
    checks["ok"] = bool(
        checks.get("post_code") == 200
        and (checks.get("post") or {}).get("ok") is True
        and (checks.get("post") or {}).get("changed") == ["index.html"]
        and (checks.get("post") or {}).get("preview_url") == "/preview/webprod/"
        and checks.get("page_code") == 200
        and checks.get("marker_served") is True
        and checks.get("history_code") == 200
        and checks.get("history_turns") == 1
        and checks.get("revert_code") == 200
        and (checks.get("revert") or {}).get("ok") is True
        and checks.get("marker_removed") is True
        and checks.get("empty_message_code") == 422
    )
    return checks


# ---------------------------------------------------------------------- сборка


def main() -> int:
    if not REAL.is_dir():
        print(json.dumps({"ok": False, "reason": f"нет продукта {REAL}"}, ensure_ascii=False))
        return 1
    workdir = Path(sys.argv[1]) if len(sys.argv) > 1 else Path(
        tempfile.mkdtemp(prefix="l82-"),
    )
    workdir.mkdir(parents=True, exist_ok=True)
    report: dict[str, Any] = {"workdir": str(workdir), "phases": {}}
    order = [
        ("real13", _real13_phase),
        ("wiring", _wiring_phase),
        ("revert", _revert_phase),
        ("deploy", _deploy_phase),
        ("history", _history_phase),
        ("web", _web_phase),
    ]
    failed: list[str] = []
    for name, fn in order:
        try:
            result = fn(workdir)
        except Exception as exc:  # noqa: BLE001 — пробник обязан дойти до отчёта
            result = {"ok": False, "error": f"{type(exc).__name__}: {exc}"[:400]}
        report["phases"][name] = result
        if not result.get("ok"):
            failed.append(name)
    report["ok"] = not failed
    report["failed"] = failed
    print(json.dumps(report, ensure_ascii=False, indent=2))
    return 0 if report["ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
