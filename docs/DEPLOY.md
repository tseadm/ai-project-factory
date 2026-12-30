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

### Публичный демо-режим и ключ владельца (L103)

Раньше стенд был один на всех и без ключей: любой прохожий либо получал `mock`, либо — как
только в секретах Vercel появились бы настоящие ключи — жёг бы деньги владельца. Теперь
стенд поделён по ключу (`FACTORY_PUBLIC_DEMO=true` + `FACTORY_REQUIRE_API_KEY=true`):

| кто | что получает | чем ограничен |
|---|---|---|
| **прохожий** (без ключа) | `POST /api/threads/run`, `/api/sketch`, `/api/deploy` отвечают `200` | `llm_backend=mock`, все секреты владельца вычищены (`vercel_token`, `netlify_token`, почта, Stripe, Telegram, ключи провайдеров), переключатели публикаций выключены, своё ведро лимита `public-demo` (`FACTORY_API_RATE_LIMIT_RPS`/`FACTORY_API_DAILY_QUOTA`) |
| **владелец** (`X-Tenant-Id: owner` + `Authorization: Bearer …`) | настоящий `deepseek`, настоящий `FACTORY_VERCEL_TOKEN`, свои каталоги в `/tmp/factory-demo/tenants/owner/` | ключ проверяется (`FACTORY_TENANT_API_KEYS`), чужой/неверный ключ — `401`, незарегистрированный тенант — `403` |

Демо-профиль — это **копия** настроек (`public_demo_settings` в
[`src/factory/web/app.py`](../src/factory/web/app.py)): владелец с ключом в том же процессе
получает настоящую модель и свои токены, поэтому один тёплый инстанс обслуживает и демо,
и владельца.

Переменные, положенные в секреты проекта Vercel (значения — только в панели Vercel,
в репозитории их нет):

| переменная | зачем |
|---|---|
| `FACTORY_PUBLIC_DEMO`, `FACTORY_REQUIRE_API_KEY` | включить деление «прохожий / владелец» |
| `FACTORY_TENANT_API_KEYS` | `owner:<ключ>` — ключ владельца |
| `FACTORY_LLM_BACKEND=real`, `FACTORY_DEFAULT_PROVIDER=deepseek`, `FACTORY_EXECUTOR_PROVIDER`, `FACTORY_EXECUTOR_FALLBACK_PROVIDER`, `FACTORY_VERIFIER_PROVIDER` | настоящая модель вместо заглушки |
| `FACTORY_DEEPSEEK__ENABLED/API_KEY/BASE_URL/MODEL/TIER` | доступ к провайдеру |
| `FACTORY_VERCEL_TOKEN` | реальный `factory deploy` (`Deployer → REST`, без CLI) |
| `FACTORY_DEPLOY_PLATFORM=vercel` | статический продукт уезжает в Vercel, а не в Netlify (CLI на стенде нет) |
| `FACTORY_DAILY_LLM_SPEND_LIMIT_USD=3`, `FACTORY_MAX_PARALLEL_PROJECTS=4`, `FACTORY_API_DAILY_QUOTA=300`, `FACTORY_API_RATE_LIMIT_RPS=5` | потолки: дневной бюджет модели, параллельные проекты, лимиты API |

Добавить или поправить переменную без панели — [`scripts/set_vercel_env.sh`](../scripts/set_vercel_env.sh):
значение читается со stdin (в терминале без эха), токен берётся из `.env.real`, в аргументы
процессов ничего не попадает.

```bash
HTTPS_PROXY=http://127.0.0.1:12450 sh scripts/set_vercel_env.sh FACTORY_DATABASE_URL
# вставить DSN → Enter; затем перевыложить: sh scripts/deploy_vercel.sh
```

Проверено живьём (28.12):

