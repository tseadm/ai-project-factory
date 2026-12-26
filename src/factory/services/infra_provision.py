"""Инфраструктура из коробки: БД, ключи и секреты продукта-приложения (L72).

До L72 продукт-«приложение» выезжал в свет без доступов: база, ключи API и
авторизация были отдельным шагом владельца, поэтому после первого релиза
продукт не мог ни завести пользователя, ни сохранить данные (SQLite в
контейнере теряется вместе с инстансом). План продукта обещал «приложение с
базой», но базу никто не создавал.

Здесь это часть забега, а не отдельная задача владельца:

* **часть плана продукта** — `requirements(idea)` детерминированно говорит,
  какие переменные нужны приложению (`DATABASE_URL`, `SUPABASE_URL`,
  `SUPABASE_ANON_KEY`, а при ролях и доступе — ещё `SUPABASE_SERVICE_KEY`), а
  `plan_line(idea)` уходит в промпт архитектора: код продукта читает доступы
  из окружения с откатом на SQLite;
* **провижининг** — `provision()` находит или создаёт проект в Supabase
  Management API (`POST /v1/projects`), читает ключи проекта
  (`GET /v1/projects/{ref}/api-keys`) и возвращает адрес API, строку
  подключения к Postgres и ключи;
* **идемпотентность** — `ensure()` сначала смотрит в `infra.json` продукта
  (публичная запись, без секретов) и в `data/infra/<id>.json` (секреты, вне
  git): повторный деплой не заводит вторую базу и не ходит в сеть;
* **секреты не текут** — `as_dict()` отдаёт только имена переменных и адрес
  API; строка подключения с паролем и ключи живут в `data/infra/` и уходят
  продукту на хостинге, а не в лог и не в ответы API;
* **честный отказ** — без `FACTORY_SUPABASE_ACCESS_TOKEN` и
  `FACTORY_SUPABASE_ORG_ID` `configured()` False, а `provision()` возвращает
  `status="refused"` с перечнем переменных. Продукт при этом не ломается:
  остаётся на своей SQLite и честно об этом пишет.
"""

from __future__ import annotations

import json
import logging
import re
import secrets as _secrets
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import httpx

from factory.domain.idea import Idea
from factory.services.product_kind import idea_text, is_app

logger = logging.getLogger(__name__)

# Supabase Management API: создание проекта и чтение его ключей.
SUPABASE_API = "https://api.supabase.com/v1"
SUPABASE_PLAN = "free"
HTTP_TIMEOUT = 30.0
DEFAULT_REGION = "eu-central-1"
# Публичная запись провижининга в каталоге продукта (без секретов).
INFRA_FILE = "infra.json"
PROJECT_NAME_PREFIX = "factory-"
# Секреты продуктов: `data/` в .gitignore, наружу они уходят только хостингу.
DEFAULT_INFRA_PATH = Path("data/infra")

# Что фабрика обещает продукту-приложению. `DATABASE_URL` читает код продукта
# (с откатом на SQLite), `SUPABASE_URL`/`SUPABASE_ANON_KEY` — авторизация и API.
REQUIRED_VARS = ("DATABASE_URL", "SUPABASE_URL", "SUPABASE_ANON_KEY")
SERVICE_KEY_VAR = "SUPABASE_SERVICE_KEY"
# Роли и доступ в идее значат, что серверу нужен админский ключ (обходит RLS).
AUTH_RE = re.compile(
    r"авториз|аутентифик|регистрац|логин|вход в аккаунт|рол[ьи]\b|"
    r"прав[ао] доступа|разграничен"
)


def _str(value: Any) -> str:
    return str(value or "").strip()


def _slug(value: str) -> str:
    """Слаг для имени проекта в Supabase (`[a-z0-9-]`, без пустых имён)."""
    return re.sub(r"[^a-z0-9-]+", "-", str(value or "").lower()).strip("-") or "project"


def project_name(project_id: str) -> str:
    """Имя проекта Supabase: `factory-<слаг>` — по нему же его и находим."""
    return (PROJECT_NAME_PREFIX + _slug(project_id))[:60]


