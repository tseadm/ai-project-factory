"""Живой прогон публичного инстанса (L74) — ручной пробник, не тест.

Проверяет два обещания шага на настоящем коде и настоящем `factory web`, без
всякой имитации базы:

1. **По умолчанию всё как раньше.** `FACTORY_DATABASE_URL` не задан — журналы
   лежат файлами в `data/`, аккаунт заводится, продуктовые события пишутся в
   JSONL, `/api/config` честно говорит `"journal": {"backend": "file"}`.
2. **Включённая, но недоступная база — честный отказ, а не тихая запись в
   локальный файл.** С `FACTORY_DATABASE_URL` на несуществующий адрес:
   `write()` возвращает `False`, чтение бросает `JournalUnavailable`,
   локальная копия не появляется, `/api/config` показывает
   `connected=false` и причину, пароль из URL не светится ни в конфиге, ни в
   причине, а вход по ссылке отвечает 500 вместо «ссылка отправлена».

Настоящего Postgres пробник не поднимает: он не про то, что драйвер умеет
говорить с сервером (это делают тесты с фейковым `psycopg`), а про то, что
фабрика **не врёт** ни в одну из сторон. Если в системе есть `docker`, отдельно
проверяется, что `compose.yaml` синтаксически валиден.

    python scripts/_l74_live_probe.py [каталог_прогона]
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
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "src"))

# Заведомо мёртвый адрес: порт 1, куда никто не слушает. Пароль — приманка:
# если он всплывёт в ответе или в причине отказа, пробник это напечатает.
DEAD_URL = "postgresql://factory:probe-pw-never-logged@127.0.0.1:1/factory"
SECRET = "probe-pw-never-logged"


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
) -> tuple[int, str, float]:
    """HTTP-запрос без исключений: код, текст и время ответа в секундах."""
    req = urllib.request.Request(base + path, data=body, method=method)
    for name, value in (headers or {}).items():
        req.add_header(name, value)
    started = time.monotonic()
    try:
        with urllib.request.urlopen(req, timeout=30) as resp:  # noqa: S310
            return resp.status, resp.read().decode("utf-8", "replace"), time.monotonic() - started
    except urllib.error.HTTPError as err:
        text = err.read().decode("utf-8", "replace")
        return err.code, text, time.monotonic() - started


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
            try:
                with urllib.request.urlopen(self.base + "/api/health", timeout=2) as resp:  # noqa: S310
                    if resp.status == 200:
                        return
            except Exception:  # noqa: BLE001 — сервер ещё поднимается
                time.sleep(0.3)
        raise RuntimeError("сервер не поднялся")

    def stop(self) -> None:
        try:
            self.proc.terminate()
            self.proc.wait(timeout=10)
        except Exception:  # noqa: BLE001
            self.proc.kill()


def _base_env(workdir: Path) -> dict[str, str]:
    """Окружение прогона: mock-LLM, временные каталоги, никаких чужих ключей."""
    env = {
        "FACTORY_ENV": "test",
        "FACTORY_LLM_BACKEND": "mock",
        "FACTORY_AUTO_APPROVE_GATES": "true",
        "FACTORY_CHECKPOINT_DB_PATH": str(workdir / "ckpt.sqlite3"),
        "FACTORY_WORKDIR_ROOT": str(workdir / "projects"),
        "FACTORY_GATES_DIR": str(workdir / "gates"),
        "FACTORY_DATABASE_URL": "",
    }
    for name in ("FACTORY_TENANT_API_KEYS", "FACTORY_ADMIN_TOKEN"):
        if name in os.environ:
            env[name] = os.environ[name]
    return env


def _apply_env(env: dict[str, str]) -> None:
    for name, value in env.items():
        os.environ[name] = value
    from factory.config import clear_settings_cache

    clear_settings_cache()
    from factory.services import journal

    journal.reset()


def _phase_files(run: Path) -> dict:
    """Фаза 1: база не задана — журналы лежат файлами, ровно как до L74."""
    env = _base_env(run)
    _apply_env(env)
    from factory.services import journal, product_metrics
    from factory.services.accounts import AccountStore

    status = journal.status()
    store = AccountStore(run / "accounts.json")
    account = store.ensure("Probe@Example.com", credits=3)
    metrics_path = run / "product_events.jsonl"

    class _S:
        product_events_path = metrics_path

    settings = _S()
    recorded = [
        product_metrics.record_run_started(settings, "p-l74", account="probe"),
        product_metrics.record_released(settings, "p-l74", account="probe"),
    ]
    return {
        "journal_status": status,
        "account": getattr(account, "slug", ""),
        "accounts_file": (run / "accounts.json").is_file(),
        "accounts_read_back": store.get(getattr(account, "slug", "") or "нет") is not None,
        "metrics_recorded": recorded,
        "events_file": metrics_path.is_file(),
        "events_read": [e.kind for e in product_metrics.load(settings)],
    }


def _phase_postgres(run: Path) -> dict:
    """Фаза 2: база включена, но недоступна — честный отказ во всех журналах."""
    _apply_env(_base_env(run) | {"FACTORY_DATABASE_URL": DEAD_URL})
    from factory.services import journal, product_metrics
    from factory.services.accounts import AccountStore
    from factory.services.sentlog import LedgerError, SentLedger

    status = journal.status()
    path = run / "pg-only.json"
    write_ok = journal.write(journal.ACCOUNTS, path, {"accounts": {}})

    read_error = ""
    try:
        journal.read(journal.ACCOUNTS, path)
    except journal.JournalUnavailable as exc:
        read_error = str(exc)[:120]

    store_error = ""
    try:
        AccountStore(run / "accounts-pg.json").ensure("probe2@example.com", credits=1)
    except journal.JournalUnavailable as exc:
        store_error = str(exc)[:120]

    ledger_error = ""
    try:
        SentLedger(run / "outreach_sent.json").record("owner@shop.ru", subject="привет")
    except LedgerError as exc:
        ledger_error = str(exc)[:120]

    class _S:
        product_events_path = run / "events-pg.jsonl"

    return {
        "journal_status": status,
        "write_ok": write_ok,
        "local_file_created": path.exists(),
        "read_error": read_error,
        "store_error": store_error,
        "ledger_error": ledger_error,
        "metrics_recorded": product_metrics.record_run_started(_S(), "p-l74"),
        "metrics_read": [e.kind for e in product_metrics.load(_S())],
        "password_leaked": SECRET in json.dumps(status, ensure_ascii=False),
        "cooldown_seconds": journal.RECONNECT_COOLDOWN_SECONDS,
    }


def _phase_http(run: Path, *, with_database: bool) -> dict:
    """Фаза 3: то же самое глазами владельца — через `/api/config` живого сервера."""
    workdir = run / ("http-pg" if with_database else "http-files")
    workdir.mkdir(parents=True, exist_ok=True)
    env = _base_env(workdir)
    env["FACTORY_ACCOUNTS_ENABLED"] = "true"
    if with_database:
        env["FACTORY_DATABASE_URL"] = DEAD_URL
    port = _free_port(8730 if with_database else 8690)
    server = _Server(workdir, port, env)
    try:
        server.wait()
        code, text, _ = _request(server.base, "GET", "/api/config")
        body = _json(text)
        result = {
            "config_status": code,
            "journal": body.get("journal", {}),
            "password_leaked": SECRET in text,
        }
        if with_database:
            # Второй запрос: недоступную базу не долбим — ответ обязан быть быстрым.
            code2, _text2, seconds = _request(server.base, "GET", "/api/config")
            result["second_config_status"] = code2
            result["second_config_seconds"] = round(seconds, 3)
            # Вход по ссылке: журнал аккаунтов не читается — врать «ссылка отправлена» нельзя.
            login_code, login_text, _ = _request(
                server.base,
                "POST",
                "/api/auth/login",
                body=json.dumps({"email": "probe@example.com"}).encode("utf-8"),
                headers={"Content-Type": "application/json"},
            )
            result["login_status"] = login_code
            result["login_detail"] = login_text[:200]
        return result
    finally:
        server.stop()


def _phase_compose() -> dict:
    """Фаза 4: `compose.yaml` синтаксически валиден (если в системе есть docker)."""
    docker = shutil.which("docker")
    if not docker:
        return {"docker": "не установлен — проверка compose пропущена"}
    proc = subprocess.run(  # noqa: S603
        [docker, "compose", "-f", str(ROOT / "compose.yaml"), "config", "-q"],
        cwd=str(ROOT),
        capture_output=True,
        text=True,
        timeout=120,
        check=False,
    )
    return {
        "docker": "есть",
        "returncode": proc.returncode,
        "ok": proc.returncode == 0,
        "stderr": (proc.stderr or "").strip()[:300],
    }


def main() -> int:
    run = Path(sys.argv[1]) if len(sys.argv) > 1 else Path("/tmp/l74-live-probe")
    if run.exists():
        shutil.rmtree(run)
    run.mkdir(parents=True, exist_ok=True)
    report: dict = {"run_dir": str(run)}
    try:
        report["files"] = _phase_files(run)
        report["postgres"] = _phase_postgres(run)
        report["http_files"] = _phase_http(run, with_database=False)
        report["http_postgres"] = _phase_http(run, with_database=True)
        report["compose"] = _phase_compose()
    finally:
        # Пробник не должен оставить фабрику в «режиме базы» в текущем процессе.
        _apply_env({"FACTORY_DATABASE_URL": ""})
    print(json.dumps(report, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
