"""Клиент LLM с мультипровайдерной поддержкой и mock-режимом.

Провайдеры реализуют OpenAI-совместимый /v1/chat/completions. В mock-режиме
возвращаются детерминированные заглушки — это позволяет прогонять весь граф
(и тесты) без API-ключей и денег.
"""

from __future__ import annotations

import json
import logging
import re
from dataclasses import dataclass, field
from typing import Any

import httpx
from pydantic import BaseModel

from factory.config import Settings
from factory.domain.llm import ProviderConfig, ProviderUsage, Tier, today_str

logger = logging.getLogger("factory.llm")


class LLMError(Exception):
    """Ошибка вызова LLM (таймаут, rate-limit, некорректный ответ)."""


class StructuredOutputError(LLMError):
    """Модель вернула невалидный/неструктурированный ответ."""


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

    def __init__(self, settings: Settings):
        self.settings = settings
        self._client = httpx.Client(timeout=120.0)
        # провайдер -> ProviderConfig
        self._providers: dict[str, ProviderConfig] = {}
        self._load_providers()
        # провайдер -> ProviderUsage (в памяти; прод-версия читает счётчики из БД)
        self._usage: dict[str, ProviderUsage] = {}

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
            "kimi": (
                self.settings.kimi.base_url,
                self.settings.kimi.api_key,
                self.settings.kimi.model,
                self.settings.kimi.tier,
                self.settings.kimi.cost_per_1m_input_usd,
                self.settings.kimi.free_daily_requests_limit,
                self.settings.kimi.free_daily_tokens_limit,
            ),
        }
        is_real = self.settings.llm_backend == "real"
        for name, (url, key, model, tier, cost, req_limit, tok_limit) in spec.items():
            if not (url and model):
                continue
            self._providers[name] = ProviderConfig(
                name=name,
                base_url=url,
                api_key=key,
                model=model,
                enabled=bool(key) if is_real else True,  # mock: провайдеры "доступны"
                tier=Tier(tier),
                cost_per_1m_input_usd=cost,
                free_daily_requests_limit=req_limit,
                free_daily_tokens_limit=tok_limit,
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

        if provider:
            cfg = self._providers.get(provider)
            if not cfg or not cfg.enabled:
                raise LLMError(f"Провайдер '{provider}' не настроен или отключён")
        else:
            cfg = next((c for c in self._providers.values() if c.enabled), None)
            if not cfg:
                raise LLMError("Нет доступных LLM-провайдеров (llm_backend=real, но все выключены)")

        return self._real_chat(cfg, messages, temperature=temperature, json_mode=json_mode)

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
        last_err: Exception | None = None
        for attempt in range(max_retries + 1):
            resp = self.chat(messages, provider=provider, temperature=temperature, json_mode=True)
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
                messages = messages[:1] + [
                    {
                        "role": "user",
                        "content": (
                            f"Предыдущий ответ не прошёл валидацию: {exc}\n"
                            "Верни исправленный JSON строго по схеме, соблюдая все ограничения длины "
                            "и не добавляя лишних полей."
                        ),
                    }
                ]
        raise StructuredOutputError(
            f"Провайдер {resp.provider}: не удалось распарсить/валидировать JSON после "
            f"{max_retries + 1} попыток: {last_err}"
        ) from last_err

    # ------------------------------------------------------------------ usage

    def usage(self, provider: str | None = None) -> dict[str, ProviderUsage]:
        if provider:
            return {provider: self._usage.get(provider, ProviderUsage(provider=provider, date=today_str()))}
        return dict(self._usage)

    def provider_config(self, name: str) -> ProviderConfig | None:
        """Конфигурация провайдера (для Budget Router и тестов)."""
        return self._providers.get(name)

    def spend_today_usd(self) -> float:
        return round(
            sum(u.est_cost_usd for u in self._usage.values() if u.date == today_str()),
            6,
        )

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
            "temperature": temperature,
        }
        if json_mode:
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

        try:
            resp = self._client.post(url, json=payload, headers=headers)
        except httpx.HTTPError as exc:
            # Transient сетевые сбои (обрыв соединения) случаются у реальных провайдеров
            # чаще, чем хотелось бы; одна повторная попытка достойна стоимости вызова.
            try:
                resp = self._client.post(url, json=payload, headers=headers)
            except httpx.HTTPError as exc2:
                self._record(cfg, tokens=0, cost=0.0)
                raise LLMError(f"{cfg.name}: сеть/HTTP: {exc2}") from exc2
            logger.info("%s: сетевой сбой при первом запросе, повтор успешен", cfg.name)

        if resp.status_code == 429:
            self._record(cfg, tokens=0, cost=0.0)
            raise LLMError(f"{cfg.name}: rate-limit (429)")
        if resp.status_code >= 400:
            self._record(cfg, tokens=0, cost=0.0)
            raise LLMError(f"{cfg.name}: HTTP {resp.status_code}: {resp.text[:300]}")

        try:
            data = resp.json()
        except ValueError as exc:
            raise LLMError(f"{cfg.name}: ответ не JSON: {resp.text[:200]}") from exc

        content = data["choices"][0]["message"]["content"]
        usage = data.get("usage", {})
        in_tokens = int(usage.get("prompt_tokens", 0) or 0)
        self._record(cfg, tokens=in_tokens, cost=in_tokens / 1_000_000 * cfg.cost_per_1m_input_usd)
        return LLMResponse(
            content=content,
            provider=cfg.name,
            model=cfg.model,
            usage=usage,
            cost_usd=in_tokens / 1_000_000 * cfg.cost_per_1m_input_usd,
            raw=data,
        )

    def _record(self, cfg: ProviderConfig, tokens: int, cost: float) -> None:
        day = today_str()
        u = self._usage.setdefault(cfg.name, ProviderUsage(provider=cfg.name, date=day))
        if u.date != day:
            u = ProviderUsage(provider=cfg.name, date=day)
            self._usage[cfg.name] = u
        u.requests_used += 1
        u.tokens_used += tokens
        u.est_cost_usd = round(u.est_cost_usd + cost, 6)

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
                        "telegram_post": "Запускаем трекер тренировок! Планируйте пробежки и следите за прогрессом.",
                        "landing_headline": "Тренируйтесь с умом",
                        "landing_subheadline": "AI-ассистент для бега и планов тренировок",
                        "producthunt_description": "Минималистичный планировщик беговых тренировок с AI-ассистентом.",
                        "email_subject": "Ваш личный AI-тренер готов",
                        "email_body": "Привет! Познакомьтесь с трекером тренировок — вашим AI-ассистентом для бега.",
                        "target_audience": "Бегуны-любители 25-40 лет",
                        "suggested_hashtags": ["#running", "#fitness"],
                    },
                    ensure_ascii=False,
                )
            if "patch" in low or "diff" in low or "git apply" in low:
                # Если задача про hero/форму — модифицируем существующий index.html,
                # иначе создаём файл. Оба патча валидны для `git apply`.
                if "hero" in low or "форм" in low:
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
            if "task" in low or "plan" in low or "architecture" in low:
                return json.dumps(
                    {
                        "architecture_summary": "Статический лендинг с простой формой и Backendless-стеком.",
                        "tech_stack": ["html", "css", "js", "netlify"],
                        "tasks": [
                            {
                                "task_id": "T1",
                                "title": "Скелет проекта: index.html + структура папок",
                                "description": "Создать index.html, css/, js/, README.",
                                "depends_on": [],
                                "acceptance_criteria": ["index.html существует", "структура папок на месте"],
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
            if "idea" in low or "product" in low or "иде" in low:
                return json.dumps(
                    {
                        "idea_id": "mock-idea-0001",
                        "title": "Планировщик тренировок для бегунов",
                        "description": "Минималистичный трекер беговых тренировок с планами и статистикой.",
                        "target_market": "Бегуны-любители, 25-40 лет",
                        "revenue_estimate_monthly_usd": {"low": 100, "mid": 400, "high": 1500},
                        "effort_estimate_days": 14,
                        "competition_score": 0.6,
                        "confidence": 0.7,
                        "source_signals": ["https://example.com/signal-1"],
                    },
                    ensure_ascii=False,
                )
            if "метрик" in low or "analyst" in low or "аналитик" in low:
                return json.dumps(
                    {
                        "recommendation": "continue",
                        "confidence": 0.8,
                        "rationale": "Метрики стабильны, выручка растёт, маркетинговых итераций меньше лимита.",
                    },
                    ensure_ascii=False,
                )
        # Свободный текст (диагноз, комментарии)
        return "Мок-ответ: задача выполняется детерминированно. Подробности в state.json."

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
        for name, field in schema.model_fields.items():
            if name not in result or not isinstance(result[name], str):
                continue
            length = getattr(field, "max_length", None)
            if length is None:
                for meta in field.metadata:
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
