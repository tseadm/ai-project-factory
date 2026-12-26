"""Продуктовые метрики фабрики: TTFV, retention, win rate, себестоимость, оплата (L73).

До L73 у фабрики были только инженерные метрики: латентность API
([`api_metrics.py`](api_metrics.py)) и расход LLM ([`economics.py`](economics.py)).
Они отвечают на вопрос «не сломалось ли», но не на вопрос «пользуются ли этим».
Здесь появляется журнал продуктовых событий и снимок по пяти вопросам:

* **TTFV** (time to first value) — сколько секунд от ввода идеи до живого
  превью: `run_started` → `preview_ready`, пишет `POST /api/quickstart`;
* **первый пиксель** (L86) — сколько секунд до черновика превью: забег идёт
  минутами, а слова идеи видны сразу, поэтому `first_paint` меряется отдельно
  и рядом с TTFV, а не вместо него;
* **retention 7/30** — доля аккаунтов, вернувшихся на 7-й (30-й) день или
  позже; активность — любой продуктовый забег, оплата или вход;
* **win rate** — доля забегов, дошедших до релиза в свет
  (`run_started` против `released` из `release_node`);
* **себестоимость** — расход LLM на забег и на релиз (`llm_spend.json`);
* **оплата** — доля аккаунтов, которые заплатили (`data/billing.json`).

Журнал — `data/product_events.jsonl` (`FACTORY_PRODUCT_EVENTS_PATH`), одна
строка — одно событие. Файл общий для всех тенантов, как и журналы аккаунтов
и оплат: метрики считаются по всей фабрике, а не по одному владельцу.

Честность важнее красивых нулей: где данных нет, метрика `None` с явным
`available=false` (или `None` в `rate`), а не выдуманный ноль. Битые строки
журнала пропускаются, недоступный файл читается как пустой — метрика не должна
ронять ни запрос, ни забег.
"""

from __future__ import annotations

import logging
import statistics
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from factory.services import journal
from factory.services.billing import BillingLedger
from factory.services.economics import SpendLedger

logger = logging.getLogger("factory.product_metrics")

EVENTS_FILE = "product_events.jsonl"
DEFAULT_PATH = Path("data/product_events.jsonl")
DEFAULT_ACCOUNTS_PATH = "data/accounts.json"
DEFAULT_BILLING_PATH = "data/billing.json"

# Виды событий воронки. Незнакомый вид не пишем: опечатка в имени события
# портила бы метрику молча (событие есть, а в расчёт не попадает).
RUN_STARTED = "run_started"
PREVIEW_READY = "preview_ready"
RELEASED = "released"
# L86: первый пиксель — черновик превью, который фабрика пишет сразу.
FIRST_PAINT = "first_paint"
KINDS = (RUN_STARTED, PREVIEW_READY, RELEASED, FIRST_PAINT)

# Сколько последних строк журнала читаем: файл растёт построчно, а метрике
# нужен свежий срез, а не вся история с самого начала.
MAX_EVENTS = 20000
RETENTION_DAYS = (7, 30)
MAX_ID_LENGTH = 120


def _now() -> datetime:
    return datetime.now(UTC)


def _moment(value: Any) -> datetime | None:
    """ISO-строка -> момент времени (naive считаем UTC). Мусор -> None."""
    text = str(value or "").strip()
    if not text:
        return None
    try:
        moment = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        return None
    return moment if moment.tzinfo else moment.replace(tzinfo=UTC)


def _int(value: Any, default: int = 0) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def path_of(settings: Any) -> Path:
    """Файл журнала событий из настроек (по умолчанию `data/product_events.jsonl`)."""
    raw = getattr(settings, "product_events_path", "") or DEFAULT_PATH
    return Path(raw)


