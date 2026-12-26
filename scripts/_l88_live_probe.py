"""Живой прогон публичного адреса и «Поделиться» (L88) — ручной пробник, не тест.

Что показывает: у продукта после сборки сразу есть публичный адрес, а рядом с
ним — готовые кнопки «поделиться». Пока владелец не задеплоил продукт на
Netlify/Vercel/Render, адрес по умолчанию — превью фабрики (`/preview/<id>/`),
и схема у него честная: публичный домен получает `https`, локальный хост
остаётся `http`.

Фазы:

  * **base** — `normalize_base()` и `base_from_request()`: публичный домен
    поднимается до `https` (за обратным прокси схема запроса врёт), локальный
    хост (`localhost`, `127.*`, имя без точки) остаётся `http`,
    `X-Forwarded-Proto`/`X-Forwarded-Host` главнее прямых заголовков,
    `javascript:` адресом фабрики не становится;
  * **address** — `address()`: один адрес по умолчанию в честном порядке —
    живой деплой → превью фабрики → витрина релиза → черновик (им делиться
    нельзя) → ничего; без базы адреса нет;
  * **links** — `share_data()`: четыре площадки (Telegram, X, WhatsApp, ВК),
    короткая ссылка `/r/<id>?c=<площадка>` только для релиза в свете (её считает
    `services.clicks`, L62) и HTML-блок «Поделиться» без скриптов;
  * **server** — настоящий uvicorn: `GET /api/share/<id>` без API-ключа отдаёт
    адрес продукта, за прокси (`X-Forwarded-Proto: https`) — `https://…`;
    черновик и несуществующий продукт — 404; `/p/<id>` показывает блок
    «Поделиться»; `/r/<id>?c=telegram` считает переход и уводит на витрину;
    `/api/quickstart/<id>` несёт `public_url` и `share`.

    python scripts/_l88_live_probe.py [каталог_прогона]

Пробник работает в копиях: каталог `data/real` не меняется, сеть наружу не
используется, токены не нужны.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from typing import Any
from urllib.parse import unquote_plus

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "src"))

from factory.config import Settings  # noqa: E402
from factory.services import clicks as clicks_service  # noqa: E402
from factory.services import first_paint as fp  # noqa: E402
from factory.services import share, showcase  # noqa: E402

FACTORY = "https://factory.example.com"
IDEA = "Кофейная подписка. Три тарифа и форма заявки."
HUMAN = (
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/122.0 Safari/537.36"
)


# ------------------------------------------------------------------- хелперы


def _free_port(start: int = 8190) -> int:
    """Свободный порт для живого сервера (пробник не должен падать на занятом)."""
    import socket

    for port in range(start, start + 40):
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
            if sock.connect_ex(("127.0.0.1", port)) != 0:
                return port
    return start


def _settings(root: Path) -> Settings:
    s = Settings(
        env="test",
        gates_dir=str(root / "gates"),
        workdir_root=str(root / "projects"),
        checkpoint_db_path=str(root / "ckpt.sqlite3"),
        clicks_path=str(root / "clicks.json"),
    )
    s.ensure_dirs()
    return s


def _card(
    project_id: str, *, released: bool = True, live_url: str = "",
) -> showcase.Card:
    """Карточка витрины: продукт в свете (или нет) — как её пишет релиз."""
    return showcase.Card(
        project_id=project_id,
        title="Кофейная подписка",
        description="Три тарифа и форма заявки.",
        live_url=live_url,
        channels=() if live_url else ("telegram",),
        released=released,
        idea_source="owner",
        built_at="2026-02-03T10:00:00+00:00",
    )


def _product(projects: Path, project_id: str) -> Path:
    """Собранный продукт: каталог с одной страницей."""
    root = projects / project_id
    root.mkdir(parents=True, exist_ok=True)
    page = root / "index.html"
    page.write_text(
        "<!DOCTYPE html><html lang=\"ru\"><body><h1>Кофейная подписка</h1></body></html>",
        encoding="utf-8",
    )
    return page


# ------------------------------------------------------- 1. домен и HTTPS


def _base_phase(workdir: Path) -> dict[str, Any]:
    """Домен + HTTPS: публичный домен — https, локальный хост — http."""
    root = workdir / "base"
    s = _settings(root)
    checks: dict[str, Any] = {
        "public_domain": share.normalize_base("http://factory.example.com"),
        "local": share.normalize_base("http://localhost:8000"),
        "loopback": share.normalize_base("http://127.0.0.1:8000"),
        "bare_name": share.normalize_base("http://factory"),
        "bad_scheme": share.normalize_base("javascript:alert(1)"),
        "forwarded": share.base_from_request(
            scheme="http", host="127.0.0.1:8000",
            forward_proto="https", forward_host="shop.example.com",
        ),
        "direct": share.base_from_request(scheme="http", host="127.0.0.1:8000"),
        "configured": share.public_base(
            Settings(env="test", public_url="http://factory.example.com"),
            scheme="http", host="127.0.0.1:8000",
        ),
        "from_headers": share.public_base(
            s, scheme="http", host="127.0.0.1:8000",
            forward_proto="https", forward_host="factory.example.com",
        ),
    }
    checks["ok"] = bool(
        checks["public_domain"] == "https://factory.example.com"
        and checks["local"] == "http://localhost:8000"
        and checks["loopback"] == "http://127.0.0.1:8000"
        and checks["bare_name"] == "http://factory"
        and checks["bad_scheme"] == ""
        and checks["forwarded"] == "https://shop.example.com"
        and checks["direct"] == "http://127.0.0.1:8000"
        and checks["configured"] == FACTORY
        and checks["from_headers"] == "https://factory.example.com"
    )
    return checks


# ------------------------------------------------ 2. один адрес по умолчанию


def _address_phase(workdir: Path) -> dict[str, Any]:
    """Порядок адреса: деплой → превью → витрина → черновик → ничего."""
    projects = workdir / "addr" / "projects"
    projects.mkdir(parents=True, exist_ok=True)

    nothing = share.address(projects, "addr-none", base_url=FACTORY)
    _product(projects, "addr-preview")
    preview = share.address(projects, "addr-preview", base_url=FACTORY)
    live = share.address(
        projects, "addr-preview", base_url=FACTORY, live_url="https://coffee.example",
    )
    bad_live = share.address(
        projects, "addr-preview", base_url=FACTORY, live_url="javascript:alert(1)",
    )
    showcase.write_card(projects / "addr-board", _card("addr-board"))
    board = share.address(projects, "addr-board", base_url=FACTORY)
    fp.write_draft(projects, "addr-draft", IDEA)
    draft = share.address(projects, "addr-draft", base_url=FACTORY)
    no_base = share.address(projects, "addr-preview", base_url="")

    checks: dict[str, Any] = {
        "nothing": nothing,
        "preview": preview,
        "live": live["url"],
        "live_kind": live["kind"],
        "bad_live": bad_live["url"],
        "bad_live_kind": bad_live["kind"],
        "showcase": board,
        "draft_kind": draft["kind"],
        "draft_url": draft["url"],
        "no_base": no_base["url"],
    }
    checks["ok"] = bool(
        nothing["url"] == ""
        and nothing["kind"] == ""
        and preview["url"] == f"{FACTORY}/preview/addr-preview/"
        and preview["kind"] == "preview"
        and live["url"] == "https://coffee.example"
        and live["kind"] == "live"
        and bad_live["kind"] == "preview"
        and bad_live["url"] == f"{FACTORY}/preview/addr-preview/"
        and board["url"] == f"{FACTORY}/p/addr-board"
        and board["kind"] == "showcase"
        and draft["kind"] == "draft"
        and draft["url"] == f"{FACTORY}/preview/addr-draft/"
        and no_base["url"] == ""
    )
    return checks


# -------------------------------------------------- 3. ссылки и HTML-блок


def _links_phase(workdir: Path) -> dict[str, Any]:
    """Четыре площадки, короткая ссылка релиза и блок без скриптов."""
    projects = workdir / "links" / "projects"
    projects.mkdir(parents=True, exist_ok=True)
    _product(projects, "ln-preview")
    plain = share.share_data(
        projects, "ln-preview", base_url=FACTORY,
        title="Кофейная подписка", description="Три тарифа и форма заявки.",
    )
    showcase.write_card(projects / "ln-light", _card("ln-light"))
    light = share.share_data(projects, "ln-light", base_url=FACTORY, card=_card("ln-light"))
    block = share.block_html(plain)

    fp.write_draft(projects, "ln-draft", IDEA)
    draft = share.share_data(projects, "ln-draft", base_url=FACTORY)

    telegram_plain = unquote_plus(plain["links"]["telegram"])
    telegram_light = unquote_plus(light["links"]["telegram"])
    checks: dict[str, Any] = {
        "platforms": sorted(plain["links"]),
        "public_url": plain["public_url"],
        "kind": plain["kind"],
        "https": plain["https"],
        "short_url_plain": plain["short_url"],
        "short_url_light": light["short_url"],
        "canonical_light": light["canonical"],
        "telegram_plain": telegram_plain,
        "telegram_light": telegram_light,
        "whatsapp_plain": plain["links"]["whatsapp"][:60],
        "vk_plain": plain["links"]["vk"][:60],
        "block_marker": share.MARKER in block,
        "block_has_no_script": "<script" not in block.lower(),
        "block_links": block.count("<a "),
        "block_has_address": plain["public_url"] in block,
        "draft_shareable": draft is not None,
        "line": share.as_line(plain),
    }
    checks["ok"] = bool(
        checks["platforms"] == ["telegram", "vk", "whatsapp", "x"]
        and checks["public_url"] == f"{FACTORY}/preview/ln-preview/"
        and checks["kind"] == "preview"
        and checks["https"] is True
        and checks["short_url_plain"] == ""
        and checks["short_url_light"] == f"{FACTORY}/r/ln-light"
        and checks["canonical_light"] == f"{FACTORY}/p/ln-light"
        and f"{FACTORY}/preview/ln-preview/" in telegram_plain
        and "Кофейная подписка" in telegram_plain
        and f"{FACTORY}/r/ln-light?c=telegram" in telegram_light
        and checks["block_marker"] is True
        and checks["block_has_no_script"] is True
        and checks["block_links"] == 4
        and checks["block_has_address"] is True
        and checks["draft_shareable"] is False
    )
    return checks


# --------------------------------------------------- 4. живой сервер целиком


def _server_phase(workdir: Path) -> dict[str, Any]:
    """Настоящий uvicorn: адрес продукта, прокси, витрина и короткая ссылка."""
    import httpx

    root = workdir / "srv"
    projects = root / "projects"
    projects.mkdir(parents=True, exist_ok=True)
    _product(projects, "srv-preview")
    showcase.write_card(projects / "srv-board", _card("srv-board"))
    fp.write_draft(projects, "srv-draft", IDEA)

    port = _free_port()
    env = dict(os.environ)
    env.pop("FACTORY_PUBLIC_URL", None)
    env.update({
        "PYTHONPATH": str(ROOT / "src"),
        "FACTORY_ENV": "test",
        "FACTORY_LLM_BACKEND": "mock",
        "FACTORY_AUTO_APPROVE_GATES": "false",
        "FACTORY_WORKDIR_ROOT": str(projects),
        "FACTORY_GATES_DIR": str(root / "gates"),
        "FACTORY_CHECKPOINT_DB_PATH": str(root / "ckpt.sqlite3"),
        "FACTORY_CLICKS_PATH": str(root / "clicks.json"),
        "FACTORY_PRODUCT_EVENTS_PATH": str(root / "events.jsonl"),
        "FACTORY_ACCOUNTS_PATH": str(root / "accounts.json"),
        "FACTORY_BILLING_PATH": str(root / "billing.json"),
    })
    proc = subprocess.Popen(
        [
            sys.executable, "-m", "uvicorn", "factory.web.app:app",
            "--host", "127.0.0.1", "--port", str(port), "--log-level", "warning",
        ],
        cwd=str(ROOT), env=env,
        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
    )
    checks: dict[str, Any] = {"port": port}
    try:
        client = httpx.Client(base_url=f"http://127.0.0.1:{port}", timeout=30.0)
        deadline = time.time() + 60
        healthy = False
        while time.time() < deadline:
            if proc.poll() is not None:
                raise RuntimeError("сервер упал при старте")
            try:
                healthy = client.get("/api/health").status_code == 200
            except Exception:  # noqa: BLE001 — сервер ещё поднимается
                healthy = False
            if healthy:
                break
            time.sleep(0.3)
        checks["health"] = healthy

        local_base = f"http://127.0.0.1:{port}"
        preview = client.get("/api/share/srv-preview")
        checks["preview_code"] = preview.status_code
        preview_data = preview.json() if preview.status_code == 200 else {}
        checks["preview_url"] = preview_data.get("public_url", "")
        checks["preview_kind"] = preview_data.get("kind", "")
        checks["preview_local_http"] = preview_data.get("https") is False

        forwarded = client.get(
            "/api/share/srv-preview",
            headers={"x-forwarded-proto": "https", "x-forwarded-host": "factory.example.com"},
        )
        forwarded_data = forwarded.json() if forwarded.status_code == 200 else {}
        checks["forwarded_url"] = forwarded_data.get("public_url", "")
        checks["forwarded_https"] = forwarded_data.get("https")

        board = client.get("/api/share/srv-board")
        board_data = board.json() if board.status_code == 200 else {}
        checks["board_kind"] = board_data.get("kind", "")
        checks["board_short_url"] = board_data.get("short_url", "")
        checks["board_canonical"] = board_data.get("canonical", "")
        checks["board_telegram"] = unquote_plus(board_data.get("links", {}).get("telegram", ""))

        checks["draft_code"] = client.get("/api/share/srv-draft").status_code
        checks["nope_code"] = client.get("/api/share/srv-nope").status_code

        page = client.get("/p/srv-board", headers={"user-agent": HUMAN})
        checks["showcase_code"] = page.status_code
        checks["showcase_block"] = share.MARKER in page.text
        checks["showcase_links"] = page.text.count("t.me/share/url") >= 1
        checks["showcase_address"] = local_base + "/p/srv-board" in page.text

        redirect = client.get("/r/srv-board?c=telegram", follow_redirects=False)
        checks["redirect_code"] = redirect.status_code
        checks["redirect_location"] = redirect.headers.get("location", "")
        stats = clicks_service.read("srv-board", root / "clicks.json")
        checks["clicks"] = stats.clicks
        checks["clicks_channel"] = stats.channels().get("telegram")

        status = client.get("/api/quickstart/srv-preview")
        status_data = status.json() if status.status_code == 200 else {}
        checks["status_public_url"] = status_data.get("public_url", "")
        checks["status_share_kind"] = (status_data.get("share") or {}).get("kind")

        checks["ok"] = bool(
            checks["health"] is True
            and checks["preview_code"] == 200
            and checks["preview_url"] == f"{local_base}/preview/srv-preview/"
            and checks["preview_kind"] == "preview"
            and checks["preview_local_http"] is True
            and checks["forwarded_url"] == f"{FACTORY}/preview/srv-preview/"
            and checks["forwarded_https"] is True
            and checks["board_kind"] == "showcase"
            and checks["board_short_url"] == f"{local_base}/r/srv-board"
            and checks["board_canonical"] == f"{local_base}/p/srv-board"
            and f"{local_base}/r/srv-board?c=telegram" in checks["board_telegram"]
            and checks["draft_code"] == 404
            and checks["nope_code"] == 404
            and checks["showcase_code"] == 200
            and checks["showcase_block"] is True
            and checks["showcase_links"] is True
            and checks["showcase_address"] is True
            and checks["redirect_code"] == 302
            and checks["redirect_location"] == "/p/srv-board"
            and checks["clicks"] == 1
            and checks["clicks_channel"] == 1
            and checks["status_public_url"] == f"{local_base}/preview/srv-preview/"
            and checks["status_share_kind"] == "preview"
        )
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=10)
        except subprocess.TimeoutExpired:
            proc.kill()
    return checks


# ---------------------------------------------------------------------- сборка


def main() -> int:
    workdir = Path(sys.argv[1]) if len(sys.argv) > 1 else Path(
        tempfile.mkdtemp(prefix="l88-"),
    )
    workdir.mkdir(parents=True, exist_ok=True)
    report: dict[str, Any] = {"workdir": str(workdir), "phases": {}}
    order = [
        ("base", _base_phase),
        ("address", _address_phase),
        ("links", _links_phase),
        ("server", _server_phase),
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
