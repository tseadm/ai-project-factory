"""Деплой на free-tier хостинг (раздел 6.1 / Фаза 3).

Netlify / Vercel позволяют деплоить статику без биллинга. Этот сервис:

  * детектирует тип проекта по содержимому (static / frontend / backendless);
  * генерирует манифест деплоя (netlify.toml / vercel.json);
  * при наличии токена делает реальный deploy через CLI (Netlify) или REST (Vercel);
  * без токена — "dry-run": пишет манифест и план в data/deploy/ и возвращает URL-заглушку;
  * продукт с бэкендом (FastAPI/Flask) статикой не поднимается — он уходит
    на Render: render.yaml + Procfile, а с токеном — web service через REST (L32);
  * если Render отказал (нужна карта, приватный репо, сеть) — бэкенд уезжает
    в serverless на Vercel: одна функция `api/index.py`, карта не нужна (L43);
  * приватный репозиторий Render не читает без GitHub App, а `gitCredentialId`
    через API не принимает — проект можно положить в отдельный публичный
    репозиторий по шаблону `FACTORY_RENDER_PUBLIC_REPO` (L44).

Деплой НЕ требует гейта владельца — это free-tier. Перевод на платный хостинг
регулируется отдельным гейтом MONEY_APPROVAL (трафик-порог).
"""

from __future__ import annotations

import hashlib
import json
import logging
import re
import shutil
import subprocess
import time
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path

import httpx

from factory.services.git_service import mask_credentials

logger = logging.getLogger("factory.deploy")

# Статические страницы -> Netlify (простой); frontend с билдом -> Vercel.
STATIC_MARKERS = ["index.html", "css/", "js/", "assets/"]
FRONTEND_MARKERS = ["package.json", "vite.config", "next.config", "src/", "public/"]

# Netlify REST API: нужен, чтобы детерминированно найти/создать сайт по имени
# проекта. `netlify deploy --site-name X` КАЖДЫЙ раз создаёт НОВЫЙ сайт (при
# занятом имени — с случайным суффиксом), а без --site CLI в неинтерактивном
# режиме заводит сайт со случайным именем. Поэтому сайт готовим сами (L19).
NETLIFY_API = "https://api.netlify.com/api/v1"
# Метки URL в выводе netlify-cli (v27 печатает `Draft URL: <https://…>`).
NETLIFY_URL_LABELS = ("Production URL", "Draft URL", "Unique deploy URL")
NETLIFY_URL_RE = re.compile(r"https://[A-Za-z0-9._-]+\.netlify\.app")

# --- бэкенд продукта (L32) --------------------------------------------------
# Продукт с FastAPI/Flask нельзя отдать статикой: Netlify/Vercel вернут HTML,
# а `/api/...` — 404, и продукт будет «задеплоен», но нерабочий. Бэкенд живёт
# на Render (free web service), который собирает сервис из git-репозитория.
RENDER_API = "https://api.render.com/v1"
RENDER_PLAN = "free"
RENDER_YAML = "render.yaml"
PYTHON_VERSION = "3.12.6"
BACKEND_APP_RE = re.compile(r"(\w+)\s*=\s*(FastAPI|Flask)\s*\(")
# Где приложения не бывает: тесты создают `FastAPI()` для TestClient, а
# скрипты/зависимости — не точка входа продукта.
BACKEND_SKIP_PARTS = {
    ".git", "tests", "test", "node_modules", ".venv", "venv", "__pycache__",
    ".pytest_cache", ".mypy_cache", "dist", "build", "scripts",
}
BACKEND_START = {
    "fastapi": "uvicorn {module}:{var} --host 0.0.0.0 --port $PORT",
    "flask": "gunicorn {module}:{var} --bind 0.0.0.0:$PORT",
}
# Логин/токен в URL remote (`https://<token>@github.com/o/r.git`) — это секрет.
# `FACTORY_GIT_REMOTE_URL` задаётся именно так, чтобы push работал без спроса
# пароля, а Render получает `repo` в теле запроса: токен туда уходить не должен (L41).
_REPO_CREDENTIALS_RE = re.compile(r"(https?://)[^/@\s]+@")
# Отказы Render, которые не лечатся перебором имён сервиса (L42): нет карты в
# аккаунте (402, «payment information is required» — даже для free-плана) и
# недоступный репозиторий (400, «invalid or unfetchable» — приватный репо без
# GitHub App). Раньше это выглядело как generic `service_failed`.
RENDER_REFUSAL_RE = {
    "render_billing_required": re.compile(r"payment information is required", re.I),
    "repo_unfetchable": re.compile(r"repository url is invalid or unfetchable", re.I),
}
RENDER_REFUSAL_HINTS = {
    "render_billing_required": (
        "Render требует карту в аккаунте (HTTP 402) — даже для free-плана: "
        "https://dashboard.render.com/billing"
    ),
    "repo_unfetchable": (
        "Render не читает репозиторий: приватный репо подключается к Render через "
        "GitHub App (Configure account в дашборде), либо репо должен быть публичным; "
        "FACTORY_RENDER_PUBLIC_REPO кладёт проект в отдельный публичный репозиторий (L44)"
    ),
}
# Текст ответа Render в логе: 200 символов обрезали самую суть («Accepted
# formats…», ссылка на биллинг), поэтому храним 400 (L42).
RENDER_ERROR_CHARS = 400

# --- per-project публичный репозиторий для Render (L44) ----------------------
# Render REST не принимает `gitCredentialId` (`GET /v1/git-credentials` -> 404),
# а GitHub App для приватного репозитория подключается руками в дашборде.
# Поэтому проект можно положить в отдельный ПУБЛИЧНЫЙ репозиторий (по одному на
# проект): токен нужен только на `git push`, а в теле `POST /v1/services` уходит
# тот же адрес без кредов — Render читает его анонимно.
RENDER_PUBLIC_REPO_PLACEHOLDER = "{project}"
# Дольше двух минут push в публичный репозиторий не идёт даже с большой историей.
RENDER_PUBLIC_REPO_PUSH_TIMEOUT = 180


def project_slug(project_id: str) -> str:
    """Слаг проекта для имени сервиса и репозитория (Render ждёт `[a-z0-9-]`)."""
    return re.sub(r"[^a-z0-9-]+", "-", project_id.lower()).strip("-") or "project"


def render_public_repo_url(template: str, project_id: str) -> str:
    """URL публичного репозитория проекта по шаблону `FACTORY_RENDER_PUBLIC_REPO` (L44).

    `https://github.com/owner/{project}` -> `https://github.com/owner/real-11`.
    Шаблон без плейсхолдера считается родительским (`https://github.com/owner` ->
    `.../owner/real-11`). Пустой шаблон -> пустая строка: per-project репозиторий
    выключен и Render получает remote самого продукта.
    """
    tpl = (template or "").strip().rstrip("/")
    if not tpl:
        return ""
    slug = project_slug(project_id)
    if RENDER_PUBLIC_REPO_PLACEHOLDER in tpl:
        return tpl.replace(RENDER_PUBLIC_REPO_PLACEHOLDER, slug).rstrip("/")
    return f"{tpl}/{slug}"


