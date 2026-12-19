"""Idea Scout agents (раздел 2.1).

Grok / GPT / Claude параллельно ищут тренды в открытых источниках и обязаны
вернуть строго структурированный JSON (Idea). Здесь же функция, которая
собирает идеи от нескольких агентов.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, field

from factory.agents.base import Agent
from factory.domain.idea import Idea
from factory.llm import LLMClient
from factory.services.budget_router import BudgetExhausted, BudgetRouter

logger = logging.getLogger("factory.agents.scout")

# Разные «оптики» скаутов: с одинаковым промптом три модели выдают почти
# одинаковые идеи, и шорт-лист вырождается в один вариант.
LENSES: dict[str, str] = {
    "grok": (
        "Оптика: узкая неочевидная боль, которую крупные игроки игнорируют. "
        "Ищи нишу с повторяющейся рутиной и слабым текущим решением."
    ),
    "gpt": (
        "Оптика: издержки и рыночная неэффективность. Ищи процесс, который можно "
        "сделать в 5-10 раз дешевле, и идею, где низкая себестоимость выдавливает "
        "конкурентов ценой."
    ),
    "claude": (
        "Оптика: инфраструктурный слой. Ищи идею, которая станет нижним слоем "
        "(API/платформа), на котором смежные продукты будут строить свои решения."
    ),
}

DEFAULT_LENS = "Оптика: сбалансированная возможность на стыке двух доменов."

# Требования к нишевому тезису — одинаковы для всех скаутов (сравнимость).
NICHE_REQUIREMENTS = (
    "Дополнительно проработай нишу по трём опорам (это часть схемы Idea.niche):\n"
    "  1) moats — 2-3 естественных преимущества (kind: data|network|brand|cost|"
    "regulation|distribution|integration) со strength 0..1 и why_durable; "
    "moats_hold_scaling — выдержат ли они масштабирование, и почему (scaling_barrier);\n"
    "  2) market_width (сколько сегментов и каналов) и market_depth (частота "
    "использования и срок жизни клиента);\n"
    "  3) cost_advantage + cost_gap_pct (насколько наши издержки ниже отраслевых, %) "
    "и displacement_plan — как за счёт издержек выдавить конкурентов;\n"
    "  platform_layer — какой слой мы занимаем, чтобы смежные продукты строились на "
    "нас (нижний слой), и platform_lock_in 0..1 (насколько дорого с нас уйти).\n"
    "Прикинь аудиторию: audience {segment, size_users, reachable_channels, "
    "paying_share, notes} и развитие продукта по фазам: phases "
    "[{phase: pre_seed|seed|a|b|c, goal, must_do[], kpi, capital_usd}] — все пять фаз.\n"
)

DEDUP_TITLE_PREFIX = 40


class IdeaScoutAgent(Agent):
    """Один агент-скаут: ищет тренды и возвращает структурированную идею."""

    def __init__(self, llm: LLMClient, source: str = "scout", provider: str | None = None,
                 lens: str = ""):
        super().__init__(llm)
        self.source = source
        self.provider = provider
        self.lens = lens or LENSES.get(source, DEFAULT_LENS)

    def scout(self, brief: str = "", signals_text: str = "") -> Idea:
        """Вернуть одну структурированную идею (JSON, не эссе).

        signals_text — реальные сигналы трендов, которые модель должна учитывать
        как отправную точку. lens — «оптика» скаута, чтобы идеи от разных
        моделей не были копией друг друга.
        """
        prompt = (
            "Сгенерируй бизнес-идею цифрового продукта. "
            "Контекст: " + (brief or "нишевый SaaS для малого бизнеса") + ".\n"
            f"{self.lens}\n"
        )
        if signals_text:
            prompt += (
                "Живые сигналы трендов (учитывай их, но не копируй буквально):\n"
                f"{signals_text}\n"
            )
        prompt += (
            "Верни строго структурированный JSON по схеме Idea: "
            "idea_id, title (<=120), description (<=500), target_market, "
            "revenue_estimate_monthly_usd {low, mid, high}, effort_estimate_days, "
            "competition_score (0..1), confidence (0..1), source_signals (массив URL), "
            "core_features (массив 3-5 строк: пользовательские функции MVP, "
            "которые пользователь реально сделает в продукте — «запись задачи "
            "голосом», «напоминания в Telegram»; не «масштабирование» и не "
            "«инфраструктура»), "
            "niche {moats, moats_hold_scaling, scaling_barrier, market_width, "
            "market_depth, cost_advantage, cost_gap_pct, displacement_plan, "
            "platform_layer, platform_lock_in, audience, phases}.\n"
        )
        prompt += NICHE_REQUIREMENTS
        idea = self.llm.complete_json(prompt, schema=Idea, provider=self.provider)
        idea.source_agent = self.source
        return idea


@dataclass
class ScoutOutcome:
    """Результат сбора идей: идеи + причины, по которым скаут не отработал."""

    ideas: list[Idea] = field(default_factory=list)
    blocked: list[str] = field(default_factory=list)   # бюджет/квоты (нужен гейт владельца)
    skipped_duplicates: int = 0


def _title_key(title: str) -> str:
    """Ключ дедупликации: нормализованный префикс заголовка."""
    norm = " ".join(str(title or "").lower().split())
    for ch in "—–-:,.!?":
        norm = norm.replace(ch, " ")
    return " ".join(norm.split())[:DEDUP_TITLE_PREFIX]


def scout_ideas(
    llm: LLMClient,
    sources: list[str] | None = None,
    brief: str = "",
    signals_text: str = "",
    router: BudgetRouter | None = None,
    spend_approved: bool = False,
) -> ScoutOutcome:
    """Собрать идеи от всех скаутов (по умолчанию — grok, gpt, claude).

    Каждый скаут получает свою «оптику» и проходит через BudgetRouter: квоты
    free-tier расходуются на идеацию так же, как на исполнение. Если нужна
    платная модель сверх дневного лимита — скаут НЕ вызывается (деньги только
    с гейтом SPEND_APPROVAL), причина попадает в outcome.blocked.
    Дедупликация по нормализованному title: одинаковые идеи не дублируются.
    spend_approved=True (владелец одобрил SPEND_APPROVAL) снимает блокировку
    платной модели — иначе resume после гейта никогда не продолжил бы идеацию.
    """
    sources = sources or ["grok", "gpt", "claude"]
    out = ScoutOutcome()
    seen: set[str] = set()
    for src in sources:
        provider: str | None = None
        if router is not None:
            try:
                assignment = router.assign("free", task_id=f"scout:{src}")
            except BudgetExhausted as exc:
                logger.warning("Скаут %s пропущен: бюджет исчерпан (%s)", src, exc)
                out.blocked.append(f"{src}: бюджет исчерпан ({exc})")
                continue
            if assignment.needs_approval and not spend_approved:
                logger.warning("Скаут %s пропущен: нужен гейт SPEND_APPROVAL (%s)",
                               src, assignment.reason)
                out.blocked.append(f"{src}: {assignment.reason}")
                continue
            provider = assignment.provider if assignment.provider not in ("mock", "") else None
            logger.info(
                "Скаут %s -> провайдер %s (%s)", src, assignment.provider, assignment.reason
            )
        try:
            agent = IdeaScoutAgent(llm, source=src, provider=provider)
            idea = agent.scout(brief, signals_text=signals_text)
        except Exception as exc:  # noqa: BLE001 — один упавший скаут не ломает пайплайн
            logger.warning("Скаут %s не вернул идею: %s", src, exc)
            continue
        key = _title_key(idea.title)
        if key and key in seen:
            out.skipped_duplicates += 1
            logger.info("Скаут %s дал дубль идеи '%s' — пропущен", src, idea.title)
            continue
        seen.add(key)
        out.ideas.append(idea)
        logger.info(
            "Скаут %s -> идея: %s (rank=%.3f, niche=%.3f)",
            src, idea.title, idea.rank_score(), idea.niche_score(),
        )
    return out
