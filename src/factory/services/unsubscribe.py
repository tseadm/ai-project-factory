"""Отписка в один клик: подписанная ссылка в `List-Unsubscribe` (раздел 7.4).

Строка «ответьте словом отписаться» работает, только пока владелец читает
почту руками. Почтовые клиенты (Gmail, Яндекс, Apple Mail) показывают кнопку
«Отписаться» и дёргают **URL** из заголовка `List-Unsubscribe`, а по RFC 8058
делают это `POST`-запросом с телом `List-Unsubscribe=One-Click` — без человека.

Чтобы этой кнопкой не мог воспользоваться кто угодно, ссылка не содержит
открытого адреса: он зашит в токен и подписан HMAC-SHA256 секретом
`FACTORY_UNSUBSCRIBE_SECRET`. Чужой токен не подделать (нет секрета), а свой
токен — это ровно один адрес, и он попадает в [`OptOutStore.suppress()`].

Секрет не задан -> ссылки в письмах нет (остаётся `mailto:` и строка в теле):
молча подписывать «случайным» секретом нельзя, иначе ссылки перестанут
работать после перезапуска.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import logging
from urllib.parse import urlencode

from factory.services.optout import normalize_email

logger = logging.getLogger("factory.services.unsubscribe")

# Путь HTTP-эндпоинта (web/app.py). Он же попадает в письмо, поэтому публичный
# и не требует API-ключа: единственный credential — подписанный токен.
UNSUBSCRIBE_PATH = "/api/unsubscribe"
UNSUBSCRIBE_PARAM = "t"
ONE_CLICK_BODY = "List-Unsubscribe=One-Click"
_TOKEN_VERSION = "v1"
_SIG_LEN = 32


def _b64(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).decode("ascii").rstrip("=")


def _unb64(text: str) -> bytes:
    pad = "=" * (-len(text) % 4)
    return base64.urlsafe_b64decode(text + pad)


def _signature(email: str, secret: str) -> str:
    digest = hmac.new(
        secret.encode(), f"{_TOKEN_VERSION}:{email}".encode(), hashlib.sha256,
    )
    return digest.hexdigest()[:_SIG_LEN]


def sign(email: object, secret: str) -> str:
    """Адрес -> токен `v1.<base64url(адрес)>.<hmac>`. Пусто без секрета.

    Требование `@` то же, что и в [`verify`]: подписывать «не-адрес» незачем —
    такой токен всё равно не прошёл бы проверку.
    """
    addr = normalize_email(email)
    if not addr or "@" not in addr or not str(secret or ""):
        return ""
    return f"{_TOKEN_VERSION}.{_b64(addr.encode('utf-8'))}.{_signature(addr, str(secret))}"


def verify(token: object, secret: str) -> str:
    """Токен -> адрес. Нечитаемый или подделанный токен -> пустая строка."""
    raw = str(token or "").strip()
    if not raw or not str(secret or ""):
        return ""
    parts = raw.split(".")
    if len(parts) != 3 or parts[0] != _TOKEN_VERSION:
        return ""
    try:
        addr = _unb64(parts[1]).decode("utf-8")
    except Exception:  # noqa: BLE001 — мусор в ссылке не должен ронять запрос
        return ""
    if not addr or "@" not in addr:
        return ""
    if not hmac.compare_digest(_signature(addr, str(secret)), parts[2]):
        return ""
    return addr


def one_click_url(email: object, base_url: str, secret: str) -> str:
    """Полный URL отписки. Пусто, если не задан адрес фабрики или секрет."""
    base = str(base_url or "").strip().rstrip("/")
    token = sign(email, secret)
    if not base or not token:
        return ""
    return f"{base}{UNSUBSCRIBE_PATH}?{urlencode({UNSUBSCRIBE_PARAM: token})}"


def unsubscribe_headers(
    email: object,
    *,
    base_url: str = "",
    secret: str = "",
    mailto: str = "",
    product: str = "",
) -> dict[str, str]:
    """Заголовки письма: `List-Unsubscribe` (+ `List-Unsubscribe-Post`).

    Всегда оставляем `mailto:` — это работает даже без HTTP-эндпоинта.
    `List-Unsubscribe-Post` добавляем только когда ссылка реально есть:
    заголовок без URL обещает почтовому клиенту то, чего нет.
    """
    targets: list[str] = []
    if mailto:
        targets.append(f"<{mailto}>")
    url = one_click_url(email, base_url, secret)
    if url:
        targets.append(f"<{url}>")
    headers: dict[str, str] = {}
    if targets:
        headers["List-Unsubscribe"] = ", ".join(targets)
    if url:
        headers["List-Unsubscribe-Post"] = ONE_CLICK_BODY
    if product:
        headers["X-Factory-Product"] = product[:80]
    return headers


def apply_token(
    token: object, store: object, *, secret: str = "", source: str = "one-click",
) -> dict:
    """Погасить токен: адрес уходит в список отказов (`OptOutStore`).

    Секрет передаётся явно (из настроек) либо берётся у стора, если он у него
    есть (удобно в тестах и для тенантных настроек). Ничего не бросает:
    HTTP-эндпоинт публичный, ошибка стора не должна превращаться в 500.
    """
    key = str(secret or "") or _secret_of(store)
    email = verify(token, key)
    if not email:
        return {"ok": False, "email": "", "detail": "ссылка недействительна или устарела"}
    suppress = getattr(store, "suppress", None)
    if not callable(suppress):
        return {"ok": False, "email": email, "detail": "список отказов недоступен"}
    try:
        record = suppress(email, reason="unsubscribed", source=source)
    except Exception as exc:  # noqa: BLE001 — публичный эндпоинт не падает
        logger.error("Отписка %s не записана: %s", email, exc)
        return {"ok": False, "email": email, "detail": "не удалось сохранить отказ"}
    logger.info("Отписка по ссылке: %s (%s)", email, source)
    return {"ok": True, "email": email, "record": record if isinstance(record, dict) else {}}


def _secret_of(store: object) -> str:
    """Секрет, которым подписан токен: у стора он может быть своим (тесты)."""
    return str(getattr(store, "secret", "") or "")
