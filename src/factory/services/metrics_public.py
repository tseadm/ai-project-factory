"""Публичная страница продуктовых метрик (L79, L91) — «числа фабрики наружу».

L73 честно измеряет TTFV, win rate, retention, себестоимость и оплату, но
снимок видит только владелец: `/api/product/metrics` закрыт API-ключом, а
`factory product-metrics` печатает в консоль. Продавать «мы быстрее всех»
нечем, если числа лежат в чужом терминале: нужна страница, которую можно
показать, и методика, по которой любой пересчитает те же числа.

L91 добавил к этому то, чем фабрику и продают: **первый пиксель** (`first_paint`
из L86 — черновик превью за секунды, а не через минуты забега), **воронку до
публикации** (старт → превью → свет на одной когорте проектов), **сводку одной
строкой** и готовые ссылки «рассказать числами»: страницу можно не только
открыть, но и переслать.

Здесь **только чтение снимка L73** (`product_metrics.snapshot`): ни LLM, ни
сети, ни секретов, ни внутренних путей. Наружу уходит ровно то, что и на
странице: числа, дата снимка, методика и честные границы. Где данных нет —
написано «данных нет», а не «0 %»: пустой журнал не означает, что никто не
вернулся.

Что **не** публикуется и почему:

* `events.path` — путь к журналу на диске фабрики (внутреннее);
* `payment.revenue_cents`, `payment.payments`, `payment.credits`,
  `payment.accounts`, `payment.payers` — деньги и размеры владельца: наружу
  идёт только доля аккаунтов, которые заплатили;
* `cost.total_usd` — абсолютный расход (остаётся средний на забег и релиз);
* `win_rate.orphan_releases`, `cost.unpriced_requests` — служебные счётчики
  (их смысл на странице передан словами: «сумма снизу»);
* `funnel.previewed` / `funnel.released` — счётчики проектов: наружу идут
  только доли воронки и число забегов со стартом.
"""

from __future__ import annotations

import html
from typing import Any

from factory.services import product_metrics, share
from factory.services.gallery import public_footer, public_page
from factory.services.showcase import BADGE

# Публичный адрес страницы: он же `canonical` и адрес в `sitemap.xml`.
PUBLIC_PATH = "/metrics"

# Как считаем: методика словами. Она и есть то, чем страница отличается от
# рекламного «быстрее всех» — числа можно пересчитать самому.
METHOD: tuple[str, ...] = (
    "TTFV — секунды от запуска забега до готового живого превью "
    "(события `run_started` → `preview_ready`), а не от регистрации: это время "
    "до первой пользы. Считаем медиану, p90 и максимум.",
    "Первый пиксель — секунды от нажатия «Start» до черновика превью "
    "(`first_paint`, L86): столько человек ждёт, пока на экране появится хоть "
    "что-то его собственное. Это не TTFV: превью может ещё достраиваться.",
    "Win rate — доля забегов, дошедших до публикации (`release_node`), среди "
    "забегов с записанным стартом. Релизы без старта в знаменатель не "
    "добавляются: числитель и знаменатель про одно и то же.",
    "Воронка до публикации — те же забеги по ступеням: старт → превью (готовый "
    "превью или хотя бы первый пиксель) → выход в свет. Отдельно считаем долю "
    "дошедших до публикации среди тех, кто уже увидел превью.",
    "Retention 7/30 — доля аккаунтов, которым уже исполнилось 7 (30) дней, "
    "вернувшихся на N-й день или позже. Активность — забег, платёж или вход в "
    "кабинет. Аккаунты младше N дней в когорту не попадают.",
    "Себестоимость — расход LLM по прайсу моделей: средний на забег и на релиз. "
    "Если цена модели неизвестна, сумма считается снизу и об этом сказано.",
    "Оплата — доля аккаунтов, у которых есть платёж в журнале оплат фабрики.",
)