# ------------------------------------------------------------------ настройки


def missing(settings: Any) -> list[str]:
    """Каких переменных не хватает для провижининга (имена, без значений)."""
    out: list[str] = []
    if not _str(getattr(settings, "supabase_access_token", "")):
        out.append("FACTORY_SUPABASE_ACCESS_TOKEN")
    if not _str(getattr(settings, "supabase_org_id", "")):
        out.append("FACTORY_SUPABASE_ORG_ID")
    return out


def configured(settings: Any) -> bool:
    """Провижининг включается только когда есть и токен, и организация."""
    return not missing(settings)


def region_of(settings: Any) -> str:
    """Регион проекта Supabase (по умолчанию — ближайший к Европе free-регион)."""
    return _str(getattr(settings, "supabase_region", "")) or DEFAULT_REGION


def status(settings: Any) -> dict[str, Any]:
    """Состояние провижининга для `/api/config`: без токена и пароля."""
    return {
        "configured": configured(settings),
        "missing": missing(settings),
        "region": region_of(settings),
    }


# ------------------------------------------------------- что нужно продукту


def requirements(idea: Idea | None) -> list[str]:
    """Какие переменные инфраструктуры нужны продукту (детерминированно).

    Витрине — ничего: у лендинга нет ни базы, ни пользователей. Приложению —
    `DATABASE_URL` и ключи Supabase; роли и доступ в идее добавляют
    `SUPABASE_SERVICE_KEY` (серверные операции в обход RLS).
    """
    if not is_app(idea):
        return []
    keys = list(REQUIRED_VARS)
    if AUTH_RE.search(idea_text(idea).lower()):
        keys.append(SERVICE_KEY_VAR)
    return keys


def plan_line(idea: Idea | None) -> str:
    """Строка про инфраструктуру для промпта архитектора (L72).

    Пустая у витрины: лендингу база и доступы не нужны, и путать план
    лишними требованиями нельзя.
    """
    keys = requirements(idea)
    if not keys:
        return ""
    return (
        "ИНФРАСТРУКТУРА (L72): приложению нужны настоящие БД и доступы — фабрика "
        "сама создаёт проект Supabase и передаёт продукту переменные "
        + ", ".join(keys)
        + ". Код продукта обязан читать их из окружения (os.environ / os.getenv) "
        "и работать на SQLite, когда переменной нет: заводить доступы руками "
        "или требовать их в плане не нужно.\n"
    )


# ------------------------------------------------------------------ результат


@dataclass(frozen=True)
class InfraResult:
    """Итог провижининга: доступы продукта и честный статус.

    Секреты (`db_url`, `anon_key`, `service_key`) в `as_dict()` не попадают:
    наружу — только имена переменных и адрес API. В лог и в отчёт идёт
    `as_line()`.
    """

    ok: bool = False
    # ready -> проект уже был; created -> создан сейчас; refused -> не вышло.
    status: str = ""
    project_ref: str = ""
    api_url: str = ""
    db_url: str = ""
    anon_key: str = ""
    service_key: str = ""
    detail: str = ""

    def env_vars(self) -> dict[str, str]:
        """Переменные окружения продукта (значения — секреты, не для логов)."""
        out: dict[str, str] = {}
        if self.db_url:
            out["DATABASE_URL"] = self.db_url
        if self.api_url:
            out["SUPABASE_URL"] = self.api_url
        if self.anon_key:
            out["SUPABASE_ANON_KEY"] = self.anon_key
        if self.service_key:
            out[SERVICE_KEY_VAR] = self.service_key
        return out

    def as_dict(self) -> dict[str, Any]:
        return {
            "ok": self.ok,
            "status": self.status,
            "project_ref": self.project_ref,
            "api_url": self.api_url,
            "env": sorted(self.env_vars()),
            "detail": self.detail,
        }

    def as_line(self) -> str:
        """Короткая строка для отчёта и лога деплоя — без секретов."""
        if not self.ok:
            return f"инфраструктура: {self.detail or 'не подключена'}"
        names = ", ".join(sorted(self.env_vars())) or "нет переменных"
        if self.status == "pool":
            return f"инфраструктура: слот пула {self.project_ref} выдан, {names}"
        state = "создан" if self.status == "created" else "уже был"
        return f"инфраструктура: проект Supabase {self.project_ref} ({state}), {names}"


