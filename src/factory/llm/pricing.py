"""Цены LLM в деньгах: USD за 1M токенов (вход и выход).

Зачем: `llm_usage.json` показывал `est_cost_usd: 0.0`, потому что
`cost_per_1m_input_usd` по умолчанию 0, а completion-токены не считались
вообще. Без денег юнит-экономику потока не посчитать.

Порядок приоритета цены:

1. явная цена оператора (`FACTORY_<PROVIDER>__COST_PER_1M_INPUT_USD` /
   `__COST_PER_1M_OUTPUT_USD`) — важнее всего;
2. публичный прайс известной модели (`DEFAULT_PRICES`);
3. бесплатный по имени эндпоинт (`...:free`, локальная Ollama) или тир `free`
   -> 0.0: это правда ноль, а не «не знаем»;
4. иначе `unknown` — деньги НЕ известны, и отчёт говорит об этом прямо,
   а не выдаёт ноль за факт.
"""

from __future__ import annotations

from dataclasses import dataclass

PRICE_SOURCE_CONFIG = "config"
PRICE_SOURCE_BUILTIN = "builtin"
PRICE_SOURCE_FREE = "free"
PRICE_SOURCE_UNKNOWN = "unknown"

#: Публичные прайсы (USD за 1M токенов): подстрока модели -> (вход, выход).
#: Значения — прайс-лист провайдера на момент написания; при смене модели
#: перепроверяйте. Оператор всегда может переопределить их через env.
DEFAULT_PRICES: dict[str, tuple[float, float]] = {
    "deepseek-chat": (0.27, 1.10),      # DeepSeek V3 (cache miss)
    "deepseek-reasoner": (0.55, 2.19),  # DeepSeek R1
    "kimi-k2": (0.60, 2.50),            # Moonshot Kimi K2 (через OpenRouter)
    "gpt-4o-mini": (0.15, 0.60),
}

#: Бесплатные эндпоинты: локальные и явно помеченные `:free`.
LOCAL_MODELS = ("ollama", "llama", "mistral", "qwen2.5", "phi")


@dataclass(frozen=True)
class Price:
    """Цена модели: USD за 1M токенов + откуда она взялась."""

    input_per_1m: float = 0.0
    output_per_1m: float = 0.0
    source: str = PRICE_SOURCE_UNKNOWN

    @property
    def known(self) -> bool:
        """True, если цена реально известна (ноль тоже может быть известен)."""
        return self.source != PRICE_SOURCE_UNKNOWN

    def cost(self, prompt_tokens: int, completion_tokens: int) -> float:
        """Стоимость вызова: вход и выход считаются по своей цене."""
        if not self.known:
            return 0.0
        usd = (
            max(int(prompt_tokens), 0) * self.input_per_1m
            + max(int(completion_tokens), 0) * self.output_per_1m
        ) / 1_000_000
        return round(usd, 6)


def builtin_price(model: str) -> tuple[float, float] | None:
    """Прайс известной модели по подстроке имени (case-insensitive)."""
    low = (model or "").lower()
    for needle, price in DEFAULT_PRICES.items():
        if needle in low:
            return price
    return None


def _is_free_endpoint(model: str) -> bool:
    low = (model or "").lower()
    if ":free" in low:
        return True
    return any(low.startswith(name) or f"/{name}" in low for name in LOCAL_MODELS)


def resolve_price(
    model: str,
    *,
    tier: str = "free",
    input_usd: float = 0.0,
    output_usd: float = 0.0,
) -> Price:
    """Цена модели с учётом конфига оператора.

    `input_usd`/`output_usd` — то, что задано в настройках провайдера.
    Ноль означает «не задано»: именно поэтому раньше расход был нулевым.
    """
    if input_usd > 0 or output_usd > 0:
        return Price(input_usd, output_usd, PRICE_SOURCE_CONFIG)
    if _is_free_endpoint(model):
        return Price(0.0, 0.0, PRICE_SOURCE_FREE)
    known = builtin_price(model)
    if known is not None:
        return Price(known[0], known[1], PRICE_SOURCE_BUILTIN)
    if (tier or "").lower() == "free":
        return Price(0.0, 0.0, PRICE_SOURCE_FREE)
    return Price(0.0, 0.0, PRICE_SOURCE_UNKNOWN)


def price_line(price: Price) -> str:
    """Человеческая подпись цены для отчёта: «$0.27/$1.10 за 1M (builtin)»."""
    if not price.known:
        return "цена не настроена (расход в деньгах неизвестен)"
    if price.source == PRICE_SOURCE_FREE:
        return "бесплатно (free-тир)"
    return (
        f"${price.input_per_1m:.2f} вход / ${price.output_per_1m:.2f} выход за 1M "
        f"({price.source})"
    )
