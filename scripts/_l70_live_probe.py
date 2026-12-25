"""Живой прогон оплаты кредитов (L70) — ручной пробник, не тест.

Поднимает настоящий `factory web` в отдельном каталоге и проходит путь
покупателя: страница тарифов → вход по ссылке → кнопка «Пополнить» → вебхук
Stripe → страница возврата. Печатает коды ответов и то, что видит человек.

    python scripts/_l70_live_probe.py [каталог_прогона]

Проверяются две конфигурации:

  * **без ключей Stripe** — чекаут обязан отказать (503) и назвать переменные,
    `/pricing` — честно сказать «онлайн-оплата не подключена», вебхук — 503,
    страница возврата — «оплата не подключена»;
  * **с ключами (фейковыми)** — сессия уходит в Stripe (живая сеть, поэтому
    ответ честный: либо 502 «Stripe отказал», либо 502 «Stripe недоступен»),
    подписанный вебхук начисляет кредиты ровно один раз, повтор отвечает
    «уже начислено», страница возврата это подтверждает.

Пробник ничего не чинит и ничего не доказывает за код: он показывает, что
видит покупатель. Ключи Stripe фейковые — реальных денег и реальных аккаунтов
здесь нет.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import os
import shutil
import subprocess
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent

SECRET = "sk_test_probe_not_a_real_key"
WEBHOOK_SECRET = "whsec_probe_not_a_real_secret"
PRICE = "price_1Pprobe"
SID = "cs_test_probe12345678"
EMAIL = "probe@example.com"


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


def _sign(payload: bytes) -> str:
    stamp = int(time.time())
    digest = hmac.new(
        WEBHOOK_SECRET.encode(), f"{stamp}.".encode() + payload, hashlib.sha256,
    ).hexdigest()
    return f"t={stamp},v1={digest}"


def _event(slug: str, sid: str = SID, credits: int = 5) -> bytes:
    payload = {
        "id": "evt_probe_1",
        "type": "checkout.session.completed",
        "data": {
            "object": {
                "id": sid,
                "object": "checkout.session",
                "payment_status": "paid",
                "client_reference_id": slug,
                "metadata": {"account": slug, "credits": str(credits)},
                "amount_total": 990,
            }
        },
    }
    return json.dumps(payload).encode()


class _Server:
    """Настоящий `factory web` в отдельном каталоге и со своим окружением."""

    def __init__(self, workdir: Path, port: int, env: dict[str, str]) -> None:
        self.base = f"http://127.0.0.1:{port}"
        self.workdir = workdir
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


def _sign_in(base: str, workdir: Path) -> str:
    """Войти по ссылке и вернуть ключ аккаунта (он же Bearer)."""
    code, text = _request(
        base, "POST", "/api/auth/login",
        body=json.dumps({"email": EMAIL}).encode(),
        headers={"Content-Type": "application/json"},
    )
    assert code == 202, (code, text)
    path = _json(text).get("path") or ""
    code, _ = _request(base, "GET", path)
    assert code == 200, code
    data = json.loads((workdir / "data" / "accounts.json").read_text(encoding="utf-8"))
    for slug, row in (data.get("accounts") or {}).items():
        if row.get("email") == EMAIL:
            return row["api_key"]
    raise RuntimeError("аккаунт не появился")


def _phase_off(run: Path) -> dict:
    """Без ключей Stripe: чекаута нет — и это видно до нажатия кнопки."""
    workdir = run / "off"
    workdir.mkdir(parents=True, exist_ok=True)
    port = _free_port(8090)
    server = _Server(workdir, port, _base_env(workdir))
    out: dict[str, object] = {}
    try:
        server.wait()
        base = server.base
        code, page = _request(base, "GET", "/pricing")
        out["pricing_status"] = code
        out["pricing_says_no_checkout"] = "Онлайн-оплата не подключена" in page
        # `FACTORY_STRIPE_PRICE_CREDITS` имеет значение по умолчанию (10), поэтому
        # в списке недостающего его нет — честно называем ровно то, чего не хватает.
        out["pricing_names_env"] = all(
            name in page for name in (
                "FACTORY_STRIPE_SECRET_KEY", "FACTORY_STRIPE_PRICE_ID",
            )
        )
        out["pricing_has_no_form"] = "<form" not in page

        key = _sign_in(base, workdir)
        auth = {"Authorization": f"Bearer {key}"}
        code, text = _request(base, "GET", "/api/account", headers=auth)
        billing = _json(text).get("billing") or {}
        out["account_billing"] = {
            "configured": billing.get("configured"),
            "webhook": billing.get("webhook"),
            "missing": len(billing.get("missing") or []),
        }
        code, text = _request(base, "POST", "/api/billing/checkout", headers=auth)
        out["checkout_status_no_keys"] = code
        out["checkout_detail"] = _json(text).get("detail", "")

        code, text = _request(
            base, "POST", "/api/billing/webhook",
            body=_event("probe-none"), headers={"Content-Type": "application/json"},
        )
        out["webhook_status_no_secret"] = code
        out["webhook_detail"] = _json(text).get("detail", "")

        code, page = _request(base, "GET", f"/billing/done?session_id={SID}")
        out["done_status_no_keys"] = code
        out["done_says_no_checkout"] = "Оплата не подключена" in page
    finally:
        server.stop()
    return out


def _phase_on(run: Path) -> dict:
    """С ключами: сессия уходит в Stripe, вебхук начисляет кредиты один раз."""
    workdir = run / "on"
    workdir.mkdir(parents=True, exist_ok=True)
    port = _free_port(8090)
    server = _Server(workdir, port, _base_env(workdir) | _stripe_env())
    out: dict[str, object] = {}
    try:
        server.wait()
        base = server.base
        code, page = _request(base, "GET", "/pricing")
        out["pricing_says_ready"] = "Пополнить кредиты" in page
        out["pricing_says_no_checkout"] = "Онлайн-оплата не подключена" in page
        out["pricing_has_no_form"] = "<form" not in page

        key = _sign_in(base, workdir)
        auth = {"Authorization": f"Bearer {key}"}
        code, text = _request(base, "GET", "/api/account", headers=auth)
        row = _json(text)
        slug = str(row.get("slug") or "")
        out["balance_start"] = row.get("credits")

        code, text = _request(base, "POST", "/api/billing/checkout", headers=auth)
        out["checkout_status_with_keys"] = code
        out["checkout_detail"] = (_json(text).get("detail") or "")[:120]
        out["checkout_gave_url"] = bool(_json(text).get("url"))

        payload = _event(slug)
        headers = {
            "Content-Type": "application/json",
            "Stripe-Signature": _sign(payload),
        }
        code, text = _request(
            base, "POST", "/api/billing/webhook", body=payload, headers=headers,
        )
        out["webhook_status"] = code
        out["webhook_answer"] = _json(text)

        code, text = _request(
            base, "POST", "/api/billing/webhook", body=payload, headers=headers,
        )
        out["webhook_repeat"] = _json(text)

        code, text = _request(
            base, "POST", "/api/billing/webhook", body=payload,
            headers={"Content-Type": "application/json", "Stripe-Signature": "t=1,v1=deadbeef"},
        )
        out["webhook_bad_signature_status"] = code
        out["webhook_bad_signature_detail"] = _json(text).get("detail", "")

        code, text = _request(base, "GET", "/api/account", headers=auth)
        out["balance_after_webhook"] = _json(text).get("credits")

        code, page = _request(base, "GET", f"/billing/done?session_id={SID}")
        out["done_status_after_grant"] = code
        out["done_says_already"] = "уже начислена" in page

        code, page = _request(
            base, "GET", "/billing/done?session_id=cs_test_other12345678",
        )
        out["done_status_unknown"] = code
        out["done_says_not_confirmed"] = "не подтверждена" in page
    finally:
        server.stop()
    return out


def _base_env(workdir: Path) -> dict[str, str]:
    return {
        "FACTORY_ENV": "prod",
        "FACTORY_LLM_BACKEND": "mock",
        "FACTORY_ADMIN_TOKEN": "probe-admin-token",
        "FACTORY_ACCOUNTS_ENABLED": "true",
        "FACTORY_AUTH_CREDITS": "2",
        "FACTORY_WORKDIR_ROOT": str(workdir / "projects"),
        "FACTORY_CHECKPOINT_DB_PATH": str(workdir / "ckpt.sqlite3"),
        "FACTORY_GATES_DIR": str(workdir / "gates"),
    }


def _stripe_env() -> dict[str, str]:
    return {
        "FACTORY_STRIPE_SECRET_KEY": SECRET,
        "FACTORY_STRIPE_PRICE_ID": PRICE,
        "FACTORY_STRIPE_PRICE_CREDITS": "5",
        "FACTORY_STRIPE_WEBHOOK_SECRET": WEBHOOK_SECRET,
    }


def main() -> int:
    run = Path(sys.argv[1]) if len(sys.argv) > 1 else Path("/tmp/l70-live-probe")
    if run.exists():
        shutil.rmtree(run)
    run.mkdir(parents=True)

    report = {"off": _phase_off(run), "on": _phase_on(run)}
    print(json.dumps(report, ensure_ascii=False, indent=2, sort_keys=True))
    return 0


if __name__ == "__main__":
    sys.exit(main())
