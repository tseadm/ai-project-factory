# AI Project Factory

Мультиагентная система автономной генерации, разработки и вывода на рынок цифровых продуктов.

Реализация [технической спецификации v1.0](SPEC.md) — фундамент (Фазы 0–2 роадмапа).
Спецификация в репозитории является реконструкцией исходного ТЗ v1.0, синхронизированной
с кодом (каждое утверждение проверяемо через `src/factory/` и `pytest`).

## Ключевые принципы (из спецификации)

1. **Human-in-the-loop на трёх обязательных гейтах** — идея / деньги / публичные коммуникации — закреплён на уровне кода через `GateRegistry` (см. `services/permissions.py`). Без одобренного гейта агент получает `PermissionDenied`; «договориться» с LLM нельзя.
2. **Persisted checkpointing** — LangGraph + SQLite: при падении процесс возобновляется с последнего успешного узла, а не с нуля.
3. **state.json — единый источник правды** для всех агентов; README генерируется как его проекция.
4. **Детерминированные компоненты отделены от LLM**: Budget Router (квоты free-tier), фильтр реальности/дедупликация, CI-прогоны, гейты.
5. **LLM обязаны возвращать строгий JSON** (Pydantic-схемы), ошибки валидации — `StructuredOutputError`, не молчаливый сбой.

## Структура

```
src/factory/
├── domain/          # Pydantic-модели (Idea, TaskGraph, ProjectState, Gate, Provider)
├── llm/             # LLM-клиент: мультипровайдер + mock-режим
├── services/        # BudgetRouter, RealityFilter, GateRegistry, Notion, Notifier, Git
├── agents/          # IdeaScout, PlanningCouncil, TaskExecutor, QACouncil, Growth/Report
├── graph/           # LangGraph: state.py, nodes.py, builder.py (checkpointing)
├── web/             # FastAPI REST API + SPA-дашборд (factory web)
├── config.py        # pydantic-settings (префикс FACTORY_)
└── cli.py           # Typer CLI
```

## Быстрый старт

```bash
python -m venv .venv && source .venv/bin/activate
pip install -e ".[dev]"

# демо-прогон всего графа с авто-одобрением гейтов (только для демо!)
FACTORY_AUTO_APPROVE_GATES=true factory demo

# обычный запуск: граф остановится на гейте идеи
factory run --thread my-first-project
factory gate list
factory gate decide <gate_id> --approve "Берём в работу"
factory resume --thread my-first-project
```

### Команды CLI

| Команда | Назначение |
|---|---|
| `factory run --thread X` | новый поток (ideation → … → reporting), стоп на гейтах |
| `factory resume --thread X` | продолжить после решения гейта (тот же чекпоинт) |
| `factory status --thread X` | фаза, прогресс, открытые гейты |
| `factory gate list` | все гейты |
| `factory gate decide ID --approve/--reject` | решение владельца |
| `factory listen --thread X` | интерактивный режим: решения гейтов в консоли |
| `factory demo` | полный прогон (нужен `FACTORY_AUTO_APPROVE_GATES=true`) |
| `factory web` | веб-дашборд (FastAPI + SPA) на `http://127.0.0.1:8000` |

## Конфигурация

Скопируйте `.env.example` → `.env`. Основные переменные:

| Переменная | По умолчанию | Описание |
|---|---|---|
| `FACTORY_LLM_BACKEND` | `mock` | `mock` (заглушки, без ключей) или `real` |
| `FACTORY_AUTO_APPROVE_GATES` | `false` | ⚠ только для dev/demo; при `FACTORY_ENV=prod` — ошибка запуска |
| `FACTORY_ALLOW_AUTO_APPROVE_IN_PROD` | `false` | осознанный обход запрета выше (только демо под наблюдением) |
| `FACTORY_SPEND_ACTIONS_EXTRA` | — | CSV имён новых денежных действий (регистрация без правки кода) |
| `FACTORY_CHECKPOINT_DB_PATH` | `data/checkpoints.sqlite3` | чекпоинты LangGraph |
| `FACTORY_MAX_PARALLEL_PROJECTS` | `2` | bottleneck — квоты free-tier и внимание владельца |
| `FACTORY_DAILY_LLM_SPEND_LIMIT_USD` | `5.0` | превышение → гейт SPEND_APPROVAL |
| `FACTORY_<PROVIDER>__*` | — | ключи/модели провайдеров (Ollama, OpenRouter, Gemini, …) |

## Гейты (human-in-the-loop)

Типы гейтов из раздела 0 спецификации:

