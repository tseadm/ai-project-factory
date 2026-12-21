"""Живой зонд #26 (без карты): FastAPI-продукт real-11 как serverless на Vercel.

Render требует карту (402) и не читает приватный репо (400) — значит нужен
бесплатный путь без карты. Vercel Hobby карту не просит: FastAPI живёт как
ASGI-функция (`api/index.py` + rewrite всего трафика на неё).

Зонд ничего не пишет в продукт: staging-копия в `data/l41_deploy/vercel_stage/`,
продукт в `data/real/projects/real-11` не трогаем.

Ключевая деталь: файловая система serverless-функции только для чтения
(`/var/task`), а продукт открывает `sqlite:///./salon.db` относительно CWD.
Адаптер уводит CWD в `/tmp` ДО импорта приложения — иначе `init_db()` на
импорте падает и функция отдаёт 500.
"""

from __future__ import annotations

import json
import os
import shutil
import sys
import time
from pathlib import Path

import httpx

ROOT = Path(__file__).resolve().parents[1]
PROJECT = ROOT / "data/real/projects/real-11"
STAGE = ROOT / "data/l41_deploy/vercel_stage"
LOG = ROOT / "data/l41_deploy/vercel_live.log"
NAME = "real-11-api"
API = "https://api.vercel.com"

ADAPTER = '''"""Vercel serverless адаптер FastAPI-продукта (хостинг без карты).

`/var/task` только для чтения, а продукт открывает `sqlite:///./salon.db`
относительно CWD — поэтому CWD уводится в `/tmp` ДО импорта приложения.
"""

import os
import pathlib
import sys

ROOT = pathlib.Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

os.chdir("/tmp")

from app.main import app  # noqa: E402,F401
'''

VERCEL_JSON = {
    "version": 2,
    "rewrites": [{"source": "/(.*)", "destination": "/api/index"}],
}

# Пресет `fastapi` поднимает `app/main.py` сам — мимо нашего адаптера, и продукт
# падает 500 (`unable to open database file`: CWD=/var/task только для чтения).
# Поэтому framework снимается и работает только `api/index.py` + rewrite.
PROJECT_SETTINGS = {"framework": None, "ssoProtection": None}
# В теле создания деплоя `projectSettings` принимает только настройки сборки.
DEPLOY_SETTINGS = {"framework": None}


def load_env(path: Path = ROOT / ".env.real") -> None:
    if not path.exists():
        return
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, value = line.partition("=")
        os.environ.setdefault(key.strip(), value.strip().strip('"').strip("'"))


def stage() -> Path:
    """Копия продукта + адаптер + vercel.json (продукт не меняем)."""
    if STAGE.exists():
        shutil.rmtree(STAGE)
    STAGE.mkdir(parents=True)

    sys.path.insert(0, str(ROOT / "src"))
    from factory.services.deployer import Deployer

    files, skipped = Deployer(workdir_root=ROOT / "data/real/projects")._collect_files(PROJECT)
    for item in files:
        target = STAGE / item["file"]
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(item["data"], encoding="utf-8")

    (STAGE / "api").mkdir(exist_ok=True)
    (STAGE / "api/index.py").write_text(ADAPTER, encoding="utf-8")
    (STAGE / "vercel.json").write_text(json.dumps(VERCEL_JSON, indent=2), encoding="utf-8")
    print(f"staged: {len(files)} файлов, пропущено {len(skipped)}: {skipped[:4]}")
    return STAGE


def configure(token: str) -> None:
    """Снять пресет `fastapi` и защиту Vercel Authentication у проекта."""
    with httpx.Client(timeout=60.0) as client:
        resp = client.patch(
            f"{API}/v9/projects/{NAME}",
            headers={"Authorization": f"Bearer {token}"},
            json=PROJECT_SETTINGS,
        )
        if resp.status_code >= 400:
            print(f"PATCH project {NAME} -> HTTP {resp.status_code} {resp.text[:300]}")
            return
        data = resp.json()
        print(f"PATCH project {NAME}: framework={data.get('framework')} "
              f"ssoProtection={data.get('ssoProtection')}")


def deploy(token: str) -> tuple[str, str]:
    sys.path.insert(0, str(ROOT / "src"))
    from factory.services.deployer import Deployer

    files, skipped = Deployer(workdir_root=ROOT / "data/real/projects")._collect_files(STAGE)
    headers = {"Authorization": f"Bearer {token}"}
    started = time.time()
    with httpx.Client(timeout=90.0) as client:
        # Сеть до api.vercel.com рвётся (ConnectTimeout) — повторяем транспорт.
        resp = None
        for attempt in range(3):
            try:
                resp = client.post(
                    f"{API}/v13/deployments?skipAutoDetectionConfirmation=1",
                    headers=headers,
                    json={
                        "name": NAME,
                        "project": NAME,
                        "files": files,
                        "target": "production",
                        "projectSettings": DEPLOY_SETTINGS,
                        "meta": {"githubCommitMessage": "real-11 serverless probe"},
                    },
                )
                break
            except httpx.HTTPError as exc:
                print(f"  попытка {attempt + 1}: сеть — {type(exc).__name__}")
                time.sleep(5)
        if resp is None:
            return "", ""
        print(f"POST /v13/deployments -> HTTP {resp.status_code} "
              f"({time.time() - started:.1f} c), files={len(files)}, skipped={len(skipped)}")
        if resp.status_code >= 400:
            print("ответ:", resp.text[:600])
            return "", ""
        data = resp.json()
        dep_id = data.get("id", "")
        url = data.get("url", "")
        print(f"deployment id={dep_id} state={data.get('readyState')} url={url}")

        state = data.get("readyState", "")
        deadline = time.time() + 180
        while time.time() < deadline and state not in ("READY", "ERROR", "CANCELED"):
            time.sleep(10)
            check = client.get(f"{API}/v13/deployments/{dep_id}", headers=headers)
            info = check.json() if check.status_code < 400 else {}
            state = info.get("readyState", "")
            err = info.get("errorMessage") or info.get("errorCode") or ""
            print(f"  [{time.time() - started:.0f} c] {state} {err}")
            if state == "ERROR":
                print("  детали:", json.dumps(info, ensure_ascii=False)[:1500])
                break
    return url, state


def probe_url(url: str) -> None:
    """Проверяем и адрес деплоя, и прод-алиас проекта (`<name>.vercel.app`)."""
    bases: list[str] = []
    if url:
        bases.append(url if url.startswith("http") else f"https://{url}")
    bases.append(f"https://{NAME}.vercel.app")
    for base in bases:
        for path in ("/health", "/api/analytics/summary", "/api/payments/health"):
            try:
                resp = httpx.get(base + path, timeout=60.0, follow_redirects=True)
                body = resp.text[:500].replace("\n", " ")
                print(f"{base}{path} -> HTTP {resp.status_code} {body}")
            except httpx.HTTPError as exc:
                print(f"{base}{path} -> ошибка сети: {exc}")


def main() -> None:
    load_env()
    token = os.environ.get("FACTORY_VERCEL_TOKEN", "")
    print(f"FACTORY_VERCEL_TOKEN: {'есть' if token else 'НЕТ'} (len={len(token)})")
    if not token:
        return
    stage()
    configure(token)
    url, state = deploy(token)
    print(f"итог: state={state} url={url}")
    probe_url(url)
    LOG.write_text(f"state={state}\nurl={url}\n", encoding="utf-8")


if __name__ == "__main__":
    main()
