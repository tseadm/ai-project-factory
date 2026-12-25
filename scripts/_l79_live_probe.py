"""Живой прогон «чисел фабрики наружу» (L79) — ручной пробник, не тест.

Показывает то, чего до L79 не было: **снимок продуктовых метрик можно показать
любому, не показывая лишнего**. Шесть фаз на настоящих файлах и настоящем
сервере:

  * **snapshot** — `product_metrics.snapshot` → `metrics_public.public_snapshot`:
    доли и средние наружу уходят, путь к журналу, выручка и абсолютный расход —
    нет, исходный снимок не меняется;
  * **page** — `metrics_public.page`: `canonical` на `/metrics`, `index,follow`,
    таблица с числами, «Как считаем» и «Честные границы», футер без ссылки на
    себя, ни скриптов, ни пути к журналу;
  * **web** — настоящий `factory web`: `GET /metrics` — 200 с теми же числами,
    `GET /api/metrics/public` — без ключа и без внутренностей, а владельческий
    `GET /api/product/metrics` по-прежнему отдаёт полный снимок;
  * **map** — `sitemap.xml` содержит адрес страницы, `robots.txt` её не
    закрывает, футер галереи ведёт на «Числа фабрики»;
  * **guard** — с `FACTORY_REQUIRE_API_KEY=true` страница и публичный JSON
    открыты, а `/api/product/metrics` — 401;
  * **cli** — `factory product-metrics --public` (без пути), `--json` (полный) и
    `--out <файл>` (та же публичная страница) в отдельных процессах.

    python scripts/_l79_live_probe.py [каталог_прогона]

Пробник ничего не создаёт во внешних сервисах: журналы временные, сети наружу
нет.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request
from datetime import UTC, datetime, timedelta
from html import escape
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "src"))

FACTORY = "https://factory.example.com"
HUMAN = (
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 14_0) AppleWebKit/537.36 "
    "Chrome/120.0.0.0 Safari/537.36"
)
ACCOUNT = "old7"
EVENTS_TOTAL = 5


def _free_port(start: int) -> int:
    import socket

    for port in range(start, start + 40):
        with socket.socket() as sock:
            if sock.connect_ex(("127.0.0.1", port)) != 0:
                return port
    raise RuntimeError("нет свободного порта")


def _request(base: str, path: str) -> tuple[int, str]:
    req = urllib.request.Request(base + path, method="GET")
    req.add_header("User-Agent", HUMAN)
    try:
        with urllib.request.urlopen(req, timeout=30) as resp:  # noqa: S310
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


def _env(workdir: Path, *, require_key: bool = False) -> dict[str, str]:
    """Окружение прогона: свои журналы, публичный адрес, никаких токенов."""
    env = {
        "FACTORY_ENV": "test",
        "FACTORY_LLM_BACKEND": "mock",
        "FACTORY_AUTO_APPROVE_GATES": "false",
        "FACTORY_WORKDIR_ROOT": str(workdir / "projects"),
        "FACTORY_CHECKPOINT_DB_PATH": str(workdir / "ckpt.sqlite3"),
        "FACTORY_GATES_DIR": str(workdir / "gates"),
        "FACTORY_PRODUCT_EVENTS_PATH": str(workdir / "events.jsonl"),
        "FACTORY_ACCOUNTS_PATH": str(workdir / "accounts.json"),
        "FACTORY_BILLING_PATH": str(workdir / "billing.json"),
        "FACTORY_PUBLIC_URL": FACTORY,
        "PYTHONPATH": str(ROOT / "src"),
    }
    if require_key:
        env["FACTORY_REQUIRE_API_KEY"] = "true"
    return env


def _settings(workdir: Path) -> Any:
    """Те же пути, что у сервера, но в своём процессе (для сборки и CLI)."""
    from factory.config import Settings

    s = Settings(
        env="test",
        workdir_root=str(workdir / "projects"),
        checkpoint_db_path=str(workdir / "ckpt.sqlite3"),
        gates_dir=str(workdir / "gates"),
        product_events_path=str(workdir / "events.jsonl"),
        accounts_path=str(workdir / "accounts.json"),
        billing_path=str(workdir / "billing.json"),
        public_url=FACTORY,
    )
    s.ensure_dirs()
    return s


def _seed(workdir: Path) -> None:
    """Написать в журналы то, что прочитает страница: события, расход, аккаунт, платёж."""
    from factory.services import product_metrics as pm
    from factory.services.accounts import Account, new_api_key
    from factory.services.billing import BillingLedger
    from factory.services.economics import SpendLedger

    s = _settings(workdir)
    pm.record_run_started(s, "l79-a", account=ACCOUNT)
    pm.record_run_started(s, "l79-b", account=ACCOUNT)
    pm.record_preview_ready(s, "l79-a", 6.0, account=ACCOUNT)
    pm.record_preview_ready(s, "l79-b", 8.0, account=ACCOUNT)
    pm.record_released(s, "l79-a", account=ACCOUNT)
    SpendLedger(Path(s.workdir_root).parent).add("l79-a", provider="mock", cost_usd=0.5)
    BillingLedger(Path(s.billing_path)).record(
        "cs_live_79", slug=ACCOUNT, credits=5, amount_total=1900,
    )
    born = datetime.now(UTC) - timedelta(days=40)
    login = datetime.now(UTC) - timedelta(hours=1)
    account = Account(
        slug=ACCOUNT,
        email=f"{ACCOUNT}@example.com",
        # Без ключа аккаунт не считается заведённым (`AccountStore.list`).
        api_key=new_api_key(),
        created_at=born.isoformat(timespec="seconds"),
        last_login_at=login.isoformat(timespec="seconds"),
    )
    Path(s.accounts_path).write_text(
        json.dumps(
            {"accounts": {ACCOUNT: account.as_dict()}, "tokens": {}}, ensure_ascii=False,
        ),
        encoding="utf-8",
    )


def _cli(workdir: Path, args: list[str]) -> dict[str, Any]:
    """Запустить настоящий CLI отдельным процессом."""
    proc = subprocess.run(  # noqa: S603 — свои же аргументы
        [sys.executable, "-m", "factory.cli", *args],
        cwd=str(workdir),
        env=dict(os.environ) | _env(workdir),
        capture_output=True,
        text=True,
        timeout=120,
        check=False,
    )
    return {
        "args": " ".join(args),
        "code": proc.returncode,
        "out": (proc.stdout or "").strip()[-4000:],
        "err": (proc.stderr or "").strip()[-200:],
    }


# ------------------------------------------------------------------- фазы


def _snapshot_phase(workdir: Path) -> dict[str, Any]:
    """Фаза 1: что из снимка L73 уходит наружу, а что остаётся внутри."""
    from factory.services import metrics_public as mp
    from factory.services import product_metrics as pm

    full = pm.snapshot(_settings(workdir))
    pub = mp.public_snapshot(full)
    raw = json.dumps(pub, ensure_ascii=False)
    return {
        "events_total": pub["events"]["total"],
        "ttfv_median": pub["ttfv"]["median_s"],
        "win_rate": pub["win_rate"]["rate"],
        "retention_d7": pub["retention"]["d7"]["rate"],
        "payment_rate": pub["payment"]["rate"],
        "cost_avg": pub["cost"]["avg_usd"],
        "cost_known": pub["cost"]["known"],
        "public_has_path": "path" in pub["events"],
        "public_has_kinds": "kinds" in pub["events"],
        "public_has_revenue": "revenue_cents" in pub["payment"],
        "public_has_total_usd": "total_usd" in pub["cost"],
        "public_has_accounts_count": "accounts" in pub["payment"],
        "public_has_orphans": "orphan_releases" in pub["win_rate"],
        "full_has_path": "path" in full["events"],
        "full_has_revenue": "revenue_cents" in full["payment"],
        "workdir_absent_from_json": str(workdir) not in raw,
        "json_serialisable": json.loads(raw)["events"]["total"] == EVENTS_TOTAL,
    }


def _page_phase(workdir: Path) -> dict[str, Any]:
    """Фаза 2: страница «Числа фабрики» — числа, методика, границы."""
    from factory.services import metrics_public as mp

    page = mp.page(_settings(workdir), base_url=FACTORY)
    return {
        "canonical": f'rel="canonical" href="{FACTORY}/metrics"' in page,
        "indexable": 'content="index,follow"' in page,
        "heading": "<h1>Числа фабрики</h1>" in page,
        "method_heading": "<h2>Как считаем</h2>" in page,
        "limits_heading": "<h2>Честные границы</h2>" in page,
        "method_all": all(escape(line, quote=True) in page for line in mp.METHOD),
        "limits_count": page.count("<li>") >= len(mp.METHOD) + len(mp.LIMITS),
        "no_script": "<script" not in page,
        "no_self_link": 'href="/metrics"' not in page,
        "footer_gallery": 'href="/gallery"' in page,
        "footer_niches": 'href="/templates"' in page,
        "no_workdir_path": str(workdir) not in page,
        "ttfv_quoted": "медиана 7 с, p90 8 с (замеров 2)" in page,
        "win_rate_quoted": "1 из 2 забегов (50%)" in page,
        "retention_quoted": "1 из 1 (100%)" in page,
        "cost_quoted": "$0.5 на забег (1 забегов)" in page,
        "payment_quoted": "100% аккаунтов заплатили" in page,
        "events_quoted": f"Событий в журнале: {EVENTS_TOTAL}" in page,
    }


def _web_phase(server: _Server, workdir: Path) -> dict[str, Any]:
    """Фаза 3: настоящий сервер — страница, публичный JSON, снимок владельца."""
    code, page = _request(server.base, "/metrics")
    pub_code, pub_raw = _request(server.base, "/api/metrics/public")
    own_code, own_raw = _request(server.base, "/api/product/metrics")
    pub = json.loads(pub_raw) if pub_code == 200 else {}
    own = json.loads(own_raw) if own_code == 200 else {}
    return {
        "code": code,
        "canonical": f'rel="canonical" href="{FACTORY}/metrics"' in page,
        "indexable": 'content="index,follow"' in page,
        "has_numbers": "медиана 7 с, p90 8 с (замеров 2)" in page,
        "has_method": "<h2>Как считаем</h2>" in page,
        "has_limits": "<h2>Честные границы</h2>" in page,
        "no_script": "<script" not in page,
        "no_self_link": 'href="/metrics"' not in page,
        "no_workdir_path": str(workdir) not in page,
        "public_code": pub_code,
        "public_events_total": (pub.get("events") or {}).get("total"),
        "public_has_path": "path" in (pub.get("events") or {}),
        "public_has_total_usd": "total_usd" in (pub.get("cost") or {}),
        "public_payment_keys": sorted((pub.get("payment") or {}).keys()),
        "owner_code": own_code,
        "owner_has_path": "path" in (own.get("events") or {}),
        "owner_has_revenue": "revenue_cents" in (own.get("payment") or {}),
    }


def _map_phase(server: _Server) -> dict[str, Any]:
    """Фаза 4: карта сайта, robots и футер галереи."""
    _, xml = _request(server.base, "/sitemap.xml")
    _, robots = _request(server.base, "/robots.txt")
    _, gallery = _request(server.base, "/gallery")
    return {
        "sitemap_has_metrics": f"<loc>{FACTORY}/metrics</loc>" in xml,
        "sitemap_has_gallery": f"<loc>{FACTORY}/gallery</loc>" in xml,
        "robots_allows_metrics": "Disallow: /metrics" not in robots,
        "robots_blocks_api": "Disallow: /api/" in robots,
        "gallery_links_metrics": '<a href="/metrics">Числа фабрики</a>' in gallery,
    }


def _guard_phase(workdir: Path) -> dict[str, Any]:
    """Фаза 5: при включённых API-ключах числа открыты, а снимок владельца — нет."""
    port = _free_port(8860)
    server = _Server(workdir, port, _env(workdir, require_key=True))
    try:
        server.wait()
        page_code, page = _request(server.base, "/metrics")
        pub_code, _ = _request(server.base, "/api/metrics/public")
        own_code, _ = _request(server.base, "/api/product/metrics")
    finally:
        server.stop()
    return {
        "page_code": page_code,
        "page_has_numbers": "медиана 7 с" in page,
        "public_code": pub_code,
        "owner_code": own_code,
    }


def _cli_phase(workdir: Path) -> dict[str, Any]:
    """Фаза 6: CLI — публичный снимок, полный снимок и страница в файл."""
    public = _cli(workdir, ["product-metrics", "--public"])
    owner = _cli(workdir, ["product-metrics", "--json"])
    target = workdir / "out" / "metrics.html"
    out = _cli(workdir, ["product-metrics", "--out", str(target)])
    pub_json = json.loads(public["out"]) if public["code"] == 0 and public["out"] else {}
    own_json = json.loads(owner["out"]) if owner["code"] == 0 and owner["out"] else {}
    page = target.read_text(encoding="utf-8") if target.is_file() else ""
    return {
        "public_code": public["code"],
        "public_err": public["err"],
        "public_has_path": "path" in (pub_json.get("events") or {}),
        "public_has_response_revenue": "revenue_cents" in (pub_json.get("payment") or {}),
        "public_events_total": (pub_json.get("events") or {}).get("total"),
        "owner_code": owner["code"],
        "owner_err": owner["err"],
        "owner_has_path": "path" in (own_json.get("events") or {}),
        "out_code": out["code"],
        "out_err": out["err"],
        "out_printed": "Публичная страница метрик:" in out["out"],
        "out_file": target.is_file(),
        "out_heading": "<h1>Числа фабрики</h1>" in page,
        "out_canonical": f'rel="canonical" href="{FACTORY}/metrics"' in page,
        "out_no_workdir_path": str(workdir) not in page,
    }


def main() -> int:
    workdir = Path(sys.argv[1]) if len(sys.argv) > 1 else Path(tempfile.mkdtemp(prefix="l79-"))
    workdir.mkdir(parents=True, exist_ok=True)
    _seed(workdir)
    port = _free_port(8820)
    server = _Server(workdir, port, _env(workdir))
    try:
        server.wait()
        report = {
            "snapshot": _snapshot_phase(workdir),
            "page": _page_phase(workdir),
            "web": _web_phase(server, workdir),
            "map": _map_phase(server),
        }
    finally:
        server.stop()
    report["guard"] = _guard_phase(workdir)
    report["cli"] = _cli_phase(workdir)

    checks = [
        report["snapshot"]["events_total"] == EVENTS_TOTAL,
        report["snapshot"]["ttfv_median"] == 7.0,
        report["snapshot"]["win_rate"] == 0.5,
        report["snapshot"]["retention_d7"] == 1.0,
        report["snapshot"]["payment_rate"] == 1.0,
        report["snapshot"]["cost_avg"] == 0.5,
        report["snapshot"]["cost_known"],
        not report["snapshot"]["public_has_path"],
        not report["snapshot"]["public_has_kinds"],
        not report["snapshot"]["public_has_revenue"],
        not report["snapshot"]["public_has_total_usd"],
        not report["snapshot"]["public_has_accounts_count"],
        not report["snapshot"]["public_has_orphans"],
        report["snapshot"]["full_has_path"],
        report["snapshot"]["full_has_revenue"],
        report["snapshot"]["workdir_absent_from_json"],
        report["snapshot"]["json_serialisable"],
        report["page"]["canonical"],
        report["page"]["indexable"],
        report["page"]["heading"],
        report["page"]["method_heading"],
        report["page"]["limits_heading"],
        report["page"]["method_all"],
        report["page"]["limits_count"],
        report["page"]["no_script"],
        report["page"]["no_self_link"],
        report["page"]["footer_gallery"],
        report["page"]["footer_niches"],
        report["page"]["no_workdir_path"],
        report["page"]["ttfv_quoted"],
        report["page"]["win_rate_quoted"],
        report["page"]["retention_quoted"],
        report["page"]["cost_quoted"],
        report["page"]["payment_quoted"],
        report["page"]["events_quoted"],
        report["web"]["code"] == 200,
        report["web"]["canonical"],
        report["web"]["indexable"],
        report["web"]["has_numbers"],
        report["web"]["has_method"],
        report["web"]["has_limits"],
        report["web"]["no_script"],
        report["web"]["no_self_link"],
        report["web"]["no_workdir_path"],
        report["web"]["public_code"] == 200,
        report["web"]["public_events_total"] == EVENTS_TOTAL,
        not report["web"]["public_has_path"],
        not report["web"]["public_has_total_usd"],
        report["web"]["public_payment_keys"] == ["available", "rate"],
        report["web"]["owner_code"] == 200,
        report["web"]["owner_has_path"],
        report["web"]["owner_has_revenue"],
        report["map"]["sitemap_has_metrics"],
        report["map"]["sitemap_has_gallery"],
        report["map"]["robots_allows_metrics"],
        report["map"]["robots_blocks_api"],
        report["map"]["gallery_links_metrics"],
        report["guard"]["page_code"] == 200,
        report["guard"]["page_has_numbers"],
        report["guard"]["public_code"] == 200,
        report["guard"]["owner_code"] == 401,
        report["cli"]["public_code"] == 0,
        not report["cli"]["public_has_path"],
        not report["cli"]["public_has_response_revenue"],
        report["cli"]["public_events_total"] == EVENTS_TOTAL,
        report["cli"]["owner_code"] == 0,
        report["cli"]["owner_has_path"],
        report["cli"]["out_code"] == 0,
        report["cli"]["out_printed"],
        report["cli"]["out_file"],
        report["cli"]["out_heading"],
        report["cli"]["out_canonical"],
        report["cli"]["out_no_workdir_path"],
    ]
    report["ok"] = all(checks)
    report["failed"] = [index for index, ok in enumerate(checks) if not ok]
    print(json.dumps(report, ensure_ascii=False, indent=2))
    return 0 if report["ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
