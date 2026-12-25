"""Живой прогон продуктовых метрик (L73) — ручной пробник, не тест.

Поднимает настоящий `factory web` на временном каталоге, кладёт на диск
историю (два аккаунта — старый и сегодняшний, одна оплата, расход LLM по двум
потокам, три события воронки) и проходит путь владельца:

    пустая установка → честные «данных нет» → быстрый старт → `/api/product/metrics`

Печатает, что видно до и после забега: TTFV (секунды от ввода идеи до живого
превью), win rate, retention 7/30, себестоимость и конверсию в оплату.

Ничего не деплоит и не отправляет наружу: `FACTORY_LLM_BACKEND=mock`, каталог
временный.

    python scripts/_l73_live_probe.py [каталог_прогона]
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import time
import urllib.error
import urllib.request
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "src"))

IDEA = "Страница записи для барбершопа с напоминаниями в WhatsApp"
RELEASED = "seed-club"
OPEN_RUN = "old-run"


def _free_port(start: int) -> int:
    import socket

    for port in range(start, start + 40):
        with socket.socket() as sock:
            if sock.connect_ex(("127.0.0.1", port)) != 0:
                return port
    raise RuntimeError("нет свободного порта")


def _request(
    base: str,
    method: str,
    path: str,
    *,
    body: bytes | None = None,
    headers: dict[str, str] | None = None,
) -> tuple[int, str]:
    """HTTP-запрос без исключений: код и текст (тело как есть)."""
    req = urllib.request.Request(base + path, data=body, method=method)
    for name, value in (headers or {}).items():
        req.add_header(name, value)
    try:
        with urllib.request.urlopen(req, timeout=30) as resp:  # noqa: S310
            return resp.status, resp.read().decode("utf-8", "replace")
    except urllib.error.HTTPError as err:
        return err.code, err.read().decode("utf-8", "replace")


def _json(text: str) -> dict:
    try:
        data = json.loads(text)
    except ValueError:
        return {}
    return data if isinstance(data, dict) else {}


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
                code, _ = _request(self.base, "GET", "/api/health")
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


def _seed_history(run: Path) -> None:
    """История фабрики: аккаунты, оплата, расход LLM и события воронки."""
    from factory.services import product_metrics as pm
    from factory.services.billing import BillingLedger
    from factory.services.economics import SpendLedger

    now = datetime.now(UTC)
    old = (now - timedelta(days=45)).isoformat(timespec="seconds")
    login = (now - timedelta(days=3)).isoformat(timespec="seconds")
    accounts = {
        "accounts": {
            "coffee-club": {
                "slug": "coffee-club",
                "email": "owner@coffee.example",
                "api_key": "key-coffee",
                "credits": 9,
                "created_at": old,
                "last_login_at": login,
            },
            "newcomer": {
                "slug": "newcomer",
                "email": "new@example.com",
                "api_key": "key-new",
                "credits": 1,
                "created_at": now.isoformat(timespec="seconds"),
                "last_login_at": "",
            },
        },
        "tokens": {},
    }
    (run / "accounts.json").write_text(
        json.dumps(accounts, ensure_ascii=False, indent=2), encoding="utf-8",
    )
    BillingLedger(run / "billing.json").record(
        "cs_live_probe", slug="coffee-club", credits=10, amount_total=1900,
        source="live-probe",
    )
    ledger = SpendLedger(run)
    ledger.add(
        RELEASED, provider="mock", prompt_tokens=1200, completion_tokens=800, cost_usd=0.42,
    )
    ledger.add(
        OPEN_RUN, provider="mock", prompt_tokens=600, completion_tokens=400, cost_usd=0.18,
    )
    # Воронка: два старта, один релиз в свет (win rate 50%).
    journal = SimpleNamespace(product_events_path=str(run / "events.jsonl"))
    started = now - timedelta(hours=6)
    pm.record(journal, pm.RUN_STARTED, project_id=OPEN_RUN, moment=started)
    pm.record(journal, pm.RUN_STARTED, project_id=RELEASED, moment=started)
    pm.record(
        journal, pm.RELEASED, project_id=RELEASED, moment=now - timedelta(hours=5),
    )


def _poll(base: str, job_id: str, seconds: float = 240.0) -> dict:
    deadline = time.time() + seconds
    job: dict = {}
    while time.time() < deadline:
        _, text = _request(base, "GET", f"/api/jobs/{job_id}")
        job = _json(text)
        if job.get("status") in ("done", "error"):
            return job
        time.sleep(0.25)
    return job


def _base_env(workdir: Path) -> dict[str, str]:
    return {
        "FACTORY_ENV": "prod",
        "FACTORY_LLM_BACKEND": "mock",
        "FACTORY_WORKDIR_ROOT": str(workdir / "projects"),
        "FACTORY_CHECKPOINT_DB_PATH": str(workdir / "ckpt.sqlite3"),
        "FACTORY_GATES_DIR": str(workdir / "gates"),
        "FACTORY_PRODUCT_EVENTS_PATH": str(workdir / "events.jsonl"),
        "FACTORY_ACCOUNTS_PATH": str(workdir / "accounts.json"),
        "FACTORY_BILLING_PATH": str(workdir / "billing.json"),
    }


def _numbers(snap: dict) -> dict:
    """Только числа снимка — то, что пойдёт в отчёт и в README."""
    ttfv = snap.get("ttfv") or {}
    win = snap.get("win_rate") or {}
    ret = snap.get("retention") or {}
    cost = snap.get("cost") or {}
    pay = snap.get("payment") or {}
    return {
        "ttfv_median_s": ttfv.get("median_s"),
        "ttfv_runs": ttfv.get("runs"),
        "win_runs": win.get("runs"),
        "win_released": win.get("released"),
        "win_rate": win.get("rate"),
        "retention_d7": (ret.get("d7") or {}).get("rate"),
        "retention_d7_eligible": (ret.get("d7") or {}).get("eligible"),
        "retention_d30": (ret.get("d30") or {}).get("rate"),
        "cost_total_usd": cost.get("total_usd"),
        "cost_avg_usd": cost.get("avg_usd"),
        "cost_avg_per_release_usd": cost.get("avg_per_release_usd"),
        "paid_accounts": pay.get("paid_accounts"),
        "accounts": pay.get("accounts"),
        "payment_rate": pay.get("rate"),
        "revenue_cents": pay.get("revenue_cents"),
        "events_total": (snap.get("events") or {}).get("total"),
    }


def main() -> int:
    run = Path(sys.argv[1]) if len(sys.argv) > 1 else Path("/tmp/l73-live-probe")
    if run.exists():
        shutil.rmtree(run)
    (run / "projects").mkdir(parents=True)
    _seed_history(run)

    port = _free_port(8130)
    server = _Server(run, port, _base_env(run))
    out: dict[str, object] = {}
    try:
        server.wait()
        base = server.base

        # 0. Пустая установка: до забега TTFV ещё нечем мерить.
        code, text = _request(base, "GET", "/api/product/metrics")
        before = _json(text)
        out["metrics_status"] = code
        out["before_ttfv_available"] = (before.get("ttfv") or {}).get("available")
        out["before_events"] = (before.get("events") or {}).get("total")
        out["before_win_rate"] = (before.get("win_rate") or {}).get("rate")

        # 1. Быстрый старт: одна идея своим словами — и живой превью.
        started = time.time()
        code, text = _request(
            base, "POST", "/api/quickstart",
            body=json.dumps({"idea": IDEA, "thread_id": "qs-metrics"}).encode(),
            headers={"Content-Type": "application/json"},
        )
        first = _json(text)
        out["quickstart_status"] = code
        out["quickstart_thread"] = first.get("thread_id", "")
        job = _poll(base, str(first.get("job_id") or ""))
        out["quickstart_job_status"] = job.get("status", "")
        out["quickstart_seconds"] = round(time.time() - started, 1)
        result = job.get("result") or {}
        out["quickstart_phase"] = result.get("phase", "")
        out["quickstart_preview_entry"] = result.get("preview_entry", "")

        # 2. Снимок после забега: TTFV появился, win rate честный (релиза нет).
        code, text = _request(base, "GET", "/api/product/metrics")
        after = _json(text)
        out["after_status"] = code
        out["after"] = _numbers(after)
        out["after_kinds"] = (after.get("events") or {}).get("kinds") or {}

        # 3. Тот же снимок из консоли: `factory product-metrics --json`.
        env = dict(os.environ)
        env.update(_base_env(run))
        env["PYTHONPATH"] = str(ROOT / "src")
        cli = subprocess.run(  # noqa: S603
            [sys.executable, "-m", "factory.cli", "product-metrics", "--json"],
            cwd=str(run), env=env, capture_output=True, text=True, timeout=120,
        )
        out["cli_exit"] = cli.returncode
        out["cli_matches_api"] = _numbers(_json(cli.stdout)) == out["after"]
    finally:
        server.stop()

    print(json.dumps(out, ensure_ascii=False, indent=2, sort_keys=True))
    return 0


if __name__ == "__main__":
    sys.exit(main())