def repo_push_url(url: str, token: str = "") -> str:
    """URL для `git push` с токеном; Render получает тот же адрес без кредов (L44).

    Токен берётся из `FACTORY_RENDER_PUBLIC_REPO_TOKEN` либо уже вшит в шаблон
    (`https://x-access-token:<токен>@github.com/owner/{project}`) — тогда адрес
    остаётся как есть. SSH-адрес не трогаем: токен в него не вставить.
    """
    if not url or not token or _REPO_CREDENTIALS_RE.search(url):
        return url
    scheme, sep, rest = url.partition("://")
    if not sep:
        return url
    return f"{scheme}://x-access-token:{token}@{rest}"

# --- бэкенд без карты: serverless на Vercel (L43) ---------------------------
# Render требует карту (402) и не читает приватный репозиторий (400), а Vercel
# Hobby карту не просит: FastAPI/Flask живёт как одна serverless-функция
# `api/index.py`, и весь трафик сводится на неё rewrite'ом из `vercel.json`.
VERCEL_API = "https://api.vercel.com"
VERCEL_ADAPTER = "api/index.py"
VERCEL_JSON_MANIFEST = "vercel.json"
# Пресет `fastapi` Vercel ставит сам и тогда поднимает `app/main.py` напрямую —
# мимо адаптера, с CWD=/var/task (только чтение) -> 500. Плюс защита деплоя
# отвечает 302 «Protected by Vercel Authentication» даже по прод-алиасу.
# Поэтому настройки проекта снимаются (framework=None) до деплоя.
VERCEL_PROJECT_SETTINGS = {"framework": None, "ssoProtection": None}
# Файловая система функции только для чтения, кроме /tmp: продукт с
# `sqlite:///./salon.db` открывает базу относительно CWD.
SERVERLESS_WRITABLE_CWD = "/tmp"
SQLITE_RELATIVE_RE = re.compile(r"sqlite(?:\+\w+)?:///[^/\s]", re.I)
SERVERLESS_ADAPTER_TEMPLATE = '''"""Vercel serverless адаптер (сгенерировано фабрикой, L43).

Весь трафик продукта сводится сюда rewrite'ом из `vercel.json`. Карта не нужна.
"""

import pathlib
import sys

ROOT = pathlib.Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
{cwd}
from {module} import {var} as app  # noqa: E402,F401
'''
SERVERLESS_CWD_BLOCK = (
    "import os  # noqa: E402\n"
    f'os.chdir("{SERVERLESS_WRITABLE_CWD}")  '
    "# /var/task только для чтения, а база открывается от CWD\n"
)


def render_refusal(text: str) -> str:
    """Класс отказа Render по тексту ответа (L42).

    Возвращает машинную причину (`render_billing_required`, `repo_unfetchable`)
    или пустую строку. Пустая строка значит «ошибка из перебираемых»: имя занято
    (400/409/422) — можно пробовать следующее имя сервиса.
    """
    for reason, pattern in RENDER_REFUSAL_RE.items():
        if pattern.search(text or ""):
            return reason
    return ""


# Сборка serverless-функции идёт десятки секунд: опрашиваем деплой две минуты.
VERCEL_POLL_SECONDS = 5.0
VERCEL_POLL_ATTEMPTS = 24
# SQLite относительным путём: `sqlite3.connect("app.db")` мимо SQLAlchemy.
SQLITE_CONNECT_RE = re.compile(r"sqlite3\.connect\(\s*['\"](?!/|[A-Za-z]:)", re.I)
# Где ищем относительную SQLite: код и конфиги продукта.
SQLITE_SCAN_SUFFIXES = (".py", ".env", ".toml", ".yaml", ".yml", ".ini", ".cfg", ".json")


def serverless_needs_writable_cwd(project_dir: Path | None) -> bool:
    """Нужен ли адаптеру `os.chdir(/tmp)` ДО импорта приложения (L43).

    В serverless каталог кода смонтирован только для чтения (`/var/task`), а
    продукт с SQLite открывает базу относительно CWD — `sqlite:///./salon.db`
    даёт `unable to open database file` и функция отвечает 500. CWD уводим в
    `/tmp`, но только такому продукту: продукт, который читает свои файлы
    относительно CWD, от смены каталога бы сломался.
    """
    if project_dir is None:
        return True  # не знаем проект — безопаснее с /tmp
    skip = {part.lower() for part in BACKEND_SKIP_PARTS}
    for path in sorted(project_dir.rglob("*")):
        if path.suffix.lower() not in SQLITE_SCAN_SUFFIXES or not path.is_file():
            continue
        rel = path.relative_to(project_dir)
        if any(part.lower() in skip for part in rel.parts[:-1]):
            continue
        try:
            text = path.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError):
            continue
        if SQLITE_RELATIVE_RE.search(text) or SQLITE_CONNECT_RE.search(text):
            return True
    return False


def serverless_adapter(backend: BackendSpec, project_dir: Path | None = None) -> str:
    """Текст `api/index.py`: приложение продукта как функция Vercel (L43).

    Весь трафик продукта сводится сюда rewrite'ом из `vercel.json`. Переменная
    называется `app`: её Vercel и ищет как ASGI/WSGI-приложение. CWD уводится в
    `/tmp` до импорта, если продукт держит SQLite относительным путём (см.
    `serverless_needs_writable_cwd`).
    """
    module, _, var = backend.entry.partition(":")
    cwd = SERVERLESS_CWD_BLOCK if serverless_needs_writable_cwd(project_dir) else ""
    return SERVERLESS_ADAPTER_TEMPLATE.format(module=module, var=var, cwd=cwd)


@dataclass
class BackendSpec:
    """Найденный бэкенд продукта: что и как поднимать (L32)."""

    framework: str
    entry: str
    start_command: str
    entry_path: str

    def as_dict(self) -> dict:
        return {
            "framework": self.framework,
            "entry": self.entry,
            "start_command": self.start_command,
            "entry_path": self.entry_path,
        }


@dataclass
class DeployResult:
    ok: bool
    platform: str
    dry_run: bool = False
    url: str = ""
    manifest_path: str = ""
    log: str = ""
    paid: bool = False
    # Бэкенд продукта (L32): пусто -> статика, иначе BackendSpec.as_dict().
    backend: dict = field(default_factory=dict)
    # Машинная причина, почему деплоя нет (`backend_not_hosted`, `no_git_remote`, …).
    reason: str = ""
    created_at: str = field(default_factory=lambda: datetime.now(UTC).isoformat())

    def as_dict(self) -> dict:
        return {
            "ok": self.ok,
            "platform": self.platform,
            "dry_run": self.dry_run,
            "url": self.url,
            "manifest_path": self.manifest_path,
            "log": self.log,
            "paid": self.paid,
            "backend": self.backend,
            "reason": self.reason,
            "created_at": self.created_at,
        }


