"""Переиспользуемые Pydantic-типы."""

from __future__ import annotations

from pydantic import BaseModel, ConfigDict


class FactoryModel(BaseModel):
    """Базовая модель с безопасными настройками сериализации."""

    model_config = ConfigDict(
        extra="forbid",
        populate_by_name=True,
        validate_assignment=True,
    )
