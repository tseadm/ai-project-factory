# Техническая спецификация v1.0 — AI Project Factory

> **Статус документа.** Спецификация реконструирована из фактической реализации
> фундамента (Фазы 0–2 роадмапа) и синхронизирована с кодом в `src/factory/`.
> Разделы, помеченные «(раздел N)», соответствуют нумерации исходного ТЗ v1.0 и
> отражены в docstring-ах модулей. Документ описывает **реализованные гарантии**,
> а не намерения: каждое утверждение проверяется кодом и тестами (см. §14).

---

## 0. Обязательные гейты (фундаментальный инвариант)

Система спроектирована как **human-in-the-loop на трёх обязательных гейтах**:

| # | Гейт | Тип (`GateType`) | Что разблокирует |
|---|---|---|---|
| а | одобрение идеи | `IDEA_APPROVAL` (`idea_approval`) | `approve_idea` |
| б | одобрение денег / внешних интеграций | `SPEND_APPROVAL` (`spend_approval`) | `deploy_paid_hosting`, `enable_paid_provider`, `purchase_paid_llm`, `create_payment_entity`, `pay_invoice` |
| в | одобрение публичных коммуникаций | `PUBLIC_COMMUNICATION` (`public_comm`) | `publish:<platform>` |

Дополнительные операционные гейты: `HOSTING_UPGRADE` (перевод на платный хостинг,
раздел 6.1), `KILL_CONTINUE` (решение continue/kill по ежедневному отчёту, раздел 8.3),
`HUMAN_ESCALATION` (лимит попыток QA, раздел 5.1).

**Гарантия уровня кода.** Это не «договорённость» с LLM-агентами. Единственная точка
enforcement — [`GateRegistry.require()`](src/factory/services/permissions.py:117) и
[`GateRegistry.require_spend()`](src/factory/services/permissions.py:132), которые
бросают `PermissionDenied` (наследник `PermissionError`) при `status != APPROVED`,
истёкшем гейте или отсутствии действия в `gate.unlocks`. Публикация контента вызывает
[`gate.ensure_approved("publish:<platform>")`](src/factory/agents/growth.py:86).

---

## 1. Назначение и границы

Мультиагентная фабрика: собирает сигналы рынка → генерирует и ранжирует идеи →
планирует задачи → исполняет код → прогоняет CI/QA → деплоит на free-tier →
готовит маркетинговый комплект → формирует ежедневный отчёт. Владелец человека
принимает решения только на гейтах.

Границы v1.0: бюджеты LLM — free-tier провайдеров; хостинг — бесплатные тарифы;
платные действия физически невозможны без `SPEND_APPROVAL`.

## 2. Архитектура

```
src/factory/
├── domain/     # Pydantic-модели: Idea, Task/TaskGraph, ProjectState, Gate, Provider, LLM
├── llm/        # LLMClient: мультипровайдер + mock; строгий JSON; учёт расхода
├── services/   # GateRegistry, BudgetRouter, RealityFilter, Deployer, GitService,
│               #   Notifier, NotionClient, SignalSources
├── agents/     # Ideation (Idea Scout), Planner (Planning Council), Executor,
│               #   QA (QA Council), Growth
├── graph/      # LangGraph: state.py (FactoryState + reducers), nodes.py, builder.py
├── web/        # FastAPI REST + SPA-дашборд (static/index.html)
├── config.py   # pydantic-settings, префикс FACTORY_
└── cli.py      # Typer CLI (entry point `factory`)
```

Слой `domain` не зависит от `services`/`graph`; `graph` собирает зависимости через
`GraphDeps` (LLM-клиент, реестр гейтов, Notion, notifier, workdir root) — это позволяет
прогонять граф на mock-бэкенде без сети.

## 3. Граф потока (LangGraph, checkpointing)

Узлы: `ideation → planning → execution ⟲ → qa → ops → growth → reporting → END`.

