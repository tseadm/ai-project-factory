"""L87: живой замер TTFV на БОЕВОМ LLM — ручной прогон, не тест.

Зачем: все числа L73/L76/L86 (TTFV, first_paint, шаги) измерены на mock-LLM,
а `first_paint` вообще детерминирован. Здесь — честный замер всей воронки
«владелец нажал старт» на настоящем провайдере (ключи из `.env.real`):

1. `POST /api/quickstart` — черновик превью пишется сразу (L86);
2. пока граф идёт (идея → макет → код → проверка), превью по тому же адресу
   перерисовывается на каждом узле (L87, `first_paint.record_step`): скрипт
   опрашивает `/preview/<id>`, считает перерисовки и читает ленту «Ход работы»;
3. как только настоящий продукт собран, тот же адрес отдаёт его (307) —
   это и есть TTFV; скрипт сверяет свой секундомер с журналом продуктовых
   метрик (`/api/product/metrics`).

Деплой наружу пробник **выключает**: L87 меряет время до продукта, а не
публикацию (это L88). Токены хостинга в отчёт не попадают — только факт,
что деплой пропущен намеренно.

Запуск (идут реальные деньги, ~$0.1 за забег):
    .venv/bin/python scripts/_l87_real_ttfv.py [каталог_прогона]
"""

from __future__ import annotations

import json
import os
import shutil
import socket
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(ROOT / "scripts"))

from _live_resume import load_env  # noqa: E402  — тот же разбор .env.real

load_env()

from factory.services import first_paint as fp  # noqa: E402

IDEA = (
    "Инвойс-генератор для фрилансеров: одна страница, где заполняешь свои "
    "реквизиты и позиции счёта, сразу видишь готовый документ и печатаешь его "
    "в PDF. Без регистрации и без сервера — всё считается в браузере, данные "
    "лежат в localStorage."
)
THREAD = "l87-ttfv"

# Цель L87: продукт виден меньше чем за 5 минут (и черновик — за секунды).
TTFV_GOAL_S = 300.0
FIRST_PAINT_GOAL_S = 5.0
# Сколько ждём забег целиком: реальный LLM с циклами QA бывает долгим.
TIMEOUT_S = 1500.0
# Как часто спрашиваем превью и статус задания.
POLL_S = 0.5


def _free_port(start: int = 8180) -> int:
    """Свободный порт для живого сервера (пробник не должен падать на занятом)."""
    for port in range(start, start + 40):
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
            if sock.connect_ex(("127.0.0.1", port)) != 0:
                return port
    return start


def _server_env(workdir: Path) -> dict[str, str]:
    """Окружение сервера: `.env.real` (боевой LLM) + свой каталог прогона.

    Деплой выключаем намеренно: L87 меряет время до продукта, а не публикацию.
    """
    env = dict(os.environ)
    env.update({
        "PYTHONPATH": str(ROOT / "src"),
        "FACTORY_WORKDIR_ROOT": str(workdir / "projects"),
        "FACTORY_CHECKPOINT_DB_PATH": str(workdir / "checkpoints.sqlite3"),
        "FACTORY_GATES_DIR": str(workdir / "gates"),
        "FACTORY_PRODUCT_EVENTS_PATH": str(workdir / "events.jsonl"),
        "FACTORY_RUN_EVENTS_PATH": str(workdir / "run_events.jsonl"),
        # Токены хостинга пустые — `qs.auto_deploy` вернёт честный `skipped`.
        "FACTORY_NETLIFY_TOKEN": "",
        "FACTORY_VERCEL_TOKEN": "",
        "FACTORY_RENDER_API_KEY": "",
    })
    return env


def _steps_now(workdir: Path) -> list[dict[str, Any]]:
    """Лента шагов из меты черновика (после сборки продукта меты уже нет)."""
    path = workdir / "first_paints" / f"{THREAD}.json"
    if not path.is_file():
        return []
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return []
    return [s for s in (data.get("steps") or []) if isinstance(s, dict)]


def _spend_now(workdir: Path) -> tuple[float, int]:
    """Расход LLM по этому потоку из накопителя рядом с проектами."""
    path = workdir / "llm_spend.json"
    if not path.is_file():
        return 0.0, 0
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return 0.0, 0
    per = (data.get("projects") or {}).get(THREAD) or {}
    return float(per.get("est_cost_usd") or 0.0), int(per.get("requests") or 0)


