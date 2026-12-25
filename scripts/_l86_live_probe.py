"""Живой прогон первого пикселя (L86) — ручной пробник, не тест.

Что показывает: владелец нажал «собрать» — и по адресу превью уже есть его
слова, а не тишина. Пока граф идёт от идеи до макета и кода (минуты), по тому
же адресу показывается черновик-обещание; настоящий продукт всегда главнее, а
обещание снимается, когда продукт собран.

Фазы:

  * **draft** — `write_draft()` по словам идеи: страница появляется за
    миллисекунды, лежит в `first_paints/` рядом с `projects/` (не внутри
    каталога продукта), помечена `factory:first-paint`, содержит заголовок из
    первой фразы, саму идею, лестницу шагов, `noindex` и `meta refresh`;
  * **view** — что показывать по адресу превью: до черновика — ничего,
    после — черновик, при появлении настоящего продукта — продукт (черновик
    не перебивает его даже файлом на диске);
  * **retire** — обещание снимается: `retire_draft()` удаляет файл черновика
    и не трогает страницы продукта;
  * **stale** — устаревший черновик (`STALE_SECONDS`) не отдаётся: вместо
    вечного «сейчас обновится» — честное «ещё не собрано»;
  * **checks** — черновик не попадает в проверки продукта: `check_mobile()`
    на каталоге продукта видит только страницы продукта, даже когда черновик
    уже записан;
  * **metrics** — замер честный: `record_first_paint()` пишет отдельный вид
    события, `first_paint()` считает медиану и хвост, TTFV остаётся временем
    до настоящего продукта, `as_lines()` печатает оба числа;
  * **server** — настоящий uvicorn: `POST /api/quickstart` (mock-LLM) отвечает
    202 с `draft: true`, `GET /preview/<id>` открывает черновик (200, метка),
    `/api/quickstart/<id>` различает `draft` и `ready`, а
    `/api/product/metrics` показывает замер первого пикселя; как только
    продукт собран — тот же адрес отдаёт 307 на его страницу.

    python scripts/_l86_live_probe.py [каталог_прогона]

Пробник работает в копиях: каталог `data/real` не меняется, сеть наружу не
используется, токены не нужны.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "src"))

from factory.config import Settings  # noqa: E402
from factory.services import first_paint as fp  # noqa: E402
from factory.services import product_metrics as pm  # noqa: E402
from factory.services import quickstart as qs  # noqa: E402
from factory.services.mobile_layout import check_mobile  # noqa: E402

REAL = ROOT / "data" / "real" / "projects" / "real-13"
IDEA = "Страница записи для барбершопа. Три мастера, онлайн-запись и напоминания."
SECOND_IDEA = "Кофейная подписка. Три тарифа и форма заявки."


# ------------------------------------------------------------------- хелперы


def _free_port(start: int = 8170) -> int:
    """Свободный порт для живого сервера (пробник не должен падать на занятом)."""
    import socket

    for port in range(start, start + 40):
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
            if sock.connect_ex(("127.0.0.1", port)) != 0:
                return port
    return start


def _copy_real(dst: Path) -> Path:
    """Копия живого продукта: пробник не имеет права менять оригинал."""
    if dst.is_dir():
        shutil.rmtree(dst)
    dst.parent.mkdir(parents=True, exist_ok=True)
    shutil.copytree(REAL, dst)
    return dst


def _settings(root: Path) -> Settings:
    s = Settings(
        env="test",
        gates_dir=str(root / "gates"),
        workdir_root=str(root / "projects"),
        checkpoint_db_path=str(root / "ckpt.sqlite3"),
        product_events_path=str(root / "events.jsonl"),
        accounts_path=str(root / "accounts.json"),
        billing_path=str(root / "billing.json"),
    )
    s.ensure_dirs()
    return s


# ------------------------------------------------------- 1. черновик за слова


def _draft_phase(workdir: Path) -> dict[str, Any]:
    root = workdir / "draft"
    projects = root / "projects"
    t0 = time.monotonic()
    path = fp.write_draft(projects, "qs-probe1", IDEA)
    elapsed_ms = round((time.monotonic() - t0) * 1000, 2)
    page = fp.read_draft(projects, "qs-probe1")
    return {
        "path": str(path) if path else "",
        "write_ms": elapsed_ms,
        "outside_the_product_dir": bool(path) and path.parent != projects / "qs-probe1",
        "product_dir_not_created": not (projects / "qs-probe1").exists(),
        "size_bytes": len(page.encode("utf-8")),
        "is_draft": fp.is_draft(page),
        "headline": fp.headline(IDEA),
        "title_in_page": fp.headline(IDEA) in page,
        "idea_in_page": "Три мастера" in page,
        "marked_noindex": "noindex" in page,
        "refreshes_itself": f'content="{fp.REFRESH_SECONDS}"' in page,
        "viewport_for_phone": 'name="viewport"' in page,
        "ok": bool(
            path is not None
            and path.is_file()
            and path.parent != projects / "qs-probe1"
            and not (projects / "qs-probe1").exists()
            and fp.is_draft(page)
            and fp.headline(IDEA) in page
            and "Три мастера" in page
            and "noindex" in page
            and f'content="{fp.REFRESH_SECONDS}"' in page
        ),
    }


# ------------------------------------------------- 2. что показывать в превью


def _view_phase(workdir: Path) -> dict[str, Any]:
    root = workdir / "view"
    projects = root / "projects"
    before = qs.preview_view(projects, "qs-probe1")
    fp.write_draft(projects, "qs-probe1", IDEA)
    with_draft = qs.preview_view(projects, "qs-probe1")

    product = projects / "qs-probe1"
    product.mkdir(parents=True, exist_ok=True)
    (product / "index.html").write_text(
        "<!DOCTYPE html><html lang=\"ru\"><body><h1>Настоящий продукт</h1></body></html>",
        encoding="utf-8",
    )
    with_product = qs.preview_view(projects, "qs-probe1")
    return {
        "before": before,
        "with_draft": with_draft,
        "with_product": with_product,
        "draft_file_still_there": fp.has_draft(projects, "qs-probe1"),
        "ok": bool(
            before["kind"] == "none"
            and with_draft["kind"] == "draft"
            and with_draft["url"] == "/preview/qs-probe1/"
            and with_product["kind"] == "product"
            and with_product["entry"] == "index.html"
        ),
    }


# ----------------------------------------------------- 3. обещание снимается


def _retire_phase(workdir: Path) -> dict[str, Any]:
    root = workdir / "retire"
    projects = root / "projects"
    product = projects / "qs-probe2"
    product.mkdir(parents=True, exist_ok=True)
    page = product / "index.html"
    page.write_text("<h1>продукт</h1>", encoding="utf-8")
    fp.write_draft(projects, "qs-probe2", SECOND_IDEA)
    had_draft = fp.has_draft(projects, "qs-probe2")
    removed = fp.retire_draft(projects, "qs-probe2")
    return {
        "had_draft": had_draft,
        "removed": removed,
        "second_call": fp.retire_draft(projects, "qs-probe2"),
        "product_page_kept": page.is_file(),
        "draft_gone": not fp.has_draft(projects, "qs-probe2"),
        "view_after": qs.preview_view(projects, "qs-probe2")["kind"],
        "ok": bool(
            had_draft is True
            and removed is True
            and page.is_file()
            and not fp.has_draft(projects, "qs-probe2")
            and qs.preview_view(projects, "qs-probe2")["kind"] == "product"
        ),
    }


# -------------------------------------------------- 4. черновик не вечен


def _stale_phase(workdir: Path) -> dict[str, Any]:
    root = workdir / "stale"
    projects = root / "projects"
    path = fp.write_draft(projects, "qs-probe3", IDEA)
    fresh = qs.preview_view(projects, "qs-probe3")["kind"]
    old = time.time() - fp.STALE_SECONDS - 60
    os.utime(path, (old, old))
    return {
        "stale_after_s": fp.STALE_SECONDS,
        "fresh_kind": fresh,
        "stale_kind": qs.preview_view(projects, "qs-probe3")["kind"],
        "text_after_stale": len(fp.read_draft(projects, "qs-probe3")),
        "text_ignoring_age": len(fp.read_draft(projects, "qs-probe3", max_age=None)),
        "ok": bool(
            fresh == "draft"
            and qs.preview_view(projects, "qs-probe3")["kind"] == "none"
            and fp.read_draft(projects, "qs-probe3") == ""
            and fp.read_draft(projects, "qs-probe3", max_age=None) != ""
        ),
    }


# ------------------------------------- 5. черновик не попадает в проверки


def _checks_phase(workdir: Path) -> dict[str, Any]:
    root = workdir / "checks"
    projects = root / "projects"
    product = _copy_real(projects / "real-13")
    fp.write_draft(projects, "real-13", IDEA)
    report = check_mobile(product)
    seen = [p for p in report.pages if "first" in p or "paint" in p]
    return {
        "pages": len(report.pages),
        "draft_pages_visible_to_checks": seen,
        "no_viewport": list(report.no_viewport),
        "viewport_of_draft_seen": 'name="viewport"' in fp.read_draft(projects, "real-13")
        and bool(seen),
        "ok": bool(
            report.pages
            and not seen
            and list(report.no_viewport) == []
        ),
    }


# ------------------------------------------------ 6. метрика первого пикселя


def _metrics_phase(workdir: Path) -> dict[str, Any]:
    root = workdir / "metrics"
    s = _settings(root)
    for value in (0.18, 0.24, 0.31, 1.5):
        pm.record_first_paint(s, "qs-probe1", value, account="probe")
    pm.record_run_started(s, "qs-probe1", account="probe")
    pm.record_preview_ready(s, "qs-probe1", 240.0, account="probe")
    snap = pm.snapshot(s)
    lines = pm.as_lines(snap)
    return {
        "first_paint": snap["first_paint"],
        "ttfv": snap["ttfv"],
        "kinds": snap["events"]["kinds"],
        "line_first_paint": next(line for line in lines if line.startswith("Первый пиксель")),
        "line_ttfv": next(line for line in lines if line.startswith("TTFV")),
        "ok": bool(
            snap["first_paint"]["available"] is True
            and snap["first_paint"]["runs"] == 4
            and snap["first_paint"]["max_s"] == 1.5
            and snap["ttfv"]["median_s"] == 240.0
            and snap["events"]["kinds"].get(pm.FIRST_PAINT) == 4
            and any(line.startswith("Первый пиксель: медиана") for line in lines)
            and any(line.startswith("TTFV: медиана 240.0") for line in lines)
        ),
    }


# ---------------------------------------------- 7. живой сервер целиком


def _server_phase(workdir: Path) -> dict[str, Any]:
    """Настоящий uvicorn: quickstart → черновик по адресу превью → продукт."""
    import httpx

    root = workdir / "srv"
    projects = root / "projects"
    projects.mkdir(parents=True, exist_ok=True)
    port = _free_port()
    env = dict(os.environ)
    env.update({
        "PYTHONPATH": str(ROOT / "src"),
        "FACTORY_ENV": "test",
        "FACTORY_LLM_BACKEND": "mock",
        "FACTORY_AUTO_APPROVE_GATES": "false",
        "FACTORY_WORKDIR_ROOT": str(projects),
        "FACTORY_GATES_DIR": str(root / "gates"),
        "FACTORY_CHECKPOINT_DB_PATH": str(root / "ckpt.sqlite3"),
        "FACTORY_PRODUCT_EVENTS_PATH": str(root / "events.jsonl"),
        "FACTORY_ACCOUNTS_PATH": str(root / "accounts.json"),
        "FACTORY_BILLING_PATH": str(root / "billing.json"),
    })
    proc = subprocess.Popen(
        [
            sys.executable, "-m", "uvicorn", "factory.web.app:app",
            "--host", "127.0.0.1", "--port", str(port), "--log-level", "warning",
        ],
        cwd=str(ROOT), env=env,
        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
    )
    checks: dict[str, Any] = {"port": port, "idea": IDEA}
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
            "/api/quickstart", json={"idea": IDEA, "thread_id": "probe-first"},
        )
        checks["quickstart_code"] = started.status_code
        body = started.json() if started.status_code == 202 else {}
        checks["draft_flag"] = body.get("draft")
        checks["preview_url"] = body.get("preview_url", "")

        page = client.get("/preview/probe-first")
        checks["first_paint_s"] = round(time.monotonic() - t0, 3)
        checks["preview_code"] = page.status_code
        checks["preview_is_draft"] = fp.is_draft(page.text)
        checks["preview_has_idea"] = "Страница записи для барбершопа" in page.text

        status = client.get("/api/quickstart/probe-first").json()
        checks["status_draft"] = status.get("draft")
        checks["status_ready"] = status.get("ready")
        checks["status_url"] = status.get("preview_url")

        metrics = client.get("/api/product/metrics").json()
        paint = metrics.get("first_paint") or {}
        checks["metrics_first_paint"] = paint.get("available")
        checks["metrics_median_s"] = paint.get("median_s")

        # Продукт собран — тот же адрес отдаёт его страницу, а не черновик.
        product = projects / "probe-first"
        product.mkdir(parents=True, exist_ok=True)
        (product / "index.html").write_text(
            "<!DOCTYPE html><html lang=\"ru\"><body>"
            "<h1>Настоящий продукт</h1></body></html>",
            encoding="utf-8",
        )
        redirect = client.get("/preview/probe-first", follow_redirects=False)
        checks["product_code"] = redirect.status_code
        checks["product_location"] = redirect.headers.get("location", "")
        after = client.get("/api/quickstart/probe-first").json()
        checks["ready_after_product"] = after.get("ready")
        checks["draft_after_product"] = after.get("draft")

        checks["ok"] = bool(
            checks["health"] is True
            and checks["quickstart_code"] == 202
            and checks["draft_flag"] is True
            and checks["preview_code"] == 200
            and checks["preview_is_draft"] is True
            and checks["preview_has_idea"] is True
            and checks["status_draft"] is True
            and checks["status_ready"] is False
            and checks["metrics_first_paint"] is True
            and checks["product_code"] == 307
            and checks["product_location"] == "/preview/probe-first/index.html"
            and checks["ready_after_product"] is True
            and checks["draft_after_product"] is False
        )
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=10)
        except subprocess.TimeoutExpired:
            proc.kill()
    return checks


# ---------------------------------------------------------------------- сборка


def main() -> int:
    if not REAL.is_dir():
        print(json.dumps({"ok": False, "reason": f"нет продукта {REAL}"}, ensure_ascii=False))
        return 1
    workdir = Path(sys.argv[1]) if len(sys.argv) > 1 else Path(
        tempfile.mkdtemp(prefix="l86-"),
    )
    workdir.mkdir(parents=True, exist_ok=True)
    report: dict[str, Any] = {"workdir": str(workdir), "phases": {}}
    order = [
        ("draft", _draft_phase),
        ("view", _view_phase),
        ("retire", _retire_phase),
        ("stale", _stale_phase),
        ("checks", _checks_phase),
        ("metrics", _metrics_phase),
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
    print(json.dumps(report, ensure_ascii=False, indent=2))
    return 0 if report["ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