| Узел | Ответственность |
|---|---|
| [`ideation_node`](src/factory/graph/nodes.py:71) | несколько LLM параллельно → шорт-лист → `RealityFilter` |
| [`planning_node`](src/factory/graph/nodes.py:136) | граф задач (строгий JSON) + синхронизация в Notion |
| [`execution_node`](src/factory/graph/nodes.py:173) | задача за задачей: Budget Router → исполнитель → commit + `state.json` |
| [`qa_node`](src/factory/graph/nodes.py:246) | CI-прогон + LLM-совет при красных тестах (до `max_task_retries`) |
| [`ops_node`](src/factory/graph/nodes.py:299) | деплой на free-tier; порог трафика → гейт `HOSTING_UPGRADE` |
| [`growth_node`](src/factory/graph/nodes.py:336) | черновики контента и маркетинг-комплект (безопасно, без публикации) |
| [`reporting_node`](src/factory/graph/nodes.py:358) | детерминированные метрики → LLM-интерпретация → отчёт + гейт `KILL_CONTINUE` |

Переходы: `ideation` — условный ([`_route_after_ideation`](src/factory/graph/builder.py:145):
без одобренной идеи → `END`, иначе `planning`); `execution` — цикл
([`_route_after_execution`](src/factory/graph/builder.py:158): есть готовые задачи → снова
`execution`, иначе `qa`, с предохранителями).

**Persisted checkpointing**: `langgraph` + `SqliteSaver` по
`FACTORY_CHECKPOINT_DB_PATH`; возобновление — `graph.run(thread_id)` с тем же `thread_id`.
`audit_log` в состоянии накапливается через reducer
[`append_audit`](src/factory/graph/state.py:61). Гарантия: падение процесса не теряет
прогресс и не «дорисовывает» его — состояние восстанавливается с последнего узла.

## 4. Домен

### 4.1 Идея (`domain/idea.py`)
`Idea`: `idea_id`, `title`, `description`, `target_market`,
`revenue_estimate_monthly_usd{low,mid,high}`, `effort_estimate_days`,
`competition_score`, `confidence`, `source_signals[]`, `created_at`,
`requires_legal_review`, `legal_reason`, `dedup_matches[]`, `source_agent`.
Ранжирование — детерминированное (не LLM): оценка по выручке/усилиям/конкуренции/уверенности.

### 4.2 Задачи (`domain/task.py`)
`TaskGraph` — DAG с проверкой ацикличности; `Task` содержит `task_id`, описание,
критерии приёмки и зависимости.

### 4.3 `state.json` — единый источник правды (раздел 4.4)
Формат задан [`ProjectState`](src/factory/domain/state.py:29):

```json
{
  "project_id": "my-product",
  "last_updated": "2026-09-17T08:07:12+00:00",
  "tasks": {
    "T1": {"status": "done", "test_result": "pass", "commit": "abc1234",
           "notes": "", "error_log": "", "updated_at": "..."}
  },
  "overall_progress_pct": 100.0
}
```

`status ∈ {pending, assigned, in_progress, done, failed, blocked}`,
`test_result ∈ {pass, fail, skip, ""}`; `overall_progress_pct` = доля `done`, 0..100.
README проекта — человекочитаемая проекция этого файла; агенты читают `state.json`.

### 4.4 Гейт (`domain/gate.py`)
`Gate`: `gate_id`, `gate_type`, `project_id`, `description`, `created_at`,
`expires_at`, `status`, `context` (данные для решения владельца), `decision`
(`gate_id`, `decision`, `decided_by`, `comment`, `decided_at`), `unlocks[]`.
`GateStatus ∈ {pending, approved, rejected, expired}`.
`gate_id` = `gate-<project>-<HHMMSS>-<uuid6>`: суффикс обязателен, иначе два гейта
одного проекта, созданные в одну секунду, перезаписывали бы файл друг друга и
решение владельца относилось бы не к тому гейту. `GateRegistry.create()` дополнительно
не перезаписывает существующий файл (при коллизии ID выдаёт новый).
Хранилище: `data/gates/<gate_id>.json` (persisted; в multi-tenant версии — БД с изоляцией).

### 4.5 Enforcement гейтов (fail-closed)
Единственная точка проверки — [`GateRegistry.require()`](src/factory/services/permissions.py). Перед защищённым действием проверяются три условия; нарушение любого — `PermissionDenied`, а не молчаливый пропуск:

