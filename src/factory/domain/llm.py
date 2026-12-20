"""Модели LLM-провайдеров: тиры, квоты, расходы.

Budget Router (детерминированный компонент, раздел 4.1) работает с этими
моделями, чтобы не упереться в rate-limit посреди выполнения проекта.
"""

from __future__ import annotations

from datetime import UTC, datetime
from enum import StrEnum

from pydantic import Field

from . import FactoryModel


class Tier(StrEnum):
    FREE = "free"
    PAID = "paid"


class ProviderStatus(StrEnum):
    OK = "ok"
    RATE_LIMITED = "rate_limited"
    OFFLINE = "offline"


class ProviderConfig(FactoryModel):
    """Конфигурация одного LLM-провайдера (OpenAI-совместимый эндпоинт)."""

    name: str = Field(min_length=1, max_length=40)
    base_url: str = Field(min_length=1)
    api_key: str = ""
    model: str = Field(min_length=1)
    enabled: bool = True
    tier: Tier = Tier.FREE
    # Приблизительная стоимость за 1M токенов (USD), для оценки расходов.
    # Выход считается отдельно: у моделей он в 3-4 раза дороже входа.
    cost_per_1m_input_usd: float = Field(default=0.0, ge=0.0)
    cost_per_1m_output_usd: float = Field(default=0.0, ge=0.0)
    # Лимиты free-tier, заполняются оператором
    free_daily_requests_limit: int = Field(default=0, ge=0)
    free_daily_tokens_limit: int = Field(default=0, ge=0)
    # Ограничения конкретного эндпоинта (reasoner не поддерживает JSON-mode/temperature)
    max_tokens: int = Field(default=8192, ge=256, le=32768)
    supports_json_mode: bool = True
    supports_temperature: bool = True
    # Жёсткий таймаут одного запроса к этому провайдеру (секунды).
    request_timeout_seconds: float = Field(default=90.0, gt=0)


class ProviderUsage(FactoryModel):
    """Текущее использование провайдера за день (пересчитывается Budget Router)."""

    provider: str
    date: str  # YYYY-MM-DD
    requests_used: int = Field(default=0, ge=0)
    tokens_used: int = Field(default=0, ge=0)
    # Разбивка токенов: вход и выход стоят по-разному, а раньше считался только вход.
    prompt_tokens: int = Field(default=0, ge=0)
    completion_tokens: int = Field(default=0, ge=0)
    est_cost_usd: float = Field(default=0.0, ge=0.0)
    # Откуда взялась цена: config | builtin | free | unknown (см. llm/pricing.py)
    price_source: str = ""

    @property
    def is_exhausted(self) -> bool:
        return False  # расширяется Budget Router'ом с учётом конфига

    def date_key(self) -> str:
        return self.date


def today_str() -> str:
    return datetime.now(UTC).strftime("%Y-%m-%d")
