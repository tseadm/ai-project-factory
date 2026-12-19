#!/usr/bin/env python3
"""Собрать ключи из локальных CLI-сессий и записать их в `.env.real`.

Что умеет сам (без ручного ввода):
  * GitHub  — токен активной сессии `gh auth login`; при необходимости создаёт
              приватный репозиторий и формирует FACTORY_GIT_REMOTE_URL;
  * Vercel  — токен из `vercel login` (auth.json CLI);
  * Netlify — токен из `netlify login` (config.json CLI);
  * проверяет каждый токен реальным API-вызовом.

Что берёт из `~/.factory_keys.env` (chmod 600), если файл создан:
  TELEGRAM_BOT_TOKEN, TELEGRAM_CHAT_ID, OPENROUTER_API_KEY, OPENROUTER_MODEL,
  STRIPE_API_KEY, PLAUSIBLE_API_KEY, PLAUSIBLE_SITE_ID, FIGMA_TOKEN,
  NOTION_API_KEY, NOTION_IDEAS_DB, NOTION_PROJECTS_DB, NOTION_TASKS_DB,
  PRODUCTHUNT_TOKEN.

Секреты не печатаются: только «ok/skip» и понятная причина.
Использование:
    .venv/bin/python scripts/collect_keys.py --dry-run
    .venv/bin/python scripts/collect_keys.py --repo ai-factory-projects
"""

from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys
from pathlib import Path

import httpx

ROOT = Path(__file__).resolve().parents[1]
ENV_FILE = ROOT / ".env.real"
EXTRA_FILE = Path.home() / ".factory_keys.env"
TIMEOUT = 20.0

# key in ~/.factory_keys.env -> (env var in .env.real, label)
EXTRA_MAP: dict[str, tuple[str, str]] = {
    "TELEGRAM_BOT_TOKEN": ("FACTORY_PUBLISH_TELEGRAM_TOKEN", "Telegram publish"),
    "TELEGRAM_CHAT_ID": ("FACTORY_PUBLISH_TELEGRAM_CHAT_ID", "Telegram chat"),
    "OPENROUTER_API_KEY": ("FACTORY_OPENROUTER__API_KEY", "OpenRouter key"),
    "OPENROUTER_MODEL": ("FACTORY_OPENROUTER__MODEL", "OpenRouter model"),
    "STRIPE_API_KEY": ("FACTORY_STRIPE_API_KEY", "Stripe"),
    "PLAUSIBLE_API_KEY": ("FACTORY_PLAUSIBLE_API_KEY", "Plausible key"),
    "PLAUSIBLE_SITE_ID": ("FACTORY_PLAUSIBLE_SITE_ID", "Plausible site"),
    "FIGMA_TOKEN": ("FACTORY_FIGMA_TOKEN", "Figma"),
    "NOTION_API_KEY": ("FACTORY_NOTION__API_KEY", "Notion"),
    "NOTION_IDEAS_DB": ("FACTORY_NOTION__IDEAS_DB_ID", "Notion ideas DB"),
    "NOTION_PROJECTS_DB": ("FACTORY_NOTION__PROJECTS_DB_ID", "Notion projects DB"),
    "NOTION_TASKS_DB": ("FACTORY_NOTION__TASKS_DB_ID", "Notion tasks DB"),
    "PRODUCTHUNT_TOKEN": ("FACTORY_PRODUCTHUNT_TOKEN", "Product Hunt"),
    "YELP_API_KEY": ("FACTORY_OUTREACH_YELP_API_KEY", "Yelp Fusion"),
}