1. **класс действия ↔ тип гейта.** Класс определяется явным реестром `SPEND_ACTIONS`
   (5 базовых действий) плюс эвристикой по имени: `paid`, `pay`, `purchase`, `payment`,
   `billing`, `invoice`, `charge`, `subscribe`/`subscription`, `spend`, `top_up`, `buy`
   как отдельные токены имени. Денежное действие требует `SPEND_APPROVAL`, публичное
   (`publish:*`, `publish_*`, `post_public_*`, `send_to_customer`, `reply_customer`,
   `dm_customer`) — `PUBLIC_COMMUNICATION`. Так закрывается обход «взяли одобренный
   гейт идеи и дописали действие в `unlocks`»: незарегистрированная платная
   интеграция (`deploy_paid_postgres`) блокируется автоматически.
2. **статус** — гейт `APPROVED` и не истёк.
3. **`unlocks`** — действие входит в список, разрешённый этим гейтом.

Безопасные префиксы (`read_`, `list_`, `get_`, `show_`, `display_`, `draft_`,
`preview_`, `quote_`, `estimate_`, `calculate_`, `dry_run_`) тратами не считаются —
чтение счёта или черновик договора не требует `SPEND_APPROVAL`.
Неизвестное действие отклоняется fail-closed: новые платные интеграции регистрируются
через `FACTORY_SPEND_ACTIONS_EXTRA` (CSV) либо добавлением в `SPEND_ACTIONS`.
Отказы и разрешения пишутся в аудит (`gate.denied` / `gate.allowed`).

**Авто-одобрение не пробивает обязательные гейты.** `HUMAN_ONLY_GATES` =
{`SPEND_APPROVAL`, `PUBLIC_COMMUNICATION`, `HOSTING_UPGRADE`}: при
`FACTORY_AUTO_APPROVE_GATES=true` они всё равно создаются `pending`
(в аудите — `gate.auto_approve_skipped`). Авто-одобрение остаётся применимым к
`IDEA_APPROVAL` / `KILL_CONTINUE` / `HUMAN_ESCALATION` для демо и тестов.
При `FACTORY_ENV=prod` включение флага отвергается валидатором конфигурации
(осознанный обход — `FACTORY_ALLOW_AUTO_APPROVE_IN_PROD=true`).

## 5. LLM-слой

[`LLMClient`](src/factory/llm/client.py:43) — единая точка доступа, провайдеры:
`ollama`, `openrouter`, `gemini`, `claude`, `gpt`, `grok`, `deepseek`, `kimi`
(`ProviderConfig`: `base_url`, `api_key`, `model`, `tier`, `cost_per_1m_input_usd`,
free-tier лимиты запросов/токенов).

- `FACTORY_LLM_BACKEND=mock` — детерминированные заглушки, ноль сетевых вызовов
  (значения по умолчанию для тестов и демо).
- `FACTORY_LLM_BACKEND=real` — провайдер включён, только если задан `api_key`.
- [`chat()`](src/factory/llm/client.py:149) — свободный текст;
  [`complete_json()`](src/factory/llm/client.py:172) — строгий структурированный вывод:
  Pydantic-схема, отбрасывание лишних полей (`extra="forbid"`), обрезка строк по
  `max_length`, устойчивый [`_extract_json()`](src/factory/llm/client.py:521), повторные
  попытки с feedback (до `max_retries`).
- Ошибки не проглатываются: `LLMError` (таймаут/rate-limit/некорректный ответ) и
  `StructuredOutputError` (невалидная схема) — вызывающий код обязан обработать.
- Учёт расхода: `usage`/`cost_usd` по каждому вызову, агрегат `spend_today_usd()`.

## 6. Budget Router (квоты free-tier)

[`services/budget_router.py`](src/factory/services/budget_router.py): выбирает провайдера
по приоритету tier → доступным дневным квотам → стоимости. Исчерпание free-tier квот
не приводит к молчаливому переходу на платный вызов: требуется `SPEND_APPROVAL`
(protected-действие `enable_paid_provider`/`purchase_paid_llm`).
Дневной лимит `FACTORY_DAILY_LLM_SPEND_LIMIT_USD` (по умолчанию 5.0) — при превышении
создаётся гейт `SPEND_APPROVAL`.

## 7. Фильтр реальности и дедупликация

[`services/reality_filter.py`](src/factory/services/reality_filter.py): нормализация
названий/описаний, сравнение с уже сгенерированными идеями (порог
`FACTORY_DUP_THRESHOLD`, по умолчанию 20), пометка регулируемых сфер
(`requires_legal_review=true`, `legal_reason`) и заполнение `dedup_matches[]`.
Детерминированный компонент — LLM здесь не решает.