# Честные границы: то, что читатель должен знать, чтобы не понять числа
# сильнее, чем они есть.
LIMITS: tuple[str, ...] = (
    "Снимок собран {generated_at}; страница считается при каждом запросе и не "
    "кэшируется: числа меняются вместе с журналом.",
    "Метрики считаются по всей фабрике, а не по одному владельцу: это числа "
    "инстанса, на котором открыта страница.",
    "Где данных нет, там написано «данных нет», а не «0 %»: пустой журнал — "
    "неизвестность, а не провал.",
    "Retention — когорта по возрасту аккаунта: младшие не «провал», а "
    "неизвестность, и в знаменатель не идут.",
    "Ступени воронки считаются по разным проектам с записанным стартом: "
    "забеги из CLI, у которых старта нет, в воронку не попадают.",
    "Наружу не уходят выручка, число платежей и аккаунтов, абсолютный расход и "
    "пути к журналам на диске фабрики — только доли и средние.",
)


def _e(value: Any) -> str:
    """Экранировать значение для HTML: страница публичная, текст в ней внешний."""
    return html.escape(str(value or ""), quote=True)


def _int(value: Any) -> int:
    """Неотрицательное целое из чего угодно: битый снимок не повод падать."""
    try:
        return max(0, int(value))
    except (TypeError, ValueError):
        return 0


def _trim(value: Any, digits: int = 1) -> str:
    """Число без хвостовых нулей: `6.0` → `6`, `6.25` → `6.2`."""
    try:
        text = f"{float(value):.{digits}f}"
    except (TypeError, ValueError):
        return "—"
    if "." in text:
        text = text.rstrip("0").rstrip(".")
    return text or "0"


def _pct(rate: Any) -> str:
    """Доля словами процентов. Неизвестная доля — прочерк, а не ноль."""
    if rate is None:
        return "—"
    try:
        return f"{_trim(float(rate) * 100)}%"
    except (TypeError, ValueError):
        return "—"


def _usd(value: Any) -> str:
    """Деньги в долларах: мелкие суммы не превращаются в `$0.00`."""
    if value is None:
        return "—"
    return f"${_trim(value, 4)}"


def canonical_url(base_url: str = "") -> str:
    """Канонический адрес страницы метрик: `{база}/metrics` (без базы — пусто)."""
    base = str(base_url or "").rstrip("/")
    return f"{base}{PUBLIC_PATH}" if base else ""


# ------------------------------------------------------------------ снимок


def _public_duration(block: dict[str, Any]) -> dict[str, Any]:
    """Длительность в секундах: медиана, p90, максимум и число замеров."""
    return {
        "available": bool(block.get("available")),
        "runs": _int(block.get("runs")),
        "median_s": block.get("median_s"),
        "p90_s": block.get("p90_s"),
        "max_s": block.get("max_s"),
    }


def _public_ttfv(block: dict[str, Any]) -> dict[str, Any]:
    return _public_duration(block)


def _public_first_paint(block: dict[str, Any]) -> dict[str, Any]:
    return _public_duration(block)


def _public_win_rate(block: dict[str, Any]) -> dict[str, Any]:
    return {
        "available": bool(block.get("available")),
        "runs": _int(block.get("runs")),
        "released": _int(block.get("released")),
        "rate": block.get("rate"),
    }


def _public_funnel(block: dict[str, Any]) -> dict[str, Any]:
    return {
        "available": bool(block.get("available")),
        "started": _int(block.get("started")),
        "preview_rate": block.get("preview_rate"),
        "publish_rate": block.get("publish_rate"),
        "publish_of_preview": block.get("publish_of_preview"),
    }


def _public_retention(block: dict[str, Any]) -> dict[str, dict[str, Any]]:
    out: dict[str, dict[str, Any]] = {}
    for key in ("d7", "d30"):
        row = block.get(key)
        if not isinstance(row, dict):
            continue
        out[key] = {
            "available": bool(row.get("available")),
            "days": _int(row.get("days")),
            "eligible": _int(row.get("eligible")),
            "retained": _int(row.get("retained")),
            "rate": row.get("rate"),
        }
    return out


