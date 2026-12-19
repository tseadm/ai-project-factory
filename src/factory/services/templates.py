"""Шаблоны писем по категориям предприятий (раздел 7.4).

Раньше на все случаи был один текст: «Мы делаем {продукт}. Если актуально —
ответьте». Цветочной лавке и стоматологии нужно разное письмо, иначе первое
же предложение читается как спам.

Здесь — **детерминированные** заготовки (без LLM): категория предприятия
(`Lead.category`, тег OSM вида `shop=florist` или алиас Yelp) выбирает шаблон
с темой, вступлением, доводом и призывом. Шаблон используется дважды:

* как рамка для LLM — модель получает готовый каркас и подставляет детали
  карточки, а не выдумывает структуру письма;
* как фолбэк — если LLM недоступен, письмо всё равно осмысленное и
  человеческое, а не «предложение для {название}».

Инварианты те же, что и раньше: без выдуманных фактов (только карточка),
обязательные строка об отписке и раскрытие ИИ добавляются в
[`Prospector.send()`], тема ≤ 120 символов, тело ≤ 1200.
"""

from __future__ import annotations

import re
from dataclasses import dataclass

DEFAULT_TEMPLATE_KEY = "default"

# Алиасы: один и тот же бизнес в OSM и в справочниках называется по-разному.
_CATEGORY_ALIASES: dict[str, str] = {
    "shop=florist": "florist",
    "shop=flowers": "florist",
    "florists": "florist",
    "amenity=cafe": "cafe",
    "amenity=restaurant": "cafe",
    "cafe": "cafe",
    "coffee": "cafe",
    "restaurant": "cafe",
    "shop=bakery": "bakery",
    "bakery": "bakery",
    "shop=hairdresser": "beauty",
    "shop=beauty": "beauty",
    "beauty": "beauty",
    "beautysvc": "beauty",
    "hair_salons": "beauty",
    "shop=car_repair": "auto",
    "shop=car": "auto",
    "automotive": "auto",
    "shop=clothes": "retail",
    "shop=shoes": "retail",
    "shop=gift": "retail",
    "shop=jewelry": "retail",
    "shop": "retail",
    "office=lawyer": "services",
    "office=accountant": "services",
    "office=real_estate": "services",
    "office": "services",
    "healthcare=dentist": "clinic",
    "amenity=dentist": "clinic",
    "amenity=clinic": "clinic",
    "amenity=doctors": "clinic",
    "health": "clinic",
    "dentists": "clinic",
    "shop=fitness": "fitness",
    "leisure=fitness_centre": "fitness",
    "fitness": "fitness",
    "shop=pet": "pets",
    "pet": "pets",
    "pets": "pets",
    "tourism=hotel": "hotel",
    "tourism=guest_house": "hotel",
    "hotels": "hotel",
    "craft": "craft",
    "office=it": "it",
    "shop=electronics": "it",
}


@dataclass(frozen=True)
class EmailTemplate:
    """Каркас письма для одной категории предприятий.

    Поля — шаблоны с подстановками `{name}`, `{city}`, `{product}`,
    `{description}`, `{sender}`. Текст держим коротким: холодное письмо
    читают 3-5 секунд.
    """

    key: str
    title: str          # человеческое имя категории (для логов и дашборда)
    subject: str        # тема письма
    opening: str        # первая строка — чтобы письмо не выглядело рассылкой
    pitch: str          # один довод «почему вам это может быть полезно»
    cta: str            # что просим сделать

    def render(
        self,
        *,
        name: str,
        city: str,
        product: str,
        description: str = "",
        sender: str = "",
    ) -> tuple[str, str]:
        """Собрать (тема, тело) из карточки предприятия."""
        context = {
            "name": name or "коллеги",
            "city": city or "",
            "product": product or "наш продукт",
            "description": (description or "").strip(),
            "sender": sender or "владелец продукта",
        }
        subject = _clean(self.subject.format(**context), 120)
        lines = [
            self.opening.format(**context),
            "",
            self.pitch.format(**context),
        ]
        if context["description"]:
            lines.extend(["", context["description"][:300]])
        lines.extend(["", self.cta.format(**context), "", f"— {context['sender']}"])
        body = _clean("\n".join(lines), 1200)
        return subject, body


