"""Живой прогон «театра шагов» (L76) — ручной пробник, не тест.

Проверяет обещание шага на настоящем коде и настоящем `factory web`:

1. **Журнал шагов работает.** Забег со зрителем пишет в журнал `run_started`,
   по шагу на узел и `run_finished`; `describe` превращает ответ узла в
   короткую строку («2 ideas», «1 of 2 tasks done», «in the light: …»),
   а кадр SSE несёт имя события `step` и JSON шага.
2. **Живой забег виден построчно.** `POST /api/quickstart` на mock-LLM:
   поток `/api/jobs/{id}/events` отдаёт кадры `event: step` с узлами графа
   (`ideation → pitch → …`) и заканчивается статусом `done`;
   `GET /api/jobs/{id}/steps` отдаёт тот же список после забега.
3. **Журнал недоступен — лента пуста, забег не падает.** Если путь журнала
   указывает на каталог, запись шагов молча теряется, а задание всё равно
   доходит до `done` (человек не платит за «вау» ценой забега).
4. **SPA подключён к потоку.** В `index.html` есть карточка «Step theater
   (L76)», список шагов, `EventSource` и подписка на событие `step`
   (и `pollJob` остаётся страховкой статуса); текстов только по-английски.

    python scripts/_l76_live_probe.py [каталог_прогона]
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
        "FACTORY_RUN_EVENTS_PATH": str(workdir / "run_events.jsonl"),
    }


def _apply_env(env: dict[str, str]) -> None:
    for name, value in env.items():
        os.environ[name] = value
    from factory.config import clear_settings_cache

    clear_settings_cache()
    from factory.services import journal

    journal.reset()


def _quickstart(base: str, idea: str) -> dict:
    """Отправить идею в быстрый старт и вернуть разобранный ответ."""
    body = json.dumps({"idea": idea}, ensure_ascii=False).encode("utf-8")
    code, text, seconds = _request(
        base,
        "POST",
        "/api/quickstart",
        body=body,
        headers={"Content-Type": "application/json"},
    )
    payload = _json(text)
    payload["http_status"] = code
    payload["seconds"] = round(seconds, 3)
    return payload


def _wait_job(base: str, job_id: str, seconds: float = 120.0) -> dict:
    """Дождаться терминального статуса задания опросом `/api/jobs/{id}`."""
    deadline = time.time() + seconds
    last: dict = {}
    while time.time() < deadline:
        code, text, _ = _request(base, "GET", f"/api/jobs/{job_id}")
        if code == 200:
            last = _json(text)
            if last.get("status") in ("done", "error"):
                return last
        time.sleep(0.4)
    return last


def _read_stream(url: str, timeout: float = 120.0) -> dict:
    """Прочитать SSE-поток целиком и разделить кадры на шаги и статусы."""
    steps: list[dict] = []
    statuses: list[dict] = []
    error = ""
    started = time.monotonic()
    try:
        with urllib.request.urlopen(url, timeout=timeout) as resp:  # noqa: S310
            raw = resp.read().decode("utf-8", "replace")
    except Exception as exc:  # noqa: BLE001 — поток мог не открыться/оборваться
        return {"error": f"{type(exc).__name__}: {exc}"[:200], "steps": [], "statuses": []}
    event = "message"
    for line in raw.splitlines():
        if line.startswith("event:"):
            event = line.split(":", 1)[1].strip()
        elif line.startswith("data:"):
            parsed = _json(line.split(":", 1)[1].strip())
            if event == "step":
                steps.append(parsed)
            else:
                statuses.append(parsed)
            event = "message"
    return {
        "seconds": round(time.monotonic() - started, 3),
        "error": error,
        "raw_bytes": len(raw),
        "steps": steps,
        "statuses": statuses,
    }


def _phase_journal(run: Path) -> dict:
    """Фаза 1: журнал шагов на настоящем коде — запись, чтение, кадр SSE."""
    workdir = run / "journal"
    workdir.mkdir(parents=True, exist_ok=True)
    _apply_env(_base_env(workdir))
    from factory.config import get_settings
    from factory.services import run_trace

    s = get_settings()
    with run_trace.watch(s, run_id="job-probe", thread_id="t-probe") as on_step:
        on_step("ideation", {"ideas": [{"title": "a"}, {"title": "b"}], "idea_gate_id": "g-1"})
        on_step(
            "execution",
            {"project_state": {"tasks": {"t1": {"status": "done"}, "t2": {"status": "pending"}}}},
        )
        on_step("release", {"release": {"released": True, "live_url": "https://example.test/p"}})
    # Один и тот же `describe` на мусоре не должен ронять забег.
    garbage = run_trace.describe("execution", "не словарь")
    steps = run_trace.read(s, "job-probe")
    payload = run_trace.steps_payload(s, "job-probe")
    return {
        "path": str(run_trace.path_of(s)),
        "exists": run_trace.path_of(s).is_file(),
        "count": len(steps),
        "kinds": [st.kind for st in steps],
        "nodes": [st.node for st in steps if st.node],
        "titles": [st.title for st in steps if st.node],
        "details": [st.detail for st in steps if st.node],
        "gates": [st.gate_id for st in steps if st.gate_id],
        "tasks": [(st.tasks_done, st.tasks_total) for st in steps if st.node == "execution"],
        "payload_keys": sorted(payload),
        "payload_count": payload["count"],
        "other_run": len(run_trace.read(s, "job-nope")),
        "garbage_detail": garbage.get("detail", ""),
        "sse_preview": run_trace.sse(steps[1]) if len(steps) > 1 else "",
    }


def _phase_live(run: Path) -> dict:
    """Фаза 2: живой забег — кадры `event: step` в потоке и список шагов."""
    workdir = run / "live"
    workdir.mkdir(parents=True, exist_ok=True)
    env = _base_env(workdir)
    port = _free_port(8830)
    server = _Server(workdir, port, env)
    try:
        server.wait()
        started = _quickstart(server.base, "учёт заявок для клининга")
        result: dict = {
            "quickstart_status": started.get("http_status"),
            "quickstart_seconds": started.get("seconds"),
            "job_id": started.get("job_id", ""),
            "thread_id": started.get("thread_id", ""),
            "events_url": started.get("events_url", ""),
        }
        job_id = str(started.get("job_id") or "")
        if not job_id:
            result["text"] = json.dumps(started, ensure_ascii=False)[:300]
            return result
        stream = _read_stream(f"{server.base}/api/jobs/{job_id}/events")
        steps = stream["steps"]
        result["stream"] = {
            "error": stream.get("error", ""),
            "seconds": stream.get("seconds"),
            "raw_bytes": stream.get("raw_bytes"),
            "step_frames": len(steps),
            "status_frames": len(stream["statuses"]),
            "first_event": steps[0].get("kind") if steps else "",
            "last_event": steps[-1].get("kind") if steps else "",
            "nodes_in_order": [st.get("node") for st in steps if st.get("node")][:20],
            "titles_in_order": [st.get("title") for st in steps if st.get("node")][:20],
            "details": [st.get("detail") for st in steps if st.get("node")][:6],
        }
        code, text, seconds = _request(server.base, "GET", f"/api/jobs/{job_id}/steps")
        payload = _json(text)
        result["steps_status"] = code
        result["steps_seconds"] = round(seconds, 3)
        result["steps_count"] = payload.get("count")
        result["steps_nodes"] = [st.get("node") for st in payload.get("steps", []) if st.get("node")]
        result["job"] = {
            k: _wait_job(server.base, job_id).get(k) for k in ("job_id", "status", "run_status")
        }
        result["steps_of_unknown_job"] = _request(
            server.base, "GET", "/api/jobs/job-nope/events"
        )[0]
        return result
    finally:
        server.stop()


def _phase_broken_journal(run: Path) -> dict:
    """Фаза 3: журнал недоступен (путь = каталог) — лента пуста, забег жив."""
    workdir = run / "broken-journal"
    blocker = workdir / "as-a-dir"
    blocker.mkdir(parents=True, exist_ok=True)
    env = _base_env(workdir)
    env["FACTORY_RUN_EVENTS_PATH"] = str(blocker)
    port = _free_port(8870)
    server = _Server(workdir, port, env)
    try:
        server.wait()
        started = _quickstart(server.base, "журнал шагов сломан, а забег — нет")
        result: dict = {
            "quickstart_status": started.get("http_status"),
            "job_id": started.get("job_id", ""),
            "journal_path_is_dir": blocker.is_dir(),
        }
        job_id = str(started.get("job_id") or "")
        if not job_id:
            result["text"] = json.dumps(started, ensure_ascii=False)[:300]
            return result
        job = _wait_job(server.base, job_id)
        result["job"] = {k: job.get(k) for k in ("job_id", "status", "run_status")}
        code, text, _ = _request(server.base, "GET", f"/api/jobs/{job_id}/steps")
        payload = _json(text)
        result["steps_status"] = code
        result["steps_count"] = payload.get("count")
        stream = _read_stream(f"{server.base}/api/jobs/{job_id}/events", timeout=60.0)
        result["stream_step_frames"] = len(stream["steps"])
        result["stream_status_frames"] = len(stream["statuses"])
        result["stream_error"] = stream.get("error", "")
        return result
    finally:
        server.stop()


def _phase_spa() -> dict:
    """Фаза 4: SPA подключён к потоку шагов и говорит только по-английски."""
    html = (ROOT / "src/factory/web/static/index.html").read_text(encoding="utf-8")
    return {
        "card": "Step theater (L76)" in html,
        "state": 'id="step-state"' in html,
        "list": 'id="step-list"' in html,
        "open_fn": "function openStepStream" in html,
        "close_fn": "function closeStepStream" in html,
        "row_fn": "function stepRow" in html,
        "event_source": "new EventSource(" in html,
        "step_event": 'addEventListener("step"' in html,
        "poll_fallback": "function pollJob" in html,
        "russian_leak": "театр шагов" in html,
    }


def main() -> int:
    run = Path(sys.argv[1]) if len(sys.argv) > 1 else Path("/tmp/l76-live-probe")
    if run.exists():
        shutil.rmtree(run)
    run.mkdir(parents=True, exist_ok=True)
    report: dict = {"run_dir": str(run)}
    try:
        report["journal"] = _phase_journal(run)
        report["live"] = _phase_live(run)
        report["broken_journal"] = _phase_broken_journal(run)
        report["spa"] = _phase_spa()
    finally:
        # Пробник не должен оставлять фабрику с чужим путём журнала.
        os.environ.pop("FACTORY_RUN_EVENTS_PATH", None)
        from factory.config import clear_settings_cache

        clear_settings_cache()
    print(json.dumps(report, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
