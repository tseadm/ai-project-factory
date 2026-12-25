"""Живой прогон пула инфраструктуры (L77) — ручной пробник, не тест.

Показывает то, чего до L77 не было: **продукт получает базу и ключи без
токенов владельца**. Пять фаз, все на настоящих процессах и файлах:

  * **cli** — `factory infra pool status|add|seed|release` в отдельном
    процессе: пустой пул честно говорит «свободных слотов нет», `add` кладёт
    доступ в файл 0600, `seed` без токенов отказывает с именами переменных;
  * **faststart** — `infra_provision.ensure` без токенов: продукт получает
    `DATABASE_URL`/`SUPABASE_URL`/ключи из пула (`status="pool"`), повторный
    вызов берёт тот же слот (`status="ready"`), публичный `infra.json` секретов
    не содержит;
  * **concurrency** — два процесса одновременно тянут слот из пула из одного
    слота: лок `pool.lock` отдаёт его ровно одному (иначе один доступ уехал бы
    двум продуктам);
  * **config** — настоящий `factory web`: `/api/config` показывает числа пула
    и ни одной строки подключения;
  * **spa** — в SPA есть строка «Infra pool», и она английская.

    python scripts/_l77_live_probe.py [каталог_прогона]

Пробник ничего не создаёт во внешних сервисах: доступы фейковые, каталог
временный, токенов провайдера нет.
"""

from __future__ import annotations

import json
import os
import shutil
import stat
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request
from pathlib import Path
from types import SimpleNamespace
from typing import Any

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "src"))

DB = "postgresql://probe:probe@db.probe.test:5432/postgres"
API = "https://probe-ref.supabase.co"
ANON = "anon-probe-value"


def _free_port(start: int) -> int:
    import socket

    for port in range(start, start + 40):
        with socket.socket() as sock:
            if sock.connect_ex(("127.0.0.1", port)) != 0:
                return port
    raise RuntimeError("нет свободного порта")


def _request(base: str, path: str) -> tuple[int, str]:
    req = urllib.request.Request(base + path, method="GET")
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


def _env(workdir: Path, *, tokens: bool = False) -> dict[str, str]:
    """Окружение прогона: свой каталог секретов и никаких чужих переменных."""
    env = dict(os.environ)
    env.update(
        {
            "FACTORY_ENV": "test",
            "FACTORY_LLM_BACKEND": "mock",
            "FACTORY_WORKDIR_ROOT": str(workdir / "projects"),
            "FACTORY_CHECKPOINT_DB_PATH": str(workdir / "ckpt.sqlite3"),
            "FACTORY_GATES_DIR": str(workdir / "gates"),
            "FACTORY_INFRA_PATH": str(workdir / "infra"),
            "PYTHONPATH": str(ROOT / "src"),
        }
    )
    if tokens:
        env["FACTORY_SUPABASE_ACCESS_TOKEN"] = "sbp_probe_not_a_real_token"
        env["FACTORY_SUPABASE_ORG_ID"] = "org-probe"
    else:
        env.pop("FACTORY_SUPABASE_ACCESS_TOKEN", None)
        env.pop("FACTORY_SUPABASE_ORG_ID", None)
    return env


def _cli(workdir: Path, args: list[str], *, tokens: bool = False) -> dict[str, Any]:
    """Запустить настоящий CLI отдельным процессом."""
    proc = subprocess.run(  # noqa: S603 — свои же аргументы
        [sys.executable, "-m", "factory.cli", *args],
        cwd=str(workdir),
        env=_env(workdir, tokens=tokens),
        capture_output=True,
        text=True,
        timeout=120,
        check=False,
    )
    return {
        "args": " ".join(args),
        "code": proc.returncode,
        "out": (proc.stdout or "").strip()[-400:],
        "err": (proc.stderr or "").strip()[-200:],
    }


# ------------------------------------------------------------------- фазы


def _cli_phase(run: Path) -> dict[str, Any]:
    """Фаза 1: `factory infra pool …` — глазами владельца."""
    workdir = run / "cli"
    workdir.mkdir(parents=True, exist_ok=True)
    empty = _cli(workdir, ["infra", "pool", "status", "--json"])
    empty_view = json.loads(empty["out"]) if empty["code"] == 0 else {}
    added = _cli(
        workdir,
        ["infra", "pool", "add", "--db-url", DB, "--api-url", API, "--anon-key", ANON,
         "--ref", "ref-probe-1"],
    )
    full = _cli(workdir, ["infra", "pool", "status", "--json"])
    full_view = json.loads(full["out"]) if full["code"] == 0 else {}
    pool_file = workdir / "infra" / "pool.json"
    seed = _cli(workdir, ["infra", "pool", "seed", "--count", "2", "--json"])
    seed_view = json.loads(seed["out"]) if seed["code"] == 0 else {}
    released = _cli(workdir, ["infra", "pool", "release", "--project", "proj-нет"])
    return {
        "empty_status_free": empty_view.get("free"),
        "empty_status_enabled": empty_view.get("enabled"),
        "add_code": added["code"],
        "filled_free": full_view.get("free"),
        "filled_total": full_view.get("total"),
        "status_output_has_db_url": DB in full["out"],
        "pool_file_exists": pool_file.is_file(),
        "pool_file_mode": (
            oct(stat.S_IMODE(pool_file.stat().st_mode)) if pool_file.is_file() else ""
        ),
        "seed_ok_without_tokens": seed_view.get("ok"),
        "seed_detail": seed_view.get("detail", ""),
        "release_unknown_project_code": released["code"],
    }


