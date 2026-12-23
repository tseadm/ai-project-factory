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
├── services/       # BudgetRouter, RealityFilter, GateRegistry, Notion, Notifier, Git, Places, Directories, шаблоны писем, отписка
├── agents/          # IdeaScout, PlanningCouncil, TaskExecutor, QACouncil, Growth/Report, Prospector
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
| `factory leads --thread X [--json]` | проспектинг: лиды, черновики писем, журнал отправок, что разрешит гейт |
| `factory mail-test [--to A] [--probe-only] [--login-only] [--json] [--all]` | живая проверка ящика (или всего пула при `--all`): TCP-проба SMTP, проверка пароля приложения (`--login-only`, письмо не уходит) и одно тестовое письмо себе |
| `factory gate list` | все гейты |
| `factory gate decide ID --approve/--reject [--publish/--no-publish]` | решение владельца; для гейта `public_comm` одобрение сразу публикует черновик |
| `factory publish [--gate ID] [--thread X] [--json]` | последняя миля: одобренные черновики уходят в свет (без `--gate` — все одобренные гейты публикации) |
| `factory listen --thread X` | интерактивный режим: решения гейтов в консоли |
| `factory report --thread X [--notify]` | ежедневный отчёт по метрикам без прогона графа (для cron) |
| `factory cost [-p X] [--json]` | сколько денег стоил LLM: сегодня и по потокам (юнит-экономика) |
| `factory storage report [--top N] [--json]` | сколько весит чекпоинт-БД и какие потоки её раздувают |
| `factory storage backup [--keep N] [--json]` | онлайн-бэкап чекпоинт-БД + ротация копий |
| `factory storage vacuum [--json]` | сжать БД (`VACUUM`); занятая живым графом — честный отказ |
| `factory demo` | полный прогон (нужен `FACTORY_AUTO_APPROVE_GATES=true`) |
| `factory web` | веб-дашборд (FastAPI + SPA) на `http://127.0.0.1:8000` |
| `factory dce-check PROJECT [--rebaseline] [--json]` | приёмка макета гейтами DCE вручную, без графа |
| `factory complexity PROJECT [--json]` | сложность продукта по фактам кода: модули, связи между ними, сквозные сценарии (0 — подтверждена, 1 — нет) |

### Ежедневный отчёт по cron

```bash
# 09:00 каждый день — отчёт в лог и в Telegram владельцу
0 9 * * * cd /path/to/terminator && .venv/bin/factory report --thread my-project --notify
```

`report` — read-only: собирает метрики (`metrics.json` → Plausible → `deploy_only`),
просит `ReportAgent` дать рекомендацию и печатает отчёт. Гейт `KILL_CONTINUE`
не создаётся — решение остаётся за владельцем.

### Экономика: сколько стоил LLM

Раньше `data/real/llm_usage.json` показывал `est_cost_usd: 0.0` — цена входа по
умолчанию ноль, токены выхода не считались, а расход не был привязан к потоку.
Теперь деньги считаются ([`llm/pricing.py`](src/factory/llm/pricing.py)):

- **цена** модели по приоритету: `FACTORY_<PROVIDER>__COST_PER_1M_INPUT_USD` /
  `__COST_PER_1M_OUTPUT_USD` → публичный прайс известной модели (`deepseek-chat`,
  `deepseek-reasoner`, `kimi-k2`, `gpt-4o-mini`) → бесплатный эндпоинт (`:free`,
  локальная Ollama) → `unknown` (честное «цена не настроена», а не ноль за факт);
- **стоимость вызова** = вход × цена входа + выход × цена выхода (выход у моделей
  в 3–4 раза дороже — раньше он не считался вовсе);
- **привязка к потоку** — `FactoryGraph.run` оборачивает прогон в `bind_project()`
  (ContextVar), поэтому каждый вызов LLM попадает в копилку потока
  `data/llm_spend.json` (`SpendLedger`), а не только в дневной счётчик.

Что видно владельцу:

```bash
factory cost                 # дневной счётчик провайдеров + расход по потокам
factory cost -p real-10      # один поток: запросы, токены вход/выход, деньги
factory cost --json          # машинный вывод (для дашборда/скриптов)
```

В отчёте `reporting_node` появляется строка `**Расход на LLM:** $… за N запросов
(T токенов)` и сравнение с MRR («окупился» / «пока нет»), а тот же блок пишется
в контекст гейта `KILL_CONTINUE` (`context.economics`) и в состояние (`llm_spend`).
Если у части вызовов цена модели неизвестна, сумма помечается как «оценка снизу»
(`unpriced_requests`) — занижать расход молча нельзя.

### Хранилище чекпоинтов: отчёт, бэкап, сжатие

Чекпоинт-БД растёт монотонно: LangGraph пишет полный снимок состояния на каждый
шаг узла. На живом каталоге это 64 МБ на 16 потоков, из них один `real-10` —
29 МБ. Ни бэкапа, ни ретеншена не было: упавший диск означал потерю всех
потоков, а «сколько весит поток» неоткуда было узнать.

```bash
factory storage report            # размер БД + вес каждого потока + сколько копий
factory storage backup            # копия + ротация (FACTORY_CHECKPOINT_BACKUP_KEEP=5)
factory storage backup --keep 0   # копии копятся, старые не удаляем
factory storage vacuum            # VACUUM после чистки
```

- **бэкап** — [`services/storage.py`](src/factory/services/storage.py) использует
  `sqlite3.Connection.backup()`, а не `cp`: копия согласована с открытыми
  транзакциями, поэтому её можно снимать на работающем графе;
- **ротация** — держим последние `FACTORY_CHECKPOINT_BACKUP_KEEP` копий
  (`checkpoints-YYYYmmdd-HHMMSS.sqlite3`), удалённые имена возвращаются в отчёте,
  ничего не удаляется молча; `keep=0` отключает ротацию;
- **отчёт** — read-only (`mode=ro`), отсутствующая или битая БД не роняет команду,
  а возвращает причину;
- **VACUUM** — если БД занята живым графом, команда честно отказывает, а не висит;
- **тенанты** — `FACTORY_BACKUP_DIR` так же сдвигается в
  `data/tenants/<slug>/backups`, как остальные хранилища (L29).

### Приложение, а не только лендинг: тип продукта, план и манифест зависимостей (L48)

Фабрика была зашита под лендинг: промпт архитектора требовал
`index.html`/`style.css`/`app.js` и «не более 6 задач», `test_spec` проверял вёрстку
grep'ом, а CI не смотрел на зависимости. Продукт с FastAPI (как `real-11`) из такой
идеи получался только вручную. Теперь тип продукта определяется детерминированно,
и от него зависит вся цепочка — план, промпт исполнителя, проектный CI и вердикт
верификатора.

- **тип продукта** — [`services/product_kind.py`](src/factory/services/product_kind.py)
  считает признаки приложения (API, бэкенд, база данных, доступы, интеграции,
  фоновая работа, уведомления, платежи, данные клиента, аналитика, многоарендность,
  поиск и фильтры) и лендинга (предзаказ, «одностраничник»). Порог — 2 признака, а
  если признаки лендинга тоже есть — 5: идея «BarberFlow AI» даёт `app` с шестью
  признаками, идея лендинга остаётся лендингом, идея без описания приложением не
  становится;
- **план** — `PlanningCouncil.product_kind_block()` для приложения требует каркас
  (`app/main.py` с `FastAPI()` и `init_db()`), слой данных, роут + тест на каждую
  функцию, честные границы `201/400/401/404/409`, отказ внешнему сервису без ключа,
  обязательный `requirements.txt` с точными версиями и 6–12 задач; запрет «не более
  6 задач» и требование классов Tailwind в промпт приложения не попадают (у лендинга
  всё как было). `test_spec_rules_block()` для приложения требует pytest-проверки
  поведения (`TestClient`, без `python -c`/`node -e`);
- **детерминированный гейт структуры** — `structure_feedback()` (жёсткий блокер
  наравне с непокрытыми фичами и разорванными контрактами) возвращает план на
  доработку, если в нём нет тестов (`tests/test_*.py|pytest`), манифеста
  (`requirements.txt|pyproject.toml`) или точки входа
  (`app/main.py|FastAPI(|Flask(|Django`);
- **зависимости** — [`services/deps_manifest.py`](src/factory/services/deps_manifest.py)
  статически собирает сторонние импорты (stdlib, локальные модули и dev-пакеты
  отбрасываются), сверяет их с `requirements.txt` по PEP 503-именам с картой
  `import → distribution` (`yaml → PyYAML`, `PIL → Pillow`) и дописывает недостающее
  **только с установленной версией**; пакет, которого нет в окружении, попадает в
  `unresolved`, а не в выдуманную строку;
- **проектный CI** — `detect_checks()` добавляет шаг `deps` между линтом и pytest и
  только если в проекте есть сторонние импорты (лендинг и stdlib-скрипт его не
  получают): красный `deps` перечисляет пакеты вне манифеста, а зелёный говорит
  «`requirements.txt` покрывает сторонние импорты»;
- **верификатор** — DoD проекта проверяет `syntax`, `ruff`, `deps`, а «нет
  автотестов» у приложения стало находкой `error` (у лендинга — по-прежнему `info`).

Живой замер L48 (2025-12) на `real-11` («BarberFlow AI», FastAPI): идея → `app`
(интеграции, фоновая работа, уведомления, платежи, данные клиента, аналитика); промпт
архитектора 6157 символов — с блоком приложения, `requirements.txt`, правилом pytest и
«6–12 задач», без запрета Tailwind; `detect_checks()` в каталоге продукта →
`['syntax', 'ruff', 'deps', 'pytest']`, `deps` зелёный (`missing_requirements: []`),
`pytest -q` — 149 тестов, `ruff check --isolated --select E9,F63,F7,F82,F811,F821,F822,F823`
— чисто.

Третий тип продукта — мобильное приложение (Expo + React Native + jest) — добавлен
в L49, раздел ниже.

### Мобильное приложение: третий тип продукта (L49)

Фабрика делала лендинги и веб-приложения с FastAPI, а идея «мобильное приложение
для записи» всё равно уезжала в Python-бэкенд: ни одного экрана, ни `package.json`,
а проектный CI про JS не знал вовсе. Теперь `mobile` — равноправный третий тип:
Expo (managed) + React Native + TypeScript + jest, с честным npm-манифестом и
честным отказом на деплое.

- **тип продукта** — [`services/product_kind.py`](src/factory/services/product_kind.py)
  знает признаки мобильного приложения (мобильное приложение, платформа, устройство,
  App Store, Google Play, офлайн, пуши, камера, геолокация); мобильные признаки
  проверяются ПЕРВЫМИ, поэтому идея с бэкендом, но для телефона, получает `mobile`,
  а тот же бэкенд без мобильных признаков остаётся `app`;
- **план** — `PlanningCouncil.product_kind_block()` для мобильного требует каркас
  (`package.json` со скриптами `test`/`start`, `app.json`, `App.tsx`, `tsconfig.json`,
  `babel.config.js`), экран на функцию в `src/screens/<Name>Screen.tsx`, навигацию
  `@react-navigation/native`, хранение на устройстве поверх
  `@react-native-async-storage/async-storage`, `testID` у интерактивных элементов,
  `__tests__/*.test.tsx` на `@testing-library/react-native`, jest-пресет
  `jest-expo`, 6-12 задач и прямой запрет планировать APK/IPA, App Store/Google Play
  и пуши через FCM/APNs — «СБОРКА НЕ ЗАПУСКАЕТСЯ» (Xcode и Android SDK в фабрике
  нет, и делать вид, что есть, нельзя);
- **test_spec** — `test_spec_rules_block()` для мобильного запрещает `npm test`,
  `npx jest`, `npx tsc`: в рабочей копии нет `node_modules`, такие проверки падали
  бы всегда; вместо них `test -f src/screens/…` и `grep -q` по `testID`/подписям;
- **гейт структуры** — `structure_feedback()` для мобильного требует манифест
  (`package.json`), точку входа (`App.tsx`/`app.json`/`expo-router`), тесты
  (`__tests__/`|`*.test.tsx`|`jest`) и экраны; неполный план возвращается на
  доработку жёстким блокером, как и у веб-приложения;
- **зависимости JS** — [`services/npm_manifest.py`](src/factory/services/npm_manifest.py)
  статически собирает импорты (включая `require` и `jest.requireActual`, включая
  сами тесты — иначе `@testing-library/react-native` и `jest-expo` не попали бы в
  манифест), отбрасывает встроенные модули node и локальные модули/алиасы (`@/`,
  `~/`, `src/`, `components/`) и сверяет с `package.json`
  (`dependencies` + `devDependencies`). Версии не выдумываются;
- **проектный CI** — `detect_checks()` добавляет шаги `js_syntax` (только
  `.js/.mjs/.cjs`: JSX и TypeScript node не разбирает, и врать «синтаксис проверен»
  нельзя), `npm_deps` и `npm`. `node --check` на stdin — это CommonJS, поэтому файл
  `.js` при ошибке «Cannot use import statement outside a module» перепроверяется
  как `--input-type=module`, и только потом становится красным. Отсутствие
  `node_modules` — `env_issue` («нужен `npm ci`»), а не вина модели;
- **исполнитель** — `TaskExecutor` получает `product_kind` из идеи (до первого
  коммита в рабочей копии файлов ещё нет, и по ним тип не угадать) и вставляет
  `MOBILE_RULES` (компоненты React Native вместо HTML, `StyleSheet`, точные версии,
  `dependencies` против `devDependencies`) вместе с блоком `package.json`;
  `_required_paths()` теперь понимает `.tsx`/`.jsx` (раньше `App.tsx` обрезался до
  `App.ts`: суффиксы перебирались от короткого, без правой границы);
- **верификатор** — «у мобильного приложения нет автотестов» — находка `error`
  (jest-файлов нет вовсе), а «тесты есть, но `node_modules` не установлены» — `info`;
  DoD проекта гоняет `syntax`, `ruff`, `deps`, `js_syntax`, `npm_deps`, `npm` и
  пропускает `npm`, если `js_syntax`/`npm_deps` уже красные (не сыпать тремя
  находками про одно и то же);
- **деплой** — честный отказ: `platform="mobile"`,
  `reason="mobile_store_not_configured"`. Фабрика не публикует в App Store/Google
  Play (нужны сертификаты, аккаунт разработчика и сборка Xcode/EAS), поэтому вместо
  ложного «задеплоено» пишется `MOBILE_RELEASE.md` с шагами (`npm ci` →
  `npx expo start` → `npx eas build --platform android|ios` → `npx eas submit`), а
  отчёт не штрафует проект за этот отказ (как за `backend_not_hosted`).

Живой замер L49 (2025-12) на идее «мобильное приложение для записи» (Expo,
запись, напоминания): идея → `mobile` (признаки: мобильное приложение, платформа,
устройство), промпт архитектора 6049 символов — с Expo/React Native, `app.json`,
`package.json`, `jest` и требованием `__tests__`; блок типа 2289 символов, правила
`test_spec` 932 символа (запрет `npm test`/`npx jest`/`npx tsc`, разрешён
`test -f`); `detect_checks()` на каталоге-образце (Expo, `App.tsx`,
`src/screens/BookingScreen.tsx`, `babel.config.js`, `__tests__/booking.test.tsx`)
→ `['ruff', 'js_syntax', 'npm_deps', 'npm']`: `js_syntax` зелёный (1 файл),
`npm_deps` зелёный («`package.json` покрывает сторонние импорты»), `npm` —
`env_issue` («`node_modules` не установлены (нужен `npm ci`) — тесты JS-проекта не
запускались»); убранный из `package.json` `expo` даёт красный
`npm_deps`: «сторонние импорты вне package.json: expo»; `broken.js` с
`const a = ;` — «broken.js: SyntaxError: Unexpected token ';'»; блок правил
исполнителя 1427 символов, `MOBILE_RELEASE.md` — 718.

### Пофайловая запись задачи: объём задачи больше не равен одному ответу (L50)

Разбор «почему фабрика делает простые продукты» упёрся в самую скучную стену:
исполнитель просил вернуть **ПОЛНОЕ содержимое всех файлов задачи одним JSON**, а
один ответ модели ограничен `max_tokens` (8192 по умолчанию). На real-10 ответ
обрезался, JSON рвался, ретрай просил то же самое — объём задачи упирался в один
вызов модели, а не в её умение писать код. Теперь задача режется на вызовы (L50).

- **план файлов** — [`services/file_plan.py`](src/factory/services/file_plan.py):
  первый дешёвый ответ — `{"files": [{"path", "purpose"}]}` (десяток строк вместо
  мегабайта кода). `clean_relative_path()` приводит путь к относительному
  (`./a.py`, `/a.py`, `` `a.py` ``), а абсолютный выход из проекта, каталог вместо
  файла и `http://…` отвергает **до** вызова модели, а не в `write_files()` —
  иначе модель тратит весь ответ на путь, который git всё равно не примет;
- **обязательные файлы** — `normalize_plan()` убирает дубли, дописывает пути,
  которые `test_spec` проверяет через `test -f`, и держит их в плане даже когда
  лимит (`MAX_FILES_PER_TASK = 14`) уже выбран: забытый моделью файл теста больше
  не проваливает задачу на пустом месте;
- **один файл = один вызов** — `_write_per_file()` → `_write_each_file()` →
  `_generate_one_file()`: на каждый файл свой промпт (`one_file_prompt()`: задача,
  назначение файла, список остальных файлов, имена в уже написанных файлах,
  текущее содержимое этого файла до 3000 символов, правила) и свой бюджет ответа.
  В промпт файла идёт **имя** уже написанного файла и объявленные в нём символы
  (`_symbols_block()`), а не его текст — чужой код в контекст не переливается;
- **свой ретрай и свой ремонт** — `PER_FILE_ATTEMPTS = 2` на файл: пустой ответ
  или синтаксическая ошибка переспрашивает **только этот файл**, уже записанные
  файлы не переписываются; кривой Python лечится точечным `_repair_syntax()` без
  нового вызова «напиши файл». Файл, который так и не стал валидным, валит задачу
  честно (`файл … не сгенерирован за 2 попытки`) и откатывается;
- **гейт и коммит прежние** — `_verify_written()` (`test_spec`, `ruff --fix`,
  `autofix_requirements`, проектный CI) и один `commit_all()` на задачу; красный
  гейт откатывает рабочую копию, а текст прошлой попытки уходит в следующий план
  (`=== ПРОШЛАЯ ПОПЫТКА ЗАДАЧИ ПРОВАЛИЛАСЬ ===`) и в `current` соответствующего
  файла — модель правит свой текст, а не сочиняет заново (урок real-10);
- **включение** — `EXECUTOR_WRITE_MODE=per_file` (по умолчанию остаётся `files`:
  пофайловый режим — это N+1 вызов модели вместо одного и он дороже по токенам,
  поэтому переключает владелец).

Живой замер L50 (2025-12, [`scripts/_l50_prompt_probe.py`](scripts/_l50_prompt_probe.py)
на реальном репозитории real-11, задача «модели и БД», 4 файла: `app/config.py`,
`app/db.py`, `app/models.py`, `requirements.txt`): `files`-режим — один промпт на
16151 символ и **весь ответ в одном JSON**; `per_file` — план 2467 символов,
правила файла 1777, промпты файлов 4517 / 3767 / 5968 / 3053, сумма 19772 символа
за 5 вызовов (+22% входа, зато у каждого файла свой выходной лимит и свой ретрай).

### Карта проекта вместо снапшота 40×80 (L51)

Вторая стена того же разбора: контекст. `_build_prompt()` клал в промпт
`git.snapshot(max_files=40, per_file=80, focus=…)` — **3200 строк чужих файлов,
обрезанных по 80 строк**, и ровно так же обрезанным приходил файл самой задачи:
на real-11 `app/routers/appointments.py` (7422 символа) модель видела первые 2612,
а «перепиши файл целиком» означало «потеряй его хвост». Теперь контекст собирается
детерминированно из индекса ([`services/symbol_index.py`](src/factory/services/symbol_index.py)):

- **что где объявлено** — `build_index()` обходит до 200 файлов (`project_files()`
  с обрезкой `node_modules`, `.venv`, `dist`, `.expo`, `android`, `ios`,
  `state.json`/`design.json` и прочих артефактов фабрики) и достаёт по каждому
  модулю: число строк, объявления верхнего уровня (`def name(args)` через
  `ast.unparse`, `class Name`, `КОНСТАНТА`) и связи по импортам;
- **связи, а не текст** — `ImportEdge(target, names)` считается и в прямую, и в
  обратную сторону (`imported_by`): «кто меня импортирует» — главный вопрос при
  правке общего модуля. Внешние пакеты (`fastapi`, `pydantic`) в граф не попадают,
  относительные импорты (`from .db import get_session`) разворачиваются в путь
  проекта; для JS/TS те же связи достаются регулярками (`import … from`, `require`,
  динамический `import()`);
- **карта + звёздочка на файлах задачи** — `index_block()` печатает компактный
  список файлов (не больше 35% бюджета, остаток — «… (+N)») и блоки модулей;
  модули, которых касается задача, помечаются `--- ★ path` и идут первыми, а под
  жёстким лимитом сжимаются до одной строки (`_compact_module()`) — файл задачи не
  выпадает из контекста никогда;
- **файлы задачи — целиком** — `focus_contents_block()` отдаёт ПОЛНЫЙ текст до 5
  файлов задачи (12000 символов на файл, 20000 на всё), а не первые 80 строк;
  остальной проект описан объявлениями. Это осознанный размен: контекст растёт,
  но растёт он полезным содержимым;
