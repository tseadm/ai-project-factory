"""Набросок продукта за секунды: суть и выгоды человеческим языком (L96).

Что было до L96: владелец нажимал «собрать», по адресу превью появлялся
черновик первого пикселя (L86) — его же собственные слова и лестница шагов.
Пользы человек не видел: страница отвечала «идея в работе», а не «вот что ты
получишь». Вау-эффект первых секунд требует другого ответа.

Здесь два слоя, и оба честные:

* **черновик (`draft_sketch`) — детерминированный, за миллисекунды, без сети.**
  Из одного текста идеи собирается суть: заголовок, для кого, три выгоды,
  три шага «как это работает» и призыв к действию. Ниша угадывается по
  ключевым словам (запись, магазин, подписка, учёт, обучение…), тип продукта —
  теми же правилами, что у планировщика (`product_kind.classify_text`).
  Это то, что видно в первые секунды: страница не пустая и не пересказывает
  идею обратно;
* **уточнение моделью (`enrich`) — опциональное и с жёстким таймаутом.**
  Модель переписывает суть и выгоды живее. Не успела за `LLM_TIMEOUT_SECONDS`
  (по умолчанию 8 с) — набросок остаётся детерминированным, а в `note`
  написано, почему. Ждать модель «сколько получится» нельзя: обещание —
  секунды, а не минуты.

Граница честности: набросок — это **обещание**, а не продукт. В нём нет
выдуманных цифр («выручка ×3»), нет чужих отзывов и нет ссылок. Он говорит
только то, что следует из слов владельца и выбранной ниши, и всегда помечен
как черновик (`first_paint`). Настоящий продукт его вытесняет.
"""

from __future__ import annotations

import hashlib
import logging
import threading
import time
from dataclasses import dataclass
from typing import Any

from pydantic import Field

from factory.domain import FactoryModel
from factory.domain.sketch import MAX_BENEFITS, Benefit, Sketch
from factory.services import product_kind
from factory.services.first_paint import DEFAULT_TITLE, TITLE_LIMIT, headline

logger = logging.getLogger("factory.sketch")

#: Сколько ждём модель, прежде чем отдать детерминированный набросок.
LLM_TIMEOUT_SECONDS = 8.0

#: Длина идеи в наброске: страница — не хранилище текста.
IDEA_LIMIT = 420

#: Длина одной фразы «одной строкой».
ONE_LINER_LIMIT = 180

#: Слова, по которым видно, что владелец пишет не по-русски — модель просим
#: отвечать на языке идеи (русский по умолчанию).
_CYRILLIC = set("абвгдеёжзийклмнопрстуфхцчшщъыьэюя")

#: Палитра акцента: цвет выбирается из идеи, а не случайно (стабильно).
ACCENTS: tuple[str, ...] = ("#4c7dff", "#0a7f4b", "#b4530a", "#7c3aed", "#0e7490")


@dataclass(frozen=True)
class _Niche:
    """Ниша в наброске: кому, какие выгоды и как это работает."""

    key: str
    signals: tuple[str, ...]
    audience: str
    benefits: tuple[tuple[str, str], ...]
    how: tuple[str, ...]
    cta: str


