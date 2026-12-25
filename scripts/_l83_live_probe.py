"""Живой прогон каркаса входа и БД (L83) — ручной пробник, не тест.

Что показывает: фабрика больше не оставляет «аккаунт» продукта в `localStorage`.
На настоящей копии продукта `data/real/projects/real-13` каркас дописывается,
поднимается **настоящий сервер** и вход проверяется живыми запросами.

Фазы:

  * **scaffold** — `ensure()` поверх копии real-13: шесть файлов каркаса,
    `fastapi` в манифесте, `check_scaffold()` без пропусков, собственные тесты
    каркаса (`tests/test_auth.py`) прогнаны в отдельном процессе — 3 passed;
  * **server** — настоящий `uvicorn app.main:app`: `/health`, регистрация (201 +
    HttpOnly-cookie), «кто я» (200), выход (cookie погашена → 401), неверный
    пароль (401), вход (200) — и в файле БД лежит `pbkdf2_sha256$…`, а не пароль;
  * **gaps** — статическая доска на `localStorage` (сам real-13): проверка
    находит все пять пропусков, верификатор даёт пять `error` и `failed`;
  * **verifier** — продукт с каркасом: находок входа нет, вердикт `passed`;
  * **provider** — продукт на готовом провайдере входа (Supabase): придирок нет;
  * **plaintext** — пароль пишут в таблицу как есть: `error` с именем файла;
  * **node** — узел верификации графа дописывает каркас **до** проверки и пишет
    это в audit-лог;
  * **real13** — честная граница: у настоящего real-13 нет ни одной строки про
    вход, поэтому `check_scaffold(real-13)` даже не применима — каркас и есть
    то, что делает продукт приложением с пользователями.

    python scripts/_l83_live_probe.py [каталог_прогона]

Пробник работает в копии продукта: оригинал real-13 не меняется, сеть наружу
не используется, токены не нужны.
"""

from __future__ import annotations

import json
import os
import shutil
import socket
import sqlite3
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from types import SimpleNamespace
from typing import Any

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "src"))

from factory.agents.verifier import IndependentVerifier  # noqa: E402
from factory.config import Settings  # noqa: E402
from factory.domain.idea import Idea, RevenueEstimate  # noqa: E402
from factory.domain.task import Task, TaskGraph  # noqa: E402
from factory.domain.verification import VerificationReport  # noqa: E402
from factory.graph import nodes as nodes_mod  # noqa: E402
from factory.graph.nodes import GraphDeps, verification_node  # noqa: E402
from factory.services.app_scaffold import (  # noqa: E402
    DB_FILE,
    ROUTES_FILE,
    SCAFFOLD_FILES,
    TEST_FILE,
    check_scaffold,
    ensure,
)
from factory.services.permissions import GateRegistry  # noqa: E402

REAL = ROOT / "data" / "real" / "projects" / "real-13"
EMAIL = "probe@example.com"
PASSWORD = "probe-secret-123"


# ------------------------------------------------------------------- хелперы


def _free_port(start: int = 8130) -> int:
    for port in range(start, start + 40):
        with socket.socket() as sock:
            if sock.connect_ex(("127.0.0.1", port)) != 0:
                return port
    raise RuntimeError("нет свободного порта")


def _copy_real(dst: Path) -> Path:
    """Копия живого продукта: пробник не имеет права менять оригинал."""
    if dst.is_dir():
        shutil.rmtree(dst)
    dst.parent.mkdir(parents=True, exist_ok=True)
    shutil.copytree(REAL, dst)
    return dst


def _idea(title: str, description: str, features: list[str]) -> Idea:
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


def _app_idea() -> Idea:
    """Приложение с аккаунтами: запись клиентов, роли и вход."""
    return _idea(
        "Запись клиентов BarberPro",
        "Приложение для барбершопа: онлайн-запись, кабинет мастера, роли и вход",
        ["онлайн-запись", "авторизация клиента", "роли мастеров", "база клиентов"],
    )


def _verifier(workdir: Path) -> IndependentVerifier:
    return IndependentVerifier(llm=None, workdir=workdir)


# -------------------------------------------------------------- 1. каркас


def _scaffold_phase(workdir: Path) -> dict[str, Any]:
    prod = _copy_real(workdir / "prop")
    result = ensure(prod, _app_idea())
    after = ensure(prod, _app_idea())
    report = check_scaffold(prod, _app_idea())
    manifest = (prod / "requirements.txt")
    proc = subprocess.run(  # noqa: S603 — свой же сгенерированный тест
        [sys.executable, "-m", "pytest", "-q", TEST_FILE],
        cwd=str(prod), capture_output=True, text=True, timeout=600,
    )
    return {
        "created": result.created,
        "wired": result.wired,
        "deps": list(result.deps),
        "second_run_created": after.created,
        "requirements_has_fastapi": manifest.is_file()
        and "fastapi==" in manifest.read_text(encoding="utf-8"),
        "report_ok": report.ok,
        "gaps": report.gaps,
        "tests_rc": proc.returncode,
        "tests_tail": (proc.stdout or "").strip().splitlines()[-1:],
        "ok": bool(
            result.created == list(SCAFFOLD_FILES)
            and result.wired is True
            and any(dep.startswith("fastapi") for dep in result.deps)
            and after.created == []
            and report.ok is True
            and proc.returncode == 0
        ),
    }