# ------------------------------------------------------------ хранилище файлов


def record_path(project_dir: Path | str) -> Path:
    """Публичная запись провижининга в каталоге продукта."""
    return Path(project_dir) / INFRA_FILE


def secrets_path(settings: Any, project_id: str) -> Path:
    """Файл секретов продукта: `data/infra/<слаг>.json` (вне git)."""
    raw = getattr(settings, "infra_path", None) or DEFAULT_INFRA_PATH
    return Path(raw) / f"{_slug(project_id)}.json"


def _read_json(path: Path) -> dict:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def _write_json(path: Path, data: dict, *, private: bool = False) -> bool:
    """Записать JSON; битый диск не роняет деплой, а честно логируется."""
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
        if private:
            path.chmod(0o600)
    except OSError as exc:
        logger.warning("Файл инфраструктуры не записан (%s): %s", path, exc)
        return False
    return True


def read_record(project_dir: Path | str) -> dict:
    """Публичная запись `infra.json` продукта (секретов в ней нет)."""
    return _read_json(record_path(project_dir))


def stored_env(settings: Any, project_id: str) -> dict[str, str]:
    """Секреты продукта из `data/infra/<id>.json` — для хостинга и отчёта."""
    data = _read_json(secrets_path(settings, project_id))
    env = data.get("env")
    if not isinstance(env, dict):
        return {}
    return {str(key): str(value) for key, value in env.items() if value}


# ------------------------------------------------------------------ Supabase


def _headers(settings: Any) -> dict[str, str]:
    """Только заголовок авторизации: токен не попадает ни в лог, ни в ответ."""
    return {
        "Authorization": f"Bearer {_str(getattr(settings, 'supabase_access_token', ''))}",
        "Content-Type": "application/json",
    }


def _refusal(res: Any) -> str:
    """Причина отказа Supabase: `message`, иначе короткий хвост ответа."""
    try:
        data = res.json()
    except Exception:  # noqa: BLE001 — тело может быть не JSON
        data = None
    if isinstance(data, dict):
        for key in ("message", "error", "detail"):
            text = _str(data.get(key))
            if text:
                return text[:200]
    return _str(getattr(res, "text", ""))[:200] or "без подробностей"


def _find_project(client: httpx.Client, headers: dict, name: str) -> dict:
    """Найти проект по имени: `GET /projects` отдаёт проекты организации.

    Сетевую ошибку НЕ глотаем: «не смогли спросить» и «проекта нет» — разные
    вещи. Если бы поиск молча возвращал «нет проекта», деплой пошёл бы создавать
    дубль базы вместо честного «Supabase недоступен».
    """
    res = client.get(f"{SUPABASE_API}/projects", headers=headers)
    if res.status_code >= 300:
        return {}
    try:
        items = res.json() or []
    except ValueError:
        return {}
    for item in items:
        if isinstance(item, dict) and _str(item.get("name")) == name:
            return item
    return {}


def _project_keys(client: httpx.Client, headers: dict, ref: str) -> tuple[str, str]:
    """Ключи проекта `(anon, service_role)`; нет ключей -> пустые строки."""
    try:
        res = client.get(f"{SUPABASE_API}/projects/{ref}/api-keys", headers=headers)
    except httpx.HTTPError as exc:
        logger.warning("Supabase: ключи проекта %s: %s", ref, exc)
        return "", ""
    if res.status_code >= 300:
        return "", ""
    try:
        items = res.json() or []
    except ValueError:
        return "", ""
    anon = service = ""
    for item in items:
        if not isinstance(item, dict):
            continue
        name = _str(item.get("name") or item.get("id"))
        value = _str(item.get("api_key") or item.get("secret_key") or item.get("value"))
        if name in ("anon", "publishable"):
            anon = value
        elif name in ("service_role", "secret"):
            service = value
    return anon, service


