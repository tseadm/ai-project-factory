"""Лиды B2B из карт (раздел 7.4) и персональное письмо предприятию.

Карта — источник **только публичных данных о предприятии**: название,
категория, адрес, сайт, телефон и корпоративный e-mail, который владелец
бизнеса сам опубликовал в карточке (тег OSM `email`/`contact:email`).
Это не база персоналий: домашние адреса и личные контакты не собираются,
а `Lead` хранит ссылку на источник и лицензию (ODbL) — атрибуция обязательна.

`Lead.contact_action` — имя protected-действия. Оно всегда начинается с
`send_to_customer`, поэтому `is_public_action()` и `GateRegistry.require()`
относят отправку письма к публичным коммуникациям (раздел 0в): без
APPROVED гейта `PUBLIC_COMMUNICATION` с этим действием в `unlocks`
отправка невозможна — ни агентом, ни авто-одобрением.
"""

from __future__ import annotations

import hashlib
from datetime import UTC, datetime

from pydantic import Field, field_validator, model_validator

from . import FactoryModel

# Поля, которые приходят из карт «как есть»: их чистим от переводов строк
# и лишних пробелов, иначе они ломают заголовки письма.
_CLEAN_FIELDS = ("name", "category", "address", "website", "phone", "email", "email_source")


class Lead(FactoryModel):
    """Предприятие — кандидат в клиенты. Данные публичные и с атрибуцией."""

    lead_id: str = Field(default="", max_length=48)
    name: str = Field(min_length=1, max_length=160)
    category: str = Field(default="", max_length=120)
    address: str = Field(default="", max_length=240)
    city: str = Field(default="", max_length=120)
    lat: float = 0.0
    lon: float = 0.0
    website: str = Field(default="", max_length=240)
    phone: str = Field(default="", max_length=64)
    email: str = Field(default="", max_length=160)
    # osm | website | contact_page — откуда взят адрес: тег карты или разбор
    # сайта предприятия. Владельцу важно знать, публиковал ли он адрес сам.
    email_source: str = Field(default="", max_length=24)
    # osm | mock | none — откуда карточка (и можно ли её перепроверить).
    source: str = Field(default="none", max_length=16)
    source_url: str = Field(default="", max_length=240)
    license: str = Field(default="", max_length=64)
    found_at: str = Field(default="", max_length=40)
    score: float = Field(default=0.0, ge=0.0, le=1.0)

    @field_validator(*_CLEAN_FIELDS, mode="before")
    @classmethod
    def _clean(cls, v: object) -> object:
        if isinstance(v, str):
            return " ".join(v.split())
        return v

    @field_validator("email", mode="after")
    @classmethod
    def _drop_broken_email(cls, v: str) -> str:
        """Мусор в тегах карт — не повод падать: пустой e-mail = нет канала."""
        if not v:
            return ""
        if "@" not in v or len(v) < 5 or " " in v:
            return ""
        return v.lower()

    @model_validator(mode="after")
    def _ensure_ids(self) -> Lead:
        if not self.lead_id:
            self.lead_id = self._derived_id()
        if not self.found_at:
            self.found_at = datetime.now(UTC).date().isoformat()
        return self

    def _derived_id(self) -> str:
        """Стабильный ID: один и тот же OSM-объект даёт один и тот же лид.

        Это нужно для `unlocks` гейта: решение владельца выдано на конкретное
        предприятие, а при resume ID не должен «поехать» и стать другим.
        """
        seed = self.source_url or f"{self.name}|{self.address}".lower()
        return "lead-" + hashlib.sha1(seed.encode("utf-8")).hexdigest()[:12]

    @property
    def contact_channel(self) -> str:
        """Канал связи: email | website_form | phone | none."""
        if self.email:
            return "email"
        if self.website:
            return "website_form"
        if self.phone:
            return "phone"
        return "none"

    @property
    def contact_action(self) -> str:
        """Protected-действие для гейта (публичная коммуникация, раздел 0в)."""
        return f"send_to_customer:{self.lead_id}"

    @property
    def can_email(self) -> bool:
        return self.contact_channel == "email"