```bash
# прохожий: разрешено, но только mock, и без секретов владельца
curl -x http://127.0.0.1:12450 -s $B/api/health    # llm_backend=mock, providers_enabled []
curl -x http://127.0.0.1:12450 -s $B/api/config    # has_vercel_token false, has_netlify_token false
curl -x http://127.0.0.1:12450 -s -X POST $B/api/deploy -d '{"project_id":"pub-proof-9"}'
# {"ok":true,"dry_run":true,"url":"", "log":"dry-run: манифест деплоя записан (нет токена хостинга)"}
curl -x http://127.0.0.1:12450 -s -X POST $B/api/gates/<gate>/decide -d '{"approved":true}'
# publication[0].dry_run == true, external_id "" — ни одного внешнего вызова

# владелец: настоящая модель и настоящие токены, свои каталоги
curl -x http://127.0.0.1:12450 -s $B/api/health -H 'X-Tenant-Id: owner' -H "Authorization: Bearer $K"
# llm_backend=real, providers_enabled ["deepseek"]
curl -x http://127.0.0.1:12450 -s -X POST $B/api/sketch -d '{"idea":"…","enrich":true}' \
  -H 'X-Tenant-Id: owner' -H "Authorization: Bearer $K"    # source=llm, ~1.5 с
curl -x http://127.0.0.1:12450 -s -X POST $B/api/deploy -d '{"project_id":"x"}' \
  -H 'X-Tenant-Id: owner' -H "Authorization: Bearer $K"
# "папка проекта не найдена: /tmp/factory-demo/tenants/owner/projects/x" — тенант изолирован
# (у прохожего тот же id лежит в /tmp/factory-demo/projects/x и он видит только свой)
```

`factory deploy` с настоящим токеном проверен отдельно, на этой машине: `Deployer.deploy`
(тот же класс, что у стенда и у CLI) опубликовал статический продукт через Vercel REST и
получил **живой адрес** <https://deploy-proof-2-gafuradms-projects.vercel.app> (`200`,
страница продукта + бейдж). Первый прогон (`deploy-proof-1`) вскрыл разрыв: свежий проект
Vercel закрыт «Vercel Authentication» и отвечал `302` на страницу входа — `live_url` был,
а продукта по нему не было. Поэтому статическая ветка теперь снимает защиту тем же PATCH'ем,
что и serverless (`framework=None`, `ssoProtection=None`), и **честно смотрит код ответа**:
`200` → «прод-адрес открыт», `302/401/403` → в логе деплоя написано, что адрес закрыт
защитой (тесты — `TestDeployerFileCollection.test_vercel_deploy_takes_off_the_login_wall`).

Гейт `public_comm` по-прежнему человеку: авто-одобрение его не пробивает, решение кладёт
`POST /api/gates/<id>/decide`. На публичном стенде это делает либо владелец своим ключом
(свой тенант), либо сам посетитель для **своего** демо-забега — внешних вызовов за этим
не следует: токенов у анонимного тенанта нет, публикация и деплой идут `dry_run`.

### Честные границы живого стенда

- **git в рантайме нет** — истории коммитов, `git apply` и git-панели на стенде не будет;
  файлы продукта пишутся целиком, забег от этого не падает;
- **поток встаёт на `awaiting_release`** — публикацию в свет подтверждает человек, поэтому
  `/api/showcase/<id>` (витрина релиза) отдаёт `404`, и это правильное поведение, а не баг;
- **60 секунд на функцию** (тариф Hobby, `maxDuration: 60`): демо-забег на `mock` укладывается
  в ~2 с, а полный забег владельца с настоящей моделью в это окно **не уложится** — длинные
  прогоны идут с машины (`factory run` / `factory web`), стенд для демо и для API;
- **диск эфемерный**: `/tmp/factory-demo` живёт, пока жив контейнер; данные прогонов
  исчезают вместе с ним, между инстансами ничего не переносится. Поэтому «сделать → гейт →
  деплой» на стенде надёжно проходит в пределах одного инстанса; для постоянного хранилища
  нужен Postgres (`FACTORY_DATABASE_URL`, L74) — но **не обязательно платный**, см.
  следующий раздел;
- `memory` в `vercel.json` игнорируется на Active CPU billing (предупреждение сборки);
- анонимный тенант общий на всех прохожих: чужой демо-забег виден в `/api/threads` и
  `/api/gates` (там только `mock`-тексты, ключей и переписки владельца нет);
- **исходящий SMTP на Vercel открыт** — проверено живьём 29.12.2026: `smtp.gmail.com:587`
  с паролем приложения отвечает, письмо со ссылкой входа доезжает, ссылка открывается
  (`POST /api/auth/login` → `emailed: true`). Раньше этот раздел утверждал обратное —
  отсюда и `403` в тексте старых отчётов. Путь через почтовый API (следующий раздел) всё
  равно нужен: он не зависит от личного ящика и работает там, где SMTP закрыт.

### Почта по HTTPS на стенде: Resend, Brevo, Mailjet (L104)