@dataclass
class RenderAttempt:
    """Итог поиска/создания web service у Render (L42).

    `service_id` пустой -> смотрим `reason`: `render_billing_required`,
    `repo_unfetchable` (перебор имён не поможет) или `service_failed`.
    """

    service_id: str = ""
    reason: str = ""
    detail: str = ""


class Deployer:
    """Управление деплоем проекта на бесплатный хостинг."""

    def __init__(
        self,
        workdir_root: str | Path,
        netlify_token: str = "",
        vercel_token: str = "",
        deploy_dir: str | Path | None = None,
        platform: str = "auto",
        render_api_key: str = "",
        render_owner_id: str = "",
        render_region: str = "oregon",
        render_public_repo: str = "",
        render_public_repo_token: str = "",
    ):
        self.workdir_root = Path(workdir_root)
        self.netlify_token = netlify_token
        self.vercel_token = vercel_token
        # Render (L32): бэкенд продукта. Пустой ключ -> честный dry-run с манифестом.
        self.render_api_key = render_api_key
        self.render_owner_id = render_owner_id
        self.render_region = render_region
        # Per-project публичный репозиторий (L44): Render не принимает
        # `gitCredentialId` через API, поэтому код проекта кладём туда сами.
        self.render_public_repo = render_public_repo
        self.render_public_repo_token = render_public_repo_token
        # auto -> по содержимому; vercel/netlify -> принудительно.
        # Ручной выбор нужен, когда есть только токен Vercel, а проект
        # статический (index.html иначе уводит в Netlify и dry-run).
        self.platform = platform
        self.deploy_dir = Path(deploy_dir) if deploy_dir else Path("data/deploy")
        self.deploy_dir.mkdir(parents=True, exist_ok=True)

    # ------------------------------------------------------------------

    def detect_platform(self, project_dir: Path) -> str:
        """Определить хостинг по содержимому проекта (детерминированно)."""
        if self.platform in ("vercel", "netlify"):
            return self.platform
        if (project_dir / "package.json").exists() or (project_dir / "vite.config.*").exists():
            return "vercel"
        if (project_dir / "index.html").exists():
            return "netlify"
        # Фолбэк: нет файлов вообще
        return "netlify"

    def deploy(self, project_id: str, paid: bool = False) -> DeployResult:
        """Развернуть проект project_id (папка workdir_root/<project_id>).

        Порядок:
          1. проверяем наличие папки проекта;
          2. детектируем платформу;
          3. генерируем манифест;
          4. если есть токен — реальный деплой; иначе dry-run.

        paid=True выставляется ТОЛЬКО после APPROVED гейта HOSTING_UPGRADE
        (require_spend("deploy_paid_hosting")); флаг попадает в отчёт деплоя.
        """
        project_dir = self.workdir_root / project_id
        if not project_dir.exists():
            return DeployResult(
                ok=False,
                platform="?",
                log=f"папка проекта не найдена: {project_dir}",
            )

        platform = self.detect_platform(project_dir)

        # L32: продукт с бэкендом статикой не поднимается — `/api/...` вернул бы
        # 404 на Netlify/Vercel. Готовим Render-манифест и, если есть ключ,
        # поднимаем web service. Без ключа — честный отказ, а не «сайт-обманка».
        # L43: если Render отказал (нужна карта / приватный репо), а токен Vercel
        # есть — бэкенд уезжает в serverless: бесплатно и без карты.
        backend = self.detect_backend(project_dir)
        if backend is not None:
            backend_manifest = self._write_backend_manifest(project_dir, project_id, backend)
            if self.render_api_key:
                render_result = self._deploy_render(
                    project_dir, project_id, backend, backend_manifest, paid=paid
                )
                # Render — первый выбор: постоянный web service. Любой его отказ
                # (нет карты 402, приватный репо 400, сеть, нет владельца) значит
                # одно: продукт всё равно должен быть онлайн — уводим бэкенд в
                # serverless Vercel, он карты не просит (L43).
                if render_result.ok or not self.vercel_token:
                    return render_result
                return self._deploy_serverless_fallback(
                    project_dir, project_id, backend, render_result, paid=paid
                )
            if self.vercel_token:
                return self._deploy_vercel_backend(
                    project_dir, project_id, backend, paid=paid
                )
            return DeployResult(
                ok=False,
                platform="render",
                dry_run=True,
                url="",
                manifest_path=str(backend_manifest),
                backend=backend.as_dict(),
                reason="backend_not_hosted",
                log=(
                    f"продукту нужен бэкенд ({backend.start_command}); "
                    "статика его не заменит — Render-манифест записан. "
                    "Задайте FACTORY_RENDER_API_KEY и публичный git remote "
                    "(или FACTORY_VERCEL_TOKEN — serverless без карты), "
                    "чтобы поднять бэкенд"
                ),
                paid=paid,
            )

        # Статический манифест пишем только там, где он реально нужен: у
        # бэкенд-продукта netlify.toml/vercel.json были бы мусором в репозитории.
        manifest = self._write_manifest(project_dir, platform)

        if platform == "netlify" and self.netlify_token:
            return self._deploy_netlify(project_dir, project_id, manifest, paid=paid)
        if platform == "vercel" and self.vercel_token:
            return self._deploy_vercel(project_dir, project_id, manifest, paid=paid)

        # URL в dry-run НЕ выдумываем: `https://<project_id>.vercel.app` может
        # принадлежать чужому проекту (в real-7 он отдавал 503 DEPLOYMENT_PAUSED
        # от чужого деплоя). Настоящий адрес даёт только API после деплоя.
        return DeployResult(
            ok=True,
            platform=platform,
            dry_run=True,
            url="",
            manifest_path=str(manifest),
            log="dry-run: манифест деплоя записан (нет токена хостинга); "
                "URL не выдумываем — он появится после реального деплоя"
                + (" [paid tier approved]" if paid else ""),
            paid=paid,
        )

    # ------------------------------------------------------------------

    def _netlify_publish_dir(self, project_dir: Path) -> Path:
        """Каталог, который реально отдаётся как сайт.

        У продуктов фабрики точка входа часто не в корне (`static/index.html`,
        `public/index.html`): деплой корня дал бы сайт-404. Порядок фиксирован.
        """
        for name in ("", "static", "public", "dist", "build"):
            candidate = project_dir / name if name else project_dir
            if (candidate / "index.html").is_file():
                return candidate
        return project_dir

    def _write_manifest(self, project_dir: Path, platform: str) -> Path:
        if platform == "vercel":
            manifest = project_dir / "vercel.json"
            # Статический лендинг: НЕ задаём buildCommand/outputDirectory.
            # Иначе Vercel читает vercel.json и запускает `npm run build`,
            # которого нет (ENOENT / exit 254) — деплой падает.
            manifest.write_text(
                json.dumps({"version": 2, "cleanUrls": True}, indent=2),
                encoding="utf-8",
            )
        else:
            manifest = project_dir / "netlify.toml"
            publish_dir = self._netlify_publish_dir(project_dir)
            publish = (
                "." if publish_dir == project_dir
                else publish_dir.relative_to(project_dir).as_posix()
            )
            manifest.write_text(
                f"[build]\n  publish = \"{publish}\"\n  command = \"\"\n",
                encoding="utf-8",
            )
        return manifest

    # --- бэкенд продукта (L32) ----------------------------------------------

    def detect_backend(self, project_dir: Path) -> BackendSpec | None:
        """Найти веб-бэкенд продукта (FastAPI/Flask). None -> чистая статика.

        Смотрим только файлы вне тестов и зависимостей: тесты создают
        `FastAPI()` для `TestClient`, и такой «бэкенд» хостить не нужно.
        """
        skip = {part.lower() for part in BACKEND_SKIP_PARTS}
        for path in sorted(project_dir.rglob("*.py")):
            rel = path.relative_to(project_dir)
            if any(part.lower() in skip for part in rel.parts[:-1]):
                continue
            if path.name.startswith("test_") or path.name == "conftest.py":
                continue
            try:
                text = path.read_text(encoding="utf-8")
            except (OSError, UnicodeDecodeError):
                continue
            match = BACKEND_APP_RE.search(text)
            if not match:
                continue
            var, framework = match.group(1), match.group(2).lower()
            module = self._module_name(rel)
            template = BACKEND_START.get(framework, BACKEND_START["fastapi"])
            return BackendSpec(
                framework=framework,
                entry=f"{module}:{var}",
                start_command=template.format(module=module, var=var),
                entry_path=rel.as_posix(),
            )
        return None

    @staticmethod
    def _module_name(rel: Path) -> str:
        """`app/main.py` -> `app.main`; `app/__init__.py` -> `app`."""
        parts = list(rel.parts)
        if parts[-1] == "__init__.py":
            parts = parts[:-1]
        else:
            parts[-1] = parts[-1].removesuffix(".py")
        return ".".join(parts) or "main"

    def _write_backend_manifest(
        self, project_dir: Path, project_id: str, backend: BackendSpec,
    ) -> Path:
        """render.yaml + Procfile: бэкенд поднимается одной кнопкой (L32)."""
        slug = self._name_candidates(project_id)[0]
        manifest = project_dir / RENDER_YAML
        manifest.write_text(
            "# Сгенерировано фабрикой (L32): бэкенд продукта на Render (free web service).\n"
            "services:\n"
            "  - type: web\n"
            f"    name: {slug}\n"
            "    runtime: python\n"
            f"    plan: {RENDER_PLAN}\n"
            f"    region: {self.render_region}\n"
            "    buildCommand: pip install -r requirements.txt\n"
            f"    startCommand: {backend.start_command}\n"
            "    envVars:\n"
            "      - key: PYTHON_VERSION\n"
            f"        value: {PYTHON_VERSION}\n",
            encoding="utf-8",
        )
        (project_dir / "Procfile").write_text(
            f"web: {backend.start_command}\n", encoding="utf-8"
        )
        return manifest

    def _deploy_render(
        self,
        project_dir: Path,
        project_id: str,
        backend: BackendSpec,
        manifest: Path,
        paid: bool = False,
    ) -> DeployResult:
        """Render REST API: находим/создаём web service и запускаем деплой (L32).

        Render собирает сервис из git-репозитория, поэтому без публичного
        remote деплой невозможен — об этом честно пишем в лог, а не выдумываем URL.
        С `FACTORY_RENDER_PUBLIC_REPO` проект сначала уезжает в отдельный
        публичный репозиторий (L44): приватный Render без GitHub App не читает.
        """
        branch = self._git_branch(project_dir)
        repo, repo_error = self._render_repo(project_dir, project_id, branch)
        if repo_error:
            return DeployResult(
                ok=False, platform="render", paid=paid, manifest_path=str(manifest),
                backend=backend.as_dict(), reason="public_repo_push_failed",
                log=f"публичный репозиторий для Render: {repo_error}",
            )
        if not repo:
            return DeployResult(
                ok=False, platform="render", paid=paid, manifest_path=str(manifest),
                backend=backend.as_dict(), reason="no_git_remote",
                log=("Render собирает сервис из Git: у проекта нет remote "
                     "(git remote add origin …) — бэкенд поднять нечем"),
            )
        headers = {"Authorization": f"Bearer {self.render_api_key}",
                   "Accept": "application/json"}
        try:
            with httpx.Client(timeout=60.0) as client:
                owner_id = self.render_owner_id or self._render_owner(client, headers)
                if not owner_id:
                    return DeployResult(
                        ok=False, platform="render", paid=paid,
                        manifest_path=str(manifest), backend=backend.as_dict(),
                        reason="no_owner",
                        log=("Render: владелец не определён "
                             "(нужен FACTORY_RENDER_OWNER_ID или рабочий токен)"),
                    )
                attempt = self._render_find_or_create(
                    client, headers, owner_id, project_id, repo, branch, backend,
                )
                service_id = attempt.service_id
                if not service_id:
                    reason = attempt.reason or "service_failed"
                    hint = RENDER_REFUSAL_HINTS.get(reason, "")
                    detail = f"ответ Render: {attempt.detail}" if attempt.detail else ""
                    return DeployResult(
                        ok=False, platform="render", paid=paid,
                        manifest_path=str(manifest), backend=backend.as_dict(),
                        reason=reason,
                        log="; ".join(x for x in (hint, detail) if x)
                        or "Render: не удалось найти/создать сервис (api.render.com или токен)",
                    )
                # Сервис уже есть -> перезапускаем деплой свежего коммита.
                client.post(
                    f"{RENDER_API}/services/{service_id}/deploys",
                    headers=headers,
                    json={"clearCache": "do_not_clear"},
                )
                url = self._render_url(client, headers, service_id)
            return DeployResult(
                ok=True, platform="render", url=url, manifest_path=str(manifest),
                backend=backend.as_dict(), paid=paid,
                log=f"render service {service_id}, branch {branch}",
            )
        except httpx.HTTPError as exc:
            return DeployResult(
                ok=False, platform="render", paid=paid, manifest_path=str(manifest),
                backend=backend.as_dict(), reason="deploy_error",
                log=f"deploy error: {exc}",
            )

    def _render_repo(self, project_dir: Path, project_id: str, branch: str) -> tuple[str, str]:
        """Откуда Render возьмёт код: remote продукта или per-project публичный репо (L44).

        Без `FACTORY_RENDER_PUBLIC_REPO` — remote самого продукта (прежнее
        поведение). С шаблоном — ветка проекта сначала пушится в отдельный
        публичный репозиторий, а Render получает его адрес без кредов: приватный
        репозиторий Render через API не читает (`gitCredentialId` не поддержан).

        Возвращает `(repo, error)`: непустой `error` -> push не прошёл; оба
        пустых -> у продукта нет remote.
        """
        if not self.render_public_repo:
            return self._public_repo_url(self._git_remote(project_dir)), ""
        raw = render_public_repo_url(self.render_public_repo, project_id)
        public = self._public_repo_url(raw)
        error = self._push_public_repo(
            project_dir, repo_push_url(raw, self.render_public_repo_token), branch,
        )
        if error:
            return "", f"git push в {public} не прошёл: {error}"
        return public, ""

    @staticmethod
    def _push_public_repo(project_dir: Path, push_url: str, branch: str) -> str:
        """Запушить ветку проекта в публичный репозиторий Render (L44).

        Пусто -> push прошёл. `--force` нужен потому, что этот репозиторий —
        только зеркало для деплоя: переписанная история продукта не должна
        упираться в non-fast-forward. Текст ошибки санитайзится: токен из
        `push_url` в лог и в отчёт не попадает.
        """
        try:
            r = subprocess.run(
                ["git", "push", "--force", push_url, f"{branch}:refs/heads/{branch}"],
                capture_output=True, text=True, cwd=str(project_dir),
                timeout=RENDER_PUBLIC_REPO_PUSH_TIMEOUT,
            )
        except subprocess.TimeoutExpired:
            return f"push не уложился в {RENDER_PUBLIC_REPO_PUSH_TIMEOUT} с"
        except FileNotFoundError:
            return "git не найден"
        if r.returncode == 0:
            return ""
        return mask_credentials((r.stderr or r.stdout or "").strip())[:RENDER_ERROR_CHARS]

    # --- бэкенд без карты: serverless на Vercel (L43) ------------------------

    def _vercel_headers(self) -> dict:
        """Заголовок авторизации Vercel REST (токен в лог не попадает)."""
        return {"Authorization": f"Bearer {self.vercel_token}"}

    def _write_serverless_manifest(self, project_dir: Path, backend: BackendSpec) -> Path:
        """`api/index.py` + `vercel.json`: весь трафик -> одна функция (L43)."""
        adapter = project_dir / VERCEL_ADAPTER
        adapter.parent.mkdir(parents=True, exist_ok=True)
        adapter.write_text(serverless_adapter(backend, project_dir), encoding="utf-8")
        manifest = project_dir / VERCEL_JSON_MANIFEST
        manifest.write_text(
            json.dumps(
                {
                    "version": 2,
                    # Не только /api: иначе `/health` и корень отдают 404.
                    "rewrites": [{
                        "source": "/(.*)",
                        "destination": "/" + VERCEL_ADAPTER.removesuffix(".py"),
                    }],
                },
                indent=2,
            ),
            encoding="utf-8",
        )
        return manifest

    def _deploy_serverless_fallback(
        self,
        project_dir: Path,
        project_id: str,
        backend: BackendSpec,
        render_result: DeployResult,
        paid: bool = False,
    ) -> DeployResult:
        """Render отказал (нет карты / приватный репо) -> бэкенд уезжает в serverless (L43).

        Карта не нужна: Vercel Hobby отдаёт FastAPI/Flask функцией `api/index.py`.
        Если не вышло и там — в логе остаются оба пути, а причина берётся от
        Vercel (последний, кто пытался), чтобы владелец видел, куда идти дальше.
        """
        result = self._deploy_vercel_backend(project_dir, project_id, backend, paid=paid)
        if result.ok:
            result.log = f"Render отказал ({render_result.reason}) -> {result.log}"
            return result
        return DeployResult(
            ok=False,
            platform="vercel",
            paid=paid,
            manifest_path=result.manifest_path,
            backend=backend.as_dict(),
            reason=result.reason or render_result.reason,
            log=(
                f"Render отказал ({render_result.reason}): {render_result.log[:200]}; "
                f"serverless Vercel: {result.log or result.reason}"
            )[:1200],
        )

    def _deploy_vercel_backend(
        self,
        project_dir: Path,
        project_id: str,
        backend: BackendSpec,
        paid: bool = False,
    ) -> DeployResult:
        """Бэкенд продукта на Vercel как serverless-функция — без карты (L43).

        Порядок: снять авто-пресет `fastapi` и защиту деплоя у проекта, залить
        файлы вместе с адаптером `api/index.py`, дождаться READY и вернуть
        прод-алиас. Свежий проект Vercel заводит сам при первом деплое — уже С
        пресетом, поэтому такому проекту нужен второй деплой: после снятия
        настроек (иначе трафик идёт мимо адаптера и функция отдаёт 500).
        """
        manifest = self._write_serverless_manifest(project_dir, backend)
        files, skipped = self._collect_files(project_dir)
        if not files:
            return DeployResult(
                ok=False, platform="vercel", paid=paid, manifest_path=str(manifest),
                backend=backend.as_dict(), reason="no_files",
                log=f"нет файлов для деплоя (пропущено: {len(skipped)})",
            )
        try:
            with httpx.Client(timeout=90.0) as client:
                existed = self._vercel_ensure_project(client, project_id)
                deployment_id, state, data = self._vercel_deploy_once(
                    client, project_id, files
                )
                if not existed and state != "POST_ERROR":
                    # Проект создан этим же деплоем: до снятия настроек Vercel
                    # успел подставить пресет `fastapi` (он поднимает
                    # `app/main.py` мимо адаптера). Снимаем настройки и публикуем
                    # ещё раз — теперь трафик идёт через `api/index.py`.
                    self._vercel_ensure_project(client, project_id)
                    deployment_id, state, data = self._vercel_deploy_once(
                        client, project_id, files
                    )
        except httpx.HTTPError as exc:
            return DeployResult(
                ok=False, platform="vercel", paid=paid, manifest_path=str(manifest),
                backend=backend.as_dict(), reason="deploy_error",
                log=f"deploy error: {exc}",
            )
        if state != "READY":
            detail = str(data.get("detail") or data.get("errorMessage") or "")
            return DeployResult(
                ok=False, platform="vercel", paid=paid, manifest_path=str(manifest),
                backend=backend.as_dict(), reason="vercel_build_failed",
                log=(
                    f"serverless: деплой {deployment_id or '?'} не готов "
                    f"({state}) {detail}"
                )[:800],
            )
        return DeployResult(
            ok=True, platform="vercel", url=self._vercel_url(data),
            manifest_path=str(manifest), backend=backend.as_dict(), paid=paid,
            log=(
                f"serverless {deployment_id or '?'}: {backend.entry} через "
                f"{VERCEL_ADAPTER}, files={len(files)}, skipped={len(skipped)}"
            ),
        )

    def _vercel_ensure_project(self, client: httpx.Client, project_id: str) -> bool:
        """Снять авто-пресет и защиту деплоя. False -> проекта ещё нет (L43).

        Свежий проект Vercel заводит с пресетом `fastapi`: тогда он поднимает
        `app/main.py` сам, с CWD=/var/task (только чтение) -> 500 «unable to open
        database file», а наш адаптер не используется. Плюс «Vercel
        Authentication» отвечает 302 на SSO даже по прод-алиасу. Оба снимаются
        PATCH'ем; PATCH 404 значит «проекта ещё нет» — его создаст деплой.
        """
        try:
            r = client.patch(
                f"{VERCEL_API}/v9/projects/{project_id}",
                headers=self._vercel_headers(),
                json=VERCEL_PROJECT_SETTINGS,
            )
        except httpx.HTTPError as exc:
            logger.warning("Vercel: настройки проекта %s: %s", project_id, exc)
            return True  # это сеть, а не «проекта нет»: деплой всё равно пробуем
        if r.status_code == 404:
            return False
        if r.status_code >= 300:
            logger.warning(
                "Vercel: PATCH проекта %s -> HTTP %s %s",
                project_id, r.status_code, r.text[:200],
            )
        return True

    def _vercel_deploy_once(
        self, client: httpx.Client, project_id: str, files: list[dict],
    ) -> tuple[str, str, dict]:
        """Опубликовать файлы и дождаться сборки: (id деплоя, состояние, данные)."""
        try:
            resp = client.post(
                f"{VERCEL_API}/v13/deployments?skipAutoDetectionConfirmation=1",
                headers=self._vercel_headers(),
                json={
                    "name": project_id,
                    "project": project_id,
                    "files": files,
                    "target": "production",
                    # framework=null -> не авто-пресет, а наш адаптер (см. L43).
                    "projectSettings": {"framework": None},
                },
            )
        except httpx.HTTPError as exc:
            return "", "POST_ERROR", {"detail": f"deploy error: {exc}"}
        if resp.status_code >= 400:
            return "", "POST_ERROR", {
                "detail": f"HTTP {resp.status_code}: {resp.text[:300]}",
            }
        try:
            created = resp.json() or {}
        except ValueError:
            created = {}
        deployment_id = str(created.get("id") or "")
        state, data = self._vercel_wait(client, deployment_id)
        return deployment_id, state, (data or created)

    def _vercel_wait(self, client: httpx.Client, deployment_id: str) -> tuple[str, dict]:
        """Дождаться сборки: READY | ERROR | CANCELED | TIMEOUT."""
        if not deployment_id:
            return "POST_ERROR", {}
        state, data = "TIMEOUT", {}
        for attempt in range(VERCEL_POLL_ATTEMPTS):
            try:
                r = client.get(
                    f"{VERCEL_API}/v13/deployments/{deployment_id}",
                    headers=self._vercel_headers(),
                )
                if r.status_code < 300:
                    data = r.json() or {}
                    state = str(data.get("readyState") or data.get("status") or state)
            except (httpx.HTTPError, ValueError) as exc:
                logger.warning("Vercel: опрос деплоя %s: %s", deployment_id, exc)
            if state in ("READY", "ERROR", "CANCELED"):
                return state, data
            if attempt + 1 < VERCEL_POLL_ATTEMPTS:
                time.sleep(VERCEL_POLL_SECONDS)
        return state, data

    @staticmethod
    def _vercel_url(data: dict) -> str:
        """Прод-алиас деплоя (иначе deployment-URL) — с `https://` (L43)."""
        aliases = [a for a in (data.get("alias") or []) if isinstance(a, str) and a]
        url = aliases[0] if aliases else str(data.get("url") or "")
        return url if url.startswith("http") or not url else "https://" + url

    @staticmethod
    def _render_owner(client: httpx.Client, headers: dict) -> str:
        """id владельца Render (`own-…`): нужен для создания сервиса."""
        try:
            r = client.get(f"{RENDER_API}/owners", params={"limit": 1}, headers=headers)
            if r.status_code >= 300:
                return ""
            items = r.json() or []
        except (httpx.HTTPError, ValueError):
            return ""
        for item in items:
            if not isinstance(item, dict):
                continue
            owner = item.get("owner") if isinstance(item.get("owner"), dict) else item
            oid = str(owner.get("id") or "")
            if oid:
                return oid
        return ""

    def _render_find_or_create(  # noqa: PLR0913 — параметры из контракта Render API
        self, client: httpx.Client, headers: dict, owner_id: str, project_id: str,
        repo: str, branch: str, backend: BackendSpec,
    ) -> RenderAttempt:
        """Найти сервис по имени или создать его (L42: с причиной отказа)."""
        for name in self._name_candidates(project_id):
            try:
                found = client.get(
                    f"{RENDER_API}/services",
                    params={"name": name, "ownerId": owner_id, "limit": 20},
                    headers=headers,
                )
            except httpx.HTTPError as exc:
                logger.warning("Render: поиск сервиса %s: %s", name, exc)
                return RenderAttempt(reason="service_failed", detail=f"поиск: {exc}")
            if found.status_code < 300:
                try:
                    items = found.json() or []
                except ValueError:
                    items = []
                for item in items:
                    if not isinstance(item, dict):
                        continue
                    svc = item.get("service") if isinstance(item.get("service"), dict) else item
                    if svc.get("name") == name:
                        return RenderAttempt(service_id=str(svc.get("id") or ""))
            body = {
                "type": "web_service",
                "name": name,
                "ownerId": owner_id,
                "repo": repo,
                "branch": branch,
                "autoDeploy": "yes",
                "serviceDetails": {
                    "env": "python",
                    "plan": RENDER_PLAN,
                    "region": self.render_region,
                    "envSpecificDetails": {
                        "buildCommand": "pip install -r requirements.txt",
                        "startCommand": backend.start_command,
                    },
                },
            }
            try:
                created = client.post(f"{RENDER_API}/services", headers=headers, json=body)
            except httpx.HTTPError as exc:
                logger.warning("Render: создать сервис %s: %s", name, exc)
                return RenderAttempt(reason="service_failed", detail=f"создание: {exc}")
            if created.status_code < 300:
                try:
                    data = created.json() or {}
                except ValueError:
                    data = {}
                svc = data.get("service") if isinstance(data.get("service"), dict) else data
                sid = str(svc.get("id") or "")
                if sid:
                    logger.info("Render: создан сервис %s (%s)", name, sid)
                return RenderAttempt(service_id=sid)
            detail = created.text[:RENDER_ERROR_CHARS]
            refusal = render_refusal(created.text)
            logger.warning(
                "Render: создать сервис %s -> HTTP %s %s",
                name, created.status_code, detail,
            )
            if refusal:
                # Карта/приватный репо: другое имя сервиса ничего не изменит (L42).
                return RenderAttempt(reason=refusal, detail=detail)
            if created.status_code not in (400, 409, 422):
                return RenderAttempt(reason="service_failed", detail=detail)
        return RenderAttempt(reason="service_failed")

    @staticmethod
    def _render_url(client: httpx.Client, headers: dict, service_id: str) -> str:
        """Публичный URL сервиса (`https://<name>.onrender.com`)."""
        try:
            r = client.get(f"{RENDER_API}/services/{service_id}", headers=headers)
            if r.status_code >= 300:
                return ""
            data = r.json() or {}
        except (httpx.HTTPError, ValueError):
            return ""
        details = data.get("serviceDetails") if isinstance(data, dict) else None
        url = str((details or {}).get("url") or "")
        if url and not url.startswith("http"):
            url = "https://" + url
        return url

    @staticmethod
    def _git_remote(project_dir: Path) -> str:
        """URL origin проекта: Render собирает сервис только из git-репозитория."""
        try:
            r = subprocess.run(
                ["git", "remote", "get-url", "origin"],
                capture_output=True, text=True, timeout=15, cwd=str(project_dir),
            )
        except (subprocess.TimeoutExpired, FileNotFoundError):
            return ""
        return r.stdout.strip() if r.returncode == 0 else ""

    @staticmethod
    def _public_repo_url(repo: str) -> str:
        """URL репозитория без логина/токена: Render собирает по публичному адресу (L41).

        Remote продукта часто содержит токен (`https://x-access-token:ghp_...@github.com`),
        а поле `repo` уходит в тело `POST /v1/services` — секрет не должен покидать машину.
        Прочие формы (ssh `git@github.com:o/r.git`, чистый https) остаются как есть.
        """
        return _REPO_CREDENTIALS_RE.sub(r"\1", repo) if repo else repo

    @staticmethod
    def _git_branch(project_dir: Path) -> str:
        """Текущая ветка продукта (Render деплоит именно её)."""
        try:
            r = subprocess.run(
                ["git", "rev-parse", "--abbrev-ref", "HEAD"],
                capture_output=True, text=True, timeout=15, cwd=str(project_dir),
            )
        except (subprocess.TimeoutExpired, FileNotFoundError):
            return "main"
        branch = r.stdout.strip()
        return branch if r.returncode == 0 and branch and branch != "HEAD" else "main"

    # ------------------------------------------------------------------

    @staticmethod
    def _name_candidates(project_id: str) -> list[str]:
        """Имена-кандидаты сервиса: имя проекта, затем имя с детерминированным хешем.

        Поддомен `*.netlify.app` (и имя сервиса Render) уникален по всей
        платформе: `real-10` занят чужим аккаунтом (POST /sites -> 422
        «subdomain must be unique»), хотя в своём списке его нет. Хеш от
        project_id стабилен, поэтому один проект всегда находит свой сервис,
        а не плодит новый.
        """
        base = project_slug(project_id)
        digest = hashlib.sha1(project_id.encode("utf-8")).hexdigest()
        return list(dict.fromkeys([base, f"{base}-{digest[:6]}", f"{base}-{digest[:10]}"]))

    @classmethod
    def _netlify_name_candidates(cls, project_id: str) -> list[str]:
        """Совместимость: имена сайтов Netlify считаются так же, как сервисы Render."""
        return cls._name_candidates(project_id)

    def _ensure_netlify_site(self, project_id: str) -> str:
        """Найти сайт Netlify по имени проекта или создать его. Возвращает site_id.

        Имя сайта выводится из project_id, поэтому один проект = один сайт на
        все перезапуски (иначе каждый resume плодил бы новый сайт с суффиксом).
        Пустая строка — API недоступен/отказал (деплой тогда честно падает).
        """
        headers = {"Authorization": f"Bearer {self.netlify_token}"}
        names = self._netlify_name_candidates(project_id)
        try:
            with httpx.Client(timeout=30.0) as client:
                # Сначала поиск по всем кандидатам: повторный деплой не должен
                # упираться в 422 на занятом имени проекта.
                for name in names:
                    found = client.get(
                        f"{NETLIFY_API}/sites", params={"name": name}, headers=headers
                    )
                    if found.status_code == 200:
                        for site in found.json() or []:
                            if site.get("name") == name:
                                return str(site.get("id") or site.get("site_id") or "")
                    else:
                        logger.warning(
                            "Netlify: поиск сайта %s -> HTTP %s %s",
                            name, found.status_code, found.text[:200],
                        )
                for name in names:
                    created = client.post(
                        f"{NETLIFY_API}/sites", headers=headers, json={"name": name}
                    )
                    if created.status_code < 300:
                        data = created.json()
                        site_id = str(data.get("id") or data.get("site_id") or "")
                        logger.info("Netlify: создан сайт %s (%s)", name, site_id)
                        return site_id
                    logger.warning(
                        "Netlify: создать сайт %s -> HTTP %s %s",
                        name, created.status_code, created.text[:200],
                    )
                    if created.status_code not in (400, 422):
                        break  # не «имя занято» — другие имена смысла не имеют
        except (httpx.HTTPError, ValueError) as exc:
            logger.warning("Netlify API недоступен: %s", exc)
        return ""

    def _deploy_netlify(self, project_dir: Path, project_id: str, manifest: Path,
                        paid: bool = False) -> DeployResult:
        """Деплой статики через CLI Netlify (v27).

        `netlify deploy --site-name X` всегда создаёт НОВЫЙ сайт (при занятом
        имени — с случайным суффиксом), поэтому сайт резолвим через API и
        передаём `--site <id>`. `--prod` публикует на постоянный домен
        `https://<имя>.netlify.app` (draft-URL живёт недолго).
        """
        if not shutil.which("netlify"):
            return DeployResult(
                ok=False, platform="netlify", paid=paid,
                log="CLI netlify не установлен (npm i -g netlify-cli)",
            )
        site_id = self._ensure_netlify_site(project_id)
        if not site_id:
            return DeployResult(
                ok=False, platform="netlify", paid=paid,
                log=(f"Netlify: не удалось найти/создать сайт {project_id} "
                     f"(api.netlify.com недоступен или токен без прав)"),
            )
        publish_dir = self._netlify_publish_dir(project_dir)
        # `--dir` CLI склеивает с рабочим каталогом (cwd), поэтому только
        # относительный путь: абсолютный превращался в <project>/<abs>.
        rel_dir = (
            "." if publish_dir == project_dir
            else publish_dir.relative_to(project_dir).as_posix()
        )
        try:
            r = subprocess.run(
                [
                    "netlify",
                    "deploy",
                    "--dir",
                    rel_dir,
                    "--site",
                    site_id,
                    "--prod",
                    "--no-build",
                    "--auth",
                    self.netlify_token,
                ],
                capture_output=True, text=True, timeout=180,
                cwd=str(project_dir),
            )
            if r.returncode != 0:
                detail = (r.stderr or r.stdout or "")[-2000:]
                return DeployResult(ok=False, platform="netlify", log=detail, paid=paid)
            url = self._extract_netlify_url(f"{r.stdout}\n{r.stderr}")
            return DeployResult(ok=True, platform="netlify", url=url, manifest_path=str(manifest),
                                log=r.stdout[-2000:], paid=paid)
        except (subprocess.TimeoutExpired, FileNotFoundError) as exc:
            return DeployResult(ok=False, platform="netlify", log=f"deploy error: {exc}", paid=paid)

    def _deploy_vercel(self, project_dir: Path, project_id: str, manifest: Path,
                       paid: bool = False) -> DeployResult:
        """Vercel REST API: создаём deployment и получаем URL.

        Файлы собираются с учётом .gitignore и лимитов Vercel (100 файлов,
        5 МБ на файл). Бинарные файлы пропускаются — Vercel REST принимает
        только текстовый `data`; для бинарников нужен Git Integration.
        """
        files, skipped = self._collect_files(project_dir)
        if not files:
            return DeployResult(
                ok=False, platform="vercel", paid=paid,
                log=f"нет файлов для деплоя (пропущено: {len(skipped)})",
            )
        # Один ретрай на сетевой сбой. Инцидент real-10 (resume10): Vercel
        # ответил «timed out», GitHub — «Empty reply from server»; деплой
        # падал и продукт оставался без URL, хотя сеть поднималась через
        # секунды. Повторяем только транспортные ошибки, не HTTP-статусы.
        resp = None
        last_exc: Exception | None = None
        for attempt in range(2):
            try:
                with httpx.Client(timeout=60.0) as client:
                    resp = client.post(
                        # Новый проект без projectSettings: Vercel требует
                        # подтвердить авто-детект фреймворка этим query-параметром.
                        "https://api.vercel.com/v13/deployments?skipAutoDetectionConfirmation=1",
                        headers={"Authorization": f"Bearer {self.vercel_token}"},
                        json={
                            "name": project_id,
                            "project": project_id,
                            "files": files,
                            "target": "production",
                            # framework=null -> «Other/static»: без него Vercel
                            # запускает `npm run build` и падает ENOENT.
                            "projectSettings": {"framework": None},
                        },
                    )
                break
            except httpx.HTTPError as exc:
                last_exc = exc
                if attempt == 0:
                    logger.warning("Vercel: сетевой сбой (%s) — повторяю деплой", exc)
        if resp is None:
            return DeployResult(
                ok=False, platform="vercel", paid=paid,
                log=f"deploy error: {last_exc}",
            )
        try:
            if resp.status_code >= 400:
                return DeployResult(ok=False, platform="vercel", log=resp.text[:500], paid=paid)
            data = resp.json()
            # Прод-алиас проекта (`alias`) полезнее случайного deployment-URL:
            # именно он стабильно указывает на этот проект.
            aliases = [a for a in (data.get("alias") or []) if isinstance(a, str) and a]
            url = (aliases[0] if aliases else data.get("url", "") or "")
            if url and not url.startswith("http"):
                url = "https://" + url
            return DeployResult(
                ok=True,
                platform="vercel",
                url=url,
                manifest_path=str(manifest),
                log=f"deployment {data.get('id', '?')}, files={len(files)}, skipped={len(skipped)}",
                paid=paid,
            )
        except httpx.HTTPError as exc:
            return DeployResult(ok=False, platform="vercel", log=f"deploy error: {exc}", paid=paid)

    # ------------------------------------------------------------------

    # Лимиты Vercel REST API для inline-файлов
    MAX_FILES = 100
    MAX_FILE_BYTES = 5 * 1024 * 1024
    # Каталоги, которые никогда не деплоим (даже если нет .gitignore)
    ALWAYS_SKIP = {".git", "node_modules", "dist", "build", ".venv", "venv",
                   "__pycache__", ".pytest_cache", ".mypy_cache", "coverage"}

    def _collect_files(self, project_dir: Path) -> tuple[list[dict], list[str]]:
        """Собрать текстовые файлы проекта для Vercel REST.

        Возвращает (files, skipped). skipped — причины пропуска (для лога).
        Учитывает .gitignore проекта (если есть) + ALWAYS_SKIP.
        """
        ignore = self._load_gitignore(project_dir)
        files: list[dict] = []
        skipped: list[str] = []

        for path in sorted(project_dir.rglob("*")):
            if not path.is_file():
                continue
            rel = path.relative_to(project_dir)
            rel_str = rel.as_posix()

            if any(part in self.ALWAYS_SKIP for part in rel.parts):
                continue
            if ignore and any(rel.match(pat) for pat in ignore):
                continue
            if len(files) >= self.MAX_FILES:
                skipped.append(f"{rel_str}: лимит {self.MAX_FILES} файлов")
                continue
            try:
                size = path.stat().st_size
            except OSError:
                skipped.append(f"{rel_str}: stat failed")
                continue
            if size > self.MAX_FILE_BYTES:
                skipped.append(f"{rel_str}: {size} > {self.MAX_FILE_BYTES} байт")
                continue
            try:
                data = path.read_text(encoding="utf-8")
            except (UnicodeDecodeError, OSError):
                skipped.append(f"{rel_str}: бинарный/нечитаемый")
                continue
            files.append({"file": rel_str, "data": data})

        return files, skipped

    @staticmethod
    def _load_gitignore(project_dir: Path) -> list[str]:
        """Простые паттерны из .gitignore (без negation и вложенных .gitignore)."""
        gi = project_dir / ".gitignore"
        if not gi.exists():
            return []
        patterns: list[str] = []
        try:
            for line in gi.read_text(encoding="utf-8").splitlines():
                line = line.strip()
                if not line or line.startswith("#") or line.startswith("!"):
                    continue
                patterns.append(line.rstrip("/"))
        except OSError:
            return []
        return patterns

    @staticmethod
    def _extract_url(text: str, marker: str) -> str:
        """URL из строки с меткой. netlify-cli печатает его в угловых скобках
        (`Draft URL: <https://x.netlify.app>`), поэтому чистим пунктуацию."""
        for line in text.splitlines():
            if marker in line and "http" in line:
                return line.split()[-1].strip().strip("<>()[]{}\"'.,;")
        return ""

    @classmethod
    def _extract_netlify_url(cls, text: str) -> str:
        """Постоянный URL деплоя Netlify: по меткам, иначе — по домену *.netlify.app."""
        for label in NETLIFY_URL_LABELS:
            url = cls._extract_url(text, label)
            if url.startswith("http"):
                return url
        match = NETLIFY_URL_RE.search(text)
        return match.group(0) if match else ""
