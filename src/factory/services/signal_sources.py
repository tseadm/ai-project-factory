"""Реальные источники сигналов для Idea Scout-агентов (раздел 2.1).

Скауты раньше полагались только на собственную "фантазию" LLM. Эта сборка
подтягивает живые сигналы из открытых источников (без ключей), чтобы идеи
опирались на реальные тренды:

  * Hacker News — топ историй (firebase-API, без ключа);
  * GitHub — трендовые репозитории (API поиска, без ключа, квота 10 req/min);
  * Product Hunt — требует токен, поэтому по умолчанию выключен (есть слот);

Каждый источник детерминированно кэширует результат в памяти и корректно
переживает отсутствие сети (fallback на пустой список, не роняет пайплайн).
"""

from __future__ import annotations

import logging
import time
from dataclasses import dataclass, field

import httpx

logger = logging.getLogger("factory.signals")

# Таймаут на любой внешний источник — фабрика не должна висеть на сети.
HTTP_TIMEOUT = 8.0


@dataclass
class Signal:
    """Один сигнал тренда: что, откуда, почему может быть интересно."""

    title: str
    url: str
    source: str
    category: str = "trend"
    snippet: str = ""

    def __str__(self) -> str:
        return f"[{self.source}/{self.category}] {self.title} — {self.url}"


class SignalSource:
    """Базовый источник сигналов."""

    name = "base"

    def fetch(self, limit: int = 10) -> list[Signal]:
        raise NotImplementedError


class CachedSource(SignalSource):
    """Обёртка с TTL-кэшем: повторные запросы в пределах TTL не бьют по сети."""

    ttl_seconds = 300

    def __init__(self) -> None:
        self._cache: list[Signal] = []
        self._cached_at: float = 0.0

    def fetch(self, limit: int = 10) -> list[Signal]:
        if not self._cache or (time.time() - self._cached_at) > self.ttl_seconds:
            try:
                self._cache = self._fetch_raw()
                self._cached_at = time.time()
            except Exception as exc:  # noqa: BLE001 — сеть падает часто, не валим пайплайн
                logger.warning("Источник %s недоступен: %s", self.name, exc)
                self._cache = []
                self._cached_at = time.time()
        return self._cache[:limit]

    def _fetch_raw(self) -> list[Signal]:
        raise NotImplementedError


class HackerNewsSource(CachedSource):
    """Топ Hacker News (firebase-API, без ключа)."""

    name = "hackernews"
    _BASE = "https://hacker-news.firebaseio.com/v0"

    def _fetch_raw(self) -> list[Signal]:
        with httpx.Client(timeout=HTTP_TIMEOUT) as client:
            top = client.get(f"{self._BASE}/topstories.json").json()[:20]
            out: list[Signal] = []
            for item_id in top:
                item = client.get(f"{self._BASE}/item/{item_id}.json").json()
                if not item or not item.get("title"):
                    continue
                out.append(
                    Signal(
                        title=item["title"][:200],
                        url=item.get("url") or f"https://news.ycombinator.com/item?id={item_id}",
                        source=self.name,
                        category="hackernews",
                        snippet=(item.get("text") or "")[:200],
                    )
                )
            return out


class GitHubTrendingSource(CachedSource):
    """Репозитории GitHub по свежести/звёздам (API поиска, без ключа).

    Без ключа — квота 10 запросов/мин; мы делаем 1 и кэшируем на 5 минут.
    """

    name = "github"
    _BASE = "https://api.github.com/search/repositories"

    def _fetch_raw(self) -> list[Signal]:
        headers = {"Accept": "application/vnd.github+json", "User-Agent": "ai-project-factory"}
        params = {
            "q": "created:>=" + time.strftime("%Y-%m-%d", time.gmtime(time.time() - 7 * 86400)),
            "sort": "stars",
            "order": "desc",
            "per_page": 15,
        }
        with httpx.Client(timeout=HTTP_TIMEOUT, headers=headers) as client:
            resp = client.get(self._BASE, params=params)
            if resp.status_code == 403:
                logger.warning("GitHub rate-limit исчерпан (403)")
                return []
            items = resp.json().get("items", [])
            out: list[Signal] = []
            for it in items:
                desc = (it.get("description") or "")[:200]
                out.append(
                    Signal(
                        title=f"{it.get('full_name', '')}: {desc or 'новый репозиторий'}",
                        url=it.get("html_url", ""),
                        source=self.name,
                        category="github",
                        snippet=f"⭐ {it.get('stargazers_count', 0)}",
                    )
                )
            return out