Один и тот же `send_message()` в [`services/mail.py`](../src/factory/services/mail.py) теперь
умеет два транспорта: **почтовый API по 443** (главнее) и SMTP (как было). Провайдер
выбирается по префиксу ключа — `re_` → Resend, `xkeysib-` → Brevo, ключ вместе с секретом →
Mailjet; явное `FACTORY_MAIL_API_PROVIDER` сильнее префикса.

```bash
# ключ на стенд: значение читается со stdin, в аргументы и логи не попадает
HTTPS_PROXY=http://127.0.0.1:12450 sh scripts/set_vercel_env.sh FACTORY_MAIL_API_KEY
HTTPS_PROXY=http://127.0.0.1:12450 sh scripts/set_vercel_env.sh FACTORY_MAIL_API_SECRET  # Mailjet
sh scripts/deploy_vercel.sh
```

Что видно снаружи и что проверить:

```bash
factory mail-test --to owner@shop.ru             # проба + вход + письмо, по-человечески
factory mail-test --to owner@shop.ru --json       # то же машинно
curl -s https://<стенд>/api/outreach/<проект> | jq .sent_log.limits.mail_transport
# → "resend" | "brevo" | "mailjet" | "smtp" | "none"
```

- `smtp_configured` в `/api/outreach` стал правдой и без SMTP-хоста, если задан ключ API —
  раньше такой ящик выглядел ненастроенным;
- виды отказов те же, что у SMTP: `auth` (401/403), `config` (прочий 4xx и отказы нашей
  конфигурации), `network` (нет ответа, в подсказке — `HTTPS_PROXY`);
- ключ и секрет вырезаются из текста ошибки (`_scrub`), в демо-режиме наружу не отдаются;
- без ключа письмо, как и раньше, только пишется в журнал — стенд остаётся в dry-run.

Честные границы: путь проверен на двойниках HTTP в
[`tests/test_mail_api.py`](../tests/test_mail_api.py), а 28.12.2026 — и живьём на стенде:
ключ Resend с правом «Sending access» (`ai-project-factory-stand`), отправитель
`onboarding@resend.dev`, `FACTORY_AUTH_EMAIL_LINK=true`; `/login` перестал отвечать `403`
и стал `200`, `POST /api/auth/login` вернул `emailed: true`. Домен отправителя у Resend **не
подтверждён**, поэтому письма уходят только на адрес владельца аккаунта — для чужих
получателей нужен свой домен с DNS-записями SPF/DKIM либо провайдер, разрешающий отправку
с чужого домена. Ключ только на отправку: чтение журнала писем (`GET /emails`) отдаёт `403`
— это его право, а не поломка. И ещё: `set_vercel_env.sh` читает значение через `read`,
поэтому файл без завершающего перевода строки (`pbpaste > file`) раньше валил установку
молча с `rc=1` — теперь `read ... || true`.

### Вход письмом на стенде без своего домена: Gmail по SMTP (L107)

Домена и DKIM ещё нет, а вход письмом нужен уже сейчас — годится обычный ящик с паролем
приложения. Рецепт, проверенный на стенде 29.12.2026:

```bash
# 1. шесть переменных из data/mail_accounts.json (пароль приложения, не обычный пароль)
HTTPS_PROXY=http://127.0.0.1:12450 sh scripts/set_vercel_env.sh FACTORY_PUBLISH_EMAIL_SMTP_HOST  # smtp.gmail.com
HTTPS_PROXY=http://127.0.0.1:12450 sh scripts/set_vercel_env.sh FACTORY_PUBLISH_EMAIL_SMTP_PORT  # 587
HTTPS_PROXY=http://127.0.0.1:12450 sh scripts/set_vercel_env.sh FACTORY_PUBLISH_EMAIL_USER
HTTPS_PROXY=http://127.0.0.1:12450 sh scripts/set_vercel_env.sh FACTORY_PUBLISH_EMAIL_PASSWORD
HTTPS_PROXY=http://127.0.0.1:12450 sh scripts/set_vercel_env.sh FACTORY_PUBLISH_EMAIL_FROM
HTTPS_PROXY=http://127.0.0.1:12450 sh scripts/set_vercel_env.sh FACTORY_AUTH_EMAIL_LINK  # true
HTTPS_PROXY=http://127.0.0.1:12450 sh scripts/set_vercel_env.sh FACTORY_AUTH_SHOW_LINK  # false
sh scripts/deploy_vercel.sh
```

- **ключ почтового API главнее SMTP**: `send_message()` уходит в HTTPS-API, если он вообще
  задан (`cfg.api`), — поэтому старый `FACTORY_MAIL_API_KEY` в проекте Vercel **надо убрать**,
  иначе SMTP не тронется и стенд отвечает `emailed: false` при внешне здоровых настройках;