| Гейт | Когда | Что разблокирует |
|---|---|---|
| `IDEA_APPROVAL` | после шорт-листа идей | `approve_idea` |
| `SPEND_APPROVAL` | платная LLM сверх лимита / платный хостинг | `deploy_paid_hosting`, `enable_paid_provider`, … |
| `PUBLIC_COMMUNICATION` | публикация контента/ответов клиентам | `publish:*` |
| `HOSTING_UPGRADE` | порог трафика (раздел 6.1) | `deploy_paid_hosting` |
| `KILL_CONTINUE` | ежедневный отчёт (раздел 8.3) | `continue_project` |
| `HUMAN_ESCALATION` | лимит попыток QA (раздел 5.1) | `manual_fix` |

Каждый гейт пишется в `data/gates/<id>.json` (persisted; `gate_id` содержит uuid-суффикс, поэтому гейты одного проекта, созданные в одну секунду, не затирают друг друга). Решение — только через `factory gate decide` или API `GateRegistry.decide`.

Единственная точка enforcement — [`GateRegistry.require()`](src/factory/services/permissions.py:189). Проверяются **три** условия, нарушение любого → `PermissionDenied`:

1. **класс действия ↔ тип гейта.** Денежные действия (реестр `SPEND_ACTIONS` + эвристика по имени: `*paid*`, `*pay*`, `*purchase*`, `*invoice*`, `*billing*`, `*charge*`, `*subscribe*`, `*top_up*`) требуют одобренного `SPEND_APPROVAL`; публикации (`publish:*`, `reply_customer*`, `dm_customer*`) — одобренного `PUBLIC_COMMUNICATION`. Одобренный гейт идеи **не** разблокирует трату, даже если действие добавлено в его `unlocks`.
2. **статус.** Гейт `APPROVED` и не истёк.
3. **`unlocks`.** Действие входит в список разрешённых гейтом.

Чтение и черновики (`read_*`, `list_*`, `draft_*`, `preview_*`, `estimate_*`) тратами не считаются. Действие, не распознанное ни реестром, ни эвристикой, отклоняется fail-closed — новая платная интеграция регистрируется в `FACTORY_SPEND_ACTIONS_EXTRA`, а не проходит «по умолчанию». Каждый отказ пишется в аудит (`gate.denied`).

**Авто-одобрение** (`FACTORY_AUTO_APPROVE_GATES=true`) не пробивает обязательные гейты раздела 0: `SPEND_APPROVAL`, `PUBLIC_COMMUNICATION` и `HOSTING_UPGRADE` всегда остаются `pending` до решения владельца (в аудите — `gate.auto_approve_skipped`). При `FACTORY_ENV=prod` флаг не проходит валидацию конфигурации.

## Веб-интерфейс

Веб-дашборд — FastAPI REST API + одностраничное приложение (тёмная тема) поверх того же `FactoryGraph`. Гейты решаются прямо в браузере (human-in-the-loop сохраняется на уровне кода — веб-слой лишь вызывает `GateRegistry.decide`).

```bash
factory web --host 127.0.0.1 --port 8000
# → http://127.0.0.1:8000
```

Возможности:

| Вкладка | Что можно делать |
|---|---|
| Потоки | запуск нового потока, resume, детали (задачи, файлы, идеи, отчёт, аудит-лог), деплой |
| Гейты | список всех гейтов, approve/reject с комментарием |
| Сигналы | свежие тренды Hacker News / GitHub / Product Hunt |
| Конфигурация | публичная часть настроек (без секретов) |

REST API: `/api/health`, `/api/config`, `/api/threads`, `/api/threads/<id>`, `/api/threads/run`, `/api/threads/resume`, `/api/gates`, `/api/gates/<id>/decide`, `/api/signals`, `/api/deploy`, `/api/marketing/<project>`. Интерактивная документация — `/docs` (Swagger UI).

## Тесты

```bash
pytest
```

Покрыто: модели (валидация, ранжирование, DAG-проверка), гейты (блокировка protected-действий), Budget Router (исчерпание квот, эскалация), фильтр реальности (дубли, регулируемые сферы), mock-LLM (строгий JSON), веб-слой (health, потоки, гейты, сигналы, деплой, статика).

## Дорожная карта (из спецификации)

- [x] **Фаза 0** — LangGraph + checkpointing, Notion-интеграция (snapshot-режим), гейты
- [x] **Фаза 1** — Idea Scout (JSON), дедупликация, Planning Council (граф задач)
- [x] **Фаза 2 (фундамент)** — Budget Router, исполнители с `state.json`, QA-совет
- [ ] Фаза 3 — реальный хостинг, агрегатор метрик, ежедневные отчёты
- [ ] Фаза 4 — Growth-слой (публикация через гейт)
- [ ] Фаза 5 — multi-tenant SaaS (после 2–3 успешных проектов)

## Безопасность

- Секреты — только в environment/secrets manager; LLM-агенты не имеют к ним доступа (спецификация 6.3).
- Аудит-трейл: каждое protected-действие пишет `AUDIT`-запись (для multi-tenant раздела 10.2).
- Автономная система никогда сама не вводит платёжные данные (раздел 6.1).