- **кого считать «файлами задачи»** — сначала пути из `test_spec`/описания
  (`_task_paths()`), потом `relevant_paths()`: токены задачи (латиница ≥ 4 символов,
  без стоп-слов) сверяются с именем файла (+3), каталогом (+1) и объявленными
  именами (+3), порог 3 отсекает случайные совпадения вроде «routers»;
- **пофайловый режим тоже видит проект** — `_per_file_rules()` добавляет карту
  объявлений на 2500 символов (`PER_FILE_INDEX_CHARS`, без списка файлов), иначе
  файл, написанный вторым, не знает имён из уже существующих модулей;
- **откат** — любое исключение в `_project_context()` возвращает старый
  `git.snapshot(40×80)`, а если недоступен и он — строку «контекст проекта
  недоступен»: контекст вторичен и не может провалить задачу.

Живой замер L51 (2025-12, [`scripts/_l51_index_probe.py`](scripts/_l51_index_probe.py)
на real-11, задача «идемпотентность записи и журнал аудита»): было — снапшот 12 719
символов, из них файлы задачи 4 868 (обрезаны); стало — карта 47 модулей на 5 866
символов + полные файлы задачи 16 773, всего 22 639 символов, при этом полезный
объём (текст правимых файлов) вырос в 3,4 раза и больше не обрезан. Карта для
пофайлового режима — 2 381 символ.

### Класс задачи «инфраструктура»: свой бюджет попыток (L52)

Третья стена разбора «почему фабрика делает простое, но не сложное» — **бюджет
попыток**. Он был один на все задачи: `max_task_retries` = 3 захода исполнителя,
`PER_FILE_ATTEMPTS` = 2 попытки на файл. Для «добавить кнопку» этого хватает. Для
«идемпотентность записи и журнал аудита» (real-11, T8) — нет: она меняет схему БД,
роут, модель и тесты, первые два захода уходят на выяснение контракта, а не на код.

Теперь исполнитель различает **класс задачи**
([`services/task_class.py`](src/factory/services/task_class.py)):

- **детерминированно, без LLM-судьи** — по тексту задачи (`title` + `description` +
  `acceptance_criteria` + `test_spec`): от класса зависит только бюджет попыток, а
  не вкусовые решения, и решение должно быть проверяемо тестами;
- **сильные признаки** — миграции, идемпотентность, доступ и роли, транзакции и
  блокировки: без них продукт не «работает чуть хуже», а теряет данные или падает
  под нагрузкой, поэтому одного такого признака достаточно;
- **слабые складываются** (порог 2) — ретраи и таймауты, очереди и фоновая работа,
  журнал и аудит, конфигурация окружения: «вынести настройки в `.env`» само по себе
  остаётся обычной фичей;
- **бюджет** — инфраструктурная задача получает `infra_task_attempts` (по умолчанию
  6) заходов исполнителя и 3 попытки на файл вместо 2; явно увеличенный базовый
  бюджет уважается (`max(base, infra)`), уменьшить его класс не может;
- **объяснимость** — в `run.notes` успешной инфраструктурной задачи пишется
  «инфраструктура (признаки: …)»: в отчёте видно, почему ей дали больше заходов.

Настройка — `FACTORY_INFRA_TASK_ATTEMPTS` (`Settings.infra_task_attempts`), проводка:
`GraphDeps.infra_task_attempts` → `TaskExecutor(infra_attempts=…)`.

### Реальные внешние проверки продукта (L53)

Четвёртая стена разбора «почему фабрика делает простое, но не сложное» — **проектный
CI статический**. [`services/project_check.py`](src/factory/services/project_check.py)
разбирает файлы, гоняет ruff и pytest, но не ставит зависимости, не собирает образ, не
перезапускает инициализацию схемы и не открывает страницу. Живые прогоны показали
четыре класса дефектов, которых он не видит:

- **зависимости не ставятся с нуля** — `npm ci` падает на расхождении `package.json`
  и `package-lock.json`, и это выясняется только на деплое;
- **`Dockerfile` не собирается** — `docker build` падает на отсутствующем файле или
  неверной инструкции, а хостинг отвечает 500 уже после публикации;
- **инициализация схемы не идемпотентна** — второй запуск `init_db()` падает на
  «table already exists»: продукт поднимается один раз и ломается на рестарте
  (real-11: `app/db.py: init_db()`);
- **страница падает в браузере** — `TypeError` в консоли и белый экран, которых
  юнит-тесты не видят.

Проверки живут в
[`services/external_checks.py`](src/factory/services/external_checks.py) и запускаются
верификатором (`_check_external`) один раз на раунд, а не после каждой задачи:
`npm ci` и `docker build` — минуты, в потасковый гейт они не влезают.

- **что применимо — решается по файлам**: `package.json` + `package-lock.json` →
  `npm_ci`; `Dockerfile` → `docker_build`; найденная по AST функция инициализации
  (`init_db`, `init_database`, `create_tables`, `init_schema`, `ensure_schema`) →
  `idempotent_init`; стартовая страница (`index.html`, `static/index.html`,
  `public/index.html`, `web/index.html`) → `playwright_page`;
- **двойной запуск схемы идёт в копии проекта** (без `.git`/`node_modules`/`*.db`):
  вердикт не зависит от прошлого прогона, рабочая копия остаётся чистой;
- **честное «не запускалась»** (`ran=False`) вместо ложного провала: нет `npm`,
  `docker`, playwright, chromium или сети (оффлайн-падение `npm ci` — окружение, а не
  код) — находки нет, в `checks_run` пишется `external:<имя>:skipped`;
- **провал — находка `error`** в области `functional` с говорящим заголовком
  («Зависимости не ставятся с нуля (`npm ci`)», «`Dockerfile` не собирается»,
  «Инициализация схемы не идемпотентна», «Стартовая страница падает в браузере») и
  логом команды; образ после `docker build` удаляется (`docker rmi -f`), чтобы не
  съесть диск;
- **настройка** — `FACTORY_EXTERNAL_CHECKS` (`Settings.external_checks`, по умолчанию
  `true`); проводка: `GraphDeps.external_checks` →
  `IndependentVerifier(external_checks=…)`. В самом классе и в `GraphDeps` по
  умолчанию выключено — включает граф по настройке, иначе юнит-тесты верификатора
  тянули бы живой браузер и докер.

Живой замер на `real-11`: `idempotent_init: ок — app.db.init_db() дважды — ок`,
`docker_build` и `playwright_page` — «не запускалась» (на этой машине нет docker и
скачанного chromium).

### Сложность продукта: контракты и e2e вместо числа зелёных тестов (L54)

Пятая стена разбора «почему фабрика делает простое, но не сложное» — **измерение**.
Единственной мерой готовности было «сколько `test_spec` зелёные», и она врёт: лендинг
из одного `index.html` с двадцатью проверками `test -f index.html` выглядит так же
успешно, как продукт из двадцати модулей. Зелёный тест говорит «команда вернула 0»,
а не «продукт сложный».

[`services/complexity.py`](src/factory/services/complexity.py) считает сложность по
фактам кода, без LLM и без сети:

- **`modules`** — модули продукта (без тестов, конфигов и вендоров);
- **`contracts`** — связи между модулями: кто кого импортирует (роуты → сервисы →
  модели). Это швы, по которым продукт собирается;
- **`broken`** — нарушенные контракты: импорты локальных имён, которых в этих
  модулях нет ([`services/import_audit.py`](src/factory/services/import_audit.py));
- **`e2e`** — сценарии, которые ходят через несколько модулей разом: HTTP-клиент
  приложения (`TestClient`, `httpx`, `requests`) или браузер (playwright), плюс файлы
  с именем сценария (`e2e`, `test_flow`, `test_smoke`, `test_integration`);
- **`tests`** — все тестовые функции проекта: считаются, чтобы честно сравнить с
  `e2e`, но мерой сложности НЕ являются.

Вердикт `confirmed` — модулей продукта не меньше двух, связи есть, они не нарушены и
есть хотя бы один сквозной сценарий. Иначе продукт признан простым, и причина названа:
один модуль, модули не связаны, контракты разорваны или сценариев нет.

- **в отчёте** (`reporting_node`) после строки о качестве появляется
  «**Сложность продукта:** модулей 22, связей между ними 50, e2e-сценариев 87,
  тестовых функций 149 — сложность подтверждена», замер уходит в `state["complexity"]`
  и в контекст гейта `kill_continue`;
- **`factory complexity PROJECT [--json]`** — тот же замер вручную: код возврата 0 —
  сложность подтверждена, 1 — нет, 2 — каталога проекта нет.

Живые замеры: `real-11` — 22 модуля, 50 связей, 0 нарушенных, 87 сквозных из 149
тестовых функций (подтверждено); сама фабрика — 109 модулей, 305 связей, 439 сквозных
из 1137. Веса `quality_score` не менялись: компонент `contracts` у него уже есть, а
суммы проверяются тестами.

### Хостинг продукта с бэкендом: `render.yaml` и Render API

Netlify/Vercel умеют только статику. Продукт с FastAPI/Flask (а фабрика делает
именно такие: `app/main.py` + `requirements.txt`) уезжал туда же: HTML
открывался, а `/api/...` возвращал 404 — деплой «успешный», продукт нерабочий.
Теперь бэкенд определяется до деплоя (L32).

- **детект** — `detect_backend()` ищет `FastAPI(...)`/`Flask(...)` вне `tests/`,
  `scripts/`, `.venv`: тесты создают `FastAPI()` для `TestClient`, и такой
  «бэкенд» хостить не нужно. Точка входа и команда старта выводятся
  детерминированно: `app/main.py` → `uvicorn app.main:app --host 0.0.0.0 --port $PORT`;
- **манифесты** — в каталог продукта пишутся `render.yaml` (free web service,
  `buildCommand: pip install -r requirements.txt`, `startCommand`, `PYTHON_VERSION`)
  и `Procfile`, так что бэкенд поднимается одной кнопкой в Render;
- **честный отказ** — без `FACTORY_RENDER_API_KEY`, без `FACTORY_HF_TOKEN` и без
  `FACTORY_VERCEL_TOKEN` деплой возвращает `ok: false, reason: backend_not_hosted` и
  пустой URL: статикой бэкенд не заменить, и «зелёный» деплой здесь был бы ложью.
  В отчёте потока это сказано отдельной строкой, а штрафа «деплой не удался» в оценке
  качества нет — причина в ключе, а не в сломанном деплое. С `FACTORY_VERCEL_TOKEN`
  или `FACTORY_HF_TOKEN` отказ честным уже не является: бэкенд уходит в serverless
  (L43) или в docker-контейнер Spaces (L45). Карты не требует только serverless:
  бесплатный аккаунт HF на `sdk: docker` отвечает `402` («Docker Spaces on free
  cpu-basic requires a PRO subscription»), и это названо `reason: hf_pro_required` —
  поэтому фактический бесплатный путь бэкенда сейчас Render → serverless Vercel
  (живой замер 2025-12: `platform=vercel`, продукт `real-11` отвечает 200);
- **реальный деплой** — с ключом: `GET /v1/owners` (или `FACTORY_RENDER_OWNER_ID`),
  поиск сервиса по имени проекта, `POST /v1/services` (free plan, python, ветка
  из git), `POST /v1/services/{id}/deploys`, затем `GET /v1/services/{id}` →
  `https://<name>.onrender.com`. Имя сервиса стабильно для проекта (имя + хеш),
  поэтому повторный деплой переиспользует сервис, а не плодит новые;
- **без git-remote** — Render собирает из Git, поэтому `reason: no_git_remote`
  вместо выдуманного URL: сначала `FACTORY_GIT_REMOTE_URL` + push;
- **секрет не уходит в Render** — `FACTORY_GIT_REMOTE_URL` обычно с токеном
  (`https://x-access-token:ghp_…@github.com/…`), чтобы push работал без пароля, а Render
  получает поле `repo` в теле запроса. [`_public_repo_url()`](src/factory/services/deployer.py)
  вырезает логин/токен перед вызовом API (L41): в `POST /v1/services` уходит чистый
  `https://github.com/owner/repo.git`, ssh-адрес `git@github.com:owner/repo.git` не ломается
  (он и так без userinfo) — иначе токен ехал бы в чужой сервис и оттуда в его логи;
- **отказ Render сказан словами владельца** — `POST /v1/services` отвечает не только
  «имя занято»: HTTP 402 `Payment information is required` значит «в аккаунте Render нет
  карты» (её требуют и для free-плана), а HTTP 400 `repository URL is invalid or
  unfetchable` — «Render не читает репозиторий» (приватный репо без GitHub App).
  [`render_refusal()`](src/factory/services/deployer.py) раскладывает текст ответа в
  машинную причину (`render_billing_required` / `repo_unfetchable`), `DeployResult.log`
  получает подсказку с адресом биллинга и полный текст ответа (400 символов вместо 200),
  а перебор имён сервиса останавливается на первом таком отказе (L42);
- **статика не тронута** — у продукта с бэкендом `netlify.toml`/`vercel.json`
  больше не пишутся (мусор в репозитории), статический путь прежний;
- **бэкенд без карты (L43)** — Render требует карту даже на free-плане (402), поэтому
  отказ Render или его отсутствие больше не оставляют продукт без URL: бэкенд уезжает
  в serverless-функцию Vercel (`api/index.py` + `vercel.json` с rewrite `/(.*)` →
  `/api/index`), где FastAPI-приложение работает как ASGI-функция и карта не нужна.
  [`serverless_adapter()`](src/factory/services/deployer.py) пишет адаптер, который
  импортирует `app.main:app` из каталога продукта, а если в коде есть относительный
  SQLite (`sqlite:///./…`), то до импорта делает `os.chdir("/tmp")` — иначе в
  serverless (там `/var/task` только для чтения) приложение падает на импорте;
- **пресет Vercel снимается до деплоя** — авто-детект ставит проекту `framework: fastapi`
  и включает Vercel Authentication: пресет поднимает `app/main.py` сам, мимо адаптера
  (CWD=/var/task → 500 `FUNCTION_INVOCATION_FAILED`), а защита отдаёт 302 вместо
  ответа API. [`_vercel_ensure_project()`](src/factory/services/deployer.py) делает
  `PATCH /v9/projects/{name}` с `{"framework": null, "ssoProtection": null}` до
  публикации, а если проекта ещё нет (404) — деплой повторяется после его создания;
- **деплой ждёт сборку** — `GET /v13/deployments/{id}` до `READY`, состояние `ERROR`
  даёт `reason: vercel_build_failed` (без исключения наружу), HTTP-отказ на создании
  деплоя не повторяется — второго POST нет;
- **честно про данные** — на serverless SQLite живёт в `/tmp` и теряется между
  инстансами: это площадка для демо и проверки API, а не для постоянной базы;
- **per-project публичный репозиторий (L44)** — `gitCredentialId` Render через API
  не принимает (`GET /v1/git-credentials` → 404), а GitHub App для приватного
  репозитория подключается только руками в дашборде. Поэтому проект можно положить
  в отдельный публичный репозиторий: `FACTORY_RENDER_PUBLIC_REPO=https://github.com/owner/{project}`
  (или родительский `https://github.com/owner` — слаг проекта добавится последним
  сегментом), [`render_public_repo_url()`](src/factory/services/deployer.py) разворачивает
  шаблон по проекту, ветка продукта пушится туда `git push --force` с токеном
  (`FACTORY_RENDER_PUBLIC_REPO_TOKEN`, либо креды уже в шаблоне — [`repo_push_url()`](src/factory/services/deployer.py)),
  а `POST /v1/services` получает адрес без кредов (тот же `_public_repo_url`). Push не
  прошёл → `reason: public_repo_push_failed` с адресом репозитория и без токена в логе,
  и, если задан `FACTORY_VERCEL_TOKEN`, бэкенд всё равно уезжает в serverless (L43);
- **docker-контейнер на Hugging Face Spaces (L45)** — третий путь для бэкенда:
  если Render требует карту (402), а serverless-лимиты Vercel (10 с на функцию,
  `SQLite` в `/tmp`) не подходят, продукт уезжает docker-контейнером в Space. Фабрика
  сама пишет `Dockerfile`, если у продукта его нет (`python:3.12-slim`,
  `pip install -r requirements.txt` или минимальные зависимости фреймворка,
  `EXPOSE 7860`, старт командой из [`BackendSpec`](src/factory/services/deployer.py)),
  и `README.md` с YAML-фронтматтером Space (`sdk: docker`, `app_port: 7860`, `title`,
  `emoji`, `colorFrom`/`colorTo` — без него Space не стартует), поэтому старый
  фронтматтер продукта заменяется, а не дублируется. Дальше
  `POST /api/repos/create` (`type: space`, `sdk: docker`, `private` из
  `FACTORY_HF_PRIVATE`, `organization` — если токен принадлежит организации из
  `whoami-v2`), ветка продукта пушится `git push --force` в
  `https://hf:<token>@huggingface.co/spaces/<owner>/<name>` (`FACTORY_HF_TOKEN`,
  `FACTORY_HF_NAMESPACE` — пусто → владелец токена), затем `GET /api/spaces/...`
  ждёт `runtime.stage == RUNNING` и отдаёт `https://<owner>-<name>.hf.space`.
  Причины отказа честные: `hf_token_rejected`, `hf_space_create_failed`,
  `hf_pro_required` (бесплатный аккаунт HF получает `402` на docker-Space — нужна
  подписка PRO, живой замер 2025-12), `hf_space_push_failed`,
  `hf_space_not_running`, `hf_deploy_error`; токен не попадает
  ни в тело запросов, ни в лог ([`mask_credentials()`](src/factory/services/git_service.py)
  вырезает `***@` из текста git), `Dockerfile` продукта не перезаписывается, а при
  заданном `FACTORY_VERCEL_TOKEN` отказ HF, как и отказ Render, уводит бэкенд в
  serverless с видимой причиной в логе.

Живой замер L41 на продукте `real-11`: ветка `project/real-11` запушена в приватный
репозиторий владельца, `factory deploy real-11` отвечает `FAIL platform=render dry=True`,
`reason: backend_not_hosted` за 4.6 с (Render-ключ не настроен — сеть не трогается вообще);
`_public_repo_url(FACTORY_GIT_REMOTE_URL)` сжимает настроенный адрес с токеном 92 → 51 символ
и не оставляет `@` в netloc; `_git_remote()` продукта возвращает чистый
`https://github.com/gafuradm/ai-factory-projects.git`, а `_git_branch()` — `project/real-11`
(та самая ветка, куда пушит `ops_node`; в общем `main` лежит статический продукт другого
потока, и деплой с веткой `main` собрал бы чужой код).


Живой замер L42 на настоящем Render API (ключ владельца, приватный `ai-factory-projects`):
`POST /v1/services` отвечает `400 {"message":"passed in repository URL is invalid or
unfetchable…"}`. До правки фабрика показывала `reason: service_failed`, обрезала текст
ответа до 200 символов (вся суть — «Accepted formats…» и ссылка на биллинг — отрезалась)
и успевала сделать 3 POST, по одному на каждое имя-кандидат. После правки —
`reason: repo_unfetchable`, ровно один POST, 1.9 с вместо 3.5 с, в логе подсказка
«приватный репо подключается к Render через GitHub App (Configure account)» и полный
ответ Render. Тот же запрос на публичном репозитории проходит проверку `repo` и получает
`HTTP 402 Payment information is required` → `render_billing_required`: у аккаунта Render
не привязана карта, а без неё Render не создаёт сервис даже на free-плане.

Живой замер L43 на продукте `real-11` (ключи Render и Vercel владельца, карты в Render нет):
`factory deploy real-11` в том же виде, что у пользователя, отвечает
`ok=True platform=vercel dry_run=False time=24.7 c`, лог — «Render отказал (repo_unfetchable)
→ serverless `dpl_HVkmqF9ZoSxj6UXB62HJ2MiS93Uq`: `app.main:app` через `api/index.py`,
files=43, skipped=1» (пропущен бинарный `salon.db`), URL `https://real-11.vercel.app`.
Публичная проверка: `/health → HTTP 200 {"status":"ok"}`, `/api/analytics/summary → HTTP 200
{"total":0,…}`, `/api/payments/health → HTTP 200 {"status":"ok"}` — бэкенд с базой работает
без карты. До правки тот же продукт получал `backend_not_hosted` и пустой URL.

Живой замер L44 на настоящем GitHub и Render API (`FACTORY_RENDER_PUBLIC_REPO=
https://github.com/gafuradm/{project}`, токен владельца из `FACTORY_GIT_REMOTE_URL`):
`factory deploy real-11` отвечает `ok=False platform=render reason=public_repo_push_failed`
за 2.1 с, лог — «git push в https://github.com/gafuradm/real-11 не прошёл: remote: Repository
not found» (публичного репозитория проекта ещё нет), токена в логе нет,
`GET /v1/services` до и после — пустой список: до Render не ушло ни одного `POST /v1/services`.
Публичный репозиторий Render читает (`scripts/_render_public_probe.py` → `HTTP 402
Payment information is required`), то есть после создания публичного репо остаётся только
карта в аккаунте Render — до неё сервис не создаётся даже для публичного кода.

