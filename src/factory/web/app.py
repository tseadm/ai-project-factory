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

import asyncio
import hmac
import html
import json
import logging
import re
import sqlite3
import time
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from urllib.parse import quote
from uuid import uuid4

from fastapi import FastAPI, HTTPException, Query, Request, Response
from fastapi.responses import (
    FileResponse,
    HTMLResponse,
    JSONResponse,
    RedirectResponse,
    StreamingResponse,
)
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

from factory.config import clear_settings_cache, get_settings, get_tenant_settings
from factory.graph.builder import FactoryGraph, create_factory_graph
from factory.logging_setup import setup_logging
from factory.services import (
    custom_domain,
    first_paint,
    github_sync,
    infra_pool,
    infra_provision,
    journal,
    product_metrics,
    run_queue,
    run_trace,
    share,
)
from factory.services.api_access import (
    ApiKey,
    RateLimiter,
    parse_api_keys,
    required_scope,
)
from factory.services.api_metrics import ApiMetrics
from factory.services.jobs import JobStore, sse_payload, webhook_allowed
from factory.services.unsubscribe import (
    UNSUBSCRIBE_PARAM,
    UNSUBSCRIBE_PATH,
    apply_token,
)
from factory.services.unsubscribe import (
    verify as verify_token,
)

# ---------------------------------------------------------------------------
# Pydantic-модели запросов
# ---------------------------------------------------------------------------

class RunRequest(BaseModel):
    """Запуск нового потока."""

    thread_id: str = Field(default="default", min_length=1, max_length=120)
    brief: str = Field(default="", max_length=2000)
    # Своя идея владельца (L58): пусто — ИИ ищет идею сам (brief + скауты),
    # заполнено — фабрика строит ровно её, скауты не вызываются.
    idea: str = Field(default="", max_length=2000)
    # Ремейк (L60): id релиза, с витрины которого взята идея («хочу такой же»).
    remix_of: str = Field(default="", max_length=120)
    # L101: выборочный пилот гейтов — какие решения владелец передаёт ИИ на старте
    # («all», «none», «ai:idea_approval,design_approval»). Пусто -> политика проекта.
    pilot: str = Field(default="", max_length=300)


class AsyncRunRequest(RunRequest):
    """Асинхронный запуск: 202 + job_id + опциональный webhook."""

    webhook_url: str = Field(default="", max_length=500)


class ResumeRequest(BaseModel):
    """Продолжение потока (после решения гейта)."""

    thread_id: str = Field(default="default", min_length=1, max_length=120)


class GateDecideRequest(BaseModel):
    """Решение владельца по гейту."""

    approved: bool = True
    decided_by: str = Field(default="web-owner", max_length=120)
    comment: str = Field(default="", max_length=2000)
    publish: bool = True


class DeployRequest(BaseModel):
    """Запуск деплоя проекта."""

    project_id: str = Field(min_length=1, max_length=120)


class FeedbackRequest(BaseModel):
    """Отзыв пользователя для пост-запусковой петли (Фаза 6B)."""

    project_id: str = Field(min_length=1, max_length=120)
    text: str = Field(min_length=1, max_length=4000)
    source: str = Field(default="api", max_length=60)
    rating: int | None = Field(default=None, ge=1, le=5)
    category: str = Field(default="general", max_length=60)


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


def _count_active_threads(settings: Any) -> int:
    """Сколько потоков сейчас «в работе» (не завершены и не убиты).

    LangGraph пишет чекпоинты в msgpack, поэтому phase из blob не читается.
    Вместо этого берём последний чекпоинт каждого потока и смотрим на
    `next` (список узлов к выполнению): пусто -> граф дошёл до END.
    """
    db = settings.checkpoint_db_path
    if not Path(db).exists():
        return 0
    try:
        conn = sqlite3.connect(str(db))
        try:
            cur = conn.cursor()
            cur.execute(
                "SELECT thread_id, checkpoint_id, checkpoint FROM checkpoints "
                "ORDER BY thread_id, checkpoint_id"
            )
            latest: dict[str, bytes] = {}
            for tid, _cid, blob in cur.fetchall():
                latest[str(tid)] = blob
        finally:
            conn.close()
    except sqlite3.Error:
        return 0

    active = 0
    for blob in latest.values():
        if _checkpoint_is_finished(blob):
            continue
        active += 1
    return active


# Фазы, в которых поток уже не занимает ресурсы процесса.
_TERMINAL_PHASES = {"done", "killed", "monitoring", "failed", "cancelled", "reported"}


def _checkpoint_is_finished(blob: Any) -> bool:
    """Поток завершён, если его `phase` терминальна.

    LangGraph пишет чекпоинты в msgpack (ormsgpack), внутри `channel_values`
    лежит `phase` — единственный надёжный признак. Маркер `branch:to:<node>`
    для этого не годится: он есть и у потока, остановленного на гейте
    (phase=verification), который слот как раз занимает.

    Нечитаемый blob -> считаем поток активным: безопаснее не освободить
    слот, чем переполнить процесс.
    """
    if not isinstance(blob, (bytes, bytearray)):
        return False
    try:
        import ormsgpack

        data = ormsgpack.unpackb(bytes(blob))
    except Exception:
        return False
    if not isinstance(data, dict):
        return False
    channels = data.get("channel_values") or {}
    if not isinstance(channels, dict):
        return False
    phase = str(channels.get("phase") or "").strip().lower()
    return phase in _TERMINAL_PHASES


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
        "idea_source": _safe_str(state.get("idea_source") or "ai"),
        "release": state.get("release") or {},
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


def _market_dict(item: Any) -> dict:
    """Анализ рынка + производные детерминированные поля для дашборда.

    `market_score()`, `deterministic_verdict()` и `BlueOcean.score()` — методы,
    поэтому в сыром `model_dump()` их нет, и UI показывал «—». Считаем их здесь:
    решения о рынке принимает код, а не интерфейс.
    """
    from factory.domain.market import MarketAnalysis

    try:
        analysis = item if isinstance(item, MarketAnalysis) else MarketAnalysis.model_validate(item)
    except Exception:  # noqa: BLE001 — неожиданный формат лучше показать как есть
        return item if isinstance(item, dict) else {}
    data = analysis.model_dump()
    data["market_score"] = analysis.market_score()
    data["deterministic_verdict"] = analysis.deterministic_verdict()
    data["blue_ocean_score"] = analysis.blue_ocean_score()
    data["is_blue_ocean"] = analysis.is_blue_ocean()
    if isinstance(data.get("blue_ocean"), dict) and analysis.blue_ocean is not None:
        data["blue_ocean"]["score"] = analysis.blue_ocean.score()
        data["blue_ocean"]["is_blue_ocean"] = analysis.is_blue_ocean()
    return data


_SERVICE_DIRS = {
    ".git",
    "node_modules",
    "__pycache__",
    ".venv",
    ".pytest_cache",
    ".mypy_cache",
    ".ruff_cache",
    "dist",
    "build",
}


def _public_workdir(workdir_root: Path, project_id: str) -> list[dict]:
    """Список файлов проекта для веб-просмотра.

    Служебные каталоги и скрытые файлы (кеши тестов/линтеров, .git, точки
    монтирования) не показываем: владельцу нужны артефакты продукта, а не шум.
    """
    root = Path(workdir_root) / project_id
    if not root.exists():
        return []
    out: list[dict] = []
    for path in sorted(root.rglob("*")):
        if not path.is_file():
            continue
        rel = path.relative_to(root)
        parts = rel.parts
        hidden = any(part.startswith(".") for part in parts)
        service = any(part in _SERVICE_DIRS for part in parts)
        if hidden or service:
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


_api_metrics = ApiMetrics()
_rate_limiter = RateLimiter()
_jobs = JobStore()

app = FastAPI(
    title="AI Project Factory API",
    description=(
        "REST API мультиагентной фабрики цифровых продуктов.\n\n"
        "Авторизация: `Authorization: Bearer <tenant-api-key>` + `X-Tenant-Id`.\n"
        "Решения по гейтам (идея, деньги, публикация, изменения продукта) "
        "остаются human-in-the-loop."
    ),
    version="1.0.0",
    lifespan=_lifespan,
)


def _custom_openapi() -> dict:
    """Добавить Bearer-схему в OpenAPI, чтобы /docs показывал Authorize."""
    if app.openapi_schema:
        return app.openapi_schema
    from fastapi.openapi.utils import get_openapi

    schema = get_openapi(
        title=app.title,
        version=app.version,
        description=app.description,
        routes=app.routes,
    )
    schema.setdefault("components", {})["securitySchemes"] = {
        "BearerAuth": {"type": "http", "scheme": "bearer"},
    }
    for path, operations in schema.get("paths", {}).items():
        if path == "/api/health":
            continue
        for operation in operations.values():
            if isinstance(operation, dict):
                operation.setdefault("security", [{"BearerAuth": []}])
    app.openapi_schema = schema
    return schema


app.openapi = _custom_openapi


# ---------------------------------------------------------------------------
# Резолв тенанта (Фаза 5)
# ---------------------------------------------------------------------------

TENANT_HEADER = "X-Tenant-Id"


def _bearer_token(request: Request) -> str:
    """Токен из Authorization: Bearer <token>. Пусто, если заголовка нет."""
    raw = request.headers.get("Authorization") or ""
    scheme, _, token = raw.partition(" ")
    if scheme.lower() != "bearer":
        return ""
    return token.strip()


def _account_store(settings: Any) -> Any:
    """Хранилище аккаунтов или None, если аккаунты выключены (L63).

    Выключенные аккаунты — это отсутствие входа из UI вообще: иначе открытый
    `POST /api/auth/login` выдавал бы ключ любому желающему и обнулял
    `FACTORY_REQUIRE_API_KEY`.
    """
    if not getattr(settings, "accounts_enabled", False):
        return None
    from factory.services.accounts import AccountStore

    return AccountStore(
        getattr(settings, "accounts_path", "data/accounts.json"),
        auth_credits=int(getattr(settings, "auth_credits", 3) or 0),
    )


def _referral_store(settings: Any) -> Any:
    """Хранилище рефералов (L65): коды владельцев и приглашённые.

    Отдельно от аккаунтов: реферальный учёт не даёт доступа, поэтому он
    работает и тогда, когда вход из UI выключен.
    """
    from factory.services.referrals import ReferralStore

    return ReferralStore(
        getattr(settings, "referrals_path", "data/referrals.json"),
        reward=int(getattr(settings, "referral_reward", 1) or 0),
    )


def _tenant_from_key(settings: Any, token: str) -> str:
    """Тенант по ключу, выданному аккаунтом из UI (L63). Нет ключа -> пусто."""
    store = _account_store(settings)
    if store is None or not token:
        return ""
    account = store.by_key(token)
    return account.slug if account is not None else ""


def _tenant_keys(settings: Any) -> dict[str, ApiKey]:
    """Ключи из `.env` плюс ключи аккаунтов из UI (L63).

    Аккаунт — он же тенант, поэтому его ключ проверяется тем же кодом, что и
    `FACTORY_TENANT_API_KEYS`: scopes, rate limit и изоляция достаются даром.
    """
    keys = parse_api_keys(getattr(settings, "tenant_api_keys", ""))
    store = _account_store(settings)
    if store is None:
        return keys
    for account in store.list():
        keys.setdefault(account.slug, ApiKey(slug=account.slug, key=account.api_key))
    return keys


def resolve_tenant(request: Request) -> str:
    """Slug тенанта из заголовка X-Tenant-Id. Пусто -> глобальные настройки.

    Валидация та же, что в Settings: невалидный slug -> 400, а не 500.
    Если задан FACTORY_TENANT_API_KEYS (или включены аккаунты), требуется
    совпадающий Bearer-токен: без него заголовок X-Tenant-Id — просто
    заявление клиента о себе. Заголовка может не быть вовсе: ключ аккаунта
    из UI сам называет своего тенанта (L63).
    """
    settings = get_settings()
    raw = (request.headers.get(TENANT_HEADER) or "").strip().lower()
    if not raw:
        raw = _tenant_from_key(settings, _bearer_token(request))
    if not raw:
        return ""
    if not re.fullmatch(r"[a-z0-9][a-z0-9_-]{0,63}", raw):
        raise HTTPException(
            status_code=400,
            detail=f"Недопустимый {TENANT_HEADER}: нужен slug [a-z0-9_-], до 64 символов",
        )

    keys = _tenant_keys(settings)
    # Включённые аккаунты — это заявка на мультитенантность: «ключей пока нет»
    # не значит «пускаем любого» (иначе первый вход обходил бы проверку).
    if not keys and not getattr(settings, "accounts_enabled", False):
        return raw  # auth выключена (single-tenant / локальная разработка)

    record = keys.get(raw)
    if record is None:
        raise HTTPException(status_code=403, detail=f"Тенант {raw} не зарегистрирован")
    if not record.matches(_bearer_token(request)):
        raise HTTPException(status_code=401, detail="Неверный или отсутствующий API-ключ тенанта")
    return raw


_CORS_HEADERS = {
    "Access-Control-Allow-Headers": "Authorization, Content-Type, X-Tenant-Id, X-Admin-Token",
    "Access-Control-Allow-Methods": "GET, POST, PUT, PATCH, DELETE, OPTIONS",
    "Access-Control-Max-Age": "600",
}


def _allowed_origin(request: Request) -> str:
    origins = [o.strip() for o in get_settings().cors_origins.split(",") if o.strip()]
    origin = request.headers.get("origin", "")
    return origin if origin and (origin in origins or "*" in origins) else ""


def _apply_cors(request: Request, response: Any) -> Any:
    origin = _allowed_origin(request)
    if origin:
        response.headers["Access-Control-Allow-Origin"] = origin
        response.headers["Vary"] = "Origin"
    return response


# Публичные эндпоинты: единственный credential отписки — подписанный токен
# в ссылке из письма, поэтому API-ключ здесь не требуется (его всё равно
# неоткуда взять почтовому клиенту).
# Вебхук Stripe (L70) — тоже без ключа фабрики: его единственный credential —
# подпись `Stripe-Signature`, а платёжный сервер ключей наших тенантов не знает.
_API_KEY_EXEMPT = {
    "/api/health", "/api/unsubscribe", "/api/auth/login", "/api/billing/webhook",
    # Числа фабрики (L79): та же публичная страница /metrics, только машинно.
    "/api/metrics/public",
}
# Витрина (L59–L60) — единственное, что открыто людям по определению: карточка
# релиза, который уже в свете. Ключ тут взять неоткуда (человек пришёл по ссылке
# с витрины), а наружу отдаётся ровно то же, что и на публичной странице /p/<id>.
_PUBLIC_SHOWCASE_PREFIX = "/api/showcase/"
# «Поделиться» (L88) — тот же публичный адрес продукта, что и в ответах
# быстрого старта: человек пришёл по ссылке из мессенджера и ключа не имеет.
_PUBLIC_SHARE_PREFIX = "/api/share/"


def _cors_error(request: Request, payload: dict, status_code: int) -> JSONResponse:
    """Ошибка auth тоже должна быть читаема браузером (CORS на 401/503)."""
    response = JSONResponse(payload, status_code=status_code)
    for key, value in _CORS_HEADERS.items():
        response.headers[key] = value
    return _apply_cors(request, response)


logger = logging.getLogger("factory.api")

# Ведро лимита для анонимных посетителей публичного стенда (`FACTORY_PUBLIC_DEMO`).
DEMO_RATE_KEY = "public-demo"

# L107: письмо со ссылкой входа шлёт наш ящик, а ручка `/api/auth/login` открыта
# людям. Без потолка один посетитель рассылал бы письма с нашего адреса чужим
# людям (и ящик бы заблокировали). Потолок — на посетителя и на весь стенд.
LOGIN_MAIL_KEY = "login-mail"
LOGIN_MAIL_PER_IP_DAY = 3
LOGIN_MAIL_PER_DAY = 40


def _client_ip(request: Request) -> str:
    """Адрес посетителя для лимита: первый хоп `X-Forwarded-For`, иначе сокет."""
    raw = (request.headers.get("x-forwarded-for") or "").strip()
    if raw:
        first = raw.split(",")[0].strip()
        if first:
            return first
    client = getattr(request, "client", None)
    return str(getattr(client, "host", "") or "unknown")


async def _demo_through(request: Request, call_next: Any, settings: Any) -> Any:
    """Аноним на публичном стенде: пускаем, но с лимитом и только на mock-LLM.

    Модель для анонима принудительно `mock` (см. `public_demo_settings`), поэтому
    запрос не стоит денег. Лимит всё равно нужен: без него один посетитель занял
    бы все слоты процесса и стенд перестал бы отвечать остальным.
    """
    allowed, reason, limit_headers = _rate_limiter.check(
        DEMO_RATE_KEY,
        rps=settings.api_rate_limit_rps,
        daily_quota=settings.api_daily_quota,
    )
    if not allowed:
        response = _cors_error(request, {"detail": f"API limit: {reason}"}, 429)
        for key, value in limit_headers.items():
            response.headers[key] = value
        return response
    response = await call_next(request)
    for key, value in limit_headers.items():
        response.headers.setdefault(key, value)
    return response


