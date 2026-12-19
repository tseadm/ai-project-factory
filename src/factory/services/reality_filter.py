"""Детерминированный фильтр реальности (раздел 2.2) и дедупликация.

Перед попаданием в шорт-лист владельцу идея проверяется детерминированным
скриптом (не LLM): существующие аналоги на Product Hunt / GitHub / App Store,
а также юридическая/платёжная сложность (регулируемые сферы помечаются
флагом, но не блокируются автоматически).
"""

from __future__ import annotations

import logging
import re
import time
from collections.abc import Callable
from dataclasses import dataclass, field

import httpx

from factory.domain.idea import Idea

logger = logging.getLogger(__name__)

# Живые источники аналогов (бесплатные публичные API, без ключей для GitHub/HN).
GITHUB_SEARCH_URL = "https://api.github.com/search/repositories"
HN_SEARCH_URL = "https://hn.algolia.com/api/v1/search"
PH_API_URL = "https://api.producthunt.com/v2/api/graphql"
# Product Hunt v2 не имеет свободного текстового поиска по постам — только topics(query).
PH_TOPICS_QUERY = (
    "query topics($q: String!) { topics(query: $q, first: 5) "
    "{ edges { node { name } } } }"
)
# Слова-шум: есть почти в любом тайтле и убивают точность живого поиска.
STOPWORDS = frozenset(
    {"app", "ai", "the", "and", "with", "platform", "сервис", "платформа", "для"}
)

# Ключевые слова регулируемых сфер: помечаем requires_legal_review.
# Включая русские эквиваленты, чтобы идеи на кириллице тоже проверялись.
REGULATED_KEYWORDS: list[str] = [
    "finance", "fintech", "payment", "banking", "lending", "loan", "crypto",
    "финанс", "банк", "кредит", "крипто", "платёж", "платеж",
    "medical", "health", "healthcare", "drug", "pharma", "clinical",
    "медицин", "здоровь", "лекарств", "клиническ",
    "weapon", "firearm",
    "оружие", "воен",
    "investment", "trading", "securities", "insurance",
    "инвестиц", "торговл", "страхов",
    "gambling", "casino", "betting",
    "азарт", "казино", "ставк",
    "deepfake", "mass surveillance",
    "алкоголь", "табак",
]

# Признаки "уже существует много аналогов" (детерминированные эвристики)
STRONG_DUP_SIGNALS = ["producthunt", "app store", "already exists", "competitor", "alternatives"]


@dataclass
class RealityFilterResult:
    idea: Idea
    similar_products: list[str] = field(default_factory=list)
    analog_count: int = 0
    is_duplicate: bool = False
    legal_review_required: bool = False
    legal_reason: str = ""
    notes: list[str] = field(default_factory=list)


