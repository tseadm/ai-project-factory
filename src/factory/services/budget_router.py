"""Budget Router (детерминированный компонент, раздел 4.1).

Отслеживает остаток квоты каждого free-tier провайдера в реальном времени и
распределяет задачи так, чтобы не упереться в rate-limit посреди выполнения
проекта. При исчерпании бесплатных квот — очередь или эскалация на платную
модель (с гейтом владельца, если превышен лимит трат).
"""

from __future__ import annotations

import logging
from dataclasses import dataclass

from factory.domain.llm import ProviderUsage, Tier, today_str
from factory.llm import LLMClient

logger = logging.getLogger("factory.budget")

FREE_PROVIDERS = ["openrouter", "gemini", "ollama", "deepseek", "kimi"]
PAID_PROVIDERS = ["claude", "gpt", "grok"]


@dataclass
class Assignment:
    provider: str
    tier: str  # free | paid
    reason: str
    needs_approval: bool = False  # True, если нужен гейт владельца (деньги)
    estimated_cost_usd: float = 0.0


class BudgetExhausted(Exception):
    """Все бесплатные квоты исчерпаны и нет разрешения на платные."""


class BudgetRouter:
    """Распределение задач по моделям на основе реального использования квот.

    Детерминированный: не LLM, не случайность — только счётчики и конфиг.
    """

    def __init__(self, llm: LLMClient, daily_spend_limit_usd: float = 5.0, mock_fallback: bool = False):
        self._llm = llm
        self.daily_spend_limit_usd = daily_spend_limit_usd
        self.mock_fallback = mock_fallback

    def free_capacity(self) -> dict[str, int]:
        """Свободные запросы (int) на сегодня по free-провайдерам.

        Для провайдеров без лимитов (ollama) возвращаем большой резерв.
        """
        usage = self._llm.usage()
        out: dict[str, int] = {}
        for p in FREE_PROVIDERS:
            cfg = self._llm_settings(p)
            if not cfg or not cfg.enabled:
                continue
            limit = cfg.free_daily_requests_limit or 10_000  # без лимита -> условно большой
            used = usage.get(p, ProviderUsage(provider=p, date=today_str())).requests_used
            out[p] = max(0, limit - used)
        return out

    def _llm_settings(self, name: str):
        """Достаём ProviderConfig из клиента (внутреннее API)."""
        return self._llm.provider_config(name)

    def assign(self, task_tier: str = "free", task_id: str = "?") -> Assignment:
        """Выбрать провайдера для задачи.

        Логика:
        1. free-задача -> free-провайдер с максимальной свободной квотой.
        2. paid-задача (критичная) -> платный провайдер, но если дневной лимит
           трат превышен — требуется гейт владельца (needs_approval=True).
        """
        if task_tier == "free":
            if self.mock_fallback:
                return Assignment(
                    provider="mock",
                    tier="free",
                    reason="mock-режим (тесты/демо)",
                    needs_approval=False,
                )
            caps = self.free_capacity()
            if caps:
                best = max(caps, key=caps.get)  # type: ignore[arg-type]
                return Assignment(
                    provider=best,
                    tier="free",
                    reason=f"free-квота {caps[best]} запросов у {best}",
                    needs_approval=False,
                )
            # Бесплатных квот нет — эскалация
            logger.warning("Все free-квоты исчерпаны для задачи %s", task_id)
            return self._assign_paid(task_id=task_id, critical=False)

        # paid-задача
        return self._assign_paid(task_id=task_id, critical=True)

    def _assign_paid(self, task_id: str, critical: bool) -> Assignment:
        spend = self._llm.spend_today_usd()
        over_limit = spend >= self.daily_spend_limit_usd
        for p in PAID_PROVIDERS:
            cfg = self._llm_settings(p)
            if cfg and cfg.enabled:
                return Assignment(
                    provider=p,
                    tier="paid",
                    reason=(
                        f"превышен дневной лимит трат (${spend:.2f} >= ${self.daily_spend_limit_usd:.2f}); "
                        "нужно подтверждение владельца"
                        if over_limit
                        else f"критичная задача / исчерпаны free-квоты, выбрана платная модель {p}"
                    ),
                    needs_approval=over_limit,
                    estimated_cost_usd=0.01,  # ориентировочно
                )
        # Платных провайдеров нет (не настроены/выключены) — деградируем на лучший
        # доступный free-провайдер, чтобы paid-задача не роняла весь граф.
        # Это штатная ситуация для установок с единственным провайдером (напр. DeepSeek
        # с tier=free): LLM-планировщик пометил задачу paid, а платной модели нет.
        caps = self.free_capacity()
        if caps:
            best = max(caps, key=caps.get)  # type: ignore[arg-type]
            return Assignment(
                provider=best,
                tier="free",
                reason=(
                    f"критичная задача, но платных провайдеров нет; "
                    f"фолбэк на free-провайдера {best} (квота {caps[best]})"
                ),
                needs_approval=False,
            )
        raise BudgetExhausted("Нет доступных платных провайдеров и free-квоты исчерпаны")

    def summary(self) -> dict:
        return {
            "free_capacity": self.free_capacity(),
            "spend_today_usd": self._llm.spend_today_usd(),
            "limit_usd": self.daily_spend_limit_usd,
        }
