"""Живой прогон петли галереи (L71) — ручной пробник, не тест.

Поднимает настоящий `factory web`, кладёт на диск один релиз в свете (витрина
и шаблон ниши) и проходит путь человека, который пришёл с поиска:

    галерея → «Хочу такой же» → SPA с готовой идеей → быстрый старт → забег

Печатает, что видит человек на каждой странице: одна ли кнопка входа, какой
адрес она открывает, что отвечает `/api/showcase/<id>` и с каким источником
(`remix:<id>`) уходит забег. Ничего не деплоит и не отправляет наружу:
`FACTORY_LLM_BACKEND=mock`, каталог — временный.

    python scripts/_l71_live_probe.py [каталог_прогона]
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

PROJECT = "gal-1"
LIVE = "https://coffee.example"
TITLE = "Кофейная подписка Coffee Club"
DESCRIPTION = "Три тарифа и форма заявки за минуту."

# Нишевый тезис, который заведомо перекрывает порог шаблона (как в тестах).
NICHE = {
    "moats": [
        {"name": "Свой обжар", "kind": "supply", "strength": 0.8},
        {"name": "Сообщество", "kind": "network", "strength": 0.7},
    ],
    "moats_hold_scaling": True,
    "scaling_barrier": "обжарка не масштабируется без склада",
    "market_width": "малый бизнес и фрилансеры",
    "market_depth": "подписка на зерно и обучение",
    "cost_advantage": "свой обжар сокращает закупку на треть",
    "cost_gap_pct": 40.0,
    "displacement_plan": "дешевле на 30% при том же качестве",
    "platform_layer": "API заказов для кофеен",
    "platform_lock_in": 0.4,
    "audience": {
        "segment": "кофейни и офисы",
        "size_users": 12000,
        "reachable_channels": ["telegram", "email"],
    },
    "phases": [
        {"phase": "pre_seed", "goal": "первая сотня подписчиков"},
        {"phase": "seed", "goal": "повторяемость заказов"},
    ],
}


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


def _seed(workdir: Path) -> str:
    """Положить на диск релиз в свете: витрина + шаблон ниши. Вернуть slug."""
    from factory.services import niche_templates, showcase

    project_dir = workdir / PROJECT[:32]
    card = showcase.Card(
        project_id=PROJECT,
        title=TITLE,
        description=DESCRIPTION,
        live_url=LIVE,
        channels=(),
        released=True,
        idea_source="owner",
        built_at="2026-01-02T10:00:00+00:00",
    )
    showcase.write_card(project_dir, card)
    template = niche_templates.build(
        PROJECT,
        {"title": TITLE, "description": DESCRIPTION, "niche": NICHE},
        live_url=LIVE,
    )
    if template is None:
        raise RuntimeError("шаблон ниши не собрался — порог не пройден")
    niche_templates.write_template(project_dir, template)
    return template.slug


def _poll(base: str, job_id: str, seconds: float = 180.0) -> dict:
    deadline = time.time() + seconds
    job: dict = {}
    while time.time() < deadline:
        _, text = _request(base, "GET", f"/api/jobs/{job_id}")
        job = _json(text)
        if job.get("status") in ("done", "error"):
            return job
        time.sleep(0.25)
    return job


def _base_env(workdir: Path) -> dict[str, str]:
    return {
        "FACTORY_ENV": "prod",
        "FACTORY_LLM_BACKEND": "mock",
        "FACTORY_WORKDIR_ROOT": str(workdir / "projects"),
        "FACTORY_CHECKPOINT_DB_PATH": str(workdir / "ckpt.sqlite3"),
        "FACTORY_GATES_DIR": str(workdir / "gates"),
    }


def main() -> int:
    run = Path(sys.argv[1]) if len(sys.argv) > 1 else Path("/tmp/l71-live-probe")
    if run.exists():
        shutil.rmtree(run)
    (run / "projects").mkdir(parents=True)
    slug = _seed(run / "projects")

    port = _free_port(8110)
    server = _Server(run, port, _base_env(run))
    out: dict[str, object] = {"template_slug": slug}
    try:
        server.wait()
        base = server.base

        # 1. Галерея: «Хочу такой же» — кнопка, и она одна.
        code, page = _request(base, "GET", "/gallery")
        out["gallery_status"] = code
        out["gallery_lists_the_release"] = TITLE in page
        out["gallery_remix_is_a_cta"] = (
            f'<a class="cta" href="/?remix={PROJECT}">Хочу такой же</a>' in page
        )
        out["gallery_remix_links"] = page.count(f"/?remix={PROJECT}")
        out["gallery_remix_url"] = f"/?remix={PROJECT}" if f"/?remix={PROJECT}" in page else ""

        # 2. Каталог шаблонов и сама витрина ведут туда же.
        code, templates = _request(base, "GET", "/templates")
        out["templates_status"] = code
        out["templates_remix_is_a_cta"] = (
            f'<a class="cta" href="/?remix={PROJECT}">Собрать такой же</a>' in templates
        )
        code, showcase_page = _request(base, "GET", f"/p/{PROJECT}")
        out["showcase_status"] = code
        out["showcase_links_the_same_entry"] = f'/?remix={PROJECT}' in showcase_page

        # 3. Карточка для SPA: идея и тот же адрес входа.
        code, text = _request(base, "GET", f"/api/showcase/{PROJECT}")
        card = _json(text)
        out["showcase_api_status"] = code
        out["showcase_api_remix_url"] = card.get("remix_url", "")
        out["showcase_api_remix_idea"] = card.get("remix_idea", "")

        # 4. SPA: поле быстрого старта, баннер источника и remix_of в запросе.
        code, spa = _request(base, "GET", "/")
        out["spa_status"] = code
        out["spa_quickstart_accepts_remix"] = all(
            marker in spa for marker in ('id="qs-remix"', 'id="qs-idea"', "remix_of: remixOf")
        )

        # 5. Быстрый старт с источником: забег помечен remix:<id>.
        idea = str(card.get("remix_idea") or TITLE)
        started = time.time()
        code, text = _request(
            base, "POST", "/api/quickstart",
            body=json.dumps({"idea": idea, "remix_of": PROJECT}).encode(),
            headers={"Content-Type": "application/json"},
        )
        first = _json(text)
        out["quickstart_status"] = code
        out["quickstart_thread"] = first.get("thread_id", "")
        thread = str(first.get("thread_id") or "")
        out["quickstart_preview_url"] = first.get("preview_url", "")
        out["quickstart_gates_auto"] = sorted((first.get("gates") or {}).get("auto") or [])

        job = _poll(base, str(first.get("job_id") or ""))
        out["quickstart_job_status"] = job.get("status", "")
        out["quickstart_seconds"] = round(time.time() - started, 1)
        result = job.get("result") or {}
        out["quickstart_phase"] = result.get("phase", "")
        out["quickstart_preview_ready"] = bool(result.get("preview_url"))

        code, text = _request(base, "GET", f"/api/threads/{thread}")
        state = _json(text)
        out["thread_idea_source"] = state.get("idea_source", "")

        code, text = _request(base, "GET", "/api/gates", headers={})
        gates = _json(text).get("gates") or []
        idea_gate = next(
            (g for g in gates if g.get("gate_type") == "idea_approval"
             and g.get("project_id") == thread), {},
        )
        context = idea_gate.get("context") or {}
        out["gate_source"] = context.get("source", "")
        out["gate_remix_of"] = context.get("remix_of", "")
        out["gate_decided_by"] = ((idea_gate.get("decision") or {}).get("decided_by") or "")

        # 6. Карта сайта по-прежнему ведёт на галерею и шаблон.
        code, xml = _request(base, "GET", "/sitemap.xml")
        out["sitemap_status"] = code
        out["sitemap_has_gallery"] = "/gallery" in xml
        out["sitemap_has_template"] = f"/t/{slug}" in xml
    finally:
        server.stop()

    print(json.dumps(out, ensure_ascii=False, indent=2, sort_keys=True))
    return 0


if __name__ == "__main__":
    sys.exit(main())