def enable_system_proxy() -> str:
    """Подхватить системный HTTP(S)-прокси macOS (VPN-клиент).

    curl и httpx не читают настройки macOS сами: без этого api.telegram.org
    и api.vercel.com отвечают таймаутом, хотя браузер их открывает.
    """
    if os.environ.get("HTTPS_PROXY") or os.environ.get("https_proxy"):
        return "env"
    if sys.platform != "darwin":
        return ""
    try:
        out = subprocess.run(
            ["scutil", "--proxy"], capture_output=True, text=True, timeout=10
        ).stdout
    except (OSError, subprocess.SubprocessError):
        return ""

    def field(name: str) -> str:
        m = re.search(rf"{name}\s*:\s*(\S+)", out)
        return m.group(1) if m else ""

    if field("HTTPSEnable") != "1":
        return ""
    host, port = field("HTTPSProxy"), field("HTTPSPort")
    if not host or not port:
        return ""
    proxy = f"http://{host}:{port}"
    os.environ["HTTPS_PROXY"] = proxy
    os.environ["HTTP_PROXY"] = proxy
    os.environ.setdefault("NO_PROXY", "127.0.0.1,localhost")
    return proxy


def _run(*args: str) -> subprocess.CompletedProcess:
    return subprocess.run(args, capture_output=True, text=True, timeout=30)


def _read_json(path: Path) -> dict:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}


def gh_token() -> str:
    r = _run("gh", "auth", "token")
    return r.stdout.strip() if r.returncode == 0 else ""


def vercel_token() -> str:
    for path in (
        Path.home() / "Library/Application Support/com.vercel.cli/auth.json",
        Path.home() / ".vercel/auth.json",
        Path.home() / ".local/share/com.vercel.cli/auth.json",
    ):
        if path.is_file():
            token = _read_json(path).get("token", "")
            if token:
                return token
    return ""


def netlify_token() -> str:
    for path in (
        Path.home() / "Library/Preferences/netlify/config.json",
        Path.home() / ".netlify/config.json",
        Path.home() / ".config/netlify/config.json",
    ):
        if path.is_file():
            data = _read_json(path)
            token = data.get("access_token") or (data.get("user") or {}).get("token", "")
            if token:
                return token
    return ""


def extra_keys() -> dict[str, str]:
    out: dict[str, str] = {}
    if not EXTRA_FILE.is_file():
        return out
    for line in EXTRA_FILE.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, v = line.split("=", 1)
        out[k.strip()] = v.strip().strip('"').strip("'")
    return out


def check_github(token: str, repo: str, create_repo: bool, dry: bool) -> tuple[bool, str, dict]:
    headers = {"Authorization": f"Bearer {token}", "Accept": "application/vnd.github+json"}
    with httpx.Client(timeout=TIMEOUT, headers=headers) as c:
        me = c.get("https://api.github.com/user")
        if me.status_code != 200:
            return False, f"токен не принят ({me.status_code})", {}
        login = me.json().get("login", "")
        if not repo:
            return True, f"ok ({login}), репозиторий не запрошен", {}
        if dry:
            return True, f"ok ({login}), создал бы {login}/{repo}", {}
        existing = c.get(f"https://api.github.com/repos/{login}/{repo}")
        if existing.status_code == 404 and create_repo:
            made = c.post(
                "https://api.github.com/user/repos",
                json={"name": repo, "private": True, "auto_init": True},
            )
            if made.status_code >= 400:
                return False, f"{login}: не удалось создать репозиторий ({made.status_code})", {}
        url = f"https://{token}@github.com/{login}/{repo}.git"
        return True, f"ok ({login}/{repo})", {"FACTORY_GIT_REMOTE_URL": url}


def check_vercel(token: str) -> tuple[bool, str]:
    with httpx.Client(timeout=TIMEOUT) as c:
        r = c.get("https://api.vercel.com/v2/user", headers={"Authorization": f"Bearer {token}"})
    if r.status_code != 200:
        return False, f"токен не принят ({r.status_code})"
    user = r.json().get("user", {})
    return True, f"ok ({user.get('username') or user.get('email') or 'account'})"


def check_netlify(token: str) -> tuple[bool, str]:
    with httpx.Client(timeout=TIMEOUT) as c:
        r = c.get(
            "https://api.netlify.com/api/v1/user",
            headers={"Authorization": f"Bearer {token}"},
        )
    if r.status_code != 200:
        return False, f"токен не принят ({r.status_code})"
    return True, "ok"