# Секреты владельца: анониму на публичном стенде они не нужны и опасны. С
# настоящим `FACTORY_VERCEL_TOKEN` анонимный `POST /api/deploy` разворачивал бы
# продукты в его аккаунте, с почтовым — рассылал бы письма, со Stripe — выписывал
# счёт. Пустое значение читается кодом как «ключа нет».
_DEMO_SECRET_FIELDS = (
    "github_token", "figma_token", "producthunt_token",
    "vercel_token", "netlify_token", "render_api_key", "render_public_repo_token",
    "hf_token", "supabase_access_token",
    "stripe_secret_key", "stripe_api_key", "stripe_webhook_secret",
    "publish_telegram_token", "publish_telegram_chat_id",
    "publish_email_smtp_host", "publish_email_user", "publish_email_password",
    "publish_email_from", "publish_email_to",
    "mail_api_key", "mail_api_secret",
    "unsubscribe_secret", "admin_token", "tenant_api_keys",
    "plausible_api_key", "umami_api_key", "goatcounter_token",
    "outreach_twogis_api_key", "outreach_yelp_api_key",
)
# Переключатели побочных эффектов: аноним ничего не публикует и никому не пишет.
_DEMO_OFF_FIELDS = (
    "producthunt_publish_enabled", "outreach_enabled", "outreach_live_search",
    "outreach_enrich", "accounts_enabled", "auth_email_link",
)
# Провайдеры моделей: пустой ключ и выключенный флаг — даже если какой-то путь
# забудет про `llm_backend`, платный вызов из анонимного запроса не выйдет.
_PROVIDER_FIELDS = (
    "ollama", "openrouter", "gemini", "claude", "gpt", "grok", "deepseek", "kimi", "custom",
)


def public_demo_settings(settings: Any, tenant: str) -> Any:
    """Публичный стенд: аноним получает демо-профиль, ключ владельца — настоящий.

    Демо-профиль — это не только `mock`-LLM (иначе любой прохожий запускал бы
    платные вызовы провайдеров, как только в секретах хостинга появились
    настоящие ключи), но и пустые секреты владельца: аноним не должен уметь
    развернуть продукт в его аккаунте, отправить письмо или выписать счёт.

    Возвращаем КОПИЮ: владелец с ключом в том же процессе (и кэш `get_settings()`)
    должны получить настоящую модель и свои токены.
    """
    if tenant or not getattr(settings, "public_demo", False):
        return settings
    update: dict[str, Any] = {"llm_backend": "mock", "notion": {}, "telegram": {}}
    for field in _DEMO_SECRET_FIELDS:
        if hasattr(settings, field):
            update[field] = ""
    for field in _DEMO_OFF_FIELDS:
        if hasattr(settings, field):
            update[field] = False
    for field in _PROVIDER_FIELDS:
        provider = getattr(settings, field, None)
        if provider is not None and hasattr(provider, "model_copy"):
            update[field] = provider.model_copy(update={"api_key": "", "enabled": False})
    return settings.model_copy(update=update)


@app.middleware("http")
async def _api_key_guard(request: Request, call_next):
    """Auth + scopes + rate limit для публичного API (fail-closed)."""
    settings = get_settings()
    path = request.url.path
    public_demo = bool(getattr(settings, "public_demo", False))
    if not settings.require_api_key and not public_demo:
        return await call_next(request)
    if (
        not path.startswith("/api")
        or path in _API_KEY_EXEMPT
        or path.startswith(_PUBLIC_SHOWCASE_PREFIX)
        or path.startswith(_PUBLIC_SHARE_PREFIX)
    ):
        return await call_next(request)

    raw_tenant = (request.headers.get(TENANT_HEADER) or "").strip().lower()
    if not raw_tenant:
        raw_tenant = _tenant_from_key(settings, _bearer_token(request))
    if not raw_tenant:
        if public_demo:
            return await _demo_through(request, call_next, settings)
        return _cors_error(
            request,
            {"detail": f"{TENANT_HEADER} обязателен при включённых API-ключах"},
            401,
        )
    keys = _tenant_keys(settings)
    if not keys:
        return _cors_error(
            request,
            {"detail": "Нет ни ключей FACTORY_TENANT_API_KEYS, ни аккаунтов — API закрыт"},
            503,
        )
    if not re.fullmatch(r"[a-z0-9][a-z0-9_-]{0,63}", raw_tenant):
        return _cors_error(request, {"detail": f"Недопустимый {TENANT_HEADER}"}, 400)

    record = keys.get(raw_tenant)
    if record is None:
        return _cors_error(request, {"detail": f"Тенант {raw_tenant} не зарегистрирован"}, 403)
    if not record.matches(_bearer_token(request)):
        return _cors_error(
            request, {"detail": "Неверный или отсутствующий API-ключ тенанта"}, 401,
        )

    scope = required_scope(request.method, path)
    if not record.allows(scope):
        return _cors_error(
            request,
            {"detail": f"Ключу не разрешён scope '{scope}'"},
            403,
        )

    allowed, reason, limit_headers = _rate_limiter.check(
        raw_tenant,
        rps=settings.api_rate_limit_rps,
        daily_quota=settings.api_daily_quota,
    )
    if not allowed:
        response = _cors_error(request, {"detail": f"API limit: {reason}"}, 429)
        for key, value in limit_headers.items():
            response.headers[key] = value
        return response

    response = await call_next(request)
    for key, value in limit_headers.items():
        response.headers.setdefault(key, value)
    return response


@app.middleware("http")
async def _request_metrics(request: Request, call_next):
    """Латентность/коды ответов + JSON-лог запроса и X-Request-Id."""
    request_id = request.headers.get("X-Request-Id") or uuid4().hex[:12]
    started = time.perf_counter()
    response = await call_next(request)
    elapsed_ms = (time.perf_counter() - started) * 1000
    _api_metrics.record(request.url.path, request.method, response.status_code, elapsed_ms)
    response.headers["X-Request-Id"] = request_id
    logger.info(
        "api_request %s",
        json.dumps({
            "request_id": request_id,
            "method": request.method,
            "path": request.url.path,
            "status": response.status_code,
            "duration_ms": round(elapsed_ms, 2),
        }, ensure_ascii=False),
    )
    return response


@app.middleware("http")
async def _version_alias(request: Request, call_next):
    """`/api/v1/...` -> `/api/...` (переходный алиас без дублирования роутов)."""
    path = request.scope.get("path", "")
    if path.startswith("/api/v1/") and not path.endswith("/openapi.json"):
        request.scope["path"] = "/api/" + path[len("/api/v1/"):]
    return await call_next(request)


@app.middleware("http")
async def _cors_guard(request: Request, call_next):
    """CORS для сторонних разработчиков: только разрешённые Origin."""
    origin = _allowed_origin(request)
    if request.method == "OPTIONS" and origin:
        response = JSONResponse({}, status_code=200)
        for key, value in _CORS_HEADERS.items():
            response.headers[key] = value
        return _apply_cors(request, response)
    return _apply_cors(request, await call_next(request))


def settings_for(request: Request):
    """Настройки запроса: тенант из заголовка или глобальные (+ демо-режим стенда)."""
    tenant = resolve_tenant(request)
    base = get_tenant_settings(tenant) if tenant else get_settings()
    return public_demo_settings(base, tenant)


def graph_for(request: Request) -> FactoryGraph:
    """Граф запроса: на настройках тенанта, глобальных или демо-стенда."""
    return create_factory_graph(resolve_tenant(request), settings_for(request))


def _enforce_global_parallelism(settings: Any, thread_id: str) -> None:
    """Глобальный потолок процесса: сумма активных потоков всех тенантов.

    `max_parallel_projects` — ресурсный лимит (CPU/память/LLM-коннекты),
    а не квота владельца. Считается по всем чекпоинт-БД: глобальной и
    каждой `data/tenants/*/checkpoints.sqlite3`, иначе тенант обходил бы
    потолок, работая в своём изолированном хранилище.

    L75: при включённой очереди (`FACTORY_DATABASE_URL`) этот потолок не
    применяется. Параллельность задаёт число воркеров (`factory worker
    --workers N`), забег в очереди ждёт своей очереди, а забег на гейте
    слот не занимает — 429 здесь только мешал бы.
    """
    limit = getattr(settings, "max_parallel_projects", 0)
    if not limit:
        return
    if run_queue.enabled():
        return
    if thread_id in _list_threads(settings):
        return  # resume существующего потока слот не занимает
    active = _count_active_threads_all_tenants(settings)
    if active >= limit:
        raise HTTPException(
            status_code=429,
            detail=(
                f"Достигнут потолок параллельных проектов процесса: {active}/{limit}. "
                "Дождитесь завершения текущих или увеличьте FACTORY_MAX_PARALLEL_PROJECTS."
            ),
        )


def _count_active_threads_all_tenants(settings: Any) -> int:
    """Активные потоки по глобальной БД и по всем тенантам.

    Корень тенантов — `FACTORY_TENANTS_ROOT` (`data/tenants` по умолчанию):
    `ensure_tenant_paths` всегда сдвигает хранилища именно туда, независимо от
    `FACTORY_WORKDIR_ROOT`.
    """
    total = _count_active_threads(get_settings())
    tenants_root = Path(get_settings().tenants_root)
    if not tenants_root.exists():
        return total
    for db in tenants_root.glob("*/checkpoints.sqlite3"):
        total += _count_active_threads(_SettingsShim(db))
    return total


class _SettingsShim:
    """Минимальный носитель checkpoint_db_path для _count_active_threads."""

    def __init__(self, db: Path):
        self.checkpoint_db_path = db


def _enforce_project_quota(settings: Any, thread_id: str) -> None:
    """Квота тенанта: не дать запустить больше проектов, чем разрешено.

    `max_projects_per_tenant=0` -> без ограничения. Повторный запуск уже
    существующего потока квоту не расходует (это resume, а не новый проект).
    """
    limit = getattr(settings, "max_projects_per_tenant", 0)
    if not limit:
        return
    existing = _list_threads(settings)
    if thread_id in existing:
        return
    if len(existing) >= limit:
        raise HTTPException(
            status_code=429,
            detail=(
                f"Квота проектов исчерпана: {len(existing)}/{limit}. "
                "Завершите существующие проекты или увеличьте FACTORY_MAX_PROJECTS_PER_TENANT."
            ),
        )


def _spend_credit(request: Request, thread_id: str) -> None:
    """Списать один кредит забега за новый поток (L63).

    Кредиты есть только у аккаунта из UI. Тенант без аккаунта (ключ из
    `.env`), выключенные аккаунты и повторный запуск уже существующего потока
    (это resume, а не новый забег) кредит не расходуют. Нет кредитов -> 402:
    забег не начинается, ключ остаётся рабочим для чтения и resume.
    """
    settings = get_settings()
    store = _account_store(settings)
    if store is None:
        return
    tenant = resolve_tenant(request)
    if not tenant:
        return
    account = store.get(tenant)
    if account is None:
        return
    if thread_id in _list_threads(get_tenant_settings(tenant)):
        return
    ok, left = store.spend(tenant)
    if not ok:
        raise HTTPException(
            status_code=402,
            detail=(
                f"Кредиты забегов исчерпаны (осталось {left}). "
                f"Пополните: factory account grant {account.email} <сколько>"
            ),
        )


# ---------------------------------------------------------------------------
# Системные endpoints
# ---------------------------------------------------------------------------

@app.get("/api/health")
def health(request: Request) -> dict:
    """Проверка живости сервиса."""
    s = settings_for(request)
    return {
        "status": "ok",
        "env": s.env,
        "llm_backend": s.llm_backend,
        "auto_approve_gates": s.auto_approve_gates,
        "providers_enabled": s.provider_names(),
        "time": datetime.now(UTC).isoformat(),
    }


@app.get("/api/config")
def config_view(request: Request) -> dict:
    """Публичная (безопасная) часть конфигурации — без ключей."""
    s = settings_for(request)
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
        # Инфраструктура из коробки (L72): подключена ли БД для продуктов-приложений
        # — только «да/нет» и имена недостающих переменных, без токенов.
        "infra": infra_provision.status(s),
        # Пул инфраструктуры (L77): сколько готовых доступов фабрика может выдать
        # продукту прямо сейчас — только числа и путь, без строк подключения.
        "infra_pool": infra_pool.status(s),
        # Публичный инстанс (L74): куда пишутся журналы — файлы или Postgres.
        # URL базы (в нём пароль) наружу не отдаётся никогда: только «задан/нет».
        "journal": journal.status(),
        # Очередь забегов (L75): включена ли, глубина, кто держит слоты.
        "queue": run_queue.status(),
    }


@app.get("/api/queue")
def queue_view() -> dict:
    """Очередь забегов (L75): глубина, занятые слоты, последние забеги.

    Секретов здесь нет: URL базы (в нём пароль) не показывается никогда —
    только «включена/выключена» и причина отказа.
    """
    return run_queue.status()


@app.get("/api/runs/{run_id}")
def run_view(run_id: str) -> dict:
    """Один забег очереди по id (L75). 404 — если очереди нет или забега нет."""
    run = run_queue.get(run_id)
    if run is None:
        raise HTTPException(status_code=404, detail=f"Забег {run_id} не найден")
    return run.as_dict()


@app.post("/api/admin/reload-settings")
def reload_settings(request: Request) -> dict:
    """Ротация ключей без рестарта (Фаза 5+).

    Fail-closed: без `FACTORY_ADMIN_TOKEN` эндпоинт выключен (403),
    неверный/отсутствующий `X-Admin-Token` -> 401.
    """
    s = settings_for(request)
    token = request.headers.get("X-Admin-Token", "")
    if not s.admin_token:
        raise HTTPException(status_code=403, detail="reload выключен: FACTORY_ADMIN_TOKEN не задан")
    if not hmac.compare_digest(token, s.admin_token):
        raise HTTPException(status_code=401, detail="неверный X-Admin-Token")
    clear_settings_cache()
    fresh = settings_for(request)
    return {"status": "reloaded", "env": fresh.env, "llm_backend": fresh.llm_backend}


# ---------------------------------------------------------------------------
# Потоки (threads)
# ---------------------------------------------------------------------------

@app.get("/api/threads")
def list_threads(request: Request) -> dict:
    """Список потоков с кратким состоянием (для дашборда)."""
    s = settings_for(request)
    threads = _list_threads(s)
    g = graph_for(request)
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
def get_thread(thread_id: str, request: Request) -> dict:
    """Полное состояние потока (для страницы потока)."""
    g = graph_for(request)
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
            "market_analyses": [_market_dict(a) for a in (st.get("market_analyses") or [])],
            "growth_draft": st.get("growth_draft"),
            "marketing_kit": st.get("marketing_kit"),
            "publish_gate_id": st.get("publish_gate_id"),
            "published": st.get("published") or [],
            "leads": st.get("leads") or [],
            "outreach_draft": st.get("outreach_draft") or {},
            "outreach_log": st.get("outreach_log") or [],
            "feedback_report": st.get("feedback_report"),
            "feedback_gate_id": _safe_str(st.get("feedback_gate_id")),
            "feedback_cycles": st.get("feedback_cycles") or 0,
            "strategy": st.get("strategy"),
            "strategy_cycles": st.get("strategy_cycles") or 0,
            "swarm": st.get("swarm") or {},
            "workdir": _safe_str(st.get("workdir")),
            "files": _public_workdir(settings_for(request).workdir_root, summary["project_id"]),
            "audit_log": [_safe_str(x) for x in (st.get("audit_log") or [])],
            "qa_outcomes": st.get("qa_outcomes") or [],
            "design_spec": st.get("design_spec"),
            "design_gate_id": _safe_str(st.get("design_gate_id")),
            "verification_report": st.get("verification_report"),
            "verification_passed": bool(st.get("verification_passed")),
            "metrics": st.get("metrics"),
            "deploy_result": st.get("deploy_result"),
            "git_push": st.get("git_push"),
            "hosting_upgrade_gate_id": _safe_str(st.get("hosting_upgrade_gate_id")),
            "spend_gate_id": _safe_str(st.get("spend_gate_id")),
            "gates": gates,
            "pending_gates": [
                _gate_dict(x)
                for x in g.gates.list_gates(project_id=summary["project_id"], status="pending")
            ],
        }
    finally:
        g.close()


