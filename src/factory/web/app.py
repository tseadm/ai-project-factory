"""FastAPI-интерфейс над FactoryGraph — REST API для веб-дашборда.

Даёт веб-интерфейс ко всем операциям CLI:
  * список потоков (threads) и их состояний;
  * просмотр/решение гейтов (human-in-the-loop из браузера);
  * запуск потока и resume после решения гейта;
  * сборка сигналов трендов, деплой, маркетинг-кит;
  * аудит-трейл и отчёты.

Дизайн: каждый запрос работает со свежим FactoryGraph (открытие дешёвое,
SQLite-чекпоинты локальные). Гейты решаются только через GateRegistry —
human-in-the-loop enforcement остаётся на уровне кода, веб-слой его не обходит.
"""

from __future__ import annotations

import json
import sqlite3
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from fastapi import FastAPI, HTTPException, Query, Request
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

from factory.config import get_settings
from factory.graph.builder import FactoryGraph, create_factory_graph
from factory.logging_setup import setup_logging


# ---------------------------------------------------------------------------
# Pydantic-модели запросов
# ---------------------------------------------------------------------------

class RunRequest(BaseModel):
    """Запуск нового потока."""

    thread_id: str = Field(default="default", min_length=1, max_length=120)
    brief: str = Field(default="", max_length=2000)


class ResumeRequest(BaseModel):
    """Продолжение потока (после решения гейта)."""

    thread_id: str = Field(default="default", min_length=1, max_length=120)


class GateDecideRequest(BaseModel):
    """Решение владельца по гейту."""

    approved: bool = True
    decided_by: str = Field(default="web-owner", max_length=120)
    comment: str = Field(default="", max_length=2000)


class DeployRequest(BaseModel):
    """Запуск деплоя проекта."""

    project_id: str = Field(min_length=1, max_length=120)


# ---------------------------------------------------------------------------
# Вспомогательные функции
# ---------------------------------------------------------------------------

def _safe_str(value: Any, limit: int = 300) -> str:
    """Привести любое значение к строке (для JSON-ответов)."""
    if value is None:
        return ""
    if isinstance(value, str):
        return value
    try:
        return str(value)
    except Exception:
        return ""


def _project_id_of(state: dict) -> str:
    """ID проекта из состояния потока (или thread_id как fallback)."""
    pid = state.get("project_id") or state.get("thread_id") or ""
    return str(pid)


def _list_threads(settings: Any) -> list[str]:
    """Уникальные thread_id из SQLite-чекпоинтов (без чтения бинарных данных)."""
    db = settings.checkpoint_db_path
    if not Path(db).exists():
        return []
    try:
        conn = sqlite3.connect(str(db))
        try:
            cur = conn.cursor()
            cur.execute("SELECT DISTINCT thread_id FROM checkpoints ORDER BY thread_id")
            return [str(r[0]) for r in cur.fetchall()]
        finally:
            conn.close()
    except sqlite3.Error:
        return []


def _state_summary(thread_id: str, state: dict) -> dict:
    """Компактное представление состояния потока для дашборда."""
    ps = state.get("project_state") or {}
    tasks = ps.get("tasks", {}) or {}
    done = sum(1 for r in tasks.values() if (r or {}).get("status") == "done")
    total = len(tasks)
    pct = ps.get("overall_progress_pct", 0.0)
    if total and not pct:
        pct = round((done / total) * 100.0, 1)

    gate_ids = {
        "idea": _safe_str(state.get("idea_gate_id")),
        "hosting_upgrade": _safe_str(state.get("hosting_upgrade_gate_id")),
        "kill_continue": _safe_str(state.get("kill_continue_gate_id")),
    }
    return {
        "thread_id": thread_id,
        "project_id": _project_id_of(state),
        "phase": _safe_str(state.get("phase")),
        "brief": _safe_str(state.get("brief")),
        "overall_progress_pct": pct,
        "tasks_total": total,
        "tasks_done": done,
        "tasks": tasks,
        "idea_gate_id": gate_ids["idea"],
        "hosting_upgrade_gate_id": gate_ids["hosting_upgrade"],
        "kill_continue_gate_id": gate_ids["kill_continue"],
        "latest_report": _safe_str(state.get("latest_report")),
        "plan_escalated": _safe_str(state.get("plan_escalated")),
        "errors": [ _safe_str(e) for e in (state.get("errors") or []) ],
        "updated_at": _safe_str(ps.get("last_updated")) if isinstance(ps, dict) else "",
    }


