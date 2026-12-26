"""GitHub sync продукта (L90): один вызов — репозиторий и запушенный код.

Паритет с Lovable: «Connect to GitHub» — владелец даёт токен, а фабрика сама
заводит репозиторий под продукт и пушит в него ветку. Никаких ручных `git
init`, `remote add` и вставки токена в адрес: `sync()` идемпотентен — ищет
репозиторий по имени, создаёт при отсутствии и пушит ветку `main`.

Что уже было и почему этого мало: `FACTORY_GIT_REMOTE_URL` требует, чтобы
репозиторий **уже существовал**, а токен был вшит в URL руками. Здесь
репозиторий создаётся через GitHub API (`github_token` со scope `repo`), а
remote собирается сам.

Секреты: токен уходит только в заголовок `Authorization` и в URL `git push`
(его маскирует `git_service.mask_credentials`), в ответы и логи не попадает.
Без токена — честный пропуск без сети (`skipped`), а не «ok» в пустоту.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import httpx

from factory.services.deployer import project_slug
from factory.services.git_service import GitError, GitService

logger = logging.getLogger("factory.github")

GITHUB_API = "https://api.github.com"
#: Ветка продукта в его собственном репозитории: один проект = один репозиторий.
DEFAULT_BRANCH = "main"
#: Дольше двух минут push даже большой истории не идёт.
PUSH_TIMEOUT = 180
#: Что нужно от токена — человек читает это в отказе.
TOKEN_HINT = "нужен FACTORY_GITHUB_TOKEN со scope repo"


def token(settings: Any) -> str:
    """Токен GitHub из настроек фабрики (пусто -> sync выключен)."""
    return str(getattr(settings, "github_token", "") or "").strip()


def configured(settings: Any) -> bool:
    return bool(token(settings))


def owner_setting(settings: Any) -> str:
    """Владелец/организация из настроек (пусто -> владелец токена)."""
    return str(getattr(settings, "github_owner", "") or "").strip()


def private_default(settings: Any) -> bool:
    """Репозиторий продукта по умолчанию приватный: код не должен утекать."""
    return bool(getattr(settings, "github_private", True))


def repo_name(project_id: str) -> str:
    """Имя репозитория продукта: слаг `project_id` (`real-11` -> `real-11`)."""
    return project_slug(project_id)


def api_headers(settings: Any) -> dict[str, str]:
    """Заголовки GitHub API. Токен — только здесь, в ответы не попадает."""
    return {
        "Authorization": f"Bearer {token(settings)}",
        "Accept": "application/vnd.github+json",
        "X-GitHub-Api-Version": "2022-11-28",
    }


def repo_push_url(owner: str, name: str, secret: str = "") -> str:
    """HTTPS-адрес репозитория для `git push` (с токеном — если он есть)."""
    base = f"https://github.com/{owner}/{name}.git"
    if not secret:
        return base
    return f"https://x-access-token:{secret}@github.com/{owner}/{name}.git"


def repo_html_url(owner: str, name: str) -> str:
    """Адрес репозитория для человека (`https://github.com/owner/name`)."""
    return f"https://github.com/{owner}/{name}"


def whoami(settings: Any, *, timeout: float = 30.0) -> str:
    """Логин владельца токена (`GET /user`). Пусто — сеть или токен не помогли."""
    if not configured(settings):
        return ""
    try:
        with httpx.Client(timeout=timeout) as client:
            resp = client.get(f"{GITHUB_API}/user", headers=api_headers(settings))
    except httpx.HTTPError as exc:
        logger.warning("GitHub: GET /user не выполнен: %s", exc)
        return ""
    if resp.status_code != 200:
        logger.warning(
            "GitHub: GET /user -> HTTP %s %s", resp.status_code, resp.text[:200],
        )
        return ""
    try:
        data = resp.json()
    except ValueError:
        return ""
    return str((data or {}).get("login") or "")


def owner_for(settings: Any, *, timeout: float = 30.0) -> str:
    """Владелец репозитория: из настроек, иначе владелец токена."""
    return owner_setting(settings) or whoami(settings, timeout=timeout)


def ensure_repo(
    settings: Any,
    name: str,
    *,
    private: bool | None = None,
    timeout: float = 30.0,
) -> dict[str, Any]:
    """Найти или создать репозиторий продукта. Без токена — честный пропуск.

    Возврат: `{"ok", "skipped", "created", "full_name", "html_url", "detail"}`.
    Идемпотентно: повторный вызов находит существующий репозиторий и не падает
    на «name already exists» (GitHub отвечает 422).
    """
    if not configured(settings):
        return {
            "ok": False, "skipped": True, "created": False, "full_name": "",
            "html_url": "", "detail": TOKEN_HINT,
        }
    login = whoami(settings, timeout=timeout)
    owner = owner_setting(settings) or login
    if not owner:
        return {
            "ok": False, "skipped": False, "created": False, "full_name": "",
            "html_url": "",
            "detail": "владелец не определён: задайте FACTORY_GITHUB_OWNER или проверьте токен",
        }
    want_private = private_default(settings) if private is None else bool(private)
    full = f"{owner}/{name}"
    try:
        with httpx.Client(timeout=timeout) as client:
            found = client.get(f"{GITHUB_API}/repos/{full}", headers=api_headers(settings))
            if found.status_code == 200:
                data = found.json() or {}
                return {
                    "ok": True, "skipped": False, "created": False, "full_name": full,
                    "html_url": str(data.get("html_url") or repo_html_url(owner, name)),
                    "detail": f"репозиторий уже есть: {full}",
                }
            if found.status_code not in (404, 403):
                logger.warning(
                    "GitHub: GET /repos/%s -> HTTP %s %s",
                    full, found.status_code, found.text[:200],
                )
            # Создаём: свой аккаунт -> /user/repos, организация -> /orgs/<owner>/repos.
            url = (
                f"{GITHUB_API}/user/repos"
                if not login or owner.lower() == login.lower()
                else f"{GITHUB_API}/orgs/{owner}/repos"
            )
            created = client.post(
                url,
                headers=api_headers(settings),
                json={"name": name, "private": want_private},
            )
            if created.status_code < 300:
                data = created.json() or {}
                logger.info("GitHub: создан репозиторий %s", full)
                return {
                    "ok": True, "skipped": False, "created": True, "full_name": full,
                    "html_url": str(data.get("html_url") or repo_html_url(owner, name)),
                    "detail": f"репозиторий создан: {full}",
                }
            if created.status_code == 422:
                # «name already exists» — репозиторий появился между запросами.
                return {
                    "ok": True, "skipped": False, "created": False, "full_name": full,
                    "html_url": repo_html_url(owner, name),
                    "detail": f"репозиторий уже есть: {full}",
                }
            return {
                "ok": False, "skipped": False, "created": False, "full_name": full,
                "html_url": "",
                "detail": f"GitHub отказал: HTTP {created.status_code} "
                          f"{created.text[:200]}",
            }
    except (httpx.HTTPError, ValueError) as exc:
        logger.warning("GitHub API недоступен: %s", exc)
        return {
            "ok": False, "skipped": False, "created": False, "full_name": full,
            "html_url": "", "detail": f"GitHub API недоступен: {exc}",
        }


@dataclass(frozen=True)
class SyncResult:
    """Итог sync продукта в GitHub: что создано и что запушено."""

    ok: bool
    skipped: bool = False
    repo: str = ""
    html_url: str = ""
    branch: str = ""
    sha: str = ""
    created: bool = False
    detail: str = ""

    def as_dict(self) -> dict[str, Any]:
        return {
            "ok": self.ok,
            "skipped": self.skipped,
            "repo": self.repo,
            "html_url": self.html_url,
            "branch": self.branch,
            "sha": self.sha,
            "created": self.created,
            "detail": self.detail,
        }

    def as_line(self) -> str:
        if self.skipped:
            return f"github: пропущено — {self.detail}"
        if not self.ok:
            return f"github: не вышло — {self.detail}"
        what = "создан" if self.created else "обновлён"
        sha = self.sha[:7] if self.sha else "?"
        return f"github: {self.repo} {what} ({self.branch} @ {sha})"


def sync(
    settings: Any,
    project_dir: Path | str,
    project_id: str,
    *,
    name: str = "",
    private: bool | None = None,
    branch: str = DEFAULT_BRANCH,
    timeout: float = 30.0,
) -> SyncResult:
    """Репозиторий продукта у GitHub + push его кода (идемпотентно).

    Порядок: найти/создать репозиторий (API) -> инициализировать git, если
    проекта ещё не в репозитории -> поставить remote с токеном -> push ветки.
    Токен не покидает этот вызов: в результат попадают только имя репозитория,
    адрес для человека и sha коммита.
    """
    repo = name.strip() or repo_name(project_id)
    branch = (branch or "").strip() or DEFAULT_BRANCH
    made = ensure_repo(settings, repo, private=private, timeout=timeout)
    if not made["ok"]:
        return SyncResult(
            ok=False, skipped=bool(made["skipped"]), repo=repo,
            detail=str(made["detail"] or ""),
        )
    owner = str(made["full_name"]).split("/", 1)[0]
    git = GitService(Path(project_dir))
    try:
        if not git.is_repo():
            git.init()
        git.set_remote(repo_push_url(owner, repo, token(settings)))
        git.push(branch=branch)
        return SyncResult(
            ok=True, repo=str(made["full_name"]), html_url=str(made["html_url"]),
            branch=branch, sha=git.head_sha(), created=bool(made["created"]),
            detail=str(made["detail"] or ""),
        )
    except GitError as exc:
        logger.warning("GitHub: push %s не выполнен: %s", made["full_name"], exc)
        return SyncResult(
            ok=False, repo=str(made["full_name"]), html_url=str(made["html_url"]),
            branch=branch, created=bool(made["created"]),
            detail=f"push не выполнен: {str(exc)[:300]}",
        )


def status(settings: Any) -> dict[str, Any]:
    """Что известно о GitHub без сети и без секретов (для SPA и CLI)."""
    return {
        "configured": configured(settings),
        "token": "SET" if configured(settings) else "EMPTY",
        "owner": owner_setting(settings),
        "private": private_default(settings),
        "branch": DEFAULT_BRANCH,
    }
