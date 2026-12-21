"""Зонд Render API (#26): существует ли поле `gitCredentialId` у создания сервиса."""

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
        base = {
            "type": "web_service",
            "name": "real-11-probe",
            "ownerId": owner_id,
            "repo": "https://github.com/gafuradm/ai-factory-projects",
            "branch": "project/real-11",
            "autoDeploy": "yes",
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
        for label, extra in (
            ("gitCredentialId (битый)", {"gitCredentialId": "gitc-nosuchid000000"}),
            ("произвольное поле", {"zzzUnknown": "1"}),
        ):
            body = dict(base, **extra)
            r = c.post(f"{api}/services", headers=headers, json=body)
            print(f"--- {label} -> HTTP {r.status_code}\n{r.text[:900]}\n")
        svcs = c.get(f"{api}/services", params={"limit": 20}, headers=headers)
        print("services:", svcs.status_code, svcs.text[:200])
        # какие ещё пути есть у API (грубая проверка)
        for path in ("/v1/blueprints", "/v1/git-credentials", "/v1/owners/{}".format(owner_id)):
            r = c.get(f"https://api.render.com{path}", headers=headers)
            print(f"GET {path} -> {r.status_code} {r.text[:160]}")


if __name__ == "__main__":
    main()