def _faststart_phase(run: Path) -> dict[str, Any]:
    """Фаза 2: продукт-приложение получает доступ из пула без токенов."""
    from factory.services import infra_provision, infra_pool
    from factory.services.infra_pool import add, take

    workdir = run / "faststart"
    workdir.mkdir(parents=True, exist_ok=True)
    project_dir = workdir / "projects" / "probe-app"
    project_dir.mkdir(parents=True, exist_ok=True)
    settings = SimpleNamespace(
        infra_path=workdir / "infra",
        supabase_access_token="",
        supabase_org_id="",
        supabase_region="eu-central-1",
        supabase_db_pass="",
    )
    slot = add(
        settings,
        db_url=DB,
        api_url=API,
        anon_key=ANON,
        service_key="service-probe-value",
        project_ref="ref-probe-1",
    )
    if slot is None:
        raise RuntimeError("слот не добавлен в пул")

    first = infra_provision.ensure(settings, project_dir, "probe-app")
    second = infra_provision.ensure(settings, project_dir, "probe-app")
    other = take(settings, "probe-app-2")
    record_text = (project_dir / "infra.json").read_text(encoding="utf-8")
    secrets_file = workdir / "infra" / "probe-app.json"
    return {
        "first": {
            "ok": first.ok,
            "status": first.status,
            "line": first.as_line(),
            "env": sorted(first.env_vars()),
            "line_has_secret": "postgresql://" in first.as_line(),
        },
        "second": {"ok": second.ok, "status": second.status},
        "pool_after": infra_pool.stats(settings),
        "second_project_gets_nothing": other is None,
        "public_record_has_secret": "postgresql://" in record_text,
        "public_record_slot_id": json.loads(record_text).get("slot_id", ""),
        "secrets_file_mode": (
            oct(stat.S_IMODE(secrets_file.stat().st_mode)) if secrets_file.is_file() else ""
        ),
        "secrets_env_keys": sorted(
            (json.loads(secrets_file.read_text(encoding="utf-8")).get("env") or {}).keys()
        )
        if secrets_file.is_file()
        else [],
    }


_TAKE_CODE = """
import json, sys
from pathlib import Path
from types import SimpleNamespace
sys.path.insert(0, sys.argv[1])
from factory.services import infra_pool

settings = SimpleNamespace(infra_path=Path(sys.argv[2]))
slot = infra_pool.take(settings, sys.argv[3])
print(json.dumps({"slot": slot.slot_id if slot else ""}, ensure_ascii=False))
"""


def _concurrency_phase(run: Path) -> dict[str, Any]:
    """Фаза 3: два процесса тянут один слот — он достаётся ровно одному."""
    from factory.services.infra_pool import add

    workdir = run / "concurrency"
    workdir.mkdir(parents=True, exist_ok=True)
    settings = SimpleNamespace(infra_path=workdir / "infra")
    add(settings, db_url=DB, api_url=API, project_ref="ref-probe-1")

    script = workdir / "take.py"
    script.write_text(_TAKE_CODE, encoding="utf-8")
    procs = [
        subprocess.Popen(  # noqa: S603 — свой же скрипт
            [sys.executable, str(script), str(ROOT / "src"), str(workdir / "infra"), name],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        for name in ("proj-a", "proj-b")
    ]
    got: list[str] = []
    for proc in procs:
        out, _err = proc.communicate(timeout=120)
        line = (out or "").strip().splitlines()[-1] if (out or "").strip() else "{}"
        got.append(json.loads(line).get("slot", ""))
    taken = [slot for slot in got if slot]
    return {
        "results": got,
        "slots_handed_out": len(taken),
        "one_winner": len(taken) == 1,
    }


def _config_phase(run: Path) -> dict[str, Any]:
    """Фаза 4: настоящий `factory web` показывает пул, но не его секреты."""
    from factory.services.infra_pool import add

    workdir = run / "config"
    workdir.mkdir(parents=True, exist_ok=True)
    settings = SimpleNamespace(infra_path=workdir / "infra")
    add(settings, db_url=DB, api_url=API, anon_key=ANON, project_ref="ref-probe-1")

    port = _free_port(8477)
    server = _Server(workdir, port, _env(workdir))
    try:
        server.wait()
        code, text = _request(server.base, "/api/config")
    finally:
        server.stop()
    body = json.loads(text) if code == 200 else {}
    pool = body.get("infra_pool") or {}
    return {
        "code": code,
        "pool": {
            "total": pool.get("total"),
            "free": pool.get("free"),
            "leased": pool.get("leased"),
            "enabled": pool.get("enabled"),
        },
        "body_has_db_url": DB in text,
        "body_has_anon_key": ANON in text,
    }


def _spa_phase() -> dict[str, Any]:
    """Фаза 5: строка про пул есть в SPA и она английская."""
    html = (ROOT / "src" / "factory" / "web" / "static" / "index.html").read_text(
        encoding="utf-8"
    )
    line = ""
    for candidate in html.splitlines():
        if '"Infra pool"' in candidate:
            line = candidate.strip()
            break
    return {
        "has_infra_pool_line": bool(line),
        "reads_config_field": "c.infra_pool" in html,
        "line_is_english": bool(line) and line.isascii(),
    }


def main() -> int:
    run = Path(sys.argv[1]) if len(sys.argv) > 1 else Path(
        tempfile.mkdtemp(prefix="l77-live-probe-")
    )
    if run.exists():
        shutil.rmtree(run)
    run.mkdir(parents=True)

    report = {
        "cli": _cli_phase(run),
        "faststart": _faststart_phase(run),
        "concurrency": _concurrency_phase(run),
        "config": _config_phase(run),
        "spa": _spa_phase(),
    }
    print(json.dumps(report, ensure_ascii=False, indent=2, sort_keys=True))
    return 0


if __name__ == "__main__":
    sys.exit(main())