- после правки переменных нужен **новый деплой**: окружение фиксируется на деплое;
- ручка входа открыта людям и пишет с личного ящика владельца, поэтому у неё потолок:
  `LOGIN_MAIL_PER_IP_DAY = 3` (на адрес посетителя) и `LOGIN_MAIL_PER_DAY = 40` (на стенд),
  отказ — `429` «Писем со ссылкой входа сегодня больше не отправим»; лимит живёт в памяти
  процесса (`_rate_limiter`), между инстансами не делится;
- `FACTORY_AUTH_SHOW_LINK=false` нужен обязательно: иначе ссылка печатается в ответе API и
  вход по чужому адресу снова становится бесплатным; при `emailed: true` она и так пустая;
- проверка снаружи — тем же `POST /api/auth/login` (`{"email": ..., "consent": true}`);
  ждём `202` и `"emailed": true`, а факт доставки удобно смотреть по IMAP того же ящика.

### Свой домен на dynv6: `aifactory.dynv6.net` (L108)

Vercel подтверждает владение доменом TXT-записью `_vercel.<апекс>` и выпускает сертификат
только после этого, а «апекс» считает по своему снимку public suffix list. `dns.army` в его
снимке ещё нет: для `ai-factory.dns.army` он требует TXT **`_vercel.dns.army`** — запись в
чужой зоне (её держит сам dynv6). Отсюда: `POST /v9/projects/{id}/domains/ai-factory.dns.army/verify`
→ `400 missing_txt_record`, `verified=false`, сертификата нет, HTTPS отвечает
`EOF occurred in violation of protocol`. Положить TXT в `_vercel.ai-factory.dns.army`
бесполезно — проверка смотрит не туда (проверено 30.12.2026).

`dynv6.net` в списке суффиксов есть, поэтому у зоны `aifactory.dynv6.net` апекс — она сама,
и подтверждение проходит сразу, без TXT: `POST /v10/projects/{id}/domains` с
`{"name": "aifactory.dynv6.net"}` → `verified: true`. Имя `ai-factory.dynv6.net` занято
(`GET /zones/check?name=…` → `422 already taken`), свободное — `aifactory.dynv6.net`.

Что где лежит и как повторить:

- `.env.dynv6.local`: `DYNV6_DOMAIN`/`DYNV6_ZONE` = `aifactory.dynv6.net`, `DYNV6_TSIG` — ключ
  **этой** зоны (TSIG-ключ в dynv6 привязан к зоне: панель → Keys → Add TSIG Key → Zone;
  ключ запасной зоны лежит рядом как `DYNV6_TSIG_SPARE`), `DYNV6_IPV4=76.76.21.21`,
  `DYNV6_DKIM` — пусто до Mailjet;
- зона создаётся и панелью, и REST-ом dynv6: вход в `/users/sign_in` (Rails-сессия) → JWT
  `POST /keys/jwt/refresh` → `POST /api/v2/zones {"name","ipv4address","ipv6prefix"}`;
  TSIG-ключ — форма `POST /keys` с обязательным скрытым полем `type=tsig` (без него `404`)
  и `key_tsig[zone_id]`;
- записи публикует всё тот же RFC 2136 + TSIG: `.venv/bin/python scripts/dns_nsupdate.py --all`
  (SPF + DKIM + A одной транзакцией — по одной записи dynv6 не даёт);

```bash
dig +short A   aifactory.dynv6.net @2.31.204.27   # 76.76.21.21
dig +short TXT aifactory.dynv6.net @2.31.204.27   # "v=spf1 include:spf.mailjet.com ?all"
HTTPS_PROXY=http://127.0.0.1:12450 sh scripts/set_vercel_env.sh FACTORY_PUBLIC_URL  # https://aifactory.dynv6.net
sh scripts/deploy_vercel.sh
```

Адрес A — **рекомендованный Vercel** `76.76.21.21`: `GET /v6/domains/aifactory.dynv6.net/config`
отдаёт `recommendedIPv4: [{"rank":1,"value":["76.76.21.21"]}]` и `recommendedCNAME:
cname.vercel-dns.com`; с `216.198.79.1` (другим anycast-адресом Vercel) в `aValues` он не
попадал вовсе. Пока `aValues: []` и `misconfigured: true` — сертификата не будет, HTTPS
отвечает `EOF occurred in violation of protocol`.