def _run_initial(req: RunRequest) -> dict:
    """Начальное состояние потока: бриф, своя идея и её источник (L58, L60)."""
    from factory.services.showcase import remix_source

    idea = " ".join(str(getattr(req, "idea", "") or "").split())
    # Ремейк засчитываем только вместе со своей идеей: без текста идеи фабрика
    # ищет идею сама и источник остаётся `ai`.
    remix_of = str(getattr(req, "remix_of", "") or "").strip() if idea else ""
    source = remix_source(remix_of) if remix_of else ""
    return {
        "project_id": req.thread_id,
        "thread_id": req.thread_id,
        "brief": req.brief,
        "user_idea": idea,
        "remix_of": remix_of if source else "",
        "idea_source": source or ("owner" if idea else "ai"),
    }


def _apply_pilot_spec(settings: Any, project_id: str, spec: str) -> dict:
    """L101: политика пилота гейтов на старте забега (или текущая, если спек пуст)."""
    from factory.services import gate_pilot

    if str(spec or "").strip():
        return gate_pilot.set_policy(settings.gates_dir, project_id, spec)
    return gate_pilot.payload(
        settings.gates_dir, project_id, default=getattr(settings, "gate_pilot", ""),
    )


@app.post("/api/threads/run")
def run_thread(req: RunRequest, request: Request) -> dict:
    """Запустить новый поток (ideation -> ... -> стоп на гейте)."""
    s = settings_for(request)
    tenant = resolve_tenant(request)
    _enforce_project_quota(s, req.thread_id)
    _enforce_global_parallelism(s, req.thread_id)
    _spend_credit(request, req.thread_id)
    # L101: владелец в начале говорит, какие гейты отдаёт ИИ, а какие оставляет себе.
    pilot = _apply_pilot_spec(s, req.thread_id, req.pilot)
    # L73: старт забега — знаменатель win rate в продуктовых метриках.
    product_metrics.record_run_started(s, req.thread_id, account=tenant)
    g = graph_for(request)
    try:
        out = g.run(req.thread_id, initial=_run_initial(req))
        return {
            "thread_id": req.thread_id,
            "phase": _safe_str(out.get("phase")),
            "idea_gate_id": _safe_str(out.get("idea_gate_id")),
            "pilot": pilot,
            "message": (
                "Поток остановлен: продукт не в свете (нужен гейт публикации или хостинг)"
                if out.get("phase") == "awaiting_release"
                else (
                    "Поток запущен"
                    if not out.get("idea_gate_id")
                    else "Поток остановлен на гейте идеи"
                )
            ),
            "state": _state_summary(req.thread_id, out or {}),
        }
    finally:
        g.close()


def _resume_via_queue(req: ResumeRequest, request: Request) -> dict:
    """L75: продолжение потока через общую очередь забегов.

    Забег, остановленный на гейте, лежит в `waiting_gate` — его возвращаем в
    `queued` (слот при этом был свободен, ожидание человека его не занимало).
    Если ждущего забега нет (поток начинали до включения очереди) — ставим
    новый: воркер вызовет `g.run(thread_id)` без начального состояния, то есть
    продолжит поток.
    """
    tenant = resolve_tenant(request)
    try:
        if run_queue.requeue_thread(req.thread_id):
            return {
                "thread_id": req.thread_id,
                "queued": True,
                "requeued": True,
                "message": "Забег возвращён в очередь: его возьмёт свободный воркер",
            }
        run = run_queue.put(
            req.thread_id, tenant=tenant, payload={"mode": "run", "initial": {}},
        )
    except run_queue.QueueUnavailable as exc:
        raise HTTPException(
            status_code=503, detail=f"Очередь забегов недоступна: {exc}",
        ) from exc
    return {
        "thread_id": req.thread_id,
        "queued": True,
        "requeued": False,
        "run_id": run.run_id,
        "job_id": run.run_id,
        "status_url": f"/api/jobs/{run.run_id}",
        "events_url": f"/api/jobs/{run.run_id}/events",
        "message": "Забег поставлен в очередь: его возьмёт свободный воркер",
    }


@app.post("/api/threads/resume")
def resume_thread(req: ResumeRequest, request: Request) -> dict:
    """Продолжить поток (после решения гейта).

    L75: при включённой очереди продолжение — это забег в очереди, а не поток
    веб-процесса. Забег, ждавший гейта (`waiting_gate`), возвращается в очередь
    (`requeue`) и его берёт свободный воркер; если ждущего забега нет — ставим
    новый.
    """
    if run_queue.enabled():
        return _resume_via_queue(req, request)
    g = graph_for(request)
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


@app.post("/api/threads/run-async", status_code=202)
def run_thread_async(req: AsyncRunRequest, request: Request) -> dict:
    """Запуск в фоне: клиент сразу получает job_id, результат — polling/SSE/webhook."""
    s = settings_for(request)
    tenant = resolve_tenant(request)
    _enforce_project_quota(s, req.thread_id)
    _enforce_global_parallelism(s, req.thread_id)
    _spend_credit(request, req.thread_id)
    # L73: старт забега — знаменатель win rate в продуктовых метриках.
    product_metrics.record_run_started(s, req.thread_id, account=tenant)
    if req.webhook_url:
        ok, reason = webhook_allowed(req.webhook_url)
        if not ok:
            raise HTTPException(status_code=400, detail=f"webhook_url отклонён: {reason}")

    # L75: очередь включена (есть общая база) — забег ставим в неё, а не
    # поднимаем поток веб-процесса. Выполнит его воркер (`factory worker`),
    # и тогда же освободит слот, если забег остановится на гейте.
    if run_queue.enabled():
        try:
            run = run_queue.put(
                req.thread_id,
                tenant=tenant,
                payload={
                    "mode": "run",
                    "initial": _run_initial(req),
                    "webhook_url": req.webhook_url,
                    "enqueued_at": datetime.now(UTC).isoformat(),
                },
            )
        except run_queue.QueueUnavailable as exc:
            raise HTTPException(
                status_code=503, detail=f"Очередь забегов недоступна: {exc}",
            ) from exc
        return {
            "job_id": run.run_id,
            "run_id": run.run_id,
            "thread_id": req.thread_id,
            "status": "queued",
            "queue": "postgres",
            "status_url": f"/api/jobs/{run.run_id}",
            "events_url": f"/api/jobs/{run.run_id}/events",
        }

    job = _jobs.create(req.thread_id)

    def _work() -> dict:
        # `s` уже учитывает демо-режим стенда: аноним получает mock, ключ — настоящую модель.
        g = create_factory_graph(tenant, s)
        # L76: «театр шагов» — каждый узел графа становится строкой ленты, а не
        # тишиной на минуту: человек видит, что происходит, пока забег идёт.
        with run_trace.watch(s, run_id=job.job_id, thread_id=req.thread_id) as on_step:
            try:
                out = g.run(
                    req.thread_id, initial=_run_initial(req), on_step=on_step,
                )
                return {
                    "thread_id": req.thread_id,
                    "phase": _safe_str(out.get("phase")),
                    "idea_gate_id": _safe_str(out.get("idea_gate_id")),
                    "state": _state_summary(req.thread_id, out or {}),
                }
            finally:
                g.close()

    _jobs.start(job, _work, webhook_url=req.webhook_url)
    return {
        "job_id": job.job_id,
        "thread_id": req.thread_id,
        "status": "queued",
        "status_url": f"/api/jobs/{job.job_id}",
        "events_url": f"/api/jobs/{job.job_id}/events",
    }


def _job_payload(job_id: str) -> dict | None:
    """Задание из памяти веб-процесса или забег из общей очереди (L75).

    Один формат на оба источника: SPA и SSE не должны знать, поднят забег
    потоком процесса или его выполняет воркер. `None` — нет ни там, ни там.
    """
    job = _jobs.get(job_id)
    if job is not None:
        return job.as_dict()
    run = run_queue.get(job_id)
    if run is not None:
        return run.as_job_dict()
    return None


@app.get("/api/jobs/{job_id}")
def get_job(job_id: str) -> dict:
    payload = _job_payload(job_id)
    if payload is None:
        raise HTTPException(status_code=404, detail=f"Задание {job_id} не найдено")
    return payload


@app.get("/api/jobs/{job_id}/steps")
def job_steps(job_id: str, request: Request) -> dict:
    """L76: шаги забега — какой узел графа уже отработал и что изменилось.

    Работает и для забега из очереди: шаги пишет тот процесс, который его
    исполняет (`factory worker`), а читает веб — через общий журнал (L74).
    """
    settings = settings_for(request)
    payload = run_trace.steps_payload(settings, job_id)
    if _job_payload(job_id) is None and not payload["count"]:
        raise HTTPException(status_code=404, detail=f"Задание {job_id} не найдено")
    return payload


@app.get("/api/jobs/{job_id}/events")
def job_events(job_id: str, request: Request) -> StreamingResponse:
    """SSE-поток задания: статус + шаги графа до завершения (L76, ~5 минут).

    В одном потоке два вида кадров: `event: step` — шаг узла (лента «театра
    шагов») и обычный `data:` — статус задания, как раньше. Забег в очереди
    (L75) исполняется другим процессом, поэтому шаги читаются из журнала.
    """
    settings = settings_for(request)
    if _job_payload(job_id) is None and not run_trace.read(settings, job_id):
        raise HTTPException(status_code=404, detail=f"Задание {job_id} не найдено")

    async def _stream():
        seen = 0
        for _ in range(600):
            steps = run_trace.read(settings, job_id)
            for step in steps[seen:]:
                yield run_trace.sse(step)
            seen = max(seen, len(steps))
            payload = _job_payload(job_id)
            yield sse_payload(payload if payload is not None else {"status": "not_found"})
            if payload is not None and payload.get("status") in ("done", "error"):
                return
            await asyncio.sleep(0.5)

    return StreamingResponse(_stream(), media_type="text/event-stream")


# ---------------------------------------------------------------------------
# L96: набросок за секунды — суть и выгоды человеческим языком
# ---------------------------------------------------------------------------

class SketchRequest(BaseModel):
    """Запрос наброска: идея, куда его положить и звать ли модель (L96)."""

    idea: str = Field(min_length=1, max_length=2000)
    project_id: str = Field(default="", max_length=120)
    enrich: bool = False
    provider: str = Field(default="", max_length=40)


@app.post("/api/sketch")
def sketch_endpoint(req: SketchRequest, request: Request) -> dict:
    """Набросок проекта: суть и выгоды за миллисекунды (L96).

    Черновик отдаётся всегда и сразу — он детерминированный и без сети.
    `enrich=true` добавляет уточнение моделью: не успела за `SKETCH_TIMEOUT` —
    ответ всё равно есть, а в `note` написано, почему он черновой.
    Если передан `project_id` с живым черновиком, набросок встаёт на страницу
    превью (`first_paint.set_sketch`) — человек увидит уточнённую суть.
    """
    from factory.services import first_paint
    from factory.services import sketch as sk

    idea = " ".join((req.idea or "").split())
    if not idea:
        raise HTTPException(status_code=400, detail="Нужна идея: что строим?")
    s = settings_for(request)
    llm = None
    if req.enrich:
        from factory.llm import LLMClient

        llm = LLMClient(s)
    result = sk.sketch_of(
        idea, llm=llm, provider=(req.provider or None), timeout_seconds=sk.LLM_TIMEOUT_SECONDS
    )
    stored = False
    if req.project_id:
        stored = first_paint.set_sketch(s.workdir_root, req.project_id, result) is not None
    payload = result.as_dict()
    payload["stored"] = stored
    payload["preview_url"] = (
        f"/preview/{req.project_id}/" if req.project_id else ""
    )
    payload["enrich_timeout_s"] = sk.LLM_TIMEOUT_SECONDS
    return payload


# ---------------------------------------------------------------------------
# L69: быстрый старт — один ввод, живой превью, авто-деплой
# ---------------------------------------------------------------------------

class QuickStartRequest(BaseModel):
    """Быстрый старт: одна идея своими словами (L69)."""

    idea: str = Field(min_length=1, max_length=2000)
    thread_id: str = Field(default="", max_length=120)
    remix_of: str = Field(default="", max_length=120)
    # L101: выборочный пилот гейтов («all», «none», «ai:…», «all;human:spend_approval»).
    pilot: str = Field(default="", max_length=300)


def _with_trusted_gates(settings: Any) -> Any:
    """Копия настроек с доверенным профилем гейтов (L69).

    Копия, а не мутация: доверенный профиль принадлежит одному забегу и не
    должен протекать в следующие через кэш `get_settings()`. Если объект не
    pydantic-настройки, возвращаем как есть — тогда политика просто выключена
    (fail-closed: без доверия гейты остаются человеку).
    """
    try:
        return settings.model_copy(update={"trusted_gates": True})
    except Exception:  # noqa: BLE001 — шим/тестовый дабл без model_copy
        return settings


@app.post("/api/quickstart", status_code=202)
def quickstart(req: QuickStartRequest, request: Request) -> dict:
    """Быстрый старт: идея -> забег -> живой превью -> авто-деплой (L69).

    Гейты остаются, но включается доверенный профиль: идея и траты забега
    решаются политикой владельца (он нажал старт) с записью в аудит, а
    публикация, макет и изменения продукта — всегда человек (раздел 0в).
    """
    from factory.services import quickstart as qs

    idea = " ".join((req.idea or "").split())
    if not idea:
        raise HTTPException(status_code=400, detail="Нужна идея: что строим?")
    s = settings_for(request)
    tenant = resolve_tenant(request)
    thread_id = req.thread_id or qs.new_thread_id()
    _enforce_project_quota(s, thread_id)
    _enforce_global_parallelism(s, thread_id)
    _spend_credit(request, thread_id)
    # L101: пилот гейтов решает, что на этом забеге отдано ИИ (владелец сказал).
    pilot = _apply_pilot_spec(s, thread_id, req.pilot)
    trusted = _with_trusted_gates(s)
    # L73: секундомер TTFV — от нажатия «собрать» до живого превью.
    t0 = time.monotonic()
    product_metrics.record_run_started(trusted, thread_id, account=tenant)
    # L86: первый пиксель — черновик превью пишется сразу, до всякого графа и
    # до очереди. Детерминированно, без LLM: владелец видит свои слова по
    # адресу превью через миллисекунды, а не через минуты забега.
    draft = first_paint.write_draft(trusted.workdir_root, thread_id, idea)
    if draft is not None:
        product_metrics.record_first_paint(
            trusted, thread_id, time.monotonic() - t0, account=tenant,
        )

    # L75: очередь включена — забег быстрого старта тоже уходит в общую очередь.
    # Воркер повторит весь путь: граф, авто-деплой, превью и секундомер TTFV.
    if run_queue.enabled():
        try:
            run = run_queue.put(
                thread_id,
                tenant=tenant,
                payload={
                    "mode": "quickstart",
                    "initial": _run_initial(RunRequest(
                        thread_id=thread_id, idea=idea, remix_of=req.remix_of,
                    )),
                    "enqueued_at": datetime.now(UTC).isoformat(),
                },
            )
        except run_queue.QueueUnavailable as exc:
            raise HTTPException(
                status_code=503, detail=f"Очередь забегов недоступна: {exc}",
            ) from exc
        return {
            "job_id": run.run_id,
            "run_id": run.run_id,
            "thread_id": thread_id,
            "status": "queued",
            "queue": "postgres",
            "preview_url": qs.preview_url(thread_id),
            "public_url": _public_address(request, trusted.workdir_root, thread_id),
            "draft": bool(draft),
            "gates": qs.trusted_profile(trusted),
            "pilot": pilot,
            "status_url": f"/api/jobs/{run.run_id}",
            "events_url": f"/api/jobs/{run.run_id}/events",
        }

    job = _jobs.create(thread_id)

    def _work() -> dict:
        g = create_factory_graph(tenant, trusted)
        with run_trace.watch(trusted, run_id=job.job_id, thread_id=thread_id) as on_step:

            def live_step(node: str, update: Any) -> None:
                """L87: шаг идёт и в журнал, и в живой черновик превью."""
                on_step(node, update)
                first_paint.record_step(trusted.workdir_root, thread_id, node, update)

            try:
                out = g.run(
                    thread_id,
                    initial=_run_initial(RunRequest(
                        thread_id=thread_id, idea=idea, remix_of=req.remix_of,
                    )),
                    on_step=live_step,
                )
                deploy = qs.auto_deploy(trusted, thread_id, out or {})
                entry = qs.preview_entry(trusted.workdir_root, thread_id)
                if entry:
                    # L86: настоящий продукт собран — обещание-черновик снимаем.
                    first_paint.retire_draft(trusted.workdir_root, thread_id)
                    # L73: живой превью — первый результат продукта, это и есть TTFV.
                    product_metrics.record_preview_ready(
                        trusted, thread_id, time.monotonic() - t0, account=tenant,
                    )
                return {
                    "thread_id": thread_id,
                    "phase": _safe_str(out.get("phase")),
                    "idea_gate_id": _safe_str(out.get("idea_gate_id")),
                    "preview_url": qs.preview_url(thread_id),
                    "preview_entry": entry,
                    "deploy": deploy,
                }
            finally:
                g.close()

    _jobs.start(job, _work)
    return {
        "job_id": job.job_id,
        "thread_id": thread_id,
        "status": "queued",
        "preview_url": qs.preview_url(thread_id),
        "public_url": _public_address(request, trusted.workdir_root, thread_id),
        "draft": bool(draft),
        "gates": qs.trusted_profile(trusted),
        "pilot": pilot,
        "status_url": f"/api/jobs/{job.job_id}",
        "events_url": f"/api/jobs/{job.job_id}/events",
    }


