"""Живой замер #26: деплой real-11 на Render через локальный CONNECT-релей.

Сеть пользователя не пускает TCP до anycast-адреса `api.render.com`, поэтому
`HTTPS_PROXY` указывает на `scripts/_render_edge_proxy.py` (127.0.0.1:8791).
Секреты не печатаются: ключ берётся из `.env.real` и в вывод не попадает.

Запуск:

    python3 scripts/_render_live_probe.py
"""

from __future__ import annotations

import logging
import os
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
PROXY = "http://127.0.0.1:8791"


def load_env(path: Path = ROOT / ".env.real") -> None:
    """Подхватить `.env.real` в окружение (значения не логируются)."""
    if not path.is_file():
        return
    for raw in path.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, value = line.partition("=")
        os.environ.setdefault(key.strip(), value.strip().strip('"').strip("'"))


class _Capture(logging.Handler):
    """Собирает строки логов `factory.*` — там ответ Render API при ошибке."""

    def __init__(self) -> None:
        super().__init__()
        self.lines: list[str] = []

    def emit(self, record: logging.LogRecord) -> None:
        try:
            self.lines.append(f"{record.levelname} {record.name}: {record.getMessage()}")
        except Exception:  # noqa: BLE001 — лог не должен ломать замер
            pass


def main() -> None:
    load_env()
    os.environ["HTTPS_PROXY"] = PROXY
    os.environ["https_proxy"] = PROXY
    os.environ.setdefault("FACTORY_WORKDIR_ROOT", str(ROOT / "data/real/projects"))

    cap = _Capture()
    root = logging.getLogger("factory")
    root.setLevel(logging.DEBUG)
    root.addHandler(cap)

    sys.path.insert(0, str(ROOT / "src"))
    from factory.config import get_settings  # noqa: E402
    from factory.services.deployer import Deployer  # noqa: E402

    s = get_settings()
    key = getattr(s, "render_api_key", "")
    print(f"render_api_key: {'есть' if key else 'НЕТ'} (len={len(key)})")
    print(f"workdir_root: {s.workdir_root}")

    d = Deployer(
        workdir_root=s.workdir_root,
        netlify_token=s.netlify_token,
        vercel_token=s.vercel_token,
        platform=getattr(s, "deploy_platform", "auto"),
        render_api_key=key,
        render_owner_id=getattr(s, "render_owner_id", ""),
        render_region=getattr(s, "render_region", "oregon"),
    )
    t0 = time.time()
    res = d.deploy("real-11")
    dt = time.time() - t0

    out: list[str] = [
        f"=== deploy real-11: {dt:.1f} c ===",
        f"ok={res.ok} platform={res.platform} dry_run={res.dry_run}",
        f"url={res.url}",
        f"reason={res.reason}",
        f"backend={res.backend}",
        f"manifest={res.manifest_path}",
        "--- log ---",
        str(res.log)[-2000:],
        "--- captured factory.* ---",
        *cap.lines[-80:],
    ]
    text = "\n".join(out)
    print(text)
    dest = ROOT / "data/l41_deploy/render_live.log"
    dest.parent.mkdir(parents=True, exist_ok=True)
    dest.write_text(text + "\n", encoding="utf-8")


if __name__ == "__main__":
    main()
