"""Живой прогон автопула инфраструктуры (L89) — ручной пробник, не тест.

Что показывает: «всё включено» больше не требует ручной команды
`factory infra pool seed`. Автопул включён по умолчанию, сам дозаправляется до
целевого размера, сам возвращает в оборот слоты удалённых продуктов, а
`ensure` без токенов владельца выдаёт продукту готовый доступ.

Фазы:

  * **config** — настройки по умолчанию: `infra_pool_auto=True`,
    `infra_pool_size=4`; `FACTORY_INFRA_POOL_AUTO=0` выключает автопул,
    `FACTORY_INFRA_POOL_SIZE` меняет цель, мусорное значение отвергается;
  * **auto** — `auto_refill()`: без токенов провайдера честно молчит и в сеть не
    ходит, при выключенном флаге тоже; с токенами и подменённым провайдером
    досоздаёт ровно недостающие слоты (имя `pool-N+1`, занятые не трогает);
  * **reclaim** — слот удалённого продукта возвращается в пул, слот живого
    продукта остаётся за ним;
  * **ensure** — провайдер отказал продуктовому проекту, пул был пуст:
    `ensure()` сам наполняет пул и отдаёт продукту слот (`status="pool"`);
  * **server** — настоящий uvicorn: `GET /api/config` показывает
    `infra_pool.auto/target/need/refillable` без секретов.

    python scripts/_l89_live_probe.py [каталог_прогона]

Пробник работает в копиях: каталог `data/real` не меняется, сеть наружу не
используется, токены не нужны (провайдер подменяется двойником).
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
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "src"))

from factory.config import Settings  # noqa: E402
from factory.services import infra_pool, infra_provision  # noqa: E402
from factory.services.infra_provision import InfraResult, ensure  # noqa: E402

DB = "postgresql://u:p@db.example.test:5432/postgres"
API = "https://ref.supabase.co"
ANON = "anon-key-value"


# ------------------------------------------------------------------- хелперы


def _free_port(start: int = 8200) -> int:
    """Свободный порт для живого сервера (пробник не должен падать на занятом)."""
    import socket

    for port in range(start, start + 40):
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
            if sock.connect_ex(("127.0.0.1", port)) != 0:
                return port
    return start


def _settings(root: Path, **over: Any) -> Settings:
    """Настройки фабрики в отдельном каталоге: без токенов провайдера."""
    s = Settings(
        env="test",
        gates_dir=str(root / "gates"),
        workdir_root=str(root / "projects"),
        checkpoint_db_path=str(root / "ckpt.sqlite3"),
        infra_path=str(root / "infra"),
        **over,
    )
    s.ensure_dirs()
    return s


def _fake_provision(settings: Any, project_id: str, **kwargs: Any) -> InfraResult:
    """Двойник Supabase: у каждого проекта свой доступ и свой ref."""
    return InfraResult(
        ok=True,
        status="created",
        project_ref=f"ref-{project_id}",
        api_url=f"https://{project_id}.supabase.co",
        db_url=f"postgresql://u:p@db.{project_id}.test:5432/postgres",
        anon_key=f"anon-{project_id}",
        detail=f"проект {project_id}",
    )


def _refuse_products(settings: Any, project_id: str, **kwargs: Any) -> InfraResult:
    """Провайдер даёт слоты пула, но отказывает продуктовому проекту."""
    if project_id.startswith("pool-"):
        return _fake_provision(settings, project_id, **kwargs)
    return InfraResult(ok=False, status="refused", detail="402 payment required")


def _with_tokens(root: Path, **over: Any) -> Settings:
    return _settings(
        root,
        supabase_access_token="sbp_tok",
        supabase_org_id="org-1",
        **over,
    )


# -------------------------------------------------------------------- фазы


def _config_phase(root: Path) -> dict[str, Any]:
    """Автопул включён по умолчанию, цель — 4 свободных слота."""
    default = _settings(root)
    checks: dict[str, Any] = {
        "auto": default.infra_pool_auto,
        "size": default.infra_pool_size,
        "auto_enabled": infra_pool.auto_enabled(default),
        "target": infra_pool.target_size(default),
    }

    os.environ["FACTORY_INFRA_POOL_AUTO"] = "0"
    try:
        off = Settings(env="test", infra_path=str(root / "infra"))
    finally:
        os.environ.pop("FACTORY_INFRA_POOL_AUTO", None)
    checks["env_off"] = off.infra_pool_auto is False

    os.environ["FACTORY_INFRA_POOL_SIZE"] = "7"
    try:
        seven = Settings(env="test", infra_path=str(root / "infra"))
    finally:
        os.environ.pop("FACTORY_INFRA_POOL_SIZE", None)
    checks["env_size"] = seven.infra_pool_size

    os.environ["FACTORY_INFRA_POOL_SIZE"] = "999"
    try:
        try:
            Settings(env="test", infra_path=str(root / "infra"))
            checks["garbage_rejected"] = False
        except Exception:  # noqa: BLE001 — валидатор обязан отказать
            checks["garbage_rejected"] = True
    finally:
        os.environ.pop("FACTORY_INFRA_POOL_SIZE", None)

    checks["ok"] = bool(
        checks["auto"] is True
        and checks["size"] == 4
        and checks["auto_enabled"] is True
        and checks["target"] == 4
        and checks["env_off"] is True
        and checks["env_size"] == 7
        and checks["garbage_rejected"] is True
    )
    return checks


def _auto_phase(root: Path) -> dict[str, Any]:
    """auto_refill: честный отказ без токенов и наполнение до цели с токенами."""
    checks: dict[str, Any] = {}

    quiet = infra_pool.auto_refill(_settings(root / "no-tokens"))
    checks["no_tokens_skipped"] = quiet.get("skipped") is True
    checks["no_tokens_detail"] = quiet["detail"]
    checks["no_tokens_added"] = len(quiet["added"])

    off = infra_pool.auto_refill(_with_tokens(root / "off", infra_pool_auto=False))
    checks["off_skipped"] = off.get("skipped") is True
    checks["off_detail"] = off["detail"]

    filled = _with_tokens(root / "filled")
    with mock.patch.object(infra_provision, "provision", _fake_provision):
        result = infra_pool.auto_refill(filled)
        top_up = infra_pool.auto_refill(filled)
    stats = infra_pool.stats(filled)
    checks["filled_ok"] = result["ok"]
    checks["filled_grew"] = result.get("grew")
    checks["filled_free"] = stats["free"]
    checks["filled_total"] = stats["total"]
    checks["filled_need"] = infra_pool.need(filled)
    checks["top_up_skipped"] = top_up.get("skipped") is True
    checks["next_index"] = infra_pool.next_index(filled)
    checks["secret_free"] = DB not in json.dumps(result, ensure_ascii=False)

    checks["ok"] = bool(
        checks["no_tokens_skipped"] is True
        and "FACTORY_SUPABASE_ACCESS_TOKEN" in checks["no_tokens_detail"]
        and checks["no_tokens_added"] == 0
        and checks["off_skipped"] is True
        and "FACTORY_INFRA_POOL_AUTO" in checks["off_detail"]
        and checks["filled_ok"] is True
        and checks["filled_grew"] == 4
        and checks["filled_free"] == 4
        and checks["filled_total"] == 4
        and checks["filled_need"] == 0
        and checks["top_up_skipped"] is True
        and checks["next_index"] == 4
        and checks["secret_free"] is True
    )
    return checks


def _reclaim_phase(root: Path) -> dict[str, Any]:
    """Слот удалённого продукта вернулся, слот живого остался занятым."""
    settings = _settings(root / "reclaim")
    projects = Path(settings.workdir_root)
    projects.mkdir(parents=True, exist_ok=True)
    infra_pool.add(
        settings,
        db_url=DB,
        api_url=API,
        anon_key=ANON,
        project_ref="ref-1",
    )
    infra_pool.add(
        settings,
        db_url="postgresql://second",
        api_url="https://second.supabase.co",
        anon_key="anon-2",
        project_ref="ref-2",
    )
    infra_pool.take(settings, "dead-project")
    infra_pool.take(settings, "alive-project")
    (projects / "alive-project").mkdir(parents=True, exist_ok=True)

    before = infra_pool.stats(settings)
    result = infra_pool.reclaim(settings)
    after = infra_pool.stats(settings)

    checks: dict[str, Any] = {
        "freed": result["freed"],
        "leased_before": before["leased"],
        "leased_after": after["leased"],
        "free_after": after["free"],
        "ok": bool(
            len(result["freed"]) == 1
            and before["leased"] == 2
            and after["leased"] == 1
            and after["free"] == 1
        ),
    }
    return checks


def _ensure_phase(root: Path) -> dict[str, Any]:
    """Провайдер отказал, пул был пуст — ensure сам наполнил пул и выдал слот."""
    settings = _with_tokens(root / "ensure")
    project_dir = Path(settings.workdir_root) / "app-1"
    project_dir.mkdir(parents=True, exist_ok=True)

    with mock.patch.object(infra_provision, "provision", _refuse_products):
        result = ensure(settings, project_dir, "app-1")

    stats = infra_pool.stats(settings)
    checks: dict[str, Any] = {
        "ok_flag": result.ok,
        "status": result.status,
        "detail": result.detail,
        "pool_total": stats["total"],
        "pool_leased": stats["leased"],
        "has_db": bool(result.env_vars().get("DATABASE_URL")),
        "line": result.as_line(),
    }
    checks["ok"] = bool(
        checks["ok_flag"] is True
        and checks["status"] == "pool"
        and checks["pool_total"] == 4
        and checks["pool_leased"] == 1
        and checks["has_db"] is True
        and DB not in checks["line"]
    )
    return checks


def _server_phase(root: Path) -> dict[str, Any]:
    """Настоящий uvicorn: /api/config показывает автопул без секретов."""
    import httpx

    env = dict(os.environ)
    env.pop("FACTORY_SUPABASE_ACCESS_TOKEN", None)
    env.pop("FACTORY_SUPABASE_ORG_ID", None)
    env.update({
        "PYTHONPATH": str(ROOT / "src"),
        "FACTORY_ENV": "test",
        "FACTORY_LLM_BACKEND": "mock",
        "FACTORY_AUTO_APPROVE_GATES": "false",
        "FACTORY_WORKDIR_ROOT": str(root / "projects"),
        "FACTORY_GATES_DIR": str(root / "gates"),
        "FACTORY_CHECKPOINT_DB_PATH": str(root / "ckpt.sqlite3"),
        "FACTORY_INFRA_PATH": str(root / "infra"),
        "FACTORY_INFRA_POOL_SIZE": "2",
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

        body = client.get("/api/config").json()
        pool = body.get("infra_pool", {})
        checks["auto"] = pool.get("auto")
        checks["target"] = pool.get("target")
        checks["need"] = pool.get("need")
        checks["refillable"] = pool.get("refillable")
        checks["free"] = pool.get("free")
        checks["secret_free"] = DB not in json.dumps(body, ensure_ascii=False)
        checks["ok"] = bool(
            checks["health"] is True
            and checks["auto"] is True
            and checks["target"] == 2
            and checks["need"] == 2
            and checks["refillable"] is False
            and checks["free"] == 0
            and checks["secret_free"] is True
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
    """Короткая строка отчёта: что показали автопул, ensure и /api/config."""
    auto = report["phases"].get("auto", {})
    server = report["phases"].get("server", {})
    ensured = report["phases"].get("ensure", {}).get("status", "?")
    return (
        f"автопул: свободных слотов после дозаправки {auto.get('filled_free', '?')}, "
        f"ensure выдал {ensured}, "
        f"/api/config: auto={server.get('auto', '?')} target={server.get('target', '?')}"
    )


def main() -> int:
    workdir = Path(sys.argv[1]) if len(sys.argv) > 1 else Path(
        tempfile.mkdtemp(prefix="l89-"),
    )
    workdir.mkdir(parents=True, exist_ok=True)
    report: dict[str, Any] = {"workdir": str(workdir), "phases": {}}
    order = [
        ("config", _config_phase),
        ("auto", _auto_phase),
        ("reclaim", _reclaim_phase),
        ("ensure", _ensure_phase),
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