@app.get("/api/quickstart/{project_id}")
def quickstart_status(project_id: str, request: Request) -> dict:
    """Готов ли живой превью быстрого старта: какой файл показываем (L69).

    С L86 различает три состояния: продукт собран (`ready`), показан черновик
    (`draft`) или ничего нет. Адрес превью непустой в первых двух случаях.

    С L88 рядом с относительным `preview_url` есть `public_url` — тот же адрес
    с доменом и HTTPS (готовый к отправке в мессенджер), и блок `share`:
    ссылки площадок, короткая `/r/<id>` для релиза в свете и подпись. Черновик
    адрес имеет, а `share` — нет: обещанием делиться нельзя.
    """
    from factory.services import quickstart as qs

    s = settings_for(request)
    view = qs.preview_view(s.workdir_root, project_id)
    base = _share_base(request)
    # L90: привязанный свой домен главнее площадки — он и есть публичный адрес.
    own = custom_domain.url(s, project_id)
    return {
        "project_id": project_id,
        "ready": view["kind"] == "product",
        "entry": view["entry"],
        "draft": view["kind"] == "draft",
        "preview_url": view["url"],
        "public_url": share.address(
            s.workdir_root, project_id, base_url=base, custom_url=own,
        )["url"],
        "share": share.share_data(
            s.workdir_root, project_id, base_url=base, custom_url=own,
        ),
        "custom_domain": own,
        "gates": qs.trusted_profile(_with_trusted_gates(s)),
    }


def _preview_missing(project_id: str) -> str:
    """Честная страница «превью пока нет» (продукт ещё не собрался)."""
    return (
        "<!DOCTYPE html><html lang=\"ru\"><head><meta charset=\"utf-8\">"
        "<meta name=\"viewport\" content=\"width=device-width, initial-scale=1\">"
        f"<title>Превью {html.escape(project_id)}</title></head>"
        "<body style=\"font-family:system-ui,sans-serif;max-width:640px;margin:15vh auto;"
        "padding:0 20px;line-height:1.5\">"
        f"<h1>Превью {html.escape(project_id)} ещё не собрано</h1>"
        "<p>Продукт появляется после этапа макета и разработки. Загляните в поток "
        "на дашборде: если он ждёт решения на гейте, примите его — и превью "
        "откроется.</p></body></html>"
    )


@app.get("/preview/{project_id}")
def preview_root(project_id: str, request: Request) -> Response:
    """Живой превью продукта в браузере (L69): вход — redirect на файл.

    С L86, пока продукта нет, по этому же адресу показывается черновик из слов
    идеи (`first_paint`): владелец видит обещание за миллисекунды. Черновик
    устаревает (`STALE_SECONDS`) и не отдаётся вместо продукта — тогда снова
    честная страница «ещё не собрано».
    """
    from factory.services import quickstart as qs

    s = settings_for(request)
    view = qs.preview_view(s.workdir_root, project_id)
    if view["kind"] == "product":
        return RedirectResponse(url=f"/preview/{project_id}/{view['entry']}", status_code=307)
    if view["kind"] == "draft":
        return HTMLResponse(first_paint.read_draft(s.workdir_root, project_id))
    return HTMLResponse(_preview_missing(project_id), status_code=404)


@app.get("/preview/{project_id}/{path:path}")
def preview_file(project_id: str, path: str, request: Request) -> Response:
    """Файл превью: только статика продукта по allowlist (L69).

    Fail-closed: `.git`, `state.json`, `*.py`, `*.json`, `.env`, выход за каталог
    проекта и скрытые части пути не отдаются никогда.
    """
    from factory.services import quickstart as qs

    s = settings_for(request)
    target = qs.preview_asset(s.workdir_root, project_id, path)
    if target is None:
        raise HTTPException(status_code=404, detail="Файл превью не найден")
    return FileResponse(target)


# ---------------------------------------------------------------------------
# L82: чат-правки продукта — слово → дифф → превью → деплой
# ---------------------------------------------------------------------------

class ChatEditRequest(BaseModel):
    """Правка продукта словами владельца (L82)."""

    project_id: str = Field(min_length=1, max_length=120)
    message: str = Field(min_length=1, max_length=2000)
    deploy: bool = False


@app.post("/api/chat")
def chat_edit_endpoint(req: ChatEditRequest, request: Request) -> dict:
    """Слово владельца -> правки файлов -> дифф -> живой превью -> деплой (L82).

    Ход синхронный: один вызов модели и запись статики продукта. Превью после
    этого открывается сразу — пересобирать конвейер не нужно. Деплой — только
    по флагу `deploy`, и без токена хостинга он честно `skipped`.
    """
    from factory.llm import LLMClient
    from factory.services import chat_edit as ce

    s = settings_for(request)
    result = ce.chat_edit(
        s.workdir_root, req.project_id, req.message, LLMClient(s),
        settings=s, deploy=req.deploy,
    )
    return result.model_dump()


@app.get("/api/chat/{project_id}")
def chat_history_endpoint(
    project_id: str, request: Request, limit: int = Query(default=20, ge=1, le=100),
) -> dict:
    """История чат-правок проекта и готовность живого превью (L82)."""
    from factory.services import chat_edit as ce

    s = settings_for(request)
    return ce.history_payload(s.workdir_root, project_id, limit=limit)


@app.post("/api/chat/{project_id}/revert")
def chat_revert_endpoint(project_id: str, request: Request) -> dict:
    """Откат последней чат-правки по «до-снимку» (L82)."""
    from factory.services import chat_edit as ce

    s = settings_for(request)
    out = ce.revert_last(Path(s.workdir_root) / project_id)
    out["project_id"] = project_id
    out["preview_url"] = ce.history_payload(s.workdir_root, project_id, limit=1)["preview_url"]
    return out


# ---------------------------------------------------------------------------
# L92: визуальный редактор — перетащить элемент вместо «написать в чат»
# ---------------------------------------------------------------------------

class VisualApplyRequest(BaseModel):
    """Пачка визуальных операций над разметкой продукта (L92)."""

    project_id: str = Field(min_length=1, max_length=120)
    ops: list[dict] = Field(default_factory=list, max_length=24)
    file: str = Field(default="", max_length=200)
    deploy: bool = False


@app.get("/api/visual/{project_id}")
def visual_outline_endpoint(project_id: str, request: Request, file: str = "") -> dict:
    """Блоки страницы продукта для панели редактора (L92).

    Только чтение: парсер разметки детерминированный, модель не вызывается.
    """
    from factory.services import visual_edit as ve

    s = settings_for(request)
    return ve.outline_payload(s.workdir_root, project_id, file=file)


@app.post("/api/visual/apply")
def visual_apply_endpoint(req: VisualApplyRequest, request: Request) -> dict:
    """Применить визуальные операции: дифф → проверки → превью → деплой (L92).

    Тот же путь, что у чат-правок L82 (`apply_edits`, `run_checks`, `deploy_now`,
    история и откат), только операции детерминированные — без вызова модели.
    """
    from factory.services import visual_edit as ve

    s = settings_for(request)
    result = ve.apply_ops(
        s.workdir_root, req.project_id, req.ops,
        file=req.file, deploy=req.deploy, settings=s,
    )
    return result.model_dump()


@app.get("/edit/{project_id}", response_class=HTMLResponse)
def visual_edit_page(project_id: str, request: Request) -> HTMLResponse:
    """Страница визуального редактора: панель блоков, превью, дифф (L92)."""
    from factory.services import visual_edit as ve

    s = settings_for(request)
    return HTMLResponse(ve.page(s.workdir_root, project_id))


# ---------------------------------------------------------------------------
# L93: конструктор данных и правил — перетащить поле → роут → превью
# ---------------------------------------------------------------------------

class BackendApplyRequest(BaseModel):
    """Пачка операций конструктора данных над схемой и роутами продукта (L93)."""

    project_id: str = Field(min_length=1, max_length=120)
    ops: list[dict] = Field(default_factory=list, max_length=16)
    deploy: bool = False


@app.get("/api/backend/{project_id}")
def backend_outline_endpoint(project_id: str, request: Request) -> dict:
    """Таблицы, доступ и связность API продукта для панели «Данные и правила» (L93).

    Только чтение: схема разбирается детерминированным парсером, модель не нужна.
    """
    from factory.services import backend_edit as be

    s = settings_for(request)
    return be.outline_payload(s.workdir_root, project_id)


@app.post("/api/backend/apply")
def backend_apply_endpoint(req: BackendApplyRequest, request: Request) -> dict:
    """Применить операции конструктора данных: схема → роуты → тесты продукта (L93).

    Идёт тем же путём, что чат-правки L82 (`apply_edits`, `run_checks`, `deploy_now`,
    история и откат). Если тесты продукта были зелёными и упали после правки — ход
    отменяется автоматически.
    """
    from factory.services import backend_edit as be

    s = settings_for(request)
    result = be.apply_ops(
        s.workdir_root, req.project_id, req.ops,
        deploy=req.deploy, settings=s,
    )
    return result.model_dump()


@app.get("/edit/{project_id}/backend", response_class=HTMLResponse)
def backend_edit_page(project_id: str, request: Request) -> HTMLResponse:
    """Страница «Данные и правила»: таблицы, поля, роуты и применение пачкой (L93)."""
    from factory.services import backend_edit as be

    s = settings_for(request)
    return HTMLResponse(be.page(s.workdir_root, project_id))


# ---------------------------------------------------------------------------
# L94: браузерный визуальный цикл — скриншот → дифф → находка
# ---------------------------------------------------------------------------


@app.post("/api/browser-check/{project_id}")
def browser_check_endpoint(
    project_id: str,
    request: Request,
    rebaseline: bool = Query(default=False, description="Переснять эталон скриншотов"),
) -> dict:
    """Прогнать браузерный цикл по проекту и вернуть отчёт (L94).

    Тот же судья, что работает в верификаторе: два экрана, попиксельный дифф с
    замороженным эталоном и находки с адресом. Прогон честный: без playwright
    или без стартовой страницы вердикт будет `skipped`, а не «всё хорошо».
    """
    from factory.services.browser_verify import BrowserVerifier

    s = settings_for(request)
    verifier = BrowserVerifier(
        enabled=True,
        timeout_seconds=s.browser_timeout_seconds,
        diff_threshold_pct=s.browser_diff_threshold_pct,
        rebaseline=rebaseline or s.browser_rebaseline,
    )
    report = verifier.run(Path(s.workdir_root) / project_id, project_id=project_id)
    return report.model_dump()


# ---------------------------------------------------------------------------
# L95: живое окружение разработки — dev-сервер, live-reload и git-цикл
# ---------------------------------------------------------------------------

class LiveCheckpointRequest(BaseModel):
    """Точка на таймлайне продукта (коммит из живого окружения)."""

    message: str = Field(default="", max_length=200)


class LiveRestoreRequest(BaseModel):
    """Возврат продукта к точке таймлайна."""

    sha: str = Field(min_length=4, max_length=64)


@app.get("/live/{project_id}", response_class=HTMLResponse)
def live_dev_page(project_id: str, request: Request) -> HTMLResponse:
    """Страница живого окружения: dev-сервер, превью и git-цикл рядом (L95)."""
    from factory.services import live_dev as ld

    return HTMLResponse(ld.page(project_id))


@app.post("/api/live/{project_id}/start")
def live_start_endpoint(project_id: str, request: Request) -> dict:
    """Поднять dev-сервер продукта на loopback (идемпотентно, один на проект)."""
    from factory.services import live_dev as ld

    s = settings_for(request)
    try:
        return ld.start_server(s.workdir_root, project_id)
    except ld.LiveDevError as exc:
        raise HTTPException(status_code=400, detail=str(exc))


@app.post("/api/live/{project_id}/stop")
def live_stop_endpoint(project_id: str) -> dict:
    """Остановить dev-сервер продукта."""
    from factory.services import live_dev as ld

    return ld.stop_server(project_id)


@app.get("/api/live/{project_id}/status")
def live_status_endpoint(project_id: str) -> dict:
    """Статус живого сервера: адрес, ревизия, что изменилось, число страниц."""
    from factory.services import live_dev as ld

    return ld.server_status(project_id)


@app.get("/api/live/{project_id}/timeline")
def live_timeline_endpoint(
    project_id: str,
    request: Request,
    limit: int = Query(default=20, ge=1, le=100),
) -> dict:
    """Точки таймлайна продукта (коммиты, новый сверху) — git-цикл L95."""
    from factory.services import live_dev as ld

    s = settings_for(request)
    items = ld.timeline(Path(s.workdir_root) / project_id, limit=limit)
    return {"project_id": project_id, "items": [item.as_dict() for item in items]}


@app.post("/api/live/{project_id}/checkpoint")
def live_checkpoint_endpoint(
    project_id: str, request: Request, req: LiveCheckpointRequest,
) -> dict:
    """Закоммитить текущее состояние продукта — точка на таймлайне (L95)."""
    from factory.services import live_dev as ld

    s = settings_for(request)
    return ld.checkpoint(Path(s.workdir_root) / project_id, message=req.message)


@app.post("/api/live/{project_id}/restore")
def live_restore_endpoint(project_id: str, request: Request, req: LiveRestoreRequest) -> dict:
    """Вернуть файлы продукта к точке таймлайна (история не переписывается)."""
    from factory.services import live_dev as ld

    s = settings_for(request)
    return ld.restore(Path(s.workdir_root) / project_id, req.sha)


# ---------------------------------------------------------------------------
# L97: IDE в браузере — дерево, редактор, проверки, git и превью
# ---------------------------------------------------------------------------

class IdeSaveRequest(BaseModel):
    """Сохранение файла из редактора IDE (L97)."""

    path: str = Field(min_length=1, max_length=400)
    text: str = Field(default="", max_length=600_000)


class IdeCheckRequest(BaseModel):
    """Проверки из IDE: какие файлы и звать ли проектный CI (L97)."""

    paths: list[str] = Field(default_factory=list)
    deep: bool = False


class IdeCommitRequest(BaseModel):
    """Точка на таймлайне из IDE — только по явному нажатию (L97)."""

    message: str = Field(default="", max_length=200)
    paths: list[str] = Field(default_factory=list)


class IdeRestoreRequest(BaseModel):
    """Возврат к точке таймлайна из IDE (L97)."""

    sha: str = Field(min_length=4, max_length=64)


@app.get("/ide/{project_id}", response_class=HTMLResponse)
def ide_page(project_id: str, request: Request) -> HTMLResponse:
    """Страница IDE: дерево, редактор, проверки, git-панель, превью (L97)."""
    from factory.services import ide

    s = settings_for(request)
    return HTMLResponse(ide.page(s.workdir_root, project_id))


@app.get("/api/ide/{project_id}/tree")
def ide_tree_endpoint(project_id: str, request: Request) -> dict:
    """Дерево файлов продукта: путь, размер, язык (L97)."""
    from factory.services import ide

    return ide.tree(settings_for(request).workdir_root, project_id)


@app.get("/api/ide/{project_id}/file")
def ide_file_endpoint(project_id: str, request: Request, path: str = "") -> dict:
    """Текст файла для редактора; путь вне продукта — честная ошибка (L97)."""
    from factory.services import ide

    return ide.open_file(settings_for(request).workdir_root, project_id, path)


@app.post("/api/ide/{project_id}/file")
def ide_save_endpoint(project_id: str, req: IdeSaveRequest, request: Request) -> dict:
    """Сохранить файл и сразу прогнать быстрые проверки (L97)."""
    from factory.services import ide

    return ide.save_file(
        settings_for(request).workdir_root, project_id, req.path, req.text,
    )