def _db_url(project: dict, password: str) -> str:
    """Строка подключения к Postgres проекта (`database.host` из ответа API)."""
    database = project.get("database") if isinstance(project.get("database"), dict) else {}
    host = _str(database.get("host"))
    ref = _str(project.get("id"))
    if not host and ref:
        host = f"db.{ref}.supabase.co"
    if not host:
        return ""
    port = _str(database.get("port")) or "5432"
    user = _str(database.get("user_name")) or "postgres"
    name = _str(database.get("db_name")) or "postgres"
    return f"postgresql://{user}:{password}@{host}:{port}/{name}"


def _new_password() -> str:
    """Пароль БД проекта: буква, цифра и случайный хвост (требования Supabase)."""
    return f"F{_secrets.token_urlsafe(18)}9"


def provision(
    settings: Any,
    project_id: str,
    *,
    password: str = "",
    timeout: float = HTTP_TIMEOUT,
) -> InfraResult:
    """Создать (или найти) проект Supabase под продукт.

    Никогда не бросает: сеть, отказ Supabase и нехватка ключей — это
    `InfraResult(ok=False, status="refused", detail=…)`. Токен и пароль в лог
    не попадают.
    """
    if not configured(settings):
        return InfraResult(
            status="refused",
            detail="Инфраструктура не подключена: задайте " + ", ".join(missing(settings)),
        )
    name = project_name(project_id)
    own_pass = password or _str(getattr(settings, "supabase_db_pass", ""))
    db_pass = own_pass or _new_password()
    headers = _headers(settings)
    created = False
    try:
        with httpx.Client(timeout=timeout) as client:
            project = _find_project(client, headers, name)
            if not project:
                payload = {
                    "organization_id": _str(getattr(settings, "supabase_org_id", "")),
                    "name": name,
                    "db_pass": db_pass,
                    "region": region_of(settings),
                    "plan": SUPABASE_PLAN,
                }
                res = client.post(f"{SUPABASE_API}/projects", headers=headers, json=payload)
                if res.status_code >= 300:
                    detail = _refusal(res)
                    logger.warning(
                        "Supabase: создать проект %s -> HTTP %s %s",
                        name, res.status_code, detail,
                    )
                    return InfraResult(
                        status="refused",
                        detail=f"Supabase отказал (HTTP {res.status_code}): {detail}",
                    )
                try:
                    data = res.json() or {}
                except ValueError:
                    data = {}
                nested = data.get("project") if isinstance(data.get("project"), dict) else data
                project = nested if isinstance(nested, dict) else {}
                created = True
            ref = _str(project.get("id"))
            if not ref:
                return InfraResult(status="refused", detail="Supabase не вернул id проекта")
            anon, service = _project_keys(client, headers, ref)
    except httpx.HTTPError as exc:
        logger.warning("Supabase недоступен: %s", exc)
        return InfraResult(status="refused", detail="Supabase недоступен, попробуйте позже")
    # Пароль уже существующего проекта нам неизвестен: без явного пароля
    # строку подключения не выдумываем — ключи и адрес API всё равно годятся.
    url = _db_url(project, db_pass) if (created or own_pass) else ""
    detail = f"проект Supabase {name} ({ref})"
    if not anon and not service:
        detail += "; ключи проекта не прочитаны"
    if not url:
        detail += "; пароль БД неизвестен — задайте FACTORY_SUPABASE_DB_PASS"
    return InfraResult(
        ok=True,
        status="created" if created else "ready",
        project_ref=ref,
        api_url=f"https://{ref}.supabase.co",
        db_url=url,
        anon_key=anon,
        service_key=service,
        detail=detail,
    )