@dataclass(frozen=True)
class Event:
    """Одно продуктовое событие: когда, что и у кого."""

    ts: str
    kind: str
    account: str = ""
    project_id: str = ""
    value: float = 0.0

    @property
    def moment(self) -> datetime | None:
        return _moment(self.ts)

    def as_dict(self) -> dict[str, Any]:
        return {
            "ts": self.ts,
            "kind": self.kind,
            "account": self.account,
            "project_id": self.project_id,
            "value": self.value,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> Event:
        kind = str(data.get("kind") or "")
        return cls(
            ts=str(data.get("ts") or ""),
            kind=kind if kind in KINDS else "",
            account=str(data.get("account") or "")[:64],
            project_id=str(data.get("project_id") or "")[:MAX_ID_LENGTH],
            value=float(data.get("value") or 0.0),
        )


# --------------------------------------------------------------------- запись


def record(
    settings: Any,
    kind: str,
    *,
    account: str = "",
    project_id: str = "",
    value: float = 0.0,
    moment: datetime | None = None,
) -> bool:
    """Дописать событие в журнал. `False` — не записалось (или вид неизвестен).

    Никогда не бросает: журнал метрик не должен ломать ни забег, ни вход, ни
    оплату. Битый диск — это потерянная статистика, а не отказ продукта.
    """
    if kind not in KINDS:
        logger.warning("Неизвестный вид продуктового события: %r", kind)
        return False
    row = Event(
        ts=(moment or _now()).isoformat(timespec="seconds"),
        kind=kind,
        account=str(account or "").strip().lower()[:64],
        project_id=str(project_id or "").strip()[:MAX_ID_LENGTH],
        value=round(float(value or 0.0), 3),
    )
    # L74: журнал событий — файл или Postgres (journal.py). Метрика не бросает.
    return journal.append_row(journal.PRODUCT_EVENTS, path_of(settings), row.as_dict())


def record_run_started(settings: Any, project_id: str, *, account: str = "") -> bool:
    """Забег начат: знаменатель win rate и точка отсчёта TTFV."""
    return record(settings, RUN_STARTED, account=account, project_id=project_id)


def record_preview_ready(
    settings: Any, project_id: str, seconds: float, *, account: str = "",
) -> bool:
    """Живой превью готов: `seconds` — от ввода идеи до превью (TTFV)."""
    return record(
        settings, PREVIEW_READY, account=account, project_id=project_id, value=seconds,
    )


def record_first_paint(
    settings: Any, project_id: str, seconds: float, *, account: str = "",
) -> bool:
    """Черновик превью записан (L86): `seconds` — от нажатия до первого пикселя."""
    return record(
        settings, FIRST_PAINT, account=account, project_id=project_id, value=seconds,
    )


def record_released(settings: Any, project_id: str, *, account: str = "") -> bool:
    """Продукт вышел в свет (вердикт `release_node`) — числитель win rate."""
    return record(settings, RELEASED, account=account, project_id=project_id)


def load(settings: Any, *, limit: int = MAX_EVENTS) -> list[Event]:
    """Последние события журнала. Битые строки и неизвестные виды пропускаются."""
    try:
        # L74: события — файл или Postgres (journal.py).
        rows = journal.read_rows(journal.PRODUCT_EVENTS, path_of(settings), limit)
    except journal.JournalUnavailable as exc:
        # Метрике недоступная база — это «данных нет», а не отказ страницы.
        logger.warning("Продуктовые события не прочитаны: %s", exc)
        return []
    events: list[Event] = []
    for data in rows:
        event = Event.from_dict(data)
        # Событие без времени или с незнакомым видом бесполезно: оно не попадает
        # ни в одну метрику, но заняло бы место в выборке.
        if event.kind and event.moment is not None:
            events.append(event)
    return events


# ------------------------------------------------------------------ расчёты


def _duration(kind: str, events: list[Event]) -> dict[str, Any]:
    """Медиана, p90 и максимум секунд по событиям одного вида."""
    samples = sorted(e.value for e in events if e.kind == kind and e.value > 0)
    if not samples:
        return {
            "runs": 0,
            "median_s": None,
            "p90_s": None,
            "max_s": None,
            "available": False,
        }
    p90 = samples[min(len(samples) - 1, int(len(samples) * 0.9))]
    return {
        "runs": len(samples),
        "median_s": round(float(statistics.median(samples)), 2),
        "p90_s": round(p90, 2),
        "max_s": round(samples[-1], 2),
        "available": True,
    }


def ttfv(events: list[Event]) -> dict[str, Any]:
    """Время от ввода идеи до живого превью: медиана, p90, максимум."""
    return _duration(PREVIEW_READY, events)


def first_paint(events: list[Event]) -> dict[str, Any]:
    """Время до черновика превью (L86): честный замер «сколько ждать пикселя»."""
    return _duration(FIRST_PAINT, events)


def win_rate(events: list[Event]) -> dict[str, Any]:
    """Доля забегов, дошедших до релиза в свет."""
    started = {e.project_id for e in events if e.kind == RUN_STARTED and e.project_id}
    released = {e.project_id for e in events if e.kind == RELEASED and e.project_id}
    done = started & released
    return {
        "runs": len(started),
        "released": len(done),
        # Релизы без записанного старта (например, прогоны `factory run` из CLI):
        # их не считаем — иначе знаменатель и числитель про разное.
        "orphan_releases": len(released - started),
        "rate": round(len(done) / len(started), 4) if started else None,
        "available": bool(started),
    }


def funnel(events: list[Event]) -> dict[str, Any]:
    """Воронка забега (L91): старт → превью → свет на одной когорте проектов.

    Это и есть «доля дошедших до публикации» без украшений: считаем разные
    проекты, а не события, и только те, у кого записан старт — иначе числитель
    и знаменатель про разное. Превью — это готовый превью или хотя бы первый
    пиксель черновика (L86): человек уже что-то увидел.
    """
    started = {e.project_id for e in events if e.kind == RUN_STARTED and e.project_id}
    previewed = {
        e.project_id
        for e in events
        if e.kind in (PREVIEW_READY, FIRST_PAINT) and e.project_id
    }
    released = {e.project_id for e in events if e.kind == RELEASED and e.project_id}
    with_preview = started & previewed
    in_light = started & released
    return {
        "available": bool(started),
        "started": len(started),
        "previewed": len(with_preview),
        "released": len(in_light),
        "preview_rate": round(len(with_preview) / len(started), 4) if started else None,
        "publish_rate": round(len(in_light) / len(started), 4) if started else None,
        # Из тех, кто уже увидел превью, доля дошедших до публикации: честнее
        # вопроса «сколько забегов вообще доехало», когда часть умерла раньше.
        "publish_of_preview": (
            round(len(in_light) / len(with_preview), 4) if with_preview else None
        ),
    }


def _activity_by_account(
    events: list[Event], extra: dict[str, list[datetime]] | None = None,
) -> dict[str, list[datetime]]:
    """Когда аккаунт был активен: продуктовые события плюс внешние отметки."""
    out: dict[str, list[datetime]] = {}
    for event in events:
        moment = event.moment
        if event.account and moment is not None:
            out.setdefault(event.account, []).append(moment)
    for slug, moments in (extra or {}).items():
        key = str(slug or "").strip().lower()
        if not key:
            continue
        for moment in moments:
            if moment is not None:
                out.setdefault(key, []).append(moment)
    return out


def retention(
    events: list[Event],
    accounts: list[Any],
    *,
    extra_activity: dict[str, list[datetime]] | None = None,
    now: datetime | None = None,
) -> dict[str, Any]:
    """Retention 7/30: доля аккаунтов, вернувшихся на N-й день или позже.

    Когорта честная: в знаменатель попадают только аккаунты, которым уже
    исполнилось N дней. Аккаунты младше — не «провал», а неизвестность.
    """
    moment = now or _now()
    activity = _activity_by_account(events, extra_activity)
    out: dict[str, Any] = {}
    for days in RETENTION_DAYS:
        eligible = 0
        retained = 0
        for account in accounts:
            slug = str(getattr(account, "slug", "") or "").strip().lower()
            born = _moment(getattr(account, "created_at", ""))
            if not slug or born is None:
                continue
            if moment - born < timedelta(days=days):
                continue
            eligible += 1
            edge = born + timedelta(days=days)
            if any(t >= edge for t in activity.get(slug, [])):
                retained += 1
        out[f"d{days}"] = {
            "days": days,
            "eligible": eligible,
            "retained": retained,
            "rate": round(retained / eligible, 4) if eligible else None,
            "available": bool(eligible),
        }
    return out


def cost(settings: Any, events: list[Event]) -> dict[str, Any]:
    """Себестоимость: расход LLM на забег и на релиз (`llm_spend.json`)."""
    root = Path(getattr(settings, "workdir_root", "data/projects")).parent
    spends = SpendLedger(root).all()
    by_project = {spend.project_id: spend for spend in spends}
    total = round(sum(spend.est_cost_usd for spend in spends), 6)
    unpriced = sum(spend.unpriced_requests for spend in spends)
    released = {
        e.project_id
        for e in events
        if e.kind == RELEASED and e.project_id
    }
    # Себестоимость релиза считаем только по релизам с известным расходом:
    # делить на релиз без записи в llm_spend.json — значит занизить среднее.
    priced_released = [pid for pid in released if pid in by_project]
    cost_released = round(sum(by_project[pid].est_cost_usd for pid in priced_released), 6)
    return {
        "runs": len(spends),
        "total_usd": total,
        "avg_usd": round(total / len(spends), 6) if spends else None,
        "released": len(priced_released),
        "releases_total": len(released),
        "cost_released_usd": cost_released,
        "avg_per_release_usd": (
            round(cost_released / len(priced_released), 6) if priced_released else None
        ),
        "unpriced_requests": unpriced,
        # Неизвестная цена модели — оценка СНИЗУ, и об этом надо сказать вслух.
        "known": unpriced == 0,
        "available": bool(spends),
    }


def _account_store(settings: Any) -> list[Any]:
    from factory.services.accounts import AccountStore

    raw = getattr(settings, "accounts_path", "") or DEFAULT_ACCOUNTS_PATH
    return AccountStore(Path(raw)).list()


def _billing_ledger(settings: Any) -> dict[str, Any]:
    raw = getattr(settings, "billing_path", "") or DEFAULT_BILLING_PATH
    return BillingLedger(Path(raw)).list()


def payment(settings: Any, accounts: list[Any]) -> dict[str, Any]:
    """Оплата: сколько аккаунтов заплатили и сколько денег пришло."""
    sessions = _billing_ledger(settings)
    rows = [row for row in sessions.values() if isinstance(row, dict)]
    payers = {str(row.get("slug") or "").strip().lower() for row in rows} - {""}
    known = {str(getattr(a, "slug", "") or "").strip().lower() for a in accounts} - {""}
    paid_accounts = len(payers & known)
    return {
        "accounts": len(known),
        "payers": len(payers),
        "paid_accounts": paid_accounts,
        # Конверсия в оплату без единого платежа — не 0%, а неизвестность:
        # пустой billing.json значит и «никто не платил», и «оплата не подключена».
        "rate": round(paid_accounts / len(known), 4) if (known and rows) else None,
        "payments": len(rows),
        "credits": sum(_int(row.get("credits")) for row in rows),
        # `amount_total` из Stripe — в минимальных единицах валюты (центы).
        "revenue_cents": sum(_int(row.get("amount_total")) for row in rows),
        "available": bool(rows),
    }


def _payment_activity(settings: Any) -> dict[str, list[datetime]]:
    """Оплата — тоже активность аккаунта (для retention)."""
    out: dict[str, list[datetime]] = {}
    for row in _billing_ledger(settings).values():
        if not isinstance(row, dict):
            continue
        slug = str(row.get("slug") or "").strip().lower()
        moment = _moment(row.get("granted_at"))
        if slug and moment is not None:
            out.setdefault(slug, []).append(moment)
    return out


def _login_activity(accounts: list[Any]) -> dict[str, list[datetime]]:
    """Вход в кабинет — тоже возврат (для retention)."""
    out: dict[str, list[datetime]] = {}
    for account in accounts:
        slug = str(getattr(account, "slug", "") or "").strip().lower()
        moment = _moment(getattr(account, "last_login_at", ""))
        if slug and moment is not None:
            out.setdefault(slug, []).append(moment)
    return out


def snapshot(settings: Any, *, now: datetime | None = None) -> dict[str, Any]:
    """Снимок всех продуктовых метрик: пять ответов и служебные счётчики."""
    moment = now or _now()
    events = load(settings)
    accounts = _account_store(settings)
    extra = dict(_payment_activity(settings))
    for slug, moments in _login_activity(accounts).items():
        extra.setdefault(slug, []).extend(moments)
    kinds: dict[str, int] = {}
    for event in events:
        kinds[event.kind] = kinds.get(event.kind, 0) + 1
    return {
        "generated_at": moment.isoformat(timespec="seconds"),
        "ttfv": ttfv(events),
        "first_paint": first_paint(events),
        "win_rate": win_rate(events),
        "funnel": funnel(events),
        "retention": retention(events, accounts, extra_activity=extra, now=moment),
        "cost": cost(settings, events),
        "payment": payment(settings, accounts),
        "events": {
            "total": len(events),
            "kinds": kinds,
            "last_ts": events[-1].ts if events else "",
            "path": str(path_of(settings)),
        },
    }


# ------------------------------------------------------------------- отчёт


def as_lines(snap: dict[str, Any]) -> list[str]:
    """Снимок строками для CLI и лога: без нулей вместо неизвестности."""
    ttfv_block = snap.get("ttfv") or {}
    paint_block = snap.get("first_paint") or {}
    win = snap.get("win_rate") or {}
    ret = snap.get("retention") or {}
    cost_block = snap.get("cost") or {}
    pay = snap.get("payment") or {}
    lines = [f"Продуктовые метрики ({snap.get('generated_at') or ''})"]
    if ttfv_block.get("available"):
        lines.append(
            f"TTFV: медиана {ttfv_block.get('median_s')} c, p90 {ttfv_block.get('p90_s')} c, "
            f"максимум {ttfv_block.get('max_s')} c (замеров {ttfv_block.get('runs')})",
        )
    else:
        lines.append("TTFV: замеров нет — быстрый старт ещё не показал превью")
    if paint_block.get("available"):
        lines.append(
            f"Первый пиксель: медиана {paint_block.get('median_s')} c, "
            f"p90 {paint_block.get('p90_s')} c, максимум {paint_block.get('max_s')} c "
            f"(замеров {paint_block.get('runs')})",
        )
    else:
        lines.append("Первый пиксель: замеров нет — черновик превью ещё не записан")
    if win.get("available"):
        lines.append(
            f"Win rate: {win.get('released')} из {win.get('runs')} забегов дошли до релиза "
            f"({round(float(win.get('rate') or 0) * 100, 1)}%)",
        )
    else:
        lines.append("Win rate: забегов нет — записанных стартов ещё не было")
    funnel_block = snap.get("funnel") or {}
    if funnel_block.get("available"):
        line = (
            f"Воронка: превью у {funnel_block.get('previewed')} из "
            f"{funnel_block.get('started')} забегов "
            f"({round(float(funnel_block.get('preview_rate') or 0) * 100, 1)}%), "
            f"в свет — {funnel_block.get('released')} "
            f"({round(float(funnel_block.get('publish_rate') or 0) * 100, 1)}%)"
        )
        if funnel_block.get("publish_of_preview") is not None:
            line += (
                f"; из дошедших до превью — "
                f"{round(float(funnel_block.get('publish_of_preview') or 0) * 100, 1)}%"
            )
        lines.append(line)
    else:
        lines.append("Воронка: забегов нет — записанных стартов ещё не было")
    for key in ("d7", "d30"):
        block = ret.get(key) or {}
        days = block.get("days")
        if block.get("available"):
            lines.append(
                f"Retention D{days}: {block.get('retained')} из {block.get('eligible')} "
                f"({round(float(block.get('rate') or 0) * 100, 1)}%)",
            )
        else:
            lines.append(f"Retention D{days}: когорты нет — аккаунтов старше {days} дней нет")
    if cost_block.get("available"):
        line = (
            f"Себестоимость: ${cost_block.get('total_usd')} на {cost_block.get('runs')} забегов, "
            f"средний ${cost_block.get('avg_usd')}"
        )
        if cost_block.get("avg_per_release_usd") is not None:
            line += (
                f"; на релиз ${cost_block.get('avg_per_release_usd')} "
                f"({cost_block.get('released')} релизов с расходом)"
            )
        if not cost_block.get("known"):
            line += (
                f"; {cost_block.get('unpriced_requests')} вызовов без известной цены — "
                "сумма снизу"
            )
        lines.append(line)
    else:
        lines.append("Себестоимость: расхода LLM ещё нет — llm_spend.json пуст")
    if pay.get("available"):
        lines.append(
            f"Оплата: {pay.get('paid_accounts')} из {pay.get('accounts')} аккаунтов "
            f"({round(float(pay.get('rate') or 0) * 100, 1)}%), платежей {pay.get('payments')}, "
            f"кредитов {pay.get('credits')}, сумма {pay.get('revenue_cents')} центов",
        )
    else:
        lines.append("Оплата: платежей нет — журнал billing.json пуст")
    events_block = snap.get("events") or {}
    lines.append(
        f"Событий в журнале: {events_block.get('total', 0)} "
        f"({events_block.get('kinds') or 'пусто'}); файл: {events_block.get('path') or ''}",
    )
    return lines
