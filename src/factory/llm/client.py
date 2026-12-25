"""Клиент LLM с мультипровайдерной поддержкой и mock-режимом.

Провайдеры реализуют OpenAI-совместимый /v1/chat/completions. В mock-режиме
возвращаются детерминированные заглушки — это позволяет прогонять весь граф
(и тесты) без API-ключей и денег.
"""

from __future__ import annotations

import json
import logging
import re
import time
from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Any

import httpx
from pydantic import BaseModel

from factory.config import Settings
from factory.domain.llm import ProviderConfig, ProviderUsage, Tier, today_str
from factory.llm.pricing import PRICE_SOURCE_UNKNOWN, Price, resolve_price

if TYPE_CHECKING:
    from factory.services.economics import ProjectSpend

logger = logging.getLogger("factory.llm")


class LLMError(Exception):
    """Ошибка вызова LLM (таймаут, rate-limit, некорректный ответ)."""


class StructuredOutputError(LLMError):
    """Модель вернула невалидный/неструктурированный ответ."""


class TruncatedOutputError(StructuredOutputError):
    """Ответ модели упёрся в лимит вывода и обрезан на середине JSON.

    Инцидент real-10: `deepseek-chat` (max_tokens=8192) физически не
    укладывает полное содержимое нескольких файлов — `finish_reason=length`,
    JSON рвётся, все три попытки просят то же самое и задача падает без кода.
    Отличаем этот случай от «модель не умеет JSON»: лечится уменьшением
    ответа (компактный diff), а не повтором того же запроса.
    """


# Признаки того, что провайдер сам по себе непригоден прямо сейчас: доступ
# запрещён или кончились деньги. Ждать и ретраить бессмысленно — только
# переключаться на другого (инцидент real-9: Aliyun "Arrearage", openrouter 403).
_FATAL_STATUSES = (401, 402, 403)
_FATAL_MARKERS = (
    "arrearage",
    "overdue",
    "insufficient",
    "quota exceeded",
    "access denied",
    "unsupported_country",
    "invalid api key",
)


def _is_fatal_provider_error(status_code: int, text: str = "") -> bool:
    """True — провайдера надо отправить в карантин, а не ретраить."""
    if status_code in _FATAL_STATUSES:
        return True
    low = (text or "").lower()
    return any(marker in low for marker in _FATAL_MARKERS)


# Поток, которому засчитывается расход. Выставляется через bind_project()
# (FactoryGraph.run) — ContextVar, потому что LLMClient один на процесс и
# потоки могут идти в разных тредах.
_PROJECT: ContextVar[str] = ContextVar("factory_llm_project", default="")


@contextmanager
def bind_project(project_id: str) -> Iterator[None]:
    """Все вызовы LLM внутри блока засчитываются потоку project_id."""
    token = _PROJECT.set(str(project_id or ""))
    try:
        yield
    finally:
        _PROJECT.reset(token)


def current_project() -> str:
    """Поток, которому сейчас засчитывается расход ('' -> ничей)."""
    return _PROJECT.get()


@dataclass
class LLMResponse:
    content: str
    provider: str
    model: str
    usage: dict = field(default_factory=dict)
    cost_usd: float = 0.0
    raw: Any = None


