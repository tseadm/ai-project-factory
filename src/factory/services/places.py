"""Поиск предприятий на картах (раздел 7.4) — источник лидов для продвижения.

Провайдер по умолчанию — OpenStreetMap: Overpass API для поиска POI и
Nominatim для геокодинга города. Бесплатно и без ключа, поэтому не требует
гейта `SPEND_APPROVAL` (платные Places API не используются: их ToS запрещают
долго хранить выгрузку, а рассылка по такой базе — отдельный риск).

Что берём: только публичную карточку предприятия — название, категорию,
адрес, сайт, телефон и **корпоративный** e-mail (`email`/`contact:email`).
Личные данные физлиц не собираются, атрибуция обязательна: лид несёт
`source="osm"`, `source_url` и `license="ODbL 1.0"`.

Сеть изолирована: любая ошибка/таймаут/битый JSON → пустой список и запись
в лог. Продвижение не должно ронять граф. В mock-режиме (`live=False`)
возвращается детерминированная демо-выборка — тесты и демо без сети.

Публичный Overpass часто отвечает 502/таймаутом, поэтому адреса перебираются
по списку зеркал (`OVERPASS_MIRRORS`): один и тот же QL, разные инстансы.
"""

from __future__ import annotations

import logging
import re
import time
from dataclasses import dataclass, replace

import httpx

from factory.domain.lead import Lead

logger = logging.getLogger("factory.services.places")

OVERPASS_URL = "https://overpass-api.de/api/interpreter"
# Зеркала Overpass: тот же QL, разные инстансы (проверено живым пробником).
# Официальный `overpass-api.de` периодически отвечает 502 «at capacity»,
# поэтому в списке есть альтернативные точки входа и зеркало VK/mail.ru.
OVERPASS_MIRRORS: tuple[str, ...] = (
    OVERPASS_URL,
    "https://lz4.overpass-api.de/api/interpreter",
    "https://maps.mail.ru/osm/tools/overpass/api/interpreter",
)
NOMINATIM_URL = "https://nominatim.openstreetmap.org/search"
# Nominatim требует осмысленный User-Agent (иначе 403).
USER_AGENT = "ai-project-factory/1.0 (lead search)"
OSM_LICENSE = "ODbL 1.0"

# Категория поиска — это тег OSM вида `shop=florist`. Строгий шаблон закрывает
# инъекцию в Overpass QL: в запрос уходит только проверенная пара key/value.
TAG_RE = re.compile(r"^[a-z_]{2,32}=[A-Za-z0-9_\-:]{1,64}$")


@dataclass
class LeadQuery:
    """Запрос к карте: категория предприятий + район поиска."""

    osm_tag: str = "shop=florist"
    center: tuple[float, float] | None = None
    area: str = ""
    radius_m: int = 5000
    limit: int = 5

    @property
    def tag_pair(self) -> tuple[str, str] | None:
        """(key, value) тега OSM или None, если категория задана неверно."""
        raw = (self.osm_tag or "").strip()
        if not TAG_RE.match(raw):
            return None
        key, value = raw.split("=", 1)
        return key, value

    def overpass_ql(self) -> str:
        """QL-запрос. Пустая строка, если нет категории или центра."""
        pair = self.tag_pair
        if pair is None or self.center is None:
            return ""
        key, value = pair
        lat, lon = self.center
        return (
            "[out:json][timeout:25];"
            f'nwr(around:{int(self.radius_m)},{lat:.6f},{lon:.6f})'
            f'["{key}"="{value}"];'
            "out center tags 50;"
        )


