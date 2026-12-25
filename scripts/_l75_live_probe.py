"""Живой прогон очереди забегов (L75) — ручной пробник, не тест.

Проверяет обещания шага на настоящем коде и настоящем `factory web`, без
имитации базы:

1. **Очередь выключена — всё как до L75.** `FACTORY_DATABASE_URL` не задан:
   `run_queue.enabled()` ложно, `put()` честно отказывает (а не делает вид,
   что забег поставлен), `claim()` возвращает `None`, а потолок процесса
   `max_parallel_projects` по-прежнему отвечает 429.
2. **Очередь включена, но базы нет — честный отказ и никакого потолка
   процесса.** С `FACTORY_DATABASE_URL` на несуществующий адрес: `enabled()`
   истинно, `connected=false` и причина без пароля, `put()` бросает
   `QueueUnavailable`, а `_enforce_global_parallelism` **не** бросает 429 —
   параллельность задаёт число воркеров, а не потолок веб-процесса.
3. **`factory worker` не врёт.** В консоли с недоступной базой команда
   завершается ненулевым кодом и не печатает пароль из URL.
4. **То же глазами владельца.** Живой `factory web`: `/api/queue` и блок
   `queue` в `/api/config`, а `POST /api/threads/run-async` отвечает 503 с
   причиной (забег не «поставлен» в несуществующую очередь).
5. **`compose.yaml` поднимает воркер** — сервис `worker` с `factory worker`.

Настоящего Postgres пробник не поднимает: он про то, что фабрика не врёт ни в
одну из сторон, а не про то, что драйвер умеет говорить с сервером (это делают
тесты `tests/test_run_queue.py` с фейковой очередью). Если в системе есть
`docker`, отдельно проверяется синтаксис `compose.yaml`.

    python scripts/_l75_live_probe.py [каталог_прогона]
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
from typing import Any

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "src"))

# Заведомо мёртвый адрес: порт 1, куда никто не слушает. Пароль — приманка.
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
    return {
        "FACTORY_ENV": "test",
        "FACTORY_LLM_BACKEND": "mock",
        "FACTORY_AUTO_APPROVE_GATES": "true",
        "FACTORY_CHECKPOINT_DB_PATH": str(workdir / "ckpt.sqlite3"),
        "FACTORY_WORKDIR_ROOT": str(workdir / "projects"),
        "FACTORY_GATES_DIR": str(workdir / "gates"),
        "FACTORY_DATABASE_URL": "",
    }


def _apply_env(env: dict[str, str]) -> None:
    for name, value in env.items():
        os.environ[name] = value
    from factory.config import clear_settings_cache

    clear_settings_cache()
    from factory.services import journal

    journal.reset()


class _Limit:
    """Настройки с потолком процесса: только то, что читает проверка потолка."""

    max_parallel_projects = 1
    checkpoint_db_path = "/tmp/l75-probe-ckpt.sqlite3"


def _limit_check(app_mod: Any) -> str:
    """Потолок процесса при 99 активных потоках: 429 или «пропущено».

    Считать настоящие активные потоки пробнику не на чем, поэтому счётчик
    подменяется на заведомо переполненный: проверяется сама ветка отказа.
    """
    from fastapi import HTTPException

    saved = app_mod._count_active_threads_all_tenants, app_mod._list_threads
    app_mod._count_active_threads_all_tenants = lambda _s: 99
    app_mod._list_threads = lambda _s: []
    try:
        app_mod._enforce_global_parallelism(_Limit(), "probe-thread")
    except HTTPException as exc:
        return f"HTTP {exc.status_code}: {str(exc.detail)[:80]}"
    finally:
        app_mod._count_active_threads_all_tenants, app_mod._list_threads = saved
    return "потолок не применён"


def _phase_off(run: Path) -> dict:
    """Фаза 1: база не задана — очередь выключена, потолок процесса работает."""
    _apply_env(_base_env(run))
    from factory.services import run_queue
    from factory.web import app as app_mod

    put_error = ""
    try:
        run_queue.put("t-off")
    except run_queue.QueueUnavailable as exc:
        put_error = str(exc)[:160]
    # Потолок процесса при выключенной очереди обязан срабатывать как раньше.
    limit = _limit_check(app_mod)
    return {
        "enabled": run_queue.enabled(),
        "status": run_queue.status(),
        "put_error": put_error,
        "claim": run_queue.claim("probe-w1"),
        "counts": run_queue.counts(),
        "limit_without_queue": limit,
    }


def _phase_dead(run: Path) -> dict:
    """Фаза 2: база включена, но недоступна — отказ и никакого потолка процесса."""
    _apply_env(_base_env(run) | {"FACTORY_DATABASE_URL": DEAD_URL})
    from factory.services import journal, run_queue
    from factory.web import app as app_mod

    put_error = ""
    try:
        run_queue.put("t-dead")
    except run_queue.QueueUnavailable as exc:
        put_error = str(exc)[:160]
    limit = _limit_check(app_mod)
    status = run_queue.status()
    return {
        "enabled": run_queue.enabled(),
        "status": status,
        "put_error": put_error,
        "claim": run_queue.claim("probe-w1"),
        "counts": run_queue.counts(),
        "workers": run_queue.workers(),
        "recent": run_queue.recent(),
        "park": run_queue.park("run-nope", gate_id="g-1"),
        "finish": run_queue.finish("run-nope"),
        "requeue": run_queue.requeue_thread("t-dead"),
        "limit_with_queue": limit,
        "password_leaked": SECRET in json.dumps(status, ensure_ascii=False),
        "journal_detail": journal.status().get("detail", "")[:120],
        "sql_shape": {
            "skip_locked": "FOR UPDATE SKIP LOCKED" in run_queue.CLAIM_SQL,
            "park_clears_slot": "status = 'waiting_gate'" in run_queue.PARK_SQL,
            "slot_statuses": list(run_queue.SLOT_STATUSES),
        },
    }


def _phase_cli(run: Path) -> dict:
    """Фаза 3: `factory worker` в консоли — честный отказ без утечки пароля."""
    workdir = run / "cli"
    workdir.mkdir(parents=True, exist_ok=True)
    env = dict(os.environ)
    env.update(_base_env(workdir))
    env["FACTORY_DATABASE_URL"] = DEAD_URL
    env["PYTHONPATH"] = str(ROOT / "src")
    proc = subprocess.run(  # noqa: S603
        [sys.executable, "-m", "factory.cli", "worker", "--once", "--json"],
        cwd=str(workdir),
        env=env,
        capture_output=True,
        text=True,
        timeout=180,
        check=False,
    )
    output = (proc.stdout or "") + (proc.stderr or "")
    return {
        "returncode": proc.returncode,
        "refused": proc.returncode != 0,
        "password_leaked": SECRET in output,
        "output": output.strip()[-400:],
    }


def _phase_http(run: Path, *, with_database: bool) -> dict:
    """Фаза 4: то же глазами владельца — `/api/queue`, `/api/config`, run-async."""
    workdir = run / ("http-queue" if with_database else "http-plain")
    workdir.mkdir(parents=True, exist_ok=True)
    env = _base_env(workdir)
    if with_database:
        env["FACTORY_DATABASE_URL"] = DEAD_URL
    port = _free_port(8810 if with_database else 8770)
    server = _Server(workdir, port, env)
    try:
        server.wait()
        code, text, seconds = _request(server.base, "GET", "/api/queue")
        result: dict = {
            "queue_status": code,
            "queue": _json(text),
            "queue_seconds": round(seconds, 3),
            "password_leaked": SECRET in text,
        }
        config_code, config_text, _ = _request(server.base, "GET", "/api/config")
        result["config_status"] = config_code
        result["config_queue"] = _json(config_text).get("queue", {})
        result["config_password_leaked"] = SECRET in config_text

        body = json.dumps(
            {"thread_id": "probe-l75", "idea": "учёт заявок для сервиса"},
            ensure_ascii=False,
        ).encode("utf-8")
        run_code, run_text, _ = _request(
            server.base,
            "POST",
            "/api/threads/run-async",
            body=body,
            headers={"Content-Type": "application/json"},
        )
        payload = _json(run_text)
        result["run_async_status"] = run_code
        result["run_async_queue"] = payload.get("queue", "")
        result["run_async_detail"] = str(payload.get("detail") or "")[:200]
        if run_code == 202 and payload.get("job_id"):
            job_code, job_text, _ = _request(server.base, "GET", f"/api/jobs/{payload['job_id']}")
            result["job_status"] = job_code
            result["job"] = {k: _json(job_text).get(k) for k in ("job_id", "status", "run_status")}
        result["run_password_leaked"] = SECRET in run_text
        return result
    finally:
        server.stop()


def _phase_compose() -> dict:
    """Фаза 5: в compose есть воркер очереди, и файл синтаксически валиден."""
    text = (ROOT / "compose.yaml").read_text(encoding="utf-8")
    result: dict = {
        "has_worker_service": "\n  worker:" in text,
        "has_worker_command": "factory\", \"worker" in text or "factory worker" in text,
        "has_database_url": "FACTORY_DATABASE_URL" in text,
        "workers_var": "FACTORY_WORKERS" in text,
    }
    docker = shutil.which("docker")
    if not docker:
        result["docker"] = "не установлен — проверка compose пропущена"
        return result
    proc = subprocess.run(  # noqa: S603
        [docker, "compose", "-f", str(ROOT / "compose.yaml"), "config", "-q"],
        cwd=str(ROOT),
        capture_output=True,
        text=True,
        timeout=120,
        check=False,
    )
    result["docker"] = "есть"
    result["compose_ok"] = proc.returncode == 0
    result["compose_stderr"] = (proc.stderr or "").strip()[:300]
    return result


def main() -> int:
    run = Path(sys.argv[1]) if len(sys.argv) > 1 else Path("/tmp/l75-live-probe")
    if run.exists():
        shutil.rmtree(run)
    run.mkdir(parents=True, exist_ok=True)
    report: dict = {"run_dir": str(run)}
    try:
        report["off"] = _phase_off(run)
        report["dead"] = _phase_dead(run)
        report["cli"] = _phase_cli(run)
        report["http_plain"] = _phase_http(run, with_database=False)
        report["http_queue"] = _phase_http(run, with_database=True)
        report["compose"] = _phase_compose()
    finally:
        # Пробник не должен оставить фабрику в «режиме базы» в текущем процессе.
        _apply_env({"FACTORY_DATABASE_URL": ""})
    print(json.dumps(report, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