def _public_cost(block: dict[str, Any]) -> dict[str, Any]:
    return {
        "available": bool(block.get("available")),
        "runs": _int(block.get("runs")),
        "avg_usd": block.get("avg_usd"),
        "avg_per_release_usd": block.get("avg_per_release_usd"),
        "released": _int(block.get("released")),
        # Неизвестная цена модели — сумма снизу, и об этом надо сказать вслух.
        "known": bool(block.get("known", True)),
    }


def _public_payment(block: dict[str, Any]) -> dict[str, Any]:
    return {
        "available": bool(block.get("available")),
        "rate": block.get("rate"),
    }


def _seconds(block: dict[str, Any]) -> str:
    """Медиана секунд словами: «6 с» или честное «данных нет»."""
    if not block.get("available"):
        return "данных нет"
    return f"{_trim(block.get('median_s'))} с"


def _published_share(pub: dict[str, Any]) -> str:
    """Доля дошедших до публикации словами: процент, а не «данных нет» наугад.

    Воронка — основной источник (L91). Если снимок старый и воронки в нём нет
    вовсе, берём win rate: он про то же самое, только без ступени превью.
    """
    funnel = pub.get("funnel") or {}
    if funnel.get("available"):
        return _pct(funnel.get("publish_rate"))
    win = pub.get("win_rate") or {}
    if not win.get("available") or win.get("rate") is None:
        return "данных нет"
    return _pct(win.get("rate"))


def summary_line(pub: dict[str, Any]) -> str:
    """Сводка одной строкой для маркетинга: чем фабрика и продаётся.

    Три числа и ничего лишнего: сколько ждать первого превью, сколько — первого
    пикселя и какая доля забегов доезжает до публикации. Где данных нет, там
    «данных нет», а не выдуманный рекорд.
    """
    data = pub or {}
    return " · ".join(
        (
            f"TTFV {_seconds(data.get('ttfv') or {})}",
            f"первый пиксель {_seconds(data.get('first_paint') or {})}",
            f"до публикации {_published_share(data)}",
        ),
    )


def public_snapshot(snap: dict[str, Any]) -> dict[str, Any]:
    """Снимок L73 без внутреннего: доли, средние, дата — и ничего лишнего.

    Функция чистая: исходный снимок не меняется, а всё, что наружу не идёт
    (путь к журналу, выручка, число аккаунтов, абсолютный расход), отсекается
    здесь, а не «забывается» на странице.
    """
    data = snap or {}
    events = data.get("events") or {}
    out: dict[str, Any] = {
        "generated_at": str(data.get("generated_at") or ""),
        "ttfv": _public_ttfv(data.get("ttfv") or {}),
        "first_paint": _public_first_paint(data.get("first_paint") or {}),
        "win_rate": _public_win_rate(data.get("win_rate") or {}),
        "funnel": _public_funnel(data.get("funnel") or {}),
        "retention": _public_retention(data.get("retention") or {}),
        "cost": _public_cost(data.get("cost") or {}),
        "payment": _public_payment(data.get("payment") or {}),
        "events": {
            "total": _int(events.get("total")),
            "last_ts": str(events.get("last_ts") or ""),
        },
    }
    # Сводка — производное от уже отфильтрованного: считается здесь один раз,
    # чтобы JSON и страница говорили одно и то же.
    out["summary"] = summary_line(out)
    return out


# -------------------------------------------------------------------- HTML


def _ttfv_value(block: dict[str, Any]) -> str:
    if not block.get("available"):
        return "данных нет — быстрый старт ещё не показал превью"
    return (
        f"медиана {_trim(block.get('median_s'))} с, p90 {_trim(block.get('p90_s'))} с "
        f"(замеров {_int(block.get('runs'))})"
    )