## 8. Веб-слой

FastAPI ([`web/app.py`](src/factory/web/app.py)) + SPA
([`web/static/index.html`](src/factory/web/static/index.html)), тёмная тема, без сборки.

| Метод | Путь | Назначение |
|---|---|---|
| GET | `/api/health` | статус, backend, режим гейтов |
| GET | `/api/config` | публичная часть настроек (без секретов) |
| GET | `/api/threads` | список потоков + сводка |
| GET | `/api/threads/{id}` | полное состояние потока (задачи, файлы, идеи, отчёт, аудит) |
| POST | `/api/threads/run` | запуск нового потока |
| POST | `/api/threads/resume` | продолжение потока после решения гейта |
| GET | `/api/gates` | список гейтов (фильтры `project_id`, `status`) |
| GET | `/api/gates/{id}` | один гейт |
| POST | `/api/gates/{id}/decide` | approve/reject с комментарием |
| GET | `/api/signals` | свежие сигналы (Hacker News / GitHub / Product Hunt) |
| POST | `/api/deploy` | деплой проекта (dry-run без токена) |
| GET | `/api/marketing/{project}` | маркетинговый комплект |
| GET | `/`, `/favicon.ico` | SPA и иконка |

Вкладки дашборда: **Потоки / Гейты / Сигналы / Конфигурация**. Веб-слой — только
транспорт: решения гейтов уходят в [`GateRegistry.decide()`](src/factory/services/permissions.py),
то есть human-in-the-loop сохраняется на уровне кода. Swagger — `/docs`.

**Инвариант безопасности SPA.** Любой текст из API, попадающий в `innerHTML`
(включая значения внутри `onclick`-атрибутов), обязан проходить через `esc()`
(экранирует `& < > " '`). Примечание для правки `index.html`: строковые литералы
HTML-сущностей в исходнике недопустимы — сборочные/редактирующие цепочки,
прогоняющие файл через HTML-декодирование, превратят `"` в `"` и сломают скрипт
(инцидент 2026-09-17: `missing ) after argument list`). Поэтому в
[`esc()`](src/factory/web/static/index.html:220) символ `&` берётся из
`String.fromCharCode(38)`.

## 9. CLI

| Команда | Назначение |
|---|---|
| `factory run --thread X` | новый поток (стоп на гейтах) |
| `factory resume --thread X` | продолжить после решения гейта (тот же чекпоинт) |
| `factory status --thread X` | фаза, прогресс, открытые гейты |
| `factory gate list [--project P]` | все гейты |
| `factory gate decide ID --approve/--reject [--comment C]` | решение владельца |
| `factory listen --thread X` | интерактивный режим решений в консоли |
| `factory demo` | полный прогон (требует `FACTORY_AUTO_APPROVE_GATES=true`) |
| `factory web [--host --port]` | веб-дашборд, по умолчанию `127.0.0.1:8000` |
| `factory signals [-l N]` | сбор сигналов (диагностика сети) |
| `factory deploy PROJECT` | деплой проекта (dry-run без токена) |

## 10. Конфигурация

Префикс `FACTORY_`, источник — `.env` (шаблон [`.env.example`](.env.example)).