# Порядок важен: при равном числе совпадений побеждает более узкая ниша,
# поэтому «запись в барбершоп» не превращается в «магазин» из-за слова «услуг».
_NICHES: tuple[_Niche, ...] = (
    _Niche(
        key="booking",
        signals=("запис", "бронир", "бронь", "appointment", "booking", "барбершоп",
                 "салон", "маникюр", "парикмахер", "мастер", "预约"),
        audience="клиенты и мастера",
        benefits=(
            ("Запись без звонков",
             "Клиент сам выбирает мастера и время — администратор не отвечает на телефон"),
            ("Меньше пустых окон",
             "Напоминание о визите снижает неявки: место не простаивает"),
            ("Все записи в одном месте",
             "Календарь на день, история клиента и загрузка мастеров перед глазами"),
        ),
        how=(
            "Клиент открывает страницу и выбирает услугу",
            "Видит свободные окна и подтверждает запись",
            "Вы получаете запись, а клиент — напоминание",
        ),
        cta="Записаться",
    ),
    _Niche(
        key="shop",
        signals=("магазин", "корзин", "доставк", "товар", "shop", "store", "ecommerce",
                 "e-commerce", "маркетплейс", "прайс", "каталог", "商城", "下单"),
        audience="покупатели",
        benefits=(
            ("Заказ в три касания",
             "Каталог, корзина и оформление на одной странице — без переписки в чате"),
            ("Оплата сразу",
             "Ссылка на оплату и статус заказа: деньги приходят, а не обещаются"),
            ("Видно, что покупают",
             "Заказы складываются в список, по которому понятно, что везти"),
        ),
        how=(
            "Покупатель выбирает товар в каталоге",
            "Оформляет заказ и оплачивает",
            "Вы видите заказ и меняете его статус",
        ),
        cta="Сделать заказ",
    ),
    _Niche(
        key="subscription",
        signals=("подписк", "subscription", "абонемент", "тариф", "рассрочк", "ежемесячн",
                 "会员", "订阅"),
        audience="подписчики",
        benefits=(
            ("Деньги приходят сами",
             "Подписка списывается по расписанию — напоминать об оплате не нужно"),
            ("Клиент остаётся дольше",
             "Понятная подписка удерживает лучше разовой продажи"),
            ("Понятно, кто платит",
             "Список активных подписок и отвалившихся — как на ладони"),
        ),
        how=(
            "Клиент выбирает тариф",
            "Оформляет подписку и оплачивает первый период",
            "Списания идут сами, вы видите, у кого подписка жива",
        ),
        cta="Оформить подписку",
    ),
    _Niche(
        key="finance",
        signals=("учёт", "учет", "бухгалтер", "расход", "доход", "финанс", "счёт", "счет",
                 "invoice", "accounting", "бюджет", "记账", "报表", "对账"),
        audience="те, кто ведёт деньги",
        benefits=(
            ("Видно, куда уходят деньги",
             "Расходы и доходы сводятся в одну таблицу без Excel и блокнота"),
            ("Отчёт за минуту",
             "Итоги по категориям и периоду считаются сами"),
            ("Ничего не теряется",
             "Каждая запись сохраняется и находится поиском"),
        ),
        how=(
            "Добавляете операцию в пару полей",
            "Смотрите сводку по категориям",
            "Выгружаете отчёт за нужный период",
        ),
        cta="Начать учёт",
    ),
    _Niche(
        key="learning",
        signals=("курс", "обучен", "урок", "школ", "тренажёр", "тренажер", "экзамен",
                 "course", "learn", "study", "题库", "课程"),
        audience="ученики",
        benefits=(
            ("Учиться можно с телефона",
             "Уроки и задания открываются в браузере — ничего не нужно ставить"),
            ("Видно, где ты остановился",
             "Пройденные уроки и результат теста показывают прогресс"),
            ("Проверка сразу",
             "Ответы проверяются на месте, без ожидания преподавателя"),
        ),
        how=(
            "Выбираете урок из программы",
            "Проходите задание и получаете проверку",
            "Видите прогресс и следующий шаг",
        ),
        cta="Начать учиться",
    ),
    _Niche(
        key="events",
        signals=("мероприят", "билет", "событ", "конференц", "event", "ticket", "афиш",
                 "фестивал", "报名", "活动"),
        audience="участники",
        benefits=(
            ("Регистрация без переписки",
             "Программа, заявка и оплата билета — на одной странице"),
            ("Список участников собран",
             "Кто идёт и как с ним связаться — видно сразу"),
            ("Напоминание накануне",
             "Участник приходит, а не забывает"),
        ),
        how=(
            "Смотрите программу события",
            "Оставляете заявку и получаете билет",
            "Накануне приходит напоминание",
        ),
        cta="Зарегистрироваться",
    ),
    _Niche(
        key="hr",
        signals=("ваканс", "резюме", "найм", "наем", "соискател", "hiring", "recruit",
                 "стажировк", "招聘"),
        audience="кандидаты и нанимающий",
        benefits=(
            ("Отклик в один экран",
             "Кандидат отвечает на вопросы сразу, а не пишет письмо в никуда"),
            ("Отклики собраны",
             "Все кандидаты в одном списке — с ответами и контактами"),
            ("Понятно, где застряли",
             "Статусы показывают шаг, на котором кандидат остановился"),
        ),
        how=(
            "Кандидат читает требования",
            "Заполняет короткую форму отклика",
            "Вы видите отклик в списке и связываетесь",
        ),
        cta="Откликнуться",
    ),
    _Niche(
        key="fitness",
        signals=("фитнес", "тренировк", "спорт", "здоров", "питани", "диет", "fitness",
                 "workout", "бег", "健身"),
        audience="те, кто следит за формой",
        benefits=(
            ("План под вашу цель",
             "Программа и нагрузка подбираются под уровень, а не «как у всех»"),
            ("Прогресс виден в цифрах",
             "Тренировки и замеры складываются в понятный график"),
            ("Неделя не проваливается",
             "Напоминание возвращает к плану после пропуска"),
        ),
        how=(
            "Отмечаете цель и уровень",
            "Проходите тренировки по плану",
            "Смотрите прогресс за неделю",
        ),
        cta="Начать тренироваться",
    ),
    _Niche(
        key="food",
        signals=("кофе", "кафе", "ресторан", "меню", "пицц", "суши", "coffee", "cafe",
                 "restaurant", "food", "点餐", "外卖"),
        audience="гости",
        benefits=(
            ("Меню с заказом сразу",
             "Гость выбирает блюдо и оформляет заказ без ожидания официанта"),
            ("Заказы не теряются",
             "Каждый заказ приходит одним списком с составом"),
            ("Видно, что берут чаще",
             "Меню и закупка опираются на настоящие заказы"),
        ),
        how=(
            "Открываете меню",
            "Выбираете блюда и отправляете заказ",
            "Заказ приходит на кухню, гость видит статус",
        ),
        cta="Выбрать блюдо",
    ),
    _Niche(
        key="crm",
        signals=("crm", "лид", "воронк", "сделк", "заявк", "клиент", "менеджер", "продаж",
                 "客户", "线索"),
        audience="отдел продаж",
        benefits=(
            ("Заявки не теряются",
             "Каждая заявка попадает в список с контактом и датой"),
            ("Понятно, что дальше",
             "Статус сделки показывает, кому звонить сегодня"),
            ("Руководитель видит картину",
             "Воронка и активность менеджеров — на одном экране"),
        ),
        how=(
            "Заявка приходит с сайта или формы",
            "Менеджер берёт её в работу и меняет статус",
            "Вы видите воронку и узкое место",
        ),
        cta="Оставить заявку",
    ),
    _Niche(
        key="content",
        signals=("блог", "стать", "статьи", "новост", "blog", "article", "публикац",
                 "рассылк", "文章"),
        audience="читатели",
        benefits=(
            ("Тексты в одном месте",
             "Материалы выходят по расписанию, без ручной вёрстки"),
            ("Видно, что читают",
             "Просмотры показывают, какие темы заходят"),
            ("Ссылку легко передать",
             "Каждая статья — отдельная страница со своей карточкой"),
        ),
        how=(
            "Пишете материал в редакторе",
            "Публикуете — страница появляется по ссылке",
            "Смотрите, что читают",
        ),
        cta="Читать",
    ),
)