# --------------------------------------------------------- 2. живой сервер


def _server_phase(workdir: Path) -> dict[str, Any]:
    """Настоящий uvicorn: регистрация, «кто я», выход, вход по паролю."""
    import httpx

    prod = workdir / "prop"
    if not (prod / DB_FILE).is_file():
        _copy_real(prod)
        ensure(prod, _app_idea())

    db_file = workdir / "probe_auth.db"
    if db_file.exists():
        db_file.unlink()
    port = _free_port()
    env = dict(os.environ)
    env["PYTHONPATH"] = str(prod)
    env["DATABASE_URL"] = f"sqlite:///{db_file}"
    proc = subprocess.Popen(
        [
            sys.executable, "-m", "uvicorn", "app.main:app",
            "--host", "127.0.0.1", "--port", str(port), "--log-level", "warning",
        ],
        cwd=str(prod), env=env,
        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
    )
    checks: dict[str, Any] = {"port": port, "db": str(db_file)}
    try:
        client = httpx.Client(base_url=f"http://127.0.0.1:{port}", timeout=30.0)
        deadline = time.time() + 60
        healthy = False
        while time.time() < deadline:
            if proc.poll() is not None:
                raise RuntimeError("сервер упал при старте")
            try:
                healthy = client.get("/health").status_code == 200
            except Exception:  # noqa: BLE001 — сервер ещё поднимается
                healthy = False
            if healthy:
                break
            time.sleep(0.3)
        checks["health"] = healthy

        reg = client.post("/api/auth/register", json={"email": EMAIL, "password": PASSWORD})
        checks["register_code"] = reg.status_code
        checks["register_user"] = (reg.json() or {}).get("user") if reg.status_code == 201 else None
        checks["cookie_httponly"] = "httponly" in (reg.headers.get("set-cookie") or "").lower()

        me = client.get("/api/auth/me")
        checks["me_code"] = me.status_code
        body = (me.json() or {}) if me.status_code == 200 else {}
        checks["me_email"] = (body.get("user") or {}).get("email", "")

        checks["logout_code"] = client.post("/api/auth/logout").status_code
        checks["me_after_logout"] = client.get("/api/auth/me").status_code

        wrong = client.post("/api/auth/login", json={"email": EMAIL, "password": "не-тот-пароль"})
        checks["wrong_password_code"] = wrong.status_code
        wrong_code = wrong.status_code

        entered = client.post("/api/auth/login", json={"email": EMAIL, "password": PASSWORD})
        checks["login_code"] = entered.status_code
        checks["me_after_login"] = client.get("/api/auth/me").status_code
        again = client.post("/api/auth/register", json={"email": EMAIL, "password": PASSWORD})
        checks["second_register_code"] = again.status_code

        conn = sqlite3.connect(str(db_file))
        try:
            row = conn.execute("SELECT email, password_hash FROM users").fetchone()
            sessions = conn.execute("SELECT COUNT(*) FROM sessions").fetchone()[0]
        finally:
            conn.close()
        stored = row[1] if row else ""
        checks["db_email"] = row[0] if row else ""
        checks["password_is_hash"] = stored.startswith("pbkdf2_sha256$") and PASSWORD not in stored
        checks["sessions_rows"] = int(sessions)
        checks["ok"] = bool(
            checks["health"] is True
            and checks["register_code"] == 201
            and checks["cookie_httponly"] is True
            and checks["me_code"] == 200
            and checks["me_email"] == EMAIL
            and checks["logout_code"] == 200
            and checks["me_after_logout"] == 401
            and wrong_code == 401
            and checks["login_code"] == 200
            and checks["me_after_login"] == 200
            and checks["second_register_code"] == 400
            and checks["password_is_hash"] is True
            and checks["sessions_rows"] >= 1
        )
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=10)
        except subprocess.TimeoutExpired:
            proc.kill()
    return checks


# -------------------------------------------- 3. продукт на localStorage


