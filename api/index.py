"""Публичный демо-стенд фабрики на Vercel (L102).

Vercel запускает ASGI-приложение из `api/index.py` как serverless-функцию:
объект `app` отсюда импортирует рантайм. Здесь же задаётся **демо-профиль**
окружения — до импорта приложения, через `os.environ.setdefault(...)`. Это
именно `setdefault`: любой `FACTORY_*`, положенный в секреты проекта Vercel,
сильнее значения по умолчанию, и в коде ключей провайдеров нет.

* `FACTORY_LLM_BACKEND=mock` по умолчанию — без ключей провайдеров стенд не
  тратит деньги и воспроизводим (модель-заглушка детерминирована). Настоящие
  ключи (deepseek/openrouter) кладутся секретами Vercel и включают `real`;
* `FACTORY_PUBLIC_DEMO=true` — анонимному посетителю стенда запросы разрешены,
  но модель для него принудительно `mock` (см. `public_demo_settings` в
  `factory/web/app.py`): прохожий не жжёт деньги владельца. Ключ тенанта
  (`X-Tenant-Id` + `Authorization: Bearer`) возвращает настоящую модель, и
  `FACTORY_REQUIRE_API_KEY=true` + `FACTORY_TENANT_API_KEYS` его проверяют;
* `FACTORY_ENV=dev` + `FACTORY_AUTO_APPROVE_GATES=true` — забег проходит
  целиком, иначе он честно встал бы на первом же гейте идеи; при этом
  `spend_approval`/`public_comm`/`hosting_upgrade` авто-одобрение не пробивает
  никогда — их подтверждает владелец ключом (`POST /api/gates/{id}/decide`);
* все файлы — в `/tmp/factory-demo`: на serverless диск только для чтения,
  а каталога `data/` в поставке нет. Оттуда же и `FACTORY_TENANTS_ROOT`:
  хранилища тенантов по умолчанию уезжают в `data/tenants/<slug>`, что на
  serverless было бы отказом на `mkdir`;
* `FACTORY_MAX_PARALLEL_PROJECTS=16` — потолок поднят намеренно. Демо-забег
  останавливается на `awaiting_release` (гейт `public_comm` человеку никто не
  подтвердит) и слот не освобождает, поэтому потолок 1/1 делал стенд
  одноразовым: второй запуск в том же контейнере получал 429 «потолок
  параллельных проектов процесса» — проверено живым деплоем. Сам потолок
  обнулить нельзя (`max_parallel_projects: ge=1`), а 16 хватает на демо.

Наружу ничего не уходит само: почта, деплой продуктов и публикации требуют
токенов (секреты Vercel) и подтверждения гейта `public_comm` человеком.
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
# Аноним — только mock-LLM (лимит и бесплатно), ключ тенанта — настоящая модель.
os.environ.setdefault("FACTORY_PUBLIC_DEMO", "true")
# L105: база журналов на стенде есть (Postgres), а воркера `factory worker` тут
# быть не может — без выключателя забег ложился бы в `factory_runs` и ждал его
# вечно (клиент нажал «старт» и не получил ничего). Очередь снята: забег
# поднимает поток функции, как до L75. Секрет Vercel сильнее setdefault.
os.environ.setdefault("FACTORY_RUN_QUEUE", "false")
# Хранилища тенантов по умолчанию уезжают в data/tenants/<slug> (L29) — на
# serverless это read-only каталог функции, поэтому уводим их в тот же /tmp.
os.environ.setdefault("FACTORY_TENANTS_ROOT", str(DEMO_ROOT / "tenants"))
# Не 1: демо-поток встаёт на `awaiting_release` и слот не отдаёт, поэтому лимит
# 1/1 делал стенд одноразовым (второй запуск в контейнере — 429). Обнулить
# потолок нельзя (`max_parallel_projects: ge=1`), 16 на демо хватает.
os.environ.setdefault("FACTORY_MAX_PARALLEL_PROJECTS", "16")
# Публичный стенд без ключей: никаких внешних вызовов и почты.
os.environ.setdefault("FACTORY_REALITY_LIVE_SEARCH", "false")
for _key, _name in DEMO_PATHS.items():
    os.environ.setdefault(_key, str(DEMO_ROOT / _name))

from factory.web.app import app  # noqa: E402

__all__ = ["app"]
