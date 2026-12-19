"""Проспектинг: карты -> лиды -> персональные письма -> отправка под гейтом.

Три шага и три разных источника правды:

1. **Кого искать** — детерминированный сервис карт ([`PlacesSource`]):
   LLM не выдумывает предприятия, он получает готовые карточки.
2. **Что написать** — LLM (персонализация под карточку: название, город,
   категория). Текст — черновик, а не отправка.
3. **Можно ли отправить** — решает владелец: гейт `PUBLIC_COMMUNICATION`
   (`HUMAN_ONLY_GATES`, авто-одобрение не действует). Перед отправкой
   проверяется `GateRegistry.require(gate, "send_to_customer:<lead_id>")`
   и повторно `gate.ensure_approved(...)`, поэтому «ИИ пишет сам» возможно
   только с явного разрешения владельца — и только перечисленным в `.unlocks`
   адресатам.

Письмо отправляется только по корпоративному адресу из карточки и всегда
с возможностью отписаться (`List-Unsubscribe` + строка в теле): холодная
рассылка регулируется (GDPR/CAN-SPAM), поэтому opt-out — часть письма,
а не настройка.
"""

from __future__ import annotations

import logging
import re
import time
from datetime import UTC, datetime

from pydantic import BaseModel

from factory.agents.base import Agent
from factory.domain.gate import Gate
from factory.domain.lead import Lead
from factory.llm import LLMClient
from factory.services.mail import MailConfig, MailPool
from factory.services.mail import send_message as send_mail
from factory.services.optout import OptOutStore, email_domain
from factory.services.places import LeadQuery, PlacesSource
from factory.services.sentlog import (
    DuplicateContactError,
    LedgerError,
    SentLedger,
    ThrottledError,
)
from factory.services.templates import template_for
from factory.services.unsubscribe import unsubscribe_headers

logger = logging.getLogger("factory.agents.prospector")

# Обязательная часть письма: как отписаться. Без неё рассылка — спам.
OPT_OUT_LINE = "Ответьте на это письмо словом «отписаться» — удалим адрес из списка."
AI_DISCLOSURE_LINE = "🤖 Письмо подготовлено с помощью ИИ; отправил его владелец продукта."
OPT_OUT_MAILTO = "mailto:unsubscribe@example.com?subject=unsubscribe"


class OutreachMessage(BaseModel):
    """Черновик письма предприятию (генерируется LLM, ничего не отправляет)."""

    subject: str = ""
    body: str = ""
    ai_disclosure: bool = True