def _clean(text: str, limit: int) -> str:
    """Убрать двойные пробелы и пустые строки, обрезать по лимиту."""
    lines = [re.sub(r"[ \t]+", " ", line).strip() for line in str(text or "").splitlines()]
    compact: list[str] = []
    for line in lines:
        if line or (compact and compact[-1]):
            compact.append(line)
    return "\n".join(compact).strip()[:limit]


TEMPLATES: dict[str, EmailTemplate] = {
    "florist": EmailTemplate(
        key="florist",
        title="Цветочный магазин",
        subject="Букеты и онлайн-заказы: {product} для «{name}»",
        opening="Здравствуйте! Мы делаем {product}.",
        pitch=(
            "Букеты покупают в моменте, и чаще всего — с телефона в мессенджере. "
            "Мы помогаем принимать такие заказы без переписок вручную: "
            "витрина, доставка и оплата онлайн."
        ),
        cta="Интересно? Ответьте на письмо — покажем, как это выглядит на вашей точке.",
    ),
    "cafe": EmailTemplate(
        key="cafe",
        title="Кафе / ресторан",
        subject="{product} — меньше ручной работы в зале «{name}»",
        opening="Здравствуйте! Пишем по делу, без рассылки.",
        pitch=(
            "У кафе и ресторанов обычно всё держится на владельце: брони, "
            "меню, отзывы, рассылка постоянным гостям. Мы собираем это в "
            "одно место, чтобы рутиной занимался сервис, а не вы."
        ),
        cta="Ответьте, если хотите посмотреть, как это работает на вашем меню.",
    ),
    "bakery": EmailTemplate(
        key="bakery",
        title="Пекарня / кондитерская",
        subject="Предзаказы на торты: {product} для «{name}»",
        opening="Здравствуйте! Мы делаем {product}.",
        pitch=(
            "Предзаказы на торты и выпечку — самое понятное, что можно "
            "автоматизировать: форма, дата, оплата, напоминание. "
            "Без звонков и потерь заявок в личных сообщениях."
        ),
        cta="Ответьте на письмо, и мы покажем пример формы предзаказа для пекарни.",
    ),
    "beauty": EmailTemplate(
        key="beauty",
        title="Салон красоты / барбершоп",
        subject="Запись без звонков: {product} для «{name}»",
        opening="Здравствуйте! Коротко о том, зачем пишем.",
        pitch=(
            "Клиенты хотят записаться в два клика, а мастер не должен "
            "отвлекаться на трубку между окрашиваниями. Онлайн-запись "
            "плюс напоминания снимают половину нагрузки с администратора."
        ),
        cta="Если актуально — ответьте, пришлём пример записи под ваш список услуг.",
    ),
    "auto": EmailTemplate(
        key="auto",
        title="Автосервис / автозапчасти",
        subject="Запись на сервис и запчасти: {product} для «{name}»",
        opening="Здравствуйте! Пишем о сервисах для автосервисов.",
        pitch=(
            "Клиент с поломкой ищет сервис в моменте и звонит туда, где "
            "понятнее. Витрина услуг с записью и понятными ценами "
            "сокращает путь от поиска до заявки."
        ),
        cta="Ответьте на письмо — покажем, как это выглядит на примере вашего сервиса.",
    ),
    "retail": EmailTemplate(
        key="retail",
        title="Магазин / розница",
        subject="Продажи помимо прилавка: {product} для «{name}»",
        opening="Здравствуйте! Мы делаем {product}.",
        pitch=(
            "У магазина на улице уже есть товар, поставщики и доверие "
            "покупателей. Не хватает витрины, которая работает круглосуточно "
            "и собирает заказы, пока магазин закрыт."
        ),
        cta="Ответьте, если хотите посмотреть, как это может выглядеть для вашего ассортимента.",
    ),
    "services": EmailTemplate(
        key="services",
        title="Услуги (юристы, бухгалтерия, недвижимость)",
        subject="Заявки вместо переписки: {product} для «{name}»",
        opening="Здравствуйте! Короткое письмо по делу.",
        pitch=(
            "В услугах клиент выбирает исполнителя по понятности: с чем "
            "пришли, что сделаете, сколько стоит. Мы помогаем показать это "
            "на сайте и собрать заявку без лишних шагов."
        ),
        cta="Ответьте — покажем пример страницы услуг с расчётом стоимости.",
    ),
    "clinic": EmailTemplate(
        key="clinic",
        title="Клиника / стоматология",
        subject="Запись к врачу без звонка: {product} для «{name}»",
        opening="Здравствуйте! Пишем коротко и по существу.",
        pitch=(
            "Пациент хочет видеть свободное время и записаться сам. "
            "Онлайн-расписание и напоминания разгружают смену "
            "администратора и уменьшают число неявок."
        ),
        cta="Ответьте на письмо, если интересно посмотреть пример записи для вашего профиля.",
    ),
    "fitness": EmailTemplate(
        key="fitness",
        title="Фитнес / студия",
        subject="Расписание и абонементы: {product} для «{name}»",
        opening="Здравствуйте! Мы делаем {product}.",
        pitch=(
            "Расписание занятий, запись и продление абонемента — самые "
            "частые вопросы в мессенджерах. Мы выносим их в сервис, "
            "который отвечает сам."
        ),
        cta="Ответьте, если хотите увидеть это на примере вашего расписания.",
    ),
    "pets": EmailTemplate(
        key="pets",
        title="Зоомагазин / ветклиника / груминг",
        subject="Запись и заказы для питомцев: {product} для «{name}»",
        opening="Здравствуйте! Небольшое письмо без рассылки.",
        pitch=(
            "У владельцев животных запросы короткие и срочные: записаться, "
            "уточнить корм, записаться на груминг. Сервис с записью и "
            "каталогом отвечает на это без звонков."
        ),
        cta="Ответьте на письмо — покажем, как это может выглядеть у вас.",
    ),
    "hotel": EmailTemplate(
        key="hotel",
        title="Гостиница / гостевой дом",
        subject="Прямые брони: {product} для «{name}»",
        opening="Здравствуйте! Пишем по делу.",
        pitch=(
            "Каждая бронь через агрегатор — комиссия. Прямое бронирование "
            "со своего сайта и напоминания о заезде оставляют маржу вам."
        ),
        cta="Ответьте, если интересно посмотреть пример формы бронирования.",
    ),
    "craft": EmailTemplate(
        key="craft",
        title="Мастерская / ремесленник",
        subject="Заказы на изделия: {product} для «{name}»",
        opening="Здравствуйте! Мы делаем {product}.",
        pitch=(
            "Изделия ручной работы продаются тогда, когда видны процесс и "
            "сроки. Витрина с примерами работ и формой заказа экономит "
            "вам переписку в директе."
        ),
        cta="Ответьте — покажем, как может выглядеть витрина с вашими работами.",
    ),
    "it": EmailTemplate(
        key="it",
        title="IT / электроника",
        subject="{product} для «{name}»: заявки без лишних шагов",
        opening="Здравствуйте! Коротко о том, почему пишем.",
        pitch=(
            "У технических услуг долгий путь до заявки: описание, цена, "
            "гарантия. Понятная страница и расчёт стоимости сокращают "
            "этот путь до одного экрана."
        ),
        cta="Ответьте на письмо, если интересно посмотреть пример.",
    ),
    DEFAULT_TEMPLATE_KEY: EmailTemplate(
        key=DEFAULT_TEMPLATE_KEY,
        title="Предприятие",
        subject="{product} — предложение для «{name}»",
        opening="Здравствуйте! Мы делаем {product}.",
        pitch=(
            "Мы помогаем небольшим предприятиям собирать заявки онлайн: "
            "без переписок вручную и без лишних сервисов."
        ),
        cta="Если актуально — ответьте на это письмо, расскажем подробнее.",
    ),
}


def template_for(category: object) -> EmailTemplate:
    """Шаблон по категории лида. Неизвестная категория -> общий."""
    raw = str(category or "").strip().lower()
    if not raw:
        return TEMPLATES[DEFAULT_TEMPLATE_KEY]
    if raw in TEMPLATES:
        return TEMPLATES[raw]
    alias = _CATEGORY_ALIASES.get(raw)
    if alias and alias in TEMPLATES:
        return TEMPLATES[alias]
    # `shop=florist`, `shop=florist;...`, `Florist` — берём как есть и по частям.
    for part in re.split(r"[;,/|]", raw):
        key = part.strip()
        if not key:
            continue
        alias = _CATEGORY_ALIASES.get(key) or _CATEGORY_ALIASES.get(key.split("=")[-1])
        if alias and alias in TEMPLATES:
            return TEMPLATES[alias]
    return TEMPLATES[DEFAULT_TEMPLATE_KEY]