Ещё одна мина dynv6 (30.12): зона на серверах dynv6 отвечает, NS внутри зоны —
`ns1..ns3.dynv6.com` (они же NS у `dynv6.net`), но **кэш части резолверов ещё держит
старый NS-набор** `ns1.dynv6.com` / `ns2.dynv6.net` / `ns3.dynv6.org`, где
`ns3.dynv6.org` вообще не резолвится. Отсюда `dns.google` → `SERVFAIL`
(`Name servers did not respond`), а Vercel в `GET /v6/domains/aifactory.dynv6.net/config`
показывает `nameservers: ["ns2.dynv6.net","ns1.dynv6.com","ns3.dynv6.org"]`, `aValues: []`,
`misconfigured: true` — и сертификат не выпускает. Cloudflare DoH (`cloudflare-dns.com`),
AdGuard DoH и системный резолвер при этом отдают A и SPF верно. TTL NS у `dynv6.net` — сутки,
значит само по себе пройдёт за ≤ 24 ч; пересоздание домена в проекте Vercel
(`DELETE` + `POST /v10/projects/{id}/domains`) конфиг не обновляет.

`ai-project-factory-zeta.vercel.app` остаётся рабочим адресом стенда; мёртвые
`ai-factory.dynv6.net` и `ai-factory.dns.army` из проекта Vercel убраны
(`DELETE /v9/projects/{id}/domains/<имя>`).

### Postgres без денег: три пути

`FACTORY_DATABASE_URL` пуст — журналы лежат файлами (L74), и это **штатный режим**, а не
поломка: `/api/config` отвечает `journal: {"backend": "file", "configured": false}`. Платить
не за что: фабрика сама выбирает носитель по одной переменной. Вопрос только в том, что
именно вы хотите помнить.

| путь | денег | что получаете | чего не получаете |
|---|---|---|---|
| **A. ничего не заводить** | 0 ₽ | стенд работает как сейчас, `journal.backend=file`, `/tmp/factory-demo/{accounts,billing,…}.json` | аккаунты, кредиты, приглашения, клики, отписки, продуктовые события и очередь живут до конца контейнера |
| **B. Postgres на этой машине** (`docker compose`) | 0 ₽ | настоящий Postgres 16 с volume, всё постоянно | Mac должен быть включён; наружу — через туннель (раздел 2) |
| **C. бесплатный облачный Postgres** (Neon / Supabase) | 0 ₽ | постоянные журналы у serverless-стенда, `configured=true, connected=true` | забеги всё равно не постоянные (см. ниже) |

Render отпадает: его «free» Postgres требует платёжные данные —
`POST /v1/postgres` с `plan: "free"` отвечает `402 Payment information is required`
(проверено на `FACTORY_RENDER_API_KEY`). Бесплатные тарифы **Neon** и **Supabase** карту не
просят (вход через GitHub), и фабрике всё равно, чей это Postgres — нужна только строка
подключения.

**Путь B — одна команда, ключей не надо:**

```bash
FACTORY_DB_PASSWORD=<пароль> docker compose up -d --build
# Postgres 16 + фабрика, volumes factory-data/factory-pg, база поднимается раньше веб-слоя
curl -s http://127.0.0.1:8000/api/config | grep -A6 journal   # backend=postgres, connected=true
```

**Путь C — бесплатный DSN в секреты стенда (≈10 минут):**

1. Neon (или Supabase) → вход через GitHub → создать проект → скопировать строку
   подключения. Для serverless берите **пулер**: у Neon в хосте есть `-pooler`
   (`…@ep-xxx-pooler.eu-central-1.aws.neon.tech/neondb?sslmode=require`), у Supabase — порт
   `6543`. Без пулера каждая функция открывает своё соединение, и бесплатный лимит
   соединений кончается на первых же запросах. Пулер безопасен: журнал подключается с
   `prepare_threshold=None`, то есть psycopg не заводит серверных prepared statements,
   которых PgBouncer в режиме транзакций не держит
   ([`journal._connect`](../src/factory/services/journal.py), тест
   `test_connections_never_prepare_statements`). Регион берите ближе к функциям стенда:
   по умолчанию Vercel держит их в Вашингтоне (`iad1`) → у Neon `aws-us-east-1`.
2. Положить DSN в секреты (значение читается со stdin, в аргументы и логи не попадает):

   ```bash
   HTTPS_PROXY=http://127.0.0.1:12450 sh scripts/set_vercel_env.sh FACTORY_DATABASE_URL
   ```
