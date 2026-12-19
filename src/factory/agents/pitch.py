"""Pitch-агент: оформляет идею в презентацию (deck JSON + markdown).

Вызывается после гейта идеи и до дизайна: владелец сначала видит, ЧТО и ЗАЧЕМ
строится (рвы, издержки, аудитория, фазы pre_seed..C, запрос денег), и только
потом фабрика переходит к макету и разработке.

Любая ошибка LLM не блокирует продукт: презентация собирается детерминированно
из `Idea.niche` (fail-open), ошибка пишется в лог.
"""

from __future__ import annotations

import json
import logging
from pathlib import Path

from factory.agents.base import Agent
from factory.domain.idea import PHASE_ORDER, Idea, PhasePlan
from factory.domain.pitch import PitchDeck, Slide
from factory.llm import LLMClient

logger = logging.getLogger("factory.agents.pitch")


class PitchAgent(Agent):
    """Собирает презентацию продукта по идее и её нишевому тезису."""

    name = "pitch"

    def __init__(self, llm: LLMClient, provider: str | None = None):
        super().__init__(llm)
        self.provider = provider

    # ------------------------------------------------------------------

    def build(self, idea: Idea, market_text: str = "") -> PitchDeck:
        """Вернуть pitch-deck по идее (строгий JSON, при сбое — детерминированно)."""
        prompt = (
            "Ты — основатель, который делает pitch-презентацию продукта для "
            "инвестора и владельца фабрики. Не пиши эссе: верни строго JSON по "
            "схеме PitchDeck.\n"
            f"Идея: {idea.title}\n"
            f"Описание: {idea.description}\n"
            f"Целевой рынок: {idea.target_market}\n"
            f"Экономика: mid ${idea.revenue_estimate_monthly_usd.mid}/мес, "
            f"срок {idea.effort_estimate_days} дн.\n"
        )
        if idea.niche is not None:
            n = idea.niche
            prompt += (
                "Нишевый тезис, который уже принят (не меняй его суть):\n"
                f" - рвы: {', '.join(m.name for m in n.moats) or 'не заданы'}\n"
                f" - масштабируемость: {n.scaling_barrier or 'не задана'}\n"
                f" - рынок: ширина — {n.market_width or '?'}, глубина — {n.market_depth or '?'}\n"
                f" - издержки: {n.cost_advantage or '?'} (разрыв {n.cost_gap_pct}%)\n"
                f" - вытеснение конкурентов: {n.displacement_plan or '?'}\n"
                f" - платформа (нижний слой): {n.platform_layer or '?'}\n"
                f" - аудитория: {n.audience.segment} ~{n.audience.size_users} чел.\n"
            )
        if market_text:
            prompt += f"Анализ рынка (фактура):\n{market_text}\n"
        prompt += (
            "Обязательно заполни: problem, solution, target_audience, market_size "
            "(TAM/SAM/SOM текстом), moats (список), business_model, go_to_market, "
            "phases (pre_seed, seed, a, b, c: goal, must_do, kpi, capital_usd), "
            "ask_usd, use_of_funds, risks и slides (заголовок + тезисы). "
            "Презентация должна объяснять, почему мы становимся нижним слоем "
            "рынка: на чём экономим и почему конкурентам невыгодно с нами "
            "конкурировать по цене."
        )
        try:
            deck = self.llm.complete_json(prompt, schema=PitchDeck, provider=self.provider)
        except Exception as exc:  # noqa: BLE001 — презентация не должна ронять пайплайн
            logger.warning("Pitch-агент не дал deck: %s", exc)
            deck = PitchDeck()
        return self._merge(deck, idea)

    # ------------------------------------------------------------------

    def _merge(self, deck: PitchDeck, idea: Idea) -> PitchDeck:
        """Добрать недостающее из идеи/нишевого тезиса (детерминированно)."""
        niche = idea.niche
        deck.idea_id = idea.idea_id
        deck.product_name = deck.product_name or idea.title
        deck.one_liner = deck.one_liner or idea.description[:200]
        deck.target_audience = deck.target_audience or idea.target_market
        if niche is not None:
            deck.audience_size_users = deck.audience_size_users or niche.audience.size_users
            if not deck.moats:
                deck.moats = [f"{m.name} ({m.kind}, {m.strength:.2f})" for m in niche.moats]
            deck.phases = self._merge_phases(deck.phases, niche.phases)
            if not deck.target_audience:
                deck.target_audience = niche.audience.segment
        if not deck.slides:
            deck.slides = self._fallback_slides(deck)
        self.log(
            "pitch: %s, фаз %d, рвов %d, ask $%s",
            deck.product_name, len(deck.phases), len(deck.moats), deck.ask_usd,
        )
        return deck

    @staticmethod
    def _merge_phases(
        deck_phases: list[PhasePlan], niche_phases: list[PhasePlan]
    ) -> list[PhasePlan]:
        """Слить фазы deck и нишевого тезиса: ниша — источник правды по лестнице.

        Для каждой фазы pre_seed..C берём версию из нишевого тезиса, а пустые поля
        добираем из deck-версии. Итог всегда отсортирован по PHASE_ORDER и не
        содержит дублей.
        """
        merged: dict[str, PhasePlan] = {}
        for source in (niche_phases or [], deck_phases or []):
            for plan in source:
                if plan.phase not in PHASE_ORDER:
                    continue
                base = merged.get(plan.phase)
                if base is None:
                    merged[plan.phase] = plan.model_copy(deep=True)
                    continue
                base.goal = base.goal or plan.goal
                base.kpi = base.kpi or plan.kpi
                base.capital_usd = base.capital_usd or plan.capital_usd
                base.must_do = list(base.must_do) or list(plan.must_do)
        return [merged[p] for p in PHASE_ORDER if p in merged]

    @staticmethod
    def _fallback_slides(deck: PitchDeck) -> list[Slide]:
        slides = [
            Slide(title="Проблема", bullets=[deck.problem] if deck.problem else []),
            Slide(title="Решение", bullets=[deck.solution] if deck.solution else []),
            Slide(
                title="Рынок",
                bullets=[b for b in (deck.market_size, deck.target_audience) if b],
            ),
            Slide(title="Рвы", bullets=deck.moats),
            Slide(
                title="Фазы",
                bullets=[f"{p.phase}: {p.goal} ({p.kpi})" for p in deck.phases],
            ),
        ]
        return [s for s in slides if s.bullets]

    # ------------------------------------------------------------------

    def persist(self, deck: PitchDeck, workdir: Path) -> PitchDeck:
        """Записать pitch.json/pitch.md в каталог проекта и вернуть deck с путём."""
        workdir.mkdir(parents=True, exist_ok=True)
        (workdir / "pitch.json").write_text(
            json.dumps(deck.model_dump(), ensure_ascii=False, indent=2),
            encoding="utf-8",
        )
        md_path = workdir / "pitch.md"
        md_path.write_text(self.render_markdown(deck), encoding="utf-8")
        deck.md_path = str(md_path)
        return deck

    @staticmethod
    def render_markdown(deck: PitchDeck) -> str:
        moats = [f"- {m}" for m in deck.moats] or ["—"]
        risks = [f"- {r}" for r in deck.risks] or ["—"]
        lines = [
            f"# {deck.product_name}",
            "",
            f"_{deck.one_liner}_",
            "",
            "## Проблема",
            deck.problem or "—",
            "",
            "## Решение",
            deck.solution or "—",
            "",
            "## Аудитория",
            f"{deck.target_audience or '—'} (~{deck.audience_size_users} чел.)",
            "",
            "## Рынок",
            deck.market_size or "—",
            "",
            "## Рвы (почему нас трудно скопировать)",
            *moats,
            "",
            "## Бизнес-модель",
            deck.business_model or "—",
            "",
            "## Выход на рынок",
            deck.go_to_market or "—",
            "",
            "## Фазы развития",
            "| Фаза | Цель | Что сделать | KPI | Капитал, $ |",
            "| --- | --- | --- | --- | --- |",
        ]
        for phase in deck.phases:
            must_do = "; ".join(phase.must_do) or "—"
            lines.append(
                f"| {phase.phase} | {phase.goal or '—'} | {must_do} | "
                f"{phase.kpi or '—'} | {phase.capital_usd:.0f} |"
            )
        missing = deck.phases_missing()
        if missing:
            lines.append(f"\n_Не описаны фазы: {', '.join(missing)}._")
        lines += [
            "",
            "## Запрос",
            f"${deck.ask_usd:,.0f} — {', '.join(deck.use_of_funds) or '—'}",
            "",
            "## Риски",
            *risks,
            "",
            "## Слайды",
        ]
        for slide in deck.slides:
            lines.append(f"### {slide.title}")
            lines += [f"- {b}" for b in slide.bullets]
            lines.append("")
        lines.append(f"_Всего капитала по фазам: ${deck.total_capital_usd():,.0f}; "
                     f"фазы: {', '.join(PHASE_ORDER)}._")
        return "\n".join(lines)