class ProductHuntSource(CachedSource):
    """Product Hunt — посты за неделю. Требует токен PH (опционально).

    Без токена возвращает пустой список (источник просто не активен).
    """

    name = "producthunt"
    _BASE = "https://api.producthunt.com/v2/api/graphql"

    def __init__(self, token: str = ""):
        super().__init__()
        self.token = token

    @property
    def available(self) -> bool:
        return bool(self.token)

    def _fetch_raw(self) -> list[Signal]:
        if not self.available:
            return []
        query = """
        { posts(order: VOTES, first: 15) {
            nodes { name tagline url votesCount }
        } }
        """
        with httpx.Client(timeout=HTTP_TIMEOUT) as client:
            resp = client.post(
                self._BASE,
                json={"query": query},
                headers={"Authorization": f"Bearer {self.token}"},
            )
            if resp.status_code >= 400:
                return []
            nodes = resp.json()["data"]["posts"]["nodes"]
            return [
                Signal(
                    title=n["name"],
                    url=n["url"],
                    source=self.name,
                    category="producthunt",
                    snippet=f"{n.get('tagline', '')[:200]} (👍 {n.get('votesCount', 0)})",
                )
                for n in nodes
            ]


class MockSignalSource(SignalSource):
    """Детерминированный источник для mock/оффлайн-режима (тесты, демо)."""

    name = "mock"

    def __init__(self) -> None:
        self._items = [
            Signal(
                title="Rise of AI-powered personal assistants",
                url="https://example.com/signal-1",
                source=self.name,
                category="trend",
                snippet="Пользователи хотят автоматизации рутины.",
            ),
            Signal(
                title="Backendless-стек набирает популярность",
                url="https://example.com/signal-2",
                source=self.name,
                category="trend",
                snippet="Статические лендинги + serverless-функции.",
            ),
            Signal(
                title="Микрониши для solo-разработчиков",
                url="https://example.com/signal-3",
                source=self.name,
                category="trend",
                snippet="Один человек + один продукт = устойчивый доход.",
            ),
        ]

    def fetch(self, limit: int = 10) -> list[Signal]:
        return self._items[:limit]


def build_signal_sources(*, mock: bool = False, producthunt_token: str = "") -> list[SignalSource]:
    """Собрать список источников в порядке приоритета.

    mock=True — только детерминированный источник (тесты/демо).
    Иначе реальные источники; Product Hunt добавляется только при наличии токена.
    """
    if mock:
        return [MockSignalSource()]
    sources: list[SignalSource] = [HackerNewsSource(), GitHubTrendingSource()]
    ph = ProductHuntSource(token=producthunt_token)
    if ph.available:
        sources.append(ph)
    return sources


def collect_signals(sources: list[SignalSource], limit_per_source: int = 8) -> list[Signal]:
    """Собрать сигналы со всех источников (неупавшие — вкл)."""
    out: list[Signal] = []
    for src in sources:
        try:
            out.extend(src.fetch(limit=limit_per_source))
        except Exception as exc:  # noqa: BLE001 — изоляция источника
            logger.warning("Источник %s не вернул сигналы: %s", getattr(src, "name", "?"), exc)
    return out


def format_signals(signals: list[Signal]) -> str:
    """Компактный текст для промпта скаута."""
    if not signals:
        return "(сигналов нет — полагайся на собственный анализ)"
    return "\n".join(f"  - {s}" for s in signals[:15])