@app.post("/api/ide/{project_id}/check")
def ide_check_endpoint(project_id: str, req: IdeCheckRequest, request: Request) -> dict:
    """Проверки продукта: быстрые всегда, проектный CI — при `deep=true` (L97)."""
    from factory.services import ide

    return ide.check(
        settings_for(request).workdir_root, project_id,
        paths=req.paths, deep=req.deep,
    )


@app.get("/api/ide/{project_id}/git")
def ide_git_endpoint(project_id: str, request: Request) -> dict:
    """Git-панель: ветка, голова, изменённые файлы, точки истории (L97)."""
    from factory.services import ide

    return ide.git_state(settings_for(request).workdir_root, project_id)


@app.post("/api/ide/{project_id}/git/commit")
def ide_commit_endpoint(project_id: str, req: IdeCommitRequest, request: Request) -> dict:
    """Коммит из IDE — только по явному действию человека (L97)."""
    from factory.services import ide

    return ide.git_commit(
        settings_for(request).workdir_root, project_id, req.message,
        paths=req.paths or None,
    )


@app.post("/api/ide/{project_id}/git/restore")
def ide_restore_endpoint(project_id: str, req: IdeRestoreRequest, request: Request) -> dict:
    """Возврат к точке таймлайна (история не переписывается) (L97)."""
    from factory.services import ide

    return ide.git_restore(settings_for(request).workdir_root, project_id, req.sha)


@app.get("/api/ide/{project_id}/preview")
def ide_preview_endpoint(project_id: str, request: Request) -> dict:
    """Что показывать в панели превью: продукт, черновик или ничего (L97)."""
    from factory.services import ide

    return ide.preview_of(settings_for(request).workdir_root, project_id)


# ---------------------------------------------------------------------------
# L100: AI-агент внутри IDE — план правок, запись, проверки, откат
# ---------------------------------------------------------------------------

class IdeAgentRequest(BaseModel):
    """Задача агенту внутри IDE словами владельца (L100)."""

    message: str = Field(min_length=1, max_length=2000)
    provider: str = Field(default="", max_length=40)


@app.post("/api/ide/{project_id}/agent")
def ide_agent_endpoint(project_id: str, req: IdeAgentRequest, request: Request) -> dict:
    """Агент внутри IDE: задача словами -> план -> запись -> проверки -> откат (L100).

    Модель вызывается один раз. Правки идут через `ide.save_file`, проверки — через
    `ide.check`, а если замечаний стало больше, файлы возвращаются как были
    (`rolled_back`): агент не оставляет продукт сломанным.
    """
    from factory.llm import LLMClient
    from factory.services import ide_agent

    s = settings_for(request)
    return ide_agent.run(
        s.workdir_root, project_id, req.message, LLMClient(s),
        provider=req.provider or None,
    )


@app.get("/api/ide/{project_id}/agent")
def ide_agent_history_endpoint(
    project_id: str, request: Request, limit: int = Query(default=20, ge=1, le=100),
) -> dict:
    """История ходов IDE-агента по проекту: что просили и чем кончилось (L100)."""
    from factory.services import ide_agent

    return ide_agent.history_payload(settings_for(request).workdir_root, project_id, limit=limit)


# ---------------------------------------------------------------------------
# L99: консоль данных продукта — таблицы, строки, политики и миграции
# ---------------------------------------------------------------------------

class DbRowRequest(BaseModel):
    """Новая строка в своей таблице продукта (L99)."""

    table: str = Field(min_length=1, max_length=60)
    values: dict[str, Any] = Field(default_factory=dict)


class DbDeleteRequest(BaseModel):
    """Удаление строки своей таблицы по id (L99)."""

    table: str = Field(min_length=1, max_length=60)
    row_id: Any = None


class DbPolicyRequest(BaseModel):
    """Правило доступа к таблице: кто читает и кто пишет (L99)."""

    table: str = Field(min_length=1, max_length=60)
    read: str = Field(default="", max_length=20)
    write: str = Field(default="", max_length=20)


class DbColumnRequest(BaseModel):
    """Новое поле таблицы: миграция в базу и в SCHEMA (L99)."""

    table: str = Field(min_length=1, max_length=60)
    name: str = Field(min_length=1, max_length=40)
    kind: str = Field(default="text", max_length=20)
    default: str = Field(default="", max_length=120)


@app.get("/db/{project_id}", response_class=HTMLResponse)
def db_page(project_id: str, request: Request) -> HTMLResponse:
    """Страница консоли данных: таблицы, строки, политики (L99)."""
    from factory.services import data_console

    return HTMLResponse(data_console.page(settings_for(request).workdir_root, project_id))


@app.get("/api/db/{project_id}")
def db_overview_endpoint(project_id: str, request: Request) -> dict:
    """Сводка консоли: где база, таблицы со строками, политики (L99)."""
    from factory.services import data_console

    return data_console.console(settings_for(request).workdir_root, project_id)


@app.get("/api/db/{project_id}/rows")
def db_rows_endpoint(
    project_id: str, request: Request, table: str = "", limit: int = 50, offset: int = 0,
) -> dict:
    """Строки таблицы продукта: только по имени из базы, только на чтение (L99)."""
    from factory.services import data_console

    return data_console.rows(
        settings_for(request).workdir_root, project_id, table, limit=limit, offset=offset,
    )


@app.post("/api/db/{project_id}/rows")
def db_insert_endpoint(project_id: str, req: DbRowRequest, request: Request) -> dict:
    """Добавить строку в свою таблицу продукта (L99)."""
    from factory.services import data_console

    return data_console.insert(
        settings_for(request).workdir_root, project_id, req.table, req.values,
    )


@app.post("/api/db/{project_id}/delete")
def db_delete_endpoint(project_id: str, req: DbDeleteRequest, request: Request) -> dict:
    """Удалить строку своей таблицы по id (L99)."""
    from factory.services import data_console

    return data_console.delete_row(
        settings_for(request).workdir_root, project_id, req.table, req.row_id,
    )


@app.post("/api/db/{project_id}/policy")
def db_policy_endpoint(project_id: str, req: DbPolicyRequest, request: Request) -> dict:
    """Правило доступа к таблице: `policies.json` + `app/policies.py` (L99)."""
    from factory.services import data_console

    return data_console.set_policy(
        settings_for(request).workdir_root, project_id, req.table,
        read=req.read, write=req.write,
    )


@app.post("/api/db/{project_id}/column")
def db_column_endpoint(project_id: str, req: DbColumnRequest, request: Request) -> dict:
    """Миграция: поле в базе продукта и в `SCHEMA` (L99)."""
    from factory.services import data_console

    return data_console.add_column(
        settings_for(request).workdir_root, project_id, req.table, req.name,
        kind=req.kind, default=req.default,
    )


# ---------------------------------------------------------------------------
# L98: один клик — всё включено, по-русски и без инженерных слов
# ---------------------------------------------------------------------------

class OneClickRequest(BaseModel):
    """Один клик: одна фраза человека (L98)."""

    idea: str = Field(min_length=1, max_length=2000)
    thread_id: str = Field(default="", max_length=120)
    remix_of: str = Field(default="", max_length=120)
    enrich: bool = False
    provider: str = Field(default="", max_length=40)


def _oneclick_panel(request: Request, s: Any, project_id: str, idea: str = "") -> dict:
    """Панель «всё включено» с учётом домена и адреса фабрики (L98)."""
    from factory.services import custom_domain
    from factory.services import one_click as oc

    return oc.checklist(
        s.workdir_root, project_id, idea=idea, base_url=_share_base(request),
        custom_url=custom_domain.url(s, project_id),
    )


@app.post("/api/oneclick", status_code=202)
def oneclick(req: OneClickRequest, request: Request) -> dict:
    """Один клик: набросок, сборка, превью и все ссылки разом (L98).

    Вся сборка — это тот же быстрый старт (`/api/quickstart`): доверенный
    профиль гейтов, черновик превью, забег в фоне и авто-деплой. L98 добавляет
    к ответу то, что нужно человеку без инженерии: суть и выгоды словами,
    «что включено» и панель «что осталось» со ссылками. Ничего не публикует
    сам: публикация и свой домен — по-прежнему человек.
    """
    from factory.services import first_paint
    from factory.services import one_click as oc

    idea = " ".join((req.idea or "").split())
    if not idea:
        raise HTTPException(status_code=400, detail="Нужна идея: что строим?")
    started = quickstart(
        QuickStartRequest(
            idea=idea, thread_id=req.thread_id, remix_of=req.remix_of,
        ),
        request,
    )
    s = settings_for(request)
    thread_id = str(started.get("thread_id") or "")
    sheet: dict = {}
    if req.enrich:
        from factory.llm import LLMClient
        from factory.services import sketch as sk

        sheet = sk.sketch_of(
            idea, llm=LLMClient(s), provider=(req.provider or None),
            timeout_seconds=sk.LLM_TIMEOUT_SECONDS,
        ).as_dict()
        first_paint.set_sketch(s.workdir_root, thread_id, sheet)
    panel = _oneclick_panel(request, s, thread_id)
    plan = oc.plan(idea)
    return {
        **started,
        "one_click": True,
        "sketch": sheet or plan["sketch"],
        "promise": plan["promise"],
        "steps": panel["steps"],
        "panel": panel,
        "included": oc.included(s),
        "ide_url": f"/ide/{thread_id}",
        "done_url": f"/done/{thread_id}",
        "summary": panel["summary"],
    }


@app.get("/api/oneclick/{project_id}")
def oneclick_panel_endpoint(project_id: str, request: Request) -> dict:
    """Панель «всё включено»: пять шагов, ссылки, «что включено» (L98)."""
    from factory.services import one_click as oc

    s = settings_for(request)
    panel = _oneclick_panel(request, s, project_id)
    panel["included"] = oc.included(s)
    return panel


@app.get("/done/{project_id}", response_class=HTMLResponse)
def oneclick_page(project_id: str, request: Request) -> HTMLResponse:
    """Человеческая страница «всё готово» — для того, кто не пишет код (L98)."""
    from factory.services import custom_domain
    from factory.services import one_click as oc

    s = settings_for(request)
    return HTMLResponse(oc.page(
        s.workdir_root, project_id, settings=s, base_url=_share_base(request),
        custom_url=custom_domain.url(s, project_id),
    ))


@app.get("/api/metrics")
def api_metrics_view() -> dict:
    """Латентность и коды ответов по эндпоинтам (in-memory, для диагностики)."""
    return _api_metrics.snapshot()


@app.get("/api/product/metrics")
def product_metrics_view(request: Request) -> dict:
    """Продуктовые метрики (L73): TTFV, retention 7/30, win rate, себестоимость, оплата.

    Инженерные метрики (`/api/metrics`, `/api/economics`) отвечают на вопрос
    «не сломалось ли», а этот снимок — «пользуются ли этим»: где данных ещё
    нет, там `available=false` и `null`, а не выдуманный ноль.
    """
    return product_metrics.snapshot(settings_for(request))


@app.get("/api/metrics/public")
def public_metrics_view(request: Request) -> dict:
    """Те же числа наружу (L79): без ключа, без путей, без денег владельца.

    Ровно то же, что на публичной странице `/metrics`: доли и средние, а не
    выручка и не путь к журналу на диске фабрики.
    """
    from factory.services import metrics_public

    return metrics_public.public_snapshot(product_metrics.snapshot(settings_for(request)))


@app.get("/api/v1/openapi.json")
def openapi_v1() -> dict:
    return app.openapi()


# ---------------------------------------------------------------------------
# Гейты (human-in-the-loop)
# ---------------------------------------------------------------------------

@app.get("/api/gates")
def list_gates(
    request: Request,
    project_id: str = Query(default="", description="Фильтр по проекту"),
    status: str = Query(default="", description="pending|approved|rejected|expired"),
) -> dict:
    """Список гейтов (все / по проекту / по статусу)."""
    g = graph_for(request)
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
def get_gate(gate_id: str, request: Request) -> dict:
    g = graph_for(request)
    try:
        gate = g.gates.load(gate_id)
        if not gate:
            raise HTTPException(status_code=404, detail=f"Гейт {gate_id} не найден")
        return _gate_dict(gate)
    finally:
        g.close()


@app.post("/api/gates/{gate_id}/decide")
def decide_gate(gate_id: str, req: GateDecideRequest, request: Request) -> dict:
    """Решение владельца: approve / reject. Кладёт решение через GateRegistry.

    Для гейта публикации (`public_comm`) одобрение сразу выполняет последнюю
    милю (L28): кнопка «Одобрить» в дашборде доводит черновик до публикации,
    а не оставляет владельца гадать, какой поток продолжать.
    """
    from factory.domain.gate import GateType

    g = graph_for(request)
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
        payload: dict = {
            "gate_id": gate_id,
            "status": gate.status.value,
            "decided_by": gate.decision.decided_by if gate.decision else "web-owner",
            "comment": gate.decision.comment if gate.decision else "",
        }
        if req.approved and req.publish and gate.gate_type == GateType.PUBLIC_COMMUNICATION:
            payload["publication"] = g.publish_from_gate(gate_id)
        return payload
    finally:
        g.close()


# ---------------------------------------------------------------------------
# L101: выборочный пилот гейтов — что решает ИИ, а что человек
# ---------------------------------------------------------------------------

class PilotPolicyRequest(BaseModel):
    """Политика пилота: спек строкой (`all`, `none`, `ai:…`) или карта гейтов."""

    spec: str = Field(default="", max_length=300)
    gates: dict[str, str] = Field(default_factory=dict)


@app.get("/api/pilot/{project_id}")
def pilot_view(project_id: str, request: Request) -> dict:
    """Кто решает гейты проекта: ИИ или человек — и откуда взялась политика."""
    from factory.services import gate_pilot

    s = settings_for(request)
    return gate_pilot.payload(
        s.gates_dir, project_id, default=getattr(s, "gate_pilot", ""),
    )


@app.post("/api/pilot/{project_id}")
def pilot_set(project_id: str, req: PilotPolicyRequest, request: Request) -> dict:
    """Задать пилот проекта: часть гейтов ИИ, часть человеку или все ИИ."""
    from factory.services import gate_pilot

    s = settings_for(request)
    return gate_pilot.set_policy(s.gates_dir, project_id, req.spec, gates=req.gates or None)


@app.delete("/api/pilot/{project_id}")
def pilot_clear(project_id: str, request: Request) -> dict:
    """Снять политику пилота: все гейты проекта снова решает человек."""
    from factory.services import gate_pilot

    s = settings_for(request)
    return gate_pilot.clear_policy(s.gates_dir, project_id)


# ---------------------------------------------------------------------------
# Сервисы: сигналы, деплой, маркетинг-кит
# ---------------------------------------------------------------------------

@app.get("/api/signals")
def get_signals(request: Request, limit: int = Query(default=8, ge=1, le=50)) -> dict:
    """Свежие сигналы трендов (HackerNews / GitHub / PH)."""
    from factory.services.signal_sources import build_signal_sources, collect_signals

    s = settings_for(request)
    sources = build_signal_sources(
        mock=(s.llm_backend == "mock"),
        producthunt_token=s.producthunt_token,
    )
    collected = collect_signals(sources, limit_per_source=limit)
    return {
        "signals": [
            {
                "title": x.title,
                "url": x.url,
                "source": x.source,
                "category": x.category,
                "snippet": x.snippet,
            }
            for x in collected[:20]
        ],
        "total": len(collected),
        "backend": s.llm_backend,
    }


@app.post("/api/deploy")
def deploy_project(req: DeployRequest, request: Request) -> dict:
    """Деплой проекта на free-tier хостинг (dry-run без токена)."""
    from factory.services.deployer import Deployer

    s = settings_for(request)
    # L72: те же настройки, что у графа и CLI (включая `FACTORY_SUPABASE_*`),
    # собираются одним конструктором — иначе поля снова разъедутся.
    d = Deployer.from_settings(s)
    res = d.deploy(req.project_id)
    return res.as_dict()


# ------------------------------------------- GitHub sync и свой домен (L90)


class GithubSyncRequest(BaseModel):
    project_id: str = Field(min_length=1, max_length=64)
    name: str = Field(default="", max_length=80)
    private: bool | None = None
    branch: str = Field(default="", max_length=80)


class DomainAttachRequest(BaseModel):
    project_id: str = Field(min_length=1, max_length=64)
    domain: str = Field(min_length=3, max_length=253)
    platform: str = Field(default="", max_length=32)
    target: str = Field(default="", max_length=253)


@app.get("/api/github/status")
def github_status_view(request: Request) -> dict:
    """Настроен ли GitHub sync (L90): без сети и без секретов."""
    return github_sync.status(settings_for(request))


