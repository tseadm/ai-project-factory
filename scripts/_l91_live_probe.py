"""Живой прогон «метрики наружу как маркетинг» (L91) — ручной пробник, не тест.

Что показывает: числа, которыми фабрика продаётся, действительно доезжают до
публичной страницы, а не лежат в снимке владельца — **первый пиксель**
(`first_paint`, L86), **доля дошедших до публикации** (воронка старт → превью →
свет), **сводка одной строкой** и **ссылки «рассказать числами»**.

Фазы:

  * **funnel** — настоящий журнал событий в отдельном каталоге: `run_started` ×4,
    `first_paint` ×2, `preview_ready` ×2, `released` ×1. Снимок L73 считает
    воронку по РАЗНЫМ проектам с записанным стартом: превью у 3 из 4 (75%),
    до публикации дошёл 1 (25%), среди дошедших до превью — 33.3%; рядом с числом
    в консольном отчёте есть строка «Воронка:»;
  * **public** — `public_snapshot` отдаёт первый пиксель (та же форма, что TTFV),
    воронку без счётчиков проектов, сводку одной строкой и по-прежнему НЕ отдаёт
    путь к журналу, абсолютный расход и выручку;
  * **page** — `render` с публичным адресом: строки «Первый пиксель» и «Воронка»
    в таблице, сводка ВЫШЕ таблицы, канонический адрес и четыре ссылки
    «рассказать числами» на `/metrics`; пустая установка честно говорит
    «данных нет», а не показывает нули;
  * **server** — настоящий uvicorn: `/api/metrics/public` отдаёт `first_paint`,
    `funnel` и `summary`; после живого забега (`POST /api/threads/run`, mock-LLM)
    в воронке появляется старт, а «до публикации» становится числом, а не
    прочерком; `/metrics` содержит таблицу, сводку и ссылки; путь к журналу не
    утекает ни в JSON, ни в HTML.

    python scripts/_l91_live_probe.py [каталог_прогона]

Пробник работает в отдельном каталоге: `data/real` не меняется, токенов не
нужно, сеть наружу не используется.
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

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "src"))

from factory.config import Settings  # noqa: E402
from factory.services import metrics_public, product_metrics  # noqa: E402

BASE = "https://factory.example.com"


# ------------------------------------------------------------------- хелперы


def _free_port(start: int = 8270) -> int:
    """Свободный порт для живого сервера (пробник не должен падать на занятом)."""
    import socket

    for port in range(start, start + 40):
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
            if sock.connect_ex(("127.0.0.1", port)) != 0:
                return port
    return start


def _settings(root: Path, **over: Any) -> Settings:
    """Настройки фабрики в отдельном каталоге: журнал и аккаунты — здесь же."""
    base: dict[str, Any] = {
        "env": "test",
        "gates_dir": str(root / "gates"),
        "workdir_root": str(root / "projects"),
        "checkpoint_db_path": str(root / "ckpt.sqlite3"),
        "product_events_path": str(root / "events.jsonl"),
        "accounts_path": str(root / "accounts.json"),
        "billing_path": str(root / "billing.json"),
    }
    base.update(over)
    s = Settings(**base)
    s.ensure_dirs()
    return s


def _write_events(settings: Any) -> None:
    """Журнал воронки: 4 старта, 3 дошли до превью, 1 вышел в свет."""
    for pid in ("p1", "p2", "p3", "p4"):
        product_metrics.record_run_started(settings, pid, account="acme")
    product_metrics.record_first_paint(settings, "p1", 1.2, account="acme")
    product_metrics.record_first_paint(settings, "p2", 2.0, account="acme")
    product_metrics.record_preview_ready(settings, "p1", 6.0, account="acme")
    product_metrics.record_preview_ready(settings, "p3", 9.0, account="acme")
    product_metrics.record_released(settings, "p1", account="acme")


# --------------------------------------------------------------------- фазы


def _funnel_phase(root: Path) -> dict[str, Any]:
    """Воронка по настоящему журналу: 4 старта → 3 превью → 1 публикация."""
    s = _settings(root)
    _write_events(s)
    snap = product_metrics.snapshot(s)
    funnel = snap["funnel"]
    checks: dict[str, Any] = {
        "events": snap["events"]["total"],
        "started": funnel["started"],
        "previewed": funnel["previewed"],
        "released": funnel["released"],
        "preview_rate": funnel["preview_rate"],
        "publish_rate": funnel["publish_rate"],
        "publish_of_preview": funnel["publish_of_preview"],
        "first_paint_median": (snap["first_paint"] or {}).get("median_s"),
        "first_paint_runs": (snap["first_paint"] or {}).get("runs"),
        "ttfv_median": (snap["ttfv"] or {}).get("median_s"),
    }
    lines = product_metrics.as_lines(snap)
    checks["funnel_line"] = next(
        (line for line in lines if line.startswith("Воронка:")), "",
    )
    checks["paint_line"] = next(
        (line for line in lines if line.startswith("Первый пиксель:")), "",
    )
    empty = product_metrics.funnel(product_metrics.load(_settings(root / "empty")))
    checks["empty_funnel_available"] = empty["available"]
    checks["empty_funnel_rate"] = empty["publish_rate"]
    checks["ok"] = bool(
        checks["events"] == 9
        and checks["started"] == 4
        and checks["previewed"] == 3
        and checks["released"] == 1
        and checks["preview_rate"] == 0.75
        and checks["publish_rate"] == 0.25
        and checks["publish_of_preview"] == 0.3333
        and checks["first_paint_median"] == 1.6
        and checks["first_paint_runs"] == 2
        and checks["ttfv_median"] == 7.5
        and "превью у 3 из 4 забегов (75.0%)" in checks["funnel_line"]
        and "в свет — 1 (25.0%)" in checks["funnel_line"]
        and "медиана 1.6 c" in checks["paint_line"]
        and checks["empty_funnel_available"] is False
        and checks["empty_funnel_rate"] is None
    )
    return checks


def _public_phase(root: Path) -> dict[str, Any]:
    """Что уходит наружу: первый пиксель, воронка долями, сводка — и без лишнего."""
    s = _settings(root / "public")
    _write_events(s)
    pub = metrics_public.public_snapshot(product_metrics.snapshot(s))
    body = json.dumps(pub, ensure_ascii=False)
    checks: dict[str, Any] = {
        "first_paint": pub["first_paint"],
        "funnel": pub["funnel"],
        "summary": pub["summary"],
        "funnel_keys": sorted(pub["funnel"]),
        "paint_keys": sorted(pub["first_paint"]),
        "path_in_events": "path" in pub["events"],
        "journal_path_in_json": str(root) in body,
        "total_usd_in_cost": "total_usd" in pub["cost"],
        "revenue_in_payment": "revenue_cents" in pub["payment"],
    }
    legacy = dict(product_metrics.snapshot(s))
    legacy.pop("funnel", None)
    old = metrics_public.public_snapshot(legacy)
    checks["legacy_funnel_available"] = old["funnel"]["available"]
    checks["legacy_summary"] = old["summary"]
    checks["ok"] = bool(
        checks["paint_keys"]
        == ["available", "max_s", "median_s", "p90_s", "runs"]
        and checks["first_paint"]["median_s"] == 1.6
        and checks["funnel_keys"]
        == ["available", "preview_rate", "publish_of_preview", "publish_rate", "started"]
        and checks["funnel"]["publish_rate"] == 0.25
        and checks["funnel"]["preview_rate"] == 0.75
        and checks["funnel"]["started"] == 4
        and checks["summary"]
        == "TTFV 7.5 с · первый пиксель 1.6 с · до публикации 25%"
        and checks["path_in_events"] is False
        and checks["journal_path_in_json"] is False
        and checks["total_usd_in_cost"] is False
        and checks["revenue_in_payment"] is False
        and checks["legacy_funnel_available"] is False
        and checks["legacy_summary"].endswith("до публикации 25%")
    )
    return checks


def _page_phase(root: Path) -> dict[str, Any]:
    """Страница наружу: таблица, сводка выше таблицы, ссылки «рассказать числами»."""
    s = _settings(root / "page")
    _write_events(s)
    pub = metrics_public.public_snapshot(product_metrics.snapshot(s))
    html = metrics_public.render(pub, base_url=BASE)
    links = metrics_public.share_links(pub, base_url=BASE)
    empty_snap = product_metrics.snapshot(_settings(root / "page-empty"))
    empty = metrics_public.render(
        metrics_public.public_snapshot(empty_snap), base_url=BASE,
    )
    checks: dict[str, Any] = {
        "paint_row": "Первый пиксель — черновик превью" in html,
        "funnel_row": "Воронка: забег → превью → публикация" in html,
        "publish_row": "Win rate — доля дошедших до публикации" in html,
        "summary_before_table": (
            html.index(pub["summary"]) < html.index("<table>")
            if pub["summary"] in html and "<table>" in html
            else False
        ),
        "share_heading": "<h2>Рассказать числами</h2>" in html,
        "share_platforms": [platform for platform, _ in links],
        "share_link_to_metrics": any("metrics" in href for _, href in links),
        "canonical": f'rel="canonical" href="{BASE}/metrics"' in html,
        "method_mentions_pixel": any(
            "Первый пиксель" in line for line in metrics_public.METHOD
        ),
        "limits_mention_cohort": any(
            "воронк" in line for line in metrics_public.LIMITS
        ),
        "empty_unknown_count": empty.count("данных нет"),
        "journal_path_in_html": str(root) in html,
        "script_in_html": "<script" in html,
    }
    checks["ok"] = bool(
        checks["paint_row"] is True
        and checks["funnel_row"] is True
        and checks["publish_row"] is True
        and checks["summary_before_table"] is True
        and checks["share_heading"] is True
        and checks["share_platforms"] == ["telegram", "x", "whatsapp", "vk"]
        and checks["share_link_to_metrics"] is True
        and checks["canonical"] is True
        and checks["method_mentions_pixel"] is True
        and checks["limits_mention_cohort"] is True
        and checks["empty_unknown_count"] >= 8
        and checks["journal_path_in_html"] is False
        and checks["script_in_html"] is False
    )
    return checks


def _server_phase(root: Path) -> dict[str, Any]:
    """Настоящий uvicorn: `/api/metrics/public` и `/metrics` показывают L91 живьём."""
    import httpx

    srv = root / "srv"
    s = _settings(srv)
    _write_events(s)

    env = dict(os.environ)
    env.update({
        "PYTHONPATH": str(ROOT / "src"),
        "FACTORY_ENV": "test",
        "FACTORY_LLM_BACKEND": "mock",
        "FACTORY_AUTO_APPROVE_GATES": "false",
        "FACTORY_PUBLIC_URL": BASE,
        "FACTORY_WORKDIR_ROOT": str(srv / "projects"),
        "FACTORY_GATES_DIR": str(srv / "gates"),
        "FACTORY_CHECKPOINT_DB_PATH": str(srv / "ckpt.sqlite3"),
        "FACTORY_PRODUCT_EVENTS_PATH": str(srv / "events.jsonl"),
        "FACTORY_ACCOUNTS_PATH": str(srv / "accounts.json"),
        "FACTORY_BILLING_PATH": str(srv / "billing.json"),
    })
    port = _free_port()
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
        client = httpx.Client(base_url=f"http://127.0.0.1:{port}", timeout=60.0)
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

        body = client.get("/api/metrics/public").json()
        checks["api_summary"] = body.get("summary")
        checks["api_paint_median"] = (body.get("first_paint") or {}).get("median_s")
        checks["api_publish_rate"] = (body.get("funnel") or {}).get("publish_rate")
        checks["api_started"] = (body.get("funnel") or {}).get("started")

        page = client.get("/metrics").text
        checks["page_paint_row"] = "Первый пиксель — черновик превью" in page
        checks["page_funnel_row"] = "Воронка: забег → превью → публикация" in page
        checks["page_share_links"] = (
            "url=https%3A%2F%2Ffactory.example.com%2Fmetrics" in page
        )
        checks["page_canonical"] = (
            f'rel="canonical" href="{BASE}/metrics"' in page
        )
        checks["path_leak_in_page"] = str(srv) in page
        checks["path_leak_in_api"] = str(srv) in json.dumps(body, ensure_ascii=False)

        # Живой забег: воронка должна ожить, а не остаться прочерком.
        run = client.post("/api/threads/run", json={"thread_id": "l91-live", "brief": "тест"})
        checks["run_status"] = run.status_code
        after = client.get("/api/metrics/public").json()
        checks["after_started"] = (after.get("funnel") or {}).get("started")
        checks["after_summary"] = after.get("summary")
        checks["after_publish_rate"] = (after.get("funnel") or {}).get("publish_rate")
        checks["after_publish_is_a_number"] = (
            checks["after_publish_rate"] is not None
            and "до публикации" in checks["after_summary"]
            and "%" in checks["after_summary"]
        )
        checks["ok"] = bool(
            checks["health"] is True
            and checks["api_summary"]
            == "TTFV 7.5 с · первый пиксель 1.6 с · до публикации 25%"
            and checks["api_paint_median"] == 1.6
            and checks["api_publish_rate"] == 0.25
            and checks["api_started"] == 4
            and checks["page_paint_row"] is True
            and checks["page_funnel_row"] is True
            and checks["page_share_links"] is True
            and checks["page_canonical"] is True
            and checks["path_leak_in_page"] is False
            and checks["path_leak_in_api"] is False
            and checks["run_status"] == 200
            and (checks["after_started"] or 0) >= 5
            and checks["after_publish_is_a_number"] is True
        )
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=10)
        except subprocess.TimeoutExpired:
            proc.kill()
    return checks


# ---------------------------------------------------------------------- сборка


def _line(report: dict[str, Any]) -> str:
    """Короткая строка отчёта: воронка, первый пиксель и доля публикаций."""
    funnel = report["phases"].get("funnel", {})
    public = report["phases"].get("public", {})
    server = report["phases"].get("server", {})
    return (
        f"воронка: {funnel.get('started', '?')} → {funnel.get('previewed', '?')} → "
        f"{funnel.get('released', '?')} (до публикации {public.get('summary', '?')}), "
        f"страница: «{server.get('api_summary', '?')}»"
    )


def main() -> int:
    workdir = Path(sys.argv[1]) if len(sys.argv) > 1 else Path(
        tempfile.mkdtemp(prefix="l91-"),
    )
    workdir.mkdir(parents=True, exist_ok=True)
    report: dict[str, Any] = {"workdir": str(workdir), "phases": {}}
    order = [
        ("funnel", _funnel_phase),
        ("public", _public_phase),
        ("page", _page_phase),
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
    report["line"] = _line(report)
    print(json.dumps(report, ensure_ascii=False, indent=2))
    return 0 if report["ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
