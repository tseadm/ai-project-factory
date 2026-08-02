"""Детерминированный фильтр реальности (раздел 2.2) и дедупликация.

Перед попаданием в шорт-лист владельцу идея проверяется детерминированным
скриптом (не LLM): существующие аналоги на Product Hunt / GitHub / App Store,
а также юридическая/платёжная сложность (регулируемые сферы помечаются
флагом, но не блокируются автоматически).
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field

from factory.domain.idea import Idea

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
    is_duplicate: bool = False
    legal_review_required: bool = False
    legal_reason: str = ""
    notes: list[str] = field(default_factory=list)


class RealityFilter:
    """Проверка идеи без LLM (детерминированно, с возможностью мок-внешних API)."""

    def __init__(self, dup_threshold: int = 20):
        self.dup_threshold = dup_threshold

    def filter(self, idea: Idea) -> RealityFilterResult:
        res = RealityFilterResult(idea=idea)
        self._check_legal(idea, res)
        res.similar_products = self._search_existing(idea)
        res.is_duplicate = len(res.similar_products) >= self.dup_threshold
        idea.dedup_matches = res.similar_products[:5]
        idea.requires_legal_review = res.legal_review_required
        idea.legal_reason = res.legal_reason
        if res.is_duplicate:
            res.notes.append(f"Найдено {len(res.similar_products)} похожих продуктов (>= {self.dup_threshold})")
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
        """Поиск похожих продуктов. В этой версии — эвристики по title + mock-источники.

        В продакшене здесь реальные вызовы Product Hunt / GitHub Search / App Store
        Search API (детерминированные, кэшируемые). Число аналогов >= dup_threshold
        отсеивает идею.
        """
        matches: list[str] = []
        title = idea.title.lower()
        for sig in STRONG_DUP_SIGNALS:
            if sig in title:
                matches.append(f"producthunt-search://{idea.title}")
        # Mock-проверка: если в заголовке упоминается планировщик/трекер — считаем 1-3 аналога
        if "plan" in title or "tracker" in title or "план" in title or "трек" in title:
            matches.append("mock://github/search-planning-trackers")
        return matches