def _paint_value(block: dict[str, Any]) -> str:
    if not block.get("available"):
        return "данных нет — черновик превью ещё не записан"
    return (
        f"медиана {_trim(block.get('median_s'))} с, p90 {_trim(block.get('p90_s'))} с "
        f"(замеров {_int(block.get('runs'))})"
    )


def _win_value(block: dict[str, Any]) -> str:
    if not block.get("available"):
        return "данных нет — записанных стартов ещё не было"
    return (
        f"{_int(block.get('released'))} из {_int(block.get('runs'))} забегов "
        f"({_pct(block.get('rate'))})"
    )


def _funnel_value(block: dict[str, Any]) -> str:
    if not block.get("available"):
        return "данных нет — забегов с записанным стартом ещё не было"
    text = (
        f"превью увидели {_pct(block.get('preview_rate'))} забегов, "
        f"до публикации дошли {_pct(block.get('publish_rate'))}"
    )
    if block.get("publish_of_preview") is not None:
        text += f"; среди дошедших до превью — {_pct(block.get('publish_of_preview'))}"
    return text


def _ret_value(block: dict[str, Any], days: int) -> str:
    if not block.get("available"):
        return f"данных нет — аккаунтов старше {days} дней нет"
    return (
        f"{_int(block.get('retained'))} из {_int(block.get('eligible'))} "
        f"({_pct(block.get('rate'))})"
    )


def _cost_value(block: dict[str, Any]) -> str:
    if not block.get("available"):
        return "данных нет — расхода LLM ещё нет"
    text = (
        f"средний {_usd(block.get('avg_usd'))} на забег "
        f"({_int(block.get('runs'))} забегов)"
    )
    if block.get("avg_per_release_usd") is not None:
        text += (
            f"; {_usd(block.get('avg_per_release_usd'))} на релиз "
            f"({_int(block.get('released'))} релизов с расходом)"
        )
    if not block.get("known", True):
        text += "; сумма снизу — у части вызовов неизвестна цена модели"
    return text


def _pay_value(block: dict[str, Any]) -> str:
    if not block.get("available") or block.get("rate") is None:
        return "данных нет — платежей ещё не было"
    return f"{_pct(block.get('rate'))} аккаунтов заплатили"


def rows(pub: dict[str, Any]) -> list[tuple[str, str, str]]:
    """Строки таблицы: метрика — значение — как считаем."""
    ttfv_block = pub.get("ttfv") or {}
    paint = pub.get("first_paint") or {}
    win = pub.get("win_rate") or {}
    funnel = pub.get("funnel") or {}
    ret = pub.get("retention") or {}
    cost = pub.get("cost") or {}
    pay = pub.get("payment") or {}
    return [
        (
            "TTFV — время до первого превью",
            _ttfv_value(ttfv_block),
            "Секунды от запуска забега до готового живого превью: медиана, p90 и "
            "максимум по замерам быстрого старта.",
        ),
        (
            "Первый пиксель — черновик превью",
            _paint_value(paint),
            "Секунды от нажатия «Start» до черновика превью: человек уже видит свой "
            "продукт, пока забег достраивается.",
        ),
        (
            "Win rate — доля дошедших до публикации",
            _win_value(win),
            "Забеги, дошедшие до выхода в свет, среди забегов с записанным стартом. "
            "Релизы без старта в знаменатель не идут.",
        ),
        (
            "Воронка: забег → превью → публикация",
            _funnel_value(funnel),
            "Те же забеги по ступеням: старт, превью (готовый или хотя бы первый "
            "пиксель), выход в свет. Доли считаются по разным проектам.",
        ),
        (
            "Retention D7",
            _ret_value(ret.get("d7") or {}, 7),
            "Доля аккаунтов старше 7 дней, вернувшихся на 7-й день или позже: "
            "забег, платёж или вход в кабинет.",
        ),
        (
            "Retention D30",
            _ret_value(ret.get("d30") or {}, 30),
            "То же для 30 дней. Аккаунты младше 30 дней в когорту не попадают.",
        ),
        (
            "Себестоимость забега",
            _cost_value(cost),
            "Расход LLM по прайсу моделей: средний на забег и на релиз. "
            "Неизвестная цена модели — сумма снизу.",
        ),
        (
            "Оплата",
            _pay_value(pay),
            "Доля аккаунтов, у которых есть платёж в журнале оплат фабрики.",
        ),
    ]