def telegram_chat_id(token: str) -> str:
    """chat_id из последнего апдейта бота (пользователь уже написал ему)."""
    try:
        with httpx.Client(timeout=TIMEOUT) as c:
            r = c.get(f"https://api.telegram.org/bot{token}/getUpdates")
        if r.status_code != 200:
            return ""
        for update in reversed(r.json().get("result", [])):
            message = update.get("message") or update.get("channel_post") or {}
            chat = message.get("chat") or {}
            if chat.get("id"):
                return str(chat["id"])
    except httpx.HTTPError:
        return ""
    return ""


def _verdict(r: httpx.Response) -> tuple[bool, str]:
    """Ключ принят? 200 -> «ok», иначе — код ответа в тексте."""
    if r.status_code == 200:
        return True, "ok"
    return False, f"не принят ({r.status_code})"


def check_extra(name: str, value: str) -> tuple[bool, str]:
    try:
        with httpx.Client(timeout=TIMEOUT) as c:
            if name == "TELEGRAM_BOT_TOKEN":
                r = c.get(f"https://api.telegram.org/bot{value}/getMe")
                ok = r.status_code == 200
                return ok, "ok" if ok else f"не принят ({r.status_code})"
            if name == "OPENROUTER_API_KEY":
                r = c.get(
                    "https://openrouter.ai/api/v1/key",
                    headers={"Authorization": f"Bearer {value}"},
                )
                return _verdict(r)
            if name == "STRIPE_API_KEY":
                r = c.get(
                    "https://api.stripe.com/v1/balance",
                    headers={"Authorization": f"Bearer {value}"},
                )
                if r.status_code == 200:
                    return True, "ok"
                # restricted key может не иметь balance:read — это не ошибка ключа
                return r.status_code in (401, 403), (
                    "ok (нет доступа к /balance — нормально для restricted key)"
                    if r.status_code == 403
                    else f"не принят ({r.status_code})"
                )
            if name == "FIGMA_TOKEN":
                r = c.get("https://api.figma.com/v1/me", headers={"X-Figma-Token": value})
                return _verdict(r)
            if name == "NOTION_API_KEY":
                r = c.get(
                    "https://api.notion.com/v1/users/me",
                    headers={"Authorization": f"Bearer {value}", "Notion-Version": "2022-06-28"},
                )
                return _verdict(r)
            if name == "YELP_API_KEY":
                # Fusion: без location запрос не проходит валидацию, поэтому пробуем
                # Нью-Йорк. Ключ из личного кабинета отвечает 200, мусор — 401.
                r = c.get(
                    "https://api.yelp.com/v3/businesses/search",
                    params={"location": "New York, NY", "limit": 1},
                    headers={"Authorization": f"Bearer {value}"},
                )
                return _verdict(r)
    except httpx.HTTPError as exc:
        return False, f"сеть: {exc.__class__.__name__}"
    return True, "записан (проверка не требуется)"


def upsert_env(updates: dict[str, str], dry: bool) -> None:
    lines = ENV_FILE.read_text(encoding="utf-8").splitlines() if ENV_FILE.is_file() else []
    index = {
        line.split("=", 1)[0]: i
        for i, line in enumerate(lines)
        if "=" in line and not line.lstrip().startswith("#")
    }
    for key, value in updates.items():
        if key in index:
            lines[index[key]] = f"{key}={value}"
        else:
            lines.append(f"{key}={value}")
    if dry:
        print(f"[dry-run] обновил бы {len(updates)} переменных в {ENV_FILE.name}")
        return
    ENV_FILE.write_text("\n".join(lines) + "\n", encoding="utf-8")
    ENV_FILE.chmod(0o600)
    print(f"записано {len(updates)} переменных в {ENV_FILE.name} (chmod 600)")


