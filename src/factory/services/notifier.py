"""Уведомления владельцу: Telegram и Slack (webhook), фолбэк — лог.

В prod используется реальный Bot API; в dev — печать в лог/консоль, чтобы
не требовать ключей для локальной разработки.
"""

from __future__ import annotations

import logging

import httpx

logger = logging.getLogger("factory.notify")


class Notifier:
    def __init__(self, bot_token: str = "", chat_id: str = "", slack_webhook: str = ""):
        self.bot_token = bot_token
        self.chat_id = chat_id
        self.slack_webhook = slack_webhook

    @property
    def enabled(self) -> bool:
        return bool(self.bot_token and self.chat_id)

    def notify(self, message: str, markdown: bool = True) -> None:
        if not self.enabled:
            logger.info("[NOTIFY(dry)] %s", message)
            return
        try:
            url = f"https://api.telegram.org/bot{self.bot_token}/sendMessage"
            payload = {
                "chat_id": self.chat_id,
                "text": message,
                "disable_web_page_preview": True,
            }
            if markdown:
                payload["parse_mode"] = "Markdown"
            with httpx.Client(timeout=15.0) as client:
                r = client.post(url, json=payload)
            if r.status_code != 200:
                logger.error("Telegram send failed: %s %s", r.status_code, r.text[:200])
        except httpx.HTTPError as exc:
            logger.error("Telegram send error: %s", exc)

    def notify_gate(self, gate_id: str, project_id: str, description: str, extra: str = "") -> None:
        self.notify(
            f"⏳ *Гейт требует решения*: `{gate_id}`\n"
            f"Проект: `{project_id}`\n{description}\n{extra}"
        )
