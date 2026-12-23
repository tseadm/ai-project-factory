"""Тип продукта: одностраничный лендинг или приложение (L48).

До L48 фабрика умела только сайты: промпт архитектора требовал «если продукт —
лендинг/SaaS, задачи должны создавать UI-файлы продукта (index.html, style.css,
app.js)», ограничивал план шестью задачами «для одностраничного лендинга», а
правила test_spec говорили только про CSS/HTML/JS. Приложения (бэкенд, база
данных, API, тесты поведения, манифест зависимостей) в этих правилах не
существовали — и фабрика их и не строила.

Ответ на вопрос «что это за продукт» должен быть ДЕТЕРМИНИРОВАННЫМ (LLM-судья
здесь не нужен и вреден: от типа зависят жёсткие требования к плану, а не
вкусовые). Признаки считаются по тексту идеи: title + description +
target_market + core_features.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field

from factory.domain.idea import Idea

APP = "app"
LANDING = "landing"

# Признаки приложения: состояние, доступ, интеграции, фоновые задачи, деньги.
# Каждая пара — (человеческое имя признака, регулярка по нормализованному тексту).
APP_SIGNALS: tuple[tuple[str, str], ...] = (
    ("api", r"\bapi\b|эндпоинт|роут\b|маршрут запрос"),
    ("бэкенд", r"бэкенд|backend|серверн|сервер\b"),
    (
        "база данных",
        r"база данных|базы данных|\bбд\b|\bsql\b|sqlite|postgres|mysql|"
        r"модель данных|таблиц[аы]\b|миграц|хранилищ",
    ),
    (
        "доступ",
        r"авториз|аутентифик|логин|вход в аккаунт|регистрац|рол[ьи]\b|"
        r"прав[ао] доступа|токен доступа|разграничен",
    ),
    (
        "интеграции",
        r"вебхук|webhook|интеграц|календар|google calendar|юkassa|эквайринг|"
        r"плат[её]жн|внешн[ие]й сервис|api-ключ",
    ),
    (
        "фоновая работа",
        r"расписани|шедулер|cron|фоновая задача|очеред[ьи] задач|"
        r"напомин|периодическ|по таймеру",
    ),
    (
        "уведомления",
        r"уведомлен|рассылк|мессенджер|чат-бот|\bбот\b|telegram|whatsapp|"
        r"сообщени[ея] клиент",
    ),
    ("платежи", r"плат[её]ж|оплат|биллинг|подписк|депозит|выручк|эквайринг"),
    (
        "данные клиента",
        r"лист ожидания|очеред[ьи] клиент|бронир|запис[ьи] клиент|"
        r"статус[ы]? запис|клиентск|\bcrm\b|база клиентов|заявк",
    ),
    ("аналитика", r"аналитик|дашборд|dashboard|отч[её]т|метрик|статистик"),
    (
        "многоарендность",
        r"многоаренд|мультиаренд|tenant|несколько салонов|сети филиал|"
        r"рабочее пространство",
    ),
    ("поиск и фильтры", r"поиск[ау]?\b|фильтр|сортировк|пагинац|каталог|реестр"),
)

# Признаки одностраничной витрины: продаётся одна страница, а не поведение.
LANDING_SIGNALS: tuple[tuple[str, str], ...] = (
    (
        "лендинг",
        r"лендинг|\blanding\b|одностраничн|промо-страниц|страница ожидания|"
        r"coming soon|витрин|портфолио",
    ),
    ("предзаказ", r"предзаказ|лист ожидания запуска|сбор заявок|цель \d+ заявок"),
)

# Сколько признаков приложения достаточно для вывода «это приложение».
APP_THRESHOLD = 2
# Явное слово «лендинг» в идее — сильный сигнал: приложению нужно много
# признаков, чтобы его перебить (иначе «Лендинг записи» станет приложением).
APP_THRESHOLD_IF_LANDING = 5

_WORD_SEP = re.compile(r"\s+")


@dataclass(frozen=True)
class ProductKind:
    """Вердикт по типу продукта с основаниями (чтобы решение было объяснимо)."""

    kind: str = LANDING
    app_signals: list[str] = field(default_factory=list)
    landing_signals: list[str] = field(default_factory=list)

    @property
    def is_app(self) -> bool:
        return self.kind == APP

    def reason(self) -> str:
        """Короткое объяснение: какие признаки сработали."""
        if self.is_app:
            found = ", ".join(self.app_signals) or "нет"
            return f"приложение (признаки: {found})"
        found = ", ".join(self.landing_signals) or "нет"
        return f"лендинг (признаки витрины: {found})"


def _normalized(text: str) -> str:
    """Текст идеи в нижнем регистре с одиночными пробелами (под регулярки)."""
    return _WORD_SEP.sub(" ", str(text or "").lower())


def idea_text(idea: Idea | None) -> str:
    """Всё, что известно об идее на этапе планирования."""
    if idea is None:
        return ""
    parts = [
        getattr(idea, "title", "") or "",
        getattr(idea, "description", "") or "",
        getattr(idea, "target_market", "") or "",
        *[str(item or "") for item in (getattr(idea, "core_features", None) or [])],
    ]
    return "\n".join(parts)


def classify(idea: Idea | None) -> ProductKind:
    """Классифицировать идею: приложение или лендинг (детерминированно)."""
    text = _normalized(idea_text(idea))
    if not text.strip():
        return ProductKind()
    app = [name for name, pattern in APP_SIGNALS if re.search(pattern, text)]
    landing = [name for name, pattern in LANDING_SIGNALS if re.search(pattern, text)]
    threshold = APP_THRESHOLD_IF_LANDING if landing else APP_THRESHOLD
    kind = APP if len(app) >= threshold else LANDING
    return ProductKind(kind=kind, app_signals=app, landing_signals=landing)


def detect_product_kind(idea: Idea | None) -> str:
    """`"app"` или `"landing"` — тип продукта по идее."""
    return classify(idea).kind


def is_app(idea: Idea | None) -> bool:
    """Строим приложение (бэкенд, БД, API, тесты поведения), а не витрину?"""
    return classify(idea).is_app
