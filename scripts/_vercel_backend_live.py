"""Живой замер L43: бэкенд-продукт real-11 через фабрику — Render, потом serverless.

Сеть до api.render.com/vercel.com в этом окружении закрыта напрямую, поэтому
запускать с системным прокси:

    HTTPS_PROXY=http://127.0.0.1:12450 HTTP_PROXY=http://127.0.0.1:12450 \
        python3 scripts/_vercel_backend_live.py

Сценарий ровно как у пользователя (то же, что `factory deploy real-11`):
`FACTORY_RENDER_API_KEY` задан (Render требует карту — 402), публичный репо
проекта задан (`FACTORY_RENDER_PUBLIC_REPO`), `FACTORY_HF_TOKEN` задан
(бесплатный аккаунт HF получает 402 на docker-Space -> `hf_pro_required`),
`FACTORY_VERCEL_TOKEN` задан — значит бэкенд должен уехать в serverless и
ответить 200 на `/health` и `/api/...`. Замер 2025-12: `ok=True platform=vercel`
за 20.4 с, `https://real-11.vercel.app`.
"""

from __future__ import annotations

import os
import sys
import time
from pathlib import Path

import httpx

ROOT = Path(__file__).resolve().parents[1]
LOG = ROOT / "data/l43_deploy/live.log"


def load_env(path: Path = ROOT / ".env.real") -> None:
    if not path.exists():
        return
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, value = line.partition("=")
        os.environ.setdefault(key.strip(), value.strip().strip('"').strip("'"))


def probe(url: str) -> list[str]:
    lines: list[str] = []
    for path in ("/", "/health", "/api/analytics/summary", "/api/payments/health",
                 "/docs", "/static/index.html"):
        try:
            r = httpx.get(f"{url}{path}", timeout=30.0, follow_redirects=True)
            body = r.text[:160].replace("\n", " ")
            lines.append(f"{path} -> HTTP {r.status_code} {body}")
        except httpx.HTTPError as exc:
            lines.append(f"{path} -> ошибка: {exc}")
    return lines


def main() -> None:
    load_env()
    sys.path.insert(0, str(ROOT / "src"))
    from factory.config import get_settings
    from factory.services.deployer import Deployer

    s = get_settings()
    d = Deployer(
        workdir_root=s.workdir_root,
        netlify_token=s.netlify_token,
        vercel_token=s.vercel_token,
        platform=getattr(s, "deploy_platform", "auto"),
        render_api_key=getattr(s, "render_api_key", ""),
        render_owner_id=getattr(s, "render_owner_id", ""),
        render_region=getattr(s, "render_region", "oregon"),
        render_public_repo=getattr(s, "render_public_repo", ""),
        render_public_repo_token=getattr(s, "render_public_repo_token", ""),
        hf_token=getattr(s, "hf_token", ""),
        hf_namespace=getattr(s, "hf_namespace", ""),
        hf_private=bool(getattr(s, "hf_private", False)),
    )
    print(f"workdir={s.workdir_root} platform={getattr(s, 'deploy_platform', '?')} "
          f"render_key={bool(s.render_api_key)} vercel_token={bool(s.vercel_token)} "
          f"hf_token={bool(getattr(s, 'hf_token', ''))} "
          f"public_repo={bool(getattr(s, 'render_public_repo', ''))}")

    started = time.monotonic()
    res = d.deploy("real-11")
    elapsed = time.monotonic() - started

    tokens = [t for t in (s.vercel_token, getattr(s, "hf_token", "")) if t]
    leaked = any(t in res.log for t in tokens)
    out = [
        f"deploy real-11: ok={res.ok} platform={res.platform} dry_run={res.dry_run} "
        f"reason={res.reason or '-'} time={elapsed:.1f} c",
        f"url={res.url or '-'}",
        f"manifest={res.manifest_path or '-'}",
        f"log={res.log}",
        f"токен в логе: {'ДА (утечка!)' if leaked else 'нет'}",
    ]
    if res.url:
        out += probe(res.url)
    text = "\n".join(out)
    print(text)
    LOG.parent.mkdir(parents=True, exist_ok=True)
    LOG.write_text(text + "\n", encoding="utf-8")


if __name__ == "__main__":
    main()
