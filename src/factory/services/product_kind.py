"""Тип продукта: лендинг, веб-приложение или мобильное приложение (L48, L49).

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
# L49: третий тип продукта. Мобильному приложению нужны не `requirements.txt`
# и pytest, а `package.json`/`app.json`, экраны и jest — поэтому это отдельный
# тип, а не «приложение с оговоркой».
MOBILE = "mobile"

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

# Признаки мобильного приложения (L49). Только сильные сигналы: «экран» или
# «кнопка» бывают и у веб-приложения, поэтому они не считаются. Попадание —
# платформа (iOS/Android/App Store/Google Play), мобильный стек (Flutter,
# React Native, Expo, Kotlin, Swift), устройство (push, камера, геолокация,
# офлайн, биометрия) или навигация приложения (таб-бар, свайп).
MOBILE_SIGNALS: tuple[tuple[str, str], ...] = (
    (
        "мобильное приложение",
        r"мобильн\w+ приложен|mobile app|приложени\w+ для (?:ios|android)|"
        r"приложени\w+ под (?:ios|android)|на смартфон|для смартфон|"
        r"мобильн\w+ клиент",
    ),
    (
        "платформа",
        r"\bios\b|\bandroid\b|app store|google play|play market|testflight",
    ),
    (
        "мобильный стек",
        r"flutter|react native|expo\b|kotlin|swift\b|xamarin|ionic|capacitor|"
        r"\bdart\b|jetpack compose",
    ),
    (
        "навигация приложения",
        r"нижн\w+ навигац|таб-бар|bottom tab|свайп|жест\w+ назад|"
        r"навигац\w+ по экранам|стек экранов",
    ),
    (
        "устройство",
        r"push-уведомлен|пуш-уведомлен|камер\w+ телефона|сканер qr|"
        r"геолокац|\bgps\b|офлайн-режим|работа\w* офлайн|биометри|"
        r"face id|touch id|датчик",
    ),
    (
        "хранилище устройства",
        r"asyncstorage|mmkv|локальн\w+ хранилищ\w+ на устройстве|"
        r"sqlite на устройстве",
    ),
)

# Сколько мобильных признаков нужно для вывода «это мобильное приложение».
MOBILE_THRESHOLD = 2
# Если в идее явно сказано «лендинг», мобильных признаков нужно больше:
# «лендинг мобильного приложения» — это витрина, а не приложение.
MOBILE_THRESHOLD_IF_LANDING = 3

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
    mobile_signals: list[str] = field(default_factory=list)

    @property
    def is_app(self) -> bool:
        return self.kind == APP

    @property
    def is_mobile(self) -> bool:
        return self.kind == MOBILE

    @property
    def needs_code(self) -> bool:
        """Нужен ли продукту код приложения (а не только вёрстка витрины)."""
        return self.kind in (APP, MOBILE)

    def reason(self) -> str:
        """Короткое объяснение: какие признаки сработали."""
        if self.is_mobile:
            found = ", ".join(self.mobile_signals) or "нет"
            return f"мобильное приложение (признаки: {found})"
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
    """Классифицировать идею: мобильное приложение, приложение или лендинг."""
    return classify_text(idea_text(idea))


def classify_text(raw: str) -> ProductKind:
    """Тип продукта по свободному тексту идеи (L96: набросок до планирования).

    Набросок показывается за секунды, когда `Idea` ещё не собрана: у него на
    руках только строка владельца. Правила те же, что у `classify`, — один
    источник правды о том, что считать приложением.
    """
    text = _normalized(raw)
    if not text.strip():
        return ProductKind()
    app = [name for name, pattern in APP_SIGNALS if re.search(pattern, text)]
    landing = [name for name, pattern in LANDING_SIGNALS if re.search(pattern, text)]
    mobile = [name for name, pattern in MOBILE_SIGNALS if re.search(pattern, text)]
    mobile_threshold = MOBILE_THRESHOLD_IF_LANDING if landing else MOBILE_THRESHOLD
    threshold = APP_THRESHOLD_IF_LANDING if landing else APP_THRESHOLD
    if len(mobile) >= mobile_threshold:
        # L49: мобильное приложение — отдельный тип. Оно может быть и с
        # бэкендом, но шаблон плана, CI и тесты у него свои (jest, package.json).
        kind = MOBILE
    elif len(app) >= threshold:
        kind = APP
    else:
        kind = LANDING
    return ProductKind(
        kind=kind, app_signals=app, landing_signals=landing, mobile_signals=mobile,
    )


def detect_product_kind(idea: Idea | None) -> str:
    """`"mobile"`, `"app"` или `"landing"` — тип продукта по идее."""
    return classify(idea).kind


def is_app(idea: Idea | None) -> bool:
    """Строим веб-приложение (бэкенд, БД, API, тесты pytest), а не витрину?"""
    return classify(idea).is_app


def is_mobile(idea: Idea | None) -> bool:
    """Строим мобильное приложение (React Native/Expo, jest, package.json)?"""
    return classify(idea).is_mobile
