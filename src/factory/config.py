"""Конфигурация фабрики (pydantic-settings, префикс FACTORY_)."""

from __future__ import annotations

import os
import re
from functools import lru_cache
from pathlib import Path

from pydantic import Field, field_validator, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


class ProviderSettings(BaseSettings):
    """Настройки одного LLM-провайдера (секция env FACTORY_<NAME>__*)."""

    base_url: str = ""
    api_key: str = ""
    model: str = ""
    # Лимит вывода: дефолт провайдера часто 4k токенов — на файл 5–10 КБ
    # этого мало, ответ обрезается и код приходит недописанным.
    max_tokens: int = Field(default=8192, ge=256, le=32768)
    # Жёсткий таймаут одного запроса к провайдеру. Висящий шлюз (в живом
    # прогоне real-8 «custom» не отвечал ~10 минут на каждый вызов) не должен
    # съедать минуты: по таймауту вызов падает, и роутер уходит на fallback.
    request_timeout_seconds: float = Field(default=90.0, gt=0)
    # reasoning-модели часто не поддерживают JSON-mode и temperature
    supports_json_mode: bool = True
    supports_temperature: bool = True
    enabled: bool = False
    tier: str = "free"  # free | paid
    # Цена в деньгах (USD за 1M токенов). Ноль = «не задано» — тогда берётся
    # публичный прайс модели (llm/pricing.py), иначе расход считался нулевым.
    cost_per_1m_input_usd: float = 0.0
    cost_per_1m_output_usd: float = 0.0
    free_daily_requests_limit: int = 0
    free_daily_tokens_limit: int = 0


