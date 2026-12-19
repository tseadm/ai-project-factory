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
├── domain/     # Pydantic-модели: Idea, MarketAnalysis, FeedbackReport, StrategyReport,
│               #   Task/TaskGraph, ProjectState, Gate, Provider, LLM
├── llm/        # LLMClient: мультипровайдер + mock; строгий JSON; учёт расхода
├── services/   # GateRegistry, BudgetRouter, RealityFilter, Deployer, GitService,
│               #   Notifier, NotionClient, SignalSources, FeedbackStore,
│               #   StrategyStore, swarm (детерминированная агрегация)
├── agents/     # Ideation (Idea Scout), MarketAnalyst, Design, Planner,
│               #   Executor, QA (QA Council), Verifier, Growth, FeedbackAnalyst,
│               #   StrategyAgent
├── graph/      # LangGraph: state.py (FactoryState + reducers), nodes.py, builder.py
├── web/        # FastAPI REST + SPA-дашборд (static/index.html)
├── config.py   # pydantic-settings, префикс FACTORY_
└── cli.py      # Typer CLI (entry point `factory`)
```

Слой `domain` не зависит от `services`/`graph`; `graph` собирает зависимости через
`GraphDeps` (LLM-клиент, реестр гейтов, Notion, notifier, workdir root) — это позволяет
прогонять граф на mock-бэкенде без сети.

## 3. Граф потока (LangGraph, checkpointing)

Узлы: `ideation → pitch → design → planning → execution ⟲ → qa → verification ⟲ → ops →
growth → publish → reporting → feedback ⟲ → strategy → END`. Гейты останавливают поток:
`idea_approval` после `ideation` (перед `pitch`), `design_approval` после `design` (если включён),
`spend_approval` при блокировке бюджета, `public_comm` перед `publish`,
`product_change` перед изменениями продукта по обратной связи.

| Узел | Ответственность |
|---|---|
| [`ideation_node`](src/factory/graph/nodes.py:71) | несколько LLM параллельно (разные «линзы», дедуп по title, `BudgetRouter` на квоты) → шорт-лист → живой `RealityFilter` → рой `MarketAnalyst` (ансамбль + медианная агрегация + Blue Ocean/ERRC-приоритет) |
| [`pitch_node`](src/factory/graph/nodes.py:306) | `PitchAgent` → `pitch.json` + `pitch.md`: рвы, издержки, аудитория, `market size`, фазы pre_seed..C, запрос денег; при сбое LLM — детерминированный deck из `Idea.niche` |
| [`planning_node`](src/factory/graph/nodes.py:136) | граф задач (строгий JSON) + синхронизация в Notion |
| [`execution_node`](src/factory/graph/nodes.py:173) | задача за задачей: Budget Router → исполнитель → commit + `state.json` |
| [`qa_node`](src/factory/graph/nodes.py:246) | CI-прогон; при красных тестах — **турнир патчей**: до `FACTORY_SWARM_QA_CANDIDATES` кандидатов, победитель определяется прогоном тестов (до `max_task_retries`) |
| `verification_node` | независимая проверка; при рое — **кворум** до `FACTORY_SWARM_VERIFIER_AGENTS`, finding принимается большинством; провал → `execution`, исчерпание попыток → `HUMAN_ESCALATION` |
| [`ops_node`](src/factory/graph/nodes.py:299) | деплой на free-tier; порог трафика → гейт `HOSTING_UPGRADE` |
| [`growth_node`](src/factory/graph/nodes.py:336) | черновики контента и маркетинг-комплект (безопасно, без публикации) |
| [`reporting_node`](src/factory/graph/nodes.py:358) | детерминированные метрики → LLM-интерпретация → отчёт + гейт `KILL_CONTINUE` |
| `feedback_node` | отзывы из `feedback.jsonl` → вердикты гипотез → предложения изменений → гейт `PRODUCT_CHANGE`; после APPROVED изменения добавляются задачами и поток возвращается в `execution` (лимит `FACTORY_FEEDBACK_MAX_CYCLES`) |
| `strategy_node` | пересчёт стратегии: KPI, A/B-эксперименты, решение `scale/iterate/pivot/stop` по реальным метрикам, фидбеку и market score; снимок в `strategy.json` + `strategy_history.jsonl` |

Переходы: `ideation` — условный ([`_route_after_ideation`](src/factory/graph/builder.py:145):
без одобренной идеи → `END`, иначе `planning`); `execution` — цикл
([`_route_after_execution`](src/factory/graph/builder.py:158): есть готовые задачи → снова
`execution`, иначе `qa`, с предохранителями).

**Persisted checkpointing**: `langgraph` + `SqliteSaver` по
`FACTORY_CHECKPOINT_DB_PATH`; возобновление — `graph.run(thread_id)` с тем же `thread_id`.
`audit_log` в состоянии накапливается через reducer
[`append_audit`](src/factory/graph/state.py). Гарантия: падение процесса не теряет
прогресс и не «дорисовывает» его — состояние восстанавливается с последнего узла.
Resume-идемпотентность: `planning` не пересоздаёт `TaskGraph`, `growth` не плодит
новый гейт публикации, `feedback._apply` не дублирует задачи; одобренный
владельцем гейт срабатывает на следующем resume.

## 4. Домен

### 4.1 Идея (`domain/idea.py`)
`Idea`: `idea_id`, `title`, `description`, `target_market`,
`revenue_estimate_monthly_usd{low,mid,high}`, `effort_estimate_days`,
`competition_score`, `confidence`, `source_signals[]`, `created_at`,
`requires_legal_review`, `legal_reason`, `dedup_matches[]`, `source_agent`.
Ранжирование — детерминированное (не LLM): оценка по выручке/усилиям/конкуренции/уверенности.

### 4.1a Качество кодогенерации (Фаза 9)
Исполнитель [`TaskExecutor`](terminator/src/factory/agents/executor.py) по умолчанию работает в режиме **files** (`FACTORY_EXECUTOR_WRITE_MODE=files`): модель возвращает полное содержимое изменённых файлов (`FilesPatch`), а не unified-diff. Это устраняет класс ошибок `corrupt patch`, характерный для слабых моделей.
- [`GitService.write_files()`](terminator/src/factory/services/git_service.py) пишет файлы с защитой от выхода за workdir (`..`, абсолютные пути).
- [`services/code_validation.py`](terminator/src/factory/services/code_validation.py) валидирует код **до записи**: закрытость HTML-тегов, JSON, Python `compile`, JS `node --check`, баланс CSS-скобок. Ошибки возвращаются модели с точным текстом и повторяются до `max_task_retries`.
- [`GitService.apply_patch()`](terminator/src/factory/services/git_service.py) для diff-режима получил каскад: `git apply --recount` → plain → `--3way` → `patch -p1 -F3`.
- `FACTORY_EXECUTOR_FALLBACK_PROVIDER` — запасная (обычно сильная) модель для повторной попытки кодинга; слабая модель остаётся на идеях/маркетинге.
- `FACTORY_PLANNER_PROVIDER` — роль-специфичный провайдер для плана (например, `deepseek_reasoner`), чтобы reasoning-модель использовалась не на всём пайплайне, а только там, где нужна.
- Планировщик обязан генерировать задачи про **продукт**, а `test_spec` — исполнимую shell-команду (не прозу).
- [`services/test_spec.py`](src/factory/services/test_spec.py) нормализует `test_spec` перед запуском: BSD grep (macOS) принимает паттерн, начинающийся с `--`, за long-option и падает с кодом 2. Вставка `--` после опций делает проверку одинаковой на macOS и Linux (инцидент real-1/T3: верный CSS помечался failed). Там же `relax_design_literals`: если макет задаёт токены (`--font-size-h1: 48px`), а правило использует `var(--font-size-h1)`, проверка сводится к наличию значения — иначе корректный CSS ложно помечается failed.
- `FACTORY_EXECUTOR_PROVIDER` фиксирует сильного кодера (executor стартует с него), `FACTORY_DEFAULT_PROVIDER` задаёт модель по умолчанию для идей/дизайна/плана, чтобы роль-фикс кодера не перетягивал остальные этапы.
- **QA тоже в files-режиме**: [`QACouncil`](terminator/src/factory/agents/qa.py) получает `QAFilesPatch`, валидирует файлы до записи, прогоняет тесты; неудачный кандидат откатывается.
- **Верификатор проверяет артефакты сам**: `_check_artifacts` валидирует HTML/JS/Python/JSON/CSS (`validate_text`), а не только маркеры `test_spec`.
- **Компенсация слабой модели** (без дорогой): files вместо diff, объективный `test_spec` после каждой задачи, валидация до записи, турнир кандидатов, кворум верификаторов, fallback по эскалации, лимит задач для лендинга. Дорогая модель нужна только как fallback для упрямых задач.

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

### 4.3a Анализ рынка (`domain/market.py`, Фаза A)
`MarketAnalysis` заполняется агентом [`MarketAnalyst`](terminator/src/factory/agents/market_analyst.py) до гейта `idea_approval`:
- `target_user` (`Persona`): сегмент, потребности, боли, готовность платить, где искать;
- `market_width` / `market_depth` — ширина (сегменты и каналы) и глубина (частота использования);
- `tam_usd` / `sam_usd` / `som_usd`, `demand_score`, `urgency_score`;
- `competition_score`, `competitors[]` (сила/слабость/`moat_depth`) и `moats[]` + `moat_score`;
- `investment_potential_usd`, `payback_months`;
- `hypotheses[]` (`statement`, `evidence`, `confidence`, `test_plan`) — проверяемые гипотезы спроса;
- `blue_ocean` (`BlueOcean`, ERRC): `eliminate` (от чего отказаться), `reduce` (что снизить ниже стандарта), `raise_factors` (что поднять выше), `create` (что создать нового), `why`, `is_blue_ocean`.

**Приоритет голубого океана.** [`BlueOcean.score()`](terminator/src/factory/domain/market.py) = 60% полноты ERRC + 40% новизны `create`; [`qualifies()`](terminator/src/factory/domain/market.py) требует `is_blue_ocean=true` и все четыре блока. После анализа рынка шорт-лист пересортировывается ключом [`blue_ocean_priority()`](terminator/src/factory/domain/market.py): голубой океан → blue score → market score → rank score. LLM не может «объявить» голубой океан без конкретики.

Вердикт считается **детерминированно** ([`market_score()`](terminator/src/factory/domain/market.py)): спрос 0.30 + востребованность 0.20 + рвы 0.20 + инвестиции 0.20 (нормируются к $1M) + (1 − конкуренция) 0.10; пороги `go ≥ 0.6`, `watch ≥ 0.4`, иначе `no_go`. LLM-вердикт сохраняется отдельно (`llm_verdict`) и не влияет на расчёт. Анализ попадает в состояние (`market_analyses`) и в `context.market_analysis` гейта, чтобы владелец видел рынок, а не только название идеи.

### 4.3b Петля обратной связи (`domain/feedback.py`, Фаза 6B)
После запуска и продвижения узел `feedback` читает реальные отзывы из `data/projects/<id>/feedback.jsonl` (append-only, `FeedbackStore`; `POST /api/feedback`), прогоняет [`FeedbackAnalyst`](terminator/src/factory/agents/feedback_analyst.py) и получает `FeedbackReport`:
- `top_pains`, `requested_features`, `sentiment_avg` (считается по фактическим записям, не LLM);
- `hypothesis_updates[]` — вердикт по каждой рыночной гипотезе (`validated`/`rejected`/`inconclusive`) с evidence;
- `product_changes[]` — конкретные изменения (title, acceptance_criteria, test_spec);
- `strategy_changes[]`, `summary`.

Инварианты:
- **без отзывов LLM не вызывается** — никакой выдуманной обратной связи;
- изменения продукта применяются только после APPROVED гейта `product_change` (human-only, авто-одобрение не действует);
- после APPROVED изменения добавляются в `TaskGraph` новыми задачами (`T<N>`), поток возвращается в `execution`; лимит циклов — `FACTORY_FEEDBACK_MAX_CYCLES`;
- потреблённые отзывы (`consumed_feedback_ids`) не анализируются повторно.

### 4.3c Стратегия и аналитика (`domain/strategy.py`, Фаза 6C)
[`StrategyReport`](terminator/src/factory/domain/strategy.py) пересчитывается в конце каждого терминального цикла:
- `kpis[]` (`KPI`: baseline/target/current/direction) с детерминированным [`progress()`](terminator/src/factory/domain/strategy.py);
- `experiments[]` — A/B (`variant_a`/`variant_b`, `metric`, `status`, `winner`, `lift_pct`, `sample_size`);
- `decisions[]` — решения с обоснованием `based_on`;
- `metrics_snapshot`, `feedback_summary`, `market_score` — из реальных источников (LLM их не выдумывает);
- `next_action` — детерминированно ([`compute_next_action()`](terminator/src/factory/domain/strategy.py)): `stop` при market_score < 0.3 и прогрессе < 0.2; `pivot` при sentiment ≤ −0.3 и прогрессе < 0.3; `scale` при прогрессе ≥ 0.8 и sentiment ≥ −0.1; `iterate` при lift > 5% или иначе. Сбой LLM → детерминированный [`fallback()`](terminator/src/factory/domain/strategy.py). История хранится периодами (`strategy_history.jsonl`), доступна через `GET /api/strategy/{project}`.

### 4.3d Рой (`services/swarm.py`, Фаза 7)
Swarm-lite применяется только там, где арбитр детерминирован. Сейчас — ансамбль анализа рынка: до `FACTORY_SWARM_MAX_AGENTS` независимых `MarketAnalyst` с разным фокусом (конкуренты/рвы, пользователь/спрос, инвестиции), затем [`aggregate_market_analyses()`](terminator/src/factory/services/swarm.py):
- числа (`tam/sam/som`, demand, urgency, competition, moat, investment, payback) → **медиана**;
- конкуренты/рвы/гипотезы → объединение без дублей (побеждает более сильный `moat_depth`/`confidence`);
- `verdict` → большинство; ничья → `watch` (консервативно);
- персона → самый уверенный агент;
- разброс мнений пишется в `state.swarm[idea_id].spread` для аудита.

Деградация: если часть членов роя упала, анализ собирается из выживших (`degraded=true`), при полном провале — идёт одиночный агент. Рой **не** применяется к гейтам, исполнению кода и решениям стратегии: там по-прежнему детерминированные проверки и human-in-the-loop.

### 4.3e Турнир QA и кворум верификаторов (Фаза 7)
- **Турнир QA** ([`QACouncil._run_tournament()`](terminator/src/factory/agents/qa.py)): совет даёт до `FACTORY_SWARM_QA_CANDIDATES` патчей (лимит — `FACTORY_SWARM_BUDGET_CALLS`). Каждый кандидат применяется, прогоняются тесты; неудачный откатывается `git reset --hard` + `git clean -fd` ([`GitService.rollback()`](terminator/src/factory/services/git_service.py)), следующий стартует с HEAD. Победитель — **тот, у кого тесты зелёные**, а не «самый убедительный диагноз». Кандидаты и fitness пишутся в `state.swarm.qa`.
- **Кворум верификаторов** ([`aggregate_verification_reports()`](terminator/src/factory/services/swarm.py)): до `FACTORY_SWARM_VERIFIER_AGENTS` прогонов по разным провайдерам; finding принимается только при большинстве голосов, вердикт пересчитывается детерминированно. Детерминированные проверки (CI/acceptance/test_spec) одинаковы во всех отчётах и не «размываются» голосованием.
- **Отдельная квота.** `FACTORY_SWARM_BUDGET_CALLS` ограничивает число LLM-вызовов роя на этап; при `0` рой выключен, при исчерпании — деградация до одиночного агента. Дневной лимит [`BudgetRouter`](terminator/src/factory/services/budget_router.py) при этом не отключается.

### 4.3f Приёмка макета детерминированным судьёй (Фаза 11, DCE)
Соответствие реализации макету нельзя мерить самоотчётом: `conformance_criteria`
пишет тот же LLM, что рисовал макет. Поэтому макет судит **внешний** набор чистых
гейтов из проекта `aidesign` (Design Contract Enforcer): `forbidden`, `contrast`,
`spacing`, `type`, `content`, `overflow`, `alignment`, `a11y`, `visual-diff`,
`states`. Терминологически «гейт» здесь — детерминированная проверка интерфейса, а
не human-in-the-loop гейт из раздела 0.

- **Контракт из макета (без LLM).** [`build_contract()`](src/factory/services/design_contract.py) превращает `DesignSpec` в `tokens.json` и `rules.json` в той форме, которую требует JSON-схема контракта DCE: обязательны все семь групп (`version`, `color`, `space`, `fontSize`, `radius`, `shadow`, `breakpoint`, каждая — минимум с одним токеном); цвета — вложенные роли `color.<группа>.<имя>` (схема `colorPairs` требует не менее двух сегментов после `color.`, а React-примитивы DCE читают CSS-переменные по этим именам: `--color-accent-on`, `--color-surface-raised`, `--color-danger-border`); размеры, радиусы, тени и брейкпоинты — объекты DTCG (`{"$type", "$value"}`), тень — слой с `color/offsetX/offsetY/blur/spread`. Шкалы канонические (отступы `4/8/16/24`, размеры шрифта `14/16/24`, радиусы `4/8`), потому что их ступени зашиты в примитивы; значения макета переносятся в них только там, где не нарушают обязательств гейтов (`spacing`: целые px, кратные `spacing.baseStep`; `type`: целые px без дублей). Палитра приводится к читаемым парам WCAG AA (4.5 — текст, 3.0 — рамки/разделители), и каждое исправление цвета попадает в `notes` → `build_issues` вместе с токенами, которым в контракте места нет (`font`).
- **Спека экрана.** [`build_artifact_spec()`](src/factory/services/design_contract.py) даёт `artifact.spec`: `Box`/`Stack`/`Card`/`Heading`/`Text`/`Divider`, только компоненты и пропсы контракта, без инлайн-стилей. Значения пропсов-токенов передаются **без префикса группы** (`tone: "text.primary"`, `padding: "md"`, `size: "lg"`): `validateSpec` сам достраивает `tokenGroup`, а гейт `contrast` читает пропс как `color.<значение>`. Текст обрезается до `content.maxLength` и чистится от пробелов по краям (гейт `content` бракует и заглушки, и `"  текст  "`). `requiredStates` объявляет шесть состояний: `empty`, `long-text`, `rtl` harness выводит из спеки, `overflow` закрывает гейтом на 320px, а для `loading`/`error` спека обязана содержать авторский вариант в `spec.states` — `build_artifact_spec()` кладёт его сам (`Box` с двумя строками ожидания; `Box` с заголовком, причиной и кнопкой «Повторить»). Дерево варианта обязано отличаться от основной спеки и от соседнего состояния (`repeatOf`), иначе DCE отвергает его как «состояние не описано», а объявленное состояние без варианта даёт гейту `states` `error`.
- **Прогон.** [`DceRunner`](src/factory/services/design_contract.py) вызывает `dce baseline --contract … --manifest …` **однажды** (эталон заморожен: переснимай его каждый прогон — и `visual-diff` сравнивал бы спеку саму с собой) и `dce screens --contract … --manifest … --out …` на ширинах `FACTORY_DCE_WIDTHS`. Готовый эталон переиспользуется, а отпечаток спек (`design-contract/baseline.sha`) показывает, менялся ли макет: изменился — гейт `visual-diff` печатает процент расхождения пикселей, и переснять эталон можно только явно (`--rebaseline` / `FACTORY_DCE_REBASELINE=true`). Входы и отчёт — в `design-contract/` каталога проекта (`tokens.json`, `rules.json`, `specs/`, `manifest.json`, `baseline/`, `report.json`, `shots/`). `dce run`/`dce eval` (LLM внутри авторского цикла) не вызываются: расходы на LLM идут только через `BudgetRouter`.
- **Вердикт** ([`domain/design_contract.py`](src/factory/domain/design_contract.py)) ложится в `state.design_contract`, в аудит (`design contract: pass|fail|error`), в контекст `DESIGN_APPROVAL` и в отчёт верификатора. `fail`/`error` не останавливают граф: красный вердикт — данные для решения владельца.
- **Четыре исхода.** `pass` — все гейты зелёные; `fail` — нарушение контракта (`error`-находки верификатора с JSON Pointer); `error` — проверка не состоялась (нет эталона/браузера/правила), это **не** зелёный; `skipped` — флаг выключен или `dce` не найден (верификатор предупреждает и падает на прежнюю эвристику `conformance_criteria`).
- **`design_conformance_pct`** при состоявшемся прогоне = доля пройденных гейтов; grep-критерии макета остаются справочными (`info`) и вердикт не подменяют.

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
`ollama`, `openrouter`, `gemini`, `claude`, `gpt`, `grok`, `deepseek`,
`deepseek_reasoner` (reasoning-профиль: без JSON-mode/temperature), `kimi`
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
названий/описаний, **живой** поиск аналогов (GitHub Search по фразе
`"..." in:name,description`, HN Algolia по `nbHits`, Product Hunt `topics(query)`)
с кэшем и изоляцией сетевых ошибок, сравнение с уже сгенерированными идеями (порог
`FACTORY_DUP_THRESHOLD`, по умолчанию 20), пометка регулируемых сфер
(`requires_legal_review=true`, `legal_reason`) и заполнение `dedup_matches[]`.
Детерминированный компонент — LLM здесь не решает.

### 7.1. Нишевый тезис идеи

`Idea.niche` (`NicheThesis`) требует от скаута сразу занять нишу: рвы (`moats`:
данные/сеть/бренд/издержки/дистрибуция/интеграции + `why_durable`), способность
быть оплотом масштабирования (`moats_hold_scaling`, `scaling_barrier`), ширину и
глубину рынка, преимущество по издержкам (`cost_advantage`, `cost_gap_pct`) с
планом вытеснения конкурентов (`displacement_plan`), роль нижнего слоя платформы
(`platform_layer`, `platform_lock_in`), прикидку аудитории (`audience`) и фазы
`pre_seed → seed → a → b → c` (`goal`, `must_do`, `kpi`, `capital_usd`).

Детерминированные оценки: `niche_score()` (взвешенная сумма рвов, фаз, издержек,
масштабируемости, рынка и платформы) и
`opportunity_score() = rank_score * (0.5 + niche_score)` — идея без проработанной
ниши теряет половину веса в шорт-листе.

### 7.2. Pitch-документ

[`agents/pitch.py`](src/factory/agents/pitch.py) + `pitch_node`: после
`IDEA_APPROVAL` и **до** макета создаётся `pitch.json` и `pitch.md` в каталоге
проекта (проблема, решение, аудитория, TAM/SAM/SOM, рвы, бизнес-модель, GTM,
таблица фаз с капиталом, запрос, риски, слайды). Фазы deck сливаются с
`Idea.niche.phases` по ключу `phase` (`_merge_phases`): нишевый тезис — источник
правды по лестнице `pre_seed → c`, deck лишь добирает пустые `goal/kpi/must_do`.
При недоступности LLM deck собирается детерминированно из `Idea.niche` —
презентация не блокирует разработку.

### 7.3. Пост-запусковая аналитика и сверка со стадиями

[`domain/phase_review.py`](src/factory/domain/phase_review.py). Аналитика после
запуска ведётся `reporting_node` (снимок метрик → текст отчёта) и `strategy_node`
(пересчёт стратегии в `StrategyReport`). Сверка со стадиями — отдельный
детерминированный шаг, который выполняется в обоих узлах:

- фазы берутся из `state["pitch"]["phases"]`, иначе из `shortlisted[0].niche.phases`
  (`_phases_from_state`, устойчива к невалидным данным);
- KPI-строка сопоставляется с метрикой: `mrr|arr|revenue|выручк|доход` → `mrr`,
  `dau|wau|users|пользовател|аудитори` → `dau`, `conversion|конверси|cr` → `conversion`,
  `retention|удержан` → `retention`; числа парсятся с суффиксами `k/m`, `%` → доля;
- вердикт: `no_phases`, `behind` (нет данных / KPI не сопоставлен / sentiment ≤ -0.3),
  `on_track` (данные есть, KPI не выполнен), `ready_to_advance` (все KPI стадии
  выполнены), `completed` (вся лестница пройдена);
- `PhaseReview` содержит `current_phase`, `next_phase`, `checks[]`, `rationale`,
  `metrics` и пишется в `state["phase_review"]`, в `StrategyReport.phase_review` и
  в `to_gate_context()` для гейта `KILL_CONTINUE`.
- «Продвинуть» стадию может только код по факту метрик: LLM формирует
  рекомендации, но не объявляет стадию пройденной.

### 7.4. Проспектинг: карты → лиды → письма (под гейтом владельца)

«ИИ пишет сам, но только если владелец разрешил»: агент находит предприятия
на карте и готовит каждому персональное письмо, а отправка возможна только
после APPROVED гейта `PUBLIC_COMMUNICATION`, в `unlocks` которого перечислены
адресаты.

- **Карта** — [`services/places.py`](src/factory/services/places.py):
  OpenStreetMap (Overpass API + Nominatim для геокодинга города), бесплатно и
  без ключа, поэтому `SPEND_APPROVAL` не нужен. Платные Places API не
  используются: их ToS запрещают долго хранить выгрузку, а рассылка по такой
  базе — отдельный риск. Публичный Overpass периодически отвечает 502
  «at capacity», поэтому адреса перебираются по списку зеркал
  (`OVERPASS_MIRRORS`: `overpass-api.de`, `lz4.overpass-api.de`,
  `maps.mail.ru`): 5xx/таймаут/не-JSON на одном — тот же QL уходит на
  следующее, а ответ 200 (даже пустой) считается окончательным. Время
  ограничено общим бюджетом `FACTORY_OUTREACH_TOTAL_TIMEOUT_SECONDS`
  (0 → 2 × таймаут): каждое следующее зеркало получает только остаток, поэтому
  «все три лежат» стоит один бюджет, а не таймаут × 3 (в живом прогоне это
  было 35 с ожидания).
- **Запрос** — `LeadQuery`: `osm_tag` (`shop=florist`, `amenity=cafe`…)
  проверяется строгим `TAG_RE` (в Overpass QL уходит только валидная пара
  `key=value`, инъекция невозможна), центр — `FACTORY_OUTREACH_CENTER`
  (`lat,lon`) либо геокодинг `FACTORY_OUTREACH_AREA`, радиус и лимит — из
  настроек; ответ кэшируется по QL-строке.
- **Лид** — [`domain/lead.py`](src/factory/domain/lead.py): публичная карточка
  предприятия (название, категория, адрес, сайт, телефон, корпоративный
  e-mail), `source="osm"`, `source_url`, `license="ODbL 1.0"`. ID стабильный
  (`lead-<sha1[:12]>`), чтобы решение владельца не «переехало» на другое
  предприятие при resume. Канал связи — `email | website_form | phone`; лид
  без канала в работу не попадает. Дубли отсекаются двумя способами: по
  карточке (название + адрес) и по e-mail — один адресат получает одно письмо,
  даже если в OSM у сети две точки. Если тега `addr:city` нет, город берётся
  из `FACTORY_OUTREACH_AREA`.
- **Обогащение контактов** — [`services/enrichment.py`](src/factory/services/enrichment.py):
  у части предприятий в карточке есть только сайт, и такие лиды получали
  `channel_unsupported`. При `FACTORY_OUTREACH_ENRICH=true` детерминированный
  разбор сайта ищет адрес, который владелец сам опубликовал: сначала `mailto:`
  на главной, затем ссылки страниц контактов («контакты», «contact», «about»,
  «o-nas») и типовые пути `/contact`, `/contacts`, `/kontakty`, `/about`. LLM не
  участвует — адрес либо есть на сайте, либо его нет. Мусор отбрасывается
  (`noreply`, `abuse`, `postmaster`, `example.com`, `sentry.io`, `wixpress.com`,
  хвосты картинок). Провенанс адреса — в `Lead.email_source`:
  `osm | website | contact_page`. Сеть может быть недоступна: `enrich()` не
  бросает исключение и возвращает лид как был.
- **Второй источник лидов (справочники)** —
  [`services/directories.py`](src/factory/services/directories.py):
  `DirectorySource` поверх 2GIS Catalog API 3.0 (`FACTORY_OUTREACH_TWOGIS_API_KEY`)
  и Yelp Fusion (`FACTORY_OUTREACH_YELP_API_KEY`). В OSM у половины предприятий
  нет ни сайта, ни телефона, а в справочниках они есть: `search(query)` добавляет
  лиды к найденным на карте (2GIS — название, адрес, телефон, сайт и точка,
  `license="2GIS Catalog API"`; Yelp — название, адрес, телефон и ссылка на
  карточку, e-mail там не публикуется, поэтому такие лиды `channel=phone`),
  `enrich(lead)` дозаполняет **только пустые** поля уже найденной карточки и
  никогда не перетирает данные OSM, а совпадение проверяется по нормализованному
  названию (`_name_key`/`_names_match`) — чужой бизнес не подмешивается. Ключей
  нет или `FACTORY_OUTREACH_LIVE_SEARCH=false` — `available` ложно и сеть не
  трогается вовсе. Лимит времени — `outreach_enrich_timeout_seconds`;
  любая ошибка справочника → пустой список и запись в лог: граф продвижения не
  роняется из-за чужого API.
- **Письмо** — [`agents/prospector.py`](src/factory/agents/prospector.py):
  `Prospector.draft_message()` пишет текст по карточке лида (LLM, схема
  `OutreachMessage`), при сбое — детерминированный шаблон. В письмо всегда
  добавляются строка opt-out и раскрытие, что текст подготовлен ИИ
  (`ai_disclosure=true`), а в SMTP-письмо — заголовки `List-Unsubscribe` и
  `List-Unsubscribe-Post`.
- **Шаблоны писем по категориям** — [`services/templates.py`](src/factory/services/templates.py):
  `template_for(category)` подбирает каркас письма под категорию — 13 шаблонов
  (`florist`, `cafe`, `bakery`, `beauty`, `auto`, `retail`, `services`, `clinic`,
  `fitness`, `pets`, `hotel`, `craft`, `it`) плюс `default`; понимаются и
  OSM-теги (`shop=florist`, `amenity=cafe`, `healthcare=dentist`), и синонимы
  справочников (`florists`, `beautysvc`, `automotive`, `dentists`). Шаблон
  работает дважды: как **рамка промпта** для LLM (тип предприятия + готовый каркас
  письма, `EmailTemplate.render()`) и как **детерминированный фолбэк**, когда LLM
  недоступен или вернул половину JSON (`subject`/`body` дозаполняются по
  отдельности). `render()` подставляет название, город и товар категории и
  соблюдает лимиты длины — письма разным типам предприятий больше не одно и то же
  текст.
- **Почта** — [`services/mail.py`](src/factory/services/mail.py): один надёжный
  SMTP-путь для проспектинга и Growth-агента (раньше `smtplib` был продублирован
  в двух местах и не умел ни `STARTTLS`, ни повтора порта). TLS выбирается по
  порту (`FACTORY_PUBLISH_EMAIL_SMTP_TLS=auto`: 465 → implicit TLS, остальное →
  `STARTTLS` + `ehlo()`); при сетевой ошибке **до** передачи письма делается
  повтор на втором стандартном порту (465 ↔ 587; нестандартный порт вроде 2525
  не угадывается). Флаг «письмо уже принято» ставится сразу после `DATA`,
  поэтому обрыв на `QUIT` не приводит ко второму экземпляру. Письмо уходит с
  `Message-ID`, `Date` и `From` с именем отправителя
  (`FACTORY_PUBLISH_EMAIL_FROM_NAME`). Ошибка объясняет причину: отказ логина →
  «нужен пароль приложения», таймаут → «порт блокирует провайдер/хостинг,
  проверьте 2525 или почтовый API по HTTPS». `probe_smtp()` — TCP-проверка
  порта без логина и письма: «настроено» и «доходит» — разное. TLS-контекст
  берётся с проверкой сертификата и корневыми CA: если в интерпретаторе их нет
  (macOS с python.org-сборкой без «Install Certificates.command» — `create_default_context()`
  пуст), используется бандл `certifi` (тот же, что у httpx), иначе письмо падало
  бы `CERTIFICATE_VERIFY_FAILED` ещё до логина; в ошибке — та же подсказка.
- **Пул ящиков-отправителей** — [`services/mail.py`](src/factory/services/mail.py),
  `MailPool`: реестр `data/mail_accounts.json`
  (`FACTORY_PUBLISH_EMAIL_ACCOUNTS_PATH`) добавляет дополнительные ящики к
  основному из `FACTORY_PUBLISH_EMAIL_*` (приоритет у env, дубли отправителей и
  неполные записи отбрасываются; запись с `"enabled": false` остаётся в реестре,
  но в пул не попадает — так ящик выводят из ротации, пока нет пароля приложения).
  `pick(ledger)` отдаёт письмо **наименее
  загруженному за сутки** ящику по фактическим отправкам
  (`SentLedger.count_today_sender`, dry-run и ошибки не считаются); при равенстве
  берётся первый в списке — после первого письма счётчики расходятся, и
  получается round-robin без собственного состояния (перезапуск процесса баланс
  не сбрасывает). Каждая запись общего журнала помнит `sender`, поэтому видно, с
  какого ящика ушло письмо: несколько ящиков работают в один общий
  `outreach_sent.json`, лимиты и cooldown общие. Реестр лежит в `data/` (каталог
  в `.gitignore`), потому что пароли приложений в git не попадают. Файла нет —
  работает только основной ящик, как раньше.
- **Сквозной журнал отправок** — [`services/sentlog.py`](src/factory/services/sentlog.py):
  `SentLedger` поверх `data/outreach_sent.json` (`FACTORY_OUTREACH_SENT_PATH`),
  общий на процесс и на все проекты (по образцу `OptOutStore`): кто, что, когда
  и с каким результатом ушло наружу. `state["outreach_log"]` живёт только внутри
  одного потока, поэтому два разных проекта могли написать одному предприятию
  дважды — теперь перед отправкой проверяется cooldown по адресу. Dry-run и
  `error` в журнал пишутся, но в лимиты не считаются. Битый файл = запрет
  отправки (fail-closed, `LedgerError`), при записи он уводится в
  `outreach_sent.json.broken`.
- **Троттлинг** — первое, что нужно при реальной отправке, чтобы ящик не улетел
  в спам-листы: пауза после каждого реального письма
  (`FACTORY_OUTREACH_SEND_DELAY_SECONDS`), cooldown по адресу
  (`FACTORY_OUTREACH_COOLDOWN_DAYS`), суточный лимит ящика
  (`FACTORY_OUTREACH_DAILY_LIMIT`) и лимит на домен
  (`FACTORY_OUTREACH_DOMAIN_LIMIT`, `*@shop.ru` — один домен). Пауза берётся
  только после реальной отправки: dry-run ничего не шлёт и не ждёт.
- **Список отказов (opt-out)** — [`services/optout.py`](src/factory/services/optout.py):
  `OptOutStore` поверх `data/optout.json` (`FACTORY_OPTOUT_PATH`). Отказ
  бывает двух уровней: точный адрес и весь домен (`*@shop.ru`). Проверяется
  дважды — при подборе лидов (отказавшимся не готовится даже черновик) и перед
  каждой отправкой в `Prospector.send()`. Файл переживает перезапуск процесса.
  Битый или нечитаемый файл означает запрет отправки (fail-closed,
  `SuppressedError`), а не «отправим на всякий случай»; при записи нового отказа
  испорченный файл уводится в `optout.json.broken`.
- **Отписка в один клик** — [`services/unsubscribe.py`](src/factory/services/unsubscribe.py):
  при заданных `FACTORY_UNSUBSCRIBE_SECRET` и `FACTORY_UNSUBSCRIBE_BASE_URL`
  заголовок `List-Unsubscribe` получает HTTPS-ссылку `…/api/unsubscribe?t=<токен>`
  (плюс `mailto:`), а `List-Unsubscribe-Post: List-Unsubscribe=One-Click`
  (RFC 8058) разрешает почтовому клиенту отписать адресата одним POST без
  открытия браузера. Токен — `v1.<base64url(email)>.<hex HMAC-SHA256>`: адрес не
  угадать и не подделать (подмена полезной нагрузки → `verify()` вернёт пустую
  строку), сам секрет в письмо не попадает. `apply_token()` гасит токен в
  `OptOutStore.suppress()` — тот же список отказов, что и ручной отказ
  (fail-closed, переживает перезапуск, идемпотентно). Секрета нет — в письме
  остаётся только `mailto:` и строка «ответьте отписаться».
- **Разрешение** — `growth_node` при `FACTORY_OUTREACH_ENABLED=true` кладёт
  лиды в `state["leads"]`, черновики — в `state["outreach_draft"]` и добавляет
  в `unlocks` того же гейта `PUBLIC_COMMUNICATION` по одному
  `send_to_customer:<lead_id>` на адресата. Черновик и unlock получают только
  предприятия с корпоративным e-mail; лиды с `website_form`/`phone` остаются в
  списке для владельца (их число — `context["leads_without_email"]`), но
  разрешения на них не выдаётся. Список адресатов виден владельцу в
  `context["leads"]`. Гейт human-only: авто-одобрение на него не действует.
- **Отправка** — `publish_node` (`_publish_outreach`): для каждого лида
  `GateRegistry.require(gate, "send_to_customer:<lead_id>")`. Журнал
  `state["outreach_log"]` честный: `sent` (`dry_run=true`, если SMTP не
  настроен), `denied` (гейт не дал разрешения), `suppressed` (адрес в списке
  отказов), `duplicate` (этому адресату уже писали — общий журнал), `throttled`
  (исчерпан лимит на сутки или на домен), `channel_unsupported` (писать некуда —
  в карточке нет e-mail), `error`. Уже отправленные лиды при resume
  пропускаются, число писем за прогон ограничено `FACTORY_OUTREACH_MAX_SENDS`.
- **Видимость** — владелец видит проспектинг в четырёх местах: контекст гейта,
  CLI `factory leads --thread X [--json]` (лиды, каналы, черновики, журнал
  отправок, что именно разрешит гейт), SPA-раздел «Проспектинг» (KPI, лиды с
  каналами, черновики писем, журнал отправок, гейты с кнопками approve/reject,
  список отказов, предохранители: SMTP, лимиты и последние записи общего
  журнала) и `GET /api/outreach/{project}` (лиды, черновики, журнал, гейты с
  `send_to_customer`, счётчики, список отказов и блок `sent_log` из общего
  журнала); те же `leads`/`outreach_draft`/`outreach_log` отдаёт
  `GET /api/threads/{id}`.
- **Сеть изолирована**: любая ошибка/таймаут/битый JSON карты → пустой список
  и запись в лог, проспектинг не роняет граф. При
  `FACTORY_OUTREACH_LIVE_SEARCH=false` работает детерминированная выборка без
  сети; `mock`-LLM сам по себе сеть не выключает — он лишь пишет письмо по
  категорийному шаблону вместо генерации, а лиды остаются настоящими.
- **Живая проверка ящика** — `factory mail-test [--to addr] [--probe-only]
  [--login-only] [--json] [--all]`: единственный шаг, который нельзя проверить
  на моках. Три уровня честности: TCP-проба порта (`--probe-only`), логин-чек
  `check_login()` — `AUTH` + `NOOP` без письма (`--login-only`: пароль
  приложения проверяется до первой рассылки предприятиям, потому что до письма
  неверный пароль выглядит как «всё настроено»), затем реальное письмо через
  `services/mail.py`; код возврата 0 — письмо ушло (либо порт/логин в порядке),
  1 — нет. Без SMTP честно печатает «SMTP не настроен» и не притворяется, что
  письмо ушло.
- **Живая проверка** — ручной пробник
  [`scripts/_outreach_live_probe.py`](scripts/_outreach_live_probe.py) (не тест):
  геокодит город, ищет предприятия в OSM, печатает карточки с контактами и
  атрибуцией, затем повторяет запрос и показывает, что сработал кэш по QL.
  Прогон в Казани (`shop=florist`, радиус 4 км) вернул 6 реальных лидов через
  зеркало `maps.mail.ru` после 502 от `overpass-api.de` и `lz4.overpass-api.de`,
  повторный запрос — 0.7 с вместо 35 с (кэш).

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
| POST | `/api/feedback` | принять отзыв пользователя (Фаза 6B) |
| GET | `/api/feedback/{project}` | отзывы проекта |
| GET | `/api/strategy/{project}` | последняя стратегия + история периодов |
| GET | `/openapi.json`, `/docs` | OpenAPI 1.0.0 со схемой BearerAuth |
| POST | `/api/threads/run-async` | запуск в фоне: `202 + job_id` (опционально `webhook_url`) |
| GET | `/api/jobs/{id}` | статус/результат задания |
| GET | `/api/jobs/{id}/events` | SSE-поток статуса задания |
| GET | `/api/metrics` | латентность и коды ответов по эндпоинтам |
| GET | `/api/marketing/{project}` | маркетинговый комплект |
| GET | `/api/outreach/{project}` | проспектинг: лиды, черновики писем, журнал отправок, гейты `send_to_customer`, список отказов, общий журнал `sent_log` и лимиты троттлинга |
| GET | `/api/unsubscribe?t=…` | страница подтверждения отписки (ссылка из письма; ничего не меняет, кнопка шлёт POST) |
| POST | `/api/unsubscribe` | отписка в один клик (RFC 8058): токен из query, формы или тела → `OptOutStore.suppress()`, 200/400 JSON |
| POST | `/api/admin/reload-settings` | ротация ключей без рестарта (`X-Admin-Token`) |
| GET | `/`, `/favicon.ico` | SPA и иконка |

**Доступ для сторонних разработчиков.**
- **Ключи и scopes.** `FACTORY_TENANT_API_KEYS`: legacy `slug:key` (полный доступ) или `slug:key:read|write|gates:decide` (только указанные права). `GET` требует `read`, прочие `POST` — `write`, решение гейта — `gates:decide`, админ-эндпоинты — `admin`. Отсутствие scope → 403.
- **Fail-closed.** `FACTORY_REQUIRE_API_KEY=true` требует пару `X-Tenant-Id` + Bearer для всех `/api/*` кроме `/api/health` и `/api/unsubscribe` (ссылка из письма публичная: почтовому клиенту неоткуда взять Bearer-ключ): 401 без заголовков/неверный ключ, 503 если ключи не настроены.
- **Rate limit.** `FACTORY_API_RATE_LIMIT_RPS` (окно 1 c) и `FACTORY_API_DAILY_QUOTA` на ключ; при превышении — 429 + `Retry-After`, заголовки `X-RateLimit-*`. Состояние in-memory (на процесс); для нескольких воркеров нужен Redis/sticky-routing.
- **Версионирование.** `/api/v1/...` — переходный алиас на `/api/...` (middleware-rewrite), `/api/v1/openapi.json` отдаёт контракт; `info.version=1.0.0`.
- **Async jobs.** `POST /api/threads/run-async` → `202 {job_id, status_url, events_url}`; статус — polling `GET /api/jobs/{id}` или SSE `/events`; по завершении — webhook (только http(s), приватные/локальные адреса отклоняются).
- **Наблюдаемость.** `X-Request-Id` в каждом ответе, JSON-лог `api_request` (method/path/status/duration_ms/request_id), `GET /api/metrics` — count/avg/p95/max по эндпоинтам.
- **CORS и OpenAPI.** CORS только для `FACTORY_CORS_ORIGINS` (+preflight, включая ошибки auth); `/openapi.json` и `/docs` содержат `BearerAuth` — SDK генерируются `openapi-generator`.

Навигация дашборда («Control Room»): **Overview / Gates / Проспектинг / Signals /
Metrics / Settings**, плюс выдвижная панель потока с вкладками **Overview / Market &
ERRC / Tasks / Gates / Artifacts / Audit**. В Overview — KPI-карточки, форма запуска
(sync/async), фильтры и поиск по потокам, автообновление; в Gates — approve/reject с
комментарием; в «Проспектинге» — выбор потока, KPI, лиды с каналами связи, черновики
писем, журнал отправок, гейты с кнопками approve/reject, список отказов и
предохранители (SMTP, лимиты, последние записи общего журнала); в Settings —
`tenant_id`, API-ключ и admin-токен (только `localStorage`), тёмная/светлая тема.
Веб-слой — только транспорт: решения гейтов уходят в
[`GateRegistry.decide()`](src/factory/services/permissions.py), то есть human-in-the-loop
сохраняется на уровне кода. Отложенные решения применяются при resume: если цикл уже
завершился, а гейт `PUBLIC_COMMUNICATION` одобрен позже, [`FactoryGraph.run()`](src/factory/graph/builder.py:338)
выполняет `publish_node` и записывает результат в `published`. Swagger — `/docs`.

**Инвариант безопасности SPA.** Любой текст из API, попадающий в `innerHTML`
(включая значения внутри `onclick`-атрибутов), обязан проходить через `esc()`
(экранирует `& < > " '`). Примечание для правки `index.html`: строковые литералы
HTML-сущностей в исходнике недопустимы — сборочные/редактирующие цепочки,
прогоняющие файл через HTML-декодирование, превратят `"` в `"` и сломают скрипт
(инцидент 2026-09-17: `missing ) after argument list`). Поэтому в
[`esc()`](src/factory/web/static/index.html:529) символ `&` берётся из
`String.fromCharCode(38)`.

## 9. CLI

| Команда | Назначение |
|---|---|
| `factory run --thread X` | новый поток (стоп на гейтах) |
| `factory resume --thread X` | продолжить после решения гейта (тот же чекпоинт) |
| `factory status --thread X` | фаза, прогресс, открытые гейты |
| `factory leads --thread X [--json]` | проспектинг: лиды, черновики писем, журнал отправок, что разрешит гейт |
| `factory gate list [--project P]` | все гейты |
| `factory gate decide ID --approve/--reject [--comment C]` | решение владельца |
| `factory listen --thread X` | интерактивный режим решений в консоли |
| `factory demo` | полный прогон (требует `FACTORY_AUTO_APPROVE_GATES=true`) |
| `factory web [--host --port]` | веб-дашборд, по умолчанию `127.0.0.1:8000` |
| `factory signals [-l N]` | сбор сигналов (диагностика сети) |
| `factory deploy PROJECT` | деплой проекта (dry-run без токена) |
| `factory dce-check PROJECT [--rebaseline] [--json]` | приёмка макета гейтами DCE вручную (без графа): 0 — `pass`, 1 — `fail`/`error`, 2 — нет макета или `dce` |
| `factory mail-test [--to A] [--probe-only] [--login-only] [--json] [--all]` | живая проверка почтового ящика (или всего пула при `--all`: env + `data/mail_accounts.json`): TCP-проба порта, логин-чек пароля приложения (`--login-only`, без письма) + реальное письмо (0 — ушло/порт или логин в порядке, 1 — нет) |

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
| `FACTORY_REALITY_LIVE_SEARCH` | `true` | живой поиск аналогов: GitHub Search + HN Algolia + Product Hunt `topics(query)` (в `mock`-режиме выключен) |
| `FACTORY_REALITY_SEARCH_TIMEOUT_SECONDS` | `8` | таймаут живого поиска (ошибки изолированы) |
| `FACTORY_REALITY_CACHE_TTL_SECONDS` | `3600` | TTL кэша поиска аналогов |
| `FACTORY_GITHUB_TOKEN` | — | ключ GitHub Search (лимит без ключа — 10 запросов/мин) |
| `FACTORY_PITCH_ENABLED` | `true` | pitch-документ (`pitch.json`/`pitch.md`) после гейта идеи, до дизайна |
| `FACTORY_DESIGN_CONTRACT_ENABLED` | `false` | приёмка макета гейтами DCE (нужен бинарь `dce` и `node` ≥ 22; выключено — 441 тест и CI не зависят от node/браузера) |
| `FACTORY_DCE_BIN` | `dce` | путь или имя бинаря Design Contract Enforcer; в PATH — `~/.local/bin/dce` (обёртка `scripts/dce.sh`: находит `node` ≥ 22 и берёт CLI из aidesign или из npm-копии `@design-contract-enforcer/cli`) |
| `FACTORY_DCE_WIDTHS` | `320,768` | ширины вьюпорта для прогона гейтов (CSV) |
| `FACTORY_DCE_TIMEOUT_SECONDS` | `180` | таймаут одного вызова `dce` (сек) |
| `FACTORY_DCE_REBASELINE` | `false` | `true` — переснять эталон `visual-diff` (принять изменившийся макет) |
| `FACTORY_MARKET_ANALYSIS_ENABLED` | `true` | анализ рынка до гейта `idea_approval` (персона, TAM/SAM/SOM, рвы, инвестиции, гипотезы) |
| `FACTORY_MARKET_ANALYSIS_TOP_N` | `3` | сколько идей из шорт-листа анализировать (1..10) |
| `FACTORY_FEEDBACK_ENABLED` | `true` | петля обратной связи после запуска |
| `FACTORY_FEEDBACK_MAX_CYCLES` | `1` | сколько циклов «отзывы → изменения продукта» допускается (0..5) |
| `FACTORY_STRATEGY_ENABLED` | `true` | пересчёт стратегии (KPI, A/B, `next_action`) на терминальном цикле |
| `FACTORY_SWARM_ENABLED` | `true` | ансамбль анализа рынка (рой) |
| `FACTORY_SWARM_MAX_AGENTS` | `3` | членов роя на идею (1..5); 1 = одиночный агент |
| `FACTORY_SWARM_QA_CANDIDATES` | `3` | кандидатов в турнире патчей (1..5) |
| `FACTORY_SWARM_VERIFIER_AGENTS` | `2` | верификаторов в кворуме (1..5) |
| `FACTORY_SWARM_BUDGET_CALLS` | `6` | отдельная квота LLM-вызовов роя за этап (0 -> рой выключен) |
| `FACTORY_EXECUTOR_WRITE_MODE` | `files` | `files` — полное содержимое файлов, `diff` — unified-diff |
| `FACTORY_EXECUTOR_FALLBACK_PROVIDER` | — | сильная модель для повторной попытки кодинга |
| `FACTORY_PLANNER_PROVIDER` | — | провайдер для планирования (например, `deepseek_reasoner`) |
| `FACTORY_CORS_ORIGINS` | — | CSV Origin для сторонних клиентов; пусто -> CORS выключен |
| `FACTORY_REQUIRE_API_KEY` | `false` | обязательные `X-Tenant-Id` + Bearer для всех `/api/*` кроме `/api/health` |
| `FACTORY_API_RATE_LIMIT_RPS` | `5` | запросов в секунду на ключ (0 -> без лимита) |
| `FACTORY_API_DAILY_QUOTA` | `1000` | суточная квота запросов на ключ (0 -> без лимита) |
| `FACTORY_PRODUCTHUNT_TOKEN`, `FACTORY_NETLIFY_TOKEN`, `FACTORY_VERCEL_TOKEN` | — | внешние интеграции (пусто = dry-run) |
| `FACTORY_PRODUCTHUNT_PUBLISH_ENABLED` | `false` | `true` -> гейт `public_comm` получает unlock `publish:producthunt` (launch-пакет) |
| `FACTORY_PRODUCTHUNT_TOPICS` | — | CSV slug'ов тем PH (`artificial-intelligence,saas`) |
| `FACTORY_PRODUCTHUNT_LAUNCH_URL` | — | URL лендинга для поста; пусто -> адрес деплоя из `state` |
| `FACTORY_OUTREACH_ENABLED` | `false` | проспектинг (раздел 7.4): лиды из карт + письма предприятиям под гейтом `public_comm` |
| `FACTORY_OUTREACH_CATEGORY` | `shop=florist` | категория предприятий в тегах OSM (`key=value`, строгая проверка) |
| `FACTORY_OUTREACH_CENTER`, `FACTORY_OUTREACH_AREA` | — | центр поиска `lat,lon` или город для геокодинга (Nominatim) |
| `FACTORY_OUTREACH_RADIUS_M` | `5000` | радиус поиска, метры (100..50000) |
| `FACTORY_OUTREACH_MAX_LEADS` | `5` | сколько лидов брать в работу (1..50) |
| `FACTORY_OUTREACH_LIVE_SEARCH` | `false` | живой запрос к OSM и справочникам (2GIS/Yelp); `false` — детерминированная выборка без сети |
| `FACTORY_OUTREACH_TIMEOUT_SECONDS` | `10` | таймаут одного запроса к карте (сек), ошибки изолированы |
| `FACTORY_OUTREACH_TOTAL_TIMEOUT_SECONDS` | `0` | общий бюджет времени на все зеркала Overpass (`0` → 2 × таймаут): «все три лежат» стоит один бюджет, а не таймаут × 3 |
| `FACTORY_OUTREACH_MAX_SENDS` | `20` | предохранитель: максимум писем за прогон (1..500) |
| `FACTORY_OPTOUT_PATH` | `./data/optout.json` | список отказов: адреса и `*@домен`, кому письма не отправляются; битый файл = запрет отправки (fail-closed) |
| `FACTORY_OUTREACH_SENT_PATH` | `./data/outreach_sent.json` | сквозной журнал отправок (общий на проекты): кому уже писали; битый файл = запрет отправки (fail-closed) |
| `FACTORY_OUTREACH_SEND_DELAY_SECONDS` | `0` | пауза после каждого реального письма, сек (0 — без паузы; при живой отправке 3-10) |
| `FACTORY_OUTREACH_COOLDOWN_DAYS` | `30` | повторно одному адресату не пишем столько дней (0 — проверка выключена) |
| `FACTORY_OUTREACH_DAILY_LIMIT` | `40` | максимум реальных писем за сутки (UTC) — общий лимит ящика (1..5000) |
| `FACTORY_OUTREACH_DOMAIN_LIMIT` | `3` | максимум писем одному домену за сутки (`*@shop.ru` — один домен) |
| `FACTORY_OUTREACH_ENRICH` | `false` | обогащение контактов: искать e-mail на сайте предприятия (`mailto:` + страница контактов); живая сеть |
| `FACTORY_OUTREACH_ENRICH_TIMEOUT_SECONDS` | `8` | таймаут обогащения одного лида (сек) |
| `FACTORY_OUTREACH_TWOGIS_API_KEY`, `FACTORY_OUTREACH_YELP_API_KEY` | — | второй источник лидов — справочники 2GIS Catalog API 3.0 и Yelp Fusion (обогащение уже найденных карточек); пусто = источник выключен, сеть не трогается |
| `FACTORY_UNSUBSCRIBE_SECRET` | — | секрет HMAC для ссылки отписки в `List-Unsubscribe`; пусто = в письме только `mailto:` |
| `FACTORY_UNSUBSCRIBE_BASE_URL` | — | внешний адрес фабрики для ссылки отписки (`https://factory.example.com`, без слэша на конце); пусто = только `mailto:` |
| `FACTORY_PUBLISH_EMAIL_ACCOUNTS_PATH` | `data/mail_accounts.json` | реестр дополнительных ящиков-отправителей (ротация `MailPool`); файл в `data/` (gitignored) — в нём пароли приложений |
| `FACTORY_PUBLISH_TELEGRAM_TOKEN`, `FACTORY_PUBLISH_TELEGRAM_CHAT_ID` | — | публикация в Telegram после APPROVED `public_comm` |
| `FACTORY_PUBLISH_EMAIL_SMTP_HOST/_PORT/_USER/_PASSWORD/_FROM/_TO` | `587` | SMTP-рассылка (`publish:email` и письма проспектинга) после APPROVED `public_comm`; пусто host/from/to = dry-run |
| `FACTORY_PUBLISH_EMAIL_FROM_NAME` | — | имя отправителя (`From: "Имя <addr>"`), без него письмо чаще уходит в спам |
| `FACTORY_PUBLISH_EMAIL_SMTP_TLS` | `auto` | TLS: `auto` (465 → implicit TLS, остальное → STARTTLS), `ssl`/`implicit`, `starttls`, `none` |
| `FACTORY_ADMIN_TOKEN` | — | ротация ключей без рестарта: `POST /api/admin/reload-settings` + `X-Admin-Token`; пусто = эндпоинт выключен (403) |
| `FACTORY_NOTION__*`, `FACTORY_TELEGRAM__*` | — | Notion (snapshot-режим), уведомления |
| `FACTORY_<PROVIDER>__BASE_URL / API_KEY / MODEL / TIER / ENABLED / MAX_TOKENS` | `max_tokens=8192` | провайдеры LLM; низкий лимит вывода обрезает большие файлы |

Секреты (`.env`) в git не попадают; `.gitignore` исключает `.env`, `.venv/`, `data/`.

## 11. Данные на диске

```
data/
├── checkpoints.sqlite3     # состояние потоков (LangGraph)
├── gates/<gate_id>.json    # гейты (persisted, аудит-трейл решения)
├── optout.json             # список отказов: кому письма больше не отправляются
├── outreach_sent.json      # общий журнал отправок: кому, когда и с какого ящика писали
├── mail_accounts.json      # реестр ящиков-отправителей (пароли приложений; в git не идёт)
└── projects/<project_id>/  # код проекта, README-проекция, state.json
```
Логи и аудит — через [`logging_setup.audit_json()`](src/factory/logging_setup.py).

## 12. Дорожная карта

- [x] **Фаза 0** — LangGraph + checkpointing, гейты, Notion (snapshot)
- [x] **Фаза 1** — Idea Scout (строгий JSON), дедупликация, Planning Council
- [x] **Фаза 2 (фундамент)** — Budget Router, исполнители с `state.json`, QA-совет, веб-дашборд
- [x] **Фаза 3** — реальный хостинг (Netlify/Vercel + git push), агрегатор метрик
  (metrics.json → Plausible → Stripe), отчёты `factory report`, DESIGN-агент,
  независимая верификация вторым агентом
- [x] **Фаза 4 (фундамент)** — Growth-слой: `public_comm`-гейт, `publish_node`,
  коннекторы Telegram, email (SMTP) и Product Hunt (launch-пакет + проверка
  токена; Submit — ручной шаг, т.к. у API v2 нет mutation создания поста)
- [x] **Фаза 5 (фундамент)** — изоляция тенантов (`FACTORY_TENANT_ID`,
  `X-Tenant-Id`, auth, квоты, персист бюджета)
- [x] **Фаза 6A (Product Intelligence)** — анализ рынка до выбора идеи:
  `MarketAnalysis` + `MarketAnalyst`, детерминированный market score,
  market-контекст в гейте `idea_approval`
- [x] **Фаза 6B** — post-launch loop: `FeedbackStore` + `POST /api/feedback`,
  `FeedbackAnalyst` (вердикты гипотез, изменения продукта), гейт
  `product_change`, возврат в `execution` с лимитом циклов
- [x] **Фаза 6C** — стратегия и аналитика: `StrategyReport` (KPI, A/B,
  решения), детерминированный `next_action`, история периодов,
  `GET /api/strategy/{project}`
- [x] **Фаза 7 (swarm-lite)** — ансамбль анализа рынка (медиана, объединение,
  консервативный вердикт, деградация), турнир QA-патчей с тестами как судьёй,
  кворум верификаторов с majority по findings, отдельная квота
  `FACTORY_SWARM_BUDGET_CALLS`
- [x] **Фаза 8 (публичный API)** — scopes-ключи, rate limit RPS/сутки,
  `/api/v1` алиас, асинхронные задания (`202 + job_id`, SSE, webhook с SSRF-guard),
  метрики латентности и JSON-логи, CORS, OpenAPI BearerAuth
- [x] **Фаза 9 (качество кода)** — режим files вместо diff, валидация HTML/JS/
  Python/JSON/CSS до записи, каскад применения патчей (`--3way`, `fuzz`),
  fallback-модель для кодинга, продуктовые задачи и shell-only `test_spec`
- [x] **Фаза 10 (Blue Ocean)** — ERRC-анализ (Eliminate/Reduce/Raise/Create)
  в MarketAnalysis, детерминированная оценка и приоритет голубого океана
  в шорт-листе и гейте идеи
- [x] **Фаза 11 (DCE)** — приёмка макета внешним детерминированным судьёй
  (проект `aidesign`): `build_contract()` собирает `tokens.json`/`rules.json`
  из `DesignSpec` без LLM (семь групп токенов, вложенные цветовые роли, DTCG,
  WCAG-безопасная палитра), `build_artifact_spec()` — спеку экрана только из
  компонентов контракта вместе с авторскими вариантами `loading`/`error`,
  `DceRunner` гоняет `dce baseline` (эталон visual-diff заморожен, переснять —
  `--rebaseline` / `FACTORY_DCE_REBASELINE=true`) + `dce screens` (десять чистых
  гейтов и шесть состояний) на ширинах `FACTORY_DCE_WIDTHS`, вердикт идёт в
  `state.design_contract`, гейт `DESIGN_APPROVAL` и отчёт верификатора;
  `skipped`/`error` — не «зелёный»; ручная приёмка — `factory dce-check PROJECT
  [--rebaseline] [--json]`, бинарь `dce` берётся из PATH (`~/.local/bin/dce`).
  Проверено живым бинарём: 10/10 гейтов и 6/6 состояний (`loading`/`error` —
  `source=authored`), повторный прогон переиспользует эталон, правка макета
  краснит `visual-diff` (6.55% пикселей на 320px, 0.29% на 768px), заглушка
  `TODO` — 80% и `fail`. Уровни 1-3 (`dce run`/`dce eval` не вызываются — LLM
  только через BudgetRouter)
- [x] **Фаза 5+** — ротация API-ключей без рестарта (`/api/admin/reload-settings`,
  fail-closed без `FACTORY_ADMIN_TOKEN`, `hmac.compare_digest`)
- [x] **Фаза 4+** — Product Hunt: launch-пакет с лимитами PH, проверка токена
  (`viewer`), `producthunt.json`/`producthunt.md`, статусы `manual_required`/
  `token_verified`/`token_invalid`. Автопостинга нет: у API v2 нет mutation
  создания поста, Submit в форме `posts/new` — ручной шаг владельца
- [x] **Фаза 12 (проспектинг)** — «ИИ пишет сам, но только с разрешения
  владельца» (раздел 7.4): `PlacesSource` (OSM Overpass + Nominatim, без ключа
  и без `SPEND_APPROVAL`; строгий `TAG_RE`; кэш по QL; сеть изолирована) →
  `Lead` (стабильный `lead-<sha1>`, канал связи, атрибуция ODbL) →
  `Prospector` (персональное письмо по карточке лида, обязательные opt-out,
  `List-Unsubscribe` и раскрытие ИИ) → гейт `PUBLIC_COMMUNICATION` с
  `unlocks=[send_to_customer:<lead_id>]` на каждого адресата → `_publish_outreach`
  в `publish_node` (по каждому лиду `GateRegistry.require`; отказ — записью
  `denied` в `outreach_log`, повторный resume письма не дублирует). Плюс
  `OptOutStore` (`data/optout.json`, отказ по адресу и по домену, fail-closed),
  честные статусы журнала (`suppressed`, `channel_unsupported`) и видимость в
  CLI (`factory leads`) и веб-API (`/api/outreach/{project}`); перебор зеркал
  Overpass (502 «at capacity» → следующее зеркало), дедупликация лидов по e-mail
  и живой пробник `scripts/_outreach_live_probe.py` (6 реальных лидов в Казани)
- [x] **Фаза 12+ (проспектинг до продакшена)** — `services/mail.py` (один
  надёжный SMTP-путь: TLS по порту, повтор 465 ↔ 587 до передачи письма, флаг
  «письмо уже принято», `Message-ID`/`Date`/`From` с именем, человекочитаемая
  ошибка, `probe_smtp()`), общий журнал отправок `services/sentlog.py`
  (`data/outreach_sent.json`: два проекта не напишут одному предприятию дважды),
  троттлинг (пауза, cooldown по адресу, суточный лимит и лимит на домен —
  статусы `duplicate`/`throttled` в журнале), обогащение контактов
  `services/enrichment.py` (`mailto:` + страница контактов, `Lead.email_source`),
  общий бюджет времени на зеркала Overpass, SPA-раздел «Проспектинг» поверх
  `/api/outreach/{project}`, CLI `factory mail-test` для живой проверки ящика
- [x] **Фаза 12++ (проспектинг: справочники, шаблоны, ротация, отписка в один
  клик)** — второй источник лидов `services/directories.py` (2GIS Catalog API +
  Yelp Fusion, обогащение только пустых полей, совпадение по названию, без ключей
  источник выключен, ошибки изолированы), `services/templates.py` (13
  категорийных шаблонов письма: рамка промпта для LLM и детерминированный
  фолбэк), `MailPool` в `services/mail.py` (ротация ящиков из
  `data/mail_accounts.json` по фактической нагрузке за сутки, `sender` в каждой
  записи общего журнала), `services/unsubscribe.py` + `GET/POST /api/unsubscribe`
  (подписанный токен в `List-Unsubscribe`, `List-Unsubscribe-Post:
  List-Unsubscribe=One-Click`, эндпоинт вне API-ключа, `OptOutStore.suppress()`
  по токену), `factory mail-test --all` (проба всего пула ящиков)

## 13. Эксплуатация и проверка

```bash
python -m venv .venv && source .venv/bin/activate
pip install -e ".[dev]"

pytest                                   # 551 тест (включая tests/test_gate_enforcement.py)
FACTORY_AUTO_APPROVE_GATES=true factory demo   # сквозной прогон на mock
factory web                              # дашборд: http://127.0.0.1:8000
```

Минимальная проверка реального LLM-канала (один дешёвый вызов):
`LLMClient(get_settings()).chat([{"role": "user", "content": "Reply: OK"}], provider="deepseek")`.

## 14. Тестовое покрытие

`pytest` — 551 passed. Покрыто: валидация моделей и ранжирование, публичный API
(CORS, scopes, rate limit, `/api/v1`, async jobs, метрики, OpenAPI BearerAuth),
сквозной цикл «идея → рынок → код → публикация → фидбек → стратегия»,
resume-идемпотентность, качество кода (files-режим, валидация HTML/JS/Python,
безопасная запись файлов), QA-files-режим, артефакт-валидация верификатора,
анализ рынка
(детерминированный market score, blue ocean/ERRC-приоритет, market-контекст гейта,
медианная агрегация роя, деградация до 1 агента), турнир QA-патчей (тесты как судья, откат неудачных,
квота вызовов), кворум верификаторов (majority по findings), петля обратной связи
(фидбек → гипотезы → гейт `product_change` → задачи), стратегия и аналитика
(KPI-прогресс, A/B, детерминированный `next_action`, история), DAG-проверка задач,
блокировка protected-действий гейтами, Budget Router (исчерпание квот, эскалация),
фильтр реальности (дубли, регулируемые сферы), mock-LLM (строгий JSON),
веб-слой (`tests/test_web.py`: health, потоки, гейты, сигналы, деплой, статика),
git-патчи (`tests/test_git_patch.py`), приёмка макета DCE (`tests/test_design_contract.py`:
контракт из `DesignSpec`, спека экрана и авторские состояния `loading`/`error`, разбор
`ScreensReport`, `skipped`/`error` как «нет вердикта», замороженный эталон `visual-diff`
(переиспользование, `--rebaseline`, пометка «макет изменился»), ручная команда
`factory dce-check` (коды возврата и `--json`), вердикт в верификаторе — на фейковом
бинаре, без node и браузера), проспектинг (`tests/test_outreach.py`: валидация тега
OSM против инъекции в Overpass QL, фильтр лидов без канала связи и дублей, кэш и
изоляция сети, персонализация письма и фолбэк без LLM, `PermissionDenied` для
pending-гейта / чужого лида / гейта другого типа, `unlocks=[send_to_customer:<id>]`
на каждого адресата, dry-run и `denied` в `outreach_log`, resume без повторной
отправки, список отказов `OptOutStore` (адрес и `*@домен`, идемпотентность и
переживание перезапуска, fail-closed на битом файле и лечение с `.broken`,
блокировка отправки при одобренном гейте), честные статусы журнала
`suppressed`/`channel_unsupported`, видимость — `factory leads` (таблица и
`--json`) и `/api/outreach/{project}` + поля в карточке потока), почтовый путь и
предохранители (`tests/test_mail_outreach.py`: TLS по порту и фолбэк 465↔587,
отсутствие повторной отправки после DATA, отказ логина без перебора портов,
`probe_smtp()`, общий журнал `SentLedger` с fail-closed на битом файле, статусы
`duplicate`/`throttled` в `_publish_outreach`, пауза только после реального
письма, обогащение сайта `LeadEnricher` с `email_source`, `factory mail-test`,
общий бюджет времени зеркал Overpass, наличие раздела «Проспектинг» в SPA),
проспектинг, часть вторая (`tests/test_outreach_plus.py`: шаблоны по категориям —
алиасы OSM и справочников, персонализация и лимиты `render()`, разные тексты у
разных категорий, шаблон как фолбэк и как рамка промпта, дозаполнение половины
JSON от LLM; отписка в один клик — roundtrip подписи и отказ подделанному
токену, `List-Unsubscribe-Post` только при заданном URL, `apply_token()` гасит
адрес, идемпотентен, не отдаёт 500 при сбое стора, `GET` показывает
подтверждение и ничего не меняет, `POST` отписывает, эндпоинт доступен при
`FACTORY_REQUIRE_API_KEY=true`; пул ящиков — чтение реестра и терпимость к битому
файлу, дедупликация отправителей, выбор наименее загруженного за сутки,
`count_today_sender` без dry-run, ротация двух ящиков с `sender` в журнале,
`MailPool.from_settings`, `--all` в `factory mail-test`, `check_login()`, пропуск ящика с `enabled: false`
(`AUTH` + `NOOP` без письма: пароль принят / отклонён — это `auth`, а не
«порт закрыт») и `--login-only`; справочники — 2GIS
контакты и атрибуция, пропуск записей без названия, Yelp только телефонные лиды
и заголовок авторизации, без ключей сеть не трогается, сетевая/HTTP-ошибка → пустой
список, `enrich()` только пустых полей и пропуск чужого бизнеса, слияние с OSM и
дедупликация, живучесть при сломанном справочнике; TLS-контекст SMTP с
корневыми сертификатами (и фолбэк на `certifi`, и подсказка в тексте ошибки).
Реестр ящиков в тестах уводится в `tmp_path` — иначе настоящие пароли из
рабочего `data/mail_accounts.json` утащили бы тест в живую отправку).

## Приложение A. Трассировка «раздел ТЗ → модуль»

| Раздел | Реализация |
|---|---|
| 0 (гейты) | [`domain/gate.py`](src/factory/domain/gate.py), [`services/permissions.py`](src/factory/services/permissions.py) |
| 2.1 / 3.1 (строгий JSON агентов) | [`llm/client.py::complete_json`](src/factory/llm/client.py:172), `domain/*` |
| 4.4 (`state.json`) | [`domain/state.py`](src/factory/domain/state.py) |
| 5.1 (лимит попыток QA) | [`graph/nodes.py::qa_node`](src/factory/graph/nodes.py:246), гейт `HUMAN_ESCALATION` |
| 6.1 (порог трафика) | [`graph/nodes.py::ops_node`](src/factory/graph/nodes.py:299), гейт `HOSTING_UPGRADE` |
| 8.3 (continue/kill) | [`graph/nodes.py::reporting_node`](src/factory/graph/nodes.py:358), гейт `KILL_CONTINUE` |
| 7.4 (проспектинг) | [`services/places.py`](src/factory/services/places.py), [`services/directories.py`](src/factory/services/directories.py), [`domain/lead.py`](src/factory/domain/lead.py), [`agents/prospector.py`](src/factory/agents/prospector.py), [`services/templates.py`](src/factory/services/templates.py), [`services/unsubscribe.py`](src/factory/services/unsubscribe.py), [`services/optout.py`](src/factory/services/optout.py), [`services/sentlog.py`](src/factory/services/sentlog.py), [`services/enrichment.py`](src/factory/services/enrichment.py), [`services/mail.py`](src/factory/services/mail.py), `graph/nodes.py::_plan_outreach` / `_publish_outreach`, `web/app.py::/api/unsubscribe` |