def _gate_dict(gate: Any) -> dict:
    """Гейт в виде JSON (безопасно от Pydantic-моделей)."""
    g = gate.model_dump()
    g["decided_at"] = ""
    if gate.decision:
        g["decided_at"] = _safe_str(gate.decision.decided_at)
    return g


def _public_workdir(workdir_root: Path, project_id: str) -> list[dict]:
    """Список файлов проекта для веб-просмотра (без .git и тяжёлых бинарей)."""
    root = Path(workdir_root) / project_id
    if not root.exists():
        return []
    out: list[dict] = []
    for path in sorted(root.rglob("*")):
        if not path.is_file():
            continue
        rel = path.relative_to(root)
        parts = rel.parts
        if parts and parts[0] in (".git", "node_modules", "__pycache__", ".venv"):
            continue
        try:
            size = path.stat().st_size
        except OSError:
            size = 0
        out.append({"path": str(rel), "size": size})
    return out[:200]


# ---------------------------------------------------------------------------
# Lifespan: логгирование и дефолтная инициализация
# ---------------------------------------------------------------------------

@asynccontextmanager
async def _lifespan(app: FastAPI):
    setup_logging("INFO")
    yield


app = FastAPI(
    title="AI Project Factory — Web Dashboard",
    description="REST API и веб-интерфейс мультиагентной фабрики цифровых продуктов.",
    version="0.1.0",
    lifespan=_lifespan,
)


# ---------------------------------------------------------------------------
# Системные endpoints
# ---------------------------------------------------------------------------

@app.get("/api/health")
def health() -> dict:
    """Проверка живости сервиса."""
    s = get_settings()
    return {
        "status": "ok",
        "env": s.env,
        "llm_backend": s.llm_backend,
        "auto_approve_gates": s.auto_approve_gates,
        "providers_enabled": s.provider_names(),
        "time": datetime.now(UTC).isoformat(),
    }


@app.get("/api/config")
def config_view() -> dict:
    """Публичная (безопасная) часть конфигурации — без ключей."""
    s = get_settings()
    return {
        "env": s.env,
        "llm_backend": s.llm_backend,
        "auto_approve_gates": s.auto_approve_gates,
        "daily_llm_spend_limit_usd": s.daily_llm_spend_limit_usd,
        "max_parallel_projects": s.max_parallel_projects,
        "default_gate_timeout_hours": s.default_gate_timeout_hours,
        "providers_enabled": s.provider_names(),
        "has_netlify_token": bool(s.netlify_token),
        "has_vercel_token": bool(s.vercel_token),
        "notion_configured": bool(s.notion.get("api_key")),
        "telegram_configured": bool(s.telegram.get("bot_token")),
    }


# ---------------------------------------------------------------------------
# Потоки (threads)
# ---------------------------------------------------------------------------

@app.get("/api/threads")
def list_threads() -> dict:
    """Список потоков с кратким состоянием (для дашборда)."""
    s = get_settings()
    threads = _list_threads(s)
    g = create_factory_graph()
    try:
        out = []
        for tid in threads:
            try:
                st = g.get_state(tid)
                out.append(_state_summary(tid, st or {}))
            except Exception:
                out.append({"thread_id": tid, "phase": "?", "overall_progress_pct": 0.0})
        return {"threads": out}
    finally:
        g.close()


