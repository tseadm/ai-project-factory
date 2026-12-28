# Деплой и живой стенд (L102)

Три способа показать фабрику людям — от самого дешёвого к самому «взрослому».
Первый работает всегда (и сейчас), второй и третий зависят от сети и аккаунтов.

## 0. Что где лежит

| Что | Файл | Куда едет |
|---|---|---|
| Витрина (лендинг + демо-макет) | [`landing/index.html`](../landing/index.html), [`landing/demo/design-preview.html`](../landing/demo/design-preview.html) | Netlify (статика) |
| Демо-стенд для serverless | [`api/index.py`](../api/index.py), [`vercel.json`](../vercel.json), [`requirements.txt`](../requirements.txt) | Vercel |
| Демо-стенд на этой машине | [`scripts/demo_stand.py`](../scripts/demo_stand.py) | loopback + туннель |
| Launch-кит (тексты, каналы) | [`docs/LAUNCH.md`](LAUNCH.md) | — |

## 1. Витрина: Netlify (работает)

<https://ai-project-factory.netlify.app> — статика, ничего не считает и не хранит.

```bash
set -a; . ./.env.real; set +a
netlify deploy --prod --dir=landing \
  --site=bc59c29a-560a-4d6c-b596-17d08b4a937f --auth "$FACTORY_NETLIFY_TOKEN"
```

Проверка: `curl -sI https://ai-project-factory.netlify.app/ | head -1` → `200`.

## 2. Стенд на этой машине + туннель (работает всегда, VPN не нужен)

```bash
python3 scripts/demo_stand.py --check      # профиль: env=dev backend=mock, /tmp/factory-demo
python3 scripts/demo_stand.py --port 8000  # сам стенд, loopback
ngrok http 8000                            # публичный HTTPS-адрес
curl -s https://<выданный-адрес>/api/health
```

Что делает стенд:

- **выбрасывает из окружения все `FACTORY_*`** — ключи владельца (LLM, Stripe, Telegram,
  хостинги) на стенд не попадают, даже если вы их экспортировали в шелл;
- уводит рабочий каталог в `/tmp/factory-demo`, иначе `Settings` прочитал бы `.env` из
  репозитория;
- включает демо-профиль: `FACTORY_ENV=dev`, `FACTORY_LLM_BACKEND=mock`,
  `FACTORY_AUTO_APPROVE_GATES=true`, `FACTORY_MAX_PARALLEL_PROJECTS=16`
  (потолок 1/1 делал стенд одноразовым: демо-поток встаёт на `awaiting_release`
  и слот не отдаёт, второй запуск получал 429).

Ожидаемый ответ `/api/health`:

```json
{"status":"ok","env":"dev","llm_backend":"mock","auto_approve_gates":true,"providers_enabled":[]}
```

Границы стенда: он **показывает** интерфейс, маршруты и «театр шагов», но продукт не
строит (mock-LLM), данных владельца не видит и живёт, пока запущен процесс и туннель.
Бесплатный ngrok для браузера показывает заглушку «Visit Site» — это его норма, не ошибка.

## 3. Vercel: живой демо-стенд (работает)

**<https://ai-project-factory-zeta.vercel.app>** — проект `gafuradms-projects/ai-project-factory`,
привязан к репозиторию, деплой продакшена на каждый `vercel --prod`.

```bash
sh scripts/deploy_vercel.sh            # берёт FACTORY_VERCEL_TOKEN из .env.real
vercel ls --token "$FACTORY_VERCEL_TOKEN"   # что уже задеплоено
```

### Сеть: сама машина наружу не ходит

Прямой `curl` к `api.vercel.com`, `api.render.com`, `huggingface.co` отдаёт `000` даже при
поднятом VPN: трафик идёт только через локальный прокси Sakura VPN (`scutil --proxy` →
`HTTPProxy/HTTPSProxy 127.0.0.1:12450`). Поэтому деплой — через него:

```bash
HTTPS_PROXY=http://127.0.0.1:12450 HTTP_PROXY=http://127.0.0.1:12450 \
  sh scripts/deploy_vercel.sh
```

`curl -x http://127.0.0.1:12450 …` — то же для проверок. `000` без `-x` — не поломка стенда,
а отсутствие прокси в конкретной команде.

### Что пришлось починить в сборке (каждая правка — из живого лога)

| Симптом в логе Vercel | Причина | Правка |
|---|---|---|
| `Error: Function Runtimes must have a valid version, for example now-php@1.0.0` | `"runtime": "python3.12"` в `vercel.json` — платформа ждёт `name@version` | поле `runtime` убрано; версию Python задаёт `.python-version` |
| `uv sync` → `hatchling.build.build_wheel` → `OSError: Readme file does not exist: README.md` | `README.md` и `.python-version` были в `.vercelignore`, а `pyproject.toml → readme` и сборке они нужны | оба файла из `.vercelignore` убраны (с комментарием, чтобы не вернули) |
| `POST /api/threads/run` → **500**, в логах функции `FileNotFoundError: 'git'` в `git_service.py` | в serverless-рантайме нет бинарника `git`, а узел execution делает `git init` | [`GitService`](../src/factory/services/git_service.py) проверяет `git_available()`: без git `init/commit/rollback` — тихие no-op, `apply_patch` → `GitError`, исполнитель просит полные файлы вместо диффа |
| второй запуск → **429** «потолок параллельных проектов процесса: 1/1» | демо-поток встаёт на `awaiting_release` (гейт `public_comm` — только человеку) и слот не отдаёт | `FACTORY_MAX_PARALLEL_PROJECTS=16` в [`api/index.py`](../api/index.py) (обнулить нельзя: `ge=1`) |

Проверено живьём после этих правок:

```bash
curl -x http://127.0.0.1:12450 -s https://ai-project-factory-zeta.vercel.app/api/health
# {"status":"ok","env":"dev","llm_backend":"mock","auto_approve_gates":true,"providers_enabled":[]}
curl -x http://127.0.0.1:12450 -s -o /dev/null -w '%{http_code}\n' \
  https://ai-project-factory-zeta.vercel.app/            # 200 (SPA дашборда)
# /gallery → 200, /api/config → 200, /api/threads → 200
curl -x http://127.0.0.1:12450 -s -X POST https://ai-project-factory-zeta.vercel.app/api/threads/run \
  -H 'Content-Type: application/json' \
  -d '{"thread_id":"smoke-1","idea":"Сервис бронирования переговорок для коворкингов"}'
# 200, {"phase":"awaiting_release", …} за ~2 с — и так три раза подряд
```

### Честные границы живого стенда

- **git в рантайме нет** — истории коммитов, `git apply` и git-панели на стенде не будет;
  файлы продукта пишутся целиком, забег от этого не падает;
- **поток встаёт на `awaiting_release`** — публикацию в свет подтверждает человек, поэтому
  `/api/showcase/<id>` (витрина релиза) отдаёт `404`, и это правильное поведение, а не баг;
- **диск эфемерный**: `/tmp/factory-demo` живёт, пока жив контейнер; данные прогонов
  исчезают вместе с ним, между инстансами ничего не переносится;
- `memory` в `vercel.json` игнорируется на Active CPU billing (предупреждение сборки);
- на стенде нет ни одного ключа владельца: `mock`-LLM, деплой в dry-run, почта/публикации
  выключены (гейты `spend_approval`/`public_comm`/`hosting_upgrade` авто-одобрение не пробивает).

Если стенд не нужен публично — удалить: `vercel rm ai-project-factory`.

## 4. Render / Hugging Face

Токены уже в `.env.real` (`FACTORY_RENDER_API_KEY`, `FACTORY_HF_TOKEN`), код фабрики умеет
и то и другое (`factory deploy`, [`src/factory/services/backend_hosting.py`](../src/factory/services/backend_hosting.py)).
Через прокси `api.render.com` и `huggingface.co` теперь отвечают (`200`), но **деплой туда
не выполнялся**: это площадки под продукты фабрики, а публичный демо-стенд (раздел 3) живёт
на Vercel. Чтобы поднять продукт: `factory deploy <project_id>` с `HTTPS_PROXY` из окружения.

## 5. CI: почему в приватном репозитории джобы не стартуют

GitHub пишет в аннотации: `The job was not started because recent account payments have
failed or your spending limit needs to be increased`. Это **не про код**: минуты
GitHub-hosted раннеров в приватном репозитории платные, а на бесплатном тарифе они
кончились/заблокированы. На публичном репозитории тот же CI прошёл зелёным
(run `52077600025`, 4m43s).

Варианты, все требуют решения владельца:

1. **Вернуть публичность** репозитория — минуты Actions бесплатны и бесконечны для
   публичных репо; секретов в истории нет (проверено: `.env`/`.env.real` не закоммичены,
   в коде только тестовые заглушки).
2. **Публичное зеркало под своим аккаунтом** — приватный репозиторий остаётся как есть,
   а фабрика выкладывается в новый публичный (`.github/workflows/ci.yml` секретов не
   требует, поэтому CI там стартует сам и бесплатно). Скрипт уже в репозитории:

   ```bash
   # токен владельца: classic — repo + workflow (или fine-grained: Administration + Contents)
   printf '%s' 'ghp_…' > ~/.config/gh/<логин>.token && chmod 600 ~/.config/gh/<логин>.token
   HTTPS_PROXY=http://127.0.0.1:12450 sh scripts/publish_public_repo.sh <логин>
   # → создаёт <логин>/ai-project-factory (public), заводит remote `public`, пушит master,
   #   печатает ссылку на репозиторий и на /actions
   ```

   Скрипт [`scripts/publish_public_repo.sh`](../scripts/publish_public_repo.sh) проверяет,
   что токен принадлежит именно этому аккаунту (чужой токен — ошибка до создания
   репозитория), и не пишет токен ни в `.git/config`, ни в аргументы процессов: пароль
   отдаёт временный `GIT_ASKPASS`-хелпер, который удаляется на выходе. Системный
   credential helper (`osxkeychain`, `gh`) скрипт гасит `-c credential.helper=` — иначе
   git подставит сохранённый логин другого аккаунта и получит `403`.

   Вариант проверен на живом зеркале: [tseadm/ai-project-factory](https://github.com/tseadm/ai-project-factory)
   (public), CI зелёный на коммите `a66d1e9` — run `52194934553`, джобы `python 3.11`,
   `python 3.12` и `docker build`. Дешёвый способ проверить, что push действительно
   прошёл: `git ls-remote public master` — там должен быть тот же SHA, что и в `master`.
3. **Оплатить/поднять spending limit** в GitHub Billing — приватность сохранится,
   Actions вернётся.
4. **Локальный CI** — прогнать то же самое до пуша. Хук уже в репозитории:

   ```bash
   git config core.hooksPath .githooks   # включить один раз
   # дальше любой git push сам делает: ruff check + pytest; зелено — пускает
   git config --unset core.hooksPath     # выключить
   ```

   Руками то же самое (набор линта ровно как в CI — `src tests`, плюс новые чистые
   файлы витрины; старые пробники `scripts/_*.py` в CI не проверяются):

   ```bash
   python3 -m ruff check src tests api scripts/demo_stand.py
   python3 -m pytest -q
   ```

Локально набор зелёный всегда: `3710 passed`, `ruff` чистый.