| Переменная | По умолчанию | Смысл |
|---|---|---|
| `FACTORY_ENV` | `dev` | окружение |
| `FACTORY_LLM_BACKEND` | `mock` | `mock` \| `real` |
| `FACTORY_AUTO_APPROVE_GATES` | `false` | ⚠ авто-одобрение — только dev/demo; запрещено при `env=prod`; не действует на `SPEND_APPROVAL` / `PUBLIC_COMMUNICATION` / `HOSTING_UPGRADE` |
| `FACTORY_ALLOW_AUTO_APPROVE_IN_PROD` | `false` | осознанный обход запрета авто-одобрения при `env=prod` |
| `FACTORY_SPEND_ACTIONS_EXTRA` | — | CSV новых денежных действий (регистрация без правки кода) |
| `FACTORY_CHECKPOINT_DB_PATH` | `./data/checkpoints.sqlite3` | чекпоинты LangGraph |
| `FACTORY_WORKDIR_ROOT` | `./data/projects` | рабочие каталоги проектов |
| `FACTORY_MAX_PARALLEL_PROJECTS` | `2` | ограничитель нагрузки |
| `FACTORY_MAX_TASK_RETRIES` | `3` | попытки QA до `HUMAN_ESCALATION` |
| `FACTORY_DEFAULT_GATE_TIMEOUT_HOURS` | `72` | срок жизни гейта |
| `FACTORY_DAILY_LLM_SPEND_LIMIT_USD` | `5.0` | порог гейта `SPEND_APPROVAL` |
| `FACTORY_TRAFFIC_UPGRADE_THRESHOLD_DAILY_USERS` | `50` | порог `HOSTING_UPGRADE` |
| `FACTORY_DUP_THRESHOLD` | `20` | порог дедупликации идей |
| `FACTORY_PRODUCTHUNT_TOKEN`, `FACTORY_NETLIFY_TOKEN`, `FACTORY_VERCEL_TOKEN` | — | внешние интеграции (пусто = dry-run) |
| `FACTORY_NOTION__*`, `FACTORY_TELEGRAM__*` | — | Notion (snapshot-режим), уведомления |
| `FACTORY_<PROVIDER>__BASE_URL / API_KEY / MODEL / TIER / ENABLED` | — | провайдеры LLM |

Секреты (`.env`) в git не попадают; `.gitignore` исключает `.env`, `.venv/`, `data/`.

## 11. Данные на диске

```
data/
├── checkpoints.sqlite3     # состояние потоков (LangGraph)
├── gates/<gate_id>.json    # гейты (persisted, аудит-трейл решения)
└── projects/<project_id>/  # код проекта, README-проекция, state.json
```
Логи и аудит — через [`logging_setup.audit_json()`](src/factory/logging_setup.py).

## 12. Дорожная карта

- [x] **Фаза 0** — LangGraph + checkpointing, гейты, Notion (snapshot)
- [x] **Фаза 1** — Idea Scout (строгий JSON), дедупликация, Planning Council
- [x] **Фаза 2 (фундамент)** — Budget Router, исполнители с `state.json`, QA-совет, веб-дашборд
- [ ] **Фаза 3** — реальный хостинг, агрегатор метрик, ежедневные отчёты по расписанию
- [ ] **Фаза 4** — Growth-слой: публикация через `PUBLIC_COMMUNICATION`

## 13. Эксплуатация и проверка

```bash
python -m venv .venv && source .venv/bin/activate
pip install -e ".[dev]"

pytest                                   # 106 тестов (включая tests/test_gate_enforcement.py)
FACTORY_AUTO_APPROVE_GATES=true factory demo   # сквозной прогон на mock
factory web                              # дашборд: http://127.0.0.1:8000
```

Минимальная проверка реального LLM-канала (один дешёвый вызов):
`LLMClient(get_settings()).chat([{"role": "user", "content": "Reply: OK"}], provider="deepseek")`.

## 14. Тестовое покрытие

`pytest` — 73 passed. Покрыто: валидация моделей и ранжирование, DAG-проверка задач,
блокировка protected-действий гейтами, Budget Router (исчерпание квот, эскалация),
фильтр реальности (дубли, регулируемые сферы), mock-LLM (строгий JSON),
веб-слой (`tests/test_web.py`: health, потоки, гейты, сигналы, деплой, статика),
git-патчи (`tests/test_git_patch.py`).

## Приложение A. Трассировка «раздел ТЗ → модуль»

| Раздел | Реализация |
|---|---|
| 0 (гейты) | [`domain/gate.py`](src/factory/domain/gate.py), [`services/permissions.py`](src/factory/services/permissions.py) |
| 2.1 / 3.1 (строгий JSON агентов) | [`llm/client.py::complete_json`](src/factory/llm/client.py:172), `domain/*` |
| 4.4 (`state.json`) | [`domain/state.py`](src/factory/domain/state.py) |
| 5.1 (лимит попыток QA) | [`graph/nodes.py::qa_node`](src/factory/graph/nodes.py:246), гейт `HUMAN_ESCALATION` |
| 6.1 (порог трафика) | [`graph/nodes.py::ops_node`](src/factory/graph/nodes.py:299), гейт `HOSTING_UPGRADE` |
| 8.3 (continue/kill) | [`graph/nodes.py::reporting_node`](src/factory/graph/nodes.py:358), гейт `KILL_CONTINUE` |