@app.get("/api/threads/{thread_id}")
def get_thread(thread_id: str) -> dict:
    """Полное состояние потока (для страницы потока)."""
    g = create_factory_graph()
    try:
        st = g.get_state(thread_id)
        if not st:
            raise HTTPException(status_code=404, detail=f"Поток {thread_id} не найден")
        summary = _state_summary(thread_id, st)
        gates = [_gate_dict(x) for x in g.gates.list_gates(project_id=summary["project_id"])]
        return {
            **summary,
            "task_graph": st.get("task_graph"),
            "ideas": st.get("ideas") or [],
            "shortlisted": st.get("shortlisted") or [],
            "growth_draft": st.get("growth_draft"),
            "workdir": _safe_str(st.get("workdir")),
            "files": _public_workdir(s := get_settings().workdir_root, summary["project_id"]),
            "audit_log": [_safe_str(x) for x in (st.get("audit_log") or [])],
            "qa_outcomes": st.get("qa_outcomes") or [],
            "gates": gates,
            "pending_gates": [
                _gate_dict(x)
                for x in g.gates.list_gates(project_id=summary["project_id"], status="pending")
            ],
        }
    finally:
        g.close()


@app.post("/api/threads/run")
def run_thread(req: RunRequest) -> dict:
    """Запустить новый поток (ideation -> ... -> стоп на гейте)."""
    g = create_factory_graph()
    try:
        out = g.run(req.thread_id, initial={"project_id": req.thread_id, "thread_id": req.thread_id, "brief": req.brief})
        return {
            "thread_id": req.thread_id,
            "phase": _safe_str(out.get("phase")),
            "idea_gate_id": _safe_str(out.get("idea_gate_id")),
            "message": "Поток запущен" if not out.get("idea_gate_id") else "Поток остановлен на гейте идеи",
            "state": _state_summary(req.thread_id, out or {}),
        }
    finally:
        g.close()


@app.post("/api/threads/resume")
def resume_thread(req: ResumeRequest) -> dict:
    """Продолжить поток (после решения гейта)."""
    g = create_factory_graph()
    try:
        st = g.get_state(req.thread_id)
        if not st:
            raise HTTPException(status_code=404, detail=f"Поток {req.thread_id} не найден")
        out = g.run(req.thread_id)
        return {
            "thread_id": req.thread_id,
            "phase": _safe_str(out.get("phase")),
            "message": "Поток продолжен",
            "state": _state_summary(req.thread_id, out or {}),
        }
    finally:
        g.close()


# ---------------------------------------------------------------------------
# Гейты (human-in-the-loop)
# ---------------------------------------------------------------------------

@app.get("/api/gates")
def list_gates(
    project_id: str = Query(default="", description="Фильтр по проекту"),
    status: str = Query(default="", description="pending|approved|rejected|expired"),
) -> dict:
    """Список гейтов (все / по проекту / по статусу)."""
    g = create_factory_graph()
    try:
        status_filter = None
        if status:
            from factory.domain.gate import GateStatus

            try:
                status_filter = GateStatus(status)
            except ValueError:
                raise HTTPException(status_code=400, detail=f"Неизвестный статус: {status}")
        gates = g.gates.list_gates(project_id=project_id or None, status=status_filter)
        return {"gates": [_gate_dict(x) for x in gates]}
    finally:
        g.close()


@app.get("/api/gates/{gate_id}")
def get_gate(gate_id: str) -> dict:
    g = create_factory_graph()
    try:
        gate = g.gates.load(gate_id)
        if not gate:
            raise HTTPException(status_code=404, detail=f"Гейт {gate_id} не найден")
        return _gate_dict(gate)
    finally:
        g.close()


