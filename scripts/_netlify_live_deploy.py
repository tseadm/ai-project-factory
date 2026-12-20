"""Живой деплой проекта фабрики на Netlify через установленный CLI (L19)."""

from __future__ import annotations

import json
import sys
from pathlib import Path

from factory.services.deployer import Deployer


def token() -> str:
    cfg = json.loads(
        Path.home().joinpath("Library/Preferences/netlify/config.json").read_text(encoding="utf-8")
    )
    for _uid, data in (cfg.get("users") or {}).items():
        auth = (data or {}).get("auth") or {}
        val = auth.get("token") if isinstance(auth, dict) else auth
        if val:
            return str(val)
    return ""


def main() -> int:
    pid = sys.argv[1] if len(sys.argv) > 1 else "real-10"
    tok = token()
    if not tok:
        print("нет токена Netlify в конфиге CLI")
        return 2
    d = Deployer(
        workdir_root="data/real/projects",
        netlify_token=tok,
        deploy_dir="data/real/deploy",
        platform="netlify",
    )
    res = d.deploy(pid)
    print("ok=", res.ok, "platform=", res.platform, "dry=", res.dry_run, "url=", res.url)
    print("manifest=", res.manifest_path)
    print("--- log ---")
    print(res.log[-1500:])
    return 0 if res.ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
