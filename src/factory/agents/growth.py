"""Growth-агент (раздел 7) и генератор отчётов (раздел 8).

Жёсткое разделение: автоматизируются только черновики контента, публикация
требует гейта PUBLIC_COMMUNICATION (владелец), переговоры о деньгах — только
черновик, отправляет человек.
"""

from __future__ import annotations

import logging
from datetime import UTC, datetime

import httpx
from pydantic import BaseModel

from factory.agents.base import Agent
from factory.domain.gate import Gate
from factory.llm import LLMClient
from factory.services.mail import MailConfig
from factory.services.mail import send_message as send_mail
from factory.services.observation import (
    ObservationWindow,
    guard_recommendation,
)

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

    def __init__(
        self,
        llm: LLMClient,
        telegram_token: str = "",
        telegram_chat_id: str = "",
        timeout_seconds: float = 15.0,
        email_host: str = "",
        email_port: int = 587,
        email_user: str = "",
        email_password: str = "",
        email_from: str = "",
        email_to: str = "",
        mail: MailConfig | None = None,
    ):
        super().__init__(llm)
        self.name = "growth"
        self.telegram_token = telegram_token
        self.telegram_chat_id = telegram_chat_id
        self.timeout_seconds = timeout_seconds
        self.email_to = email_to
        # Отправка идёт через общий services/mail.py (TLS по порту, фолбэк порта,
        # честная диагностика). Старые email_* аргументы оставлены для совместимости.
        self.mail = mail or MailConfig(
            host=email_host,
            port=email_port,
            user=email_user,
            password=email_password,
            sender=email_from,
            timeout_seconds=timeout_seconds,
        )

    def draft_content(self, idea_title: str, platform: str = "telegram") -> ContentDraft:
        """Безопасный шаг: только черновик, ничего не публикуется."""
        prompt = (
            f"Сгенерируй черновик маркетингового поста для платформы {platform} "
            f"о продукте: {idea_title}. Верни JSON ContentDraft: platform, title, body, "
            "ai_disclosure_required (true), suggested_hashtags."
        )
        return self.llm.complete_json(prompt, schema=ContentDraft, provider=None, temperature=0.7)

    def draft_marketing_kit(
        self,
        idea_title: str,
        description: str = "",
        target_market: str = "",
    ) -> MarketingKit:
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

    def publish(self, draft: ContentDraft, gate: Gate) -> dict:
        """Публикация. Требует одобренного гейта PUBLIC_COMMUNICATION.

        Это enforced на уровне кода: без APPROVED гейта — PermissionDenied.
        Возвращает запись аудита (что, куда, когда) — её пишем в state.

        Если заданы telegram_token/chat_id — реальный вызов Bot API.
        Иначе dry-run: только лог + аудит-запись (dev/CI).
        """
        gate.ensure_approved(f"publish:{draft.platform}")

        record = {
            "platform": draft.platform,
            "title": draft.title,
            "gate_id": gate.gate_id,
            "ai_disclosure": draft.ai_disclosure_required,
            "published_at": datetime.now(UTC).isoformat(),
            "dry_run": True,
            "external_id": "",
        }

        if draft.platform == "telegram" and self.telegram_token and self.telegram_chat_id:
            record.update(self._publish_telegram(draft))
        elif draft.platform == "email" and self.mail.configured and self.email_to:
            record.update(self._publish_email(draft))

        logger.info(
            "Публикация черновика '%s' на %s (AI-раскрытие: %s, dry_run=%s)",
            draft.title, draft.platform, draft.ai_disclosure_required, record["dry_run"],
        )
        return record

    def _publish_telegram(self, draft: ContentDraft) -> dict:
        """Реальный вызов Telegram Bot API. Ошибки не роняют граф — пишем в аудит."""
        text = draft.body
        if draft.ai_disclosure_required:
            text = f"{text}\n\n🤖 Сгенерировано с помощью ИИ"
        try:
            with httpx.Client(timeout=self.timeout_seconds) as client:
                resp = client.post(
                    f"https://api.telegram.org/bot{self.telegram_token}/sendMessage",
                    json={
                        "chat_id": self.telegram_chat_id,
                        "text": text[:4096],
                        "disable_web_page_preview": True,
                    },
                )
            if resp.status_code != 200:
                logger.error("Telegram publish failed: %s %s", resp.status_code, resp.text[:200])
                return {"dry_run": False, "error": f"HTTP {resp.status_code}"}
            data = resp.json()
            return {
                "dry_run": False,
                "external_id": str(data.get("result", {}).get("message_id", "")),
            }
        except httpx.HTTPError as exc:
            logger.error("Telegram publish error: %s", exc)
            return {"dry_run": False, "error": str(exc)[:200]}

    def _publish_email(self, draft: ContentDraft) -> dict:
        """SMTP-рассылка после APPROVED гейта. Ошибки не роняют граф."""
        text = draft.body
        if draft.ai_disclosure_required:
            text = f"{text}\n\n🤖 Сгенерировано с помощью ИИ"

        result = send_mail(self.mail, to=self.email_to, subject=draft.title, body=text)
        if not result.get("ok"):
            logger.error("Email publish error: %s", result.get("error"))
            return {
                "dry_run": False,
                "error": str(result.get("error", ""))[:200],
                "message_id": result.get("message_id", ""),
            }
        return {
            "dry_run": False,
            "external_id": f"smtp:{self.email_to}",
            "message_id": result.get("message_id", ""),
            "smtp_port": result.get("port", 0),
            "smtp_mode": result.get("mode", ""),
        }


