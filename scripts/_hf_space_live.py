"""Живой замер L45: бэкенд продукта real-11 в docker-контейнере Hugging Face Spaces.

Напрямую huggingface.co из терминала не открывается (DNS отдаёт чужой адрес и
TLS рвётся), но в системе есть прокси 127.0.0.1:12450 — через него HF API, Render
и GitHub отвечают. Поэтому замер идёт с прокси в окружении, чтобы и httpx, и
`git push` подпроцесса шли одним путём:

    /Users/aleighdinara/miniforge3/bin/python3.12 scripts/_hf_space_live.py

Что проверяем на настоящем аккаунте HF (`FACTORY_HF_TOKEN` из `.env.real`):

  1. цепочка `Render -> HF Spaces` из `Deployer.deploy`: Render отвечает 402
     (нет карты), поэтому бэкенд уходит на следующую бесплатную площадку;
  2. Space создаётся (`POST /api/repos/create`), ветка продукта пушится в
     репозиторий Space, статус `runtime.stage` опрашивается до `RUNNING`;
  3. токен не попадает в лог (`***` / `[redacted]` в stderr git и в тексте
     ошибок HF).

Ничего не удаляет: если Space уже есть — переиспользуется (повторный push).
"""

from __future__ import annotations

import os
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
LOG = ROOT / "data/l45_deploy/live.log"
PROXY = "http://127.0.0.1:12450"


def load_env(path: Path = ROOT / ".env.real") -> None:
    if not path.exists():
        return
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, value = line.partition("=")
        os.environ.setdefault(key.strip(), value.strip().strip('"').strip("'"))


def probe(url: str) -> str:
    """Самое дешёвое: жив ли URL (без падений на ошибках сети)."""
    import httpx  # noqa: PLC0415

    with httpx.Client(timeout=30.0, proxy=PROXY, follow_redirects=True) as client:
        try:
            r = client.get(url)
            return f"HTTP {r.status_code} {r.text[:120].replace(chr(10), ' ')}"
        except Exception as exc:  # noqa: BLE001 — отчёт важнее исключения
            return f"ошибка сети: {type(exc).__name__}: {exc}"


def main() -> None:
    load_env()
    os.environ["HTTPS_PROXY"] = PROXY
    os.environ["https_proxy"] = PROXY
    sys.path.insert(0, str(ROOT / "src"))
    from factory.config import get_settings  # noqa: PLC0415
    from factory.services.deployer import Deployer  # noqa: PLC0415

    s = get_settings()
    token = getattr(s, "hf_token", "") or ""
    namespace = getattr(s, "hf_namespace", "") or ""
    print(f"workdir={s.workdir_root} hf_token={bool(token)} namespace={namespace or '-'}")

    d = Deployer(
        workdir_root=s.workdir_root,
        netlify_token="",
        vercel_token="",  # без serverless-фолбэка: смотрим именно результат HF-пути
        platform=getattr(s, "deploy_platform", "auto"),
        render_api_key=s.render_api_key,
        render_owner_id=getattr(s, "render_owner_id", ""),
        render_region=getattr(s, "render_region", "oregon"),
        hf_token=token,
        hf_namespace=namespace,
        hf_private=False,
    )

    started = time.monotonic()
    res = d.deploy("real-11")
    elapsed = time.monotonic() - started

    url = res.url or ""
    out = [
        f"deploy real-11: ok={res.ok} platform={res.platform} dry_run={res.dry_run} "
        f"reason={res.reason or '-'} time={elapsed:.1f} c",
        f"url={url or '-'}",
        f"log={res.log}",
        f"токен в логе: {'ДА (утечка!)' if token and token in res.log else 'нет'}",
        f"проба url: {probe(url) if url else '-'}",
    ]
    text = "\n".join(out)
    print(text)
    LOG.parent.mkdir(parents=True, exist_ok=True)
    LOG.write_text(text + "\n", encoding="utf-8")


if __name__ == "__main__":
    main()
