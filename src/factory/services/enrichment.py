"""Обогащение контактов: e-mail с сайта предприятия (раздел 7.4).

В OSM у части предприятий нет тега `email`/`contact:email`, зато есть
`website`. Такие лиды получали `channel_unsupported`: карточка есть, а письмо
готовить некуда. Здесь — детерминированный разбор сайта: ссылки `mailto:` на
главной странице и на странице контактов («контакты», «contact», «about»).
LLM не участвует: адрес либо опубликован владельцем бизнеса на своём сайте,
либо его нет.

Правила:

* берём только адрес, который владелец сам выложил на сайте (`mailto:` или
  текст страницы) — никаких догадок вроде `info@` из домена;
* отбрасываем картинки, «noreply», служебные и заглушечные адреса
  (`example.com`, `sentry.io`, `wixpress.com`);
* лид без сайта и лид с уже известным адресом не трогаем;
* сеть может быть недоступна: `enrich()` никогда не бросает исключение,
  лид возвращается как был — с `channel_unsupported`, а не с мусором.
"""

from __future__ import annotations

import logging
import re
from urllib.parse import urljoin, urlsplit

import httpx

from factory.domain.lead import Lead

logger = logging.getLogger("factory.services.enrichment")

EMAIL_RE = re.compile(r"[A-Za-z0-9._%+\-]+@[A-Za-z0-9.\-]+\.[A-Za-z]{2,}")
MAILTO_RE = re.compile(r"mailto:([^\"'<>\s?]+)", re.IGNORECASE)
HREF_RE = re.compile(r"href=[\"']([^\"']+)[\"']", re.IGNORECASE)

# Подсказки в ссылке/тексте: где владелец обычно публикует почту.
CONTACT_HINTS = ("contact", "kontakt", "контакт", "about", "o-nas", "связ")
# Типовые пути страницы контактов, если ссылок в разметке не нашлось.
CONTACT_PATHS = ("/contact", "/contacts", "/kontakty", "/about")

# Служебные и мусорные адреса: это не канал для делового письма.
JUNK_LOCAL = (
    "noreply", "no-reply", "donotreply", "do-not-reply", "mailer-daemon",
    "postmaster", "abuse", "webmaster", "support@sentry", "wordpress",
)
JUNK_DOMAINS = (
    "example.com", "example.org", "example.net", "sentry.io", "sentry-next.wixpress.com",
    "wixpress.com", "domain.com", "yourdomain.com", "site.com",
)
# Хвосты картинок/файлов, которые ловятся регуляркой как «адрес».
JUNK_SUFFIXES = (".png", ".jpg", ".jpeg", ".gif", ".webp", ".svg", ".css", ".js")

MAX_HTML_BYTES = 200_000
USER_AGENT = "Mozilla/5.0 (compatible; FactoryBot/1.0; +contact enrichment)"


def _is_junk(email: str) -> bool:
    addr = email.strip().lower()
    if "@" not in addr or len(addr) > 160:
        return True
    local, _, domain = addr.partition("@")
    if not local or "." not in domain:
        return True
    if any(addr.endswith(suffix) for suffix in JUNK_SUFFIXES):
        return True
    if any(junk in local for junk in JUNK_LOCAL):
        return True
    return any(domain == junk or domain.endswith("." + junk) for junk in JUNK_DOMAINS)


def find_email(html: str) -> str:
    """Первый пригодный адрес из HTML (`mailto:` приоритетнее текста)."""
    for match in MAILTO_RE.finditer(html or ""):
        candidate = match.group(1).strip().lower()
        if not _is_junk(candidate):
            return candidate
    for match in EMAIL_RE.finditer(html or ""):
        candidate = match.group(0).strip().lower()
        if not _is_junk(candidate):
            return candidate
    return ""


def contact_links(html: str, base_url: str) -> list[str]:
    """Ссылки на страницы контактов из разметки (по подсказкам в href)."""
    found: list[str] = []
    for raw in HREF_RE.findall(html or ""):
        href = raw.strip()
        if not href or href.startswith(("#", "mailto:", "tel:", "javascript:")):
            continue
        low = href.lower()
        if not any(hint in low for hint in CONTACT_HINTS):
            continue
        absolute = urljoin(base_url, href)
        if absolute not in found and absolute != base_url:
            found.append(absolute)
    return found


def _origin(website: str) -> str:
    """Сайт из карточки -> абсолютный URL главной (без схемы -> https)."""
    raw = str(website or "").strip()
    if not raw:
        return ""
    if not raw.startswith(("http://", "https://")):
        raw = "https://" + raw.lstrip("/")
    parts = urlsplit(raw)
    if not parts.netloc:
        return ""
    return f"{parts.scheme}://{parts.netloc}"


class LeadEnricher:
    """Достаёт корпоративный e-mail с сайта предприятия (без LLM)."""

    def __init__(self, timeout_seconds: float = 8.0, max_pages: int = 3):
        self.timeout_seconds = max(1.0, float(timeout_seconds))
        self.max_pages = max(1, int(max_pages))

    def enrich(self, lead: Lead) -> Lead:
        """Заполнить `email`/`email_source`, если в карточке был только сайт.

        Никогда не бросает: сбой сети или разметки возвращает лид как был.
        """
        if lead.email or not lead.website:
            return lead
        origin = _origin(lead.website)
        if not origin:
            return lead
        fetched = 0
        try:
            home = self._fetch(origin)
            fetched += 1
            email = find_email(home)
            if email:
                return self._apply(lead, email, "website")
            candidates = contact_links(home, origin)
            candidates.extend(
                origin + path for path in CONTACT_PATHS if origin + path not in candidates
            )
            for url in candidates[: max(0, self.max_pages - fetched)]:
                page = self._fetch(url)
                email = find_email(page)
                if email:
                    return self._apply(lead, email, "contact_page")
        except Exception as exc:  # noqa: BLE001 — сеть не должна ронять проспектинг
            logger.warning("Обогащение лида %s не удалось: %s", lead.lead_id, exc)
        return lead

    # ------------------------------------------------------------ внутреннее

    def _apply(self, lead: Lead, email: str, source: str) -> Lead:
        lead.email = email
        lead.email_source = source
        logger.info("Лид %s: e-mail %s найден на сайте (%s)", lead.lead_id, email, source)
        return lead

    def _fetch(self, url: str) -> str:
        """HTML страницы. Любая ошибка -> пустая строка (не исключение)."""
        try:
            with httpx.Client(
                timeout=self.timeout_seconds,
                follow_redirects=True,
                headers={"User-Agent": USER_AGENT},
            ) as client:
                resp = client.get(url)
            if resp.status_code != 200:
                return ""
            return resp.text[:MAX_HTML_BYTES]
        except httpx.HTTPError as exc:
            logger.info("Страница %s не получена: %s", url, exc)
            return ""