class ReportAgent(Agent):
    """Интерпретирует детерминированные метрики (раздел 8.1) — не выдумывает их."""

    def __init__(self, llm: LLMClient):
        super().__init__(llm)
        self.name = "reporter"

    def recommend(self, metrics: dict, window: ObservationWindow | None = None) -> dict:
        """LLM интерпретирует цифры и даёт рекомендацию continue/kill.

        Данные приходят строго из метрик; модель не имеет права их придумывать.
        Окно наблюдения (`window`) передаётся в промпт и проверяется после ответа:
        пока продукт живёт меньше недели, «kill» преждевременен — цифрам неоткуда
        было взяться (L23, инцидент real-10: dau=0/mrr=10 -> «kill» 0.85 в день релиза).
        """
        window_line = f"\nОкно наблюдения: {window.as_line()}." if window else ""
        prompt = (
            "Ты — аналитик. Ниже реальные метрики (детерминированный агрегатор). "
            "Не выдумывай числа. Дай рекомендацию: continue или kill, с confidence "
            "и обоснованием на цифрах. JSON: {recommendation, confidence, rationale}."
            " Если окно наблюдения ещё не набрано, kill не предлагай: нулевые метрики "
            "в первые дни означают отсутствие данных, а не провал продукта."
            f"\nМетрики: {metrics}"
            f"{window_line}"
        )
        resp = self.llm.complete_json(
            prompt,
            schema=self._Recommendation,
            provider=None,
            temperature=0.2,
        )
        rec = resp.model_dump()
        return guard_recommendation(rec, window) if window else rec

    class _Recommendation(BaseModel):
        recommendation: str  # continue | kill
        confidence: float
        rationale: str

    def daily_report(
        self,
        project_id: str,
        metrics: dict,
        recommendation: dict,
        window: ObservationWindow | None = None,
    ) -> str:
        """Человекочитаемый отчёт для владельца."""
        window_block = (
            f"Окно наблюдения: {window.as_line()}\n" if window else ""
        )
        guarded_block = (
            "⚠ Предохранитель окна наблюдения: вердикт LLM понижен до continue — "
            "судить о продукте по метрикам ещё рано.\n"
            if recommendation.get("guarded")
            else ""
        )
        return (
            f"📊 Ежедневный отчёт проекта {project_id}\n"
            f"Дата: {datetime.now(UTC).date().isoformat()}\n"
            f"{window_block}"
            f"Метрики: {metrics}\n"
            f"Рекомендация: {recommendation.get('recommendation')} "
            f"(уверенность {recommendation.get('confidence')})\n"
            f"Обоснование: {recommendation.get('rationale')}\n"
            f"{guarded_block}"
            f"⚠ Решение continue/kill принимает владелец (гейт KILL_CONTINUE)."
        )