class PlacesSource:
    """Карта как источник лидов. Живой режим — OSM, иначе демо-выборка."""

    def __init__(
        self,
        live: bool = False,
        timeout_seconds: float = 10.0,
        cache_ttl_seconds: float = 3600.0,
        overpass_url: str = "",
        overpass_urls: tuple[str, ...] | None = None,
        nominatim_url: str = NOMINATIM_URL,
        user_agent: str = USER_AGENT,
        total_timeout_seconds: float = 0.0,
    ):
        self.live = live
        self.timeout_seconds = timeout_seconds
        # Общий бюджет времени на все зеркала разом: иначе «все три недоступны»
        # превращается в таймаут × 3 (в живом прогоне это было 35 с). 0 ->
        # бюджет = два полных ожидания: одно зеркало пытаемся честно, второе —
        # если время осталось.
        self.total_timeout_seconds = total_timeout_seconds
        self.cache_ttl_seconds = cache_ttl_seconds
        if overpass_urls:
            self.overpass_urls = tuple(u.strip() for u in overpass_urls if u.strip())
        elif overpass_url:
            self.overpass_urls = (overpass_url,)
        else:
            self.overpass_urls = OVERPASS_MIRRORS
        # Основной адрес (первый в списке) — для логов и обратной совместимости.
        self.overpass_url = self.overpass_urls[0] if self.overpass_urls else OVERPASS_URL
        self.nominatim_url = nominatim_url
        self.user_agent = user_agent
        self._cache: dict[str, tuple[float, list[Lead]]] = {}

    # ------------------------------------------------------------------ public

    def search(self, query: LeadQuery) -> list[Lead]:
        """Найти предприятия. Никогда не бросает: при сбое — пустой список."""
        pair = query.tag_pair
        if pair is None:
            logger.info("Категория поиска лидов не задана или неверна: %r", query.osm_tag)
            return []
        if not self.live:
            return self._finish(self._sample(query, pair), query.limit)
        return self._live(query, pair)

    # ------------------------------------------------------------------- live

    def _live(self, query: LeadQuery, pair: tuple[str, str]) -> list[Lead]:
        center = query.center or (
            self._geocode(query.area) if (query.area or "").strip() else None
        )
        if center is None:
            logger.info(
                "Район поиска лидов не определён: задайте FACTORY_OUTREACH_CENTER "
                "(lat,lon) или FACTORY_OUTREACH_AREA (город)"
            )
            return []
        resolved = replace(query, center=center)
        ql = resolved.overpass_ql()
        cached = self._cache_get(ql)
        if cached is not None:
            return self._finish(list(cached), query.limit)
        elements = self._overpass(ql)
        leads = [lead for lead in (self._from_element(el, pair) for el in elements) if lead]
        city = (query.area or "").strip()
        if city:
            # В OSM тег addr:city есть далеко не всегда — подставляем город запроса,
            # иначе карточка предприятия выглядит безымянной в письме и в отчёте.
            for lead in leads:
                if not lead.city:
                    lead.city = city
        self._cache_put(ql, leads)
        return self._finish(list(leads), query.limit)

    def _geocode(self, area: str) -> tuple[float, float] | None:
        """Город -> (lat, lon) через Nominatim. Ошибки не выходят наружу."""
        try:
            with httpx.Client(
                timeout=self.timeout_seconds,
                headers={"User-Agent": self.user_agent, "Accept": "application/json"},
            ) as client:
                resp = client.get(
                    self.nominatim_url,
                    params={"q": area[:120], "format": "json", "limit": 1},
                )
            if resp.status_code != 200:
                logger.warning("Nominatim ответил %s на запрос %r", resp.status_code, area[:60])
                return None
            data = resp.json()
            if not isinstance(data, list) or not data:
                return None
            first = data[0]
            return float(first["lat"]), float(first["lon"])
        except (httpx.HTTPError, ValueError, KeyError, TypeError) as exc:
            logger.warning("Геокодинг %r не выполнен: %s", area[:60], exc)
            return None

    def _overpass(self, ql: str) -> list[dict]:
        """Выполнить QL-запрос, перебирая зеркала. Любая ошибка → пустой список.

        Таймаут/5xx/битый JSON на одном зеркале — повод попробовать следующее.
        Ответ 200 (даже пустой) считается окончательным: «объектов нет» — это
        не сбой сети, дальше ходить незачем.

        Время ограничено общим бюджетом (`total_timeout_seconds`): каждое
        следующее зеркало получает лишь остаток, поэтому «все зеркала лежат»
        стоит один бюджет, а не таймаут × число зеркал.
        """
        if not ql:
            return []
        budget = float(self.total_timeout_seconds or 0.0) or self.timeout_seconds * 2
        deadline = time.monotonic() + max(1.0, budget)
        for index, url in enumerate(self.overpass_urls):
            left = deadline - time.monotonic()
            if index and left <= 0.5:
                logger.warning(
                    "Бюджет времени на Overpass исчерпан (%.1f с) — не проверены: %s",
                    budget, ", ".join(self.overpass_urls[index:]),
                )
                break
            timeout = max(1.0, min(self.timeout_seconds, left)) if index else self.timeout_seconds
            try:
                with httpx.Client(
                    timeout=min(timeout, self.timeout_seconds),
                    headers={"User-Agent": self.user_agent, "Accept": "application/json"},
                ) as client:
                    resp = client.post(url, data={"data": ql})
            except (httpx.HTTPError, ValueError) as exc:
                logger.warning("Overpass %s не ответил: %s", url, exc)
                continue
            if resp.status_code != 200:
                logger.warning("Overpass %s ответил %s", url, resp.status_code)
                continue
            try:
                data = resp.json()
            except ValueError as exc:
                logger.warning("Overpass %s отдал не JSON: %s", url, exc)
                continue
            elements = data.get("elements") if isinstance(data, dict) else None
            hits = [el for el in (elements or []) if isinstance(el, dict)]
            if hits:
                logger.info("Overpass: %d объектов из %s", len(hits), url)
            return hits
        logger.warning("Ни одно из зеркал Overpass не ответило (%d шт.)", len(self.overpass_urls))
        return []

    @staticmethod
    def _from_element(element: dict, pair: tuple[str, str]) -> Lead | None:
        """OSM-объект -> Lead. Без названия карточка бесполезна — пропускаем."""
        tags = element.get("tags") or {}
        if not isinstance(tags, dict):
            return None
        name = str(tags.get("name") or "").strip()
        if not name:
            return None
        center = element.get("center") or {}
        street = " ".join(
            part
            for part in (
                str(tags.get("addr:street") or ""),
                str(tags.get("addr:housenumber") or ""),
            )
            if part
        )
        try:
            lead = Lead(
                name=name,
                category=f"{pair[0]}={pair[1]}",
                address=street or str(tags.get("addr:full") or ""),
                city=str(tags.get("addr:city") or ""),
                lat=float(element.get("lat") or center.get("lat") or 0.0),
                lon=float(element.get("lon") or center.get("lon") or 0.0),
                website=str(tags.get("website") or tags.get("contact:website") or ""),
                phone=str(tags.get("phone") or tags.get("contact:phone") or ""),
                email=str(tags.get("email") or tags.get("contact:email") or ""),
                email_source="osm" if (tags.get("email") or tags.get("contact:email")) else "",
                source="osm",
                source_url=(
                    f"https://www.openstreetmap.org/{element.get('type', 'node')}"
                    f"/{element.get('id', '')}"
                ),
                license=OSM_LICENSE,
            )
        except (ValueError, TypeError) as exc:
            logger.debug("OSM-объект пропущен (%s): %s", element.get("id"), exc)
            return None
        return PlacesSource._scored(lead)

    # ------------------------------------------------------------------- mock

    @staticmethod
    def _sample(query: LeadQuery, pair: tuple[str, str]) -> list[Lead]:
        """Детерминированная демо-выборка (без сети), с одним «пустым» лидом."""
        place = (query.area or "").strip() or "Москва"
        key, value = pair
        rows = [
            ("Цветочная лавка «Ромашка»", "ул. Ленина, 12", "hello@romashka.example",
             "+7 900 000-00-01", "https://romashka.example"),
            ("Студия «Флёр»", "пр-т Мира, 4", "", "+7 900 000-00-02", "https://fler.example"),
            ("Сарай у дороги", "", "", "", ""),
            ("Магазин «Букет»", "ул. Садовая, 7", "shop@buket.example", "", ""),
        ]
        leads: list[Lead] = []
        for name, address, email, phone, website in rows:
            leads.append(
                PlacesSource._scored(
                    Lead(
                        name=name,
                        category=f"{key}={value}",
                        address=address,
                        city=place,
                        website=website,
                        phone=phone,
                        email=email,
                        source="mock",
                        source_url="",
                        license="",
                    )
                )
            )
        return leads

    # ------------------------------------------------------------- filtering

    @staticmethod
    def _scored(lead: Lead) -> Lead:
        """Детерминированная оценка «есть куда писать» (LLM не участвует)."""
        lead.score = min(
            1.0,
            (0.5 if lead.email else 0.0)
            + (0.3 if lead.website else 0.0)
            + (0.2 if lead.phone else 0.0),
        )
        return lead

    @staticmethod
    def _finish(leads: list[Lead], limit: int) -> list[Lead]:
        """Только лиды с каналом связи, без дублей, лучшие первыми.

        Дубли считаются двумя способами: по карточке (название+адрес) и по
        e-mail. Один и тот же адрес в OSM часто стоит на двух точках сети —
        писать два письма одному адресату нельзя.
        """
        seen: set[tuple[str, str]] = set()
        seen_emails: set[str] = set()
        out: list[Lead] = []
        for lead in sorted(leads, key=lambda item: (-item.score, item.name.lower())):
            if lead.contact_channel == "none":
                continue
            key = (lead.name.lower(), lead.address.lower())
            if key in seen:
                continue
            email = (lead.email or "").strip().lower()
            if email and email in seen_emails:
                continue
            seen.add(key)
            if email:
                seen_emails.add(email)
            out.append(lead)
            if len(out) >= max(1, int(limit)):
                break
        return out

    # ------------------------------------------------------------------ cache

    def _cache_get(self, ql: str) -> list[Lead] | None:
        if self.cache_ttl_seconds <= 0:
            return None
        entry = self._cache.get(ql)
        if not entry:
            return None
        cached_at, leads = entry
        if (time.time() - cached_at) > self.cache_ttl_seconds:
            self._cache.pop(ql, None)
            return None
        return leads

    def _cache_put(self, ql: str, leads: list[Lead]) -> None:
        if self.cache_ttl_seconds <= 0:
            return
        if len(self._cache) >= 64:
            self._cache.clear()
        self._cache[ql] = (time.time(), leads)