# Ниша по умолчанию: слов идеи не хватило на конкретную отрасль. Выгоды
# остаются правдой для любой страницы-обещания, а не выдумкой про отрасль.
_FALLBACK = _Niche(
    key="general",
    signals=(),
    audience="ваши клиенты",
    benefits=(
        ("Понятно с первого экрана",
         "Человек сразу видит, что это и зачем ему — без инструкции и звонка"),
        ("Заявка в один шаг",
         "Форма, контакт и подтверждение — на одной странице"),
        ("Видно, что происходит",
         "Заявки и переходы считаются, поэтому понятно, что улучшать"),
    ),
    how=(
        "Человек читает первый экран и понимает выгоду",
        "Оставляет заявку в форме",
        "Вы получаете заявку и отвечаете",
    ),
    cta="Оставить заявку",
)

# Тип продукта человеческими словами: для сути, а не для планировщика.
_KIND_RU: dict[str, str] = {
    product_kind.LANDING: "одна страница, которая объясняет продукт и собирает заявки",
    product_kind.APP: "веб-приложение с входом, данными и личным кабинетом",
    product_kind.MOBILE: "мобильное приложение для телефона",
}


# --------------------------------------------------------------------- утилиты


def _clean(text: str) -> str:
    """Идея в одну строку с одиночными пробелами."""
    return " ".join(str(text or "").split())


def _clip(text: str, limit: int) -> str:
    """Обрезать по границе слова, добавив многоточие."""
    clean = _clean(text)
    if len(clean) <= limit:
        return clean
    cut = clean[:limit].rsplit(" ", 1)[0].rstrip(" ,;:—-")
    return (cut or clean[:limit]) + "…"