class LLMClient:
    """Единая точка доступа к LLM. Thread-safe (httpx client на процесс)."""

    # Сколько секунд не звать провайдера, который явно сказал «денег нет»/«доступ
    # запрещён» или не ответил по таймауту. Инцидент real-9: `custom` (Aliyun)
    # отвечал HTTP 400 "Arrearage" (просроченная оплата) и висел по 90с, но
    # исполнитель каждый раз снова тратил на него попытки (2×90с на задачу).
    UNHEALTHY_TTL_SECONDS = 600.0

    def __init__(self, settings: Settings):
        self.settings = settings
        self._client = httpx.Client(timeout=getattr(settings, "llm_timeout_seconds", 300.0))
        # провайдер -> ProviderConfig
        self._providers: dict[str, ProviderConfig] = {}
        self._load_providers()
        # провайдер -> ProviderUsage (в памяти + персист в llm_usage.json)
        self._usage: dict[str, ProviderUsage] = {}
        self._prices: dict[str, Price] = {}
        self._restore_usage()
        # провайдер -> monotonic-время, до которого он считается нездоровым
        self._unhealthy: dict[str, float] = {}

    # ------------------------------------------------------------- health

    def mark_unhealthy(self, name: str, reason: str = "") -> None:
        """Запомнить, что провайдер сейчас непригоден (биллинг/доступ/таймаут)."""
        self._unhealthy[name] = time.monotonic() + self.UNHEALTHY_TTL_SECONDS
        logger.warning(
            "%s помечен нездоровым на %.0f c: %.160s",
            name, self.UNHEALTHY_TTL_SECONDS, reason,
        )

    def is_healthy(self, name: str) -> bool:
        """False, пока провайдер в «карантине» (после истечения — снова живой)."""
        until = self._unhealthy.get(name)
        if until is None:
            return True
        if time.monotonic() >= until:
            self._unhealthy.pop(name, None)
            return True
        return False

    def mark_healthy(self, name: str) -> None:
        """Явный успешный вызов снимает карантин досрочно."""
        self._unhealthy.pop(name, None)

    def _load_providers(self) -> None:
        spec: dict[str, tuple[str, str, str, str, float, int, int]] = {
            # name: (base_url, api_key, model, tier, cost_per_1m, req_limit, tok_limit)
            "ollama": (
                self.settings.ollama.base_url,
                self.settings.ollama.api_key,
                self.settings.ollama.model,
                self.settings.ollama.tier,
                self.settings.ollama.cost_per_1m_input_usd,
                self.settings.ollama.free_daily_requests_limit,
                self.settings.ollama.free_daily_tokens_limit,
            ),
            "openrouter": (
                self.settings.openrouter.base_url,
                self.settings.openrouter.api_key,
                self.settings.openrouter.model,
                self.settings.openrouter.tier,
                self.settings.openrouter.cost_per_1m_input_usd,
                self.settings.openrouter.free_daily_requests_limit,
                self.settings.openrouter.free_daily_tokens_limit,
            ),
            "gemini": (
                self.settings.gemini.base_url,
                self.settings.gemini.api_key,
                self.settings.gemini.model,
                self.settings.gemini.tier,
                self.settings.gemini.cost_per_1m_input_usd,
                self.settings.gemini.free_daily_requests_limit,
                self.settings.gemini.free_daily_tokens_limit,
            ),
            "claude": (
                self.settings.claude.base_url,
                self.settings.claude.api_key,
                self.settings.claude.model,
                self.settings.claude.tier,
                self.settings.claude.cost_per_1m_input_usd,
                self.settings.claude.free_daily_requests_limit,
                self.settings.claude.free_daily_tokens_limit,
            ),
            "gpt": (
                self.settings.gpt.base_url,
                self.settings.gpt.api_key,
                self.settings.gpt.model,
                self.settings.gpt.tier,
                self.settings.gpt.cost_per_1m_input_usd,
                self.settings.gpt.free_daily_requests_limit,
                self.settings.gpt.free_daily_tokens_limit,
            ),
            "grok": (
                self.settings.grok.base_url,
                self.settings.grok.api_key,
                self.settings.grok.model,
                self.settings.grok.tier,
                self.settings.grok.cost_per_1m_input_usd,
                self.settings.grok.free_daily_requests_limit,
                self.settings.grok.free_daily_tokens_limit,
            ),
            "deepseek": (
                self.settings.deepseek.base_url,
                self.settings.deepseek.api_key,
                self.settings.deepseek.model,
                self.settings.deepseek.tier,
                self.settings.deepseek.cost_per_1m_input_usd,
                self.settings.deepseek.free_daily_requests_limit,
                self.settings.deepseek.free_daily_tokens_limit,
            ),
            "deepseek_reasoner": (
                self.settings.deepseek_reasoner.base_url,
                self.settings.deepseek_reasoner.api_key,
                self.settings.deepseek_reasoner.model,
                self.settings.deepseek_reasoner.tier,
                self.settings.deepseek_reasoner.cost_per_1m_input_usd,
                self.settings.deepseek_reasoner.free_daily_requests_limit,
                self.settings.deepseek_reasoner.free_daily_tokens_limit,
            ),
            "kimi": (
                self.settings.kimi.base_url,
                self.settings.kimi.api_key,
                self.settings.kimi.model,
                self.settings.kimi.tier,
                self.settings.kimi.cost_per_1m_input_usd,
                self.settings.kimi.free_daily_requests_limit,
                self.settings.kimi.free_daily_tokens_limit,
            ),
            # Любой OpenAI-совместимый шлюз (SiliconFlow, Moonshot, DashScope,
            # Zhipu, MiniMax): оплата юанями/WeChat/Alipay, без западной карты.
            "custom": (
                self.settings.custom.base_url,
                self.settings.custom.api_key,
                self.settings.custom.model,
                self.settings.custom.tier,
                self.settings.custom.cost_per_1m_input_usd,
                self.settings.custom.free_daily_requests_limit,
                self.settings.custom.free_daily_tokens_limit,
            ),
        }
        is_real = self.settings.llm_backend == "real"
        for name, (url, key, model, tier, cost, req_limit, tok_limit) in spec.items():
            if not (url and model):
                continue
            section = getattr(self.settings, name, None)
            self._providers[name] = ProviderConfig(
                name=name,
                base_url=url,
                api_key=key,
                model=model,
                enabled=bool(key) if is_real else True,  # mock: провайдеры "доступны"
                tier=Tier(tier),
                cost_per_1m_input_usd=cost,
                # Цена выхода: у моделей он в 3–4 раза дороже входа.
                cost_per_1m_output_usd=getattr(section, "cost_per_1m_output_usd", 0.0),
                free_daily_requests_limit=req_limit,
                free_daily_tokens_limit=tok_limit,
                max_tokens=getattr(section, "max_tokens", 8192),
                supports_json_mode=getattr(section, "supports_json_mode", True),
                supports_temperature=getattr(section, "supports_temperature", True),
                request_timeout_seconds=getattr(section, "request_timeout_seconds", 90.0),
            )

    # ------------------------------------------------------------------ API

    def chat(
        self,
        messages: list[dict[str, str]],
        *,
        provider: str | None = None,
        temperature: float = 0.2,
        json_mode: bool = False,
    ) -> LLMResponse:
        """Вызов чат-комплетинга у конкретного провайдера (или первого доступного)."""
        if self.settings.llm_backend == "mock":
            return self._mock_chat(messages, provider=provider, json_mode=json_mode)

        cfg = self._pick_provider(provider)
        return self._real_chat(cfg, messages, temperature=temperature, json_mode=json_mode)

    def _pick_provider(self, provider: str | None) -> ProviderConfig:
        """Явный провайдер -> default_provider -> первый включённый.

        Роль-фикс кодера (openrouter) не должен становиться общим дефолтом:
        иначе идеация и дизайн уходят не в ту модель (или в 402 на free-tier).
        """
        if provider:
            cfg = self._providers.get(provider)
            if not cfg or not cfg.enabled:
                raise LLMError(f"Провайдер '{provider}' не настроен или отключён")
            if not self.is_healthy(provider):
                # Быстрый отказ вместо ещё одного 90-секундного ожидания:
                # провайдер уже сказал «нет денег»/«нет доступа»/молчит.
                raise LLMError(
                    f"{provider}: провайдер нездоров (карантин после ошибки) — вызов пропущен"
                )
            return cfg

        preferred = getattr(self.settings, "default_provider", "") or ""
        if preferred:
            cfg = self._providers.get(preferred)
            if cfg is not None and cfg.enabled:
                return cfg
        cfg = next((c for c in self._providers.values() if c.enabled), None)
        if not cfg:
            raise LLMError("Нет доступных LLM-провайдеров (llm_backend=real, но все выключены)")
        return cfg

    def complete_json(
        self,
        prompt: str,
        *,
        schema: type[BaseModel],
        provider: str | None = None,
        temperature: float = 0.2,
        max_retries: int = 2,
    ) -> BaseModel:
        """Строго структурированный вывод (спецификация 2.1 / 3.1).

        Модель обязана вернуть JSON; парсим, чистим и валидируем через Pydantic.
        При неудаче — повторный запрос с feedback (до max_retries). Реальные модели
        часто нарушают max_length/extra="forbid", поэтому:
          1. отбрасываем поля, отсутствующие в схеме (extra="forbid");
          2. укорачиваем строки, превышающие max_length (только если валидатор это допустит).
        Если и после ретраев не вышло — StructuredOutputError (не молча).
        """
        system = (
            "Ты — компонент системы AI Project Factory. Отвечай ТОЛЬКО валидным JSON, "
            f"соответствующим схеме: {schema.model_json_schema()}. Без пояснений, markdown-обёрток "
            "и текста вне JSON."
        )
        messages: list[dict[str, str]] = [
            {"role": "system", "content": system},
            {"role": "user", "content": prompt},
        ]
        original = list(messages)
        last_err: Exception | None = None
        truncated = False
        for attempt in range(max_retries + 1):
            resp = self.chat(messages, provider=provider, temperature=temperature, json_mode=True)
            truncated = self._finish_reason(resp) == "length"
            try:
                data = self._extract_json(resp.content)
                if not isinstance(data, dict):
                    raise ValueError("JSON верхнего уровня должен быть объектом")
                data = self._strip_extra_fields(data, schema)
                data = self._clamp_long_strings(data, schema)
                return schema.model_validate(data)
            except Exception as exc:  # noqa: BLE001 — оборачиваем в доменную ошибку
                last_err = exc
                if attempt >= max_retries:
                    break
                logger.warning(
                    "%s: JSON не прошёл валидацию (попытка %d/%d): %.200s",
                    resp.provider,
                    attempt + 1,
                    max_retries + 1,
                    exc,
                )
                # Ретрай ОБЯЗАН нести исходный промпт: прежняя версия оставляла
                # только system + «ответ не прошёл валидацию», модель без задачи
                # отвечала пустотой (real-10: «JSON не найден: char 0»), и все
                # попытки сгорали зря.
                hint = (
                    "Ответ обрезан лимитом вывода модели (finish_reason=length). "
                    "Верни КОРОТКИЙ валидный JSON: только самое необходимое, без "
                    "повторов, комментариев и пояснений."
                    if truncated
                    else (
                        "Верни исправленный JSON строго по схеме, "
                        "соблюдая все ограничения длины и не добавляя лишних полей."
                    )
                )
                messages = original + [
                    {
                        "role": "user",
                        "content": f"Предыдущий ответ не прошёл валидацию: {exc}\n{hint}",
                    }
                ]
        error_cls = TruncatedOutputError if truncated else StructuredOutputError
        raise error_cls(
            f"Провайдер {resp.provider}: не удалось распарсить/валидировать JSON после "
            f"{max_retries + 1} попыток: {last_err}"
            + (" (ответ обрезан лимитом max_tokens)" if truncated else "")
        ) from last_err

    @staticmethod
    def _finish_reason(resp: LLMResponse) -> str:
        """Причина остановки генерации (`length` = упёрлись в max_tokens)."""
        choices = (resp.raw or {}).get("choices") or []
        if not choices:
            return ""
        return str(choices[0].get("finish_reason") or "")

    # ------------------------------------------------------------------ usage

    def usage(self, provider: str | None = None) -> dict[str, ProviderUsage]:
        if provider:
            return {provider: self._usage.get(provider, ProviderUsage(provider=provider,
                        date=today_str()))}
        return dict(self._usage)

    def provider_config(self, name: str) -> ProviderConfig:
        """Конфигурация провайдера (для Budget Router и тестов).

        Для незарегистрированного провайдера возвращается отключённая заглушка:
        учёт расхода (_record) должен работать и тогда, когда провайдер ещё
        не сконфигурирован (например, в тестах бюджета).
        """
        cfg = self._providers.get(name)
        if cfg is not None:
            return cfg
        return ProviderConfig(
            name=name,
            base_url="mock://local",
            api_key="",
            model="mock",
            enabled=False,
            tier=Tier("free"),
        )

    def spend_today_usd(self) -> float:
        return round(
            sum(u.est_cost_usd for u in self._usage.values() if u.date == today_str()),
            6,
        )

    def price_for(self, name: str) -> Price:
        """Цена провайдера в деньгах: конфиг → прайс модели → free → unknown."""
        cached = self._prices.get(name)
        if cached is not None:
            return cached
        cfg = self.provider_config(name)
        price = resolve_price(
            cfg.model,
            tier=str(cfg.tier),
            input_usd=cfg.cost_per_1m_input_usd,
            output_usd=getattr(cfg, "cost_per_1m_output_usd", 0.0),
        )
        self._prices[name] = price
        return price

    # ------------------------------------------------------------ экономика

    @property
    def data_root(self) -> Path | None:
        """Каталог данных фабрики (`<workdir_root>/..`), где лежат файлы расхода."""
        root = getattr(self.settings, "workdir_root", None)
        if not root:
            return None
        return Path(root).parent

    def _spend_ledger(self):
        """Накопитель расхода по потокам.

        Импорт локальный: `factory.services` тянет `budget_router`, который сам
        импортирует LLMClient — на уровне модуля это был бы цикл.
        """
        root = self.data_root
        if root is None:
            return None
        from factory.services.economics import SpendLedger

        return SpendLedger(root)

    def spend_for_project(self, project_id: str) -> ProjectSpend | None:
        """Сколько денег стоил LLM для потока (None -> вызовов не было)."""
        ledger = self._spend_ledger()
        if ledger is None or not project_id:
            return None
        return ledger.for_project(project_id)

    # ------------------------------------------------------------------ real

    def _real_chat(
        self,
        cfg: ProviderConfig,
        messages: list[dict[str, str]],
        *,
        temperature: float,
        json_mode: bool,
    ) -> LLMResponse:
        url = cfg.base_url.rstrip("/") + "/chat/completions"
        payload: dict[str, Any] = {
            "model": cfg.model,
            "messages": messages,
            "max_tokens": getattr(cfg, "max_tokens", 8192),
        }
        # Reasoning-модели (deepseek-reasoner) не принимают temperature/JSON-mode —
        # включаем только если эндпоинт это поддерживает.
        if getattr(cfg, "supports_temperature", True):
            payload["temperature"] = temperature
        if json_mode and getattr(cfg, "supports_json_mode", True):
            payload["response_format"] = {"type": "json_object"}
        headers = {
            "Authorization": f"Bearer {cfg.api_key}",
            "Content-Type": "application/json",
        }
        if cfg.name == "openrouter":
            headers["HTTP-Referer"] = "https://ai-project-factory.local"
            headers["X-Title"] = "AI Project Factory"
        if cfg.name == "claude":
            # Anthropic не полностью OpenAI-совместим; для продакшена нужен SDK.
            # Здесь фиксируем задел: model из конфига, заголовок anthropic-version.
            headers["anthropic-version"] = "2023-06-01"

        # Жёсткий таймаут на ЗАПРОС (а не на клиент): висящий шлюз падает быстро,
        # и вызывающий код (Budget Router / исполнитель) успевает уйти на fallback.
        timeout = getattr(cfg, "request_timeout_seconds", 0.0) or 90.0
        try:
            resp = self._client.post(url, json=payload, headers=headers, timeout=timeout)
        except httpx.TimeoutException as exc:
            # Таймаут НЕ ретраится: в живом прогоне real-8 «custom» не отвечал
            # ~10 минут на каждый вызов (клиентский таймаут 300 с × 2 попытки),
            # и весь конвейер стоял. Молча ждать второй раз — значит снова
            # потерять те же минуты; переключением занимается вызывающий код.
            self._record(cfg, tokens=0, cost=0.0)
            self.mark_unhealthy(cfg.name, f"таймаут {timeout:.0f}с")
            raise LLMError(
                f"{cfg.name}: таймаут {timeout:.0f}с — провайдер не ответил"
            ) from exc
        except httpx.HTTPError:
            # Transient сетевые сбои (обрыв соединения) случаются у реальных провайдеров
            # чаще, чем хотелось бы; одна повторная попытка достойна стоимости вызова.
            try:
                resp = self._client.post(url, json=payload, headers=headers, timeout=timeout)
            except httpx.HTTPError as exc2:
                self._record(cfg, tokens=0, cost=0.0)
                raise LLMError(f"{cfg.name}: сеть/HTTP: {exc2}") from exc2
            logger.info("%s: сетевой сбой при первом запросе, повтор успешен", cfg.name)

        if resp.status_code == 429:
            self._record(cfg, tokens=0, cost=0.0)
            raise LLMError(f"{cfg.name}: rate-limit (429)")
        if resp.status_code >= 400:
            self._record(cfg, tokens=0, cost=0.0)
            if _is_fatal_provider_error(resp.status_code, resp.text):
                # 401/402/403 и «нет денег» (Aliyun: "Arrearage"/overdue-payment)
                # сами не пройдут: ждать следующей попытки бессмысленно.
                self.mark_unhealthy(cfg.name, f"HTTP {resp.status_code}: {resp.text[:160]}")
            raise LLMError(f"{cfg.name}: HTTP {resp.status_code}: {resp.text[:300]}")

        try:
            data = resp.json()
        except ValueError as exc:
            raise LLMError(f"{cfg.name}: ответ не JSON: {resp.text[:200]}") from exc

        choices = data.get("choices") or []
        message = (choices[0].get("message") if choices else None) or {}
        # Некоторые модели (Kimi/Qwen через OpenRouter) возвращают content=null,
        # если ответ ушёл в reasoning_content или отфильтрован. Пустая строка
        # даёт понятную ошибку парсинга вместо AttributeError 'NoneType'.
        content = message.get("content") or message.get("reasoning_content") or ""
        usage = data.get("usage", {}) or {}
        price = self.price_for(cfg.name)
        prompt_tokens = int(usage.get("prompt_tokens", 0) or 0)
        # Выход модели тоже деньги (и обычно дороже входа) — раньше он не
        # считался вообще, поэтому расход был занижен.
        completion_tokens = int(usage.get("completion_tokens", 0) or 0)
        cost = price.cost(prompt_tokens, completion_tokens)
        self._record(
            cfg,
            tokens=prompt_tokens + completion_tokens,
            cost=cost,
            prompt_tokens=prompt_tokens,
            completion_tokens=completion_tokens,
            price_source=price.source,
        )
        self.mark_healthy(cfg.name)
        return LLMResponse(
            content=content,
            provider=cfg.name,
            model=cfg.model,
            usage=usage,
            cost_usd=cost,
            raw=data,
        )

    def _record(
        self,
        cfg: ProviderConfig,
        tokens: int = 0,
        cost: float = 0.0,
        *,
        prompt_tokens: int = 0,
        completion_tokens: int = 0,
        price_source: str = "",
    ) -> None:
        day = today_str()
        u = self._usage.setdefault(cfg.name, ProviderUsage(provider=cfg.name, date=day))
        if u.date != day:
            u = ProviderUsage(provider=cfg.name, date=day)
            self._usage[cfg.name] = u
        u.requests_used += 1
        u.tokens_used += tokens
        u.prompt_tokens += prompt_tokens
        u.completion_tokens += completion_tokens
        u.est_cost_usd = round(u.est_cost_usd + cost, 6)
        if price_source:
            u.price_source = price_source
        self._persist_usage()
        # Юнит-экономика потока: если расход привязан к потоку (bind_project).
        project_id = current_project()
        if project_id:
            ledger = self._spend_ledger()
            if ledger is not None:
                ledger.add(
                    project_id,
                    provider=cfg.name,
                    prompt_tokens=prompt_tokens,
                    completion_tokens=completion_tokens,
                    cost_usd=cost,
                    priced=price_source != PRICE_SOURCE_UNKNOWN,
                    day=day,
                )

    # ------------------------------------------------------------------ persist

    def _usage_path(self) -> Path | None:
        """Файл счётчиков: <data_root>/llm_usage.json (на тенанта).

        None -> персистентность выключена (нет workdir_root).
        """
        root = self.data_root
        if root is None:
            return None
        return root / "llm_usage.json"

    def _persist_usage(self) -> None:
        """Сохранить счётчики на диск, чтобы лимит пережил рестарт процесса.

        Без этого дневной бюджет обнулялся при каждом перезапуске: в памяти
        `_usage` живёт только пока жив процесс.
        """
        path = self._usage_path()
        if path is None:
            return
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            payload = {
                "date": today_str(),
                "providers": {
                    name: {
                        "requests_used": u.requests_used,
                        "tokens_used": u.tokens_used,
                        "prompt_tokens": u.prompt_tokens,
                        "completion_tokens": u.completion_tokens,
                        "est_cost_usd": u.est_cost_usd,
                        "price_source": u.price_source,
                    }
                    for name, u in self._usage.items()
                },
            }
            path.write_text(json.dumps(payload, indent=2), encoding="utf-8")
        except OSError as exc:
            logger.warning("Не удалось сохранить llm_usage.json: %s", exc)

    def _restore_usage(self) -> None:
        """Загрузить счётчики с диска. Чужая дата -> счётчики обнуляются."""
        path = self._usage_path()
        if path is None or not path.exists():
            return
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            logger.warning("llm_usage.json не прочитан: %s", exc)
            return
        if data.get("date") != today_str():
            return  # новый день — начинаем с нуля
        for name, raw in (data.get("providers") or {}).items():
            self._usage[name] = ProviderUsage(
                provider=name,
                date=today_str(),
                requests_used=int(raw.get("requests_used") or 0),
                tokens_used=int(raw.get("tokens_used") or 0),
                prompt_tokens=int(raw.get("prompt_tokens") or 0),
                completion_tokens=int(raw.get("completion_tokens") or 0),
                est_cost_usd=float(raw.get("est_cost_usd") or 0.0),
                price_source=str(raw.get("price_source") or ""),
            )

    # ------------------------------------------------------------------ mock

    def _mock_chat(
        self,
        messages: list[dict[str, str]],
        *,
        provider: str | None,
        json_mode: bool,
    ) -> LLMResponse:
        """Детерминированная заглушка. Провайдер по умолчанию — первый включённый
        в конфиге; при отсутствии — 'mock'."""
        prov = provider or next(iter(self._providers.keys()), "mock")
        user_prompt = messages[-1]["content"] if messages else ""
        # Эвристика, чтобы mock-агенты давали осмысленные результаты для демо/тестов.
        content = self._mock_content(user_prompt, json_mode=json_mode)
        est_tokens = max(len(user_prompt) // 4, 8)
        return LLMResponse(
            content=content,
            provider=prov,
            model=self._providers.get(prov).model if prov in self._providers else "mock",
            usage={"prompt_tokens": est_tokens, "completion_tokens": len(content) // 4},
            cost_usd=0.0,
        )

    def _mock_content(self, prompt: str, *, json_mode: bool) -> str:
        low = prompt.lower()
        if json_mode:
            # Заглушки для идеи / плана / отчёта / патча / контента.
            # Приоритет: самые специфичные сигналы раньше общих. Патч проверяем
            # ДО task/plan, потому что промпты исполнителя и QA содержат state.json
            # с ключом "tasks" (иначе mock вернул бы план вместо diff).
            # Дизайн-агент: уникальный маркер промпта — "JSON DesignSpec".
            # НЕ ловим по "макет"/"conformance_criteria": они есть и в промптах
            # исполнителя/верификатора (блок утверждённого макета).
            # L50: пофайловая запись — план файлов и «напиши один файл».
            # L82: чат-правка продукта словами. Заглушка честно правит index.html:
            # берёт его из контекста промпта и дописывает маркер в <body>.
            if "правка продукта словами" in low:
                found = re.search(r"### index\.html\n```\n(.*?)\n```", prompt, re.S)
                body = found.group(1) if found else ""
                if body:
                    marker = "<!-- chat-edit: L82 -->"
                    body = (
                        body.replace("</body>", f"{marker}\n</body>", 1)
                        if "</body>" in body
                        else f"{body}\n{marker}\n"
                    )
                return json.dumps(
                    {
                        "reply": "Правка внесена: в index.html добавлен маркер чат-правки.",
                        "edits": (
                            [{"path": "index.html", "content": body,
                              "summary": "маркер чат-правки"}] if body else []
                        ),
                    },
                    ensure_ascii=False,
                )
            if '"purpose"' in low:
                return json.dumps(
                    {
                        "files": [
                            {"path": "index.html", "purpose": "страница продукта"},
                            {"path": "css/style.css", "purpose": "стили страницы"},
                            {"path": "js/app.js", "purpose": "поведение формы"},
                        ],
                    },
                    ensure_ascii=False,
                )
            if "<полное содержимое файла>" in low:
                found = re.search(r"=== файл \d+ из \d+ ===\n([^\n]+)", low)
                path = found.group(1).strip() if found else "index.html"
                if path.endswith(".css"):
                    content = (
                        ":root { --primary: #2563EB; }\n"
                        "body { font-family: system-ui; }\n"
                    )
                elif path.endswith(".js"):
                    content = "document.addEventListener('DOMContentLoaded', () => {});\n"
                elif path.endswith(".py"):
                    content = "VALUE = 1\n"
                else:
                    content = (
                        "<!DOCTYPE html>\n<html lang=\"ru\"><head>"
                        "<meta charset=\"utf-8\">\n<title>Demo</title></head>\n"
                        "<body>\n<h1>Демо</h1>\n</body></html>\n"
                    )
                return json.dumps({"path": path, "content": content}, ensure_ascii=False)
            if "qafilespatch" in low:
                task_part = low.split("=== утверждённый макет")[0]
                files = []
                if "css" in task_part or "style.css" in task_part:
                    files.append({
                        "path": "css/style.css",
                        "content": (
                            ":root { --color-primary: #2563EB; }\n"
                            "body { font-family: system-ui; }\n"
                        ),
                    })
                if "js" in task_part or "app.js" in task_part:
                    files.append({
                        "path": "js/app.js",
                        "content": "document.addEventListener('DOMContentLoaded', () => {});\n",
                    })
                if not files or "html" in task_part or "form" in task_part or "index" in task_part:
                    files.append({
                        "path": "index.html",
                        "content": (
                            "<!DOCTYPE html>\n<html lang=\"ru\"><head><meta charset=\"utf-8\">\n"
                            "<link rel=\"stylesheet\" href=\"css/style.css\">\n"
                            "<title>Demo</title></head>\n<body>\n<h1>Демо</h1>\n"
                            "<form action=\"#\" method=\"post\">\n"
                            "  <label>Имя: <input type=\"text\" name=\"name\"></label>\n"
                            "  <label>Email: <input type=\"email\" name=\"email\"></label>\n"
                            "  <button type=\"submit\">Отправить</button>\n"
                            "</form>\n</body></html>\n"
                        ),
                    })
                return json.dumps(
                    {"diagnosis": "Исправление файлами целиком.", "files": files},
                    ensure_ascii=False,
                )
            if "filespatch" in low:
                task_part = low.split("=== утверждённый макет")[0]
                path, content = "index.html", (
                    "<!DOCTYPE html>\n<html lang=\"ru\"><head><meta charset=\"utf-8\">\n"
                    "<title>Demo</title></head>\n<body>\n<h1>Демо</h1>\n</body></html>\n"
                )
                if ("push" in task_part and "напоминани" in task_part) \
                        or "reminders.html" in task_part:
                    path = "reminders.html"
                    content = (
                        "<!DOCTYPE html>\n<html lang=\"ru\"><head><meta charset=\"utf-8\">\n"
                        "<title>Напоминания</title></head>\n"
                        "<body><h1>Напоминания</h1></body></html>\n"
                    )
                elif "style.css" in task_part:
                    path = "style.css"
                    content = ":root { --primary: #2563EB; }\nbody { font-family: system-ui; }\n"
                elif "app.js" in task_part:
                    path = "app.js"
                    content = "document.addEventListener('DOMContentLoaded', () => {});\n"
                elif "форм" in task_part or "hero" in task_part:
                    content = (
                        "<!DOCTYPE html>\n<html lang=\"ru\"><head><meta charset=\"utf-8\">\n"
                        "<title>Demo</title></head>\n<body>\n<h1>Демо</h1>\n"
                        "<form action=\"#\" method=\"post\">\n"
                        "  <label>Имя: <input type=\"text\" name=\"name\"></label>\n"
                        "  <label>Email: <input type=\"email\" name=\"email\"></label>\n"
                        "  <button type=\"submit\">Отправить</button>\n"
                        "</form>\n</body></html>\n"
                    )
                return json.dumps(
                    {
                        "diagnosis": "Файлы сгенерированы целиком.",
                        "files": [{"path": path, "content": content}],
                    },
                    ensure_ascii=False,
                )
            if "json designspec" in low or "создай макет (json" in low:
                return json.dumps(
                    {
                        "title": "Лендинг трекера тренировок",
                        "style_guide": "Минимализм, тёмная тема, акцент primary.",
                        "tokens": [
                            {"name": "primary", "value": "#2563EB", "kind": "color"},
                            {"name": "surface", "value": "#0F172A", "kind": "color"},
                            {"name": "font-base", "value": "system-ui", "kind": "font"},
                            {"name": "radius-md", "value": "8px", "kind": "radius"},
                        ],
                        "screens": [
                            {
                                "name": "Landing",
                                "type": "FRAME",
                                "width": 1440,
                                "height": 900,
                                "children": [
                                    {
                                        "name": "Hero title",
                                        "type": "TEXT",
                                        "text": "Тренируйтесь с умом",
                                        "font_size": 32,
                                        "fill": "primary",
                                    },
                                    {
                                        "name": "Signup form",
                                        "type": "COMPONENT",
                                        "width": 400,
                                        "height": 120,
                                    },
                                ],
                            }
                        ],
                        "components": ["SignupForm", "Hero"],
                        "conformance_criteria": [
                            "наличие <form>",
                            "цвет primary = #2563EB",
                            "заголовок h1 присутствует",
                        ],
                    },
                    ensure_ascii=False,
                )
            if "outreachmessage" in low:
                # Персональное письмо предприятию (раздел 7.4). Адресата и продукт
                # берём из самого промпта — мок должен быть персонализированным,
                # иначе тест не отличит шаблон от подстановки карточки лида.
                lead = self._mock_line(prompt, "Предприятие:") or "предприятию"
                product = self._mock_line(prompt, "Продукт:") or "наш продукт"
                return json.dumps(
                    {
                        "subject": f"{product} — короткое предложение для «{lead}»",
                        "body": (
                            f"Здравствуйте!\n\nМы делаем {product}. "
                            f"Кажется, для «{lead}» это может быть полезно: "
                            "подключение занимает пару минут и не требует вложений.\n\n"
                            "Если актуально — ответьте на это письмо, пришлём детали."
                        ),
                        "ai_disclosure": True,
                    },
                    ensure_ascii=False,
                )
            if "contentdraft" in low or "пост" in low or "черновик" in low:
                return json.dumps(
                    {
                        "platform": "telegram",
                        "title": "Запускаем трекер тренировок!",
                        "body": "Минималистичный планировщик беговых тренировок. AI-ассистент.",
                        "ai_disclosure_required": True,
                        "suggested_hashtags": ["#running", "#fitness"],
                    },
                    ensure_ascii=False,
                )
            if "marketingkit" in low or "маркетинговый комплект" in low:
                return json.dumps(
                    {
                        "product_name": "Трекер тренировок",
                        "tagline": "Минималистичный планировщик беговых тренировок",
                        "telegram_post": (
                            "Запускаем трекер тренировок! Планируйте пробежки "
                            "и следите за прогрессом."
                        ),
                        "landing_headline": "Тренируйтесь с умом",
                        "landing_subheadline": "AI-ассистент для бега и планов тренировок",
                        "producthunt_description": (
                            "Минималистичный планировщик беговых тренировок "
                            "с AI-ассистентом."
                        ),
                        "email_subject": "Ваш личный AI-тренер готов",
                        "email_body": (
                            "Привет! Познакомьтесь с трекером тренировок — "
                            "вашим AI-ассистентом для бега."
                        ),
                        "target_audience": "Бегуны-любители 25-40 лет",
                        "suggested_hashtags": ["#running", "#fitness"],
                    },
                    ensure_ascii=False,
                )
            if "patch" in low or "diff" in low or "git apply" in low:
                # Если задача про hero/форму — модифицируем существующий index.html,
                # иначе создаём файл. Оба патча валидны для `git apply`.
                # ВАЖНО: смотрим только на описание задачи (до блока макета/снапшота),
                # иначе слово "hero" из макета ломает T1 (файла ещё нет).
                task_part = low.split("=== утверждённый макет")[0]
                if ("push" in task_part and "напоминани" in task_part) \
                        or "reminders.html" in task_part:
                    return json.dumps(
                        {
                            "diagnosis": "Добавляем страницу напоминаний отдельным файлом.",
                            "files": [{"path": "reminders.html", "action": "create"}],
                            "diff": (
                                "diff --git a/reminders.html b/reminders.html\n"
                                "new file mode 100644\n"
                                "--- /dev/null\n"
                                "+++ b/reminders.html\n"
                                "@@ -0,0 +1,3 @@\n"
                                "+<!DOCTYPE html>\n"
                                "+<html><body><h1>Напоминания</h1></body></html>\n"
                            ),
                        },
                        ensure_ascii=False,
                    )
                if "hero" in task_part or "форм" in task_part:
                    return json.dumps(
                        {
                            "diagnosis": "Добавляем HTML-форму в существующий index.html.",
                            "files": [{"path": "index.html", "action": "modify"}],
                            "diff": (
                                "diff --git a/index.html b/index.html\n"
                                "--- a/index.html\n"
                                "+++ b/index.html\n"
                                "@@ -6,2 +6,7 @@\n"
                                " <body><h1>Демо</h1></body>\n"
                                " </html>\n"
                                "+<form action=\"#\" method=\"post\">\n"
                                "+  <label>Имя: <input type=\"text\" name=\"name\"></label>\n"
                                "+  <label>Email: <input type=\"email\" name=\"email\"></label>\n"
                                "+  <button type=\"submit\">Отправить</button>\n"
                                "+</form>\n"
                            ),
                        },
                        ensure_ascii=False,
                    )
                return json.dumps(
                    {
                        "diagnosis": "Создаём недостающий файл index.html.",
                        "files": [{"path": "index.html", "action": "create"}],
                        "diff": (
                            "diff --git a/index.html b/index.html\n"
                            "new file mode 100644\n"
                            "--- /dev/null\n"
                            "+++ b/index.html\n"
                            "@@ -0,0 +1,7 @@\n"
                            "+<!DOCTYPE html>\n"
                            "+<html lang=\"ru\">\n"
                            "+<head>\n"
                            "+  <title>AI Project Factory Demo</title>\n"
                            "+</head>\n"
                            "+<body><h1>Демо</h1></body>\n"
                            "+</html>\n"
                        ),
                    },
                    ensure_ascii=False,
                )
            if "strategyreport" in low or "стратег" in low:
                return json.dumps(
                    {
                        "project_id": "",
                        "cycle": 1,
                        "north_star_metric": "dau",
                        "north_star_value": 0,
                        "kpis": [
                            {"name": "dau", "unit": "users", "baseline": 0,
                             "target": 100, "current": 0, "direction": "up"},
                            {"name": "conversion", "unit": "ratio", "baseline": 0,
                             "target": 0.05, "current": 0.0, "direction": "up"},
                        ],
                        "experiments": [
                            {
                                "experiment_id": "E1",
                                "hypothesis": "push-напоминания повысят удержание",
                                "metric": "retention",
                                "variant_a": "control",
                                "variant_b": "reminders",
                                "status": "proposed",
                                "winner": "none",
                                "lift_pct": 0.0,
                                "sample_size": 0,
                                "decision": "",
                            }
                        ],
                        "decisions": [
                            {
                                "decision": "запустить A/B по напоминаниям",
                                "rationale": "фидбек указывает на напоминания",
                                "based_on": ["feedback", "metrics"],
                            }
                        ],
                        "next_action": "iterate",
                        "rationale": "данных мало, сначала эксперимент",
                    },
                    ensure_ascii=False,
                )
            if "feedbackreport" in low or "обратной связи" in low:
                return json.dumps(
                    {
                        "project_id": "",
                        "feedback_count": 0,
                        "has_data": False,
                        "sentiment_avg": 0.0,
                        "top_pains": ["нет напоминаний о тренировке"],
                        "requested_features": ["push-напоминания"],
                        "hypothesis_updates": [
                            {
                                "statement": "Бегуны платят за персональный план, а не за трекинг",
                                "status": "validated",
                                "evidence_count": 3,
                                "evidence": ["просят план под цель", "готовы платить за план"],
                                "decision": "усилить планирование, трекинг вторичен",
                            }
                        ],
                        "product_changes": [
                            {
                                "change_id": "C1",
                                "title": "Форма напоминаний о тренировке",
                                "description": "Добавить форму push-напоминаний в интерфейс.",
                                "priority": 1,
                                "acceptance_criteria": ["форма напоминаний присутствует"],
                                "test_spec": "test -f reminders.html",
                                "estimated_minutes": 30,
                            }
                        ],
                        "strategy_changes": ["сделать акцент на персональных планах"],
                        "summary": "Пользователи просят напоминания и ценят планы.",
                    },
                    ensure_ascii=False,
                )
            if "task" in low or "plan" in low or "architecture" in low:
                return json.dumps(
                    {
                        "architecture_summary": (
                            "Статический лендинг с простой формой и Backendless-стеком."
                        ),
                        "tech_stack": ["html", "css", "js", "netlify"],
                        "tasks": [
                            {
                                "task_id": "T1",
                                "title": "Скелет проекта: index.html + структура папок",
                                "description": "Создать index.html, css/, js/, README.",
                                "depends_on": [],
                                "acceptance_criteria": [
                                    "index.html существует",
                                    "структура папок на месте",
                                ],
                                "test_spec": "test -f index.html",
                                "estimated_minutes": 30,
                                "assigned_tier": "free",
                            },
                            {
                                "task_id": "T2",
                                "title": "Секция hero и форма обратной связи",
                                "description": "Добавить hero-блок и HTML-форму.",
                                "depends_on": ["T1"],
                                "acceptance_criteria": ["форма существует", "поле name и email"],
                                "test_spec": "grep -q '<form' index.html",
                                "estimated_minutes": 30,
                                "assigned_tier": "free",
                            },
                        ],
                    },
                    ensure_ascii=False,
                )
            if "marketanalysis" in low or "аналитик рынка" in low:
                return json.dumps(
                    {
                        "title": "Планировщик тренировок для бегунов",
                        "target_user": {
                            "name": "Бегун-любитель",
                            "segment": "25-40 лет, готовится к первому полумарафону",
                            "needs": ["план тренировок", "прогресс", "напоминания"],
                            "pains": ["травмы от перетренированности", "нет системы"],
                            "willingness_to_pay_usd": 9.0,
                            "where_to_find": ["беговые клубы", "Strava", "YouTube-обзоры"],
                        },
                        "market_width": "Беговые приложения + носимые устройства + клубы",
                        "market_depth": "Ежедневное использование, удержание 6-12 месяцев",
                        "tam_usd": 1500000000.0,
                        "sam_usd": 120000000.0,
                        "som_usd": 2400000.0,
                        "demand_score": 0.72,
                        "urgency_score": 0.55,
                        "competition_score": 0.6,
                        "competitors": [
                            {
                                "name": "Strava",
                                "url": "https://www.strava.com",
                                "strengths": "сеть и бренд",
                                "weakness": "слабое планирование тренировок",
                                "moat_depth": 0.9,
                            },
                            {
                                "name": "Runna",
                                "url": "https://runna.com",
                                "strengths": "готовые планы",
                                "weakness": "цена и мало локализации",
                                "moat_depth": 0.5,
                            },
                        ],
                        "moats": ["персональные планы на данных", "локальная интеграция с клубами"],
                        "moat_score": 0.45,
                        "investment_potential_usd": 350000.0,
                        "payback_months": 18,
                        "hypotheses": [
                            {
                                "statement": "Бегуны платят за персональный план, а не за трекинг",
                                "evidence": "жалобы в отзывах на отсутствие планов",
                                "confidence": 0.6,
                                "test_plan": "лендинг + предзаказ, цель 50 заявок",
                            },
                            {
                                "statement": "Клубы готовы рекомендовать приложение за долю",
                                "evidence": "ручные таблицы планов в клубах",
                                "confidence": 0.4,
                                "test_plan": "5 интервью с тренерами",
                            },
                        ],
                        "blue_ocean": {
                            "eliminate": ["ручной трекинг тренировок"],
                            "reduce": ["количество настроек", "цена подписки"],
                            "raise_factors": ["качество персональных планов", "поддержка тренера"],
                            "create": ["план под конкретную цель и ДНК восстановления"],
                            "is_blue_ocean": True,
                            "why": "Убираем трекинг и продаём персональный план, "
                                   "которого нет у трекеров.",
                        },
                        "verdict": "watch",
                        "confidence": 0.65,
                        "rationale": "Спрос устойчивый, но конкуренция по трекингу высокая; "
                                     "нишу ищем в персональных планах.",
                    },
                    ensure_ascii=False,
                )
            if "pitch" in low or "презентац" in low or "pitchdeck" in low:
                return json.dumps(
                    {
                        "product_name": "Планировщик тренировок для бегунов",
                        "one_liner": "План на неделю, который подстраивается под усталость",
                        "problem": "Любители бега тренируются хаотично и получают травмы.",
                        "solution": "Ежедневный адаптивный план на данных о сне и пульсе.",
                        "target_audience": "Бегуны-любители 25-40 лет",
                        "market_size": "TAM $1.5B, SAM $120M, SOM $2.4M",
                        "moats": ["данные о восстановлении", "локальные беговые клубы"],
                        "business_model": "Подписка $9/мес",
                        "go_to_market": "Беговые клубы + Strava + YouTube-обзоры",
                        "phases": [
                            {
                                "phase": "pre_seed",
                                "goal": "проверить боль",
                                "must_do": ["10 интервью"],
                                "kpi": "10 подтверждённых болей",
                                "capital_usd": 0,
                            },
                            {
                                "phase": "seed",
                                "goal": "MVP и первые платящие",
                                "must_do": ["MVP", "20 платящих"],
                                "kpi": "$200 MRR",
                                "capital_usd": 5000,
                            },
                        ],
                        "ask_usd": 350000,
                        "use_of_funds": ["инженерия", "маркетинг"],
                        "risks": ["низкая готовность платить"],
                        "slides": [{"title": "Проблема", "bullets": ["хаос", "травмы"]}],
                    },
                    ensure_ascii=False,
                )
            if "idea" in low or "product" in low or "иде" in low:
                return json.dumps(
                    {
                        "idea_id": "mock-idea-0001",
                        "title": "Планировщик тренировок для бегунов",
                        "description": (
                            "Минималистичный трекер беговых тренировок с планами и статистикой."
                        ),
                        "target_market": "Бегуны-любители, 25-40 лет",
                        "revenue_estimate_monthly_usd": {"low": 100, "mid": 400, "high": 1500},
                        "effort_estimate_days": 14,
                        "competition_score": 0.6,
                        "confidence": 0.7,
                        "source_signals": ["https://example.com/signal-1"],
                        "core_features": [
                            "index.html и структура папок проекта",
                            "hero-блок и секция с формой",
                            "форма обратной связи с полями name и email",
                        ],
                        "niche": {
                            "moats": [
                                {
                                    "name": "данные о восстановлении",
                                    "kind": "data",
                                    "strength": 0.6,
                                    "why_durable": "копится с первого дня",
                                },
                                {
                                    "name": "интеграция с клубами",
                                    "kind": "distribution",
                                    "strength": 0.5,
                                    "why_durable": "локальные партнёрства",
                                },
                            ],
                            "moats_hold_scaling": True,
                            "scaling_barrier": "чем больше данных, тем точнее план",
                            "market_width": "приложения + носимые устройства + клубы",
                            "market_depth": "ежедневное использование 6-12 месяцев",
                            "cost_advantage": "одна модель на всех, без ручных тренеров",
                            "cost_gap_pct": 40,
                            "displacement_plan": "цена ниже персонального тренера в 10 раз",
                            "platform_layer": "слой планов, к которому подключаются часы и клубы",
                            "platform_lock_in": 0.4,
                            "audience": {
                                "segment": "бегуны-любители, готовящиеся к полумарафону",
                                "size_users": 250000,
                                "reachable_channels": ["беговые клубы", "Strava"],
                                "paying_share": 0.03,
                                "notes": "оценка снизу, без платной рекламы",
                            },
                            "phases": [
                                {"phase": "pre_seed", "goal": "подтвердить боль",
                                 "must_do": ["10 интервью"], "kpi": "10 болей", "capital_usd": 0},
                                {"phase": "seed", "goal": "MVP",
                                 "must_do": ["MVP", "20 платящих"], "kpi": "$200 MRR",
                                 "capital_usd": 5000},
                                {"phase": "a", "goal": "рост",
                                 "must_do": ["каналы"], "kpi": "$10k MRR", "capital_usd": 50000},
                                {"phase": "b", "goal": "платформа",
                                 "must_do": ["API для клубов"], "kpi": "50 интеграций",
                                 "capital_usd": 200000},
                                {"phase": "c", "goal": "масштаб",
                                 "must_do": ["новые рынки"], "kpi": "$1M ARR",
                                 "capital_usd": 1000000},
                            ],
                        },
                    },
                    ensure_ascii=False,
                )
            if (
                "matches_idea" in low
                or "независимый аудитор" in low
                or "соответствует ли реализация" in low
            ):
                return json.dumps(
                    {"matches_idea": True, "gaps": []},
                    ensure_ascii=False,
                )
            if "метрик" in low or "analyst" in low or "аналитик" in low:
                return json.dumps(
                    {
                        "recommendation": "continue",
                        "confidence": 0.8,
                        "rationale": (
                            "Метрики стабильны, выручка растёт, маркетинговых итераций "
                            "меньше лимита."
                        ),
                    },
                    ensure_ascii=False,
                )
        # Свободный текст (диагноз, комментарии)
        return "Мок-ответ: задача выполняется детерминированно. Подробности в state.json."

    @staticmethod
    def _mock_line(prompt: str, label: str) -> str:
        """Значение строки промпта вида `Label: значение` (для мок-заглушек)."""
        for line in prompt.splitlines():
            if line.startswith(label):
                return line[len(label):].strip()
        return ""

    @staticmethod
    def _strip_extra_fields(data: dict, schema: type[BaseModel]) -> dict:
        """Убрать поля, отсутствующие в схеме (реальные модели добавляют лишние ключи)."""
        allowed = set(schema.model_fields)
        return {k: v for k, v in data.items() if k in allowed}

    @staticmethod
    def _clamp_long_strings(data: dict, schema: type[BaseModel]) -> dict:
        """Укоротить строки, превышающие max_length (для полей верхнего уровня).

        Работает только с простыми str-полями схемы; вложенные модели (list, dict)
        не трогаем — это прерогатива самой модели (и ретрая с feedback).

        Замечание по Pydantic v2: `FieldInfo` не хранит max_length как атрибут —
        лимит лежит в `metadata` в виде `MaxLen(max_length=N)`. Проверяем оба места
        для совместимости.
        """
        result = dict(data)
        for name, field_info in schema.model_fields.items():
            if name not in result or not isinstance(result[name], str):
                continue
            length = getattr(field_info, "max_length", None)
            if length is None:
                for meta in field_info.metadata:
                    length = getattr(meta, "max_length", None)
                    if length:
                        break
            if length and len(result[name]) > length:
                result[name] = result[name][:length]
        return result

    @staticmethod
    def _extract_json(text: str) -> Any:
        """Извлечь JSON из ответа модели, устойчиво к мусору вокруг.

        Реальные модели иногда приписывают текст ПОСЛЕ JSON (или JSON не с
        первого символа). Пробуем: (1) как есть, (2) после markdown-обёртки,
        (3) первый сбалансированный {...} или [...] в тексте.
        """
        if not text or not isinstance(text, str):
            raise ValueError("пустой ответ модели")
        text = text.strip()
        # 1. Как есть
        try:
            return json.loads(text)
        except json.JSONDecodeError:
            pass
        # 2. Убрать markdown-обёртки ```json ... ```
        fence = re.match(r"^```(?:json)?\s*(.*?)\s*```$", text, re.DOTALL)
        if fence:
            inner = fence.group(1).strip()
            try:
                return json.loads(inner)
            except json.JSONDecodeError:
                pass
        # 3. Первый сбалансированный JSON-объект в потоке текста
        start = text.find("{")
        end = text.find("}", start) if start >= 0 else -1
        while start >= 0 and end > start:
            candidate = text[start:end + 1]
            try:
                return json.loads(candidate)
            except json.JSONDecodeError:
                end = text.find("}", end + 1)
        raise json.JSONDecodeError("JSON не найден в ответе модели", text, 0)

    def close(self) -> None:
        self._client.close()
