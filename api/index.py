"""Публичный демо-стенд фабрики на Vercel (L102).

Vercel запускает ASGI-приложение из `api/index.py` как serverless-функцию:
объект `app` отсюда импортирует рантайм. Здесь же задаётся **демо-профиль**
окружения — до импорта приложения, через `os.environ.setdefault(...)`, чтобы
стенд не зависел от панели настроек проекта и не тащил секреты:

* `FACTORY_LLM_BACKEND=mock` — стенд не тратит деньги и не требует ключей
  провайдеров (модель-заглушка детерминирована, забег воспроизводим);
* `FACTORY_ENV=dev` + `FACTORY_AUTO_APPROVE_GATES=true` — забег проходит
  целиком, иначе он честно встал бы на первом же гейте идеи; при этом
  `spend_approval`/`public_comm`/`hosting_upgrade` авто-одобрение не пробивает
  никогда — их просто некому подтвердить на публичном стенде;
* все файлы — в `/tmp/factory-demo`: на serverless диск только для чтения,
  а каталога `data/` в поставке нет.

Наружу ничего не уходит: почта, деплой продуктов и публикации требуют токенов,
которых на стенде нет.
"""

from __future__ import annotations

import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT / "src") not in sys.path:
    sys.path.insert(0, str(ROOT / "src"))

# Каталог, который на Vercel точно доступен на запись (для остальных — только чтение).
DEMO_ROOT = Path("/tmp/factory-demo")

DEMO_PATHS: dict[str, str] = {
    "FACTORY_CHECKPOINT_DB_PATH": "checkpoints.sqlite3",
    "FACTORY_WORKDIR_ROOT": "projects",
    "FACTORY_GATES_DIR": "gates",
    "FACTORY_BACKUP_DIR": "backups",
    "FACTORY_DEPLOY_DIR": "deploy",
    "FACTORY_NOTION_SNAPSHOT_DIR": "notion",
    "FACTORY_OPTOUT_PATH": "optout.json",
    "FACTORY_OUTREACH_SENT_PATH": "outreach_sent.json",
    "FACTORY_PUBLISH_EMAIL_ACCOUNTS_PATH": "mail_accounts.json",
    "FACTORY_CLICKS_PATH": "clicks.json",
    "FACTORY_ACCOUNTS_PATH": "accounts.json",
    "FACTORY_REFERRALS_PATH": "referrals.json",
    "FACTORY_BILLING_PATH": "billing.json",
    "FACTORY_PRODUCT_EVENTS_PATH": "product_events.jsonl",
    "FACTORY_RUN_EVENTS_PATH": "run_events.jsonl",
}

os.environ.setdefault("FACTORY_ENV", "dev")
os.environ.setdefault("FACTORY_LLM_BACKEND", "mock")
os.environ.setdefault("FACTORY_AUTO_APPROVE_GATES", "true")
os.environ.setdefault("FACTORY_MAX_PARALLEL_PROJECTS", "1")
# Публичный стенд без ключей: никаких внешних вызовов и почты.
os.environ.setdefault("FACTORY_REALITY_LIVE_SEARCH", "false")
for _key, _name in DEMO_PATHS.items():
    os.environ.setdefault(_key, str(DEMO_ROOT / _name))

from factory.web.app import app  # noqa: E402

__all__ = ["app"]