def _gaps_phase(workdir: Path) -> dict[str, Any]:
    """real-13 как он есть: доска на localStorage — вход и БД в пропусках."""
    prod = _copy_real(workdir / "stat")
    report = check_scaffold(prod, _app_idea())
    ver = VerificationReport(project_id="stat")
    _verifier(prod)._check_auth(ver, _app_idea())
    errors = [f for f in ver.findings if f.severity == "error"]
    return {
        "has_db": report.has_db,
        "has_auth": report.has_auth,
        "gaps": report.gaps,
        "error_findings": len(errors),
        "verdict": ver.compute_verdict().verdict,
        "checks_run": ver.checks_run,
        "as_lines": report.as_lines(),
        "ok": bool(
            report.ok is False
            and len(report.gaps) == 5
            and len(errors) == 5
            and ver.compute_verdict().verdict == "failed"
            and "auth:scaffold" in ver.checks_run
        ),
    }


# ------------------------------------------------- 4. продукт с каркасом


def _verifier_phase(workdir: Path) -> dict[str, Any]:
    prod = workdir / "prop"
    if not (prod / ROUTES_FILE).is_file():
        _copy_real(prod)
        ensure(prod, _app_idea())
    report = check_scaffold(prod, _app_idea())
    ver = VerificationReport(project_id="prop")
    _verifier(prod)._check_auth(ver, _app_idea())
    return {
        "ok_flag": report.ok,
        "findings": [f.title for f in ver.findings],
        "verdict": ver.compute_verdict().verdict,
        "ok": bool(report.ok is True and ver.findings == [] and ver.verdict == "passed"),
    }


# --------------------------------------------- 5. готовый провайдер входа


def _provider_phase(workdir: Path) -> dict[str, Any]:
    prod = workdir / "saas"
    (prod / "app").mkdir(parents=True, exist_ok=True)
    (prod / "app" / "auth.py").write_text(
        "from supabase import create_client\n\n"
        "def register(email, password):\n"
        "    client = create_client(URL, KEY)\n"
        "    return client.auth.sign_up({'email': email, 'password': password})\n\n"
        "def login(email, password):\n"
        "    return create_client(URL, KEY).auth.sign_in_with_password(\n"
        "        {'email': email, 'password': password})\n",
        encoding="utf-8",
    )
    (prod / "app" / "db.py").write_text(
        "import os\n\n"
        "from supabase import create_client\n\n"
        "DATABASE_URL = os.getenv('DATABASE_URL', 'postgresql://postgres@localhost/app')\n\n\n"
        "def client():\n"
        "    return create_client(os.getenv('SUPABASE_URL', ''), os.getenv('SUPABASE_KEY', ''))\n",
        encoding="utf-8",
    )
    (prod / "tests").mkdir(parents=True, exist_ok=True)
    (prod / "tests" / "test_auth.py").write_text(
        "def test_login_and_register_go_through_the_provider():\n"
        "    assert 'register' and 'login'\n",
        encoding="utf-8",
    )
    (prod / "app" / "routes.py").write_text(
        "from fastapi import APIRouter\n\n"
        "router = APIRouter()\n\n"
        "@router.post('/api/auth/register')\n"
        "def register():\n    return {}\n",
        encoding="utf-8",
    )
    report = check_scaffold(prod, _app_idea())
    return {
        "external_auth": report.external_auth,
        "has_hash": report.has_hash,
        "has_session": report.has_session,
        "gaps": report.gaps,
        "ok": bool(report.external_auth is True and report.gaps == []),
    }


# ------------------------------------------------ 6. пароль открытым текстом


def _plaintext_phase(workdir: Path) -> dict[str, Any]:
    prod = workdir / "leak"
    if prod.is_dir():
        shutil.rmtree(prod)
    prod.mkdir(parents=True, exist_ok=True)
    ensure(prod, _app_idea())
    (prod / "app" / "legacy_users.py").write_text(
        "import sqlite3\n\n"
        "def save(email, password):\n"
        "    conn = sqlite3.connect('x.db')\n"
        "    conn.execute(\n"
        "        'INSERT INTO users (email, password) VALUES (?, ?)', (email, password))\n",
        encoding="utf-8",
    )
    report = check_scaffold(prod, _app_idea())
    ver = VerificationReport(project_id="leak")
    _verifier(prod)._check_auth(ver, _app_idea())
    plain = [f for f in ver.findings if "открытым текстом" in f.title]
    return {
        "plaintext_files": report.plaintext,
        "titles": [f.title for f in ver.findings],
        "file": plain[0].file if plain else "",
        "verdict": ver.compute_verdict().verdict,
        "ok": bool(
            report.plaintext == ["app/legacy_users.py"]
            and len(plain) == 1
            and plain[0].file == "app/legacy_users.py"
            and ver.compute_verdict().verdict == "failed"
        ),
    }


# ------------------------------------------------------- 7. узел графа