class Settings(BaseSettings):
    """Глобальные настройки фабрики."""

    model_config = SettingsConfigDict(
        env_prefix="FACTORY_",
        env_file=".env",
        env_nested_delimiter="__",
        extra="ignore",
    )

    # --- Режим ---
    env: str = Field(default="dev", pattern=r"^(dev|test|prod)$")
    llm_backend: str = Field(default="mock", pattern=r"^(mock|real)$")
    auto_approve_gates: bool = False  # ТОЛЬКО для демо/тестов!
    # Осознанный escape-hatch: разрешить авто-одобрение гейтов при env=prod.
    # По умолчанию запрещено — иначе human-in-the-loop (раздел 0) перестаёт работать.
    allow_auto_approve_in_prod: bool = False
    # L69: «доверенный профиль» быстрого старта. Это НЕ авто-одобрение: политика
    # владельца, при которой идея и траты забега решаются заранее (с записью в
    # аудит), а публикация, макет и изменения продукта остаются человеку.
    # Разрешено и в prod — ради быстрого старта; публичные коммуникации политика
    # не пробивает никогда (раздел 0в).
    trusted_gates: bool = False
    # L101: выборочный пилот гейтов — какие решения владелец оставляет себе, а какие
    # передаёт ИИ. Спец: "all" | "none" | "ai:idea_approval,design_approval" |
    # "all;human:spend_approval". Пусто -> пилот выключен (все гейты человеку).
    # Политика проекта (`<gates_dir>/pilot/<проект>.json`) сильнее этого спека.
    # Публичные коммуникации (раздел 0в) пилот не пробивает никогда.
    gate_pilot: str = Field(default="", max_length=300)
    # Регистрация НОВЫХ денежных действий без правки кода: CSV имён.
    # Пример: FACTORY_SPEND_ACTIONS_EXTRA="deploy_paid_postgres,pay_sms_gateway"
    spend_actions_extra: str = ""
    # Ротация ключей без рестарта (Фаза 5+): POST /api/admin/reload-settings
    # требует X-Admin-Token == FACTORY_ADMIN_TOKEN. Пусто -> эндпоинт выключен.
    admin_token: str = ""

    # --- Хранилище ---
    checkpoint_db_path: Path = Path("data/checkpoints.sqlite3")
    workdir_root: Path = Path("data/projects")
    gates_dir: Path = Field(default=Path("data/gates"))
    # Бэкапы чекпоинт-БД и сколько копий держать (L31). 0 -> не удалять ничего.
    backup_dir: Path = Path("data/backups")
    checkpoint_backup_keep: int = Field(default=5, ge=0)
    # --- Изоляция тенантов (Фаза 5) ---
    # Пусто -> все пути глобальные (single-tenant, текущее поведение).
    # Задано -> checkpoint_db_path/workdir_root/gates_dir сдвигаются внутрь
    # data/tenants/<slug>/, чтобы проекты разных владельцев не пересекались.
    tenant_id: str = ""
    # Корень тенантов. По умолчанию `data/tenants` (L29), но на serverless
    # каталог функции только для чтения — стенд уводит его в /tmp через
    # `FACTORY_TENANTS_ROOT`, иначе `ensure_dirs()` падал бы на mkdir.
    tenants_root: Path = Path("data/tenants")
    # API-ключи тенантов: "slug:key,slug2:key2". Пусто -> auth выключена
    # (single-tenant / локальная разработка). Задано -> X-Tenant-Id требует
    # совпадающий Authorization: Bearer <key>.
    tenant_api_keys: str = ""
    # --- Публичный API (Фаза 8) ---
    # CSV разрешённых Origin для сторонних разработчиков ("*" -> любой).
    # Пусто -> CORS не добавляется (только same-origin/серверные клиенты).
    cors_origins: str = ""
    # true -> каждый /api/* (кроме /api/health) требует X-Tenant-Id + Bearer-ключ.
    # Fail-closed: без настроенных FACTORY_TENANT_API_KEYS запросы отклоняются.
    require_api_key: bool = False
    # Публичный стенд (L102): анонимному посетителю запросы разрешены, но модель
    # для него принудительно `mock` — стенд не тратит деньги владельца, пока
    # настоящие ключи провайдеров лежат в секретах хостинга. Владелец ключа
    # (X-Tenant-Id + Bearer) получает настоящую модель. Анонимы считаются
    # сторожа отдельным ведром лимита (`api_rate_limit_rps`/`api_daily_quota`).
    public_demo: bool = False
    # Rate limit на API-ключ: запросов в секунду и в сутки (0 -> без лимита).
    api_rate_limit_rps: float = Field(default=5.0, ge=0.0)
    api_daily_quota: int = Field(default=1000, ge=0)

    # --- Платформа ---
    max_parallel_projects: int = Field(default=2, ge=1)
    # Формат выдачи кода исполнителем: files (полный контент) | diff |
    # per_file (план файлов + один вызов на файл, L50).
    executor_write_mode: str = Field(
        default="files", pattern="^(files|diff|per_file)$",
    )
    # Провайдер по умолчанию для ролей без явного выбора (идеи, дизайн, план).
    # Пусто -> первый включённый по порядку; задаётся, чтобы роль-фикс кодера
    # (openrouter) не перетягивал на себя все остальные этапы.
    default_provider: str = ""
    # Роль-фиксированный кодер: если задан, executor начинает с него, а не с
    # выбора Budget Router (например, openrouter при слабой основной модели).
    executor_provider: str = ""
    # Запасная (обычно более сильная) модель для повторной попытки кодинга.
    executor_fallback_provider: str = ""
    # Роль-специфичный провайдер для планирования (например, deepseek_reasoner).
    planner_provider: str = ""
    # Квота тенанта: сколько проектов (потоков) он может держать одновременно.
    # 0 -> без ограничения (single-tenant). Глобальный max_parallel_projects
    # остаётся потолком для всего процесса.
    max_projects_per_tenant: int = Field(default=0, ge=0)
    max_task_retries: int = Field(default=3, ge=1)
    # L52: бюджет инфраструктурной задачи (миграции, доступ, идемпотентность).
    # Сквозные контракты не влезают в обычные три захода исполнителя.
    infra_task_attempts: int = Field(default=6, ge=1)
    default_gate_timeout_hours: int = Field(default=72, ge=1)
    daily_llm_spend_limit_usd: float = Field(default=5.0, ge=0.0)
    # Таймаут одного LLM-вызова (сек): reasoning-модели и qwen3.8-max
    # генерируют большой файл дольше 120 с, иначе ответ обрывается.
    llm_timeout_seconds: float = Field(default=300.0, gt=0)
    traffic_upgrade_threshold_daily_users: int = Field(default=50, ge=0)
    dup_threshold: int = Field(default=20, ge=0)
    # Живой поиск аналогов в RealityFilter (GitHub/HN/ProductHunt) вместо эвристик
    reality_live_search: bool = True
    reality_search_timeout_seconds: float = Field(default=8.0, gt=0)
    reality_cache_ttl_seconds: float = Field(default=3600.0, ge=0)
    github_token: str = ""
    # --- Pitch-документ (презентация) после гейта идеи ---
    pitch_enabled: bool = True
    # Токен Product Hunt для реального источника сигналов скаутов (опционально)
    producthunt_token: str = ""
    # --- Анализ рынка до выбора идеи (Фаза A) ---
    market_analysis_enabled: bool = True
    market_analysis_top_n: int = Field(default=3, ge=1, le=10)
    # --- Петля обратной связи (Фаза 6B) ---
    # false -> узел feedback не читает отзывы и не создаёт гейт PRODUCT_CHANGE.
    feedback_enabled: bool = True
    # Сколько циклов «фидбек -> изменения продукта» допускается (0 -> без изменений).
    feedback_max_cycles: int = Field(default=1, ge=0, le=5)
    # --- Стратегия и аналитика (Фаза 6C) ---
    strategy_enabled: bool = True
    # --- Рой (Фаза 7, swarm-lite) ---
    # Рой включается только там, где арбитр детерминирован (анализ рынка).
    swarm_enabled: bool = True
    swarm_max_agents: int = Field(default=3, ge=1, le=5)
    # Турнир QA: сколько кандидатов-патчей проверять тестами (1 -> выкл).
    swarm_qa_candidates: int = Field(default=3, ge=1, le=5)
    # Кворум верификаторов: сколько независимых проверок (1 -> выкл).
    swarm_verifier_agents: int = Field(default=2, ge=1, le=5)
    # Отдельная квота LLM-вызовов роя за этап (0 -> рой выключен).
    swarm_budget_calls: int = Field(default=6, ge=0, le=30)
    # --- Дизайн (этап DESIGN) ---
    design_enabled: bool = True
    design_gate_required: bool = False  # True -> макет утверждает владелец (гейт)
    figma_token: str = ""               # пусто -> макет хранится локально (Figma-совместимый JSON)
    # --- Приёмка макета детерминированными гейтами (Design Contract Enforcer) ---
    # true -> после макета строится контракт дизайн-системы и спека экранов, и
    # внешний `dce` судит их десятью чистыми гейтами (contrast, a11y, spacing,
    # overflow, states, visual-diff…). Вердикт идёт в `state.design_contract` и
    # в отчёт верификатора. По умолчанию false: без установленного node+dce
    # приёмка пропускается (verdict=skipped), и это не «зелёный».
    design_contract_enabled: bool = False
    # Бинарь dce: имя в PATH или путь к `dist/src/main.js` собранного монорепо.
    dce_bin: str = "dce"
    # Ширины рендера через запятую (320 проверяется всегда — минимум гейта overflow).
    dce_widths: str = "320,768"
    # Таймаут одного вызова dce (baseline/ screens): браузер поднимается долго.
    dce_timeout_seconds: float = Field(default=180.0, gt=0)
    # Эталон гейта visual-diff заморожен: снимается один раз, а следующие прогоны
    # сравнивают с ним актуальную спеку (визуальная регрессия макета). true ->
    # переснять эталон в этом прогоне (нужно после осознанного изменения макета).
    dce_rebaseline: bool = False
    # --- Независимая верификация (этап VERIFICATION) ---
    verification_enabled: bool = True
    # Модель-верификатор ОБЯЗАНА отличаться от исполнителя (раздел 5.3).
    # Пусто -> выбирается первый доступный провайдер, отличный от исполнителя.
    verifier_provider: str = ""
    verifier_max_attempts: int = Field(default=2, ge=1)
    # Авто-фикс: сколько раундов задач-фиксов по находкам верификатора делать
    # до эскалации человеку. 0 -> эскалация сразу (прежнее поведение).
    autofix_max_rounds: int = Field(default=2, ge=0)
    # Сколько раз УЖЕ ОДОБРЕННАЯ эскалация верификации может выдать новый раунд
    # авто-фикса без остановки потока (L30). Живой прогон real-11: гейт
    # эскалации одобрен (auto-approve в dev), а поток всё равно встал на end —
    # решение есть, а продолжения нет. 0 -> прежнее поведение (всегда стоп).
    escalation_auto_rounds: int = Field(default=1, ge=0)
    # L53: живые внешние проверки в верификации — `npm ci`, `docker build`,
    # двойной запуск инициализации схемы, открытие стартовой страницы в
    # браузере. Статический CI их не заменяет: он не ставит зависимости, не
    # собирает образ и не открывает страницу. Нет инструмента — проверка
    # честно помечается «не запускалась», находки не даёт.
    external_checks: bool = True
    # L94: браузерный визуальный цикл — скриншот стартовой страницы на двух
    # экранах (1280×800 и 390×844), попиксельный дифф с замороженным эталоном и
    # находки с адресом (доля изменённых пикселей, прямоугольник, полоса). Без
    # playwright прогон честно `skipped` — это не зелёный вердикт.
    browser_verify_enabled: bool = True
    # Порог «это регрессия»: доля изменившихся пикселей, выше которой находка
    # блокирует вердикт. Меньшие отличия остаются справкой (`info`).
    browser_diff_threshold_pct: float = Field(default=2.0, ge=0.0, le=100.0)
    # Таймаут браузерного прогона: Chromium поднимается не мгновенно.
    browser_timeout_seconds: float = Field(default=180.0, gt=0)
    # Переснять эталон кадров (нужно после осознанного изменения интерфейса).
    browser_rebaseline: bool = False
    # Токены хостинга для реального деплоя (Фаза 3). Пусто -> dry-run деплой.
    netlify_token: str = ""
    vercel_token: str = ""
    # auto -> выбрать по содержимому; vercel/netlify -> принудительно.
    deploy_platform: str = Field(default="auto", pattern="^(auto|vercel|netlify)$")
    # Бэкенд продукта (L32): Render собирает web service из git-репозитория.
    # Пустой ключ -> честный dry-run с render.yaml (статика бэкенд не заменит).
    render_api_key: str = ""
    render_owner_id: str = ""
    render_region: str = "oregon"
    # Per-project публичный репозиторий для Render (L44): Render REST не принимает
    # `gitCredentialId` (GET /v1/git-credentials -> 404), а GitHub App для
    # приватного репозитория подключается руками в дашборде. Шаблон URL, например
    # `https://github.com/owner/{project}` — `{project}` заменяется слагом проекта
    # (real-11); без плейсхолдера шаблон считается родительским. Пусто -> Render
    # получает remote самого продукта (прежнее поведение).
    render_public_repo: str = ""
    # Токен для push в этот репозиторий. Пусто -> креды берутся из шаблона.
    render_public_repo_token: str = ""
    # Hugging Face Spaces (L45): третий путь для бэкенда без карты — обычный
    # docker-контейнер (Render требует карту, serverless Vercel живёт 10 с).
    # Токен с правом write (hf_…): пусто -> площадка выключена. Владелец Space:
    # `hf_namespace` (личный аккаунт или организация), пусто -> владелец токена.
    hf_token: str = ""
    hf_namespace: str = ""
    hf_private: bool = False
    # Инфраструктура из коробки (L72): базу и ключи продукта-приложения создаёт
    # сама фабрика, а не владелец. Supabase Management API: токен с правом
    # создания проектов, организация и регион (пароль БД можно не задавать —
    # фабрика придумает его сама и положит в data/infra, вне git). Пусто ->
    # честный отказ с именами переменных, продукт остаётся на своей SQLite.
    supabase_access_token: str = ""
    supabase_org_id: str = ""
    supabase_region: str = "eu-central-1"
    supabase_db_pass: str = ""
    # Секреты продуктов (L72): `data/infra/<project_id>.json` — вне git, в файле
    # только то, что нужно хостингу продукта, а не владельцу фабрики.
    infra_path: Path = Path("data/infra")
    # Пул инфраструктуры сам себя держит налитым (L89): как только у фабрики
    # есть токены Supabase, свободные слоты досоздаются без ручных команд.
    # Выключить — FACTORY_INFRA_POOL_AUTO=0.
    infra_pool_auto: bool = True
    # Сколько свободных слотов пул должен держать под рукой (0 — не наполнять).
    infra_pool_size: int = Field(default=4, ge=0, le=200)
    # --- Публикация контента (Фаза 4) ---
    # Пусто -> publish() только логирует и пишет аудит-запись (dry-run).
    # Заполнено -> реальный вызов Telegram Bot API после одобрения гейта.
    publish_telegram_token: str = ""
    publish_telegram_chat_id: str = ""
    publish_timeout_seconds: float = Field(default=15.0, gt=0)
    # Email-рассылка (Фаза 4+): SMTP. Пусто host/from/to -> dry-run.
    publish_email_smtp_host: str = ""
    publish_email_smtp_port: int = Field(default=587, ge=1, le=65535)
    publish_email_user: str = ""
    publish_email_password: str = ""
    publish_email_from: str = ""
    publish_email_to: str = ""
    # Имя отправителя (From: "Имя <addr>") — без него письмо чаще уходит в спам.
    publish_email_from_name: str = ""
    # Режим TLS: auto (465 -> implicit TLS, остальное -> STARTTLS), ssl/implicit,
    # starttls, none. `auto` — правильный выбор для Gmail/Яндекс/корпоративных relay.
    publish_email_smtp_tls: str = "auto"
    # Почтовый API по HTTPS (L104): Resend / Brevo / Mailjet. Нужен там, где
    # исходящий SMTP закрыт хостингом (serverless, Render, Vercel) — письмо
    # уходит POST-запросом на 443 и не зависит от портов 25/465/587.
    # Порядок один для всей фабрики: задан ключ -> транспорт API, иначе SMTP.
    # Провайдер: resend | brevo | mailjet. Пусто -> по префиксу ключа
    # (`re_` — Resend, `xkeysib-` — Brevo, задан секрет — Mailjet).
    mail_api_key: str = ""
    mail_api_secret: str = ""      # только Mailjet: пара API key + secret
    mail_api_provider: str = ""
    # Пул ящиков-отправителей (JSON): ротация писем между несколькими ящиками,
    # чтобы один адрес не упирался в суточный лимит провайдера и в спам-фильтры.
    # В файле лежат пароли приложений, поэтому он в data/ (каталог в .gitignore).
    publish_email_accounts_path: Path = Path("data/mail_accounts.json")
    # Отписка в один клик (RFC 8058): секрет подписи ссылки и внешний адрес
    # фабрики, доступный почтовым клиентам (`https://factory.example.com`).
    # Пусто -> в письме остаётся только `mailto:` и строка «ответьте отписаться».
    unsubscribe_secret: str = ""
    unsubscribe_base_url: str = ""
    # --- Бейдж «Сделано в AI Factory» в футере продукта (L61) ---
    # true -> перед деплоем в страницу продукта вставляется подпись «Сделано в
    # AI Factory», обратная ссылка на фабрику и «Хочу такой же» с UTM-метками:
    # каждый релиз работает рекламным носителем. Владелец выключает подпись
    # `FACTORY_PRODUCT_BADGE=false` — тогда бейдж снимается при следующем деплое.
    product_badge: bool = True
    # Внешний адрес фабрики для обратных ссылок (`https://factory.example.com`).
    # Пусто -> берётся `FACTORY_UNSUBSCRIBE_BASE_URL`, а если и он пуст — подпись
    # без ссылки: адрес, которого нет, фабрика не выдумывает.
    public_url: str = ""
    # --- Короткие ссылки релизов и счётчик переходов (L62) ---
    # Сколько людей пришло по `/r/<project_id>` с каждой площадки (`?c=x|tiktok`).
    # Файл — данные потока, поэтому при tenant_id уезжает в data/tenants/<slug>/.
    clicks_path: Path = Path("data/clicks.json")
    # --- Аккаунты и ключи из UI (L63) ---
    # true -> открыт вход по magic-link: `POST /api/auth/login` выдаёт ссылку
    # `/auth/<токен>` (15 минут, одноразовая), подтверждение заводит аккаунт-тенант
    # с ключом и кредитами на забеги. Ссылка отправляется письмом при
    # `FACTORY_AUTH_EMAIL_LINK=true` (L67), иначе печатается на `/login`.
    # Выключено -> регистрации нет, работают только ключи из FACTORY_TENANT_API_KEYS.
    # Пустое значение включает аккаунты само, если письмо настроено (см. _accounts_default).
    accounts_enabled: bool = False
    # Файл аккаунтов (ключи и кредиты). Общий для всех тенантов: он их и заводит.
    accounts_path: Path = Path("data/accounts.json")
    # Сколько забегов даётся новому аккаунту (каждый новый поток списывает один).
    auth_credits: int = Field(default=3, ge=0, le=1000)
    # Ссылка входа письмом (L67): true -> /auth/<токен> уходит на e-mail тем же
    # почтовым путём, что и письма проспектинга (SMTP publish_email_* либо
    # почтовый API по HTTPS, L104), и в ответе API её нет.
    # false -> ссылка печатается прямо на /login (удобно локально, но кто угодно
    # получил бы ключ по чужому адресу — поэтому так нельзя в проде).
    auth_email_link: bool = False
    # Показывать ссылку входа в ответе /api/auth/login. false + письмо не ушло ->
    # в ответе только «письмо отправлено»: почта подтверждает, что ящик чужой
    # владелец не займёт. Включают вместе с auth_email_link для настоящего входа.
    auth_show_link: bool = True
    # --- Реферальная петля (L65) ---
    # Файл рефералов: кто кого пригласил, дошёл ли приглашённый до релиза и
    # начислены ли за это кредиты. Общий для всех тенантов: он их и связывает.
    referrals_path: Path = Path("data/referrals.json")
    # Сколько бесплатных забегов получает пригласивший за приглашённого,
    # который дошёл до релиза (не за регистрацию — иначе выгодны пустые входы).
    referral_reward: int = Field(default=1, ge=0, le=100)
    # --- Оплата кредитов (L70): Stripe Checkout Session ---
    # Секретный ключ Stripe (sk_…/rk_… с правом записи на Checkout Sessions).
    # Пусто -> чекаута нет: /pricing говорит «оплата не подключена», а не рисует
    # кнопку-пустышку. Read-only ключ для метрик — это stripe_api_key, другой ключ.
    stripe_secret_key: str = ""
    # Stripe Price (price_…), который человек оплачивает в Checkout.
    stripe_price_id: str = ""
    # Сколько кредитов забегов даёт одна оплата: пишется в metadata сессии,
    # чтобы начисление не зависело от того, что владелец поменяет потом.
    stripe_price_credits: int = Field(default=10, ge=1, le=10_000)
    # Секрет вебхука (whsec_…): проверка подписи Stripe-Signature (HMAC-SHA256).
    # Пусто -> вебхук отвечает 503, начисление идёт только по странице возврата.
    stripe_webhook_secret: str = ""
    # Журнал обработанных сессий оплаты: одна сессия — одно начисление.
    # Файл общий для всех тенантов (как и accounts_path): он их и связывает.
    billing_path: Path = Path("data/billing.json")
    # --- Продуктовые метрики (L73) ---
    # Журнал продуктовых событий (start забега, превью, релиз): по нему считаются
    # TTFV, win rate и retention. Файл общий для всех тенантов — как и журналы
    # аккаунтов и оплат: метрики считаются по всей фабрике.
    product_events_path: Path = Path("data/product_events.jsonl")
    # --- Театр шагов (L76) ---
    # Журнал шагов забега: какой узел графа сработал и что изменилось. Из него
    # SPA строит живую ленту шагов по SSE. Файл общий для всех тенантов — как
    # и журнал метрик: шаги читает владелец забега, а не тенант.
    run_events_path: Path = Path("data/run_events.jsonl")
    # --- Product Hunt (Фаза 4+) ---
    # true -> гейт PUBLIC_COMMUNICATION получает unlock publish:producthunt и
    # publish_node собирает launch-пакет. У Product Hunt API v2 НЕТ mutation
    # создания поста, поэтому последний шаг (Submit в форме) делает владелец:
    # фабрика готовит валидированный пакет + проверяет токен.
    producthunt_publish_enabled: bool = False
    # Slug'и тем Product Hunt через запятую (например "artificial-intelligence,saas").
    producthunt_topics: str = ""
    # URL лендинга для поста. Пусто -> берётся адрес деплоя из state.
    producthunt_launch_url: str = ""
    producthunt_api_url: str = "https://api.producthunt.com/v2/api/graphql"
    # --- Метрики (Фаза 3) ---
    # Plausible Stats API. Пусто -> фолбэк на metrics.json / deploy_only / none.
    plausible_api_key: str = ""
    plausible_site_id: str = ""
    # Umami Cloud (бесплатная альтернатива Plausible, без западной карты).
    umami_api_key: str = ""
    umami_website_id: str = ""
    umami_base_url: str = "https://api.umami.is/v1"
    # GoatCounter: бесплатный hosted-аналитик с бесплатным API-токеном
    # (в Umami Cloud API keys доступны только на Pro).
    goatcounter_site: str = ""          # код сайта: https://<site>.goatcounter.com
    goatcounter_token: str = ""
    goatcounter_base_url: str = ""      # пусто -> https://<site>.goatcounter.com
    metrics_timeout_seconds: float = Field(default=10.0, gt=0)
    # Stripe (read-only ключ): MRR и retention. Пусто -> mrr/retention = 0.
    stripe_api_key: str = ""
    # TTL-кэш живых метрик (сек). 0 -> без кэша (cron/CLI), >0 -> веб-дашборд.
    metrics_cache_ttl_seconds: float = Field(default=0.0, ge=0)
    # --- Публикация кода в git (Фаза 3) ---
    # Пусто -> push не выполняется (проект остаётся локальным).
    # Пример: git@github.com:owner/repo.git или https://<token>@github.com/owner/repo.git
    git_remote_url: str = ""
    git_branch: str = "main"
    # true -> каждый проект пушится в свою ветку project/<project_id>.
    # Иначе все проекты делят одну ветку и перетирают друг друга.
    git_branch_per_project: bool = True
    # --- GitHub sync продукта (L90): «подключить GitHub» одной командой ---
    # Токен — `github_token` выше (нужен scope `repo`): фабрика сама заводит
    # репозиторий под продукт и пушит в него ветку `main`. Пусто -> sync честно
    # пропускается без сети.
    # Владелец/организация: пусто -> владелец токена (GET /user).
    github_owner: str = ""
    # Репозиторий продукта по умолчанию приватный: код не должен утекать.
    github_private: bool = True
    # --- Свой домен продукта (L90) ---
    # Куда фабрика пишет привязанные домены (они же — публичный адрес продукта).
    domains_path: Path = Path("data/domains.json")

    # --- Проспектинг: карты -> лиды -> письма (раздел 7.4) ---
    # true -> на этапе GROWTH ищем предприятия на картах и готовим письма.
    # Отправка всё равно требует гейта PUBLIC_COMMUNICATION (human-in-the-loop).
    outreach_enabled: bool = False
    # Категория поиска в тегах OSM: "shop=florist", "office=lawyer", "amenity=cafe".
    outreach_category: str = "shop=florist"
    # Район поиска: точка "lat,lon" (+ радиус) или город (геокодинг Nominatim).
    outreach_center: str = ""
    outreach_area: str = ""
    # Живой OSM (Overpass + Nominatim): бесплатно, без ключа. false -> mock-выборка.
    outreach_live_search: bool = False
    outreach_radius_m: int = Field(default=5000, ge=100, le=50000)
    outreach_max_leads: int = Field(default=5, ge=1, le=50)
    outreach_timeout_seconds: float = Field(default=10.0, gt=0)
    # Общий бюджет времени на все зеркала Overpass: недоступность трёх зеркал
    # не должна превращаться в «таймаут × 3». 0 -> бюджет = outreach_timeout_seconds.
    outreach_total_timeout_seconds: float = Field(default=0.0, ge=0)
    # Предохранитель от массовой рассылки: максимум отправок за один прогон.
    outreach_max_sends: int = Field(default=20, ge=1, le=500)
    # Список отказов: кому письма больше не отправляются (JSON). Проверяется
    # ДО каждой отправки и переживает перезапуск; `*@домен` глушит весь домен.
    optout_path: Path = Path("data/optout.json")
    # Общий журнал отправок (кому уже писали) — переживает перезапуск и
    # связывает проекты: два проекта не напишут одному предприятию дважды.
    outreach_sent_path: Path = Path("data/outreach_sent.json")
    # Каталог артефактов деплоя (манифесты, собранная статика) и снапшотов Notion.
    # Оба — данные потока, а не инфраструктура: при заданном tenant_id они
    # уезжают внутрь data/tenants/<slug>/ (L29), иначе чужой деплой было видно.
    deploy_dir: Path = Path("data/deploy")
    notion_snapshot_dir: Path = Path("data/notion_snapshots")
    # Троттлинг (первое, что нужно при реальной отправке, чтобы ящик не улетел
    # в спам-листы): пауза между письмами и лимиты на сутки/домен.
    # 0 -> паузы нет (dry-run и тесты); при реальной отправке ставьте 3-10 с.
    outreach_send_delay_seconds: float = Field(default=0.0, ge=0, le=600)
    # Повторно одному адресату не пишем столько дней (0 -> проверка выключена).
    outreach_cooldown_days: int = Field(default=30, ge=0, le=3650)
    # Максимум реальных писем за сутки (UTC) — общий лимит ящика.
    outreach_daily_limit: int = Field(default=40, ge=1, le=5000)
    # Максимум писем одному домену за сутки (*@shop.ru = один домен).
    outreach_domain_limit: int = Field(default=3, ge=1, le=500)
    # Обогащение контактов: если в карточке только сайт — ищем e-mail на сайте
    # (mailto: и страница контактов). Живая сеть, поэтому по умолчанию выкл.
    outreach_enrich: bool = False
    outreach_enrich_timeout_seconds: float = Field(default=8.0, gt=0)
    # Второй источник лидов — коммерческие справочники (2GIS Catalog API и
    # Yelp Fusion): там больше сайтов, телефонов и e-mail, чем в OSM. Ключи
    # бесплатные, но требуют регистрации приложения. Пусто -> источник выключен.
    outreach_twogis_api_key: str = ""
    outreach_yelp_api_key: str = ""
    # Демо под нишу лида (L66): страница под конкретное предприятие со ссылкой на
    # уже работающий продукт, которую письмо показывает вместо обещания. `false`
    # — письма уходят как раньше, без ссылки на демо.
    outreach_demo: bool = True

    # --- Промо-ролик продукта через aicon (L55) ---
    # Каталог соседнего проекта aicon (конвейер вертикальных видео под TikTok /
    # Instagram Reels / LinkedIn). Пусто -> мост молчит: ни один подпроцесс не
    # запускается, `factory promo` честно скажет, что каталог не задан.
    aicon_dir: str = ""
    # Интерпретатор aicon: у конвейера своё окружение (.venv). Пусто -> тот же,
    # которым запущена фабрика.
    aicon_python: str = ""
    # Аккаунты канала по платформам: "tiktok=@name,instagram=@name,linkedin=name".
    # Пусто -> канал заводится без аккаунтов и остаётся в aicon выключенным.
    aicon_handles: str = ""
    # Таймауты шагов моста, секунды: завести канал / собрать ролик / очередь.
    aicon_create_timeout_seconds: float = Field(default=120.0, gt=0)
    aicon_render_timeout_seconds: float = Field(default=3600.0, gt=0)
    aicon_enqueue_timeout_seconds: float = Field(default=300.0, gt=0)

    # --- Публичный инстанс: общие журналы в Postgres (L74) ---
    # URL базы, куда переезжают журналы фабрики (аккаунты, оплаты, приглашения,
    # клики, отписки, журнал отправок, продуктовые события). Пусто -> journals
    # остаются файлами в data/, ровно как до L74. Задан -> и веб, и воркер видят
    # одно состояние; при недоступной базе журнал честно отказывает (fail-closed),
    # а не утекает в локальный файл. URL содержит пароль: он не показывается
    # в /api/config и не пишется в логи.
    database_url: str = ""
    # L105: выключатель очереди забегов. Очередь включалась самим фактом
    # `FACTORY_DATABASE_URL`, но на serverless-стенде (Vercel) воркер
    # `factory worker` жить не может: забег ложился в таблицу и ждал вечного
    # воркера — клиент нажал «старт» и не получил ничего. `false` оставляет
    # базу журналов, но снимает очередь: забег поднимает поток веб-процесса,
    # как до L75. Пусто/true -> прежнее поведение (база задана = очередь есть).
    run_queue: bool = True

    # --- Провайдеры ---
    ollama: ProviderSettings = ProviderSettings()
    openrouter: ProviderSettings = ProviderSettings()
    gemini: ProviderSettings = ProviderSettings()
    claude: ProviderSettings = ProviderSettings()
    gpt: ProviderSettings = ProviderSettings()
    grok: ProviderSettings = ProviderSettings()
    deepseek: ProviderSettings = ProviderSettings()
    # Второй профиль того же вендора: reasoning-модель (deepseek-reasoner).
    deepseek_reasoner: ProviderSettings = ProviderSettings()
    kimi: ProviderSettings = ProviderSettings()
    # Универсальный OpenAI-совместимый провайдер: SiliconFlow, Moonshot,
    # DashScope (Qwen), Zhipu, MiniMax, локальные шлюзы. Задаётся только URL/ключ/модель.
    custom: ProviderSettings = ProviderSettings()

    # --- Notion / Telegram ---
    notion: dict = Field(default_factory=dict)
    telegram: dict = Field(default_factory=dict)

    @field_validator(
        "workdir_root", "gates_dir", "checkpoint_db_path", "optout_path",
        "outreach_sent_path", "publish_email_accounts_path", "deploy_dir",
        "notion_snapshot_dir", "backup_dir", "clicks_path", "accounts_path",
        "referrals_path", "billing_path", "product_events_path", "run_events_path",
        "tenants_root", mode="before",
    )
    @classmethod
    def _expand(cls, v: object) -> object:
        if isinstance(v, Path):
            return v
        return os.path.expanduser(str(v)) if v else v

    @field_validator("tenant_id", mode="before")
    @classmethod
    def _validate_tenant(cls, v: object) -> str:
        """Slug тенанта: только [a-z0-9_-], иначе путь может выйти за data/tenants."""
        raw = str(v or "").strip().lower()
        if not raw:
            return ""
        if not re.fullmatch(r"[a-z0-9][a-z0-9_-]{0,63}", raw):
            raise ValueError(
                f"FACTORY_TENANT_ID={raw!r} недопустим: нужен slug [a-z0-9_-], до 64 символов"
            )
        return raw

    @model_validator(mode="after")
    def _apply_tenant_isolation(self) -> Settings:
        """Сдвинуть хранилища внутрь data/tenants/<slug>/ при заданном tenant_id.

        Идемпотентно: повторный вызов не добавляет префикс дважды.

        Раньше сдвигались только workdir/gates/чекпоинт/opt-out, а журнал
        отправок, каталог деплоя и снапшоты Notion оставались общими на процесс
        (L29): тенант видел в `/api/outreach` чужой журнал, а `data/deploy` и
        `data/notion_snapshots` вообще лежали в одном каталоге.
        """
        if not self.tenant_id:
            return self
        base = self.tenants_root / self.tenant_id
        if base not in self.workdir_root.parents and self.workdir_root != base / "projects":
            self.workdir_root = base / "projects"
        if base not in self.gates_dir.parents and self.gates_dir != base / "gates":
            self.gates_dir = base / "gates"
        db = base / "checkpoints.sqlite3"
        if base not in self.checkpoint_db_path.parents and self.checkpoint_db_path != db:
            self.checkpoint_db_path = db
        for field, name in (
            ("optout_path", "optout.json"),
            ("outreach_sent_path", "outreach_sent.json"),
            ("deploy_dir", "deploy"),
            ("notion_snapshot_dir", "notion_snapshots"),
            ("backup_dir", "backups"),
            ("clicks_path", "clicks.json"),
        ):
            target = base / name
            current = getattr(self, field)
            if base not in current.parents and current != target:
                setattr(self, field, target)
        return self

    @model_validator(mode="after")
    def _accounts_default(self) -> Settings:
        """Аккаунты сами включаются, когда ящик можно подтвердить письмом.

        Явный `FACTORY_ACCOUNTS_ENABLED` всегда главнее: true/false уважаются
        как раньше. Без него вход открывается только когда ссылка входа уходит
        письмом (`FACTORY_AUTH_EMAIL_LINK=true` + настроенная почта: SMTP или
        почтовый API по HTTPS, L104) — тогда чужой e-mail не даёт ключ, и
        `FACTORY_REQUIRE_API_KEY` не обнуляется. Нет почты -> аккаунты
        выключены, как и было.
        """
        if "accounts_enabled" in self.model_fields_set:
            return self
        from factory.services.mail import MailConfig

        mail_ready = MailConfig.from_settings(self).configured
        self.accounts_enabled = bool(self.auth_email_link and mail_ready)
        return self

    @model_validator(mode="after")
    def _guard_auto_approve(self) -> Settings:
        """Авто-одобрение гейтов недопустимо в prod (раздел 0: human-in-the-loop).

        Fail-fast на уровне конфигурации: ошибка обнаруживается при старте,
        а не тогда, когда владелец уже «потерял» свои гейты.
        """
        if self.auto_approve_gates and self.env == "prod" and not self.allow_auto_approve_in_prod:
            raise ValueError(
                "FACTORY_AUTO_APPROVE_GATES=true запрещено при FACTORY_ENV=prod: "
                "это отключает human-in-the-loop на обязательных гейтах. "
                "Осознанный обход — FACTORY_ALLOW_AUTO_APPROVE_IN_PROD=true."
            )
        return self

    def extra_spend_actions(self) -> list[str]:
        """FACTORY_SPEND_ACTIONS_EXTRA (CSV) -> список имён денежных действий."""
        return [a.strip() for a in self.spend_actions_extra.split(",") if a.strip()]

    def tenant_keys(self) -> dict[str, str]:
        """FACTORY_TENANT_API_KEYS ("slug:key,slug2:key2") -> {slug: key}.

        Некорректные пары (без ':', пустой slug/key) молча пропускаются:
        одна опечатка не должна ронять весь сервис.
        """
        out: dict[str, str] = {}
        for pair in self.tenant_api_keys.split(","):
            pair = pair.strip()
            if not pair or ":" not in pair:
                continue
            slug, _, key = pair.partition(":")
            slug, key = slug.strip().lower(), key.strip()
            if slug and key:
                out[slug] = key
        return out

    @property
    def tenant_auth_enabled(self) -> bool:
        return bool(self.tenant_keys())

    @property
    def factory_url(self) -> str:
        """Внешний адрес фабрики для обратных ссылок (бейдж L61, отписка).

        `FACTORY_PUBLIC_URL` — основной, `FACTORY_UNSUBSCRIBE_BASE_URL` — тот же
        адрес фабрики, заданный ради отписки в один клик: второй переменной
        владельцу заводить не нужно. Пусто — адреса нет, ссылку не строим.
        """
        url = (self.public_url or self.unsubscribe_base_url or "").strip().rstrip("/")
        return url

    def provider_names(self) -> list[str]:
        """Имена включённых провайдеров."""
        return [
            name
            for name, p in self._providers().items()
            if p.enabled and p.model
        ]

    def _providers(self) -> dict[str, ProviderSettings]:
        return {
            "ollama": self.ollama,
            "openrouter": self.openrouter,
            "gemini": self.gemini,
            "claude": self.claude,
            "gpt": self.gpt,
            "grok": self.grok,
            "deepseek": self.deepseek,
            "kimi": self.kimi,
            "custom": self.custom,
        }

    def get_provider(self, name: str) -> ProviderSettings | None:
        return self._providers().get(name)

    def ensure_dirs(self) -> None:
        self.workdir_root.mkdir(parents=True, exist_ok=True)
        self.gates_dir.mkdir(parents=True, exist_ok=True)
        self.checkpoint_db_path.parent.mkdir(parents=True, exist_ok=True)
        self.optout_path.parent.mkdir(parents=True, exist_ok=True)


@lru_cache
def get_settings() -> Settings:
    s = Settings()  # type: ignore[call-arg]
    s.ensure_dirs()
    return s


@lru_cache(maxsize=64)
def get_tenant_settings(tenant_id: str) -> Settings:
    """Настройки конкретного тенанта (Фаза 5).

    Кэш по slug: один процесс обслуживает несколько тенантов, но каждый
    получает собственные workdir_root/gates_dir/checkpoint_db_path.
    Пустой slug -> глобальные настройки (обратная совместимость).
    """
    if not tenant_id:
        return get_settings()
    s = Settings(tenant_id=tenant_id)  # type: ignore[call-arg]
    s.ensure_dirs()
    return s


def clear_settings_cache() -> None:
    """Сбросить кэш настроек (тесты, смена env на лету)."""
    get_settings.cache_clear()
    get_tenant_settings.cache_clear()