def share_links(
    pub: dict[str, Any], *, base_url: str = "",
) -> tuple[tuple[str, str], ...]:
    """Ссылки «рассказать числами»: та же четвёрка площадок, что у L88.

    Ведём на канонический адрес страницы. Без публичного адреса ссылок нет:
    делиться `http://localhost/metrics` некуда, а выдумывать адрес нельзя.
    """
    url = canonical_url(base_url)
    if not url:
        return ()
    return share.channel_links("", base_url, url, f"Числа фабрики: {summary_line(pub)}")


def render(pub: dict[str, Any], *, base_url: str = "") -> str:
    """HTML страницы «Числа фабрики» из публичного снимка (без скриптов)."""
    data = pub or {}
    events = data.get("events") or {}
    generated = str(data.get("generated_at") or "")
    body = [
        f'    <p class="badge">{BADGE}</p>',
        "    <h1>Числа фабрики</h1>",
        '    <p class="lead">Не «мы быстрее всех», а снимок и методика: ниже — те же '
        "числа, что измеряет продуктовая метрика фабрики, с честным «данных нет» "
        "там, где их пока нет. Любой может пересчитать их по методике.</p>",
        f'    <p class="meta">{_e(summary_line(data))}.</p>',
        "    <table>",
        "      <tr><th>Метрика</th><th>Значение</th><th>Как считаем</th></tr>",
    ]
    for name, value, how in rows(data):
        body.append(
            f"      <tr><td>{_e(name)}</td><td>{_e(value)}</td><td>{_e(how)}</td></tr>"
        )
    body.append("    </table>")
    tail = f"Событий в журнале: {_int(events.get('total'))}"
    if events.get("last_ts"):
        tail += f", последнее — {events.get('last_ts')}"
    body.append(f'    <p class="meta">{_e(tail)}.</p>')
    body.append("    <h2>Как считаем</h2>")
    body.append('    <ul class="facts">')
    body.extend(f"      <li>{_e(line)}</li>" for line in METHOD)
    body.append("    </ul>")
    body.append("    <h2>Честные границы</h2>")
    body.append('    <ul class="facts">')
    body.extend(
        f"      <li>{_e(line.format(generated_at=generated or '—'))}</li>"
        for line in LIMITS
    )
    body.append("    </ul>")
    links = share_links(data, base_url=base_url)
    if links:
        body.append("    <h2>Рассказать числами</h2>")
        body.append('    <ul class="facts">')
        for platform, href in links:
            name = share.PLATFORM_NAMES.get(platform, platform)
            body.append(f'      <li><a href="{_e(href)}">{_e(name)}</a></li>')
        body.append("    </ul>")
    body.extend(public_footer(with_metrics=False))
    return public_page(
        title=f"Числа фабрики — {BADGE}",
        description="TTFV, первый пиксель, доля дошедших до публикации, retention, "
        "себестоимость и оплата: снимок продуктовых метрик фабрики и методика расчёта.",
        body=body,
        canonical=canonical_url(base_url),
    )


def page(settings: Any, *, base_url: str = "") -> str:
    """Собрать страницу прямо из настроек: снимок L73 → публичный снимок → HTML."""
    return render(public_snapshot(product_metrics.snapshot(settings)), base_url=base_url)
