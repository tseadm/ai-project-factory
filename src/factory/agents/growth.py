"""Growth-агент (раздел 7) и генератор отчётов (раздел 8).

Жёсткое разделение: автоматизируются только черновики контента, публикация
требует гейта PUBLIC_COMMUNICATION (владелец), переговоры о деньгах — только
черновик, отправляет человек.
"""

from __future__ import annotations

import logging
from datetime import UTC, datetime

from pydantic import BaseModel

from factory.agents.base import Agent
from factory.domain.gate import Gate, GateType
from factory.llm import LLMClient

logger = logging.getLogger("factory.agents.growth")


class ContentDraft(BaseModel):
    """Черновик контента: разрешено генерировать без гейта (не публиковать)."""

    platform: str
    title: str
    body: str
    ai_disclosure_required: bool = True
    suggested_hashtags: list[str] = []


class MarketingKit(BaseModel):
    """Полный набор маркетинговых черновиков (Фаза 4).

    Все платформы генерируются одним проходом; публикация каждой — только
    через гейт PUBLIC_COMMUNICATION (enforced на уровне кода).
    """

    product_name: str
    tagline: str
    telegram_post: str
    landing_headline: str
    landing_subheadline: str
    producthunt_description: str
    email_subject: str
    email_body: str
    target_audience: str
    suggested_hashtags: list[str] = []


class GrowthAgent(Agent):
    """Генерирует черновики контента. Публикация — только через гейт PUBLIC_COMMUNICATION."""

    def __init__(self, llm: LLMClient):
        super().__init__(llm)
        self.name = "growth"

    def draft_content(self, idea_title: str, platform: str = "telegram") -> ContentDraft:
        """Безопасный шаг: только черновик, ничего не публикуется."""
        prompt = (
            f"Сгенерируй черновик маркетингового поста для платформы {platform} "
            f"о продукте: {idea_title}. Верни JSON ContentDraft: platform, title, body, "
            "ai_disclosure_required (true), suggested_hashtags."
        )
        return self.llm.complete_json(prompt, schema=ContentDraft, provider=None, temperature=0.7)

    def draft_marketing_kit(self, idea_title: str, description: str = "", target_market: str = "") -> MarketingKit:
        """Полный маркетинговый комплект (лендинг, Telegram, PH, email).

        Только черновики — ничего не публикуется. Гейт требуется на публикацию.
        """
        prompt = (
            f"Сгенерируй полный маркетинговый комплект для продукта: {idea_title}.\n"
            f"Описание: {description[:300]}\nЦелевой рынок: {target_market[:120]}\n"
            "Верни JSON MarketingKit: product_name, tagline, telegram_post (до 400 символов), "
            "landing_headline, landing_subheadline, producthunt_description (до 260 символов), "
            "email_subject, email_body, target_audience, suggested_hashtags."
        )
        return self.llm.complete_json(prompt, schema=MarketingKit, provider=None, temperature=0.7)

    def publish(self, draft: ContentDraft, gate: Gate) -> None:
        """Публикация. Требует одобренного гейта PUBLIC_COMMUNICATION.

        Это enforced на уровне кода: без APPROVED гейта — PermissionDenied.
        """
        gate.ensure_approved(f"publish:{draft.platform}")
        logger.info("Публикация черновика '%s' на %s (AI-раскрытие: %s)",
                    draft.title, draft.platform, draft.ai_disclosure_required)


class ReportAgent(Agent):
    """Интерпретирует детерминированные метрики (раздел 8.1) — не выдумывает их."""

    def __init__(self, llm: LLMClient):
        super().__init__(llm)
        self.name = "reporter"

    def recommend(self, metrics: dict) -> dict:
        """LLM интерпретирует цифры и даёт рекомендацию continue/kill.

        Данные приходят строго из метрик; модель не имеет права их придумывать.
        """
        prompt = (
            "Ты — аналитик. Ниже реальные метрики (детерминированный агрегатор). "
            "Не выдумывай числа. Дай рекомендацию: continue или kill, с confidence "
            "и обоснованием на цифрах. JSON: {recommendation, confidence, rationale}."
            f"\nМетрики: {metrics}"
        )
        resp = self.llm.complete_json(prompt, schema=self._Recommendation, provider=None, temperature=0.2)
        return resp.model_dump()

    class _Recommendation(BaseModel):
        recommendation: str  # continue | kill
        confidence: float
        rationale: str

    def daily_report(self, project_id: str, metrics: dict, recommendation: dict) -> str:
        """Человекочитаемый отчёт для владельца."""
        return (
            f"📊 Ежедневный отчёт проекта {project_id}\n"
            f"Дата: {datetime.now(UTC).date().isoformat()}\n"
            f"Метрики: {metrics}\n"
            f"Рекомендация: {recommendation.get('recommendation')} "
            f"(уверенность {recommendation.get('confidence')})\n"
            f"Обоснование: {recommendation.get('rationale')}\n"
            f"⚠ Решение continue/kill принимает владелец (гейт KILL_CONTINUE)."
        )