@app.post("/api/github/sync")
def github_sync_endpoint(req: GithubSyncRequest, request: Request) -> dict:
    """«Подключить GitHub»: репозиторий продукта и push его кода (L90).

    Идемпотентно: репозиторий ищется по имени продукта и создаётся только при
    отсутствии. Без `FACTORY_GITHUB_TOKEN` — честный пропуск (`skipped`), а не
    «ok» в пустоту: код продукта остаётся локальным.
    """
    from factory.services.showcase import valid_project_id

    s = settings_for(request)
    pid = req.project_id
    if not valid_project_id(pid):
        raise HTTPException(status_code=400, detail="Некорректный идентификатор проекта")
    res = github_sync.sync(
        s, Path(s.workdir_root) / pid, pid,
        name=req.name, private=req.private, branch=req.branch,
    )
    return res.as_dict()


@app.get("/api/domains/{project_id}")
def domain_view(project_id: str, request: Request) -> dict:
    """Свой домен продукта (L90): что привязано и какие DNS-записи нужны."""
    return custom_domain.status(settings_for(request), project_id)


@app.post("/api/domains")
def domain_attach(req: DomainAttachRequest, request: Request) -> dict:
    """Привязать свой домен продукта (L90) и отдать DNS-записи владельцу.

    Без токена площадки — dry-run: план записей есть, вызова в сеть нет.
    """
    s = settings_for(request)
    res = custom_domain.attach(
        s, req.project_id, req.domain, platform=req.platform, target=req.target,
    )
    return res.as_dict()


@app.post("/api/feedback")
def add_feedback(body: FeedbackRequest, request: Request) -> dict:
    """Принять реальный отзыв пользователя (append-only feedback.jsonl)."""
    from factory.services.feedback import FeedbackStore

    s = settings_for(request)
    store = FeedbackStore(Path(s.workdir_root) / body.project_id)
    item = store.add(
        body.text,
        source=body.source,
        rating=body.rating,
        category=body.category,
    )
    return {"status": "stored", "feedback": item.model_dump()}


@app.get("/api/feedback/{project_id}")
def list_feedback(project_id: str, request: Request) -> dict:
    """Отзывы проекта (диагностика и дашборд)."""
    from factory.services.feedback import FeedbackStore

    s = settings_for(request)
    items = FeedbackStore(Path(s.workdir_root) / project_id).load()
    return {
        "project_id": project_id,
        "count": len(items),
        "feedback": [i.model_dump() for i in items],
    }


@app.get("/api/strategy/{project_id}")
def strategy_view(project_id: str, request: Request) -> dict:
    """Последняя стратегия проекта + история периодов (Фаза 6C)."""
    from factory.services.strategy_store import StrategyStore

    s = settings_for(request)
    store = StrategyStore(Path(s.workdir_root) / project_id)
    latest = store.load()
    history = store.history(limit=20)
    return {
        "project_id": project_id,
        "strategy": latest.model_dump() if latest else None,
        "history": [h.model_dump() for h in history],
    }


@app.get("/api/marketing/{project_id}")
def marketing_kit(project_id: str, request: Request) -> dict:
    """Маркетинговый набор для проекта (генерация черновика по идее)."""
    from factory.agents.growth import GrowthAgent
    from factory.llm import LLMClient

    s = settings_for(request)
    g = graph_for(request)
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


@app.get("/api/outreach/{project_id}")
def outreach_view(project_id: str, request: Request) -> dict:
    """Проспектинг проекта: лиды, письма, журнал отправок, отказы и троттлинг."""
    from factory.services.mail import MailConfig, transport_of
    from factory.services.optout import OptOutStore
    from factory.services.sentlog import LedgerError, SentLedger

    s = settings_for(request)
    g = graph_for(request)
    try:
        st = g.get_state(project_id)
        if not st:
            raise HTTPException(status_code=404, detail=f"Поток {project_id} не найден")
        leads = st.get("leads") or []
        drafts = st.get("outreach_draft") or {}
        log = st.get("outreach_log") or []
        gates = [
            _gate_dict(x)
            for x in g.gates.list_gates(project_id=str(st.get("project_id") or project_id))
            if any(u.startswith("send_to_customer:") for u in x.unlocks)
        ]
        records = OptOutStore(s.optout_path).records()
        statuses = [str(item.get("status", "")) for item in log]
        # Общий журнал отправок: кому уже писали (связывает проекты) + лимиты
        # троттлинга. Битый журнал не роняет ответ — показываем причину.
        mail_cfg = MailConfig.from_settings(s)
        sent_log: dict = {
            "path": str(s.outreach_sent_path),
            "entries": [],
            "today": 0,
            "error": "",
            "limits": {
                "daily": int(s.outreach_daily_limit),
                "domain": int(s.outreach_domain_limit),
                "cooldown_days": int(s.outreach_cooldown_days),
                "delay_seconds": float(s.outreach_send_delay_seconds),
                # Чем письмо реально уйдёт: `resend`/`brevo`/`mailjet` по HTTPS,
                # `smtp` или `none`. Ключ API делает `smtp_configured` правдой
                # даже без хоста — раньше такой ящик выглядел ненастроенным.
                "smtp_configured": bool(mail_cfg.configured),
                "mail_transport": transport_of(mail_cfg),
            },
        }
        try:
            ledger = SentLedger(s.outreach_sent_path)
            sent_log["entries"] = ledger.entries()[-20:]
            sent_log["today"] = ledger.count_today()
        except LedgerError as exc:
            sent_log["error"] = str(exc)[:200]
        return {
            "project_id": project_id,
            "leads": leads,
            "drafts": drafts,
            "outreach_log": log,
            "gates": gates,
            "counts": {
                "leads": len(leads),
                "drafted": len(drafts),
                "sent": statuses.count("sent"),
                "denied": statuses.count("denied"),
                "suppressed": statuses.count("suppressed"),
                "duplicate": statuses.count("duplicate"),
                "throttled": statuses.count("throttled"),
                "channel_unsupported": statuses.count("channel_unsupported"),
                "opted_out": len(records),
            },
            "optout": {"path": str(s.optout_path), "entries": records[-20:]},
            "sent_log": sent_log,
        }
    finally:
        g.close()


# ---------------------------------------------------------------------------
# Отписка в один клик (RFC 8058) — публичный эндпоинт, см. services/unsubscribe.py
# ---------------------------------------------------------------------------

_UNSUB_PAGE = """<!DOCTYPE html>
<html lang="ru"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>{title}</title>
<style>
 body{{font-family:-apple-system,Segoe UI,Roboto,sans-serif;background:#101418;color:#e8eef5;
      display:flex;align-items:center;justify-content:center;min-height:100vh;margin:0}}
 .card{{max-width:520px;padding:32px 36px;background:#171e26;border:1px solid #29323d;
       border-radius:14px;line-height:1.55}}
 h1{{font-size:20px;margin:0 0 12px}}
 p{{margin:0 0 14px;color:#b9c6d4}}
 button{{background:#2f6feb;color:#fff;border:0;border-radius:8px;padding:11px 20px;
         font-size:15px;cursor:pointer}}
 .muted{{font-size:13px;color:#7f8d9c}}
</style></head><body><div class="card">
<h1>{title}</h1>
<p>{message}</p>
{form}
</div></body></html>"""


def _unsub_html(
    title: str, message: str, *, form_token: str = "", status_code: int = 200,
) -> HTMLResponse:
    """HTML-страница отписки. Токен экранируется: он приходит из ссылки."""
    form = ""
    if form_token:
        token = html.escape(form_token, quote=True)
        form = (
            f'<form method="post" action="{UNSUBSCRIBE_PATH}">'
            f'<input type="hidden" name="{UNSUBSCRIBE_PARAM}" value="{token}">'
            '<button type="submit">Отписаться</button></form>'
        )
    page = _UNSUB_PAGE.format(
        title=html.escape(title),
        message=html.escape(message),
        form=form,
    )
    return HTMLResponse(content=page, status_code=status_code)


# --------------------------------------------------------------------- витрина


def _public_card(project_id: str) -> Any:
    """Карточка витрины — только для релиза, который в свете (L59–L60).

    Наружу попадает только то, что уже в свете: карточка берётся из
    `showcase.json` (для старых потоков — из `release.json`), а если продукт не
    вышел, наружу не отдаётся ничего. Идентификатор проверяется, поэтому выйти
    путём за пределы рабочего каталога нельзя.
    """
    from factory.services import showcase as showcase_service

    if not showcase_service.valid_project_id(project_id):
        return None
    settings = get_settings()
    card = showcase_service.read_card(Path(settings.workdir_root) / project_id[:32])
    if card is None or not showcase_service.is_public(card):
        return None
    return card


@app.get("/p/{project_id}", response_class=HTMLResponse)
async def showcase_page(project_id: str, request: Request) -> HTMLResponse:
    """Публичная витрина релиза (L59): read-only, без API-ключа и без секретов.

    L78: витрина — канал, поэтому у неё есть `canonical` на собственный адрес
    (база — `FACTORY_PUBLIC_URL` или хост запроса) и честный счётчик показов:
    открытие страницы человеком увеличивает `views` в `services.clicks`,
    краулер (`is_bot`) — нет. Счётчик не важнее страницы: `record_view` не
    бросает, поэтому витрина отдаётся даже при нечитаемом файле статистики.
    """
    from factory.services import clicks as clicks_service
    from factory.services import custom_domain
    from factory.services import showcase as showcase_service

    card = _public_card(project_id)
    if card is None:
        return HTMLResponse(showcase_service.render_missing(), status_code=404)
    clicks_service.record_view(
        project_id,
        path=get_settings().clicks_path,
        user_agent=request.headers.get("user-agent", ""),
    )
    # L88: у витрины появляется «Поделиться» — готовые ссылки площадок и сам
    # публичный адрес продукта (домен + HTTPS), а canonical строится по той же
    # нормализованной базе, что и ссылки: один адрес вместо двух разных.
    # L90: если владелец привязал свой домен, делиться им, а не адресом площадки.
    base = _share_base(request)
    block = share.block_html(
        share.share_data(
            get_settings().workdir_root, project_id, base_url=base, card=card,
            custom_url=custom_domain.url(get_settings(), project_id),
        )
    )
    return HTMLResponse(
        showcase_service.render(card, base_url=base, share=block),
    )


@app.get("/r/{project_id}")
async def short_link_redirect(
    project_id: str,
    c: str = Query(default="", max_length=24),
) -> Any:
    """Короткая ссылка релиза (L62): считает переход и уводит на продукт.

    Ссылку даёт контент-кит (`factory kit`): `/r/<id>` для площадок и
    `/r/<id>?c=x|tiktok` — с меткой канала, чтобы было видно, какой текст
    сработал. Сначала считаем переход (`services.clicks`), потом 302: на живой
    адрес продукта, а если его нет — на витрину `/p/<id>`. Релиз не в свете
    отдаёт ту же страницу 404, что и витрина: перебором id чужой продукт
    не открыть.
    """
    from factory.services import clicks as clicks_service
    from factory.services import showcase as showcase_service

    card = _public_card(project_id)
    if card is None:
        return HTMLResponse(showcase_service.render_missing(), status_code=404)
    clicks_service.record(project_id, channel=c, path=get_settings().clicks_path)
    return RedirectResponse(url=card.live_url or f"/p/{project_id}", status_code=302)


@app.get("/api/share/{project_id}")
async def share_view(project_id: str, request: Request) -> dict:
    """Публичный адрес продукта и ссылки «Поделиться» (L88).

    Публично ровно то, что и так открыто человеку: адрес продукта (деплой или
    превью фабрики) и ссылки площадок. Ключа тут взять неоткуда — человек
    пришёл по ссылке из мессенджера, — поэтому эндпоинт в списке исключений
    `_PUBLIC_SHARE_PREFIX`. Делиться нечем (продукта нет, есть только черновик
    L86, он же обещание) — честный 404, а не адрес в пустоту.
    """
    s = settings_for(request)
    data = share.share_data(
        s.workdir_root, project_id, base_url=_share_base(request),
        custom_url=custom_domain.url(s, project_id),
    )
    if data is None:
        raise HTTPException(status_code=404, detail="Поделиться пока нечем")
    return data


@app.get("/api/showcase/{project_id}")
async def showcase_card(project_id: str) -> dict:
    """Карточка витрины для кнопки «Хочу такой же» (L60).

    Публично ровно то же, что уже открыто на `/p/<project_id>` — и только для
    релиза в свете; иначе 404, чтобы по этому адресу нельзя было перебрать
    чужие проекты. `remix_idea` — текст идеи, которым форма предзаполняется,
    `remix_url` — адрес того же входа `/?remix=<id>`, что и на карточке
    галереи (L71): у витрины, галереи и каталога шаблонов один и тот же вход.
    """
    from factory.services import showcase as showcase_service

    card = _public_card(project_id)
    if card is None:
        raise HTTPException(status_code=404, detail="Релиз не найден")
    data = card.as_dict()
    data["remix_idea"] = showcase_service.remix_idea(card)
    data["remix_url"] = showcase_service.remix_url(project_id)
    return data


# ------------------------------------------- галерея, шаблоны, sitemap (L64)


def _share_base(request: Request) -> str:
    """Тот же адрес фабрики, но с доменом и HTTPS (L88).

    `_public_base` отдаёт адрес как есть (в том числе `http://…` за обратным
    прокси): на нём держатся canonical, sitemap и ссылки отписки. Для всего,
    что человек увидит в мессенджере, схема важна — поэтому `share.public_base`
    учитывает `X-Forwarded-Proto`/`X-Forwarded-Host` и поднимает публичный
    домен до `https`, оставляя локальный хост как есть.
    """
    return share.public_base(
        get_settings(),
        scheme=request.url.scheme,
        host=request.url.netloc,
        forward_proto=request.headers.get("x-forwarded-proto", ""),
        forward_host=request.headers.get("x-forwarded-host", ""),
    )


def _public_address(
    request: Request, workdir_root: Any, project_id: str, live_url: str = "",
) -> str:
    """Публичный адрес продукта по умолчанию (L88): домен + HTTPS.

    Пока продукт не задеплоен, адрес по умолчанию — превью фабрики
    (`/preview/<id>/`), а не пустота: поделиться можно уже собранным продуктом,
    не дожидаясь хостинга. Свой домен (L90) главнее живого деплоя, витрина —
    последний вариант.
    """
    return share.address(
        workdir_root, project_id, base_url=_share_base(request), live_url=live_url,
        custom_url=custom_domain.url(settings_for(request), project_id),
    )["url"]


def _public_base(request: Request) -> str:
    """Публичный адрес фабрики: `FACTORY_PUBLIC_URL`, иначе — из запроса.

    Абсолютные ссылки нужны `sitemap.xml` и `canonical`: их краулер читает без
    браузера. Адрес не выдумывается — берётся из настроек, а если владелец его
    не задал, используется тот, по которому пришёл сам запрос.
    """
    base = str(getattr(get_settings(), "factory_url", "") or "").rstrip("/")
    if base:
        return base
    return f"{request.url.scheme}://{request.url.netloc}"


@app.get("/metrics", response_class=HTMLResponse)
async def metrics_page(request: Request) -> HTMLResponse:
    """Числа фабрики наружу (L79): TTFV, win rate, retention, себестоимость, оплата.

    Страница публичная и индексируемая: числа продуктовая метрика L73 уже
    измеряет, а здесь к ним добавлена методика — чтобы им можно было верить.
    Считается при каждом запросе из журналов фабрики, ничего не кэширует.
    """
    from factory.services import metrics_public

    return HTMLResponse(
        metrics_public.page(get_settings(), base_url=_public_base(request)),
    )


@app.get("/gallery", response_class=HTMLResponse)
async def gallery_page(request: Request) -> HTMLResponse:
    """Публичная галерея релизов в свете (L64): SSR-список, без API-ключа."""
    from factory.services import gallery as gallery_service

    root = Path(get_settings().workdir_root)
    return HTMLResponse(
        gallery_service.render_gallery(
            gallery_service.items(root),
            templates=gallery_service.niche_catalog(root),
            base_url=_public_base(request),
        )
    )


@app.get("/templates", response_class=HTMLResponse)
async def templates_page(request: Request) -> HTMLResponse:
    """Каталог шаблонов ниш из `NicheThesis` (L64): только релизы в свете."""
    from factory.services import gallery as gallery_service

    root = Path(get_settings().workdir_root)
    return HTMLResponse(
        gallery_service.render_niches(
            gallery_service.niche_catalog(root), base_url=_public_base(request),
        )
    )


@app.get("/t/{slug}", response_class=HTMLResponse)
async def template_page(slug: str, request: Request) -> HTMLResponse:
    """Страница одного шаблона ниши; неизвестный slug — 404 без чужих данных."""
    from factory.services import gallery as gallery_service

    root = Path(get_settings().workdir_root)
    for template in gallery_service.niche_catalog(root):
        if template.slug == slug:
            return HTMLResponse(gallery_service.render_niche(template))
    return HTMLResponse(gallery_service.render_missing(), status_code=404)