class RealityFilter:
    """Проверка идеи без LLM (детерминированно, с возможностью мок-внешних API)."""

    def __init__(
        self,
        dup_threshold: int = 20,
        live_search: bool = False,
        timeout_seconds: float = 8.0,
        cache_ttl_seconds: float = 3600.0,
        github_token: str = "",
        producthunt_token: str = "",
    ):
        self.dup_threshold = dup_threshold
        self.live_search = live_search
        self.timeout_seconds = timeout_seconds
        self.cache_ttl_seconds = cache_ttl_seconds
        self.github_token = github_token
        self.producthunt_token = producthunt_token
        self._cache: dict[str, tuple[float, int, tuple[str, ...]]] = {}

    def filter(self, idea: Idea) -> RealityFilterResult:
        res = RealityFilterResult(idea=idea)
        self._check_legal(idea, res)
        matches, live_total = self._collect_analogs(idea)
        res.similar_products = matches
        res.analog_count = max(len(matches), live_total)
        res.is_duplicate = res.analog_count >= self.dup_threshold
        idea.dedup_matches = matches[:5]
        idea.requires_legal_review = res.legal_review_required
        idea.legal_reason = res.legal_reason
        if res.is_duplicate:
            res.notes.append(
                f"Найдено {res.analog_count} похожих продуктов (>= {self.dup_threshold})"
            )
        return res

    # ------------------------------------------------------------------

    def _check_legal(self, idea: Idea, res: RealityFilterResult) -> None:
        text = f"{idea.title} {idea.description} {idea.target_market}".lower()
        for kw in REGULATED_KEYWORDS:
            if kw in text:
                res.legal_review_required = True
                res.legal_reason = f"Регулируемая сфера: '{kw}'"
                break

    def _search_existing(self, idea: Idea) -> list[str]:
        """Похожие продукты: живые API (если включены) + детерминированные эвристики."""
        return self._collect_analogs(idea)[0]

    def _collect_analogs(self, idea: Idea) -> tuple[list[str], int]:
        matches = self._heuristic_matches(idea)
        if not self.live_search:
            return matches, len(matches)
        phrase = self._query_phrase(idea)
        if not phrase:
            return matches, len(matches)
        live_total = 0
        for source in (
            self._search_github,
            self._search_hackernews,
            self._search_producthunt,
        ):
            count, names = source(phrase)
            live_total += count
            matches.extend(names)
        logger.info("Живой поиск аналогов '%s': %d совпадений", phrase, live_total)
        return matches, live_total

    @staticmethod
    def _heuristic_matches(idea: Idea) -> list[str]:
        matches: list[str] = []
        title = idea.title.lower()
        for sig in STRONG_DUP_SIGNALS:
            if sig in title:
                matches.append(f"producthunt-search://{idea.title}")
        # Mock-проверка: если в заголовке упоминается планировщик/трекер — считаем 1 аналог
        if "plan" in title or "tracker" in title or "план" in title or "трек" in title:
            matches.append("mock://github/search-planning-trackers")
        return matches

    @staticmethod
    def _query_phrase(idea: Idea) -> str:
        """Запрос для живого поиска: 2-4 значимых слова из названия."""
        words = [
            w
            for w in re.split(r"[^\w\-]+", idea.title.lower())
            if len(w) > 2 and w not in STOPWORDS
        ]
        return " ".join(words[:4])

    # --- живые источники (кэш + изоляция ошибок) ---

    def _cached(
        self, key: str, fetch: Callable[[], tuple[int, list[str]]]
    ) -> tuple[int, list[str]]:
        now = time.monotonic()
        hit = self._cache.get(key)
        if hit and now - hit[0] < self.cache_ttl_seconds:
            return hit[1], list(hit[2])
        try:
            count, names = fetch()
        except Exception as exc:  # живой поиск не должен ронять идеацию
            logger.warning("Живой поиск (%s) недоступен: %s", key, exc)
            return 0, []
        self._cache[key] = (now, count, tuple(names))
        return count, names

    def _search_github(self, phrase: str) -> tuple[int, list[str]]:
        # GitHub ищет точную фразу целиком и на 4 словах почти всегда даёт 0,
        # поэтому берём 2 самых значимых слова: "running planner" — это уже аналоги.
        short = " ".join(phrase.split()[:2]) or phrase

        def fetch() -> tuple[int, list[str]]:
            headers = {"Accept": "application/vnd.github+json"}
            if self.github_token:
                headers["Authorization"] = f"Bearer {self.github_token}"
            params = {"q": f'"{short}" in:name,description', "per_page": 10}
            with httpx.Client(timeout=self.timeout_seconds) as client:
                resp = client.get(GITHUB_SEARCH_URL, params=params, headers=headers)
                resp.raise_for_status()
                data = resp.json()
            items = data.get("items") or []
            names = [f"github://{i.get('full_name', '?')}" for i in items[:10]]
            return int(data.get("total_count", len(names))), names

        return self._cached(f"github:{short}", fetch)

    def _search_hackernews(self, phrase: str) -> tuple[int, list[str]]:
        def fetch() -> tuple[int, list[str]]:
            params = {"query": phrase, "tags": "story", "hitsPerPage": 10}
            with httpx.Client(timeout=self.timeout_seconds) as client:
                resp = client.get(HN_SEARCH_URL, params=params)
                resp.raise_for_status()
                data = resp.json()
            hits = data.get("hits") or []
            names = [
                f"hn://{h.get('objectID', '?')}" for h in hits[:10]
            ]
            return int(data.get("nbHits", len(names))), names

        return self._cached(f"hn:{phrase}", fetch)

    def _search_producthunt(self, phrase: str) -> tuple[int, list[str]]:
        """PH: только поиск тем (посты API v2 текстом не ищутся). Без токена — пусто."""
        if not self.producthunt_token:
            return 0, []

        def fetch() -> tuple[int, list[str]]:
            payload = {"query": PH_TOPICS_QUERY, "variables": {"q": phrase}}
            headers = {"Authorization": f"Bearer {self.producthunt_token}"}
            with httpx.Client(timeout=self.timeout_seconds) as client:
                resp = client.post(PH_API_URL, json=payload, headers=headers)
                resp.raise_for_status()
                data = resp.json().get("data") or {}
            edges = ((data.get("topics") or {}).get("edges")) or []
            names = [
                f"producthunt://topic/{(e.get('node') or {}).get('name', '?')}"
                for e in edges[:5]
            ]
            return len(names), names

        return self._cached(f"ph:{phrase}", fetch)