def main() -> int:
    parser = argparse.ArgumentParser(
        description=__doc__,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    parser.add_argument(
        "--repo",
        default="ai-factory-projects",
        help="имя GitHub-репозитория для git push",
    )
    parser.add_argument(
        "--no-create-repo",
        action="store_true",
        help="не создавать репозиторий, только проверить",
    )
    parser.add_argument("--dry-run", action="store_true", help="ничего не записывать")
    args = parser.parse_args()

    updates: dict[str, str] = {}
    rows: list[str] = []
    proxy = enable_system_proxy()
    rows.append(f"Proxy     : {'ok — ' + proxy if proxy else 'не найден (HTTP(S)_PROXY пуст)'}")
    extra = extra_keys()

    # Ручные токены из ~/.factory_keys.env имеют приоритет: CLI может быть
    # не залогинен или недоступен по сети.
    token = extra.get("GITHUB_TOKEN") or gh_token()
    if token:
        ok, note, gh_updates = check_github(token, args.repo, not args.no_create_repo, args.dry_run)
        rows.append(f"GitHub    : {'ok' if ok else 'FAIL'} — {note}")
        updates.update(gh_updates)
    else:
        rows.append("GitHub    : skip — нет сессии (выполните: gh auth login --web)")

    token = extra.get("VERCEL_TOKEN") or vercel_token()
    if token:
        ok, note = check_vercel(token)
        rows.append(f"Vercel    : {'ok' if ok else 'FAIL'} — {note}")
        if ok:
            updates["FACTORY_VERCEL_TOKEN"] = token
    else:
        rows.append("Vercel    : skip — нет сессии (выполните: vercel login)")

    token = extra.get("NETLIFY_TOKEN") or netlify_token()
    if token:
        ok, note = check_netlify(token)
        rows.append(f"Netlify   : {'ok' if ok else 'FAIL'} — {note}")
        if ok:
            updates["FACTORY_NETLIFY_TOKEN"] = token
    else:
        rows.append("Netlify   : skip — нет сессии (опционально: netlify login)")

    if not EXTRA_FILE.is_file():
        rows.append(
            f"~/{EXTRA_FILE.name}: нет файла — Telegram/OpenRouter/Stripe/Plausible пропущены",
        )

    # chat_id можно не искать вручную: берём из getUpdates после первого сообщения боту.
    if extra.get("TELEGRAM_BOT_TOKEN") and not extra.get("TELEGRAM_CHAT_ID"):
        found = telegram_chat_id(extra["TELEGRAM_BOT_TOKEN"])
        if found:
            extra["TELEGRAM_CHAT_ID"] = found
            rows.append(f"Telegram  : chat_id найден автоматически ({found})")

    for src, value in extra.items():
        target = EXTRA_MAP.get(src)
        if not target or not value:
            continue
        env_key, label = target
        ok, note = check_extra(src, value)
        rows.append(f"{label:<10}: {'ok' if ok else 'FAIL'} — {note}")
        if ok:
            updates[env_key] = value

    if extra.get("OPENROUTER_API_KEY") and not extra.get("OPENROUTER_MODEL"):
        updates.setdefault("FACTORY_OPENROUTER__MODEL", "anthropic/claude-3.7-sonnet")
    if extra.get("OPENROUTER_API_KEY"):
        updates.update(
            {
                "FACTORY_OPENROUTER__BASE_URL": "https://openrouter.ai/api/v1",
                "FACTORY_OPENROUTER__ENABLED": "true",
                # Кодинг — сильной моделью; DeepSeek остаётся fallback и верификатором,
                # чтобы проверка была независимой (другая модель).
                "FACTORY_EXECUTOR_PROVIDER": "openrouter",
                "FACTORY_EXECUTOR_FALLBACK_PROVIDER": "deepseek",
                "FACTORY_VERIFIER_PROVIDER": "deepseek",
            }
        )
    if extra.get("TELEGRAM_BOT_TOKEN") and extra.get("TELEGRAM_CHAT_ID"):
        updates["FACTORY_TELEGRAM__BOT_TOKEN"] = extra["TELEGRAM_BOT_TOKEN"]
        updates["FACTORY_TELEGRAM__CHAT_ID"] = extra["TELEGRAM_CHAT_ID"]

    print("\n".join(rows))
    if not updates:
        print("\nнечего записывать")
        return 1
    upsert_env(updates, args.dry_run)
    return 0


if __name__ == "__main__":
    sys.exit(main())