Повторный живой замер L44 после того, как публичный репозиторий
`https://github.com/gafuradm/real-11` создан (ветка `project/real-11`, 41 файл, коммит
`9f53de1`; секретов и `salon.db` в ветке нет — проверено `git grep` по токенам и именам):
`factory deploy real-11` отвечает `ok=False platform=render reason=render_billing_required`
за 5.9 с, лог — «Render требует карту в аккаунте (HTTP 402) — даже для free-плана», push
ветки в публичный репо прошёл (причина отказа — уже биллинг, а не `public_repo_push_failed`),
токена в логе нет, `GET /v1/services` до и после — пустой список: `POST /v1/services` был
один и отклонён по оплате. Отдельная проверка того же репо мимо фабрики
(`POST /v1/services` с `repo: https://github.com/gafuradm/real-11.git`, `branch:
project/real-11`) даёт тот же `HTTP 402`, тогда как приватный репозиторий давал
`400 repository URL is invalid or unfetchable` — значит проверка `repo` на публичном
репозитории проекта пройдена, и единственный оставшийся блокер — карта в Render.
Замечание по сети: из этого окружения `github.com:443` отвечает нестабильно (первый push
упал с `Empty reply from server` за 62 с, `git ls-remote` через HTTPS то висит, то
отдаёт ветку), поэтому ветка была запушена и по SSH (`~/.ssh/gafuradm_key`), а следующий
`factory deploy` прошёл уже по HTTPS.

