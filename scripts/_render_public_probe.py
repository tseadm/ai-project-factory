"""Зонд Render API (#26): публичный репозиторий проходит проверку repo, приватный — нет.

Если сервис всё же создастся (например, Render не проверяет ветку на этом шаге),
зонд сразу удаляет его через DELETE /v1/services/{id}.
"""

from __future__ import annotations

import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
PROXY = "http://127.0.0.1:8791"


def load_env(path: Path = ROOT / ".env.real") -> None:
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
    os.environ["HTTPS_PROXY"] = PROXY
    os.environ["https_proxy"] = PROXY
    sys.path.insert(0, str(ROOT / "src"))
    import httpx  # noqa: PLC0415

    key = os.environ["FACTORY_RENDER_API_KEY"]
    headers = {"Authorization": f"Bearer {key}", "Accept": "application/json"}
    api = "https://api.render.com/v1"
    with httpx.Client(timeout=45.0) as c:
        owners = c.get(f"{api}/owners", params={"limit": 5}, headers=headers)
        owner_id = ""
        for item in owners.json() or []:
            own = (item or {}).get("owner") or {}
            owner_id = owner_id or str(own.get("id") or "")
        body = {
            "type": "web_service",
            "name": "public-check-probe",
            "ownerId": owner_id,
            "repo": "https://github.com/render-examples/flask-hello-world",
            "branch": "no-such-branch-xyz",
            "autoDeploy": "no",
            "serviceDetails": {
                "env": "python",
                "plan": "free",
                "region": "oregon",
                "envSpecificDetails": {
                    "buildCommand": "pip install -r requirements.txt",
                    "startCommand": "gunicorn app:app",
                },
            },
        }
        r = c.post(f"{api}/services", headers=headers, json=body)
        print(f"public repo -> HTTP {r.status_code}\n{r.text[:900]}\n")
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
        print("services:", svcs.status_code, svcs.text[:300])


if __name__ == "__main__":
    main()