@app.get("/sitemap.xml")
async def sitemap_xml(request: Request) -> Response:
    """Карта сайта (L64): главная, галерея, каталог ниш и публичные страницы."""
    from factory.services import gallery as gallery_service

    root = Path(get_settings().workdir_root)
    xml = gallery_service.sitemap(
        base_url=_public_base(request),
        cards_items=gallery_service.items(root),
        templates=gallery_service.niche_catalog(root),
    )
    return Response(content=xml, media_type="application/xml")


@app.get("/robots.txt")
async def robots_txt(request: Request) -> Response:
    """`robots.txt` (L64): пускает краулеров на витрины, не на API и `/r/`."""
    from factory.services import gallery as gallery_service

    return Response(
        content=gallery_service.robots(_public_base(request)),
        media_type="text/plain",
    )


# --------------------------------------------- демо под нишу лида (L66)


@app.get("/d/{project_id}/{lead_id}", response_class=HTMLResponse)
async def lead_demo_page(project_id: str, lead_id: str, request: Request) -> HTMLResponse:
    """Демо под нишу предприятия (L66): публично, но `noindex` и мимо поиска.

    Страница готовится к письму конкретному предприятию и ведёт на **работающий**
    продукт. Открывается только у релиза в свете и только если демо правда
    собиралось (`demos/<lead_id>.json`), иначе — та же 404, что у витрины:
    перебором id ни чужой лид, ни чужой проект не открыть. Переход считается в
    счётчике (`services/clicks`, канал `outreach`), поэтому B2B-показы попадают в
    звено «показов на релиз» счётчика K.
    """
    from factory.services import clicks as clicks_service
    from factory.services import lead_demo as lead_demo_service

    if _public_card(project_id) is None:
        return HTMLResponse(lead_demo_service.render_missing(), status_code=404)
    settings = get_settings()
    demo = lead_demo_service.read(settings.workdir_root, project_id, lead_id)
    if demo is None:
        return HTMLResponse(lead_demo_service.render_missing(), status_code=404)
    clicks_service.record(
        project_id,
        channel=lead_demo_service.DEMO_CHANNEL,
        path=settings.clicks_path,
    )
    return HTMLResponse(
        lead_demo_service.render_html(demo, base_url=_public_base(request)),
    )


# ------------------------------------------------- тарифы и кредиты (L67)


@app.get("/pricing", response_class=HTMLResponse)
async def pricing_page(request: Request) -> HTMLResponse:
    """Публичная страница тарифов и кредитов (L67): без ключа и без чекаута."""
    from factory.services import pricing as pricing_service

    settings = get_settings()
    return HTMLResponse(
        pricing_service.render_pricing(settings, base_url=_public_base(request)),
    )


# ------------------------------------- политика конфиденциальности (L104)

#: Публичная политика конфиденциальности стенда. Текст — то, что фабрика делает
#: на самом деле: адрес человек вводит сам ради ссылки входа, рассылок нет,
#: данные не продаются. Страница нужна почтовым провайдерам (Mailjet и др.):
#: без публичного URL политики они не пропускают аккаунт к отправке.
PRIVACY_HTML = """<!doctype html><html lang="ru"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>Политика конфиденциальности · AI Project Factory</title>
<style>body{font-family:system-ui,-apple-system,sans-serif;max-width:760px;margin:48px auto;
padding:0 16px;line-height:1.6;color:#111}h1{font-size:26px}h2{font-size:18px;margin-top:28px}
small{color:#555}hr{border:0;border-top:1px solid #e3e3e3;margin:28px 0}</style></head><body>
<h1>Политика конфиденциальности</h1>
<p><small>AI Project Factory — демонстрационный стенд генератора веб-приложений.
Документ действует с 28 декабря 2025 года.</small></p>

<h2>Какие данные мы собираем</h2>
<p>Только то, что человек сам вводит в форму входа: адрес электронной почты.
Он нужен для одного — отправить одноразовую ссылку для входа в кабинет.</p>

<h2>Зачем мы отправляем письма</h2>
<p>Исключительно транзакционные письма: ссылка для входа, подтверждение действий
и служебные уведомления о запуске собственного забега. Мы не рассылаем
маркетинговые письма, не покупаем и не арендуем списки адресов, не добавляем
адреса из чужих баз: адрес появляется только тогда, когда его ввёл сам владелец.</p>

<h2>Кому передаём</h2>
<p>Никому не продаём и не передаём данные для рекламы. Технические
подрядчики — только инфраструктура: хостинг приложения и почтовый провайдер,
который доставляет письмо. Каждый из них получает минимум: адрес и текст письма.</p>

<h2>Как отписаться</h2>
<p>Любое письмо содержит ссылку на отписку в один клик
(<code>/api/unsubscribe</code>); после неё адрес попадает в список исключений и
больше не получает писем. Удалить адрес целиком можно, написав на контакт из
репозитория проекта.</p>

<h2>Сколько храним</h2>
<p>Адрес и одноразовые ссылки входа — до отзыва согласия или до удаления по
просьбе. Журналы отправки — не дольше, чем нужно для разбора сбоя доставки.</p>

<hr>
<h1>Privacy Policy (English)</h1>
<p><small>AI Project Factory is a demo web-app generator. Effective 28 December 2025.</small></p>
<p>We collect only the email address you type in the sign-in form, and use it for
one purpose: sending a one-time sign-in link. All messages are transactional
(sign-in links and service notifications). We never send marketing campaigns and
never use purchased, rented or scraped address lists — an address exists here
only because its owner entered it. We do not sell or share data for advertising;
our sub-processors are limited to hosting and the mail provider that delivers the
message. Every email carries a one-click unsubscribe link. To request deletion,
contact the maintainer through the project repository.</p>
</body></html>"""


@app.get("/privacy", response_class=HTMLResponse)
async def privacy_page() -> HTMLResponse:
    """Публичная политика конфиденциальности (L104): нужна почтовым провайдерам."""
    return HTMLResponse(PRIVACY_HTML)


# ------------------------------------------------------- аккаунты и вход (L63)


def _auth_page(title: str, body: str, *, status_code: int = 200) -> HTMLResponse:
    """Мини-страница входа: без статики и без секретов, только текст и форма."""
    page = (
        "<!doctype html><html lang=\"ru\"><head><meta charset=\"utf-8\">"
        "<meta name=\"robots\" content=\"noindex\">"
        f"<title>{html.escape(title)}</title>"
        "<style>body{font-family:system-ui,sans-serif;max-width:680px;margin:48px auto;"
        "padding:0 16px;line-height:1.55;color:#111}code,pre{background:#f3f3f3;"
        "padding:4px 8px;border-radius:4px;overflow-wrap:anywhere}input{padding:8px 10px;"
        "font-size:15px;width:100%;box-sizing:border-box;margin:8px 0}button{padding:10px 16px;"
        "font-size:15px;cursor:pointer}</style></head><body>"
        f"<h1>{html.escape(title)}</h1>{body}</body></html>"
    )
    return HTMLResponse(content=page, status_code=status_code)


# Ссылка входа уходит письмом (`FACTORY_AUTH_EMAIL_LINK=true` + SMTP), а без
# почты печатается прямо на странице — как и в ответе `POST /api/auth/login`.
def _login_form(ref: str = "", *, email_link: bool = False) -> str:
    """Форма входа; `ref` — реферальный код приглашения (L65).

    Код едет вместе с формой: иначе приглашение терялось бы на первом же шаге
    (человек пришёл по ссылке, а фабрика не помнит, кто его позвал).

    `email_link=True` — ссылка входа уходит письмом (L67), на странице её нет:
    иначе ключ получил бы любой, кто назовёт чужой адрес.
    """
    from factory.services.referrals import valid_code

    code = valid_code(ref)
    note = (
        "<p>Вы пришли по приглашению: после входа у вас будет свой ключ и кредиты "
        "на забеги. Пригласивший получит бесплатный забег, когда ваш продукт "
        "выйдет в свет.</p>"
        if code
        else ""
    )
    how = (
        "Ссылка придёт письмом на этот адрес и живёт 15 минут."
        if email_link
        else "Письмо не отправляется: ссылка появится здесь же и живёт 15 минут."
    )
    return (
        "<p>Введите e-mail: фабрика выдаст одноразовую ссылку входа и собственный "
        f"ключ доступа к API. {how}</p>"
        f"{note}"
        "<form id=\"f\"><input id=\"e\" type=\"email\" name=\"email\" "
        "placeholder=\"you@example.com\" autocomplete=\"email\" required>"
        # L106: согласие на письмо — отдельная галочка и пустая по умолчанию.
        # Почтовые провайдеры (Mailjet AUP) требуют, чтобы согласие на письма
        # давали сами, отдельно от согласия с политикой конфиденциальности;
        # без галочки письмо со ссылкой входа не уходит.
        "<p><label><input id=\"c\" type=\"checkbox\" name=\"consent\" value=\"1\" "
        "style=\"width:auto;margin:0 8px 0 0\">"
        "Я согласен(на) получать на этот адрес письма AI Project Factory: "
        "одноразовую ссылку для входа и сервисные уведомления по аккаунту."
        "</label></p>"
        "<p style=\"font-size:13px;color:#555\">Галочка пустая по умолчанию. Это "
        "отдельное согласие на письма: оно не заменяет согласие с "
        "<a href=\"/privacy\">политикой конфиденциальности</a>, и без галочки "
        "письмо не уходит.</p>"
        "<button type=\"submit\">Получить ссылку входа</button></form>"
        "<pre id=\"out\" hidden></pre>"
        "<script>"
        f"var REF = {json.dumps(code)};"
        "document.getElementById('f').addEventListener('submit',async function(ev){"
        "ev.preventDefault();"
        "var out=document.getElementById('out');"
        "var box=document.getElementById('c');"
        "if(!box.checked){out.hidden=false;"
        "out.textContent='Поставьте галочку согласия на письмо со ссылкой входа';"
        "return;}"
        "var res=await fetch('/api/auth/login',{method:'POST',"
        "headers:{'Content-Type':'application/json'},"
        "body:JSON.stringify({email:document.getElementById('e').value,ref:REF,"
        "consent:box.checked})});"
        "var data=await res.json().catch(function(){return {};});"
        "out.hidden=false;"
        "if(!res.ok){out.textContent=data.detail||'Не получилось';return;}"
        "out.textContent = data.url"
        " ? ('Ссылка входа (действует 15 минут): ' + data.url)"
        " : (data.detail || 'Ссылка отправлена письмом');"
        "});"
        "</script>"
        "<p><a href=\"/pricing\">Сколько стоят забеги и как получить кредиты</a></p>"
    )


def _auth_ok_page(account: Any, ref_code: str = "") -> HTMLResponse:
    """Страница после перехода по ссылке: тенант, кредиты, ключ и приглашение.

    Мостик в кабинет (L67): тенант и ключ едут во фрагменте адреса
    (`/#acct=<тенант>&key=<ключ>`). Всё после `#` остаётся в браузере — на
    сервер и в Referer не уходит, — а SPA сам кладёт их в localStorage и
    открывает раздел «Аккаунт». Страница остаётся и без JS: ключ и curl видны.
    """
    from factory.services.referrals import invite_path

    key_raw = str(account.api_key)
    slug_html = html.escape(str(account.slug))
    mail = html.escape(str(account.email))
    frag = f"#acct={quote(str(account.slug), safe='')}&key={quote(key_raw, safe='')}"
    cabinet = (
        f"<p><a id=\"cabinet\" href=\"/{html.escape(frag)}\">Открыть кабинет</a> — "
        "тенант и ключ подставятся в браузере сами (в адрес запроса они не "
        "попадают: всё после <code>#</code> остаётся в браузере).</p>"
        "<script>(function(){var a=document.getElementById('cabinet');"
        "if(a){setTimeout(function(){location.replace('/'+a.hash);},1500);}})();"
        "</script>"
    )
    key = html.escape(key_raw)
    slug = slug_html
    curl = (
        f"curl -H 'X-Tenant-Id: {slug}' -H 'Authorization: Bearer {key}' "
        "-H 'Content-Type: application/json' "
        "-d '{\"thread_id\": \"my-app\", \"idea\": \"...\"}' "
        "http://127.0.0.1:8000/api/threads/run"
    )
    path = invite_path(ref_code)
    invite = (
        f"<p>Пригласите друга: <code>{html.escape(path)}</code> — бесплатный забег "
        "начислится, когда его продукт выйдет в свет (L65).</p>"
        if path
        else ""
    )
    body = (
        f"<p>Вы вошли как <b>{mail}</b>. Тенант: <code>{slug}</code>, "
        f"кредитов забегов: {int(account.credits)}.</p>"
        f"{cabinet}"
        "<p>Ключ доступа к API (сохраните — второй раз он не показывается):</p>"
        f"<pre>{key}</pre>"
        "<p>Проверить ключ и остаток кредитов: <code>GET /api/account</code>.</p>"
        f"<pre>{html.escape(curl)}</pre>"
        f"{invite}"
        f"<p>Кредиты пополняет владелец: "
        f"<code>factory account grant {mail} 5</code> · "
        "<a href=\"/pricing\">тарифы и кредиты</a></p>"
    )
    return _auth_page("Вход выполнен", body)


def _send_login_link(settings: Any, to: str, url: str, expires_at: str) -> bool:
    """Отправить ссылку входа письмом (L67). Никогда не бросает.

    Письмо уходит тем же SMTP, что и письма проспектинга (`publish_email_*`).
    Адрес в письме не логируем и ссылку в лог не пишем: по ней входят.
    Не настроен ящик или почта лежит -> `False`, и тогда ссылка остаётся на
    странице входа — вход не должен ломаться из-за почты.
    """
    from factory.services import mail as mail_service

    cfg = mail_service.MailConfig.from_settings(settings)
    if not cfg.configured:
        return False
    body = (
        "Здравствуйте!\n\n"
        "Ваша ссылка для входа в AI Project Factory:\n"
        f"{url}\n\n"
        f"Ссылка одноразовая и действует до {expires_at}.\n"
        "Если вы не запрашивали вход — просто удалите это письмо.\n"
    )
    try:
        res = mail_service.send_message(
            cfg,
            to=to,
            subject="Вход в AI Project Factory",
            body=body,
            headers={
                "Auto-Submitted": "auto-generated",
                "X-Auto-Response-Suppress": "All",
            },
        )
    except Exception as exc:  # noqa: BLE001 — почта не должна ломать вход
        logger.warning("Ссылка входа не отправлена письмом: %s", exc)
        return False
    if res.get("ok"):
        logger.info("Ссылка входа отправлена письмом")
        return True
    logger.warning("Ссылка входа не отправлена письмом: %s", res.get("error"))
    return False


class LoginRequest(BaseModel):
    """Запрос одноразовой ссылки входа (L63), приглашения (L65) и согласия (L106)."""

    email: str = Field(default="", max_length=254)
    ref: str = Field(default="", max_length=64)
    # L106: пустое по умолчанию согласие на письмо — как пустая галочка в форме.
    consent: bool = False


@app.get("/login", response_class=HTMLResponse)
async def login_page(ref: str = Query(default="", max_length=64)) -> HTMLResponse:
    """Страница входа по e-mail (L63) и по приглашению `?ref=<код>` (L65).

    Выключенные аккаунты объясняются по шагам (L67): раньше страница просто
    говорила «не включено», и было непонятно, что включить, чтобы вход при этом
    не отдавал ключ любому, кто назовёт чужой e-mail.
    """
    settings = get_settings()
    if not settings.accounts_enabled:
        return _auth_page(
            "Вход выключен",
            "<p>Аккаунты не включены. Задайте <code>FACTORY_ACCOUNTS_ENABLED=true</code> "
            "и перезапустите <code>factory web</code>.</p>"
            "<p>Чтобы ссылку входа нельзя было получить по чужому адресу, включите "
            "доставку письмом: <code>FACTORY_AUTH_EMAIL_LINK=true</code> и SMTP "
            "(<code>FACTORY_PUBLISH_EMAIL_SMTP_HOST</code>, "
            "<code>FACTORY_PUBLISH_EMAIL_FROM</code>) — тогда аккаунты включаются "
            "сами, без <code>FACTORY_ACCOUNTS_ENABLED</code>.</p>"
            "<p><a href=\"/pricing\">Тарифы и кредиты</a></p>",
            status_code=403,
        )
    return _auth_page(
        "Вход в AI Factory",
        _login_form(ref, email_link=bool(settings.auth_email_link)),
    )


