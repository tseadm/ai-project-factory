"""Тарифы и кредиты (L67): честная страница без чекаута.

Фабрика не берёт денег картой и не делает вид, что делает: кредиты на забеги
начисляет владелец (`factory account grant`) или реферальная петля (L65). Зато
правила видны человеку до входа: сколько забегов даётся при регистрации,
сколько приносит приглашение и как пополнить остаток. Чекаута нет намеренно —
пока нет платёжного провайдера, страница не должна обещать кнопку «Оплатить».

Цифры берутся из настроек (`auth_credits`, `referral_reward`), а не вписаны в
текст: владелец меняет их одним `FACTORY_AUTH_CREDITS`, и страница не врёт.
"""

from __future__ import annotations

import html
from dataclasses import dataclass
from typing import Any

TITLE = "Тарифы и кредиты"
DESCRIPTION = (
    "Сколько забегов даётся при входе, сколько приносит приглашение и как "
    "пополнить кредиты AI Project Factory."
)

_CSS = (
    "body{font-family:system-ui,-apple-system,Segoe UI,sans-serif;max-width:880px;"
    "margin:40px auto;padding:0 16px;line-height:1.55;color:#111}"
    "h1{margin:0 0 4px;font-size:28px}h2{font-size:19px;margin:28px 0 8px}"
    "p.lead{color:#555;margin:0 0 22px}"
    ".cards{display:grid;gap:14px;grid-template-columns:repeat(auto-fit,minmax(220px,1fr))}"
    ".card{border:1px solid #e4e4e4;border-radius:12px;padding:16px;background:#fafafa}"
    ".card h3{margin:0 0 6px;font-size:16px}.price{font-size:20px;font-weight:700}"
    ".credits{color:#0a6b2d;font-weight:600;margin:6px 0}"
    "ul{margin:8px 0 0 18px;padding:0}li{margin:3px 0}"
    "code,pre{background:#f2f2f2;padding:2px 6px;border-radius:4px;overflow-wrap:anywhere}"
    "footer{margin-top:32px;color:#666;font-size:13px}a{color:#0b57d0}"
)


@dataclass(frozen=True)
class Plan:
    """Одна строка тарифов: что даётся, за что и сколько это стоит."""

    key: str
    title: str
    price: str
    credits: str
    lines: tuple[str, ...] = ()

    def as_dict(self) -> dict[str, Any]:
        return {
            "key": self.key,
            "title": self.title,
            "price": self.price,
            "credits": self.credits,
            "lines": list(self.lines),
        }

    def as_line(self) -> str:
        return f"{self.title} · {self.price} · {self.credits}"


def _int(value: Any, default: int = 0) -> int:
    try:
        return max(0, int(value))
    except (TypeError, ValueError):
        return default


def _one(n: int) -> str:
    """«1 забег / 2 забега / 5 забегов» — по-русски, без «1 забегов»."""
    n = abs(int(n))
    if n % 10 == 1 and n % 100 != 11:
        word = "забег"
    elif 2 <= n % 10 <= 4 and not 12 <= n % 100 <= 14:
        word = "забега"
    else:
        word = "забегов"
    return f"{n} {word}"


def plans(settings: Any) -> list[Plan]:
    """Тарифы из настроек: цифры не выдумываются, а берутся из `Settings`."""
    credits = _int(getattr(settings, "auth_credits", 0))
    reward = _int(getattr(settings, "referral_reward", 0))
    out = [
        Plan(
            key="start",
            title="Старт",
            price="0 ₽",
            credits=_one(credits) if credits else "без бесплатных забегов",
            lines=(
                "Свой аккаунт, ключ доступа к API и тенант",
                "Витрина релиза, контент-кит и короткая ссылка /r/<id>",
                "Один забег = один поток: идея → продукт → релиз",
            ),
        ),
        Plan(
            key="invite",
            title="Приглашение",
            price="0 ₽",
            credits=(f"+{_one(reward)} за приглашённого" if reward
                     else "начисление выключено"),
            lines=(
                "Бесплатный забег приходит, когда продукт приглашённого вышел в свет",
                "Регистрация без релиза ничего не приносит — пустые входы не выгодны",
                "Своя ссылка приглашения — в разделе «Аккаунт»",
            ),
        ),
        Plan(
            key="grant",
            title="Пополнение",
            price="по договорённости",
            credits="кредиты начисляет владелец",
            lines=(
                "Команда владельца: factory account grant <e-mail> N",
                "Остаток виден в кабинете и в GET /api/account",
                "Онлайн-оплаты картой пока нет — кнопки «Оплатить» страница не обещает",
            ),
        ),
    ]
    return out


def _card(plan: Plan) -> list[str]:
    items = "".join(f"<li>{html.escape(line)}</li>" for line in plan.lines)
    return [
        '<div class="card">',
        f"<h3>{html.escape(plan.title)}</h3>",
        f'<div class="price">{html.escape(plan.price)}</div>',
        f'<div class="credits">{html.escape(plan.credits)}</div>',
        f"<ul>{items}</ul>" if items else "",
        "</div>",
    ]


def render_pricing(settings: Any, *, base_url: str = "") -> str:
    """HTML страницы тарифов. `base_url` — внешний адрес фабрики для canonical."""
    base = str(base_url or "").rstrip("/")
    canonical = (
        f'<link rel="canonical" href="{html.escape(base)}/pricing">' if base else ""
    )
    cards = [line for plan in plans(settings) for line in _card(plan)]
    head = [
        "<!doctype html><html lang=\"ru\"><head><meta charset=\"utf-8\">",
        '<meta name="viewport" content="width=device-width,initial-scale=1">',
        f"<title>{html.escape(TITLE)} — AI Project Factory</title>",
        f'<meta name="description" content="{html.escape(DESCRIPTION)}">',
        canonical,
        f"<style>{_CSS}</style></head><body>",
        f"<h1>{html.escape(TITLE)}</h1>",
        f'<p class="lead">{html.escape(DESCRIPTION)}</p>',
        '<div class="cards">',
    ]
    tail = [
        "</div>",
        "<h2>Что считается забегом</h2>",
        "<p>Забег — один поток фабрики: идея, план, код, проверка, релиз и отчёт. "
        "Каждый новый поток списывает один кредит; продолжение после гейта — нет. "
        "Публикация, письма предприятиям и траты по-прежнему требуют решения "
        "владельца на гейте.</p>",
        "<h2>Как начать</h2>",
        "<p>Войдите по e-mail: <a href=\"/login\">/login</a> — фабрика выдаст "
        "одноразовую ссылку, ключ доступа и кредиты. Примеры релизов — "
        "<a href=\"/gallery\">в галерее</a>, ниши — "
        "<a href=\"/templates\">в каталоге шаблонов</a>.</p>",
        "<footer>Цифры на странице берутся из настроек фабрики "
        "(<code>FACTORY_AUTH_CREDITS</code>, <code>FACTORY_REFERRAL_REWARD</code>), "
        "а не вписаны в текст.</footer>",
        "</body></html>",
    ]
    return "\n".join(head + cards + tail) + "\n"