def _accent(idea: str) -> str:
    """Цвет наброска из идеи: одинаковый для одной идеи, разный у разных."""
    digest = hashlib.sha256(_clean(idea).lower().encode("utf-8")).digest()
    return ACCENTS[digest[0] % len(ACCENTS)]


def _is_russian(text: str) -> bool:
    """Есть ли в тексте кириллица (иначе просим модель ответить на языке идеи)."""
    lowered = text.lower()
    letters = [ch for ch in lowered if ch.isalpha()]
    if not letters:
        return True
    cyr = sum(1 for ch in letters if ch in _CYRILLIC)
    return cyr * 2 >= len(letters)


def niche_of(idea: str) -> _Niche:
    """Ниша наброска по словам идеи: побеждает ниша с большим числом сигналов."""
    lowered = _clean(idea).lower()
    best = _FALLBACK
    best_score = 0
    for niche in _NICHES:
        score = sum(1 for signal in niche.signals if signal in lowered)
        if score > best_score:
            best, best_score = niche, score
    return best


# ------------------------------------------------------------------- черновик


def draft_sketch(idea: str, *, title: str = "") -> Sketch:
    """Набросок за миллисекунды: суть, выгоды, шаги и призыв (L96).

    Детерминированно: никакой сети и никакой модели. Один и тот же текст идеи
    всегда даёт один и тот же набросок — это важно и для тестов, и для того,
    чтобы страница в первые секунды не мигала разными формулировками.
    """
    started = time.perf_counter()
    clean = _clean(idea)
    name = (title or "").strip()
    # Заголовок из идеи уже обрезан по словам (`headline`) — второй раз не режем,
    # иначе многоточие съело бы последнее слово.
    name = _clip(name, TITLE_LIMIT + 1) if name else (headline(clean) or DEFAULT_TITLE)
    niche = niche_of(clean)
    kind = product_kind.classify_text(clean).kind
    kind_phrase = _KIND_RU.get(kind, _KIND_RU[product_kind.LANDING])
    benefits = [Benefit(title=b_title, detail=b_detail) for b_title, b_detail in niche.benefits]
    essence = (
        f"Что это: {kind_phrase}. Для кого: {niche.audience}. "
        f"Что получает человек: {benefits[0].title.lower()}"
        + (f"; {benefits[1].title.lower()}." if len(benefits) > 1 else ".")
    )
    one_liner = _clip(clean, ONE_LINER_LIMIT) or f"{name} — {kind_phrase}"
    elapsed_ms = max(0, int((time.perf_counter() - started) * 1000))
    return Sketch(
        idea=_clip(clean, IDEA_LIMIT),
        title=name,
        kind=kind,
        one_liner=one_liner,
        essence=_clip(essence, 600),
        audience=niche.audience,
        benefits=benefits[:MAX_BENEFITS],
        how=[_clip(step, 160) for step in niche.how],
        cta=niche.cta,
        accent=_accent(clean),
        source="draft",
        elapsed_ms=elapsed_ms,
        note="",
    )


# --------------------------------------------------- уточнение моделью (опция)


class LlmSketch(FactoryModel):
    """Схема ответа модели: только то, что она вправе переписать."""

    one_liner: str = Field(default="", max_length=240)
    essence: str = Field(default="", max_length=600)
    audience: str = Field(default="", max_length=160)
    benefits: list[Benefit] = Field(default_factory=list)
    how: list[str] = Field(default_factory=list, max_length=6)
    cta: str = Field(default="", max_length=120)


def _prompt_for(sketch: Sketch) -> str:
    """Задание модели: объяснить выгоду человеку, а не пересказать идею."""
    language = (
        "Пиши по-русски."
        if _is_russian(sketch.idea)
        else "Пиши на языке идеи (если идея по-китайски — по-китайски)."
    )
    return (
        f"Идея продукта: «{sketch.idea}».\n"
        f"Заголовок: «{sketch.title}». Тип: {sketch.kind}.\n\n"
        "Напиши набросок для человека, который не программист: что это, кому и какая "
        "от этого выгода. Без жаргона, без выдуманных цифр, отзывов и обещаний, "
        "которых нет в идее.\n"
        "- one_liner: одна фраза, что это, до 120 знаков;\n"
        "- essence: 2-3 предложения — что это и что получает человек;\n"
        "- audience: кому это нужно (кто эти люди), до 120 знаков;\n"
        "- benefits: 3 выгоды, у каждой title (до 60 знаков) и detail (до 200 знаков) — "
        "что человек получит, а не как это устроено;\n"
        "- how: 3 шага «как это работает», по одному короткому предложению;\n"
        "- cta: надпись на кнопке, 1-3 слова.\n"
        f"{language}"
    )