def _from_pool(settings: Any, project_dir: Path | str, project_id: str) -> InfraResult | None:
    """Готовый доступ из пула фабрики (L77) — вместо отказа без токенов.

    Пул — это доступы, которые фабрика подготовила заранее
    (`factory infra pool seed --count 4`). Забег не спрашивает токенов у
    человека: он **выдаёт** свободный слот продукту. Свободных слотов нет —
    `None`, и продукт честно остаётся на своей SQLite.
    """
    from factory.services import infra_pool

    if not infra_pool.stats(settings)["free"]:
        return None
    slot = infra_pool.take(settings, project_id)
    if slot is None:
        return None
    result = InfraResult(
        ok=True,
        status="pool",
        project_ref=slot.project_ref or slot.slot_id,
        api_url=slot.api_url,
        db_url=slot.db_url,
        anon_key=slot.anon_key,
        service_key=slot.service_key,
        detail=f"слот пула {slot.slot_id} выдан продукту {project_id}",
    )
    _remember(settings, project_dir, project_id, result, extra={"slot_id": slot.slot_id})
    logger.info("Инфраструктура продукта %s из пула: %s", project_id, slot.slot_id)
    return result


def _remember(
    settings: Any,
    project_dir: Path | str,
    project_id: str,
    result: InfraResult,
    *,
    extra: dict[str, Any] | None = None,
) -> None:
    """Записать публичную запись продукта и его секреты (0600)."""
    now = datetime.now(UTC).isoformat()
    record: dict[str, Any] = {
        "status": result.status,
        "name": project_name(project_id),
        "project_ref": result.project_ref,
        "api_url": result.api_url,
        "region": region_of(settings),
        "env": sorted(result.env_vars()),
        "detail": result.detail,
        "created_at": now,
    }
    record.update(extra or {})
    _write_json(record_path(project_dir), record)
    _write_json(
        secrets_path(settings, project_id),
        {
            "project_ref": result.project_ref,
            "api_url": result.api_url,
            "env": result.env_vars(),
            "created_at": now,
        },
        private=True,
    )


def ensure(
    settings: Any,
    project_dir: Path | str,
    project_id: str,
    *,
    timeout: float = HTTP_TIMEOUT,
) -> InfraResult:
    """Довести инфраструктуру продукта до готовности — без второго проекта.

    Порядок: `infra.json` продукта и секреты в `data/infra` -> свои токены ->
    пул фабрики (L77). Уже созданный проект возвращается как `status="ready"`
    и в сеть не ходит: повторный деплой не заводит вторую базу. Своих токенов
    нет, зато в пуле есть свободный слот — продукт получает готовый доступ
    (`status="pool"`), а не отказ.

    L89: пул обслуживает себя сам — сначала возвращаются слоты продуктов,
    которых больше нет (`reclaim`), затем пул дозаправляется до целевого
    размера (`auto_refill`), если у фабрики есть токены провайдера. Ручных
    команд `factory infra pool seed` больше не нужно.
    """
    record = read_record(project_dir)
    stored = stored_env(settings, project_id)
    ref = _str(record.get("project_ref"))
    if ref and stored:
        return InfraResult(
            ok=True,
            status="ready",
            project_ref=ref,
            api_url=_str(record.get("api_url")) or stored.get("SUPABASE_URL", ""),
            db_url=stored.get("DATABASE_URL", ""),
            anon_key=stored.get("SUPABASE_ANON_KEY", ""),
            service_key=stored.get(SERVICE_KEY_VAR, ""),
            detail=_str(record.get("detail")) or f"проект Supabase {ref}",
        )
    result = provision(settings, project_id, timeout=timeout)
    if result.ok:
        _remember(settings, project_dir, project_id, result)
        return result
    logger.warning("Инфраструктура продукта %s не создана: %s", project_id, result.detail)
    pooled = _from_pool(settings, project_dir, project_id)
    if pooled is not None:
        return pooled
    from factory.services import infra_pool

    # Слоты удалённых продуктов возвращаются в пул — «всё включено» не течёт.
    if infra_pool.reclaim(settings)["freed"]:
        pooled = _from_pool(settings, project_dir, project_id)
        if pooled is not None:
            return pooled
    # Пул пуст, зато у фабрики есть токены — дозаправляем и выдаём слот сами.
    if infra_pool.auto_refill(settings, timeout=timeout).get("grew"):
        pooled = _from_pool(settings, project_dir, project_id)
        if pooled is not None:
            return pooled
    return result
