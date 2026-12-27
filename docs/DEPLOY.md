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
  `FACTORY_AUTO_APPROVE_GATES=true`, `FACTORY_MAX_PARALLEL_PROJECTS=1`.

Ожидаемый ответ `/api/health`:

```json
{"status":"ok","env":"dev","llm_backend":"mock","auto_approve_gates":true,"providers_enabled":[]}
```

Границы стенда: он **показывает** интерфейс, маршруты и «театр шагов», но продукт не
строит (mock-LLM), данных владельца не видит и живёт, пока запущен процесс и туннель.
Бесплатный ngrok для браузера показывает заглушку «Visit Site» — это его норма, не ошибка.

## 3. Vercel (serverless, нужен доступ к `api.vercel.com`)

Обвязка готова и проверена локально; упирается только в сеть.

```bash
sh scripts/deploy_vercel.sh            # берёт FACTORY_VERCEL_TOKEN из .env.real
vercel ls --token "$FACTORY_VERCEL_TOKEN"   # что уже задеплоено
```

Диагностика сети (до деплоя):

```bash
curl -s -o /dev/null -m 8 -w 'api.vercel.com: %{http_code}\n' https://api.vercel.com/
curl -s -o /dev/null -m 8 -w 'api.render.com: %{http_code}\n' https://api.render.com/
curl -s -o /dev/null -m 8 -w 'huggingface.co: %{http_code}\n' https://huggingface.co/
```

`000` = соединение не устанавливается (так ведёт себя эта машина без рабочего VPN).
`308/200/401` = доступ есть, можно деплоить.

После `vercel --prod` проверить три адреса: `/api/health` (`llm_backend: mock`), `/` (SPA
дашборда), `/gallery`. Если стенд не нужен публично — удалить: `vercel rm ai-project-factory`.

## 4. Render / Hugging Face

Токены уже в `.env.real` (`FACTORY_RENDER_API_KEY`, `FACTORY_HF_TOKEN`), код фабрики умеет
и то и другое (`factory deploy`, [`src/factory/services/backend_hosting.py`](../src/factory/services/backend_hosting.py)).
Ограничение то же: `api.render.com` и `huggingface.co` с этой машины не отвечают.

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
2. **Оплатить/поднять spending limit** в GitHub Billing — приватность сохранится,
   Actions вернётся.
3. **Локальный CI** — прогнать то же самое до пуша. Хук уже в репозитории:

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

Локально набор зелёный всегда: `3699 passed`, `ruff` чистый.