@app.post("/api/gates/{gate_id}/decide")
def decide_gate(gate_id: str, req: GateDecideRequest) -> dict:
    """Решение владельца: approve / reject. Кладёт решение через GateRegistry."""
    g = create_factory_graph()
    try:
        gate = g.gates.load(gate_id)
        if not gate:
            raise HTTPException(status_code=404, detail=f"Гейт {gate_id} не найден")
        gate = g.gates.decide(
            gate_id,
            approved=req.approved,
            decided_by=req.decided_by or "web-owner",
            comment=req.comment,
        )
        return {
            "gate_id": gate_id,
            "status": gate.status.value,
            "decided_by": gate.decision.decided_by if gate.decision else "web-owner",
            "comment": gate.decision.comment if gate.decision else "",
        }
    finally:
        g.close()


# ---------------------------------------------------------------------------
# Сервисы: сигналы, деплой, маркетинг-кит
# ---------------------------------------------------------------------------

@app.get("/api/signals")
def get_signals(limit: int = Query(default=8, ge=1, le=50)) -> dict:
    """Свежие сигналы трендов (HackerNews / GitHub / PH)."""
    from factory.services.signal_sources import build_signal_sources, collect_signals

    s = get_settings()
    sources = build_signal_sources(
        mock=(s.llm_backend == "mock"),
        producthunt_token=s.producthunt_token,
    )
    collected = collect_signals(sources, limit_per_source=limit)
    return {
        "signals": [
            {"title": x.title, "url": x.url, "source": x.source, "category": x.category, "snippet": x.snippet}
            for x in collected[:20]
        ],
        "total": len(collected),
        "backend": s.llm_backend,
    }


@app.post("/api/deploy")
def deploy_project(req: DeployRequest) -> dict:
    """Деплой проекта на free-tier хостинг (dry-run без токена)."""
    from factory.services.deployer import Deployer

    s = get_settings()
    d = Deployer(
        workdir_root=s.workdir_root,
        netlify_token=s.netlify_token,
        vercel_token=s.vercel_token,
    )
    res = d.deploy(req.project_id)
    return res.as_dict()


@app.get("/api/marketing/{project_id}")
def marketing_kit(project_id: str) -> dict:
    """Маркетинговый набор для проекта (генерация черновика по идее)."""
    from factory.agents.growth import GrowthAgent
    from factory.llm import LLMClient

    s = get_settings()
    g = create_factory_graph()
    try:
        st = g.get_state(project_id)
        if not st:
            raise HTTPException(status_code=404, detail=f"Поток {project_id} не найден")
        idea = (st.get("shortlisted") or st.get("ideas") or [{}])[0]
        agent = GrowthAgent(LLMClient(s))
        try:
            kit = agent.draft_marketing_kit(
                idea_title=idea.get("title", "Продукт"),
                description=idea.get("description", ""),
                target_market=idea.get("target_market", ""),
            )
        finally:
            agent.llm.close()
        return {
            "project_id": project_id,
            "kit": kit.model_dump() if hasattr(kit, "model_dump") else kit,
            "idea_title": idea.get("title", ""),
        }
    finally:
        g.close()


# ---------------------------------------------------------------------------
# Статика (SPA)
# ---------------------------------------------------------------------------

STATIC_DIR = Path(__file__).resolve().parent / "static"


@app.get("/")
def index() -> FileResponse:
    return FileResponse(STATIC_DIR / "index.html")


@app.get("/favicon.ico")
def favicon() -> FileResponse:
    return FileResponse(STATIC_DIR / "favicon.svg")


# Раздача статики (JS/CSS), если есть
if (STATIC_DIR / "app.js").exists():
    app.mount("/static", StaticFiles(directory=str(STATIC_DIR)), name="static")


# ---------------------------------------------------------------------------
# Обработка ошибок -> JSON (для удобного UI)
# ---------------------------------------------------------------------------

@app.exception_handler(HTTPException)
async def http_exc_handler(request: Request, exc: HTTPException) -> JSONResponse:
    return JSONResponse(status_code=exc.status_code, content={"detail": exc.detail})


# ---------------------------------------------------------------------------
# Точка входа: python -m factory.web.app
# ---------------------------------------------------------------------------

if __name__ == "__main__":
    import uvicorn

    uvicorn.run("factory.web.app:app", host="127.0.0.1", port=8000, reload=False)