def _ask_model(
    llm: Any,
    prompt: str,
    *,
    timeout_seconds: float,
    provider: str | None,
) -> tuple[LlmSketch | None, str]:
    """Спросить модель в отдельном потоке и не ждать дольше таймаута.

    Поток демонстративный (`daemon=True`): если модель зависла, процесс не
    держит её ответ — набросок уже отдан человеку. Исключение модели наружу не
    выходит текстом (в нём бывают ключи и адреса) — только имя класса.
    """
    box: list[Any] = []

    def _work() -> None:
        try:
            box.append(
                llm.complete_json(
                    prompt,
                    schema=LlmSketch,
                    provider=provider,
                    temperature=0.4,
                    max_retries=0,
                )
            )
        except Exception as exc:  # noqa: BLE001 — любая беда модели = черновик
            box.append(exc)

    thread = threading.Thread(target=_work, name="factory-sketch-llm", daemon=True)
    thread.start()
    thread.join(max(0.001, float(timeout_seconds)))
    if thread.is_alive():
        return None, f"модель не ответила за {timeout_seconds:g} с — набросок черновой"
    if not box:
        return None, "модель ничего не вернула — набросок черновой"
    answer = box[0]
    if isinstance(answer, BaseException):
        return None, f"модель не смогла ({type(answer).__name__}) — набросок черновой"
    if not isinstance(answer, LlmSketch):
        return None, "модель вернула не тот ответ — набросок черновой"
    return answer, ""


def enrich(
    sketch: Sketch,
    llm: Any,
    *,
    timeout_seconds: float = LLM_TIMEOUT_SECONDS,
    provider: str | None = None,
) -> Sketch:
    """Уточнить набросок моделью; не успела — вернуть черновик с причиной.

    Поля, которые модель не заполнила (или заполнила пустым), остаются из
    детерминированного черновика: страница не должна худеть от капризов модели.
    """
    started = time.perf_counter()
    answer, note = _ask_model(
        llm, _prompt_for(sketch), timeout_seconds=timeout_seconds, provider=provider
    )
    elapsed_ms = sketch.elapsed_ms + max(0, int((time.perf_counter() - started) * 1000))
    if answer is None:
        logger.info("Набросок остался черновым: %s", note)
        return sketch.model_copy(update={"note": note, "elapsed_ms": elapsed_ms})
    benefits = [
        item for item in answer.benefits if _clean(item.title) or _clean(item.detail)
    ]
    how = [_clip(step, 160) for step in answer.how if _clean(step)]
    if not (benefits or _clean(answer.essence) or _clean(answer.one_liner)):
        # Модель ответила пустым (или не по схеме): называть это уточнением нельзя.
        logger.info("Набросок остался черновым: модель не сказала ничего нового")
        return sketch.model_copy(
            update={
                "note": "модель не сказала ничего нового — набросок черновой",
                "elapsed_ms": elapsed_ms,
            }
        )
    update: dict[str, Any] = {
        "one_liner": _clip(answer.one_liner, ONE_LINER_LIMIT) or sketch.one_liner,
        "essence": _clip(answer.essence, 600) or sketch.essence,
        "audience": _clip(answer.audience, 160) or sketch.audience,
        "benefits": benefits[:MAX_BENEFITS] or sketch.benefits,
        "how": how or sketch.how,
        "cta": _clip(answer.cta, 120) or sketch.cta,
        "source": "llm",
        "elapsed_ms": elapsed_ms,
        "note": "",
    }
    return sketch.model_copy(update=update)


def sketch_of(
    idea: str,
    *,
    title: str = "",
    llm: Any = None,
    timeout_seconds: float = LLM_TIMEOUT_SECONDS,
    provider: str | None = None,
) -> Sketch:
    """Набросок идеи: черновик сразу, уточнение моделью — если она есть и успела."""
    base = draft_sketch(idea, title=title)
    if llm is None:
        return base
    return enrich(base, llm, timeout_seconds=timeout_seconds, provider=provider)
