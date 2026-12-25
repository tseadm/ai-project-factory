"""Живой прогон инфраструктуры из коробки (L72) — ручной пробник, не тест.

Показывает три вещи, которые до L72 приходилось делать владельцу руками:

  * **без ключей Supabase** настоящий `factory web` честно отвечает в
    `/api/config`: `infra.configured=false` и имена недостающих переменных
    (токенов и пароля в ответе нет);
  * **с ключами (фейковыми)** конфиг показывает `configured=true`, а живой
    запрос в Supabase Management API отказывает честно — без исключения,
    с кодом и причиной (реальная сеть, токен не настоящий);
  * **полная цепочка** (заглушка Supabase + заглушка Render): деплой бэкенда
    заводит проект, отдаёт продукту `DATABASE_URL`/`SUPABASE_URL`/ключи
    переменными окружения сервиса Render, повторный деплой вторую базу не
    создаёт, а в публичный `infra.json` продукта секреты не попадают.

    python scripts/_l72_live_probe.py [каталог_прогона]

Пробник ничего не чинит и не создаёт реальных проектов: токен фейковый,
каталог — временный, `FACTORY_LLM_BACKEND=mock`.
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

FAKE_TOKEN = "sbp_probe_not_a_real_token"
FAKE_ORG = "org-probe"
REGION = "eu-central-1"


def _free_port(start: int) -> int:
    import socket

    for port in range(start, start + 40):
        with socket.socket() as sock:
            if sock.connect_ex(("127.0.0.1", port)) != 0:
                return port
    raise RuntimeError("нет свободного порта")


def _request(base: str, method: str, path: str) -> tuple[int, str]:
    req = urllib.request.Request(base + path, method=method)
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


def _base_env(workdir: Path) -> dict[str, str]:
    return {
        "FACTORY_ENV": "test",
        "FACTORY_LLM_BACKEND": "mock",
        "FACTORY_WORKDIR_ROOT": str(workdir / "projects"),
        "FACTORY_CHECKPOINT_DB_PATH": str(workdir / "ckpt.sqlite3"),
        "FACTORY_GATES_DIR": str(workdir / "gates"),
        "FACTORY_INFRA_PATH": str(workdir / "infra"),
    }


def _config_phase(run: Path, name: str, env: dict[str, str]) -> dict[str, Any]:
    """`/api/config` настоящего сервера: что видит владелец про инфраструктуру."""
    workdir = run / name
    workdir.mkdir(parents=True, exist_ok=True)
    full = _base_env(workdir)
    full.update(env)
    port = _free_port(8110 if name == "off" else 8150)
    server = _Server(workdir, port, full)
    out: dict[str, Any] = {}
    try:
        server.wait()
        code, text = _request(server.base, "GET", "/api/config")
        out["status"] = code
        body = json.loads(text)
        infra = body.get("infra") or {}
        out["infra"] = infra
        out["token_in_body"] = FAKE_TOKEN in text
    finally:
        server.stop()
    return out


# ------------------------------------------------------------------ план


def _plan_phase() -> dict[str, Any]:
    """Что фабрика требует от инфраструктуры по типу продукта."""
    from factory.agents.planner import PlanningCouncil
    from factory.domain.idea import Idea, RevenueEstimate
    from factory.services import infra_provision

    def idea(title: str, description: str, features: list[str]) -> Idea:
        return Idea(
            title=title,
            description=description,
            target_market="Малый бизнес",
            revenue_estimate_monthly_usd=RevenueEstimate(low=100, mid=500, high=2000),
            effort_estimate_days=10,
            competition_score=0.3,
            confidence=0.7,
            core_features=features,
        )

    landing = idea(
        "Лендинг кофейни «Утро»",
        "Одностраничная витрина: меню, часы работы и карта проезда",
        ["меню", "часы работы", "карта проезда"],
    )
    app = idea(
        "BarberFlow AI: автоматизация записи и напоминаний для барбершопов",
        "SaaS-платформа с онлайн-записью, напоминаниями, оплатой и базой клиентов",
        ["онлайн-запись клиентов", "напоминания в мессенджерах", "оплата онлайн"],
    )
    roles = idea(
        "BarberFlow AI: автоматизация записи и напоминаний для барбершопов",
        "SaaS-платформа с онлайн-записью, напоминаниями, оплатой и базой клиентов",
        ["онлайн-запись клиентов", "роли и права доступа: администратор, мастер"],
    )
    app_prompt = PlanningCouncil._architect_prompt(None, app, None, "", None)  # type: ignore[arg-type]
    landing_prompt = PlanningCouncil._architect_prompt(  # type: ignore[arg-type]
        None, landing, None, "", None
    )
    return {
        "landing_requirements": infra_provision.requirements(landing),
        "landing_plan_line_empty": infra_provision.plan_line(landing) == "",
        "app_requirements": infra_provision.requirements(app),
        "roles_requirements": infra_provision.requirements(roles),
        "plan_line_for_app": infra_provision.plan_line(app).strip()[:200],
        "app_prompt_has_infra": "ИНФРАСТРУКТУРА (L72)" in app_prompt,
        "landing_prompt_has_infra": "ИНФРАСТРУКТУРА (L72)" in landing_prompt,
    }


# ------------------------------------------------------- живой отказ Supabase


def _supabase_live_phase() -> dict[str, Any]:
    """Живой запрос в Supabase Management API с фейковым токеном."""
    from factory.services import infra_provision

    settings = SimpleNamespace(
        supabase_access_token=FAKE_TOKEN,
        supabase_org_id=FAKE_ORG,
        supabase_region=REGION,
        supabase_db_pass="",
        infra_path=None,
    )
    started = time.time()
    res = infra_provision.provision(settings, "probe-live", timeout=15.0)
    out: dict[str, Any] = {
        "seconds": round(time.time() - started, 2),
        "ok": res.ok,
        "status": res.status,
        "detail": res.detail[:200],
        "token_in_detail": FAKE_TOKEN in res.detail,
    }
    if res.ok:  # неожиданно: тогда честно показываем, что реально создалось
        out["project_ref"] = res.project_ref
    return out


# -------------------------------------------- полная цепочка на заглушках API


class _Resp:
    def __init__(self, status_code: int, payload: Any = None):
        self.status_code = status_code
        self._payload = payload
        self.text = json.dumps(payload) if payload is not None else ""

    def json(self) -> Any:
        if self._payload is None:
            raise ValueError("нет JSON")
        return self._payload


class _StubApi:
    """Заглушка сети: Supabase Management API + Render REST API."""

    calls: list[tuple[str, str, dict]] = []

    def __init__(self, *args, **kwargs):
        pass

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def get(self, url, params=None, headers=None):
        _StubApi.calls.append(("GET", url, params or {}))
        if url.startswith("https://api.supabase.com"):
            if url.endswith("/projects"):
                return _Resp(200, [])
            if url.endswith("/api-keys"):
                return _Resp(
                    200,
                    [
                        {"name": "anon", "api_key": "probe-anon-key"},
                        {"name": "service_role", "api_key": "probe-service-key"},
                    ],
                )
        if url.endswith("/owners"):
            return _Resp(200, [{"owner": {"id": "own-probe"}}])
        if url.endswith("/services"):
            return _Resp(200, [])
        if "/services/" in url:
            return _Resp(200, {"id": "srv-probe", "serviceDetails": {"url": "p.onrender.com"}})
        return _Resp(404, {"message": "not found"})

    def post(self, url, headers=None, json=None):
        _StubApi.calls.append(("POST", url, json or {}))
        if url.startswith("https://api.supabase.com") and url.endswith("/projects"):
            return _Resp(201, {"id": "refprobe", "name": (json or {}).get("name", "")})
        if url.endswith("/services"):
            return _Resp(201, {"id": "srv-probe", "name": (json or {}).get("name", "")})
        if url.endswith("/deploys"):
            return _Resp(201, {"id": "dep-probe"})
        return _Resp(404, {})


def _deploy_phase(run: Path) -> dict[str, Any]:
    """Деплой бэкенда: провижининг, переменные сервису, повторный деплой."""
    import httpx

    from factory.services import infra_provision
    from factory.services.deployer import Deployer

    workdir = run / "deploy"
    root = workdir / "projects"
    proj = root / "probe"
    (proj / "app").mkdir(parents=True, exist_ok=True)
    (proj / "app" / "__init__.py").write_text("", encoding="utf-8")
    (proj / "app" / "main.py").write_text(
        "from fastapi import FastAPI\n\napp = FastAPI()\n", encoding="utf-8"
    )
    (proj / "requirements.txt").write_text("fastapi\nuvicorn\n", encoding="utf-8")
    (proj / "static").mkdir(exist_ok=True)
    (proj / "static" / "index.html").write_text("<html></html>", encoding="utf-8")

    original_client = httpx.Client
    original_remote = Deployer._git_remote
    original_branch = Deployer._git_branch
    httpx.Client = _StubApi  # type: ignore[misc]
    Deployer._git_remote = staticmethod(  # type: ignore[assignment]
        lambda project_dir: "https://github.com/owner/probe.git"
    )
    Deployer._git_branch = staticmethod(lambda project_dir: "main")  # type: ignore[assignment]
    try:
        deployer = Deployer(
            workdir_root=root,
            render_api_key="rnd_probe",
            deploy_dir=workdir / "deploy-out",
            infra_path=workdir / "infra",
            supabase_access_token=FAKE_TOKEN,
            supabase_org_id=FAKE_ORG,
            supabase_region=REGION,
        )
        first = deployer.deploy("probe")
        _StubApi.calls.clear()
        second = deployer.deploy("probe")

        services = [
            c for c in _StubApi.calls if c[0] == "POST" and c[1].endswith("/services")
        ]
        sent_keys = sorted(
            item["key"] for item in (services[0][2].get("envVars") or [])
        ) if services else []
        record_text = (proj / "infra.json").read_text(encoding="utf-8")
        secrets_file = workdir / "infra" / "probe.json"
        out: dict[str, Any] = {
            "first": {
                "ok": first.ok,
                "platform": first.platform,
                "infra": first.infra,
                "log_has_no_secret": "postgresql://" not in first.log,
            },
            "second": {
                "ok": second.ok,
                "infra_status": (second.infra or {}).get("status"),
                "supabase_calls": len(
                    [c for c in _StubApi.calls if c[1].startswith("https://api.supabase.com")]
                ),
            },
            "env_vars_sent_to_render": sent_keys,
            "public_infra_json_has_secret": "postgresql://" in record_text,
            "secrets_file_mode": (
                oct(stat.S_IMODE(secrets_file.stat().st_mode)) if secrets_file.is_file() else ""
            ),
            "secrets_file_keys": sorted(
                (json.loads(secrets_file.read_text(encoding="utf-8")).get("env") or {}).keys()
            ) if secrets_file.is_file() else [],
            "plan_name": infra_provision.project_name("probe"),
        }
    finally:
        httpx.Client = original_client  # type: ignore[misc]
        Deployer._git_remote = original_remote  # type: ignore[assignment]
        Deployer._git_branch = original_branch  # type: ignore[assignment]
    return out


def main() -> int:
    run = Path(sys.argv[1]) if len(sys.argv) > 1 else Path(
        tempfile.mkdtemp(prefix="l72-live-probe-")
    )
    if run.exists():
        shutil.rmtree(run)
    run.mkdir(parents=True)

    report = {
        "config_without_keys": _config_phase(run, "off", {}),
        "config_with_keys": _config_phase(
            run,
            "on",
            {
                "FACTORY_SUPABASE_ACCESS_TOKEN": FAKE_TOKEN,
                "FACTORY_SUPABASE_ORG_ID": FAKE_ORG,
                "FACTORY_SUPABASE_REGION": REGION,
            },
        ),
        "plan": _plan_phase(),
        "supabase_live": _supabase_live_phase(),
        "deploy_stub": _deploy_phase(run),
    }
    print(json.dumps(report, ensure_ascii=False, indent=2, sort_keys=True))
    return 0


if __name__ == "__main__":
    sys.exit(main())