@app.post("/api/auth/login", status_code=202)
async def auth_login(body: LoginRequest, request: Request) -> dict:
    """Выдать одноразовую ссылку входа (L63) и отправить её письмом (L67).

    Ссылка уходит письмом, когда включены `FACTORY_AUTH_EMAIL_LINK` и SMTP; если
    почты нет, она печатается на `/login` — локально это удобно, но в проде
    отдавала бы ключ любому, кто назовёт чужой адрес. `FACTORY_AUTH_SHOW_LINK=false`
    убирает ссылку из ответа совсем. Адрес фабрики берётся из `FACTORY_PUBLIC_URL`,
    а если он не задан — из самого запроса: относительная ссылка в письме бесполезна.
    """
    from factory.services.accounts import valid_email

    settings = get_settings()
    store = _account_store(settings)
    if store is None:
        raise HTTPException(
            status_code=403, detail="Аккаунты выключены (FACTORY_ACCOUNTS_ENABLED)",
        )
    mail_to = valid_email(body.email)
    if not mail_to:
        raise HTTPException(status_code=400, detail="Нужен корректный e-mail")
    # L106: письмо уходит только с согласием — пустая галочка в форме даёт 400,
    # и ссылка входа при этом не создаётся (в письме её больше не увидит никто).
    if bool(getattr(settings, "auth_email_link", False)) and not body.consent:
        raise HTTPException(
            status_code=400,
            detail=(
                "Нужно согласие на письмо со ссылкой входа: поставьте галочку "
                "в форме на /login"
            ),
        )
    if bool(getattr(settings, "auth_email_link", False)):
        # L107: потолок на письма. Ручка открыта людям, а письмо уходит с нашего
        # ящика: не больше трёх писем в сутки на посетителя и сорока со всего
        # стенда. Ссылка при отказе не создаётся — её всё равно некому увидеть.
        ip = _client_ip(request)
        # `rps=0`: секундный лимит здесь вреден (двойной клик по кнопке входа
        # получал бы отказ), а суточной квоты на письма хватает с запасом.
        ok_ip, _, _ = _rate_limiter.check(
            f"{LOGIN_MAIL_KEY}:ip:{ip}", rps=0, daily_quota=LOGIN_MAIL_PER_IP_DAY,
        )
        ok_all, _, _ = _rate_limiter.check(
            LOGIN_MAIL_KEY, rps=0, daily_quota=LOGIN_MAIL_PER_DAY,
        )
        if not (ok_ip and ok_all):
            raise HTTPException(
                status_code=429,
                detail=(
                    "Писем со ссылкой входа сегодня больше не отправим — "
                    "попробуйте позже"
                ),
            )
    link = store.request_login(mail_to, ref=body.ref)
    if link is None:
        raise HTTPException(status_code=400, detail="Нужен корректный e-mail")
    url = f"{_public_base(request)}{link.path}"
    emailed = False
    if bool(getattr(settings, "auth_email_link", False)):
        emailed = _send_login_link(settings, mail_to, url, link.expires_at)
    visible = bool(getattr(settings, "auth_show_link", True)) and not emailed
    return {
        "requested": True,
        "path": link.path,
        "url": url if visible else "",
        "expires_at": link.expires_at,
        "ref": _referral_store(settings).owner_of_code(body.ref),
        "emailed": emailed,
        "detail": (
            "Письмо со ссылкой входа отправлено — проверьте ящик"
            if emailed
            else "Письмо фабрика не отправляет: откройте ссылку сами"
        ),
    }


@app.get("/auth/{token}", response_class=HTMLResponse)
async def auth_confirm(token: str) -> HTMLResponse:
    """Подтвердить ссылку входа: аккаунт, ключ и кредиты (L63).

    Ссылка одноразовая; просроченная или уже использованная даёт 410.
    """
    settings = get_settings()
    store = _account_store(settings)
    if store is None:
        return _auth_page(
            "Вход выключен",
            "<p>Аккаунты не включены: ссылка входа не работает.</p>",
            status_code=403,
        )
    # Приглашение (L65): засчитываем только новую регистрацию, а не повторный
    # вход уже существующего аккаунта, — иначе приглашали бы своих же.
    info = store.token_info(token)
    existed = bool(info.get("email")) and store.by_email(info["email"]) is not None
    account = store.confirm_login(token)
    if account is None:
        return _auth_page(
            "Ссылка недействительна",
            "<p>Ссылка одноразовая и живёт 15 минут. Запросите новую на "
            "<a href=\"/login\">/login</a>.</p>",
            status_code=410,
        )
    referrals = _referral_store(settings)
    if not existed and info.get("ref"):
        try:
            invite = referrals.register(info["ref"], account.slug)
            if invite is not None:
                logger.info("Приглашение: %s → %s", invite.slug, invite.by)
        except Exception as exc:  # noqa: BLE001 — учёт не должен ломать вход
            logger.warning("Приглашение не записано: %s", exc)
    return _auth_ok_page(account, referrals.code_for(account.slug))


@app.get("/api/account")
async def account_view(request: Request) -> dict:
    """Свой аккаунт по предъявленному ключу (L63): кредиты, ключ и приглашения."""
    settings = get_settings()
    store = _account_store(settings)
    if store is None:
        raise HTTPException(
            status_code=404, detail="Аккаунты выключены (FACTORY_ACCOUNTS_ENABLED)",
        )
    account = store.by_key(_bearer_token(request))
    if account is None:
        raise HTTPException(
            status_code=401, detail="Нужен ключ аккаунта в заголовке Authorization: Bearer",
        )
    from factory.services import billing

    payload = account.as_public_dict()
    # Ссылка приглашения абсолютная и без FACTORY_PUBLIC_URL (L67): берём адрес
    # из запроса — относительную ссылку человеку не отправить.
    payload["referral"] = _referral_store(settings).stats(account.slug).as_dict(
        _public_base(request)
    )
    # Состояние чекаута без секретов (L70): кабинет по нему решает, показывать ли
    # кнопку «Пополнить», и честно говорит, чего не хватает, если она не нужна.
    payload["billing"] = billing.status(settings)
    return payload


@app.get("/api/referral")
async def referral_view(request: Request) -> dict:
    """Своя реферальная ссылка и её результат (L65): приглашённые и релизы."""
    settings = get_settings()
    store = _account_store(settings)
    if store is None:
        raise HTTPException(
            status_code=404, detail="Аккаунты выключены (FACTORY_ACCOUNTS_ENABLED)",
        )
    account = store.by_key(_bearer_token(request))
    if account is None:
        raise HTTPException(
            status_code=401, detail="Нужен ключ аккаунта в заголовке Authorization: Bearer",
        )
    referrals = _referral_store(settings)
    referrals.code_for(account.slug)
    return referrals.stats(account.slug).as_dict(_public_base(request))


# ------------------------------------------------------- оплата кредитов (L70)


def _billing_ledger(settings: Any) -> Any:
    """Журнал обработанных сессий оплаты: одна сессия — одно начисление."""
    from factory.services import billing

    return billing.BillingLedger(getattr(settings, "billing_path", "data/billing.json"))


@app.post("/api/billing/checkout", status_code=202)
async def billing_checkout(request: Request) -> dict:
    """Начать оплату кредитов: Stripe Checkout Session для своего аккаунта (L70).

    Нужен ключ аккаунта (`Authorization: Bearer`): платить за чужой аккаунт
    нельзя, анонимно — тоже. Без платёжных ключей отвечаем 503 и перечисляем,
    что задать: чекаута нет, и притворяться не надо. Кредиты здесь не
    начисляются — только после подтверждения оплаты.
    """
    from factory.services import billing

    settings = get_settings()
    store = _account_store(settings)
    if store is None:
        raise HTTPException(
            status_code=404, detail="Аккаунты выключены (FACTORY_ACCOUNTS_ENABLED)",
        )
    account = store.by_key(_bearer_token(request))
    if account is None:
        raise HTTPException(
            status_code=401, detail="Нужен ключ аккаунта в заголовке Authorization: Bearer",
        )
    if not billing.configured(settings):
        raise HTTPException(
            status_code=503,
            detail="Оплата не подключена: задайте " + ", ".join(billing.missing(settings)),
        )
    base = _public_base(request)
    res = billing.create_checkout(
        settings,
        slug=account.slug,
        email=account.email,
        # {CHECKOUT_SESSION_ID} подставит Stripe: без него страница возврата не
        # узнает, какую сессию подтверждать.
        success_url=f"{base}/billing/done?session_id={{CHECKOUT_SESSION_ID}}",
        cancel_url=f"{base}/pricing",
    )
    if not res.ok:
        raise HTTPException(status_code=502, detail=res.detail)
    return res.as_dict()


class WebhookAck(BaseModel):
    """Ответ платёжному серверу: 200 значит «получили», иначе Stripe повторит."""

    ok: bool = True
    granted: int = 0
    already: bool = False
    ignored: str = ""
    detail: str = ""


@app.post("/api/billing/webhook")
async def billing_webhook(request: Request) -> dict:
    """Вебхук Stripe: подпись проверяем, кредиты начисляем один раз (L70).

    Тело читаем сырым (`await request.body()`): подпись считается по точным
    байтам, а не по пересобранному JSON. Событие чужого типа — 200 «ignored»,
    иначе Stripe будет повторять его сутками. Неоплаченная сессия (асинхронные
    способы оплаты) тоже не начисляется: ждём `async_payment_succeeded`.
    """
    from factory.services import billing

    settings = get_settings()
    secret = str(getattr(settings, "stripe_webhook_secret", "") or "")
    if not secret:
        raise HTTPException(
            status_code=503,
            detail="Вебхук не настроен: задайте FACTORY_STRIPE_WEBHOOK_SECRET",
        )
    payload = await request.body()
    signature = request.headers.get("stripe-signature", "")
    if not billing.verify_signature(secret, signature, payload):
        logger.warning("Вебхук оплаты: подпись не сходится")
        raise HTTPException(status_code=400, detail="Подпись вебхука не сходится")
    try:
        event = json.loads(payload.decode("utf-8") or "{}")
    except (ValueError, UnicodeDecodeError):
        raise HTTPException(status_code=400, detail="Тело вебхука — не JSON") from None
    if not isinstance(event, dict):
        raise HTTPException(status_code=400, detail="Тело вебхука — не объект")
    etype = str(event.get("type") or "")
    if etype not in billing.GRANT_EVENTS:
        return WebhookAck(ignored=etype or "unknown").model_dump()
    data = event.get("data") if isinstance(event.get("data"), dict) else {}
    session = data.get("object") if isinstance(data.get("object"), dict) else {}
    if not session:
        raise HTTPException(status_code=400, detail="В вебхуке нет объекта сессии")
    result = billing.grant(
        _account_store(settings),
        _billing_ledger(settings),
        settings,
        session,
        source="webhook",
    )
    if not result.get("ok") and result.get("paid"):
        # Деньги пришли, а начислить некому: аккаунт удалён или выключены
        # аккаунты. Отвечаем 200, чтобы Stripe не долбил повторами, но пишем в
        # лог — владелец увидит и начислит руками (`factory account grant`).
        logger.warning("Оплата без начисления: %s", result.get("detail"))
    return WebhookAck(
        ok=bool(result.get("ok")),
        granted=int(result.get("granted") or 0),
        already=bool(result.get("already")),
        detail=str(result.get("detail") or ""),
    ).model_dump()


@app.get("/billing/done", response_class=HTMLResponse)
async def billing_done(
    session_id: str = Query(default="", max_length=200),
) -> HTMLResponse:
    """Страница возврата из Stripe: подтверждает оплату и показывает итог (L70).

    Никакого «нажал — получил»: id сессии из адреса сам по себе ничего не
    доказывает, поэтому сессия перечитывается с сервера Stripe по секретному
    ключу. Не оплачена (или Stripe недоступен) — так и пишем, кредиты не идут.
    """
    from factory.services import billing

    settings = get_settings()
    if not billing.configured(settings):
        return _auth_page(
            "Оплата не подключена",
            "<p>Чекаут выключен: на фабрике не заданы платёжные ключи "
            "(<code>FACTORY_STRIPE_SECRET_KEY</code>, "
            "<code>FACTORY_STRIPE_PRICE_ID</code>).</p>"
            "<p>Кредиты начисляет владелец: "
            "<code>factory account grant <e-mail> N</code> · "
            "<a href=\"/pricing\">тарифы и кредиты</a></p>",
        )
    result = billing.confirm_session(
        settings, _account_store(settings), _billing_ledger(settings), session_id,
    )
    slug = html.escape(str(result.get("slug") or ""))
    balance = int(result.get("balance") or 0)
    if result.get("ok") and result.get("already"):
        return _auth_page(
            "Оплата уже начислена",
            f"<p>Аккаунт <code>{slug}</code>: кредиты по этой оплате уже начислены, "
            f"второй раз мы их не выдаём. Остаток: {balance}.</p>"
            "<p><a href=\"/pricing\">Тарифы и кредиты</a> · "
            "<a href=\"/\">кабинет</a></p>",
        )
    if result.get("ok"):
        return _auth_page(
            "Оплата получена",
            f"<p>Аккаунт <code>{slug}</code>: начислено "
            f"<b>{int(result.get('granted') or 0)}</b> забегов. "
            f"Остаток: {balance}.</p>"
            "<p>Запускать забеги можно из кабинета: <a href=\"/\">раздел «Аккаунт»</a>. "
            "Чекаут и кредиты — <a href=\"/pricing\">/pricing</a>.</p>",
        )
    return _auth_page(
        "Оплата ещё не подтверждена",
        f"<p>{html.escape(str(result.get('detail') or 'Оплата не подтверждена'))}.</p>"
        "<p>Обновите страницу через минуту: Stripe присылает подтверждение "
        "вебхуком, и кредиты приходят сами.</p>"
        "<p><a href=\"/pricing\">Тарифы и кредиты</a></p>",
        status_code=402,
    )


@app.get("/api/unsubscribe", response_class=HTMLResponse)
async def unsubscribe_link(
    request: Request,
    t: str = Query(default="", max_length=512),
) -> HTMLResponse:
    """Страница по ссылке из письма: подтверждение отписки (GET ничего не меняет).

    Почтовый клиент с кнопкой «Отписаться» дёрнет URL сам — POST-ом
    (`List-Unsubscribe-Post`), а человеку по обычной ссылке показываем
    кнопку: случайный переход по ссылке не должен отписывать адресата.
    """
    settings = get_settings()
    token = t or request.query_params.get(UNSUBSCRIBE_PARAM, "")
    email = verify_token(token, str(settings.unsubscribe_secret or ""))
    if not email:
        return _unsub_html(
            "Ссылка недействительна",
            "Токен в ссылке не подходит: возможно, письмо переслали или ссылка "
            "обрезана переносом строки. Ответьте на письмо словом «отписаться» — "
            "и адрес уберут вручную.",
            status_code=400,
        )
    return _unsub_html(
        "Отписка от писем",
        f"Отписать адрес {email} от рассылки? После подтверждения этому адресу "
        "письма больше не отправляются.",
        form_token=token,
    )


@app.post("/api/unsubscribe")
async def unsubscribe_one_click(
    request: Request,
    t: str = Query(default="", max_length=512),
) -> JSONResponse:
    """Отписка в один клик (RFC 8058): POST по ссылке из `List-Unsubscribe`.

    Почтовые клиенты шлют `POST` с телом `List-Unsubscribe=One-Click` и не
    показывают человеку никакой страницы, поэтому здесь JSON, а не HTML.
    Токен берётся из query, из формы или из тела — что нашлось. Неверный
    токен -> 400 (и ничего не меняется), верный -> адрес в `OptOutStore`.
    """
    from factory.services.optout import OptOutStore

    settings = get_settings()
    token = t or request.query_params.get(UNSUBSCRIBE_PARAM, "")
    if not token:
        try:
            form = await request.form()
            token = str(form.get(UNSUBSCRIBE_PARAM, "") or "")
        except Exception:  # noqa: BLE001 — не форма и не JSON — не беда
            token = ""
    if not token:
        try:
            raw = (await request.body()).decode("utf-8", "replace")
            fields = dict(pair.split("=", 1) for pair in raw.split("&") if "=" in pair)
            token = fields.get(UNSUBSCRIBE_PARAM, "")
        except Exception:  # noqa: BLE001 — тело нечитаемо -> токена нет
            token = ""
    store = OptOutStore(settings.optout_path)
    result = apply_token(
        token,
        store,
        secret=str(settings.unsubscribe_secret or ""),
        source="one-click",
    )
    if not result.get("ok"):
        return JSONResponse(
            status_code=400,
            content={"ok": False, "detail": str(result.get("detail", "ссылка недействительна"))},
        )
    return JSONResponse(
        content={
            "ok": True,
            "email": str(result.get("email", "")),
            "detail": "адрес добавлен в список отказов",
        },
    )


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