3. Перевыложить стенд: `sh scripts/deploy_vercel.sh`. Драйвер `psycopg[binary]>=3.1` лежит
   и в [`requirements.txt`](../requirements.txt), и в **основных** зависимостях
   [`pyproject.toml`](../pyproject.toml) — именно оттуда Vercel ставит пакеты («Installing
   required dependencies from pyproject.toml…» в логе сборки), про `extra` `[postgres]` он
   не знает.
4. Проверить: `GET /api/config` с ключом владельца → `journal: {backend: "postgres",
   configured: true, connected: true}`. Ключу из `FACTORY_TENANT_API_KEYS` нужен **и**
   заголовок `X-Tenant-Id: owner` — без него запрос считается анонимным и отвечает
   `llm_backend: mock` (это не поломка ключа, а [`resolve_tenant`](../src/factory/web/app.py):
   slug берётся из заголовка, ключ аккаунта из UI — отдельный случай). Схема
   (`factory_journals`, `factory_events`, `factory_runs`) создаётся сама при первом
   подключении, а файлы журналов, если они есть, переезжают в базу один раз
   ([`_migrate_from_file`](../src/factory/services/journal.py)).

**Путь C пройден живьём (28.12).** Бесплатный проект Neon (вход через GitHub, карту не
спрашивали), регион `aws-us-east-1` под `iad1`, DSN из пулера
(`…@ep-…-pooler.c-17.us-east-1.aws.neon.tech/neondb?sslmode=require`) → строка
`FACTORY_DATABASE_URL=…` в gitignored `.env.real` → `set_vercel_env.sh` (значение со stdin)
→ `deploy_vercel.sh`. Стенд отвечает `journal: {"backend": "postgres", "configured": true,
"connected": true, "tables": ["factory_journals", "factory_events"]}` и владельцу, и
прохожему; локальная проверка перед деплоем подняла `PostgreSQL 18.7` и создала три таблицы.
Две поломки по дороге — обе исправлены и закрыты тестами:

- **`connected: false`, `detail: "нет пакета psycopg"`** при заданном DSN: Vercel ставит
  только `[project].dependencies` из `pyproject.toml`, `[postgres]` он игнорирует —
  драйвер переехал в основные зависимости (`requirements.txt` и там, и там);
- **`scripts/set_vercel_env.sh` падал на `TypeError: unsupported operand type(s) for |`** —
  встроенный python скрипта запускался системным `python3` 3.9, где `dict | None` в
  аннотациях не работает; в heredoc добавлен `from __future__ import annotations`, тест
  `TestVercelEnvScript` проверяет и `sh -n`, и переносимость.

**Доказательство постоянства** (не «должно работать», а видно из базы): два анонимных
демо-забега `POST /api/threads/run` (mock, бесплатно) легли в `factory_events` строками
`product_events/run_started` с `project_id` `neon-probe-a` и `neon-probe-b`; их читает
машина владельца, то есть записи пережили два разных вызова функции. Документ
`factory_journals` пока пуст честно: аккаунты на стенде выключены
(`FACTORY_ACCOUNTS_ENABLED` не задан), поэтому `POST /api/auth/login` отвечает
`403 «Аккаунты выключены»` — включите переменную, если стенд должен продавать кредиты.

**Откат в файлы — одна переменная:** `vercel env rm FACTORY_DATABASE_URL production`
(или снять её в панели) и перевыложить; без переменной стенд отвечает
`journal: {"backend": "file", "configured": false}` — тот же путь, что и в тесте
`test_api_config_shows_the_file_backend_by_default`. Живьём откат не гонялся: он
потребовал бы снести рабочую переменную и перевыложить стенд ради проверки того, что и
так закрыто тестом.

**Честно про границы пути C.** В Postgres уезжают **журналы**, а не весь забег: чекпоинты
LangGraph (`checkpoints.sqlite3`) и файлы продуктов остаются в `/tmp/factory-demo`, а очередь
`factory_runs` без воркера не работает — воркер это `factory worker` на машине, не функция
на Vercel. То есть база даёт постоянные аккаунты, оплаты, приглашения, клики и метрики, но
**не** постоянные забеги. Если через стенд планируется продавать кредиты — нужен путь C;
если стенд остаётся демо — путь A честнее и дешевле: `FACTORY_DATABASE_URL` можно не
заводить вовсе.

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

Локально набор зелёный всегда: `3745 passed`, `ruff` чистый.
