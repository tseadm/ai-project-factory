"""Второй источник лидов — API-справочники 2GIS и Yelp (раздел 7.4).

OpenStreetMap — свободный и бесплатный источник, но в нём у половины
предприятий нет ни сайта, ни e-mail: владелец бизнеса свой адрес в OSM не
писал. Коммерческие справочники эти данные собирают специально, поэтому здесь
появился второй источник — **2GIS Catalog API** и **Yelp Fusion API**.

Что это даёт:

* **больше лидов** — справочник знает предприятия, которых нет в OSM;
* **больше адресов** — 2GIS отдаёт `email`/`website`/`phone` в контактах
  карточки, и они попадают в [`Lead`] с честной пометкой `email_source`;
* **обогащение** — по уже найденному лиду из OSM можно дозаполнить сайт и
  телефон (`enrich()`), не забирая его из OSM-выборки.

Правила те же, что и для карт: ключи только из настроек
(`FACTORY_OUTREACH_TWOGIS_API_KEY`, `FACTORY_OUTREACH_YELP_API_KEY`), без ключа
источник выключен, сеть изолирована (любая
ошибка -> пустой список и запись в лог), данные — публичные, с атрибуцией
(`source_url`, `license`), возвращаются только юридические лица.
"""

from __future__ import annotations

import logging
import re

import httpx

from factory.domain.lead import Lead
from factory.services.places import USER_AGENT, LeadQuery

logger = logging.getLogger("factory.services.directories")

TWO_GIS_URL = "https://catalog.api.2gis.com/3.0/items"
TWO_GIS_CARD_URL = "https://2gis.ru/firm/"
TWO_GIS_LICENSE = "2GIS Catalog API (атрибуция обязательна)"
TWO_GIS_FIELDS = "items.point,items.contact_groups,items.address,items.name,items.full_name"

YELP_URL = "https://api.yelp.com/v3/businesses/search"
YELP_LICENSE = "Yelp Fusion API (атрибуция обязательна)"

# Категория OSM -> (поисковая фраза для 2GIS, алиас категории Yelp).
# У OSM и справочников словари разные: `shop=florist` — это «цветы» в 2GIS и
# «florists» в Yelp.
QUERY_TERMS: dict[str, tuple[str, str]] = {
    "shop=florist": ("цветы", "florists"),
    "amenity=cafe": ("кафе", "cafes"),
    "amenity=restaurant": ("ресторан", "restaurants"),
    "shop=bakery": ("пекарня", "bakeries"),
    "shop=hairdresser": ("парикмахерская", "hair"),
    "shop=beauty": ("салон красоты", "beautysvc"),
    "shop=car_repair": ("автосервис", "autorepair"),
    "shop=car": ("автосалон", "auto"),
    "shop=clothes": ("магазин одежды", "fashion"),
    "shop=gift": ("подарки", "giftshops"),
    "shop=jewelry": ("ювелирный магазин", "jewelry"),
    "office=lawyer": ("юрист", "lawyers"),
    "office=accountant": ("бухгалтерские услуги", "taxservices"),
    "office=real_estate": ("агентство недвижимости", "realestate"),
    "healthcare=dentist": ("стоматология", "dentists"),
    "amenity=clinic": ("клиника", "medcenters"),
    "leisure=fitness_centre": ("фитнес", "gyms"),
    "shop=pet": ("зоомагазин", "petstores"),
    "tourism=hotel": ("гостиница", "hotels"),
}

_NAME_JUNK = re.compile(r"[«»\"'„“”()]+|сеть|салон|магазин|центр|студия|\bип\b|\bооо\b", re.I)


def _name_key(value: object) -> str:
    """Название -> ключ сравнения: «Салон «Флёр»» и «Флёр» — одно предприятие."""
    text = _NAME_JUNK.sub(" ", str(value or "").lower())
    text = re.sub(r"[^a-zа-яё0-9]+", " ", text)
    return " ".join(text.split())


def _names_match(left: object, right: object) -> bool:
    a, b = _name_key(left), _name_key(right)
    if not a or not b:
        return False
    return a == b or a.startswith(b) or b.startswith(a) or a in b or b in a


def query_terms(query: LeadQuery) -> tuple[str, str]:
    """Категория запроса -> (фраза для 2GIS, алиас Yelp).

    Неизвестный тег не блокирует поиск: берём значение тега «как есть»
    (`shop=florist` -> «florist») — справочники понимают человеческие слова.
    """
    raw = (query.osm_tag or "").strip().lower()
    if raw in QUERY_TERMS:
        return QUERY_TERMS[raw]
    value = raw.split("=", 1)[-1].replace("_", " ").strip()
    return (value or "предприятие"), value