def _watch(client: Any, job_id: str, workdir: Path) -> dict[str, Any]:
    """Опрос превью и статуса, пока идёт забег: перерисовки, шаги, TTFV."""
    t0 = time.monotonic()
    last_page = ""
    changes = 0
    first_paint_s: float | None = None
    first_step_s: float | None = None
    product_s: float | None = None
    product_entry = ""
    steps_seen: list[dict[str, Any]] = []
    job: dict[str, Any] = {}
    ticks = 0
    while time.monotonic() - t0 < TIMEOUT_S:
        elapsed = round(time.monotonic() - t0, 2)
        ticks += 1
        page = client.get(f"/preview/{THREAD}", follow_redirects=False)
        if page.status_code == 200 and fp.is_draft(page.text):
            if first_paint_s is None:
                first_paint_s = elapsed
                print(f"[{elapsed:7.2f}s] черновик превью открыт", flush=True)
            if page.text != last_page:
                changes += 1
                last_page = page.text
                steps = _steps_now(workdir)
                if steps and first_step_s is None:
                    first_step_s = elapsed
                if steps:
                    steps_seen = steps
                print(
                    f"[{elapsed:7.2f}s] черновик перерисован #{changes}: "
                    f"шагов {len(steps)} "
                    f"({', '.join(str(s.get('title') or s.get('node')) for s in steps)})",
                    flush=True,
                )
        elif page.status_code in (301, 302, 307, 308) and product_s is None:
            product_s = elapsed
            product_entry = page.headers.get("location", "")
            print(
                f"[{elapsed:7.2f}s] продукт собран: {product_entry} "
                f"(черновик уступил место)",
                flush=True,
            )
        try:
            job = client.get(f"/api/jobs/{job_id}").json()
        except Exception:  # noqa: BLE001 — сервер ещё отвечает не всё
            job = {}
        if str(job.get("status") or "") in ("done", "error"):
            break
        time.sleep(POLL_S)
    return {
        "elapsed_s": round(time.monotonic() - t0, 2),
        "ticks": ticks,
        "first_paint_s": first_paint_s,
        "first_step_s": first_step_s,
        "product_s": product_s,
        "product_entry": product_entry,
        "draft_changes": changes,
        "steps_seen": [
            {
                "node": s.get("node"),
                "title": s.get("title"),
                "detail": s.get("detail"),
                "progress": s.get("progress"),
            }
            for s in steps_seen
        ],
        "job_status": job.get("status"),
    }


def run(workdir: Path) -> dict[str, Any]:
    """Настоящий uvicorn: quickstart на боевом LLM → черновик → продукт → TTFV."""
    import httpx

    if workdir.is_dir():
        shutil.rmtree(workdir)
    (workdir / "projects").mkdir(parents=True, exist_ok=True)
    port = _free_port()
    proc = subprocess.Popen(
        [
            sys.executable, "-m", "uvicorn", "factory.web.app:app",
            "--host", "127.0.0.1", "--port", str(port), "--log-level", "warning",
        ],
        cwd=str(ROOT), env=_server_env(workdir),
        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
    )
    checks: dict[str, Any] = {
        "workdir": str(workdir),
        "port": port,
        "thread": THREAD,
        "idea": IDEA,
        "llm_backend": os.environ.get("FACTORY_LLM_BACKEND", ""),
        "deploy_disabled_on_purpose": True,
    }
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

        t0 = time.monotonic()
        started = client.post(
            "/api/quickstart", json={"idea": IDEA, "thread_id": THREAD},
        )
        checks["quickstart_code"] = started.status_code
        body = started.json() if started.status_code == 202 else {}
        checks["draft_flag"] = body.get("draft")
        checks["preview_url"] = body.get("preview_url", "")
        job_id = str(body.get("job_id") or "")
        checks["job_id"] = job_id

        watch = _watch(client, job_id, workdir) if job_id else {}
        checks.update(watch)
        # Первый настоящий «вход» превью (L69) — макет ещё до конца забега.
        checks["first_entry_s"] = watch.get("product_s")
        checks["wall_clock_s"] = round(time.monotonic() - t0, 2)

        status = client.get(f"/api/quickstart/{THREAD}").json()
        checks["status_ready"] = status.get("ready")
        checks["status_draft"] = status.get("draft")
        checks["status_entry"] = status.get("entry")

        metrics = client.get("/api/product/metrics").json()
        ttfv = metrics.get("ttfv") or {}
        paint = metrics.get("first_paint") or {}
        checks["metric_ttfv"] = ttfv
        checks["metric_first_paint"] = paint

        cost, calls = _spend_now(workdir)
        checks["spend_usd"] = round(cost, 4)
        checks["llm_calls"] = calls

        checks["ok"] = bool(
            checks["health"] is True
            and checks["quickstart_code"] == 202
            and checks["draft_flag"] is True
            and checks.get("first_paint_s") is not None
            and float(checks["first_paint_s"]) <= FIRST_PAINT_GOAL_S
            and checks.get("first_step_s") is not None
            and int(checks.get("draft_changes") or 0) >= 2
            and len(checks.get("steps_seen") or []) >= 2
            and checks.get("product_s") is not None
            and float(checks["product_s"]) <= TTFV_GOAL_S
            and checks["status_ready"] is True
            and bool(ttfv.get("available"))
            and float(ttfv.get("median_s") or 0.0) <= TTFV_GOAL_S
        )
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=10)
        except subprocess.TimeoutExpired:
            proc.kill()
    return checks


def main() -> int:
    workdir = Path(sys.argv[1]) if len(sys.argv) > 1 else ROOT / "data" / "real" / "l87"
    try:
        report = run(workdir)
    except KeyboardInterrupt:
        print(json.dumps({"ok": False, "reason": "прервано владельцем"}, ensure_ascii=False))
        return 130
    except Exception as exc:  # noqa: BLE001 — пробник обязан дойти до отчёта
        print(json.dumps(
            {"ok": False, "error": f"{type(exc).__name__}: {exc}"[:400]}, ensure_ascii=False,
        ))
        return 1
    print(json.dumps(report, ensure_ascii=False, indent=2))
    return 0 if report.get("ok") else 1


if __name__ == "__main__":
    sys.exit(main())
