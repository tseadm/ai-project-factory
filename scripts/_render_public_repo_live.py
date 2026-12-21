"""Живой замер L44: per-project публичный репозиторий для Render.

Сеть до api.render.com в этом окружении закрыта напрямую, поэтому запускать с
локальным CONNECT-релеем (`scripts/_render_edge_proxy.py`, порт 8791):

    /Users/aleighdinara/miniforge3/bin/python3 scripts/_render_public_repo_live.py

Что проверяем на настоящем GitHub и настоящем Render API (ключ владельца):

  1. `FACTORY_RENDER_PUBLIC_REPO=https://github.com/gafuradm/{project}` — фабрика
     пытается запушить ветку `project/real-11` в ОТДЕЛЬНЫЙ публичный репозиторий
     проекта. Такого репозитория пока нет, поэтому push честно падает, а деплой
     возвращает `reason: public_repo_push_failed` и НЕ делает ни одного
     `POST /v1/services` (сервисов у владельца как не было, так и нет).
  2. Токен в тексте ошибки git вырезан (`***@`) — секрет не попадает в лог.
  3. Публичный репозиторий Render читает (проверено зондом
     `scripts/_render_public_probe.py`), но без карты отвечает HTTP 402 —
     поэтому даже с публичным репо сервис не создаётся, пока владелец не
     привяжет карту (https://dashboard.render.com/billing).

Ничего не создаёт и не удаляет: публичный репозиторий владельца не заводится,
сервисы Render не создаются (POST отсечён на шаге push).
"""

from __future__ import annotations

import os
import re
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
LOG = ROOT / "data/l44_deploy/live.log"
PROXY = "http://127.0.0.1:8791"
PUBLIC_REPO_TEMPLATE = "https://github.com/gafuradm/{project}"


def load_env(path: Path = ROOT / ".env.real") -> None:
    if not path.exists():
        return
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, value = line.partition("=")
        os.environ.setdefault(key.strip(), value.strip().strip('"').strip("'"))


def git_token(url: str) -> str:
    """Токен из `https://x-access-token:<токен>@github.com/...` (пусто -> нет)."""
    match = re.match(r"^https?://([^/@\s]+)@", url or "")
    if not match:
        return ""
    return match.group(1).split(":")[-1]


def render_services(key: str) -> str:
    """Сколько сервисов у владельца: до и после замера (POST быть не должно)."""
    import httpx  # noqa: PLC0415

    headers = {"Authorization": f"Bearer {key}", "Accept": "application/json"}
    with httpx.Client(timeout=30.0, proxy=PROXY) as client:
        r = client.get("https://api.render.com/v1/services", params={"limit": 20},
                       headers=headers)
        return f"HTTP {r.status_code} {r.text[:200]}"


def main() -> None:
    load_env()
    os.environ["HTTPS_PROXY"] = PROXY
    os.environ["https_proxy"] = PROXY
    sys.path.insert(0, str(ROOT / "src"))
    from factory.config import get_settings  # noqa: PLC0415
    from factory.services.deployer import Deployer  # noqa: PLC0415

    s = get_settings()
    token = git_token(os.environ.get("FACTORY_GIT_REMOTE_URL", ""))
    before = render_services(s.render_api_key)
    d = Deployer(
        workdir_root=s.workdir_root,
        netlify_token=s.netlify_token,
        vercel_token="",  # без serverless-фолбэка: смотрим именно отказ Render-пути
        platform=getattr(s, "deploy_platform", "auto"),
        render_api_key=s.render_api_key,
        render_owner_id=getattr(s, "render_owner_id", ""),
        render_region=getattr(s, "render_region", "oregon"),
        render_public_repo=PUBLIC_REPO_TEMPLATE,
        render_public_repo_token=token,
    )
    print(f"workdir={s.workdir_root} template={PUBLIC_REPO_TEMPLATE} token={bool(token)}")

    started = time.monotonic()
    res = d.deploy("real-11")
    elapsed = time.monotonic() - started
    after = render_services(s.render_api_key)

    out = [
        f"deploy real-11: ok={res.ok} platform={res.platform} dry_run={res.dry_run} "
        f"reason={res.reason or '-'} time={elapsed:.1f} c",
        f"url={res.url or '-'}",
        f"log={res.log}",
        f"token в логе: {'ДА (утечка!)' if token and token in res.log else 'нет'}",
        f"services до: {before}",
        f"services после: {after}",
    ]
    text = "\n".join(out)
    print(text)
    LOG.parent.mkdir(parents=True, exist_ok=True)
    LOG.write_text(text + "\n", encoding="utf-8")


if __name__ == "__main__":
    main()