class _PassVerifier:
    """Верификатор-двойник: всегда «прошло» — проверяется только каркас."""

    def __init__(self, *args, **kwargs) -> None:
        pass

    def verify(self, *args, **kwargs) -> VerificationReport:
        return VerificationReport(project_id="p1", verdict="passed", verifier_model="stub")


def _state(idea: Idea) -> dict[str, Any]:
    task = Task(
        task_id="T1",
        title="Каркас приложения",
        description="API продукта",
        acceptance_criteria=["приложение поднимается"],
        test_spec="test -f app/main.py",
        estimated_minutes=30,
    )
    graph = TaskGraph(architecture_summary="FastAPI + SQLite", tech_stack=["python"], tasks=[task])
    return {
        "project_id": "p1",
        "shortlisted": [idea.model_dump()],
        "task_graph": graph.model_dump(),
        "project_state": {"project_id": "p1", "tasks": {"T1": {"status": "done"}}},
        "verification_attempts": 0,
    }


def _node_phase(workdir: Path) -> dict[str, Any]:
    settings = Settings(
        env="test",
        llm_backend="mock",
        gates_dir=str(workdir / "gates"),
        workdir_root=str(workdir / "projects"),
        checkpoint_db_path=str(workdir / "ckpt.sqlite3"),
    )
    settings.ensure_dirs()
    deps = GraphDeps(
        gates=GateRegistry(settings),
        llm=SimpleNamespace(settings=SimpleNamespace(provider_names=lambda: [])),
        router=None,
        reality=None,
        notion=None,
        notify=SimpleNamespace(notify_gate=lambda *a, **k: None),
        workdir_root=str(settings.workdir_root),
        verification_enabled=True,
        verifier_max_attempts=1,
        autofix_max_rounds=1,
        verifier_agents=1,
        swarm_enabled=False,
        swarm_budget_calls=0,
    )
    original = nodes_mod.IndependentVerifier
    nodes_mod.IndependentVerifier = _PassVerifier
    wd = Path(deps.workdir_root) / "p1"
    # Каталог продукта к моменту верификации уже есть: задачи выполнены.
    wd.mkdir(parents=True, exist_ok=True)
    try:
        out = verification_node(_state(_app_idea()), deps)
        out_landing = verification_node(_state(_idea(
            "Лендинг кофейни «Утро»",
            "Одностраничная витрина: меню, часы работы и карта проезда",
            ["меню", "часы работы", "карта проезда"],
        )), deps)
    finally:
        nodes_mod.IndependentVerifier = original
    return {
        "scaffold": out.get("scaffold"),
        "audit": [line for line in out.get("audit_log", []) if "L83" in line],
        "db_file_on_disk": (wd / DB_FILE).is_file(),
        "routes_file_on_disk": (wd / ROUTES_FILE).is_file(),
        "landing_created": (out_landing.get("scaffold") or {}).get("created"),
        "ok": bool(
            (out.get("scaffold") or {}).get("created") == list(SCAFFOLD_FILES)
            and (wd / DB_FILE).is_file()
            and (wd / ROUTES_FILE).is_file()
            and any("L83 каркас входа" in line for line in out.get("audit_log", []))
            and (out_landing.get("scaffold") or {}).get("created") == []
        ),
    }


# ----------------------------------------------------- 8. честная граница


def _real13_phase(workdir: Path) -> dict[str, Any]:
    """Сам real-13: ни входа, ни БД — и это не придирка, а факт."""
    plain = check_scaffold(REAL)
    as_app = check_scaffold(REAL, _app_idea())
    py_files = sorted(p.name for p in REAL.glob("*.py"))
    return {
        "applicable_without_idea": plain.applicable,
        "applicable_as_app": as_app.applicable,
        "gaps_as_app": len(as_app.gaps),
        "python_files": py_files,
        "js_uses_local_storage": "localStorage" in (REAL / "app.js").read_text(
            encoding="utf-8", errors="replace",
        ),
        "ok": bool(
            plain.applicable is False
            and as_app.applicable is True
            and len(as_app.gaps) == 5
            and py_files == []
        ),
    }


# ---------------------------------------------------------------------- сборка


def main() -> int:
    if not REAL.is_dir():
        print(json.dumps({"ok": False, "reason": f"нет продукта {REAL}"}, ensure_ascii=False))
        return 1
    workdir = Path(sys.argv[1]) if len(sys.argv) > 1 else Path(
        tempfile.mkdtemp(prefix="l83-"),
    )
    workdir.mkdir(parents=True, exist_ok=True)
    report: dict[str, Any] = {"workdir": str(workdir), "phases": {}}
    order = [
        ("scaffold", _scaffold_phase),
        ("server", _server_phase),
        ("gaps", _gaps_phase),
        ("verifier", _verifier_phase),
        ("provider", _provider_phase),
        ("plaintext", _plaintext_phase),
        ("node", _node_phase),
        ("real13", _real13_phase),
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