class Prospector(Agent):
    """Ищет предприятия на карте и пишет им — но только с разрешения владельца."""

    def __init__(
        self,
        llm: LLMClient,
        places: PlacesSource | None = None,
        optout: OptOutStore | None = None,
        timeout_seconds: float = 15.0,
        email_host: str = "",
        email_port: int = 587,
        email_user: str = "",
        email_password: str = "",
        email_from: str = "",
        mail: MailConfig | None = None,
        mail_pool: MailPool | None = None,
        sent: SentLedger | None = None,
        cooldown_days: int = 30,
        daily_limit: int = 40,
        domain_limit: int = 3,
        send_delay_seconds: float = 0.0,
        project_id: str = "",
        enricher: object | None = None,
        directories: object | None = None,
        unsubscribe_secret: str = "",
        unsubscribe_base_url: str = "",
    ):
        super().__init__(llm)
        self.name = "prospector"
        self.places = places or PlacesSource()
        # Список отказов: проверяется до отправки и при подборе лидов.
        self.optout = optout or OptOutStore()
        self.timeout_seconds = timeout_seconds
        self.project_id = project_id
        # Общий журнал отправок: «кому уже писали» переживает перезапуск и
        # связывает проекты (state["outreach_log"] живёт только в одном потоке).
        settings = getattr(llm, "settings", None)
        self.sent = sent or SentLedger(
            getattr(settings, "outreach_sent_path", "") if settings else "",
        )
        # Троттлинг: пауза между письмами + лимиты на сутки и на домен.
        self.cooldown_days = int(cooldown_days)
        self.daily_limit = max(1, int(daily_limit))
        self.domain_limit = max(1, int(domain_limit))
        self.send_delay_seconds = max(0.0, float(send_delay_seconds))
        # Обогащение контактов (e-mail с сайта предприятия). None -> выключено.
        self.enricher = enricher
        # Второй источник лидов: справочники 2GIS/Yelp (services/directories.py).
        self.directories = directories
        # Один и тот же надёжный SMTP-путь, что и у GrowthAgent: TLS по порту,
        # повтор на втором порту, Message-ID/Date в письме.
        self.mail = mail or MailConfig(
            host=email_host,
            port=email_port,
            user=email_user,
            password=email_password,
            sender=email_from,
            timeout_seconds=timeout_seconds,
        )
        # Пул ящиков: ротация между несколькими отправителями. Один ящик — пул
        # из одного элемента, поведение прежнее.
        self.mail_pool = mail_pool or MailPool(self.mail)
        # Отписка в один клик: подписанная ссылка в `List-Unsubscribe`.
        self.unsubscribe_secret = str(
            unsubscribe_secret or getattr(settings, "unsubscribe_secret", "") or "",
        )
        self.unsubscribe_base_url = str(
            unsubscribe_base_url or getattr(settings, "unsubscribe_base_url", "") or "",
        )

    # ------------------------------------------------------------------ leads

    def plan_leads(self, query: LeadQuery) -> list[Lead]:
        """Кого искать — решают карты и справочники, не LLM. Никогда не бросает."""
        try:
            leads = list(self.places.search(query))
        except Exception as exc:  # noqa: BLE001 — продвижение не роняет граф
            logger.warning("Поиск лидов не выполнен: %s", exc)
            leads = []
        leads = self._with_directories(leads, query)
        leads = self._enriched(leads)
        leads = self._without_opted_out(leads)
        self.log("лиды: %d (%s)", len(leads), query.osm_tag)
        return leads

    def _with_directories(self, leads: list[Lead], query: LeadQuery) -> list[Lead]:
        """Второй источник лидов (2GIS/Yelp) + обогащение уже найденных карточек.

        Справочники знают сайты, телефоны и e-mail там, где в OSM пусто.
        Дубли отсекаются по адресу, а без адреса — по названию в том же городе:
        одно предприятие не должно прийти двум лидам и получить два письма.
        """
        source = self.directories
        search = getattr(source, "search", None)
        if not callable(search):
            return leads
        try:
            extra = search(query) or []
        except Exception as exc:  # noqa: BLE001 — справочник не роняет граф
            logger.warning("Справочники не ответили: %s", exc)
            return leads
        seen_email = {lead.email.lower() for lead in leads if lead.email}
        seen_name = {self._name_key(lead) for lead in leads}
        merged = list(leads)
        for lead in extra:
            if not isinstance(lead, Lead):
                continue
            email = (lead.email or "").lower()
            key = self._name_key(lead)
            if (email and email in seen_email) or (not email and key in seen_name):
                continue
            if email:
                seen_email.add(email)
            seen_name.add(key)
            merged.append(lead)
        enrich = getattr(source, "enrich", None)
        if extra and callable(enrich):
            merged = [enrich(lead) for lead in merged]
            self.log("справочники: +%d лидов", len(merged) - len(leads))
        return merged

    @staticmethod
    def _name_key(lead: Lead) -> str:
        """Ключ дедупликации «название + город» без кавычек и пунктуации."""
        text = re.sub(r"[^a-zа-яё0-9]+", " ", (lead.name or "").lower())
        return f"{' '.join(text.split())}|{(lead.city or '').lower()}"

    def _enriched(self, leads: list[Lead]) -> list[Lead]:
        """Дозаполнить контакты с сайтов предприятий (если обогащение включено).

        Лид с одним лишь `website` раньше оставался `channel_unsupported`.
        Разбор сайта (`mailto:` + страница контактов) добавляет адрес и
        помечает `email_source`; сбой сети лид не портит.
        """
        if self.enricher is None:
            return leads
        enrich = getattr(self.enricher, "enrich", None)
        if not callable(enrich):
            return leads
        return [enrich(lead) for lead in leads]

    def _without_opted_out(self, leads: list[Lead]) -> list[Lead]:
        """Не тратить черновики на тех, кто уже отказался (fail-closed).

        Нечитаемый список отказов -> не берём никого: «не смогли проверить»
        трактуется как «нельзя писать».
        """
        kept: list[Lead] = []
        for lead in leads:
            if not lead.email:
                kept.append(lead)
                continue
            try:
                suppressed = self.optout.is_suppressed(lead.email)
            except Exception as exc:  # noqa: BLE001 — стор недоступен: писем не будет
                logger.error("Список отказов не прочитан (%s): лиды не берутся", exc)
                return []
            if suppressed:
                logger.info("Лид %s в списке отказов — пропускаем", lead.lead_id)
                continue
            kept.append(lead)
        return kept

    # ----------------------------------------------------------------- drafts

    def draft_message(
        self,
        lead: Lead,
        product_title: str,
        description: str = "",
        sender: str = "",
    ) -> OutreachMessage:
        """Персональное письмо одному предприятию (черновик, без отправки).

        Категория предприятия выбирает шаблон ([`template_for`]): цветочной
        лавке и стоматологии пишут по-разному. Шаблон — рамка для LLM (тон,
        структура, призыв) и одновременно фолбэк: без LLM письмо всё равно
        осмысленное, а не «предложение для {название}».
        """
        template = template_for(lead.category)
        prompt = (
            "Ты — основатель продукта, который пишет короткое письмо предприятию "
            "по делу. Без выдуманных фактов: используй только данные карточки.\n"
            f"Тип предприятия: {template.title}\n"
            f"Каркас письма (держи тон и структуру, но не копируй дословно):\n"
            f"  вступление: {template.opening}\n"
            f"  довод: {template.pitch}\n"
            f"  призыв: {template.cta}\n"
            f"Продукт: {product_title}\n"
            f"Описание: {description[:300]}\n"
            f"Предприятие: {lead.name}\n"
            f"Категория: {lead.category or 'не указана'}\n"
            f"Город: {lead.city or 'не указан'}\n"
            f"Адрес: {lead.address or 'не указан'}\n"
            f"Подпись: {sender or 'владелец продукта'}\n"
            "Верни JSON OutreachMessage: subject (до 120 символов), "
            "body (до 1200 символов, 2 абзаца, без капса и без спама), "
            "ai_disclosure (true)."
        )
        try:
            message = self.llm.complete_json(
                prompt, schema=OutreachMessage, provider=None, temperature=0.6
            )
        except Exception as exc:  # noqa: BLE001 — письмо не критично для пайплайна
            logger.warning("Письмо для лида %s не сгенерировано: %s", lead.lead_id, exc)
            return self._fallback_message(lead, template, product_title, description, sender)
        if not isinstance(message, OutreachMessage):
            message = OutreachMessage()
        subject = (message.subject or "").strip()[:150]
        body = (message.body or "").strip()[:2000]
        if not subject or not body:
            # LLM вернул полупустой JSON — дособерём шаблоном, а не отправим «».
            fallback = self._fallback_message(
                lead, template, product_title, description, sender,
            )
            subject = subject or fallback.subject
            body = body or fallback.body
        return OutreachMessage(subject=subject, body=body, ai_disclosure=True)

    @staticmethod
    def _fallback_message(
        lead: Lead,
        template: object,
        product_title: str,
        description: str,
        sender: str,
    ) -> OutreachMessage:
        """Детерминированное письмо по шаблону категории (без LLM)."""
        render = getattr(template, "render", None)
        if callable(render):
            subject, body = render(
                name=lead.name,
                city=lead.city,
                product=product_title,
                description=description,
                sender=sender,
            )
            return OutreachMessage(subject=subject, body=body, ai_disclosure=True)
        return OutreachMessage(
            subject=f"{product_title} — предложение для {lead.name}",
            body=(
                f"Здравствуйте!\n\nМы делаем {product_title}. "
                f"{description[:300]}\n\nЕсли актуально — ответьте на письмо."
            ),
            ai_disclosure=True,
        )

    # ------------------------------------------------------------------- send

    def send(self, message: OutreachMessage, lead: Lead, gate: Gate) -> dict:
        """Отправка письма. Требует APPROVED гейта PUBLIC_COMMUNICATION.

        `gate.ensure_approved()` — последняя линия защиты: без одобрения
        владельца и без `send_to_customer:<lead_id>` в `unlocks` — PermissionDenied.
        Затем — список отказов: адрес, попросивший не писать, блокируется
        `SuppressedError` даже при одобренном гейте (fail-closed).
        Потом — троттлинг и общий журнал отправок: повтор адресату в пределах
        cooldown (`DuplicateContactError`) и исчерпанный лимит на сутки/домен
        (`ThrottledError`).
        Без настроенного SMTP или без корпоративного e-mail — dry-run:
        письмо пишется в аудит, наружу ничего не уходит.
        """
        action = lead.contact_action
        gate.ensure_approved(action)
        if lead.email:
            self.optout.check(lead.email)
        self._guard_sending(lead)

        body = message.body
        if OPT_OUT_LINE not in body:
            body = f"{body}\n\n{OPT_OUT_LINE}"
        if message.ai_disclosure and AI_DISCLOSURE_LINE not in body:
            body = f"{body}\n\n{AI_DISCLOSURE_LINE}"

        record: dict = {
            "platform": "email" if lead.can_email else lead.contact_channel,
            "lead_id": lead.lead_id,
            "lead": lead.name,
            "project_id": self.project_id,
            "to": lead.email,
            "title": message.subject,
            "gate_id": gate.gate_id,
            "action": action,
            "ai_disclosure": message.ai_disclosure,
            "published_at": datetime.now(UTC).isoformat(),
            "dry_run": True,
            "external_id": "",
            "source_url": lead.source_url,
            "license": lead.license,
        }
        if lead.can_email and self.mail_pool.configured:
            record.update(self._send_email(lead, message, body))
        self._journal(lead, record)

        self.log(
            "письмо лиду %s (%s): dry_run=%s",
            lead.name, lead.contact_channel, record["dry_run"],
        )
        return record

    def _guard_sending(self, lead: Lead) -> None:
        """Троттлинг и общий журнал: можно ли писать этому адресату сейчас.

        Три предохранителя, все fail-closed: cooldown по адресу (этому уже
        писали), суточный лимит ящика и лимит на домен (`*@shop.ru` — один
        домен). Нечитаемый журнал трактуется как «нельзя писать», а не
        «на всякий случай отправим».
        """
        if not lead.email:
            return
        try:
            last = self.sent.already_sent(lead.email, self.cooldown_days)
            if last:
                raise DuplicateContactError(
                    f"{lead.email}: письмо уже отправлялось "
                    f"{str(last.get('sent_at', ''))[:10]} "
                    f"(cooldown {self.cooldown_days} дн.)",
                )
            if self.sent.count_today() >= self.daily_limit:
                raise ThrottledError(
                    f"суточный лимит писем исчерпан ({self.daily_limit} в сутки)",
                )
            domain = email_domain(lead.email)
            if domain and self.sent.count_today_domain(domain) >= self.domain_limit:
                raise ThrottledError(
                    f"лимит писем на домен {domain} исчерпан ({self.domain_limit} в сутки)",
                )
        except LedgerError as exc:
            raise ThrottledError(
                f"журнал отправок недоступен ({exc}) — отправка запрещена",
            ) from exc

    def _journal(self, lead: Lead, record: dict) -> None:
        """Записать попытку в общий журнал и выдержать паузу между письмами.

        Журнал — про «кому уже писали»: dry-run попадает туда с флагом и в
        лимиты не считается. Пауза (`outreach_send_delay_seconds`) нужна только
        при реальной отправке: именно она не даёт ящику улететь в спам-листы.
        """
        if not lead.email:
            return
        try:
            self.sent.record(
                lead.email,
                lead_id=lead.lead_id,
                project_id=self.project_id,
                subject=str(record.get("title", "")),
                dry_run=bool(record.get("dry_run", True)),
                status="error" if record.get("error") else "sent",
                message_id=str(record.get("message_id", "")),
                sender=str(record.get("sender", "")),
            )
        except Exception as exc:  # noqa: BLE001 — журнал не роняет граф
            logger.error("Журнал отправок не записан (%s): %s", lead.email, exc)
            return
        real = not record.get("dry_run") and not record.get("error")
        if real and self.send_delay_seconds > 0:
            time.sleep(self.send_delay_seconds)

    def _send_email(self, lead: Lead, message: OutreachMessage, body: str) -> dict:
        """SMTP-отправка одному адресату. Ошибки не роняют граф — идут в аудит.

        Вся сеть и TLS — в [`services/mail.py`]: один путь для проспектинга и
        для публикаций Growth-агента (TLS по порту, повтор на втором порту,
        `Message-ID`, `Date`, честный текст ошибки).

        Ящик выбирает пул ([`MailPool.pick`](src/factory/services/mail.py)):
        наименее загруженный за сутки отправитель — так несколько ящиков
        делят нагрузку и не улетают в спам-листы поодиночке. Заголовки
        отписки собирает [`unsubscribe_headers`](src/factory/services/unsubscribe.py):
        с секретом — рабочая ссылка «в один клик» (`List-Unsubscribe-Post`),
        без него — только `mailto:`.
        """
        cfg = self.mail_pool.pick(self.sent)
        if cfg is None:  # пул пуст — письмо не уходит, остаётся dry-run
            return {"dry_run": True}
        headers = unsubscribe_headers(
            lead.email,
            base_url=self.unsubscribe_base_url,
            secret=self.unsubscribe_secret,
            mailto=OPT_OUT_MAILTO,
        )
        result = send_mail(
            cfg,
            to=lead.email,
            subject=message.subject,
            body=body,
            headers=headers,
        )
        if result.get("ok"):
            return {
                "dry_run": False,
                "external_id": f"smtp:{lead.email}",
                "message_id": result.get("message_id", ""),
                "smtp_port": result.get("port", 0),
                "smtp_mode": result.get("mode", ""),
                "sender": cfg.sender,
                "account": cfg.host,
            }
        logger.error("Отправка письма лиду %s не удалась: %s", lead.lead_id, result.get("error"))
        return {
            "dry_run": False,
            "error": str(result.get("error", ""))[:200],
            "message_id": result.get("message_id", ""),
            "sender": cfg.sender,
            "account": cfg.host,
        }
