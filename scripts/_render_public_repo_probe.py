"""Зонд Render API: читает ли Render публичный репо проекта `gafuradm/real-11` (L44).

`POST /v1/services` с `repo: https://github.com/gafuradm/real-11.git` и веткой
`project/real-11`: приватный репозиторий Render отвергает с `400 repository URL
is invalid or unfetchable`, публичный проходит проверку `repo` и упирается
только в биллинг (`402 Payment information is required`). Ничего не оставляет
после себя: если сервис всё же создастся (значит карта в аккаунте есть), он
сразу удаляется через `DELETE /v1/services/{id}`. Секреты не печатаются.

Запуск (нужен поднятый CONNECT-релей, `api.render.com` в этой сети иначе не
отвечает):

    python3 scripts/_render_edge_proxy.py --port 8791 &
    /Users/aleighdinara/miniforge3/bin/python3.12 scripts/_render_public_repo_probe.py
"""

from __future__ import annotations

import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
PROXY = "http://127.0.0.1:8791"
REPO = "https://github.com/gafuradm/real-11.git"
BRANCH = "project/real-11"


def load_env(path: Path = ROOT / ".env.real") -> None:
    """Подхватить `.env.real`: ключ Render нужен только как заголовок."""
    if not path.is_file():
        return
    for raw in path.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, value = line.partition("=")
        os.environ.setdefault(key.strip(), value.strip().strip('"').strip("'"))


def main() -> None:
    load_env()
    sys.path.insert(0, str(ROOT / "src"))
    import httpx  # noqa: PLC0415

    key = os.environ["FACTORY_RENDER_API_KEY"]
    headers = {"Authorization": f"Bearer {key}", "Accept": "application/json"}
    api = "https://api.render.com/v1"
    with httpx.Client(timeout=60.0, proxy=PROXY) as c:
        owners = c.get(f"{api}/owners", params={"limit": 5}, headers=headers)
        owner_id = ""
        for item in owners.json() or []:
            own = (item or {}).get("owner") or {}
            owner_id = owner_id or str(own.get("id") or "")
        print("owners:", owners.status_code, "owner_id:", "есть" if owner_id else "нет")
        body = {
            "type": "web_service",
            "name": "real-11-public-check",
            "ownerId": owner_id,
            "repo": REPO,
            "branch": BRANCH,
            "autoDeploy": "no",
            "serviceDetails": {
                "env": "python",
                "plan": "free",
                "region": "oregon",
                "envSpecificDetails": {
                    "buildCommand": "pip install -r requirements.txt",
                    "startCommand": "uvicorn app.main:app --host 0.0.0.0 --port $PORT",
                },
            },
        }
        r = c.post(f"{api}/services", headers=headers, json=body)
        print(f"POST /services ({REPO}, {BRANCH}) -> HTTP {r.status_code}")
        print(r.text[:900])
        sid = ""
        if r.status_code < 300:
            data = r.json() or {}
            svc = data.get("service") if isinstance(data.get("service"), dict) else data
            sid = str(svc.get("id") or "")
            print("создан сервис:", sid)
        if sid:
            d = c.delete(f"{api}/services/{sid}", headers=headers)
            print("DELETE ->", d.status_code, d.text[:200])
        svcs = c.get(f"{api}/services", params={"limit": 20}, headers=headers)
        print("services сейчас:", svcs.status_code, svcs.text[:300])


if __name__ == "__main__":
    main()