class DirectorySource:
    """Лиды и контакты из 2GIS / Yelp. Без ключей — выключен, сеть изолирована."""

    def __init__(
        self,
        twogis_key: str = "",
        yelp_key: str = "",
        live: bool = True,
        timeout_seconds: float = 8.0,
        twogis_url: str = TWO_GIS_URL,
        yelp_url: str = YELP_URL,
        user_agent: str = USER_AGENT,
    ):
        self.twogis_key = str(twogis_key or "").strip()
        self.yelp_key = str(yelp_key or "").strip()
        self.live = bool(live)
        self.timeout_seconds = max(1.0, float(timeout_seconds))
        self.twogis_url = twogis_url
        self.yelp_url = yelp_url
        self.user_agent = user_agent

    # ------------------------------------------------------------------ public

    @property
    def available(self) -> bool:
        """Есть ли хоть один ключ (и включена ли сеть вообще)."""
        return bool(self.live and (self.twogis_key or self.yelp_key))

    def search(self, query: LeadQuery) -> list[Lead]:
        """Найти предприятия в справочниках. Никогда не бросает."""
        if not self.available:
            return []
        term, yelp_term = query_terms(query)
        leads: list[Lead] = []
        if self.twogis_key:
            leads.extend(self._twogis_search(query, term))
        if self.yelp_key:
            leads.extend(self._yelp_search(query, yelp_term))
        return self._dedupe(leads)[: max(1, int(query.limit))]

    def enrich(self, lead: Lead) -> Lead:
        """Дозаполнить сайт/телефон/e-mail по карточке справочника.

        Ищем по названию предприятия в его городе и сверяем название — иначе
        чужой «Флёр» из соседнего района попадёт в карточку. Заполняются
        только пустые поля: данные из OSM не перетираются.
        """
        if not self.available or not lead.name:
            return lead
        if lead.email and lead.website and lead.phone:
            return lead
        query = LeadQuery(
            osm_tag=lead.category or "",
            center=(lead.lat, lead.lon) if (lead.lat or lead.lon) else None,
            area=lead.city,
            limit=5,
        )
        try:
            found = self.search(query)
        except Exception as exc:  # noqa: BLE001 — обогащение не роняет граф
            logger.warning("Справочник не ответил по лиду %s: %s", lead.lead_id, exc)
            return lead
        match = next((item for item in found if _names_match(item.name, lead.name)), None)
        if match is None:
            return lead
        if not lead.website and match.website:
            lead.website = match.website
        if not lead.phone and match.phone:
            lead.phone = match.phone
        if not lead.email and match.email:
            lead.email = match.email
            lead.email_source = match.email_source or "directory"
        if not lead.address and match.address:
            lead.address = match.address
        logger.info(
            "Лид %s обогащён из справочника %s (канал: %s)",
            lead.lead_id, match.source or "directory", lead.contact_channel,
        )
        return lead

    # ------------------------------------------------------------------ 2GIS

    def _twogis_search(self, query: LeadQuery, term: str) -> list[Lead]:
        """2GIS Catalog API 3.0: `items` с контактами и точкой на карте."""
        area = (query.area or "").strip()
        params: dict[str, str] = {
            "q": f"{term} {area}".strip(),
            "page_size": str(max(1, min(50, int(query.limit)))),
            "fields": TWO_GIS_FIELDS,
            "key": self.twogis_key,
        }
        if query.center is not None:
            lat, lon = query.center
            # В 2GIS порядок «lon,lat» — обратный привычному из OSM.
            params["point"] = f"{lon:.6f},{lat:.6f}"
            params["radius"] = str(int(query.radius_m))
        payload = self._get(self.twogis_url, params=params)
        if payload is None:
            return []
        items = ((payload.get("result") or {}).get("items")) or []
        leads: list[Lead] = []
        for item in items:
            if not isinstance(item, dict):
                continue
            lead = self._from_twogis(item, query)
            if lead is not None:
                leads.append(lead)
        return leads

    def _from_twogis(self, item: dict, query: LeadQuery) -> Lead | None:
        name = str(item.get("name") or "").strip()
        if not name:
            return None
        email, website, phone = self._twogis_contacts(item)
        point = item.get("point") or {}
        try:
            lead = Lead(
                name=name,
                category=str(query.osm_tag or ""),
                address=str(item.get("address_name") or "").strip(),
                city=(query.area or "").strip(),
                lat=float(point.get("lat") or 0.0),
                lon=float(point.get("lon") or 0.0),
                website=website,
                phone=phone,
                email=email,
                email_source="2gis" if email else "",
                source="2gis",
                source_url=f"{TWO_GIS_CARD_URL}{item.get('id', '')}",
                license=TWO_GIS_LICENSE,
            )
        except (ValueError, TypeError) as exc:
            logger.debug("Карточка 2GIS пропущена (%s): %s", item.get("id"), exc)
            return None
        return lead

    @staticmethod
    def _twogis_contacts(item: dict) -> tuple[str, str, str]:
        """Достать (email, website, phone) из `contact_groups` карточки 2GIS."""
        email = website = phone = ""
        groups = item.get("contact_groups") or []
        if not isinstance(groups, list):
            return email, website, phone
        for group in groups:
            if not isinstance(group, dict):
                continue
            for contact in group.get("contacts") or []:
                if not isinstance(contact, dict):
                    continue
                kind = str(contact.get("type") or "").lower()
                value = str(contact.get("value") or contact.get("url") or "").strip()
                if not value:
                    continue
                if kind == "email" and not email:
                    email = value
                elif kind == "website" and not website:
                    website = value
                elif kind == "phone" and not phone:
                    phone = value
        return email, website, phone

    # ------------------------------------------------------------------ Yelp

    def _yelp_search(self, query: LeadQuery, term: str) -> list[Lead]:
        """Yelp Fusion: название, адрес, телефон и ссылка на карточку.

        Yelp не отдаёт e-mail и сайт предприятия в поиске, поэтому лиды отсюда
        чаще «телефонные» (`channel=phone`): их видно владельцу, но письмо на
        них не готовится — это честнее, чем выдумывать адрес.
        """
        params: dict[str, str] = {
            "term": term,
            "limit": str(max(1, min(50, int(query.limit)))),
        }
        if (query.area or "").strip():
            params["location"] = query.area.strip()
        if query.center is not None:
            lat, lon = query.center
            params["latitude"] = f"{lat:.6f}"
            params["longitude"] = f"{lon:.6f}"
            params["radius"] = str(max(1, min(40000, int(query.radius_m))))
        if "location" not in params and "latitude" not in params:
            # Yelp требует место поиска — без города и координат запрос бессмыслен.
            return []
        payload = self._get(
            self.yelp_url,
            params=params,
            headers={"Authorization": f"Bearer {self.yelp_key}"},
        )
        if payload is None:
            return []
        leads: list[Lead] = []
        for item in payload.get("businesses") or []:
            if not isinstance(item, dict):
                continue
            lead = self._from_yelp(item, query)
            if lead is not None:
                leads.append(lead)
        return leads

    def _from_yelp(self, item: dict, query: LeadQuery) -> Lead | None:
        name = str(item.get("name") or "").strip()
        if not name:
            return None
        coords = item.get("coordinates") or {}
        location = item.get("location") or {}
        address = ", ".join(
            str(part) for part in (location.get("display_address") or []) if part
        )
        categories = item.get("categories") or []
        alias = ""
        if isinstance(categories, list) and categories and isinstance(categories[0], dict):
            alias = str(categories[0].get("alias") or "")
        try:
            lead = Lead(
                name=name,
                category=str(query.osm_tag or alias),
                address=address,
                city=str(location.get("city") or (query.area or "")).strip(),
                lat=float(coords.get("latitude") or 0.0),
                lon=float(coords.get("longitude") or 0.0),
                phone=str(item.get("phone") or "").strip(),
                source="yelp",
                source_url=str(item.get("url") or ""),
                license=YELP_LICENSE,
            )
        except (ValueError, TypeError) as exc:
            logger.debug("Карточка Yelp пропущена (%s): %s", item.get("id"), exc)
            return None
        return lead

    # ----------------------------------------------------------- внутреннее

    def _get(
        self, url: str, *, params: dict[str, str], headers: dict[str, str] | None = None,
    ) -> dict | None:
        """GET к справочнику. Любая беда -> `None` (и запись в лог)."""
        try:
            with httpx.Client(
                timeout=self.timeout_seconds,
                follow_redirects=True,
                headers={"User-Agent": self.user_agent, **(headers or {})},
            ) as client:
                resp = client.get(url, params=params)
            if resp.status_code != 200:
                logger.info("Справочник %s ответил %s", url, resp.status_code)
                return None
            payload = resp.json()
        except (httpx.HTTPError, ValueError) as exc:
            logger.info("Справочник %s недоступен: %s", url, exc)
            return None
        return payload if isinstance(payload, dict) else None

    @staticmethod
    def _dedupe(leads: list[Lead]) -> list[Lead]:
        """Один e-mail (или одно название в одном городе) — один лид."""
        seen_email: set[str] = set()
        seen_name: set[str] = set()
        result: list[Lead] = []
        for lead in leads:
            email = (lead.email or "").strip().lower()
            key = f"{_name_key(lead.name)}|{(lead.city or '').lower()}"
            if email and email in seen_email:
                continue
            if not email and key in seen_name:
                continue
            if email:
                seen_email.add(email)
            seen_name.add(key)
            result.append(lead)
        return result
