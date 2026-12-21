"""Зонд Render API (#26): полный текст ошибки создания сервиса + варианты repo URL.

Тело запроса то же, что у `Deployer._render_find_or_create`, но печатается
полный ответ (в логе фабрики он обрезан до 200 символов).
"""

from __future__ import annotations

import json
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
        print("owners:", owners.status_code, owners.text[:200])
        owner_ids = [
            (o.get("owner") or {}).get("id")
            for o in (owners.json() or [])
            if isinstance(o, dict)
        ]
        owner_id = next((x for x in owner_ids if x), "")
        print("owner_id:", owner_id)
        variants = [
            ("as-is .git", "https://github.com/gafuradm/ai-factory-projects.git"),
            ("без .git", "https://github.com/gafuradm/ai-factory-projects"),
        ]
        for label, repo in variants:
            body = {
                "type": "web_service",
                "name": "real-11-probe",
                "ownerId": owner_id,
                "repo": repo,
                "branch": "project/real-11",
                "autoDeploy": "yes",
                "serviceDetails": {
                    "env": "python",
                    "plan": "free",
                    "region": "oregon",
                    "envSpecificDetails": {
                        "buildCommand": "pip install -r requirements.txt",
                        "startCommand": (
                            "uvicorn app.main:app --host 0.0.0.0 --port $PORT"
                        ),
                    },
                },
            }
            r = c.post(f"{api}/services", headers=headers, json=body)
            print(f"\n--- {label} ({repo}) -> HTTP {r.status_code}")
            print(r.text[:1200])
        svcs = c.get(f"{api}/services", params={"limit": 20}, headers=headers)
        print("\nservices now:", svcs.status_code, json.dumps(svcs.json())[:400])


if __name__ == "__main__":
    main()