Живой замер L45 (Hugging Face Spaces) снят на настоящем аккаунте через системный прокси
машины (`scutil --proxy`: HTTP/HTTPS/SOCKS на `127.0.0.1:12450`). Напрямую из терминала
`huggingface.co` не открывается — подменённый DNS (`118.193.240.37` и IPv6-префикс
Facebook `2a03:2880:f10e:83::`), TLS рвётся по SNI, `DoH` у `dns.google`, `1.1.1.1` и
`cloudflare-dns.com` заблокирован (`scripts/_hf_space_probe.py`, там же
`httpx.ConnectTimeout` ~30 с) — но через тот же прокси `GET /api/whoami-v2` отвечает `401`
без токена и `200` (`gafuradm09`) с токеном владельца. Токен владелец создал в браузере
(fine-grained, пресет Write, имя `ai-factory-l45`; значение живёт только в `.env.real`,
в репозиторий и в отчёт не попадает), а замер делает `scripts/_hf_space_live.py`:
`factory deploy real-11` за 3.9 с возвращает `ok=False platform=huggingface
reason=hf_pro_required`, в логе — «Render отказал (repo_unfetchable); HF: docker-Space
требует подписку PRO (HTTP 402, бесплатный cpu-basic закрыт):
{"error":"Static Spaces are free for everyone, but hosting Gradio and Docker Spaces on
free cpu-basic requires a PRO subscription…"}», токена в логе нет, Space не создан, ни
push'а, ни опроса стадии не было. Render в этой цепочке отказал раньше по своей причине:
`POST /v1/services` → `400 passed in repository URL is invalid or unfetchable` (в замере
не задавался `FACTORY_RENDER_PUBLIC_REPO`, поэтому поехал приватный remote продукта).
Итог: код L45 готов и подтверждён герметичными тестами
([`tests/test_backend_hosting.py`](tests/test_backend_hosting.py)), но бесплатным третий
путь на 2025-12 не является — `POST /api/repos/create` с `sdk: docker` требует PRO;
бесплатными у HF остались только Static Spaces, а им бэкенд не отдать.

Повторный живой замер L43 после отказа HF (2025-12) — та же штатная команда
`factory deploy real-11` с публичным репозиторием `gafuradm/real-11` и токеном HF в
`.env.real`: Render отвечает `402 Payment information is required` →
`render_billing_required`, HF — `hf_pro_required`, и третьим шагом serverless отдаёт
`ok=True platform=vercel dry=False time=20.4 c`, лог — «HF Spaces отказал
(hf_pro_required) -> serverless `dpl_8aogsM7478LnarXCrqP71RkamboJ`: `app.main:app` через
`api/index.py`, files=44, skipped=1» (пропущен бинарный `salon.db`), URL
`https://real-11.vercel.app`, токена в логе нет. Публичная проверка того же деплоя:
`/health` → `200 {"status":"ok"}`, `/api/analytics/summary` → `200 {"total":0,…}`,
`/api/payments/health` → `200 {"status":"ok"}`, `/docs` → `200`, `/design-preview.html` →
`200`, `/static/index.html` → `200`. Корень `/` отдаёт `404 {"detail":"Not Found"}` — у
приложения продукта нет корневого роута (`app/main.py` поднимает только `/health` и
роутеры `/api/...`): это дефект продукта, а не деплоя, и владельцу он назван отдельно.
Отсюда порядок площадок для бесплатного аккаунта: Render (нужна карта) → HF (нужна PRO) →
Vercel serverless (работает). В рабочем `.env.real` ветка HF выключена (`FACTORY_HF_TOKEN`
пуст, значение токена лежит в комментарии рядом), поэтому деплой идёт сразу Render →
serverless: `Render отказал (render_billing_required) -> serverless
dpl_F5kmigB3NTGZtJCtpQCPRJPimxjA: app.main:app через api/index.py, files=44, skipped=1`,
`OK platform=vercel dry=False`, 25.7 с, URL тот же `https://real-11.vercel.app`.

Живой замер L46 (2025-12): дефект корня и эскалация `gate-real-11-031620-2c5339`
закрыты владельцем — «даю разрешение на гейт и задачи T8–T12/T8, T33, T36, T38».
Правки в продукте (ветка `project/real-11`, коммит `309cbf4`):

- **корень `/`** — [`app/main.py`](data/real/projects/real-11/app/main.py) поднимает
  роутеры, `StaticFiles` на `/static` и корневые страницы: `GET /` и
  `GET /static/index.html` отдают панель **под токеном** (`Authorization: Bearer …`
  или `?token=…`, иначе `401`), `GET /booking` — публичная страница записи клиента;
  ассеты в `index.html`/`booking.html` переведены на абсолютные `/static/...`, чтобы
  страница работала и с корня, и с `/booking`;
- **T8** — [`sync_appointment_to_calendar()`](data/real/projects/real-11/app/services/calendar_sync.py)
  (событие с `timezone` салона, `False` без OAuth-токена),
  [`create_deposit_payment()`](data/real/projects/real-11/app/services/payments.py)
  (`payment_url` из ЮKassa, `{'error': …}` при отказе) и
  `POST /api/payments/callback` в [`app/routers/payments.py`](data/real/projects/real-11/app/routers/payments.py)
  (проверка `X-Signature` HMAC-SHA256 → `403` при неверной подписи, идемпотентность
  по `payment_id` через `IdempotencyKey`, `deposit_paid=True`);
- **T9** — `main.py`: FastAPI + 4 роутера + `static/` + CORS из `Settings`
  (`CORS_ORIGINS`) + `/health`;
- **T10** — [`app/services/scheduler.py`](data/real/projects/real-11/app/services/scheduler.py):
  `schedule_reminders()` шлёт переподтверждения за 24 ч и за 2 ч с флагами
  `reminder_sent_24h/2h`, старт/стоп повешен на `startup`/`shutdown` в `main.py`;
- **T11** — `Authorization: Bearer <AUTH_TOKEN>:<salon_id>`, PATCH статуса и дашборд
  без токена → `401`, `dashboard.js` передаёт токен из `localStorage`/URL;
- **T12** — `salon_id` берётся из токена ([`app/services/tenancy.py`](data/real/projects/real-11/app/services/tenancy.py)),
  все запросы аналитики/списков/платежей фильтруются по салону, чужой `appointment_id`
  → `404`, записи без `salon_id` мигрируют в салон по умолчанию, `AppointmentCreate/Out`
  несут `salon_id`;
- **T33/T36/T38** — `tests/test_integrations.py` создан (контракт `TaskGraph.contracts`).

Проверка продукта: `/Users/aleighdinara/miniforge3/bin/python -m pytest -q` →
`103 passed`, `ruff check --select "E9,F63,F7,F82,F811,F821,F822,F823"` → «All checks
passed!». `state.json` продукта: 39/39 задач `done`, прогресс `100.0%`.

Передеплой штатной командой `factory deploy real-11` (Render → `render_billing_required`):
`OK platform=vercel dry=False`, `dpl_AYKfweNSbd1SF6QwwFRGQUL1qGoj`, `files=52,
skipped=0`, URL `https://real-11.vercel.app`. Живая проверка через системный прокси
машины (`127.0.0.1:12450`):

| запрос | ответ |
|---|---|
| `GET /health` | `200 {"status":"ok"}` |
| `GET /` | `401 {"detail":"Dashboard requires a token: …"}` |
| `GET /?token=…` | `200` (HTML панели) |
| `GET /booking` | `200` (публичная страница записи) |
| `GET /static/css/style.css`, `/static/js/dashboard.js` | `200` |
| `GET /api/analytics/summary` | `401` без токена, `200 {"salon_id":1,"total":0,…}` с токеном |
| `GET /api/appointments?date=…` | `401` без токена, `200 []` с токеном |
| `GET /static/index.html` | `200` **без** токена — см. ниже |

Честные ограничения этого стенда (не лечатся кодом продукта):
Vercel отдаёт существующие файлы сборки **до** `rewrites`, поэтому
`/static/index.html` на serverless-стенде открывается и без токена — проверка токена
работает на `/` и на всех `/api/...`, а не на файле статики; 10-секундный лимит
функции и SQLite в `/tmp` (база теряется между инстансами) — стенд демонстрационный;
шедулер напоминаний на serverless не живёт (`SCHEDULER_ENABLED=False`), он
поднимается только в процессе с постоянным циклом (Render/Docker/локальный uvicorn).

Живой замер L47 (2025-12): контракты `TaskGraph.contracts` доведены до кода, а поток
`real-11` пропущен через оставшиеся фазы пайплайна. Правки в продукте (ветка
`project/real-11`, коммит `614a14d`):

- **честный лист ожидания** — модели `Waitlist` и `AuditLog` (плюс отдельная таблица
  `MessengerIdentity`, чтобы существующие БД получали её через `create_all` без
  миграции колонок) в [`app/models.py`](data/real/projects/real-11/app/models.py),
  роутер [`app/routers/waitlist.py`](data/real/projects/real-11/app/routers/waitlist.py)
  (`POST /api/waitlist` → `201` + запись аудита, `GET /api/waitlist` — только свой салон
  из токена, фильтр `status`, `400` на неизвестный статус, `404` на чужого мастера/салон,
  `400` без телефона или `client_id`), схемы `WaitlistCreate/WaitlistOut`
  (`desired_at` принимается как алиас `desired_time`), `waitlist`/`audit_logs`
  добавлены в `SCOPED_TABLES`;
- **вебхуки мессенджеров** — `POST /api/webhooks/telegram` и `/whatsapp` в
  [`app/routers/webhooks.py`](data/real/projects/real-11/app/routers/webhooks.py):
  понимают и плоский `{user_id, text}`, и вложенный Telegram-апдейт, на мусорное тело
  отвечают `200` (мессенджеру не `500`); функции из контракта в
  [`app/services/ai_bot.py`](data/real/projects/real-11/app/services/ai_bot.py):
  `handle_incoming_message()`, `get_or_create_client_by_messenger_id()`,
  `reconfirm_appointment()`, `reschedule_appointment()` (сбрасывает флаги напоминаний),
  `notify_waitlist_on_cancel()` (первая `waiting`-заявка того же мастера/услуги →
  `notified`);
- **честные напоминания** — [`app/services/reminders.py`](data/real/projects/real-11/app/services/reminders.py):
  `send_reminder(appointment_id, channel) -> bool` и `deliver_notification()` реально
  POST-ят в Telegram Bot API / WhatsApp Cloud API, а без токена возвращают
  `sent=False` с причиной (`token_configured`, `reason`) вместо прежнего фальшивого
  `"sent": True`; [`schedule_reminders()`](data/real/projects/real-11/app/services/scheduler.py)
  ставит флаг `reminder_sent_24h/2h` только когда отправка действительно прошла
  и считает `not_sent`;
- **контракты аналитики и настроек** — `GET /api/analytics/summary` отдаёт и старые,
  и контрактные ключи (`total_appointments`, `confirmed_count`, `no_show_count`,
  `load_by_master[{master_id, name, count}]`) в
  [`app/routers/analytics.py`](data/real/projects/real-11/app/routers/analytics.py);
  у `Appointment` появился алиас `start_time`; в `Settings` добавлены
  `WHATSAPP_TOKEN`, `WHATSAPP_PHONE_NUMBER_ID`, `GOOGLE_CREDENTIALS`
  ([`google_credentials()`](data/real/projects/real-11/app/services/calendar_sync.py)
  берёт `GOOGLE_OAUTH_TOKEN or GOOGLE_CREDENTIALS`);
- **тесты** — `tests/test_waitlist.py` переписан на строгие проверки (`201/404/401/400`,
  изоляция салонов, аудит-запись), `tests/test_messengers.py` проверяет сигнатуры
  контракта и честную отправку (в том числе отказ шлюза и сетевую ошибку),
  `tests/test_ai_bot.py` — 17 тестов, новый `tests/test_webhooks_messengers.py`,
  плюс контрактные проверки в `tests/test_analytics.py` и `tests/test_models.py`.

Проверка продукта: `pytest -q` → `149 passed`, `ruff check --isolated --select
"E9,F63,F7,F82,F811,F821,F822,F823" .` → «All checks passed!».

`state.json` продукта приведён в порядок по факту, а не на слово: все 25 уникальных
`test_spec` из `task_graph` прогнаны реально (`pytest` по файлам и `test -f/-d`) —
0 падений, 39/39 задач `test_result='pass'`, старые `error_log` очищены, прогресс
`100.0%`.

`factory resume --thread real-11` (`.env.real`, лог `/tmp/resume_real11.log`) прошёл
оставшиеся фазы до конца: `verification` → вердикт `passed`, `findings=0`;
`ops` — код запушен в GitHub, лиды собраны (5 через 2gis, зеркала Overpass лежали,
GoatCounter отдал 404); `growth` → `publish` (гейт `public_comm` ещё не решён,
публикация пропущена) → `reporting` → `feedback` (петля пуста) → `strategy`
(цикл 1, `action=iterate`). Итог состояния: `phase=done`, `verification_passed=True`,
`autofix_rounds=0`, `escalation_rounds=0`, метрики `dau=0, conversion=0.0, mrr=10.0,
retention=1.0`. Отчёт: качество `90.0/100` с штрафом «деплой не удался (-10)»,
расход LLM `$1.2201` (224 запроса, 2 050 939 токенов), стадия `pre_seed → seed`.

Честная оговорка про деплой в этом прогоне: шаг `ops` шёл без прокси и упал —
`Render отказал (no_owner)`, затем `serverless Vercel: деплой не готов
(POST_ERROR) deploy error: [Errno 60] Operation timed out`, поэтому в состоянии
`deploy_result.ok=false`, `reason=vercel_build_failed`, `url=''`, `live_url=None`
(отсюда и штраф −10). Тот же деплой руками с прокси (`HTTPS_PROXY/HTTP_PROXY=
http://127.0.0.1:12450`, `factory deploy real-11`) прошёл штатно:
`Render отказал (render_billing_required) -> serverless
dpl_21btqnC44fQuz7UMxuzW74ccRuLJ: app.main:app через api/index.py, files=58,
skipped=0`, `OK platform=vercel dry=False`, URL `https://real-11.vercel.app`.
Живая проверка новой сборки через прокси: `/health` → `200`, `/api/waitlist/health`
→ `200` (до передеплоя был `404` — стенд был на L46), `/api/webhooks/health` → `200`,
`/booking` и `/static/index.html` → `200`, `/` без токена → `401`,
`POST /api/waitlist` без `desired_time` → `422` (валидация новой схемы),
с валидным телом → `404 {"detail":"Master not found"}` (в serverless-БД `/tmp`
мастеров нет — честный ответ, а не 500). Оговорка: `factory deploy` сам в состояние
потока не пишет — `deploy_result` в чекпоинте остаётся от прогона `ops`
(`ok=false`, `url=''`), URL живёт в выводе команды и в этом разделе. Ещё одно
предупреждение прогона: «Верификатор openrouter упал: провайдер не настроен или
отключён» — на вердикт не повлияло.

Два новых гейта прогон оставил `pending` — их решил **владелец** («двум гейтам даю
разрешение»), оба одобрены (`decided_by=cli-owner`, комментарий с датой и причиной
в `decision.comment`):

| гейт | тип | решение | что разблокировал |
|---|---|---|---|
| `gate-real-11-010330-26b34a` | `public_comm` | `approved` | `publish:telegram`, `publish:producthunt` — публикация черновика «BarberFlow AI — запись и напоминания на автопилоте» |
| `gate-real-11-010332-5d4c1f` | `kill_continue` | `approved` | `continue_project` — рекомендация `continue` (уверенность 0.9), окно наблюдения 0/7 дней |

Что произошло после решений:

- `factory gate decide gate-real-11-010330-26b34a --approve` сразу выполнил последнюю
  милю (`publish_from_gate`): черновик ушёл в Telegram (`telegram — отправлено (id 71)`),
  Product Hunt — только launch-пакет на диске (`token_verified`, Submit жмёт владелец:
  у API v2 нет mutation создания поста), письма 5 лидам не отправлены
  (`channel_unsupported` — у них нет unlock `send_to_customer:<lead_id>`);
- `factory resume --thread real-11` применил решение KILL_CONTINUE:
  `KILL_CONTINUE gate-real-11-010332-5d4c1f -> phase=monitoring`, LLM не вызывался
  (прогон завершается на обработчике решения), прогресс остался `39/39`, `100.0%`.

### Последняя миля публикации: `factory publish`

Раньше одобрение гейта `public_comm` было только половиной действия: черновик
лежал в состоянии, гейт становился `approved`, и на этом всё. Чтобы он реально
ушёл в Telegram/Product Hunt, владелец должен был помнить, какой поток
продолжать, и вручную звать `factory resume --thread X`; кнопка «Одобрить» в
дашборде не делала ничего, кроме смены статуса.

Теперь последняя миля — один вызов [`publish_from_gate()`](src/factory/graph/builder.py:453):

```bash
factory gate decide gate-real-10-221904-df184d --approve   # решение + публикация
factory publish --gate gate-real-10-221904-df184d          # опубликовать одобренное
factory publish                                            # все одобренные гейты public_comm
factory gate decide gate-real-10-221904-df184d --approve --no-publish  # одобрить, но позже
```

- **human-in-the-loop не обходится**: pending/rejected гейт → отказ с причиной
  (`гейт не одобрен — публикация запрещена`), внешних вызовов нет;
- **идемпотентно**: на один гейт — ровно одна запись публикации; повторный вызов
  отвечает `already: true` и ничего не отправляет (тот же путь использует
  отложенная публикация в `factory resume`);
- **честный dry-run**: без `FACTORY_PUBLISH_TELEGRAM_TOKEN` / включённого
  Product Hunt запись всё равно появляется с `dry_run: true` — владелец видит,
  что одобрение дошло до публикации, а письма лидам без unlock
  `send_to_customer:<lead_id>` получают в журнал `channel_unsupported`/`denied`;
- **веб**: `POST /api/gates/{gate_id}/decide` на одобрении возвращает блок
  `publication` (и уважает `{"publish": false}`), так что кнопка в дашборде
  доводит черновик до света.

### Прод-обвязка: `make`, Docker, CI

Никаких ручных venv и `PYTHONPATH` — всё одной командой.

```bash
make install-dev    # пакет + dev-зависимости (pytest, ruff)
make lint           # ruff check src tests
make test           # все тесты (pythonpath=["src"] задан в pyproject.toml)
make smoke          # дымовой прогон графа в mock-режиме на изолированных данных (.smoke/)
make web            # дашборд на http://127.0.0.1:8000
make docker-build && make docker-run   # образ и запуск на порту 8000 (данные в volume /data)
make help           # список всех целей
```

| Файл | Что даёт |
|---|---|
| [`Makefile`](Makefile) | повседневные команды (`install-dev`, `lint`, `test`, `smoke`, `web`, `docker-*`) |
| [`Dockerfile`](Dockerfile) | прод-образ `factory web` на `python:3.12-slim`: непривилегированный пользователь, `HEALTHCHECK` на `/api/health`, данные фабрики в `/data` (`VOLUME`), `FACTORY_ENV=prod` |
| [`.dockerignore`](.dockerignore) | в образ не попадают `.env*`, `data/`, `.git` и кэши |
| [`.github/workflows/ci.yml`](.github/workflows/ci.yml) | гейт качества на push/PR: `ruff check src tests`, все тесты на Python 3.11 и 3.12, дымовой `factory demo` (mock, auto-approve) и сборка Docker-образа |

Образ запускается в `mock`-режиме (LLM-заглушки). Для живого LLM передайте ключи
окружением или `--env-file .env.real` (`FACTORY_LLM_BACKEND=real`, `FACTORY_<PROVIDER>__API_KEY=…`):

```bash
docker run --rm -p 8000:8000 --env-file .env.real -v factory-data:/data ai-project-factory:local
```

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
| `FACTORY_REALITY_LIVE_SEARCH` | `true` | живой поиск аналогов (GitHub/HN/ProductHunt) в RealityFilter |
| `FACTORY_GITHUB_TOKEN` | — | поднимает лимит GitHub Search (иначе 10 запросов/мин без ключа) |
| `FACTORY_PITCH_ENABLED` | `true` | pitch-документ после гейта идеи |
| `FACTORY_DESIGN_CONTRACT_ENABLED` | `false` | приёмка макета внешним судьёй DCE (см. ниже); нужен `node` ≥ 22 и бинарь `dce` |
| `FACTORY_DCE_BIN` | `dce` | путь/имя бинаря Design Contract Enforcer (пусто/`dce` → берётся из PATH) |
| `FACTORY_DCE_WIDTHS` | `320,768` | ширины вьюпорта для прогона гейтов (CSV) |
| `FACTORY_DCE_TIMEOUT_SECONDS` | `180` | таймаут одного вызова `dce` |
| `FACTORY_DCE_REBASELINE` | `false` | `true` → переснять эталон `visual-diff` (после осознанного изменения макета) |
| `FACTORY_OUTREACH_ENABLED` | `false` | проспектинг: лиды из карт + письма предприятиям под гейтом `public_comm` (см. ниже) |
| `FACTORY_OUTREACH_CATEGORY` | `shop=florist` | категория предприятий — тег OSM `key=value` |
| `FACTORY_OUTREACH_CENTER` / `FACTORY_OUTREACH_AREA` | — | центр поиска `lat,lon` или город для геокодинга |
| `FACTORY_OUTREACH_LIVE_SEARCH` | `false` | живой запрос к OSM и справочникам (2GIS/Yelp); `false` — детерминированная выборка без сети |
| `FACTORY_OUTREACH_MAX_LEADS` / `FACTORY_OUTREACH_MAX_SENDS` | `5` / `20` | лидов в работу / предохранитель по числу писем за прогон |
| `FACTORY_OPTOUT_PATH` | `./data/optout.json` | список отказов (адреса и `*@домен`), кому письма не отправляются; битый файл = запрет отправки |
| `FACTORY_OUTREACH_SENT_PATH` | `./data/outreach_sent.json` | сквозной журнал отправок между проектами; битый файл = запрет отправки |
| `FACTORY_OUTREACH_COOLDOWN_DAYS` | `30` | сколько дней одному адресату повторно не пишем |
| `FACTORY_OUTREACH_DAILY_LIMIT` / `FACTORY_OUTREACH_DOMAIN_LIMIT` | `40` / `3` | писем в сутки всего / одному домену |
| `FACTORY_OUTREACH_SEND_DELAY_SECONDS` | `0` | пауза между реальными письмами (dry-run не ждёт) |
| `FACTORY_OUTREACH_ENRICH` | `false` | доставать e-mail с сайта предприятия (`mailto`, страница контактов) |
| `FACTORY_OUTREACH_ENRICH_TIMEOUT_SECONDS` | `8` | таймаут запроса страницы при обогащении |
| `FACTORY_OUTREACH_TOTAL_TIMEOUT_SECONDS` | `0` | общий бюджет времени на все зеркала Overpass (`0` → `2 × таймаут`) |
| `FACTORY_OUTREACH_TWOGIS_API_KEY` / `FACTORY_OUTREACH_YELP_API_KEY` | — | второй источник лидов — справочники 2GIS Catalog API и Yelp Fusion; пусто → источник выключен, сеть не трогается |
| `FACTORY_PUBLISH_EMAIL_SMTP_HOST` / `_PORT` / `_USER` / `_PASSWORD` | — | ящик для реальной отправки (без host/sender письмо не уходит) |
| `FACTORY_PUBLISH_EMAIL_FROM` / `_FROM_NAME` | — | адрес и имя отправителя в `From:` |
| `FACTORY_PUBLISH_EMAIL_SMTP_TLS` | `auto` | `auto` (465 → implicit TLS, иначе STARTTLS) / `starttls` / `ssl` / `none` |
| `FACTORY_PUBLISH_EMAIL_ACCOUNTS_PATH` | `data/mail_accounts.json` | реестр дополнительных ящиков-отправителей (ротация писем); файл лежит в `data/` (gitignored) — в нём пароли приложений |
| `FACTORY_UNSUBSCRIBE_SECRET` / `FACTORY_UNSUBSCRIBE_BASE_URL` | — | отписка в один клик: секрет подписи токена и внешний адрес фабрики; пусто → в письме только `mailto:` |
| `FACTORY_<PROVIDER>__*` | — | ключи/модели провайдеров (Ollama, OpenRouter, Gemini, …) |
| `FACTORY_<PROVIDER>__COST_PER_1M_INPUT_USD` / `__COST_PER_1M_OUTPUT_USD` | `0` | цена токенов в USD за 1M (вход/выход) — ноль означает «не задано»: берётся публичный прайс модели; `factory cost` покажет расход в деньгах |

## Гейты (human-in-the-loop)

Типы гейтов из раздела 0 спецификации:

| Гейт | Когда | Что разблокирует |
|---|---|---|
| `IDEA_APPROVAL` | после шорт-листа идей | `approve_idea` |
| `DESIGN_APPROVAL` | после этапа DESIGN (макет) | `approve_design` — старт разработки |
| `SPEND_APPROVAL` | платная LLM сверх лимита / платный хостинг | `deploy_paid_hosting`, `enable_paid_provider`, … |
| `PUBLIC_COMMUNICATION` | публикация контента/ответов клиентам | `publish:*`, `send_to_customer:<lead_id>` |
| `HOSTING_UPGRADE` | порог трафика (раздел 6.1) | `deploy_paid_hosting` |
| `KILL_CONTINUE` | ежедневный отчёт (раздел 8.3) | `continue_project` |
| `HUMAN_ESCALATION` | лимит попыток QA (раздел 5.1) | `manual_fix` |

Каждый гейт пишется в `data/gates/<id>.json` (persisted; `gate_id` содержит uuid-суффикс, поэтому гейты одного проекта, созданные в одну секунду, не затирают друг друга). Решение — только через `factory gate decide` или API `GateRegistry.decide`.

Единственная точка enforcement — [`GateRegistry.require()`](src/factory/services/permissions.py:189). Проверяются **три** условия, нарушение любого → `PermissionDenied`:

1. **класс действия ↔ тип гейта.** Денежные действия (реестр `SPEND_ACTIONS` + эвристика по имени: `*paid*`, `*pay*`, `*purchase*`, `*invoice*`, `*billing*`, `*charge*`, `*subscribe*`, `*top_up*`) требуют одобренного `SPEND_APPROVAL`; публикации и письма клиентам (`publish:*`, `reply_customer*`, `dm_customer*`, `send_to_customer*`) — одобренного `PUBLIC_COMMUNICATION`. Одобренный гейт идеи **не** разблокирует трату, даже если действие добавлено в его `unlocks`.
2. **статус.** Гейт `APPROVED` и не истёк.
3. **`unlocks`.** Действие входит в список разрешённых гейтом.

Чтение и черновики (`read_*`, `list_*`, `draft_*`, `preview_*`, `estimate_*`) тратами не считаются. Действие, не распознанное ни реестром, ни эвристикой, отклоняется fail-closed — новая платная интеграция регистрируется в `FACTORY_SPEND_ACTIONS_EXTRA`, а не проходит «по умолчанию». Каждый отказ пишется в аудит (`gate.denied`).

**Авто-одобрение** (`FACTORY_AUTO_APPROVE_GATES=true`) не пробивает обязательные гейты раздела 0: `SPEND_APPROVAL`, `PUBLIC_COMMUNICATION`, `HOSTING_UPGRADE` и `DESIGN_APPROVAL` всегда остаются `pending` до решения владельца (в аудите — `gate.auto_approve_skipped`). При `FACTORY_ENV=prod` флаг не проходит валидацию конфигурации.

## Проспектинг: карты → лиды → письма (под гейтом владельца)

`FACTORY_OUTREACH_ENABLED=true` включает поиск предприятий на карте и персональные
письма им. «ИИ пишет сам» означает ровно одно: агент делает всю работу до
отправки, а письмо уходит только после одобрения владельцем гейта
`PUBLIC_COMMUNICATION`, в котором перечислены адресаты.

1. **Карта** — [`services/places.py`](src/factory/services/places.py): OpenStreetMap
   (Overpass API + Nominatim), бесплатно и без ключа, поэтому `SPEND_APPROVAL` не
   нужен. Категория — тег OSM (`FACTORY_OUTREACH_CATEGORY=shop=florist`), район —
   `FACTORY_OUTREACH_CENTER=lat,lon` или `FACTORY_OUTREACH_AREA=Казань`. Тег
   проверяется строго (`key=value`), так что подставить что-то в QL-запрос нельзя;
   сеть изолирована — ошибка или таймаут дают пустой список и запись в лог.
   Публичный Overpass часто отвечает 502 «at capacity», поэтому адрес перебирается
   по списку зеркал (`overpass-api.de` → `lz4.overpass-api.de` → `maps.mail.ru`):
   пока одно не ответило, тот же QL уходит на следующее. Время на весь перебор
   ограничено общим бюджетом (`FACTORY_OUTREACH_TOTAL_TIMEOUT_SECONDS`, по
   умолчанию `2 × таймаут`), иначе три мёртвых зеркала стоили бы три таймаута.
2. **Второй источник — справочники 2GIS и Yelp** —
   [`services/directories.py`](src/factory/services/directories.py): в OSM у
   половины предприятий нет ни сайта, ни телефона, а в справочниках они есть.
   `DirectorySource` опрашивает 2GIS Catalog API 3.0
   (`FACTORY_OUTREACH_TWOGIS_API_KEY`: название, адрес, телефон, сайт, точка на
   карте) и Yelp Fusion (`FACTORY_OUTREACH_YELP_API_KEY`: название, адрес,
   телефон, ссылка на карточку — e-mail там не публикуется, поэтому такие лиды
   идут с каналом `phone`), добавляет их к найденным на карте и дозаполняет
   **только пустые** поля уже найденных карточек. Совпадение проверяется по
   нормализованному названию, поэтому контакты чужого бизнеса не подмешиваются, а
   атрибуция (`license`, `source_url`) остаётся в карточке. Ключей нет или
   `FACTORY_OUTREACH_LIVE_SEARCH=false` — источник выключен и
   сеть не трогается вовсе; любая ошибка справочника даёт пустой список и запись
   в лог: граф продвижения не роняется из-за чужого API.
   **Бесплатный демо-ключ 2GIS** (личный кабинет `platform.2gis.ru` →
   «Create a Demo Key», живёт месяц) отдаёт название, адрес, координаты и
   `source_url`, но не `contact_groups`: телефон, сайт и e-mail приходят пустыми.
   Такой лид остаётся без канала связи (`channel_unsupported`) и в отправку не
   попадает — контакты в ответе требуют платной подписки. Yelp Fusion покрывает
   США и Канаду и по РФ не работает, но и завести аккаунт разработчика из РФ
   нельзя: форма требует hCaptcha, а после пройденной капчи сервер отвечает
   «Sorry, you are not eligible to sign up for Yelp» (отказ по стране/eligibility).
   С зарубежным IP (VPN) вход через Google проходит до шага «Nice to meet you»,
   но отправку формы всё равно съедает антибот DataDome
   (`js.datadome.co/tags.js`, cookie `datadome`): Yelp отвечает
   «Are you a human? Please complete the bot challenge below» — и в
   автоматизированном браузере, и в обычном Chrome владельца. Поля токена
   (`g-recaptcha-response` / `h-captcha-response`) лежат вне `<form>` и
   заполняются только JS в момент решения, а сам токен живёт ~2 минуты и
   обнуляется при закрытии окна челленджа. Попытка «Log in» тем же
   Google-аккаунтом уводит на тот же экран регистрации: аккаунта нет и войти
   нечем. Ключ Fusion добывается только вручную из обычного браузера с чистым
   зарубежным (не дата-центровым) IP; без него источник выключен и лиды берутся
   из OSM и 2GIS.
3. **Лид** — [`domain/lead.py`](src/factory/domain/lead.py): публичная карточка
   предприятия, стабильный `lead_id` (`lead-<sha1[:12]>` — ID не «переезжает» при
   resume), канал связи (`email` / `website_form` / `phone`) и атрибуция
   (`source_url`, `license=ODbL 1.0`). Лид без канала связи в работу не попадает.
   Дубли отсекаются и по карточке (название + адрес), и по e-mail — сеть из двух
   точек в OSM не получит два письма на один адрес; если тега `addr:city` нет,
   город берётся из `FACTORY_OUTREACH_AREA`.
4. **Письмо и шаблоны по категориям** —
   [`agents/prospector.py`](src/factory/agents/prospector.py),
   [`services/templates.py`](src/factory/services/templates.py): текст по карточке
   лида (LLM, схема `OutreachMessage`; при сбое — детерминированный шаблон).
   Каркас письма выбирается по категории предприятия: 13 шаблонов (`florist`,
   `cafe`, `bakery`, `beauty`, `auto`, `retail`, `services`, `clinic`, `fitness`,
   `pets`, `hotel`, `craft`, `it`) плюс `default`, с алиасами под OSM-теги
   (`shop=florist`, `healthcare=dentist`) и под справочники (`florists`,
   `beautysvc`, `dentists`). Шаблон работает дважды: как рамка промпта для LLM и
   как фолбэк, который дозаполняет «половину» ответа модели (только тема или
   только текст). В каждом письме обязательны строка «отписаться», заголовки
   `List-Unsubscribe` / `List-Unsubscribe-Post` и раскрытие, что текст подготовлен
   ИИ.
5. **Обогащение контактов** — [`services/enrichment.py`](src/factory/services/enrichment.py):
   `FACTORY_OUTREACH_ENRICH=true` включает детерминированный (без LLM) разбор
   сайта предприятия: сначала `mailto:` на главной, затем страницы контактов
   (ссылки вида contact/контакты/about и известные пути `/contact`, `/contacts`).
   Служебные адреса (`noreply@`, `abuse@`, `sentry.io`, `example.com`) отсеиваются,
   а происхождение адреса видно в карточке: `email_source` = `osm` / `website` /
   `contact_page`. Сеть изолирована: ошибка скачивания → лид без изменений.
6. **Разрешение** — `growth_node` кладёт в `unlocks` гейта по одному
   `send_to_customer:<lead_id>` на адресата; список получателей виден владельцу в
   `context["leads"]`. Черновик и unlock получают только предприятия с
   корпоративным e-mail — лиды с `website_form`/`phone` остаются в списке для
   владельца, но разрешения на них не выдаётся. Гейт human-only: авто-одобрение
   на него не действует.
7. **Отправка** — `publish_node` проверяет `GateRegistry.require(gate, действие)` по
   каждому лиду: без unlock письма нет. Журнал `outreach_log` честный: `sent`
   (без SMTP — `dry_run=true`, только аудит), `denied`, `suppressed`,
   `channel_unsupported` (писать некуда), `duplicate` (этому адресату уже писали —
   общий журнал), `throttled` (исчерпан лимит на сутки или на домен) и `error`;
   уже отправленные лиды при resume пропускаются.
8. **Почта, сквозной журнал и троттлинг** — [`services/mail.py`](src/factory/services/mail.py):
   один SMTP-путь для всех агентов: TLS по порту (465 → implicit, иначе STARTTLS),
   перебор только 465↔587 и только при сетевой ошибке до DATA, флаг `delivered`
   (сбой `QUIT` не приводит к повторному письму), `Message-ID`/`Date` и
   человеческие подсказки в ошибках (пароль приложения, заблокированные облаком
   порты). TLS-контекст берётся с корневыми сертификатами: если в интерпретаторе
   их нет (macOS с python.org-сборкой без «Install Certificates.command»), он
   подставляет бандл `certifi` — иначе письмо падало бы
   `CERTIFICATE_VERIFY_FAILED` ещё до логина. [`services/sentlog.py`](src/factory/services/sentlog.py) ведёт
   `data/outreach_sent.json` — сквозной журнал между проектами (по образцу
   `OptOutStore`: атомарная запись, кэш по mtime, fail-closed на битом файле).
   Лимиты общие для всех проектов: `FACTORY_OUTREACH_COOLDOWN_DAYS` (одному
   адресату повторно не пишем), `FACTORY_OUTREACH_DAILY_LIMIT` (всего в сутки),
   `FACTORY_OUTREACH_DOMAIN_LIMIT` (одному домену) и
   `FACTORY_OUTREACH_SEND_DELAY_SECONDS` (пауза между письмами — только после
   реальной отправки, dry-run не ждёт).
9. **Пул ящиков-отправителей** — [`services/mail.py`](src/factory/services/mail.py):
   один ящик на холодную рассылку быстро упирается в суточный лимит провайдера и в
   спам-фильтры, поэтому `MailPool` раздаёт письма нескольким ящикам из реестра
   `data/mail_accounts.json` (`FACTORY_PUBLISH_EMAIL_ACCOUNTS_PATH`; основной ящик
   по-прежнему берётся из `FACTORY_PUBLISH_EMAIL_*`). Ящик выбирается по
   фактической нагрузке за сутки из общего журнала (`count_today_sender`: dry-run и
   ошибки не считаются), при равенстве — первый в списке, то есть round-robin без
   отдельного состояния. Журнал `outreach_sent.json` остаётся один на все ящики, и
   каждая запись помнит `sender` — видно, с какого ящика ушло письмо.
10. **Список отказов (opt-out)** — [`services/optout.py`](src/factory/services/optout.py):
   `data/optout.json` (`FACTORY_OPTOUT_PATH`) с отказами по адресу и по домену
   (`*@shop.ru`). Проверяется при подборе лидов и перед каждой отправкой; файл
   переживает перезапуск. Битый файл — запрет отправки (fail-closed), а не
   «отправим на всякий случай».
11. **Отписка в один клик** — [`services/unsubscribe.py`](src/factory/services/unsubscribe.py)
    и `GET/POST /api/unsubscribe`: при заданных `FACTORY_UNSUBSCRIBE_SECRET` и
    `FACTORY_UNSUBSCRIBE_BASE_URL` в письме появляется ссылка
    `https://<хост>/api/unsubscribe?t=<токен>` в `List-Unsubscribe` и заголовок
    `List-Unsubscribe-Post: List-Unsubscribe=One-Click` (RFC 8058) — почтовый
    клиент отписывает адресата одним POST, без браузера и без человека.
    Токен — `v1.<base64url(email)>.<hex HMAC-SHA256>`: подменить адрес нельзя,
    секрет в письмо не попадает. `POST` гасит токен в `OptOutStore` — тот же
    список отказов, что и ручной отказ (fail-closed, переживает перезапуск,
    идемпотентно); `GET` показывает страницу подтверждения и ничего не меняет
    (сканеры ссылок в антивирусах не отпишут клиента). Эндпоинт публичный: он вне
    проверки API-ключа, потому что почтовому клиенту неоткуда взять Bearer.
12. **Видимость** — контекст гейта, `factory leads --thread X [--json]`,
   `GET /api/outreach/{project}` (лиды, черновики, журнал, гейты
   `send_to_customer`, счётчики, список отказов и общий журнал `sent_log`); те же
   поля есть в `GET /api/threads/{id}`, а в веб-дашборде — раздел «Проспектинг».

```bash
FACTORY_OUTREACH_ENABLED=true
FACTORY_OUTREACH_CATEGORY=amenity=cafe
FACTORY_OUTREACH_AREA=Казань
FACTORY_OUTREACH_LIVE_SEARCH=true          # живой запрос к OSM и 2GIS/Yelp
FACTORY_PUBLISH_EMAIL_SMTP_HOST=smtp.example.com
FACTORY_PUBLISH_EMAIL_SMTP_PORT=587
FACTORY_PUBLISH_EMAIL_USER=owner@example.com
FACTORY_PUBLISH_EMAIL_PASSWORD=<пароль приложения>
FACTORY_PUBLISH_EMAIL_FROM=owner@example.com
FACTORY_UNSUBSCRIBE_SECRET=<openssl rand -hex 32>   # ссылка отписки в List-Unsubscribe
FACTORY_UNSUBSCRIBE_BASE_URL=https://factory.example.com
factory mail-test --probe-only             # долетает ли SMTP, без письма
factory mail-test --all --login-only       # пускает ли сервер пароль приложения (AUTH, без письма)
factory mail-test --to owner@example.com   # одно живое письмо себе
factory mail-test --all --probe-only       # SMTP каждого ящика из пула
factory run
factory leads                              # лиды, черновики писем, журнал отправок
factory gate list                          # найти public_comm со списком адресатов
factory gate decide <gate_id> --approve    # разрешение = одно решение владельца
factory resume
```

Ответившему «отпишитесь» достаточно добавить адрес в список отказов — письма
этому адресату (или всему домену `*@shop.ru`) больше не уйдут:

```bash
python -c "from factory.services.optout import OptOutStore; \
OptOutStore('data/optout.json').suppress('owner@shop.ru', source='ответ на письмо')"
```

### Несколько ящиков-отправителей

Ротация включается одним файлом `data/mail_accounts.json` (путь —
`FACTORY_PUBLISH_EMAIL_ACCOUNTS_PATH`): основной ящик остаётся в `.env`, остальные
перечисляются в реестре. Пароли приложений лежат только здесь — `data/` в
`.gitignore`, поэтому в репозиторий они не попадают. Поля `host`/`port`/`sender`
можно опустить — тогда берутся значения по умолчанию (порт 587) и адрес из
`user`/`from`; `sender_name` — имя в `From:`. Флаг `"enabled": false` выводит
ящик из ротации, не удаляя запись: так его выключают, пока нет пароля приложения
(проверить логин — `factory mail-test --all --login-only`).

```json
{
  "version": 1,
  "accounts": [
    {"host": "smtp.yandex.ru", "port": 465, "user": "gafur.adm09adm@yandex.ru",
     "from": "gafur.adm09adm@yandex.ru", "password": "<пароль приложения>",
     "sender_name": "Владелец"},
    {"host": "smtp.gmail.com", "port": 587, "user": "gafur.adm.main@gmail.com",
     "from": "gafur.adm.main@gmail.com", "password": "<пароль приложения>"},
    {"host": "smtp.gmail.com", "port": 587, "user": "gafur.adm09adm@gmail.com",
     "from": "gafur.adm09adm@gmail.com", "password": "<пароль приложения>"},
    {"host": "smtp.gmail.com", "port": 587, "user": "amirkad62@gmail.com",
     "from": "amirkad62@gmail.com", "password": "<пароль приложения>"}
  ]
}
```

Gmail и Яндекс принимают только **пароль приложения** (обычный пароль аккаунта
отклоняется; у Gmail он выдаётся при включённой двухфакторной аутентификации).
Проверка всего пула одной командой:

```bash
factory mail-test --all --probe-only            # долетает ли SMTP у каждого ящика
factory mail-test --all --login-only            # пароль приложения принят (AUTH + NOOP)
factory mail-test --all --to owner@example.com  # живое письмо с каждого ящика
```

Живой пробник поиска (ручной, не тест) — геокодинг города, запрос к Overpass через
зеркала, карточки с контактами и атрибуцией, проверка кэша по QL:

```bash
python scripts/_outreach_live_probe.py Казань --category shop=florist --limit 5 --radius-m 4000
```

## Этапы DESIGN и VERIFICATION

Граф расширен двумя этапами вокруг разработки:

```
ideation → [IDEA_APPROVAL] → pitch → design → [DESIGN_APPROVAL] → planning → execution → qa → verification → reporting
```

**DESIGN** ([`agents/designer.py`](src/factory/agents/designer.py)) — до написания кода создаёт макет: `design.json` (DesignSpec: экраны, токены, компоненты), `figma.json` (Figma-совместимый документ) и `design-preview.html` (статичный превью). Утверждённый макет передаётся исполнителю как контекст задачи.

**VERIFICATION** ([`agents/verifier.py`](src/factory/agents/verifier.py)) — независимый агент, который **обязан** использовать другую модель, чем исполнитель (раздел 5.3). Проверяет:

1. CI-прогон (`pytest`); «no tests ran» — не провал, а `info`-находка;
2. соответствие макету — вердикт гейтов DCE, а без него — критерии `conformance_criteria` (теги, токены); даёт `design_conformance_pct`;
3. соответствие исходной идее (SpecAudit);
4. полноту задач по `state.json`.

Вердикт детерминирован: `critical`/`error` → `failed`, только `warning`/`info` → `passed`. При `failed` деплой блокируется. Отчёт сохраняется в `verification_report.json` и доступен в веб-интерфейсе.

Два искажения отчёта, найденные на `real-11` (L33). **Шум предупреждений**: хвост красного CI (последние 1500 символов) целиком занимала секция `warnings summary` (`SQLAlchemy: datetime.utcnow() is deprecated`), а строки `FAILED tests/...` оставались выше — в ошибку задачи попадали только предупреждения, и модель «чинила» не то. Теперь [`strip_warning_noise()`](src/factory/services/project_check.py) вырезает секцию предупреждений и отдельные deprecation/future/resource-строки, сохраняя `FAILED` и текст падений; применяется и в CI проекта, и в находке верификатора, и в `test_log`. **Дубли по незавершённым задачам**: `test_spec` гонялся и для задач в статусе `pending`/`failed`, которых исполнитель ещё не касался, — спека проверяет результат, которого нет, поэтому она заведомо красная (8 лишних ошибок «test_spec задачи не проходит» поверх «Задача T… не завершена» и 8 лишних прогонов pytest). Теперь для не-`done` задач спека не запускается (`test_spec:T9:skipped-not-done` в `checks_run`), а для `done` и для задач без состояния проверка остаётся. **Продолжение (L34, после живого resume `real-11`)**: фильтр шума применяется до обрезки лога — `_run_tests` резал вывод до 4000 символов первым, заголовок `warnings summary` срезался и шум возвращался в находку «CI-тесты падают»; вместе со строкой-предупреждением выбрасывается и её продолжение (исходник с отступом). Контрактная находка «Контракт плана не реализован» больше не дублирует «Задача T… не завершена»: файл, объявленный в `test_spec` или критерии приёмки незавершённой задачи, помечается `spec:contracts:<путь>:skipped-not-done`, а сиротские файлы контрактов и файлы `done`-задач по-прежнему считаются находкой. **Стабильность вердикта (L35, после того же resume)**: `salon.db` в рабочем каталоге переживал прогоны CI — тесты создавали в нём таблицы через lifespan и не убирали за собой, поэтому один и тот же код получал то «49 passed», то шесть падений `test_analytics` (`no such table: appointments`), и фабрика шесть раз создавала задачи-фиксы CI впустую. Теперь pytest идёт по ЗАКОММИЧЕННОМУ дереву (незакоммиченные SQLite-артефакты на время прогона уносятся в сторону и возвращаются после — CI перестал выдавать ложную зелень), красный результат подтверждается одним повтором («красно → зелёный» = плавающие тесты: `flaky=True`, находка-предупреждение «CI нестабилен (плавающие тесты)» вместо critical, `pytest:flaky` в `checks_run`), а в промпт исполнителя добавлено правило писать изолированные тесты (`with TestClient(app) as client`, `tmp_path`, без `drop_all` на общем файле БД).

**Обратная связь CI → исполнитель (L36, L37, после живого посева задачи-фикса на `real-11`)**: деталь находки «CI-тесты падают» собиралась как ХВОСТ лога — полный вывод pytest это 96 812 символов, в последние 1500 попадал обрывок SQL-запроса и строки `FAILED`, а настоящей причины (`sqlite3.OperationalError: no such table: appointments`) модель не видела и чинила придуманное («поле называется start_time»), ломая рабочие тесты. Теперь [`signal_lines()`](src/factory/services/project_check.py) собирает деталь из сигнальных строк (тип исключения + сообщение + строки `FAILED`/`ERROR`, плюс `assert`), а хвост берётся только если сигналов нет ([`log_detail()`](src/factory/services/project_check.py)); применяется в CI проекта, в находке верификатора и в тексте ошибки задачи. Вторая правка (L37): задача-фикс (`task.fixes`) больше не судится по «CI полностью зелёный» — из-за этого её частичный прогресс (6 → 2 → 1 падений) откатывался как регрессия, а «тот же набор падений» принимался как успех (так закрылись шесть задач-фиксов T19/T22/T25/T28/T34/T37 при красном CI). Критерий [`_ci_gate()`](src/factory/agents/executor.py): падений стало строго меньше — правка принимается («частичный прогресс: падений 6 → 2», с пометкой «задето зелёное»), столько же или больше — провал («фикс не сдвинул CI: те же 6 падений»). Живой замер на `real-11`: в детали 1057 символов с настоящей ошибкой и шестью `FAILED`, модель за одну попытку назвала причину (нет менеджера контекста — `init_db` не отрабатывает), CI 6 падений → 0, задача закрыта одним коммитом `c3a1f15` за 62 с (до правки: три попытки, 6 → 2 → 1 → 2 и откат).

**Гейт эскалации принадлежит потоку, а не слагу идеи; `resume` при нерешённом гейте — no-op (L38, после живого `resume real-11`)**. Поток `real-11` вёл продукт «BarberFlow AI», поэтому `task_graph.project_id` = `barberflow-ai`, а `project_id` потока — `real-11`. Эскалации верификации и QA создавались на `graph.project_id`, то есть на слаг идеи: в `factory gate list -p real-11` их не было видно — владелец не понимал, что поток стоит и какого решения ждут, а гейт делили между собой потоки одного продукта. Теперь гейт эскалации (и уведомление) создаётся на `pid` потока — так же, как уже делали гейты публикации и ежедневного отчёта. Второе следствие того же прогона: `factory resume` при `PENDING`-гейте эскалации молча запускал граф — 191.9 с, +6 запросов LLM, +$0.0295 — и возвращал тот же `escalated` с теми же 8 находками («Задача T… не завершена»); продолжение возможно только решением владельца (`_resume_after_escalation` срабатывает на APPROVED-гейт). Теперь `_pending_escalation()` в `_run()` отдаёт состояние сразу: 0.3 с, +$0.0000, ни одного запроса, а `factory resume` печатает, по какому гейту ждут решения и какой командой его решить.

**Подсказки в первом промпте исполнителя: обязательные файлы `test_spec` и битые импорты (L39, после одобренного владельцем раунда авто-фикса на `real-11`)**. Одобренная эскалация дала два раунда авто-фикса (415 с, +15 запросов, +$0.0938): оба раза оживали T8, T9, T10, но реально запускалась только T8 (T9/T10 зависят от неё), и оба раза падала на одном и том же. Две причины, обе известны машине ДО вызова модели, но в промпт не попадали: (1) `test_spec` задачи требует `tests/test_integrations.py`, которого в репозитории нет — исполнитель узнавал об этом только из текста ошибки «Обязательные файлы из test_spec не возвращены» на последней попытке; (2) `app/routers/appointments.py` импортирует `IdempotencyKey` из `app.models`, а такого класса в модуле нет — `ImportError` всплывал лишь в упавшем pytest. Теперь [`_required_files_block()`](src/factory/agents/executor.py) перечисляет в первом же промпте файлы из `test_spec`, которых ещё нет, а [`import_gaps_block()`](src/factory/services/import_audit.py) — статический аудит импортов продукта: имена, которых локальный модуль не объявляет (внешние пакеты, относительные импорты, подмодули, `import *`, `try/except ImportError` и `if TYPE_CHECKING:` не считаются). Оба блока — детерминированные, бюджет промпта ограничен (700 символов на блок), при чистом проекте блоков нет вовсе. Живой замер (`scripts/_l39_prompt_probe.py`, 314.5 с, +5 запросов, +$0.0301): промпт T8 — 18 112 символов, блок обязательных файлов в нём есть (`* tests/test_integrations.py`), и модель **создала** этот файл — pytest его собрал и прогнал три теста. Ошибка задачи сменилась с «файл не возвращён»/`ImportError` на настоящие падения новых интеграционных тестов (`test_sync_appointment_without_token_returns_false`, `test_callback_success_sets_deposit_paid`, `test_callback_idempotent`), то есть подсказка работает; но в тексте ошибки, который видит модель, вместо причин этих падений — полотно `DeprecationWarning` (фильтр шума L34 применён к CI проекта, а не к выводу `test_spec`).
**Провал `test_spec` показывается модели без шума предупреждений (L40, после того же живого замера)**. Тот же прогон вскрыл следующий дефект: текст ошибки задачи собирался как последние 1200 символов вывода `test_spec`, и их целиком занимала секция `warnings summary` (`DeprecationWarning: on_event is deprecated`, `datetime.utcnow()`). Настоящие причины падения новых тестов — `E   assert True is False`, `E   TypeError: 'client' object is not callable` и строки `FAILED tests/test_integrations.py::…` — оставались выше и до модели не доходили: она «чинила» предупреждение. Фильтры шума L33/L34 уже существовали ([`strip_warning_noise()`](src/factory/services/project_check.py), [`signal_lines()`](src/factory/services/project_check.py), [`log_detail()`](src/factory/services/project_check.py)), но применялись только к проектному CI и находкам верификатора, а не к пути `test_spec` исполнителя. Теперь [`_spec_detail()`](src/factory/agents/executor.py) чистит вывод ДО обрезки (сначала снять шум с полного лога, потом выжимка), отдаёт сигнальные строки (`FAILED …` + `E …Error`/`E assert …`), а при их отсутствии — хвост уже очищенного текста, чтобы не потерять обычные shell-проверки (`grep`, `test -f`). Бюджет детали — 1200 символов (`TEST_SPEC_DETAIL_CHARS`), тот же текст уходит и в промпт повторной попытки (`_retry_prompt`). Живой замер (`scripts/_l40_spec_detail_probe.py`, 465.5 с, +16 запросов, +$0.1026): одиннадцать срабатываний фильтра, шесть из них — на выводе с `DeprecationWarning` (до 15 667 символов); шум снят во всех случаях, и все одиннадцать текстов ошибок задач ушли модели без `DeprecationWarning`, но с настоящими строками (`E   …Error`, `FAILED …`). T8 за три попытки прошёл путь `ImportError: cannot import name 'IdempotencyKey'` → `AttributeError: module 'app.services.calendar_sync' has no attribute 'sync_appointment_to_calendar'` → красный CI проекта (`TypeError: 'confirmation_token' is an invalid keyword argument for Appointment`, восемь `FAILED`), то есть модель каждый раз видела реальную причину падения. Итог потока тот же (8 находок «Задача T… не завершена», 31 done / 4 failed / 4 pending, гейт `gate-real-11-031620-2c5339` снова `pending` — одобрение израсходовано, `autofix_rounds=2`), но причина падения T8 теперь настоящая: расхождение имён полей в модели `Appointment`.


Провал не сразу зовёт человека: блокирующие находки превращаются в задачи-фиксы ([`services/autofix.py`](src/factory/services/autofix.py)), незавершённые задачи возвращаются в очередь, и поток уходит обратно в `execution` — до `FACTORY_AUTOFIX_MAX_ROUNDS` раундов. Гейт `HUMAN_ESCALATION` создаётся только когда раунды кончились или исчерпаны попытки верификации. **Если решение по эскалации уже есть** (владелец одобрил раньше или `FACTORY_AUTO_APPROVE_GATES=true` в dev/demo), поток не встаёт в `end`: `verification_node` выдаёт новый раунд авто-фикса с реальными задачами-фиксами ([`escalation_auto_rounds`](src/factory/config.py), по умолчанию 1; 0 — прежнее поведение «всегда стоп»). Без этого одобренный гейт не имел никакого эффекта: живой прогон `real-11` встал на `end` с 20 блокирующими находками при одобренной эскалации. Счётчик `escalation_rounds` в состоянии не даёт машине крутиться вечно, а `factory resume` после решения владельца обнуляет его — новый бюджет.

## Приёмка макета: Design Contract Enforcer (DCE)

Самоотчёт «макет соответствует» ничего не стоит: `conformance_criteria` пишет тот же
LLM, что рисовал макет, а grep по файлам путает `<h1>` в шапке сайта с заголовком
экрана. Поэтому макет судит **внешний детерминированный судья** —
[`services/design_contract.py`](src/factory/services/design_contract.py), обёртка над
`dce` (проект `aidesign`): десять чистых гейтов — `forbidden`, `contrast`, `spacing`,
`type`, `content`, `overflow`, `alignment`, `a11y`, `visual-diff`, `states`.

Включение: `FACTORY_DESIGN_CONTRACT_ENABLED=true` + `dce` в `PATH`:

```bash
npm i -g --prefix ~/.npm-global @design-contract-enforcer/cli    # сам CLI (нужен node >= 22)
cp scripts/dce.sh ~/.local/bin/dce && chmod +x ~/.local/bin/dce  # обёртка: находит node 22
```

Обёртка [`scripts/dce.sh`](scripts/dce.sh) нужна из-за шебанга `#!/usr/bin/env node`:
в PATH может стоять 21-й node, а в нём нет `node:sqlite` — CLI падает с
`ERR_UNKNOWN_BUILTIN_MODULE`. Обёртка сама находит `node` ≥ 22 и берёт CLI оттуда,
где он свежее: сначала из собранного монорепо aidesign (`DCE_AIDESIGN_DIR`), иначе
из npm-копии (`~/.npm-global`, переопределяется `DCE_NPM_PREFIX`) — то есть работает
и на машине без aidesign. `FACTORY_DCE_BIN` при этом не нужен. По умолчанию приёмка
выключена — 441 тест и CI работают без node и headless-браузера.

Что происходит на этапе DESIGN:

1. **Контракт из макета, без LLM.** `build_contract()` превращает `DesignSpec`
   в `tokens.json` и `rules.json` ровно в той форме, которую принимает схема DCE:
   все семь групп (`version`, `color`, `space`, `fontSize`, `radius`, `shadow`,
   `breakpoint`), цвета — вложенными ролями `color.<группа>.<имя>` (`text.primary`,
   `accent.on`, `border.subtle`), размеры — объектами DTCG (`{"$value": "16px"}`).
   Имена ролей и ступеней диктуют React-примитивы DCE (`--color-accent-on`,
   `--space-sm`, `--shadow-sm`): своей шкалой их не заменить. Палитра приводится
   к читаемым по WCAG AA парам (4.5 — текст, 3.0 — рамки и разделители), и каждое
   такое исправление попадает в `notes` → `build_issues` отчёта, как и токены
   макета, которым в контракте места нет (`font`).
2. **Спека экрана из макета.** `build_artifact_spec()` даёт `artifact.spec`
   (`Box`/`Stack`/`Card`/`Heading`/`Text`/`Divider`), только компоненты и пропсы
   контракта, без инлайн-стилей. Значения пропсов-токенов идут **без префикса
   группы** (`tone: "text.primary"`, `padding: "md"`, `size: "lg"`):
   `validateSpec` приписывает `tokenGroup` сам, а гейт `contrast` читает пропс как
   `color.<значение>`. Текст обрезается до `content.maxLength` и чистится от
   пробелов по краям: гейт `content` бракует и «TODO», и `"  текст  "`.
3. **Прогон судьи.** `dce baseline --manifest … --contract …` снимает эталон
   **один раз**, дальше каждый прогон идёт только `dce screens --contract …
   --manifest … --out …` и сравнивает актуальную спеку с этим эталоном. Эталон
   заморожен намеренно: переснимай его каждый прогон — и `visual-diff` сравнивал бы
   спеку саму с собой. Изменился макет — гейт покажет процент расхождения пикселей
   (`--rebaseline` / `FACTORY_DCE_REBASELINE=true` принимает изменение и переснимает
   эталон). Файлы входа/выхода — `design-contract/` в каталоге проекта
   (`tokens.json`, `rules.json`, `specs/`, `manifest.json`, `baseline/`,
   `report.json`, `shots/`).
4. **Вердикт** ([`domain/design_contract.py`](src/factory/domain/design_contract.py))
   ложится в `state["design_contract"]`, в аудит (`design contract: pass|fail|error`),
   в контекст гейта `DESIGN_APPROVAL` и в отчёт верификатора.

`requiredStates` объявляет шесть состояний. `empty`, `long-text` и `rtl` harness DCE
выводит из спеки, `overflow` закрывает гейт на ширине 320px, а `loading` и `error`
требуют авторского варианта в `spec.states` — `build_artifact_spec()` кладёт их сам
(`Box` с двумя строками ожидания и `Box` с заголовком, причиной и кнопкой
«Повторить»). Дерево варианта обязано отличаться от основной спеки и от соседнего
состояния: одинаковое дерево DCE отвергает как «состояние не описано», а
объявленное состояние без варианта даёт гейту `states` `error`, а не проверку.

Живой прогон (`dce` из PATH, node ≥ 22 + headless Chrome): макет из Design-агента
проходит 10 гейтов из 10 и все шесть состояний (`empty`, `overflow`, `long-text`,
`rtl`, `loading`, `error`). Повторный прогон берёт эталон из прошлого прогона;
правка текста экрана краснит `visual-diff` (6.55% пикселей на 320px, 0.29% на
768px), `--rebaseline` принимает новую версию макета. Макет с плейсхолдером «TODO»
в заголовке краснеет (`content` + `states`, 80% гейтов, дефекты с JSON Pointer) —
судья `pass` не штампует.

| Вердикт | Значение | Что делает фабрика |
|---|---|---|
| `pass` | все гейты зелёные | `design_conformance_pct` = доля пройденных гейтов |
| `fail` | есть нарушения контракта | вердикт в `DESIGN_APPROVAL`, `error`-находки в верификаторе |
| `error` | проверка не состоялась (нет эталона/браузера/правила) | `warning` + запись в `errors`; это **не** зелёный |
| `skipped` | флаг выключен или `dce` не найден | предупреждение в верификаторе, дальше работает прежняя эвристика |

Гейты DCE **не** останавливают граф: красный вердикт — это данные для человека на
гейте `DESIGN_APPROVAL`, а не запрет на разработку. `dce run`/`dce eval` (LLM внутри
цикла автора) фабрика не вызывает: все расходы на LLM идут через `BudgetRouter`.

Ручная приёмка макета проекта (без графа) — команда `dce-check`: берёт
`design.json` из каталога проекта, печатает гейты, состояния и дефекты; код
возврата 0 — `pass`, 1 — `fail`/`error`, 2 — нет макета или `dce`:

```bash
factory dce-check my-project
factory dce-check my-project --rebaseline   # принять изменившийся макет
factory dce-check my-project --json         # отчёт целиком в JSON (для CI)

# фейковый судья для тестов/отладки — пишет отчёт в --out
pytest tests/test_design_contract.py -q
```

## Нишевая стратегия, живой поиск аналогов и pitch

**Скауты с разной «оптикой»** ([`agents/ideation.py`](src/factory/agents/ideation.py)): `grok` ищет узкую боль, `gpt` — рыночную неэффективность и издержки, `claude` — инфраструктурный слой. Идеи с одинаковым нормализованным title отсекаются (дедупликация до попадания в шорт-лист).

**Бюджет на идеацию.** Каждый скаут проходит через `BudgetRouter.assign()`: квоты free-tier расходуются так же, как в исполнении. Если нужна платная модель, скаут **не вызывается** — создаётся гейт `SPEND_APPROVAL`, а при resume уже существующий гейт переиспользуется (без дублей).

**Живой RealityFilter** ([`services/reality_filter.py`](src/factory/services/reality_filter.py)): вместо эвристик — запросы к GitHub Search (`"фраза" in:name,description`), HN Algolia (`nbHits`) и Product Hunt (`topics(query:)`, только с токеном; посты в API v2 текстом не ищутся). Ответы кэшируются (`FACTORY_REALITY_CACHE_TTL_SECONDS`), любая сетевая ошибка изолирована: идея проверяется эвристиками, пайплайн не падает. Число аналогов >= `FACTORY_DUP_THRESHOLD` → идея отсеивается.

**Нишевый тезис в самой идее** ([`domain/idea.py`](src/factory/domain/idea.py)): `Idea.niche` — `NicheThesis`:

| Блок | Что требует фабрика |
|---|---|
| Рвы (`moats`) | 2+ естественных преимущества: данные, сеть, бренд, издержки, дистрибуция, интеграции + почему они держатся |
| Масштабируемость | `moats_hold_scaling`, `scaling_barrier` — рвы не исчезают при росте |
| Рынок | `market_width` (сколько сегментов/каналов) и `market_depth` (частота использования) |
| Издержки | `cost_advantage`, `cost_gap_pct` — на сколько дешевле конкурентов |
| Вытеснение | `displacement_plan` — как выдавливаем конкурентов ценой |
| Платформа | `platform_layer`, `platform_lock_in` — становимся нижним слоем для всех, кто заходит в нишу после нас |
| Аудитория | `audience`: сегмент, размер, достижимые каналы, доля платящих |
| Фазы | `phases` pre_seed → seed → a → b → c: цель, `must_do`, KPI, капитал |

Детерминированная оценка: `niche_score()` (рвы 30 %, фазы 15 %, издержки 15 %, масштабируемость/платформа 20 %, рынок/вытеснение 20 %), а ранжирование идёт по `opportunity_score = rank_score * (0.5 + niche_score)`: идея без проработанной ниши теряет половину веса.

**Pitch-документ** ([`agents/pitch.py`](src/factory/agents/pitch.py)): поток `ideation → [IDEA_APPROVAL] → pitch → design → …`. После одобрения идеи и **до** макета создаётся `pitch.json` + `pitch.md` в каталоге проекта: проблема, решение, аудитория, TAM/SAM/SOM, рвы, бизнес-модель, go-to-market, таблица фаз с капиталом, запрос денег, риски и слайды. Фазы в deck сливаются с `Idea.niche.phases` (ниша — источник правды по лестнице pre_seed→C). Если модель недоступна, deck собирается детерминированно из `Idea.niche` — презентация не блокирует разработку продукта.

**Сверка со стадиями после запуска** ([`domain/phase_review.py`](src/factory/domain/phase_review.py)): аналитика не заканчивается отчётом. `reporting_node` и `strategy_node` каждый цикл заново сверяют живые метрики (Plausible/Stripe/`metrics.json`) с KPI текущей стадии:

| Вердикт | Условие | Что делает фабрика |
|---|---|---|
| `no_phases` | в состоянии нет фаз | пишет «фазы не заданы», ранжирование без изменений |
| `behind` | метрики нет, KPI не сопоставлен, негативный sentiment | `iterate` — задачи в execution |
| `on_track` | KPI не выполнен, но данные есть | продолжает стадию |
| `ready_to_advance` | все KPI текущей стадии выполнены | `next_phase` указывает следующую, гейт `KILL_CONTINUE` видит `phase_review` |
| `completed` | пройдены все стадии, KPI C выполнен | фиксирует завершение лестницы |

KPI-строка парсится детерминированно (`mrr|arr|revenue`, `dau|users`, `conversion|cr`, `retention`; суффиксы `k/m`, `%` → доля). Стадию нельзя «объявить пройденной» из LLM: вердикт считает код, а `phase_review` попадает в `state`, в `StrategyReport.to_gate_context()` и в текст отчёта.

## Веб-интерфейс

Веб-дашборд — FastAPI REST API + одностраничное приложение (тёмная тема) поверх того же `FactoryGraph`. Гейты решаются прямо в браузере (human-in-the-loop сохраняется на уровне кода — веб-слой лишь вызывает `GateRegistry.decide`).

```bash
factory web --host 127.0.0.1 --port 8000
# → http://127.0.0.1:8000
```

Возможности («Control Room», тёмная/светлая тема):

| Раздел | Что можно делать |
|---|---|
| Overview | KPI-карточки, запуск потока (sync или async с job-поллингом), поиск/фильтры потоков, автообновление |
| Gates | все гейты, approve/reject с комментарием |
| Signals | свежие тренды Hacker News / GitHub / Product Hunt |
| Metrics | латентность и коды ответов по эндпоинтам |
| Settings | tenant_id, API-ключ, admin-токен (хранятся только в `localStorage`), перечитывание конфигурации |

Клик по потоку открывает панель с вкладками: сводка и прогресс, рынок и ERRC
(Голубой океан), задачи, гейты, артефакты (файлы, маркетинг-кит, публикация),
аудит-лог; оттуда же resume и деплой.

REST API: `/api/health`, `/api/config`, `/api/threads`, `/api/threads/<id>`, `/api/threads/run`, `/api/threads/resume`, `/api/gates`, `/api/gates/<id>/decide`, `/api/signals`, `/api/deploy`, `/api/marketing/<project>`, `/api/unsubscribe` (публичная отписка в один клик — вне проверки API-ключа). Интерактивная документация — `/docs` (Swagger UI).

## Тесты

```bash
pytest
```

Тесты герметичны: [`tests/conftest.py`](tests/conftest.py) на время сессии отключает чтение `.env`, поэтому значения приходят только из `os.environ`, который выставляют сами тесты. Рабочие ключи 2GIS/Yelp и включённый живой поиск в `.env` владельца на прогон не влияют.

Покрыто (1228 тестов): модели (валидация, ранжирование, DAG-проверка), гейты (блокировка protected-действий), Budget Router (исчерпание квот, эскалация), фильтр реальности (дубли, регулируемые сферы), mock-LLM (строгий JSON), веб-слой (health, потоки, гейты, сигналы, деплой, статика), приёмка макета DCE (сборка контракта и спеки, авторские состояния `loading`/`error` из `requiredStates`, замороженный эталон visual-diff — повторное использование, `--rebaseline`, пометка «макет изменился», разбор отчёта, `skipped`/`error` как «нет вердикта», вердикт в верификаторе, команда `factory dce-check` — коды 0/1/2 и `--json`; всё на фейковом бинаре, без node и браузера), проспектинг ([`tests/test_outreach.py`](tests/test_outreach.py): валидация тега OSM против инъекции в Overpass QL, фильтр лидов без канала связи и дублей — включая дубль по одному e-mail, перебор зеркал Overpass при 502 и остановка на пустом 200, подстановка города из района запроса, кэш и изоляция сети, персонализация письма и фолбэк без LLM, отказ `PermissionDenied` для pending-гейта, для чужого лида и для гейта другого типа, `unlocks=[send_to_customer:<id>]` на каждого адресата в `growth_node`, dry-run и запись `denied` в `outreach_log`, отсутствие повторной отправки при resume, список отказов `OptOutStore` — адрес и `*@домен`, идемпотентность, переживание перезапуска, fail-closed на битом файле, блокировка отправки при одобренном гейте, честные статусы `suppressed`/`channel_unsupported`, видимость через `factory leads` и `/api/outreach/{project}`), проспектинг, часть вторая ([`tests/test_outreach_plus.py`](tests/test_outreach_plus.py): шаблоны по категориям — алиасы OSM и справочников, персонализация и лимиты `render()`, разные тексты у разных категорий, шаблон как фолбэк и как рамка промпта, дозаполнение «половины» JSON от LLM; отписка в один клик — roundtrip подписи и отказ подделанному токену, `List-Unsubscribe-Post` только при заданном URL, `apply_token()` гасит адрес, идемпотентен и не отдаёт 500 при сбое стора, `GET` показывает подтверждение и ничего не меняет, `POST` отписывает, эндпоинт работает при `FACTORY_REQUIRE_API_KEY=true`; пул ящиков — чтение реестра и терпимость к битому файлу, дедупликация отправителей, выбор наименее загруженного за сутки, `count_today_sender` без dry-run, ротация двух ящиков с `sender` в журнале, `MailPool.from_settings`, `mail-test --all`, `--login-only` и пропуск ящика с `enabled: false`; справочники — 2GIS-контакты и атрибуция, пропуск записей без названия, Yelp только телефонные лиды, без ключей сеть не трогается, сетевая/HTTP-ошибка → пустой список, `enrich()` только пустых полей и пропуск чужого бизнеса, слияние с OSM и дедупликация, живучесть при сломанном справочнике, юнит-экономика LLM — цена модели по приоритету конфиг → публичный прайс → free → unknown, деньги за вход И выход токенов, привязка расхода к потоку через `bind_project`, накопитель `llm_spend.json`, строка расхода в отчёте и `factory cost`), последняя миля публикации ([`tests/test_publish_lastmile.py`](tests/test_publish_lastmile.py): одобренный гейт `public_comm` доводит черновик до записи публикации, pending — отказ без внешних вызовов, повторный вызов идемпотентен (`already: true`), гейт без потока/без черновика — внятная ошибка, `factory resume` после публикации не дублирует отправку, `factory publish --gate/--json` и пакетный обход одобренных гейтов, `gate decide --approve` публикует сам, `--no-publish` оставляет решение без публикации, `POST /api/gates/{id}/decide` возвращает блок `publication` и не трогает гейты других типов).

Изоляция арендаторов — не только файловая (L29): [`tests/test_tenant_isolation.py`](tests/test_tenant_isolation.py) — у гейта и у потока теперь есть владелец, чужой гейт не читается, не решается и не разблокирует действие, чужой поток не читается и не запускается (`PermissionDenied` + `tenant.access_denied` в аудите), глобальный процесс не читает записи тенанта, а `Settings(tenant_id=…)` уводит в `data/tenants/<slug>/` ещё и журнал отправок, каталог деплоя и снапшоты Notion.

Одобренная эскалация верификации продолжает поток (L30): [`tests/test_escalation_continue.py`](tests/test_escalation_continue.py) — авто-одобренная эскалация выдаёт новый раунд авто-фикса с реальными задачами-фиксами и уходит обратно в `execution`, `escalation_auto_rounds` не даёт крутиться вечно, pending-гейт по-прежнему останавливает поток, `factory resume` обнуляет бюджет эскалаций. Хранилище чекпоинтов (L31): [`tests/test_storage_retention.py`](tests/test_storage_retention.py) — отчёт по потокам, бэкап читаемой копии (в том числе на живой БД), ротация до `keep`, `keep=0` без удаления, честные отказы на отсутствующей и битой БД, `VACUUM` после чистки, `factory storage report|backup|vacuum` и перенос `backup_dir` в каталог тенанта. Хостинг бэкенда продукта (L32): [`tests/test_backend_hosting.py`](tests/test_backend_hosting.py) — детект FastAPI/Flask вне тестов, `render.yaml` + `Procfile`, честный `reason=backend_not_hosted` без ложного «деплоя» и без штрафа в оценке качества, Render REST (владелец, поиск/создание сервиса, `POST /deploys`, URL), `no_git_remote`/`no_owner`/`service_failed` вместо выдуманного адреса; герметичность настроек: [`tests/test_settings_isolation.py`](tests/test_settings_isolation.py) — тёплый кэш `get_settings()` больше не переезжает между тестами (иначе `test_pipeline.py` писал чекпоинты в рабочий `data/`). Чистота отчёта верификатора (L33): [`tests/test_verification_noise.py`](tests/test_verification_noise.py) — `warnings summary` не съедает хвост красного CI (строки `FAILED` остаются, deprecation-строки вырезаются), `test_spec` не запускается для `pending`/`failed` задач (дубль находки «Задача T… не завершена»), но по-прежнему проверяется у `done` и у задач без состояния. Продолжение L34 там же: фильтр до обрезки лога (реальный прогон pytest с 80 предупреждениями и падением — `FAILED` виден, `DeprecationWarning` нет), выбрасывание продолжений предупреждений, контракт незавершённой задачи не даёт второй находки, контракт `done`-задачи и сиротский файл контракта — дают. Стабильность вердикта CI (L35): [`tests/test_ci_stability.py`](tests/test_ci_stability.py) — остаточная локальная БД не меняет вердикт CI и возвращается на место, созданное тестами не остаётся в рабочей копии, закоммиченная БД не прячется, «красно → зелёный» = `flaky` и не блокирует задачу, подтверждённый красный остаётся блокирующим, сменившийся набор падений помечается `flaky`, транзиентный `disk I/O error` по-прежнему перепроверяется, верификатор даёт warning вместо critical на плавающем CI, промпт исполнителя требует изоляции тестов.

Обратная связь CI → исполнитель (L36, L37): [`tests/test_ci_feedback.py`](tests/test_ci_feedback.py) — сигнальные строки (исключение + список `FAILED`, без SQL-полотна), `assert`-падения как сигнал, не-pytest лог даёт пустую выжимку и хвост-фолбэк, лимит длины соблюдается, реальный прогон pytest с 5000 символов печати перед падением отдаёт причину в детали, находка верификатора несёт текст исключения; приёмка фикс-задачи: частичный прогресс 6 → 4 принимается, 6 → 2 с новыми падениями принимается с пометкой «задето зелёное», тот же набор падений — провал «фикс не сдвинул CI», падений больше — провал, сломанный зелёный CI — провал, обычная задача по-прежнему не отвечает за чужие падения, но новая поломка — регрессия, текст ошибки несёт сигнальные строки, а не хвост.

Гейт эскалации и `resume` (L38): [`tests/test_escalation_gate.py`](tests/test_escalation_gate.py) — эскалация верификации создаётся на потоке, а не на слаге идеи, и видна в `gate list` потока, QA-эскалация тоже, `resume` при `PENDING`-гейте не добавляет ни одного чекпоинта и не тратит попытку верификации (no-op), одобренный гейт блокировкой не считается.

Подсказки исполнителю (L39): [`tests/test_import_audit.py`](tests/test_import_audit.py) — аудит импортов находит имя, которого нет в локальном модуле, и молчит про объявленные имена, внешние пакеты, относительные и подмодульные импорты, `import *`, `try/except ImportError`, `if TYPE_CHECKING:`, `node_modules` и `data`; битый файл не роняет аудит, импорт несуществующего модуля — не пробел, `top_level_names()` берёт объявления верхнего уровня (включая тела `if`), но не локальные переменные функций; блок промпта укладывается в 700 символов и пуст на чистом проекте; промпт исполнителя перечисляет отсутствующий `tests/test_integrations.py`, не перечисляет существующий, называет `IdempotencyKey (нет в app.models)` и остаётся короче 20 000 символов.

Провал `test_spec` без шума (L40): [`tests/test_spec_detail.py`](tests/test_spec_detail.py) — из вывода pytest с секцией `warnings summary` в деталь попадают `E   assert …`, `E   TypeError …` и строки `FAILED`, а `DeprecationWarning`/`datetime.utcnow()` не попадают; шум снимается ДО обрезки (в хвосте последних 1200 символов сырого лога причины падения уже нет, а в детали — есть); бюджет детали соблюдается и на 400 строках ошибок; без сигнальных строк остаётся хвост очищенного вывода, пустой вывод даёт пустую деталь; текст ошибки задачи и промпт ретрая несут настоящую причину и не содержат `DeprecationWarning`.

Креды не уходят в Render (L41): [`tests/test_backend_hosting.py`](tests/test_backend_hosting.py) —
`_public_repo_url()` вырезает и `token@`, и `user:token@`, чистый https и ssh-адрес остаются
нетронутыми, пустая строка не падает; при remote с токеном тело `POST /services` содержит
`repo: https://github.com/owner/proj.git`, а токена нет ни в одном вызове Render.

Отказы Render (L42): [`tests/test_backend_hosting.py`](tests/test_backend_hosting.py) —
`render_refusal()` узнаёт 402 «payment information…» и 400 «repository URL is invalid or
unfetchable», не путает их с «имя занято» и пустым текстом; `deploy()` при 402 даёт
`reason: render_billing_required` и подсказку с адресом биллинга, при недоступном репо —
`repo_unfetchable` и подсказку про GitHub App, в обоих случаях делает ровно один
`POST /services`; текст ответа больше не обрезан до 200 символов («Accepted formats» видно),
а конфликт имени по-прежнему перебирает варианты имени.

Бэкенд без карты в serverless (L43): [`tests/test_backend_hosting.py`](tests/test_backend_hosting.py) —
адаптер `api/index.py` импортирует приложение продукта и делает `os.chdir("/tmp")` ДО импорта
только когда в коде есть относительный SQLite, `vercel.json` уходит с rewrite `/(.*)` →
`/api/index`, `PATCH /v9/projects/{name}` снимает пресет и защиту
(`{"framework": null, "ssoProtection": null}`), тело же `POST /v13/deployments` остаётся с
`projectSettings: {"framework": null}`, а `skipAutoDetectionConfirmation=1` на месте; свежий
проект (PATCH 404) деплоится второй раз уже без пресета; отказ Render (402/400, а также
500/сеть) приводит к serverless-деплою с `platform: vercel` и видимой причиной отказа в логе;
деплой ждёт `READY` (`QUEUED` → `BUILDING` → `READY`), `ERROR` даёт
`reason: vercel_build_failed` без исключения, HTTP-отказ на создании деплоя не повторяется.

Per-project публичный репозиторий для Render (L44): [`tests/test_backend_hosting.py`](tests/test_backend_hosting.py) —
шаблон `FACTORY_RENDER_PUBLIC_REPO` разворачивается в отдельный репозиторий проекта
(`{project}` → слаг, шаблон без плейсхолдера — родительский), слаг совпадает с именем
сервиса Render, токен вставляется только в push-адрес и только в https (ssh и уже
авторизованный шаблон не трогаются), ветка продукта уходит в публичный репозиторий, а
`POST /v1/services` получает `repo` без логина/токена; отказ push даёт
`reason: public_repo_push_failed`, ни одного запроса к Render и токен, вырезанный из
текста git (`***@`), а с `FACTORY_VERCEL_TOKEN` — падение в serverless.

Docker-контейнер на Hugging Face Spaces (L45): [`tests/test_backend_hosting.py`](tests/test_backend_hosting.py) —
хост Space склеивается из владельца и имени (`owner-name.hf.space`, только `a-z0-9-`),
токен остаётся в userinfo push-адреса, `Dockerfile` фабрики отдаёт `EXPOSE 7860`,
`ENV PORT=7860` и старт командой продукта (без `requirements.txt` — минимальные
зависимости фреймворка), старый фронтматтер `README.md` уступает место фронтматтеру
Space (`sdk: docker`, `app_port: 7860`); деплой создаёт Space (`type/name/sdk`,
токена нет ни в одном теле запроса), пушит ветку `main` и отдаёт
`https://owner-proj.hf.space`, существующий Space переиспользуется без второго
`POST /api/repos/create`, `Dockerfile` продукта не перезаписывается, Space уходит в
организацию, когда токен ей принадлежит; отказ токена (401) даёт
`reason: hf_token_rejected`, упавший push — `hf_space_push_failed` без токена в логе,
`runtime.stage: RUNTIME_ERROR` останавливает опрос (`hf_space_not_running`, ровно два
GET), `402` на `POST /api/repos/create` назван отдельно — `hf_pro_required` с текстом
про PRO в логе, без push'а и без опроса стадии (17 проверок L45, 73 в файле), а отказ HF
при заданном `FACTORY_VERCEL_TOKEN` уводит бэкенд в serverless
(`HF Spaces отказал (hf_space_push_failed)` в логе).

Приложение, а не только лендинг (L48): [`tests/test_app_products.py`](tests/test_app_products.py) —
детектор типа продукта (идея BarberFlow → `app` с шестью признаками, лендинг остаётся лендингом,
пустая идея — лендинг), промпт архитектора для приложения требует бэкенд, `requirements.txt` и
pytest-проверки поведения и не несёт ни запрета Tailwind, ни лимита «не более 6 задач», гейт
структуры бранит неполный план и принимает полный, у лендинга молчит, структурные пробелы —
жёсткие блокеры и ухудшают ранг черновика, исполнитель знает пути `requirements.txt` и
`app/main.py` и вставляет правила приложения только в python-проект, верификатор блокирует
приложение без тестов и терпит лендинг, `verify()` сам выводит тип из идеи. Манифест
зависимостей (L48): [`tests/test_deps_manifest.py`](tests/test_deps_manifest.py) — сторонние
импорты без stdlib/локальных/dev-пакетов, `missing_requirements`, сопоставление `yaml → PyYAML`
и `PIL → Pillow`, авто-фикс создаёт манифест с установленной версией и идемпотентен, дописывает
к существующим строкам, не выдумывает версию для неустановленного пакета, `requirements_block()`
перечисляет пробелы, а шаг `deps` в CI появляется только у проекта со сторонними импортами,
краснеет на необъявленном пакете и зеленеет после объявления.

Мобильное приложение (L49): [`tests/test_mobile_products.py`](tests/test_mobile_products.py) —
идея «мобильное приложение для записи» даёт `mobile`, та же идея без мобильных
признаков остаётся `app`, лендинг — лендингом, пустая идея типом не становится;
промпт архитектора для мобильного требует Expo/React Native, `app.json`,
`package.json`, экраны и `__tests__`, а правила `test_spec` запрещают `npm test`,
`npx jest` и `npx tsc`; гейт структуры бранит мобильный план без манифеста, экранов
и тестов, полный мобильный план принимает, а у веб-приложения поведение не
изменилось; npm-манифест считает импорты (включая `require`, динамический `import`
и тесты), отбрасывает встроенные модули node, локальные алиасы (`@/`, `src/`) и
локальные модули, называет `missing_packages` и переживает битый `package.json`;
`detect_checks()` добавляет `js_syntax`/`npm_deps`/`npm` только JS-проекту (в
python-проекте их нет), `.js` с ESM-`import` не считается синтаксической ошибкой,
`const a = ;` краснеет с именем файла, необъявленный пакет краснеет (`expo`,
`lodash`), объявленный — зеленеет, `npm` без `node_modules` — `env_issue`, а не
провал; исполнитель вставляет правила React Native по `product_kind` ещё до первого
коммита (по одному `package.json` — тоже) и знает пути `App.tsx`,
`src/screens/BookingScreen.tsx`, `__tests__/booking.test.tsx`; верификатор блокирует
мобильное приложение без jest-тестов и терпит «тесты есть, запустить нечем»,
DoD перечисляет шаги `js_syntax`/`npm_deps`/`npm` и не дублирует находку про `npm`;
деплой отказывает честно (`platform: mobile`, `reason: mobile_store_not_configured`)
и пишет `MOBILE_RELEASE.md` с командами EAS.

Пофайловая запись (L50): [`tests/test_per_file_writing.py`](tests/test_per_file_writing.py) —
путь из ответа модели чистится (`./a.py`, `/a.py`, `` `a.py` ``) или отвергается
(`../`, каталог, `http://…`); план файлов убирает дубли, дописывает файл из
`test_spec` и держит обязательные файлы под лимитом; промпт плана перечисляет
обязательные и существующие файлы, а промпт файла говорит про один этот файл
(назначение, остальные файлы задачи, уже написанные файлы, правила, «ПОЛНОЕ
содержимое»); задача в режиме `per_file` — это план + по вызову на файл: оба файла
записаны, `files_changed` их перечисляет, снапшот 40×80 в промпты не уходит, а
второй файл видит объявленные имена первого; забытый моделью файл из `test_spec`
всё равно создаётся; пустой ответ на второй файл ретраится **только** для него
(первый файл запрошен один раз); битый Python лечится `FilesPatch`-ремонтом без
нового вызова «напиши файл»; красный `test_spec` откатывает копию, второй план
несёт текст ошибки, а промпт файла — прошлый текст модели; файл, который так и не
стал валидным, валит задачу честно и не оставляет мусора; демо-заглушка LLM
отвечает на оба новых запроса, поэтому `per_file` работает и в mock-режиме;
`executor_write_mode` принимает `per_file` и отвергает неизвестное значение.

Карта проекта (L51): [`tests/test_symbol_index.py`](tests/test_symbol_index.py) —
обход проекта пропускает `node_modules`/`.venv`/`dist`/`.expo`/`android`/`ios` и
артефакты фабрики (`state.json`, `design.json`, `pitch.md`); `module_dotted()`
снимает `src/` и `__init__`; `py_symbols()` достаёт `def`/`class`/константы, но не
методы и вложенные функции (сигнатуры — через `ast.unparse`); `js_symbols()` знает
`export function`, `class`, `export const`, `exports.X =`; связи по импортам
считаются в обе стороны (`imported_by`), понимают относительные импорты и
`from .db import get_session`, а внешние пакеты и импорты вне проекта игнорируются;
битый Python-файл индекс не роняет; `index_block()` печатает объявления и связи,
помечает файлы задачи `--- ★` и ставит их первыми, уважает бюджет символов
(«… ещё N модулей опущено»), под жёстким лимитом сжимает файл задачи до одной
строки, но не выбрасывает, а на пустом проекте честно говорит, что модулей нет;
`relevant_paths()` предпочитает совпадение с именем файла совпадению с каталогом,
игнорирует стоп-слова и текст без латиницы, срабатывает на объявленные имена;
`focus_contents_block()` отдаёт файл целиком, соблюдает пофайловый и общий лимит,
пропускает отсутствующие и гигантские файлы; промпт исполнителя содержит ПОЛНЫЙ
текст файла задачи (а не первые 80 строк) и карту остальных модулей — без их кода;
пофайловые правила несут карту объявлений; при падении индекса промпт
откатывается к старому снапшоту.

Класс задачи и её бюджет (L52): [`tests/test_task_class.py`](tests/test_task_class.py) —
сильные признаки (миграции, идемпотентность, доступ/роли, транзакции) сами по себе
дают инфраструктуру, два слабых складываются, а одиночный `.env`/Dockerfile — нет;
пустая задача — фича; `task_text()` собирает все поля; `reason()` называет признаки;
`patch_attempts()`/`per_file_attempts()` повышают бюджет только инфраструктуре и
никогда не понижают базу; исполнитель в files-режиме реально доходит до четвёртого
захода (фича падает на третьем) и пишет класс в `run.notes`; в пофайловом режиме
пустой файл пробуется 3 раза за заход (6 × 3 вызовов); настройка
`infra_task_attempts` читается из окружения.

Реальные внешние проверки (L53): [`tests/test_external_checks.py`](tests/test_external_checks.py) —
обнаружение по файлам (`package-lock.json`, `Dockerfile`, `init_db()` по AST,
стартовая страница); `init_db()` дважды на настоящем sqlite: `CREATE TABLE IF NOT
EXISTS` проходит, `CREATE TABLE` без `IF NOT EXISTS` падает на «already exists», и
рабочая копия остаётся без `state.db`; `npm ci` без npm, оффлайн и таймаут — «не
запускалась», расхождение lock-файла — провал; `docker build` без докера и с лежащим
демоном — пропуск, успешная сборка убирает образ (`rmi -f`), провал сохраняет лог;
браузер: ошибки консоли и пустой текст — провал, отсутствие пакета/страницы/chromium
— пропуск; исключение внутри проверки не выходит наружу; верификатор по умолчанию
внешние проверки не запускает, с флагом — пишет находку `error` и `external:…` в
`checks_run`, а пропуск помечает `:skipped` без находки.

Сложность продукта (L54): [`tests/test_complexity.py`](tests/test_complexity.py) —
лендинг из одного файла и каталог модулей без импортов сложность не подтверждают (и
называют причину), а два связанных модуля со сквозным сценарием подтверждают;
разорванный контракт (`from app.service import ghost`, которого нет) снимает вердикт;
юнит-тесты без HTTP-клиента — не e2e, а файл `test_smoke.py` и playwright-маркер —
e2e; jest-тесты считаются по `it(...)`/`test(...)`; `reporting_node` кладёт замер в
`state["complexity"]`, в отчёт и в контекст гейта; `factory complexity` выходит 0/1/2.

## Дорожная карта (из спецификации)

- [x] **Фаза 0** — LangGraph + checkpointing, Notion-интеграция (snapshot-режим), гейты
- [x] **Фаза 1** — Idea Scout (JSON), дедупликация, Planning Council (граф задач)
- [x] **Фаза 2 (фундамент)** — Budget Router, исполнители с `state.json`, QA-совет
- [x] **Фаза 2.5 (e2e-валидация)** — сквозной прогон на реальном проекте
  (`data/projects/real-e2e-01`): 21/21 `test_spec` зелёные, независимый
  верификатор с `_relax_grep_quotes` (кавычки JS-ключей, хеши Vite,
  `psql $DATABASE_URL`, кириллица в PDF)
- [x] **Фаза 3 (фундамент)** — `Deployer` (Netlify/Vercel, dry-run без токена),
  `MetricsAggregator` (metrics.json → Plausible → deploy_only → none),
  ежедневный отчёт с явной пометкой «метрики не собраны»
- [x] **Фаза 3 (git push)** — `GitService.push()` + `FACTORY_GIT_REMOTE_URL`:
  код пушится в remote до деплоя, чтобы хостинг собирал запушенный коммит;
  ошибки push не роняют граф (`state.git_push.error`)
- [x] **Фаза 3 (Vercel REST)** — сбор файлов с учётом `.gitignore`, лимитов
  (100 файлов / 5 МБ) и пропуском бинарников; убран ложный `teamId=project_id`
- [x] **Фаза 3 (Notion upsert)** — `sync_task_graph` и `update_task_statuses`
  больше не создают дубли: Project ищется по имени, задачи обновляются через
  `PATCH /v1/pages/{id}` вместо повторного `POST`
- [x] **Фаза 3 (реальный трафик)** — Plausible Stats API: `FACTORY_PLAUSIBLE_API_KEY`
  + `_SITE_ID` → DAU и конверсия `/signup`; ошибки сети изолированы (фолбэк,
  исключение наружу не выходит)
- [x] **Фаза 4 (фундамент)** — Growth-слой: `growth_node` создаёт гейт
  `PUBLIC_COMMUNICATION`, `publish_node` публикует только при APPROVED
  (иначе `PermissionDenied`), аудит-запись в `state.published`
- [x] **Фаза 4 (Telegram)** — реальный коннектор публикации: `FACTORY_PUBLISH_TELEGRAM_TOKEN`
  + `_CHAT_ID` → `sendMessage` после APPROVED гейта; ошибки сети не роняют граф
- [x] **Фаза 4 (email)** — SMTP-коннектор: `FACTORY_PUBLISH_EMAIL_SMTP_HOST/_PORT/_USER/`
  `_PASSWORD/_FROM/_TO` → `send_message` (`publish:email`) после APPROVED гейта;
  STARTTLS для 587, SSL для 465; ошибки SMTP уходят в `published[].error`
  (уходят в `published[].error`), AI-раскрытие дописывается в текст
- [x] **Фаза 3 (cron-отчёты)** — `factory report --thread X [--notify]`:
  read-only снимок метрик + рекомендация `ReportAgent`, гейт не создаётся
- [x] **Фаза 3 (Stripe)** — `FACTORY_STRIPE_API_KEY` → MRR (нормализация
  day/week/month/year) и retention (доля активных подписок за 30 дней);
  комбинируется с Plausible в одном снимке, ошибки изолированы
- [x] **Фаза 3 (пагинация)** — Stripe (`has_more`/`starting_after`) и Notion
  (`has_more`/`next_cursor`): >100 подписок и >100 задач больше не теряются;
  частичный сбой второй страницы сохраняет уже собранное
- [x] **Фаза 3 (кэш метрик)** — `FACTORY_METRICS_CACHE_TTL_SECONDS`:
  TTL-кэш живых метрик для веб-дашборда; `metrics.json` главнее кэша,
  `none`/`error` не кэшируются, есть `invalidate_cache()`
- [x] **Фаза 5 (изоляция тенантов)** — `FACTORY_TENANT_ID`: `workdir_root`,
  `gates_dir`, `checkpoint_db_path` сдвигаются в `data/tenants/<slug>/`;
  slug валидируется (`[a-z0-9_-]`, ≤64), путь за пределы `data/tenants` невозможен
- [x] **Фаза 5 (настройки на тенанта)** — `get_tenant_settings(slug)` с кэшем
  по slug + `create_factory_graph(tenant_id)`: один процесс обслуживает
  несколько тенантов, у каждого свои хранилища
- [x] **Фаза 5 (резолв тенанта в HTTP)** — заголовок `X-Tenant-Id`:
  `settings_for(request)` / `graph_for(request)` во всех эндпоинтах;
  невалидный slug → 400, потоки и гейты тенантов не пересекаются
- [x] **Фаза 5 (auth тенантов)** — `FACTORY_TENANT_API_KEYS="slug:key,..."`:
  `X-Tenant-Id` требует `Authorization: Bearer <key>`; чужой ключ → 401,
  незарегистрированный тенант → 403, сравнение через `hmac.compare_digest`
- [x] **Фаза 5 (владелец записи, L29)** — изоляция перестала быть только
  файловой: `Gate.tenant_id` и `state["tenant_id"]` — часть записи; чужой гейт
  не читается, не решается и не разблокирует действие, чужой поток не читается
  и не запускается (`PermissionDenied`), отказ уходит в аудит
  `tenant.access_denied`; в `data/tenants/<slug>/` сдвигаются ещё и журнал
  отправок, каталог деплоя и снапшоты Notion
- [x] **Фаза 5 (персист бюджета LLM)** — счётчики трат пишутся в
  `llm_usage.json` рядом с `workdir_root` (на тенанта): дневной лимит
  переживает рестарт, чужая дата обнуляет счётчики
- [x] **Фаза 5 (квота проектов)** — `FACTORY_MAX_PROJECTS_PER_TENANT`:
  превышение → 429, повторный запуск существующего потока квоту не тратит,
  квоты тенантов независимы
- [x] **Фаза 5 (продолжение после эскалации, L30)** — одобренная эскалация
  верификации больше не тупик: `verification_node` выдаёт новый раунд
  авто-фикса (задачи-фиксы + возврат незавершённых задач) и уводит поток
  обратно в `execution`; `FACTORY_ESCALATION_AUTO_ROUNDS` (по умолчанию 1)
  ограничивает число таких раундов, `factory resume` обнуляет бюджет.
  Живой прогон `real-11` вставал на `end` с 20 блокирующими находками при
  одобренном гейте
- [x] **Фаза 3 (ретеншен чекпоинтов, L31)** — `factory storage report|backup|vacuum`:
  вес БД и каждого потока (read-only), онлайн-бэкап через sqlite backup API с
  ротацией (`FACTORY_CHECKPOINT_BACKUP_KEEP=5`, `0` — не удалять), `VACUUM` с
  честным отказом на занятой БД; `FACTORY_BACKUP_DIR` следует за тенантом
- [x] **Фаза 3 (бэкенд продукта, L32)** — продукт с FastAPI/Flask больше не
  уезжает на Netlify/Vercel «как статика» (там `/api/...` — 404): `detect_backend()`
  находит точку входа вне тестов, пишутся `render.yaml` + `Procfile`, без
  `FACTORY_RENDER_API_KEY` деплой честно отказывает (`reason: backend_not_hosted`,
  без штрафа «деплой не удался» в оценке качества), с ключом — Render REST:
  поиск/создание free web service, `POST /deploys`, URL `*.onrender.com`
- [x] **Фаза 3 (чистота отчёта верификатора, L33)** — `warnings summary` больше
  не съедает хвост красного CI: `strip_warning_noise()` вырезает секцию
  предупреждений (SQLAlchemy `utcnow` deprecated), оставляя строки `FAILED` и
  текст падений; `test_spec` не запускается для `pending`/`failed` задач (это
  дубль находки «Задача T… не завершена» и лишние прогоны pytest). Живой
  замер на `real-11`: 22 находки → 8, дерево продукта зелёное (42 теста)
- [x] **Фаза 3 (чистота отчёта верификатора, L34)** — живой прогон `real-11`
  показал, что L33 не срабатывал: `_run_tests()` обрезал лог до 4000 символов
  ДО фильтра и срезал заголовок `warnings summary`, поэтому шум `utcnow`
  возвращался в находку; теперь `strip_warning_noise()` применяется до
  обрезки и выбрасывает также строки-продолжения предупреждений (исходник с
  отступом). Вторая правка — контрактные находки: файл, обещанный
  `test_spec`/критерием ещё НЕ сделанной задачи, не дублирует находку
  «Задача T… не завершена» (`checks_run: spec:contracts:<path>:skipped-not-done`),
  сирота без владельца (`tests/test_payments_callback.py`) остаётся находкой.
  Живой замер на `real-11`: 14 находок → 9, в критичной находке CI виден
  настоящий SQL-конфликт (`appointments.start_at`)
- [x] **Фаза 3 (стабильность вердикта CI, L35)** — `salon.db` в рабочем каталоге
  переживал прогоны CI, и один и тот же код получал то «49 passed», то шесть
  падений `tests/test_analytics.py` (`no such table: appointments`): фабрика
  объявляла регрессию задачи и шесть раз создавала задачи-фиксы CI впустую.
  Теперь pytest бежит по закоммиченному дереву (незакоммиченные SQLite-артефакты
  уносятся в сторону на время прогона и возвращаются после), красный результат
  подтверждается одним повтором — «красно → зелёный» это `flaky` и предупреждение
  «CI нестабилен (плавающие тесты)» вместо `critical`, а в промпте исполнителя
  появилось правило изолированных тестов (`with TestClient(app) as client`,
  `tmp_path`, без `drop_all` на общем файле БД). Живой замер на `real-11`: с семью
  таблицами в остаточной БД прямой pytest даёт 49 passed (ложная зелень), а CI
  после правки — те же 6 падений, детерминированно, и артефакт остаётся нетронутым
- [x] **Фаза 3 (обратная связь CI → исполнитель, L36)** — деталь находки
  «CI-тесты падают» собиралась как хвост лога: полный вывод pytest — 96 812
  символов, в последние 1500 попадал обрывок SQL-запроса, а настоящая причина
  (`sqlite3.OperationalError: no such table: appointments`) оставалась за
  границей — модель чинила придуманное и ломала рабочие тесты. Теперь
  `signal_lines()`/`log_detail()`: тип исключения + сообщение + список `FAILED`,
  хвост — только если сигналов нет; в CI проекта, находке верификатора и тексте
  ошибки задачи
- [x] **Фаза 3 (частичный прогресс фикс-задачи, L37)** — задача-фикс
  (`task.fixes`) судилась по «CI полностью зелёный»: частичный прогресс
  (6 → 2 → 1 падений) откатывался как регрессия, а «те же 6 падений»
  принимались как успех (так закрылись шесть задач-фиксов при красном CI).
  Критерий `_ci_gate()`: падений строго меньше — принимаем с пометкой «частичный
  прогресс», столько же или больше — «фикс не сдвинул CI». Живой замер на
  `real-11`: деталь 1057 символов с настоящей ошибкой, одна попытка — CI 6 → 0,
  коммит `c3a1f15`, 62 с. Живой замер самого критерия (`scripts/_l37_partial_progress_probe.py`,
  копия `real-11` + настоящий pytest, без LLM): падений 3 → 1 — принято с заметкой
  «частичный прогресс: падений 3 -> 1», 3 → 3 — «фикс не сдвинул CI: те же 3 падений»,
  обычная задача при тех же падениях — «не регрессия»
- [x] **Фаза 3 (гейт эскалации = поток, `resume` при pending — no-op, L38)** — эскалация
  верификации и QA создавалась на `graph.project_id` (слаг идеи `barberflow-ai`), тогда как
  поток называется `real-11`: в `factory gate list -p real-11` её не было видно, а один гейт
  делили потоки одного продукта. Плюс `factory resume` при нерешённом гейте запускал граф
  впустую: живой замер — 191.9 с, +6 запросов LLM, +$0.0295, те же 8 находок «Задача T…
  не завершена». Теперь гейт создаётся на `pid` потока, а `_pending_escalation()` делает
  `resume` дешёвым no-op (0.3 с, +$0.0000) и печатает, по какому гейту ждут решения владельца
- [x] **Фаза 3 (подсказки в первом промпте исполнителя, L39)** — два раунда авто-фикса на
  `real-11` (415 с, +15 запросов, +$0.0938) дважды упали на одной задаче T8: `test_spec`
  требовал `tests/test_integrations.py`, которого не было, а код импортировал
  `IdempotencyKey` из `app.models`, где такого класса не было — обе причины машина знала
  заранее, но в промпт они не попадали. Теперь `_required_files_block()` называет
  отсутствующие файлы из `test_spec`, а `import_gaps_block()` ([`services/import_audit.py`](src/factory/services/import_audit.py))
  статически сверяет имена импортов с объявлениями локальных модулей
- [x] **Фаза 3 (провал `test_spec` без шума предупреждений, L40)** — текст ошибки задачи собирался как
  хвост вывода `test_spec` (1200 символов), и его целиком занимала секция `warnings summary`
  (`DeprecationWarning: on_event is deprecated`, `datetime.utcnow()`): настоящие `E   assert …`,
  `E   TypeError …` и `FAILED …` до модели не доходили. Теперь `_spec_detail()` чистит вывод
  `strip_warning_noise()` ДО обрезки и отдаёт сигнальные строки (`log_detail`), с откатом на хвост
  очищенного текста, если сигналов нет; фильтры L33/L34 распространены на путь `test_spec` исполнителя
- [x] **Фаза 3 (фабрика делает приложения, а не только лендинги, L48)** — промпт архитектора
  требовал `index.html`/`style.css`/`app.js` и «не более 6 задач», `test_spec` проверял вёрстку
  grep'ом, а проектный CI не смотрел на зависимости: продукт с FastAPI получался только руками
  (`real-11` — 149 тестов и `requirements.txt` писались вручную). Теперь тип продукта
  определяется детерминированно ([`services/product_kind.py`](src/factory/services/product_kind.py):
  признаки приложения против лендинга, порог 2 или 5), и от него зависят план (каркас
  `app/main.py`, слой данных, роут + тест, `requirements.txt` с точными версиями, 6–12 задач),
  `test_spec` (pytest вместо grep по вёрстке), жёсткий гейт структуры `structure_feedback()`,
  проектный CI (шаг `deps` через [`services/deps_manifest.py`](src/factory/services/deps_manifest.py):
  сторонние импорты против `requirements.txt`, авто-фикс только с установленной версией,
  `unresolved` вместо выдуманной) и вердикт верификатора («у приложения нет автотестов» — `error`,
  у лендинга — `info`)
- [x] **Фаза 3 (реальные внешние проверки, L53)** — проектный CI статический: он не
  ставит зависимости, не собирает образ, не перезапускает инициализацию схемы и не
  открывает страницу. Теперь верификатор один раз за раунд гоняет живые проверки
  ([`services/external_checks.py`](src/factory/services/external_checks.py)): `npm ci`
  по lock-файлу, `docker build` (образ потом удаляется), `init_db()` дважды в копии
  проекта и открытие стартовой страницы в chromium через playwright (ошибки консоли,
  `pageerror`, пустой текст). Нет инструмента или сети — «не запускалась»
  (`external:<имя>:skipped`), а не ложный провал; сломанная проверка — находка
  `error`; настройка — `FACTORY_EXTERNAL_CHECKS`
- [x] **Фаза 3 (сложность мерой кода, L54)** — мерой готовности было «сколько
  `test_spec` зелёные», и она врала: лендинг из одного `index.html` с двадцатью
  проверками `test -f` выглядел так же успешно, как продукт из двадцати модулей.
  Теперь [`services/complexity.py`](src/factory/services/complexity.py) считает
  модули продукта, связи между ними (импорты), нарушенные контракты и сквозные
  сценарии; вердикт «сложность подтверждена» требует ≥2 модулей, живых связей и
  хотя бы одного e2e. Замер идёт в отчёт, в `state["complexity"]`, в контекст гейта
  и в ручную команду `factory complexity`
- [x] **Фаза 3 (класс задачи «инфраструктура», L52)** — бюджет попыток был один на
  все задачи: три захода исполнителя и две попытки на файл. Задачам, меняющим
  сквозные контракты (миграции, идемпотентность, доступ и роли, транзакции), этого
  не хватает: первые заходы уходят на выяснение контракта, а не на код. Класс
  определяется детерминированно
  ([`services/task_class.py`](src/factory/services/task_class.py)), инфраструктурная
  задача получает `infra_task_attempts` (6) заходов и 3 попытки на файл, класс
  пишется в `run.notes`, настройка — `FACTORY_INFRA_TASK_ATTEMPTS`
- [x] **Фаза 3 (карта проекта вместо снапшота 40×80, L51)** — контекст исполнителя
  был 3200 строками чужих файлов, обрезанных по 80 строк, и файл самой задачи
  приходил так же обрезанным. Теперь [`services/symbol_index.py`](src/factory/services/symbol_index.py)
  строит карту: модули, объявления верхнего уровня (`ast.unparse` для сигнатур),
  связи по импортам в обе стороны (`imported_by`). `index_block()` печатает
  объявления (файлы задачи — со `★` и первыми, под лимитом сжимаются, но не
  выпадают), `focus_contents_block()` отдаёт полный текст файлов задачи,
  `relevant_paths()` добирает связанные по имени/символам модули. Пофайловые
  правила получают карту на 2500 символов. Живой замер на `real-11`: было 12 719
  символов контекста при 4 868 символах (обрезанных) файлов задачи, стало 22 639
  при 16 773 полных; откат при сбое — старый `snapshot()`
- [x] **Фаза 3 (пофайловая запись задачи, L50)** — потолок объёма задачи был равен
  одному ответу модели (`max_tokens=8192`): все файлы задачи возвращались одним
  JSON, ответ обрезался, JSON рвался. Теперь задача режется на дешёвый план файлов
  ([`services/file_plan.py`](src/factory/services/file_plan.py)) и по одному вызову
  на файл: свой бюджет ответа, свой ретрай (`PER_FILE_ATTEMPTS = 2`), своя проверка
  синтаксиса и точечный `_repair_syntax()` до записи на диск. Гейт задачи
  (`_verify_written()`), откат и коммит не изменились. Включается
  `EXECUTOR_WRITE_MODE=per_file` — по умолчанию остаётся `files` (пофайловый режим
  это N+1 вызов модели, решение о цене за владельцем)
- [x] **Фаза 3 (мобильные приложения: третий тип продукта, L49)** — фабрика знала
  лендинг и Python-приложение, и идея «мобильное приложение» уезжала в FastAPI без
  единого экрана. Теперь есть тип `mobile` (Expo + React Native + TypeScript + jest):
  [`services/product_kind.py`](src/factory/services/product_kind.py) проверяет
  мобильные признаки первыми, план требует Expo-каркас, экран на функцию,
  `AsyncStorage`, `testID` и `__tests__` с `jest-expo` и прямо запрещает задачи про
  APK/IPA и App Store; `test_spec` для мобильного запрещает `npm test`/`npx jest`
  (в рабочей копии нет `node_modules`); [`services/npm_manifest.py`](src/factory/services/npm_manifest.py)
  сверяет импорты JS/TS с `package.json` без выдуманных версий; проектный CI получил
  шаги `js_syntax` (CommonJS сначала, ESM при соответствующей ошибке), `npm_deps` и
  `npm` (отсутствие `node_modules` — `env_issue`); исполнитель получает `product_kind`
  из идеи и правила React Native, верификатор считает мобильное приложение без
  тестов находкой `error`, а деплой честно отказывает
  (`mobile_store_not_configured`) и пишет `MOBILE_RELEASE.md` с командами EAS
- [x] **Фаза 3 (docker-контейнер: Hugging Face Spaces, L45)** — после 402 от Render и
  лимитов serverless (10 с, `SQLite` в `/tmp`) остался третий путь для продукта с
  бэкендом: docker-контейнер в Space. Фабрика пишет `Dockerfile` (порт 7860) и
  `README.md` с фронтматтером `sdk: docker`, создаёт Space по API, пушит ветку продукта
  в `huggingface.co/spaces/<owner>/<name>`, ждёт `runtime.stage == RUNNING` и отдаёт
  `https://<owner>-<name>.hf.space`; отказы названы (`hf_token_rejected`,
  `hf_pro_required`, `hf_space_push_failed`, `hf_space_not_running`), токен не светится
  в логе, а с `FACTORY_VERCEL_TOKEN` отказ HF так же уходит в serverless. Живой замер
  2025-12 через системный прокси (`scripts/_hf_space_live.py`): бесплатный аккаунт HF
  получает `402` на `sdk: docker` — нужна подписка PRO, поэтому бесплатным этот путь не
  является (Static Spaces бесплатны, но бэкенд в них не отдать)
- [x] **Фаза 3 (per-project публичный репозиторий для Render, L44)** — Render REST не
  принимает `gitCredentialId` (`GET /v1/git-credentials` → 404), а GitHub App для
  приватного репозитория подключается только руками в дашборде: приватный
  `ai-factory-projects` Render прочитать не может. Теперь `FACTORY_RENDER_PUBLIC_REPO`
  задаёт шаблон публичного репозитория на проект, ветка продукта пушится туда с токеном,
  а Render получает адрес без кредов; push не прошёл — честный `public_repo_push_failed`
- [x] **Фаза 3 (бэкенд без карты: serverless на Vercel, L43)** — Render не поднимает сервис
  без привязанной карты (402) и не читает приватный репозиторий (400), поэтому продукт с
  FastAPI/Flask оставался без URL. Теперь отказ Render (или отсутствие его ключа) уводит
  бэкенд в serverless-функцию Vercel: `api/index.py` как ASGI-адаптер (`os.chdir("/tmp")`
  для относительного SQLite — иначе 500 на импорте), `vercel.json` с rewrite, `PATCH
  /v9/projects/{name}` снимает авто-пресет `fastapi` и Vercel Authentication, деплой ждёт
  `READY`; живой замер: `ok=True platform=vercel` за 24.7 с, `https://real-11.vercel.app/health`
  → 200; повторный замер 2025-12 (Render 402 → HF `hf_pro_required` → serverless) за 20.4 с:
  продукт живой на `https://real-11.vercel.app` (`/health`, `/api/analytics/summary`,
  `/api/payments/health`, `/docs`, `/static/index.html` → 200)
- [x] **Фаза 3 (отказ Render объяснён словами владельца, L42)** — `_render_find_or_create()`
  возвращал пустой id при любом отказе: `deploy()` печатал generic `service_failed` и
  перебирал три имени даже когда Render отвечал 402 «нет карты» или 400 «репозиторий
  недоступен». Теперь `render_refusal()` даёт машинную причину (`render_billing_required`,
  `repo_unfetchable`), лог несёт подсказку и полный текст (400 символов), перебор
  останавливается на первом таком отказе; живой замер: 3 POST → 1, 3.5 с → 1.9 с
- [x] **Фаза 3 (Render собирает сервис без токена в URL, L41)** — `deploy()` отдавал в
  `POST /v1/services` URL remote как есть, а `FACTORY_GIT_REMOTE_URL` содержит GitHub-токен:
  секрет уходил в Render и в его логи. Теперь `_public_repo_url()` вырезает userinfo из url
  перед запросом, форма адреса (https/ssh) не меняется
- [x] **Фаза 10 (Blue Ocean)** — ERRC-анализ в `MarketAnalysis`:
  Eliminate (от чего отказаться), Reduce (что снизить ниже стандарта),
  Raise (что поднять выше), Create (что создать нового); детерминированная
  оценка и приоритет голубого океана в шорт-листе и гейте идеи
- [x] **Фаза 11 (DCE)** — приёмка макета внешним детерминированным судьёй
  (`aidesign`): контракт и спека собираются из `DesignSpec` без LLM, включая
  авторские состояния `loading`/`error`; `dce baseline` (эталон visual-diff
  заморожен, переснять — `--rebaseline` / `FACTORY_DCE_REBASELINE=true`) +
  `dce screens` гоняют десять гейтов и шесть состояний, вердикт идёт в
  `state.design_contract`, гейт `DESIGN_APPROVAL` и отчёт верификатора; ручная
  приёмка — `factory dce-check PROJECT [--rebaseline] [--json]`; `dce run`/`dce
  eval` не вызываются. Живой прогон: 10/10 гейтов и 6/6 состояний, повторный
  прогон переиспользует эталон, правка макета краснит `visual-diff` (6.55%
  пикселей на 320px), заглушка `TODO` — 80% и `fail`
- [x] **Фаза 9 (качество кода)** — исполнитель **и QA** работают в files-режиме
  (полное содержимое файлов вместо unified-diff); валидация HTML/JSON/Python/JS/CSS
  до записи; `test_spec` как объективная приёмка каждой задачи; каскад патчей
  (`--3way`, `fuzz`); fallback-модель для кодинга; верификатор сам валидирует
  артефакты; планировщик генерирует продуктовые задачи и shell-only `test_spec`
- [x] **Фаза 7 (swarm-lite)** — рой там, где арбитр объективен:
  ансамбль анализа рынка (`services/swarm.py`: медиана чисел, объединение
  рвов/гипотез, ничья → watch), **турнир QA-патчей** (победитель — зелёные
  тесты, неудачные откатываются), **кворум верификаторов** (finding только
  большинством, вердикт детерминирован), деградация до 1 агента, отдельная
  квота `FACTORY_SWARM_BUDGET_CALLS`, метаданные в `state.swarm`
- [x] **Фаза 6C (стратегия и аналитика)** — `StrategyReport` (KPI, A/B-эксперименты,
  решения), детерминированный `next_action` (scale/iterate/pivot/stop),
  `strategy.json` + история периодов, `GET /api/strategy/{project}`,
  флаг `FACTORY_STRATEGY_ENABLED`
- [x] **Фаза 6B (петля обратной связи)** — `feedback.jsonl` + `POST /api/feedback`,
  `FeedbackAnalyst` (боли, запросы, вердикты гипотез, изменения продукта),
  гейт `product_change` (human-only), изменения добавляются задачами и поток
  возвращается в `execution`; лимит `FACTORY_FEEDBACK_MAX_CYCLES`
- [x] **Фаза 6A (анализ рынка)** — `MarketAnalysis` + `MarketAnalyst`:
  персона, ширина/глубина рынка, TAM/SAM/SOM, конкуренты и рвы, спрос,
  инвестиционный потенциал, гипотезы; детерминированный market score;
  market-контекст в гейте `idea_approval` (`FACTORY_MARKET_ANALYSIS_*`)
- [x] **Фаза 5 (ротация ключей)** — `POST /api/admin/reload-settings` +
  `X-Admin-Token` (`FACTORY_ADMIN_TOKEN`): сброс кэша настроек тенантов
  без рестарта; пустой токен -> 403, неверный -> 401 (`hmac.compare_digest`)
- [x] **Фаза 4+ (Product Hunt)** — токен берётся на
  [producthunt.com/v2/oauth/applications](https://www.producthunt.com/v2/oauth/applications)
  (создать приложение → API Key) или через `client_credentials`
  (`POST https://api.producthunt.com/v2/oauth/token`); кладётся в
  `FACTORY_PRODUCTHUNT_TOKEN`. Токен нужен только для проверки `viewer`
  и чтения трендов — создать пост он всё равно не может.
  `FACTORY_PRODUCTHUNT_PUBLISH_ENABLED=true`
  добавляет гейту `public_comm` unlock `publish:producthunt`;
  [`services/producthunt.py`](src/factory/services/producthunt.py:1) собирает
  launch-пакет с лимитами PH (name ≤40 / tagline ≤60 / description ≤260),
  пишет `producthunt.json` + `producthunt.md`, проверяет токен GraphQL-запросом
  `viewer` и отдаёт ссылку на форму `posts/new`. У API v2 **нет** mutation
  создания поста, поэтому Submit — единственный ручной шаг владельца
  (статусы `manual_required` / `token_verified` / `token_invalid`)
- [x] **Фаза 12 (проспектинг)** — «ИИ пишет сам, но только с разрешения владельца»:
  [`PlacesSource`](src/factory/services/places.py) (OSM Overpass + Nominatim, без
  ключа и без `SPEND_APPROVAL`, строгий `TAG_RE`, кэш по QL, изоляция сети) →
  [`Lead`](src/factory/domain/lead.py) (стабильный `lead-<sha1>`, канал связи,
  атрибуция ODbL) → [`Prospector`](src/factory/agents/prospector.py) (персональное
  письмо, обязательные opt-out + `List-Unsubscribe` + раскрытие ИИ) → гейт
  `PUBLIC_COMMUNICATION` с `unlocks=[send_to_customer:<lead_id>]` на адресата →
  `_publish_outreach` в `publish_node` (по каждому лиду `GateRegistry.require`,
  отказ — записью `denied` в `outreach_log`, resume письма не дублирует). Плюс
  [`OptOutStore`](src/factory/services/optout.py) (отказ по адресу и домену,
  fail-closed на битом файле), честные статусы журнала `suppressed` /
  `channel_unsupported`, видимость — `factory leads`, `GET /api/outreach/{project}`,
  перебор зеркал Overpass (официальный API отвечает 502 «at capacity»), дедуп по
  e-mail и живой пробник [`scripts/_outreach_live_probe.py`](scripts/_outreach_live_probe.py)
  (прогон в Казани: 6 реальных лидов через зеркало `maps.mail.ru`)
- [x] **Фаза 12+ (проспектинг до продакшена)** — [`services/mail.py`](src/factory/services/mail.py)
  (один SMTP-путь: TLS по порту, фолбэк 465↔587, флаг `delivered`, `Message-ID`,
  `probe_smtp`), [`services/sentlog.py`](src/factory/services/sentlog.py) (сквозной
  журнал отправок `data/outreach_sent.json` между проектами, fail-closed),
  троттлинг (пауза между письмами, кулдаун адресата, лимиты в сутки и на домен,
  статусы `duplicate`/`throttled`), [`services/enrichment.py`](src/factory/services/enrichment.py)
  (e-mail с сайта: `mailto` + страницы контактов, `email_source`), общий бюджет
  времени на зеркала Overpass, раздел «Проспектинг» в SPA и живая проверка ящика
  `factory mail-test`
- [x] **Фаза 12++ (справочники, шаблоны, ротация ящиков, отписка в один клик)** —
  второй источник лидов [`services/directories.py`](src/factory/services/directories.py)
  (2GIS Catalog API + Yelp Fusion, обогащение только пустых полей, совпадение по
  названию, без ключей источник выключен, ошибки изолированы),
  [`services/templates.py`](src/factory/services/templates.py) (13 категорийных
  шаблонов письма: рамка промпта для LLM и детерминированный фолбэк),
  `MailPool` в [`services/mail.py`](src/factory/services/mail.py) (ротация ящиков из
  `data/mail_accounts.json` по фактической нагрузке за сутки, `sender` в каждой
  записи общего журнала), [`services/unsubscribe.py`](src/factory/services/unsubscribe.py)
  + `GET/POST /api/unsubscribe` (подписанный токен в `List-Unsubscribe`,
  `List-Unsubscribe-Post: List-Unsubscribe=One-Click`, эндпоинт вне API-ключа,
  `OptOutStore.suppress()` по токену), `factory mail-test --all`

## API для разработчиков

Запуск:

```bash
export FACTORY_TENANT_API_KEYS="acme:$(openssl rand -hex 16)"
export FACTORY_REQUIRE_API_KEY=true
export FACTORY_CORS_ORIGINS="https://your-app.example"
factory web --host 0.0.0.0 --port 8000
```

Для реальных провайдеров держите секреты в `.env.real` (он в `.gitignore`),
а не в `.env`: `.env` автоподхватывается тестами и ломает изоляцию.
Запуск: `set -a; . ./.env.real; set +a; factory web`.

Каждый вызов (кроме `GET /api/health`):

```bash
curl -s http://localhost:8000/api/threads \
  -H "X-Tenant-Id: acme" \
  -H "Authorization: Bearer $KEY"

curl -s -X POST http://localhost:8000/api/threads/run \
  -H "X-Tenant-Id: acme" -H "Authorization: Bearer $KEY" \
  -H "Content-Type: application/json" \
  -d '{"thread_id": "demo", "brief": "нишевый SaaS для логистики"}'

curl -s http://localhost:8000/api/gates?status=pending \
  -H "X-Tenant-Id: acme" -H "Authorization: Bearer $KEY"
```

- `GET /openapi.json` / `GET /docs` — OpenAPI 1.0.0 со схемой `BearerAuth`;
  клиенты можно генерировать через `openapi-generator`.
- Без `FACTORY_REQUIRE_API_KEY` сервер остаётся открытым для локальной
  разработки; при `true` любой `/api/*` без пары `X-Tenant-Id` + ключ получает
  401, а без настроенных ключей — 503 (fail-closed).
- CORS отвечает только на перечисленные Origin; preflight `OPTIONS` поддержан.
- Решения по гейтам принимаются только через `POST /api/gates/{id}/decide` —
  внешний клиент не может обойти human-in-the-loop.

### Ключи, лимиты и версии

```bash
# slug:key:scopes — read, write, gates:decide
export FACTORY_TENANT_API_KEYS="ro:$(openssl rand -hex 12):read,ci:$(openssl rand -hex 12):read|write,owner:$(openssl rand -hex 12):read|write|gates:decide"
export FACTORY_API_RATE_LIMIT_RPS=5
export FACTORY_API_DAILY_QUOTA=1000
```

- `/api/v1/...` — алиас на `/api/...`; контракт: `/api/v1/openapi.json`.
- 429 при превышении лимита, заголовки `X-RateLimit-*` и `Retry-After`.
- `read`-ключ не может запускать потоки и решать гейты; `gates:decide` — только
  решение гейтов, а не запуск.

### Асинхронные задания

```bash
curl -s -X POST http://localhost:8000/api/threads/run-async \
  -H "X-Tenant-Id: ci" -H "Authorization: Bearer $KEY" \
  -H "Content-Type: application/json" \
  -d '{"thread_id": "batch-1", "brief": "SaaS для логистики",
       "webhook_url": "https://hooks.example.com/factory"}'
# -> 202 {"job_id": "...", "status_url": "/api/jobs/...", "events_url": ".../events"}

curl -s http://localhost:8000/api/jobs/<job_id> \
  -H "X-Tenant-Id: ci" -H "Authorization: Bearer $KEY"

curl -N http://localhost:8000/api/jobs/<job_id>/events \
  -H "X-Tenant-Id: ci" -H "Authorization: Bearer $KEY"   # SSE
```

Webhook получает `{job_id, thread_id, status, error, finished_at}`; приватные
и локальные адреса отклоняются (базовая SSRF-защита).

### Метрики и логи

- `GET /api/metrics` — `total_requests`, коды ответов, count/avg/p95/max по
  `METHOD path` (in-memory, окно 500).
- Каждый ответ содержит `X-Request-Id`; в лог пишется JSON `api_request`
  с method/path/status/duration_ms.

### Прод-обвязка (TLS, reverse proxy)

```nginx
server {
  listen 443 ssl http2;
  server_name factory.example.com;
  ssl_certificate     /etc/letsencrypt/live/factory.example.com/fullchain.pem;
  ssl_certificate_key /etc/letsencrypt/live/factory.example.com/privkey.pem;

  location / {
    proxy_pass http://127.0.0.1:8000;
    proxy_set_header Host $host;
    proxy_set_header X-Forwarded-For $proxy_add_x_forwarded_for;
    proxy_set_header X-Forwarded-Proto $scheme;
    proxy_read_timeout 3600s;   # длинные run/resume
  }
}
```

Запуск: `uvicorn factory.web.app:app --host 127.0.0.1 --port 8000 --proxy-headers`.
Rate limit in-memory считается на процесс — при нескольких воркерах нужен
Redis или sticky-routing на ingress.

## Безопасность

- Секреты — только в environment/secrets manager; LLM-агенты не имеют к ним доступа (спецификация 6.3).
- Аудит-трейл: каждое protected-действие пишет `AUDIT`-запись (для multi-tenant раздела 10.2).
- Автономная система никогда сама не вводит платёжные данные (раздел 6.1).
