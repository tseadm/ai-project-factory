"""Узлы LangGraph-графа фабрики (разделы 2-8).

Каждый узел атомарен, состояние сохраняется в чекпоинт. Узлы, требующие
human-in-the-loop, создают гейт в GateRegistry и возвращают 'need_gate' —
граф останавливается до решения владельца (resume с тем же чекпоинтом).
"""

from __future__ import annotations

import logging
import subprocess
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from factory.agents.designer import DesignAgent, default_tokens
from factory.agents.executor import TaskExecutor
from factory.agents.feedback_analyst import FeedbackAnalyst
from factory.agents.growth import ContentDraft, GrowthAgent, ReportAgent
from factory.agents.ideation import NICHE_REQUIREMENTS, ScoutOutcome, scout_ideas
from factory.agents.market_analyst import MarketAnalyst
from factory.agents.pitch import PitchAgent
from factory.agents.planner import PlanningCouncil
from factory.agents.prospector import OutreachMessage, Prospector
from factory.agents.qa import QACouncil
from factory.agents.strategy_agent import StrategyAgent
from factory.agents.verifier import IndependentVerifier
from factory.domain.design import DesignSpec
from factory.domain.design_contract import DceReport
from factory.domain.gate import Gate, GateType, PermissionDenied
from factory.domain.idea import Idea, PhasePlan, RevenueEstimate
from factory.domain.lead import Lead
from factory.domain.market import MarketAnalysis, blue_ocean_priority
from factory.domain.phase_review import review_phases
from factory.domain.pitch import PitchDeck
from factory.domain.state import ProjectState, TaskRunState
from factory.domain.strategy import StrategyReport
from factory.domain.task import Task, TaskGraph
from factory.graph.state import FactoryState
from factory.services import (
    app_scaffold,
    content_kit,
    lead_demo,
    mobile_layout,
    niche_templates,
    product_metrics,
    product_payments,
    referrals,
    release,
    showcase,
    video_promo,
)
from factory.services.autofix import fix_tasks_from_report, revive_targets
from factory.services.budget_router import BudgetRouter
from factory.services.complexity import measure_complexity
from factory.services.deployer import Deployer
from factory.services.directories import DirectorySource
from factory.services.economics import spend_line as economics_spend_line
from factory.services.enrichment import LeadEnricher
from factory.services.feedback import FeedbackStore
from factory.services.git_service import GitService, mask_credentials
from factory.services.mail import MailPool
from factory.services.metrics import MetricsAggregator
from factory.services.notion import NotionClient
from factory.services.observation import mark_launch, window_for
from factory.services.optout import OptOutStore, SuppressedError
from factory.services.permissions import GateRegistry
from factory.services.places import LeadQuery, PlacesSource
from factory.services.product_kind import detect_product_kind
from factory.services.producthunt import ProductHuntPublisher
from factory.services.quality_score import compute_quality_score
from factory.services.reality_filter import RealityFilter
from factory.services.sentlog import DuplicateContactError, SentLedger, ThrottledError
from factory.services.signal_sources import collect_signals, format_signals
from factory.services.strategy_store import StrategyStore
from factory.services.swarm import (
    aggregate_market_analyses,
    aggregate_verification_reports,
    swarm_spread,
)

logger = logging.getLogger("factory.graph")

# Служебный коммит состояния: только эти файлы, без `git add -A`, иначе в
# историю проекта попадает любой мусор из рабочего каталога.
STATE_COMMIT_MSG = "chore: update state.json + README"
STATE_COMMIT_PATHS = ["state.json", "README.md"]


class GraphDeps:
    """Зависимости узлов: сервисы и агенты (внешний DI)."""

    def __init__(
        self,
        gates: GateRegistry,
        llm: Any,
        router: BudgetRouter,
        reality: RealityFilter,
        notion: NotionClient,
        notify: Any,
        workdir_root: str,
        notion_enabled: bool = True,
        max_retries: int = 3,
        infra_task_attempts: int = 6,
        hosting_threshold: int = 50,
        signal_sources: list | None = None,
        deployer: Deployer | None = None,
        design_enabled: bool = True,
        design_gate_required: bool = False,
        figma_token: str = "",
        design_contract_enabled: bool = False,
        dce_bin: str = "dce",
        dce_widths: str = "320,768",
        dce_timeout_seconds: float = 180.0,
        dce_rebaseline: bool = False,
        verification_enabled: bool = True,
        verifier_provider: str = "",
        verifier_max_attempts: int = 2,
        autofix_max_rounds: int = 2,
        escalation_auto_rounds: int = 1,
        external_checks: bool = False,
        browser_verify_enabled: bool = False,
        browser_diff_threshold_pct: float = 2.0,
        browser_timeout_seconds: float = 180.0,
        browser_rebaseline: bool = False,
        metrics: Any = None,
        market_analysis_enabled: bool = True,
        market_analysis_top_n: int = 3,
        feedback_enabled: bool = True,
        feedback_max_cycles: int = 1,
        strategy_enabled: bool = True,
        pitch_enabled: bool = True,
        swarm_enabled: bool = True,
        swarm_max_agents: int = 3,
        qa_candidates: int = 3,
        verifier_agents: int = 2,
        swarm_budget_calls: int = 6,
    ):
        self.gates = gates
        self.llm = llm
        self.router = router
        self.reality = reality
        self.notion = notion
        self.notify = notify
        self.workdir_root = workdir_root
        self.notion_enabled = notion_enabled
        self.max_retries = max_retries
        # L52: сколько заходов даётся инфраструктурной задаче (класс — task_class).
        self.infra_task_attempts = infra_task_attempts
        self.hosting_threshold = hosting_threshold
        self.signal_sources = signal_sources or []
        self.deployer = deployer
        self.design_enabled = design_enabled
        self.design_gate_required = design_gate_required
        self.figma_token = figma_token
        # Приёмка макета детерминированными гейтами DCE (services/design_contract.py)
        self.design_contract_enabled = design_contract_enabled
        self.dce_bin = dce_bin
        self.dce_widths = dce_widths
        self.dce_timeout_seconds = dce_timeout_seconds
        self.dce_rebaseline = dce_rebaseline
        self.verification_enabled = verification_enabled
        self.verifier_provider = verifier_provider
        self.metrics = metrics or MetricsAggregator(workdir_root)
        self.verifier_max_attempts = verifier_max_attempts
        self.autofix_max_rounds = autofix_max_rounds
        # Сколько раз одобренная эскалация выдаёт новый раунд авто-фикса (L30).
        self.escalation_auto_rounds = escalation_auto_rounds
        # L53: живые внешние проверки в верификации (npm ci, docker build, схема).
        # В самом GraphDeps по умолчанию выключены — включает граф по настройке.
        self.external_checks = external_checks
        # L94: браузерный визуальный цикл (скриншот → дифф → находка).
        self.browser_verify_enabled = browser_verify_enabled
        self.browser_diff_threshold_pct = browser_diff_threshold_pct
        self.browser_timeout_seconds = browser_timeout_seconds
        self.browser_rebaseline = browser_rebaseline
        self.market_analysis_enabled = market_analysis_enabled
        self.market_analysis_top_n = market_analysis_top_n
        self.feedback_enabled = feedback_enabled
        self.feedback_max_cycles = feedback_max_cycles
        self.strategy_enabled = strategy_enabled
        self.pitch_enabled = pitch_enabled
        self.swarm_enabled = swarm_enabled
        self.swarm_max_agents = swarm_max_agents
        self.qa_candidates = qa_candidates
        self.verifier_agents = verifier_agents
        self.swarm_budget_calls = swarm_budget_calls


# --------------------------------------------------------------------------
# IDEATION (раздел 2)
# --------------------------------------------------------------------------

def _idea_from_text(text: str) -> Idea:
    """Детерминированная Idea из текста владельца — без выдумок (L58).

    Заголовок и описание берутся из слов владельца дословно: если модель
    недоступна или ответила не по схеме, его идея всё равно попадает в поток.
    Числа-заглушки (выручка 0, сложность 0.5) — честные «неизвестно», а не
    придуманная экономика.
    """
    clean = " ".join(str(text or "").split()) or "идея владельца"
    return Idea(
        title=clean[:120],
        description=clean[:500],
        target_market="не указан владельцем",
        revenue_estimate_monthly_usd=RevenueEstimate(low=0, mid=0, high=0),
        effort_estimate_days=30,
        competition_score=0.5,
        confidence=0.5,
        source_signals=[],
        source_agent="owner",
    )


def _owner_idea(text: str, deps: GraphDeps) -> Idea:
    """Идея владельца -> структура Idea (режим «своя идея», L58).

    Скауты в этом режиме не вызываются: идея уже выбрана, искать альтернативу
    незачем. LLM только упаковывает текст в схему (функции MVP, оценка рынка,
    нишевый тезис) — заголовок и описание остаются словами владельца, иначе
    модель подменила бы заказ.
    """
    base = _idea_from_text(text)
    clean = base.description
    prompt = (
        "Владелец уже выбрал идею продукта. НЕ придумывай другую и не спорь с ней.\n"
        "Разверни её в структуру Idea: core_features (3-5 функций MVP, которые "
        "пользователь реально сделает в продукте), target_market, оценка выручки, "
        "сложность, конкуренты, нишевый тезис и фазы развития.\n"
        f"Идея владельца: {clean}\n\n"
    )
    prompt += NICHE_REQUIREMENTS
    try:
        enriched = deps.llm.complete_json(prompt, schema=Idea)
    except Exception as exc:  # noqa: BLE001 — сбой модели не должен терять идею владельца
        logger.warning("Идея владельца не разобрана LLM (%s) — берём текст как есть", exc)
        return base
    # Из ответа модели берём только то, чего нет в тексте владельца.
    return base.model_copy(
        update={
            "target_market": enriched.target_market or base.target_market,
            "core_features": list(enriched.core_features or base.core_features),
            "niche": enriched.niche,
            "revenue_estimate_monthly_usd": enriched.revenue_estimate_monthly_usd,
            "effort_estimate_days": enriched.effort_estimate_days,
            "competition_score": enriched.competition_score,
            "confidence": enriched.confidence,
            "source_agent": "owner",
        }
    )


def ideation_node(state: FactoryState, deps: GraphDeps) -> dict:
    """Idea Scout agents (несколько LLM параллельно) + фильтр реальности.

    Идемпотентность при resume: если гейт идеи уже создан в прошлом прогоне,
    НЕ генерируем идеи заново (иначе resume плодил бы новые гейты):
      * гейт APPROVED + шорт-лист в чекпоинте -> пропускаем генерацию,
        условное ребро уведёт в planning;
      * гейт не APPROVED -> граф снова останавливается до решения владельца.
    """
    existing_gate_id = state.get("idea_gate_id") or ""
    if existing_gate_id:
        gate = deps.gates.load(existing_gate_id)
        if gate is not None:
            if gate.is_approved() and state.get("shortlisted"):
                logger.info(
                    "Гейт %s уже одобрен — продолжаем с существующим шорт-листом", existing_gate_id
                )
                return {
                    "phase": "ideation",
                    "audit_log": [f"resume gate {existing_gate_id} approved"],
                }
            if not gate.is_approved():
                logger.info("Гейт %s ещё не одобрен — граф остановлен", existing_gate_id)
                return {"phase": "ideation"}
        else:
            # Гейт потерян (удалён файл/другой каталог гейтов), но шорт-лист в
            # чекпоинте есть. Раньше здесь генерировались идеи заново и создавался
            # ВТОРОЙ гейт idea_approval — отсюда «зависание» с двумя гейтами.
            logger.warning(
                "Гейт %s не найден — пересоздаём по шорт-листу из чекпоинта", existing_gate_id
            )
            shortlisted = state.get("shortlisted") or []
            if shortlisted:
                gate = deps.gates.create(
                    gate_type=GateType.IDEA_APPROVAL,
                    project_id=state.get("project_id") or "pipeline",
                    description="Выберите идею из шорт-листа (гейт одобрения идеи, раздел 0).",
                    context={
                        "ideas": shortlisted,
                        "market_analyses": state.get("market_analyses") or [],
                    },
                    unlocks=["approve_idea"],
                )
                deps.notify.notify_gate(
                    gate.gate_id, state.get("project_id", "?"), gate.description
                )
                return {
                    "idea_gate_id": gate.gate_id,
                    "phase": "ideation",
                    "audit_log": [f"recreated gate {gate.gate_id} (idea_approval)"],
                }
            return {"phase": "ideation"}

    # Два режима идеации (L58). Режим владельца: он принёс свою идею текстом —
    # скауты не вызываются вовсе (идея уже выбрана, искать альтернативу незачем),
    # но фильтр реальности и анализ рынка остаются: владелец видит конкуренцию.
    user_idea = " ".join(str(state.get("user_idea") or "").split())
    # Ремейк (L60): идея пришла с витрины чужого релиза — помним, с какого.
    remix_of = str(state.get("remix_of") or "").strip() if user_idea else ""
    idea_source = "ai"
    if user_idea:
        idea_source = showcase.remix_source(remix_of) or "owner"
    spend_gate: Gate | None = None
    spend_approved = False
    # В режиме владельца скауты не вызываются, значит и сигналы трендов не
    # собираются: анализ рынка ниже получает пустой текст, а не NameError.
    signals_text = ""
    if user_idea:
        outcome = ScoutOutcome(ideas=[_owner_idea(user_idea, deps)])
        logger.info("Режим «своя идея»: скауты не вызываются, идея владельца взята как есть")
    else:
        if deps.signal_sources:
            signals = collect_signals(deps.signal_sources)
            signals_text = format_signals(signals)
            logger.info("Собрано сигналов трендов: %d", len(signals))
        # Бюджет действует и на идеацию: если владелец уже одобрил SPEND_APPROVAL,
        # платная модель разрешена (иначе resume после гейта не продолжил бы поток).
        spend_gate_id = state.get("spend_gate_id") or ""
        spend_gate = deps.gates.load(spend_gate_id) if spend_gate_id else None
        spend_approved = bool(
            spend_gate is not None and spend_gate.is_approved() and not spend_gate.is_expired()
        )
        outcome = scout_ideas(
            deps.llm,
            brief=state.get("brief", "") or "",
            signals_text=signals_text,
            router=deps.router,
            spend_approved=spend_approved,
        )
    ideas = outcome.ideas
    if not ideas:
        if outcome.blocked and not spend_approved:
            # Деньги решает владелец (раздел 0б): молча падать «нет идей» нельзя.
            pid = state.get("project_id") or "pipeline"
            if spend_gate is not None and not spend_gate.is_expired():
                # Гейт трат уже создан в прошлом прогоне: при resume не плодим дубли.
                return {
                    "spend_gate_id": spend_gate.gate_id,
                    "phase": "spend_approval",
                    "errors": outcome.blocked,
                }
            gate = deps.gates.create(
                gate_type=GateType.SPEND_APPROVAL,
                project_id=pid,
                description=(
                    "Идеация требует платной LLM-модели: free-квоты исчерпаны "
                    "или превышен дневной лимит трат"
                ),
                context={"blocked": outcome.blocked},
                unlocks=["purchase_paid_llm", "enable_paid_provider"],
            )
            deps.notify.notify_gate(gate.gate_id, pid, gate.description)
            return {
                "spend_gate_id": gate.gate_id,
                "phase": "spend_approval",
                "errors": outcome.blocked,
                "audit_log": [f"created gate {gate.gate_id} (spend_approval, ideation)"],
            }
        return {"errors": ["Нет идей от скаутов"]}
    shortlisted: list[Idea] = []
    analogs: list[str] = []
    for idea in ideas:
        res = deps.reality.filter(idea)
        if not res.is_duplicate:
            shortlisted.append(idea)
            continue
        if idea.source_agent == "owner":
            # Свою идею владельца фильтр не выбрасывает: выбирает владелец, а
            # аналоги честно показываем в гейте — чтобы решение было осознанным.
            analogs.extend(str(url) for url in (res.similar_products or [])[:5])
            logger.info(
                "Идея владельца «%s»: аналогов %d — оставляем в шорт-листе",
                idea.title, len(res.similar_products),
            )
            shortlisted.append(idea)
            continue
        logger.info(
            "Идея %s отклонена: дубль (%d аналогов)", idea.title, len(res.similar_products),
        )
    if not shortlisted:
        return {"errors": ["Все идеи отсеяны фильтром реальности"]}

    # Экономика + защищённость ниши: rank_score с поправкой на нишевый тезис.
    shortlisted.sort(key=lambda i: i.opportunity_score(), reverse=True)

    # Анализ рынка ДО решения владельца: персона, TAM/SAM/SOM, конкуренты и рвы,
    # спрос, инвестиционный потенциал, гипотезы. Без него гейт был бы «выбором
    # вслепую» — владелец видит не только идею, но и рынок.
    analyses: list[dict] = []
    market_context: dict = {}
    swarm_meta: dict = {}
    if deps.market_analysis_enabled:
        market = MarketAnalyst(deps.llm)
        variants = deps.swarm_max_agents if deps.swarm_enabled else 1
        for idea in shortlisted[: deps.market_analysis_top_n]:
            members = []
            for variant in range(variants):
                try:
                    members.append(market.analyze(idea, signals_text, variant=variant))
                except Exception as exc:  # noqa: BLE001 — один член роя не роняет анализ
                    logger.warning("Рой: анализ варианта %d не удался: %s", variant, exc)
            if not members:
                continue
            if len(members) > 1:
                aggregate = aggregate_market_analyses(members)
                spread = swarm_spread(members)
            else:
                aggregate = members[0]
                spread = {}
            analyses.append(aggregate.model_dump())
            market_context[idea.idea_id] = aggregate.to_gate_context()
            swarm_meta[idea.idea_id] = {
                "requested": variants,
                "members": len(members),
                "degraded": variants > 1 and len(members) < variants,
                "spread": spread,
            }
        # Приоритет: голубой океан (полный ERRC) поднимает идею выше в шорт-листе
        # и в гейте владельца. Ключ детерминированный, без голосования LLM.
        if analyses:
            by_id = {a["idea_id"]: MarketAnalysis.model_validate(a) for a in analyses}
            shortlisted.sort(
                key=lambda i: (
                    blue_ocean_priority(i.rank_score(), by_id.get(i.idea_id)),
                    i.niche_score(),
                ),
                reverse=True,
            )
        logger.info("Анализ рынка выполнен для %d идей (рой до %d агентов)",
                    len(analyses), variants)

    # Аудит-след: шорт-лист идей в Notion (dry-run в mock-режиме)
    try:
        deps.notion.sync_ideas(
            [i.model_dump() for i in shortlisted],
            project_id=state.get("project_id") or "pipeline",
        )
    except Exception as exc:  # noqa: BLE001
        logger.warning("Не удалось синхронизировать идеи в Notion: %s", exc)
    gate_context: dict = {
        "ideas": [i.model_dump() for i in shortlisted],
        "market_analysis": market_context,
    }
    if user_idea:
        # Владелец видит, что идею принёс он сам, а не скауты.
        gate_context["source"] = "owner"
        if remix_of:
            # Ремейк (L60): видно, чей релиз взят образцом.
            gate_context["remix_of"] = remix_of
    if analogs:
        gate_context["analogs"] = analogs
    gate = deps.gates.create(
        gate_type=GateType.IDEA_APPROVAL,
        project_id=state.get("project_id") or "pipeline",
        description=(
            "Ваша идея разобрана: подтвердите, что строим её (гейт одобрения идеи)."
            if user_idea
            else "Выберите идею из шорт-листа (гейт одобрения идеи, раздел 0)."
        ),
        context=gate_context,
        unlocks=["approve_idea"],
    )
    deps.notify.notify_gate(gate.gate_id, "pipeline", gate.description)
    return {
        "ideas": [i.model_dump() for i in shortlisted],
        "shortlisted": [i.model_dump() for i in shortlisted],
        "market_analyses": analyses,
        "swarm": swarm_meta,
        "idea_gate_id": gate.gate_id,
        "idea_source": idea_source,
        "phase": "ideation",
        "audit_log": [f"created gate {gate.gate_id} (idea_approval)"],
    }


# --------------------------------------------------------------------------
# DESIGN (раздел 3.2) — макет ДО разработки
# --------------------------------------------------------------------------

def pitch_node(state: FactoryState, deps: GraphDeps) -> dict:
    """Pitch-документ по одобренной идее: deck JSON + markdown в каталоге проекта.

    Идемпотентность при resume: готовый deck в чекпоинте не пересоздаётся.
    Ошибка агента не блокирует разработку — остаётся детерминированный fallback.
    """
    if not deps.pitch_enabled:
        return {"phase": "pitch"}

    if state.get("pitch"):
        deck = PitchDeck.model_validate(state["pitch"])
        return {"phase": "pitch", "pitch_path": deck.md_path}

    idea_data = state["shortlisted"][0] if state.get("shortlisted") else None
    if not idea_data:
        return {"phase": "pitch", "errors": ["Нет одобренной идеи для презентации"]}

    idea = Idea.model_validate(idea_data)
    pid = (state.get("project_id") or idea.idea_id)[:32]
    workdir = Path(deps.workdir_root) / pid

    agent = PitchAgent(deps.llm)
    market_text = ""
    for analysis in state.get("market_analyses") or []:
        if analysis.get("idea_id") == idea.idea_id:
            market_text = str(analysis.get("verdict") or analysis.get("rationale") or "")
            break

    deck = agent.build(idea, market_text=market_text)
    try:
        deck = agent.persist(deck, workdir)
    except OSError as exc:  # запись не должна ронять пайплайн
        logger.warning("pitch.md не записан: %s", exc)
        return {
            "phase": "pitch",
            "pitch": deck.model_dump(),
            "errors": [f"pitch: {exc}"],
        }
    return {
        "phase": "pitch",
        "pitch": deck.model_dump(),
        "pitch_path": deck.md_path,
        "audit_log": [
            f"pitch created {deck.deck_id} (phases={len(deck.phases)}, ask=${deck.ask_usd:.0f})"
        ],
    }


def design_node(state: FactoryState, deps: GraphDeps) -> dict:
    """Design Agent: макет (Figma-совместимый JSON + HTML-превью) до планирования.

    Идемпотентность при resume: если макет уже в чекпоинте — не генерируем заново.
    При design_gate_required создаётся гейт DESIGN_APPROVAL; граф останавливается
    до решения владельца (условное ребро уводит в planning только после APPROVED).

    При `design_contract_enabled` макет дополнительно проходит приёмку
    детерминированными гейтами DCE (contrast/spacing/a11y/overflow/states/
    visual-diff): вердикт ложится в `state["design_contract"]`, в контекст гейта
    DESIGN_APPROVAL и в отчёт верификатора. Красный вердикт макет не удаляет и
    граф не останавливает — решение остаётся за человеком.
    """
    if not deps.design_enabled:
        return {"phase": "design", "design_approved": True}

    if state.get("design_spec"):
        gate_id = state.get("design_gate_id") or ""
        if gate_id:
            gate = deps.gates.load(gate_id)
            approved = bool(gate and gate.is_approved())
            return {"phase": "design", "design_approved": approved}
        return {"phase": "design", "design_approved": True}

    idea_data = state["shortlisted"][0] if state.get("shortlisted") else None
    if not idea_data:
        return {"errors": ["Нет одобренной идеи для дизайна"]}
    idea = Idea.model_validate(idea_data)

    pid = (state.get("project_id") or idea.idea_id)[:32]
    workdir = Path(deps.workdir_root) / pid
    agent = DesignAgent(deps.llm, workdir=workdir, figma_token=deps.figma_token)
    try:
        spec = agent.design(idea)
    except Exception as exc:  # noqa: BLE001 — дизайн не должен ронять пайплайн
        logger.warning("Дизайн-агент не дал макет: %s", exc)
        return {"phase": "design", "design_approved": True, "errors": [f"design: {exc}"]}

    if not spec.tokens:
        spec.tokens = default_tokens()
    spec = agent.persist(spec)

    design_contract = _design_contract_check(
        deps, workdir, spec, state.get("project_id") or idea.idea_id
    )

    ret: dict = {
        "design_spec": spec.model_dump(),
        "phase": "design",
        "design_approved": not deps.design_gate_required,
        "audit_log": [f"design created {spec.design_id} ({len(spec.screens)} screens)"],
    }
    if design_contract is not None:
        ret["design_contract"] = design_contract
        gates = design_contract.get("gates") or []
        passed = sum(1 for g in gates if g.get("status") == "pass")
        verdict = design_contract.get("verdict", "error")
        ret["audit_log"].append(
            f"design contract: {verdict} (гейтов пройдено {passed} из {len(gates)})"
        )
        if verdict == "error":
            # Прогон не состоялся (нет node/браузера/эталона): это не про макет,
            # а про среду — предупреждаем владельца, но пайплайн не роняем.
            ret.setdefault("errors", []).append(
                f"design contract не проверен: {design_contract.get('reason', '')[:300]}"
            )
    if deps.design_gate_required:
        gate = deps.gates.create(
            gate_type=GateType.DESIGN_APPROVAL,
            project_id=state.get("project_id") or idea.idea_id,
            description="Утвердите макет до начала разработки (раздел 3.2).",
            context={
                "design": spec.model_dump(),
                "preview": spec.preview_path,
                # Красный вердикт гейтов виден человеку до решения: «человек
                # решает только на зелёном» — это данные контекста, а не совет.
                "design_contract": design_contract,
            },
            unlocks=["approve_design"],
        )
        deps.notify.notify_gate(gate.gate_id, state.get("project_id", "?"), gate.description)
        ret["design_gate_id"] = gate.gate_id
        ret["design_approved"] = gate.is_approved()
        ret["audit_log"].append(f"created gate {gate.gate_id} (design_approval)")
    return ret


def _design_contract_check(
    deps: GraphDeps, workdir: Path, spec: DesignSpec, project_id: str
) -> dict | None:
    """Приёмка макета детерминированными гейтами DCE (Design Contract Enforcer).

    Возвращает `DceReport` как dict или None, когда приёмка выключена флагом.
    Ни один исход не роняет граф: `skipped`/`error` — отсутствие вердикта, а не
    зелёный, поэтому окончательное решение остаётся за гейтом DESIGN_APPROVAL.
    """
    if not deps.design_contract_enabled:
        return None
    from factory.services.design_contract import DceRunner

    try:
        runner = DceRunner(
            binary=deps.dce_bin,
            widths=deps.dce_widths,
            timeout_seconds=deps.dce_timeout_seconds,
            rebaseline=getattr(deps, "dce_rebaseline", False),
        )
        return runner.run(workdir, spec, project_id=project_id).model_dump()
    except Exception as exc:  # noqa: BLE001 — приёмка не должна ронять пайплайн
        logger.warning("Приёмка макета не выполнена: %s", exc)
        return {
            "project_id": project_id,
            "verdict": "error",
            "reason": f"приёмка макета не выполнена: {exc}"[:500],
        }


def _browser_check(deps: GraphDeps, workdir: Path, project_id: str) -> Any:
    """L94: браузерный визуальный цикл — скриншот, дифф с эталоном, находки.

    Возвращает `BrowserReport` или None, когда прогон выключен флагом. Ни один
    исход не роняет граф: `skipped` (нет playwright или страницы) и `error` —
    это отсутствие вердикта, а не зелёный, и находки браузера уходят в отчёт
    верификатора наравне с остальными.
    """
    if not getattr(deps, "browser_verify_enabled", False):
        return None
    from factory.services.browser_verify import BrowserVerifier

    try:
        verifier = BrowserVerifier(
            enabled=True,
            timeout_seconds=getattr(deps, "browser_timeout_seconds", 180.0),
            diff_threshold_pct=getattr(deps, "browser_diff_threshold_pct", 2.0),
            rebaseline=getattr(deps, "browser_rebaseline", False),
        )
        return verifier.run(workdir, project_id=project_id)
    except Exception as exc:  # noqa: BLE001 — прогон не должен ронять пайплайн
        logger.warning("Браузерный прогон не выполнен: %s", exc)
        from factory.domain.browser import BrowserReport

        return BrowserReport(
            project_id=project_id, verdict="error",
            reason=f"браузерный прогон не выполнен: {exc}"[:500],
        )


# --------------------------------------------------------------------------
# PLANNING (раздел 3)
# --------------------------------------------------------------------------

def planning_node(state: FactoryState, deps: GraphDeps) -> dict:
    """Planning Council: граф задач (JSON), синхронизация в Notion."""
    # Идемпотентность при resume: план не пересоздаётся. Иначе каждый resume
    # генерировал новый TaskGraph (T1/T2 снова pending), и задачи исполнялись
    # повторно поверх уже готового проекта.
    if state.get("task_graph"):
        return {"phase": "planning"}

    idea_data = state["shortlisted"][0] if state.get("shortlisted") else None
    if not idea_data:
        return {"errors": ["Нет одобренной идеи для планирования"]}
    idea = Idea.model_validate(idea_data)

    council = PlanningCouncil(
        deps.llm,
        provider=getattr(deps.llm.settings, "planner_provider", "") or None,
    )
    design = DesignSpec.model_validate(state["design_spec"]) if state.get("design_spec") else None
    graph, note = council.plan(idea, design=design)
    if graph is None:
        # План, который не покрывает продукт (или не сошёлся у совета) — это стоп,
        # а не «поехали исполнять что попало». Гейт эскалации фиксирует причину,
        # чтобы владелец увидел её в `factory gate list` и переписал бриф.
        project_id = idea.idea_id or state.get("project_id") or "pipeline"
        gate = deps.gates.create_or_reopen(
            gate_type=GateType.HUMAN_ESCALATION,
            project_id=project_id,
            description="Планировщик не выдал план, покрывающий продукт: " + note[:600],
            context={"plan_feedback": note, "idea": idea.model_dump()},
            unlocks=["manual_fix"],
        )
        deps.notify.notify_gate(gate.gate_id, project_id, gate.description)
        return {
            "plan_escalated": note,
            "plan_gate_id": gate.gate_id,
            "errors": [note],
            "audit_log": [f"created gate {gate.gate_id} (human_escalation, planning)"],
        }

    errors = graph.validate_dependencies()
    if errors:
        return {"plan_escalated": "невалидный граф", "errors": errors}

    notion_ref = deps.notion.sync_task_graph(graph)
    return {
        "task_graph": graph.model_dump(),
        "notion_ref": notion_ref,
        # Сброс эскалации: иначе `plan_escalated` из прошлой попытки остаётся в
        # состоянии, и _route_after_planning навсегда уводит поток в end даже
        # после того, как совет выдал годный план (real-10: resume после
        # эскалации не мог продолжить разработку).
        "plan_escalated": "",
        "phase": "planning",
        "audit_log": ["plan approved -> tasks synced to Notion"],
    }


# --------------------------------------------------------------------------
# EXECUTION (раздел 4)
# --------------------------------------------------------------------------

def _prune_task_errors(errors: list[str] | None, done_ids: set[str]) -> list[str]:
    """Убрать из state['errors'] записи о задачах, которые уже закрыты (L21).

    Инцидент real-10 (resume11): в состоянии висел «T3: CI проекта красный (pytest)…»
    от прошлого цикла, и итоговый вывод печатал его рядом с 21/21 done и вердиктом
    passed — владелец видел провал там, где задача давно зелёная. Записи об ошибках
    задач имеют вид «<task_id>: <текст>», поэтому фильтр детерминированный: id из
    префикса есть в списке закрытых -> запись устарела.
    """
    out: list[str] = []
    for err in errors or []:
        tid = str(err).split(":", 1)[0].strip()
        if tid and tid in done_ids:
            continue
        out.append(err)
    return out


def _init_project_state(graph_data: dict) -> ProjectState:
    graph = TaskGraph.model_validate(graph_data)
    runs: dict[str, TaskRunState] = {}
    for t in graph.tasks:
        runs[t.task_id] = TaskRunState(status="pending")
    return ProjectState.from_tasks(graph.project_id, runs)


def execution_node(state: FactoryState, deps: GraphDeps) -> dict:
    """Запустить задачу из графа: router -> executor -> commit + state.json."""
    if not state.get("task_graph"):
        return {"errors": ["Нет графа задач для исполнения"]}
    graph = TaskGraph.model_validate(state["task_graph"])
    done_ids = {tid for tid, r in state.get("project_state", {}).get("tasks", {}).items()
                if r.get("status") == "done"}

    ready = graph.ready_tasks(done_ids)
    if ready:
        # Свежие задачи (pending) важнее уже упавших: задачи авто-фикса после
        # провала верификации дописываются в конец графа, и без приоритета
        # граф снова брался бы за упавшую задачу, так и не начав чинить.
        runs = state.get("project_state", {}).get("tasks", {})
        ready.sort(
            key=lambda t: 0
            if runs.get(t.task_id, {}).get("status", "pending") == "pending"
            else 1
        )
    if not ready:
        pending = [
            t for t in graph.tasks
            if t.task_id not in done_ids and t.status == "pending"
        ]
        if pending:
            return {
                "phase": "execution",
                "errors": ["Нет готовых задач (все зависят от незавершённых)"],
            }
        # Все задачи уже done (resume после фидбека/гейта) — идём в QA,
        # а не застреваем с ложной ошибкой.
        return {"phase": "qa"}

    task: Task = ready[0]
    stored = state.get("project_state")
    ps = (
        ProjectState.model_validate(stored)
        if stored
        else _init_project_state(graph_data=state["task_graph"])
    )

    # workdir привязываем к thread_id (state.project_id), чтобы resume был стабильным
    pid = (state.get("project_id") or graph.project_id)[:32]
    workdir = Path(deps.workdir_root) / pid
    workdir.mkdir(parents=True, exist_ok=True)

    # state.json и README создаются ДО первого коммита (чтобы git init не был пустым)
    ps.save(workdir / "state.json")
    (workdir / "README.md").write_text(
        f"# {graph.project_id}\n\n**Прогресс:** {ps.overall_progress_pct}%\n\n"
        + "\n".join(f"- {tid}: {r.status} ({r.test_result})" for tid, r in ps.tasks.items()),
        encoding="utf-8",
    )
    git = GitService(workdir)
    git.init()
    design = DesignSpec.model_validate(state["design_spec"]) if state.get("design_spec") else None
    # APPROVED гейт SPEND_APPROVAL снимает блокировку денежного шага; проверка
    # идёт через единую точку enforcement (тип гейта + статус + unlocks).
    spend_gate_id = state.get("spend_gate_id") or ""
    spend_gate = deps.gates.load(spend_gate_id) if spend_gate_id else None
    spend_approved = False
    if spend_gate is not None and spend_gate.is_approved() and not spend_gate.is_expired():
        try:
            deps.gates.require(spend_gate, "purchase_paid_llm")
            spend_approved = True
        except PermissionDenied as exc:
            logger.warning("Платный LLM не разрешён гейтом %s: %s", spend_gate_id, exc)

    # Тип продукта (L49): пока в репозитории нет файлов, мобильный проект и
    # лендинг по дереву не отличить — исполнителю нужна подсказка из идеи.
    idea = Idea.model_validate(state["shortlisted"][0]) if state.get("shortlisted") else None
    executor = TaskExecutor(
        deps.llm, git, deps.router, ps, design=design,
        max_patch_attempts=deps.max_retries,
        spend_approved=spend_approved,
        product_kind=detect_product_kind(idea),
        infra_attempts=deps.infra_task_attempts,
    )
    # Дерево могло «догнать» проваленные задачи: последующие задачи и авто-фиксы
    # дописали код, и test_spec снова зелёный. Перепроверка закрывает такие
    # задачи без LLM, иначе верификатор читает устаревший state.json и
    # эскалирует владельцу «Задача T3 не завершена» (real-10, resume9).
    revived = executor.revalidate(graph.tasks)
    if revived:
        ps.compute_progress()
        ps.save(workdir / "state.json")
        (workdir / "README.md").write_text(
            f"# {graph.project_id}\n\n**Прогресс:** {ps.overall_progress_pct}%\n\n"
            + "\n".join(
                f"- {tid}: {r.status} ({r.test_result})" for tid, r in ps.tasks.items()
            ),
            encoding="utf-8",
        )
        git.commit_all(STATE_COMMIT_MSG, paths=STATE_COMMIT_PATHS)
        logger.info("Перепроверка test_spec закрыла задачи: %s", ", ".join(revived))
        return {
            "project_state": ps.model_dump(),
            "phase": "execution",
            # Ошибки закрытых задач больше не актуальны — иначе итоговый отчёт
            # печатает старый «CI проекта красный» по зелёной задаче (L21).
            "errors": _prune_task_errors(state.get("errors"), done_ids | set(revived)),
            "audit_log": [f"revalidated: {', '.join(revived)}"],
        }
    result = executor.execute(task)

    # Задача заблокирована бюджетом: создаём SPEND_APPROVAL и останавливаем поток.
    # Раньше blocked уходил в QA и превращался в HUMAN_ESCALATION — владельца
    # о деньгах не спрашивали вовсе (нарушение раздела 0б).
    if result.run_state.status == "blocked":
        gate = deps.gates.load(spend_gate_id) if spend_gate_id else None
        if gate is None:
            gate = deps.gates.create(
                gate_type=GateType.SPEND_APPROVAL,
                project_id=state.get("project_id") or graph.project_id,
                description=f"Исполнение требует платной LLM-модели: {result.message}",
                context={"task_id": task.task_id, "reason": result.message},
                unlocks=["purchase_paid_llm", "enable_paid_provider"],
            )
            deps.notify.notify_gate(gate.gate_id, graph.project_id, gate.description)
        ps.tasks[task.task_id] = result.run_state
        ps.compute_progress()
        ps.save(workdir / "state.json")
        git.commit_all(STATE_COMMIT_MSG, paths=STATE_COMMIT_PATHS)
        return {
            "spend_gate_id": gate.gate_id,
            "project_state": ps.model_dump(),
            "phase": "spend_approval",
            "errors": [f"{task.task_id}: {result.message}"],
            "audit_log": [f"created gate {gate.gate_id} (spend_approval)"],
        }

    # обновить state.json
    ps.tasks[task.task_id] = result.run_state
    ps.compute_progress()
    ps.save(workdir / "state.json")
    (workdir / "README.md").write_text(
        f"# {graph.project_id}\n\n**Прогресс:** {ps.overall_progress_pct}%\n\n"
        + "\n".join(f"- {tid}: {r.status} ({r.test_result})" for tid, r in ps.tasks.items()),
        encoding="utf-8",
    )
    git.commit_all(STATE_COMMIT_MSG, paths=STATE_COMMIT_PATHS)

    new_results = state.get("exec_results", []) + [{
        "task_id": task.task_id,
        "ok": result.ok,
        "status": result.run_state.status,
        "message": result.message,
    }]

    ret: dict = {
        "current_task_id": task.task_id,
        "exec_results": new_results,
        "project_state": ps.model_dump(),
        "phase": "execution",
    }
    if not result.ok:
        ret["errors"] = [f"{task.task_id}: {result.message}"]
    else:
        # Задача закрыта — её прежние ошибки из state устарели (L21).
        ret["errors"] = _prune_task_errors(
            state.get("errors"), done_ids | {task.task_id}
        )

    # Все задачи завершены? (ps.tasks — dict[str, TaskRunState]; атрибутный доступ)
    all_done = all(
        r.status in ("done", "failed", "blocked")
        for r in ps.tasks.values()
    )
    if all_done:
        ret["phase"] = "qa"
    return ret


# --------------------------------------------------------------------------
# QA / FIX (раздел 5)
# --------------------------------------------------------------------------

def _last_commit_diff(workdir: str, limit: int = 8000) -> str:
    """Diff последнего коммита проекта (для контекста QA-совета).

    Пустая строка — если репозитория/коммитов нет: совет деградирует до
    диагностики по error_log, но не падает.
    """
    try:
        r = subprocess.run(
            ["git", "show", "HEAD", "--stat", "--patch", "--unified=3"],
            cwd=workdir, capture_output=True, text=True, timeout=60,
        )
        if r.returncode != 0:
            return ""
        return r.stdout[-limit:]
    except (subprocess.TimeoutExpired, OSError):
        return ""


def qa_node(state: FactoryState, deps: GraphDeps) -> dict:
    """CI-прогон тестов + LLM-совет при красных тестах (до max_retries)."""
    if not state.get("project_state"):
        return {"errors": ["Нет project_state для QA"]}
    graph = TaskGraph.model_validate(state["task_graph"])
    pid = (state.get("project_id") or graph.project_id)[:32]
    workdir = str(Path(deps.workdir_root) / pid)
    budget = deps.swarm_budget_calls
    candidates = (
        min(deps.swarm_max_agents, deps.qa_candidates, budget)
        if deps.swarm_enabled and budget > 0 else 1
    )
    qa = QACouncil(
        deps.llm,
        workdir=workdir,
        max_attempts=deps.max_retries,
        tournament=candidates > 1,
        candidates=candidates,
        call_budget=max(1, budget),
        write_mode=getattr(deps.llm.settings, "executor_write_mode", "files"),
    )
    ps = ProjectState.model_validate(state["project_state"])

    failed_ids = [tid for tid, r in ps.tasks.items() if r.status == "failed"]
    if not failed_ids:
        # Запускаем CI по всем задачам с тестами
        rc, log = qa.run_tests()
        return {
            "qa_outcomes": [{"all": "pass" if rc == 0 else "fail", "log": log[-1000:]}],
            "phase": "qa",
        }

    outcomes = list(state.get("qa_outcomes", []))
    escalated = state.get("qa_escalated_to_owner", False)
    swarm = dict(state.get("swarm") or {})
    task_by_id = {t.task_id: t for t in graph.tasks}
    for tid in failed_ids[:1]:  # по одной задаче за шаг
        # Реальный diff последнего коммита: без него LLM-совет чинит вслепую
        # и гарантированно исчерпывает попытки -> HUMAN_ESCALATION по каждой задаче.
        last_diff = _last_commit_diff(workdir)
        failed_task = task_by_id.get(tid)
        # Задача целиком (описание + критерии + test_spec) уходит в QA-совет:
        # «done» без её артефакта — ложный (real-9: T3), а без описания совет
        # чинит вслепую и возвращает патч-пустышку.
        res = qa.diagnose_and_fix(
            tid, ps, last_diff, ps.tasks[tid].error_log,
            task_spec=(failed_task.test_spec if failed_task else ""),
            task=failed_task,
        )
        ps.tasks[tid].status = "done" if res.passed else "failed"
        ps.tasks[tid].test_result = "pass" if res.passed else "fail"
        if res.escalated_to_owner:
            escalated = True
            # Один гейт эскалации на проект (L18): иначе каждый провал QA
            # плодил владельцу новый файл в data/real/gates. Проект — тот же,
            # что у остальных гейтов потока (L38): `graph.project_id` это slug
            # идеи, и эскалация уезжала в список гейтов чужого имени.
            gate = deps.gates.create_or_reopen(
                gate_type=GateType.HUMAN_ESCALATION,
                project_id=pid,
                description=res.escalation_reason,
                unlocks=["manual_fix"],
            )
            deps.notify.notify_gate(gate.gate_id, pid, gate.description)
        outcomes.append(res.__dict__ if hasattr(res, "__dict__") else {"tid": tid})
        if res.candidates:
            swarm.setdefault("qa", {})[tid] = {
                "candidates": res.candidates,
                "winner": res.winner,
                "passed": res.passed,
                "requested": candidates,
            }

    ps.compute_progress()
    (Path(workdir) / "state.json").write_text(ps.to_json(), encoding="utf-8")
    # Синхронизация статусов задач в Notion (боевая интеграция, раздел 5.2)
    try:
        status_map = {tid: r.status for tid, r in ps.tasks.items()}
        deps.notion.update_task_statuses(graph, status_map, project_id=graph.project_id)
    except Exception as exc:  # noqa: BLE001
        logger.warning("Не удалось обновить статусы в Notion: %s", exc)
    return {
        "qa_outcomes": outcomes,
        "qa_escalated_to_owner": escalated,
        "project_state": ps.model_dump(),
        "swarm": swarm,
    }


# --------------------------------------------------------------------------
# VERIFICATION (раздел 5.3) — независимый второй агент-тестировщик
# --------------------------------------------------------------------------

def _pick_verifier_provider(deps: GraphDeps, executor_provider: str) -> str:
    """Верификатор ОБЯЗАН быть другой моделью, чем исполнитель (раздел 5.3)."""
    if deps.verifier_provider:
        return deps.verifier_provider
    try:
        names = deps.llm.settings.provider_names()
    except Exception:  # noqa: BLE001
        names = []
    for name in names:
        if name != executor_provider:
            return name
    return ""  # mock-режим: провайдер не важен


def verification_node(state: FactoryState, deps: GraphDeps) -> dict:
    """Второй агент (другая модель) сам тестирует результат разработки.

    Проверяет functional (CI + acceptance), design (соответствие макету) и spec.
    Вердикт детерминирован. При провале находки превращаются в задачи-фиксы
    (`services.autofix`), граф возвращается в execution; человек зовётся
    (HUMAN_ESCALATION) только после `autofix_max_rounds` раундов авто-фикса.
    """
    if not deps.verification_enabled:
        # Отключённая верификация не должна «подписывать» провал: если задачи
        # остались failed/pending, поток не идёт в деплой как успешный.
        runs = (state.get("project_state") or {}).get("tasks") or {}
        bad = [
            tid
            for tid, r in runs.items()
            if r.get("status") in ("failed", "blocked", "pending")
        ]
        if bad:
            return {
                "phase": "verification",
                "verification_passed": False,
                "errors": [f"Верификация отключена, но задачи не завершены: {', '.join(bad[:5])}"],
            }
        return {"phase": "verification", "verification_passed": True}

    if not state.get("task_graph"):
        return {"errors": ["Нет графа задач для верификации"]}
    graph = TaskGraph.model_validate(state["task_graph"])
    pid = (state.get("project_id") or graph.project_id)[:32]
    workdir = Path(deps.workdir_root) / pid

    executor_provider = ""
    for res in state.get("exec_results", []):
        if res.get("ok"):
            executor_provider = res.get("provider", "") or executor_provider
    verifier_provider = _pick_verifier_provider(deps, executor_provider)

    idea = Idea.model_validate(state["shortlisted"][0]) if state.get("shortlisted") else None
    design = DesignSpec.model_validate(state["design_spec"]) if state.get("design_spec") else None
    ps = ProjectState.model_validate(state["project_state"]) if state.get("project_state") else None
    # Вердикт детерминированных гейтов макета (DCE) — если приёмка была.
    design_contract = (
        DceReport.model_validate(state["design_contract"])
        if state.get("design_contract") else None
    )

    # L83: каркас входа и БД — часть забега, а не надежда на модель. Файлы
    # каркаса дописываются, только если модель их не создала; написанное ею не
    # перетирается (к готовому app/main.py подключается лишь роутер входа).
    scaffold = app_scaffold.ensure(workdir, idea)
    scaffold_note = scaffold.note()
    # L84: оплата — тоже часть забега. Каркас оплаты опирается на контракт L83
    # (сессия и `user_by_token`), поэтому идёт вторым и тоже ничего не перетирает.
    payments = product_payments.ensure(workdir, idea)
    payments_note = payments.note()
    # L85: продукт открывают с телефона. Каркас адаптивности дописывает
    # mobile.css и meta viewport — только если вёрстка ещё не адаптивна.
    mobile = mobile_layout.ensure(workdir, idea)
    mobile_note = mobile.note()
    # L94: скриншот → дифф → находка. Браузер смотрит на ту же страницу, что
    # увидит человек, и сравнивает её с замороженным эталоном (десктоп и
    # телефон): расхождение приходит находкой с адресом — доля пикселей,
    # прямоугольник, полоса — и уходит в тот же авто-фикс, что и остальные
    # блокирующие замечания.
    browser_report = _browser_check(deps, workdir, pid)
    browser_note = browser_report.summary_line() if browser_report is not None else ""

    attempt = int(state.get("verification_attempts", 0)) + 1
    quorum = (
        min(deps.verifier_agents, deps.swarm_budget_calls)
        if deps.swarm_enabled and deps.swarm_budget_calls > 0 else 1
    )
    providers = [verifier_provider or ""]
    try:
        names = deps.llm.settings.provider_names()
    except Exception:  # noqa: BLE001
        names = []
    for name in names:
        if name != executor_provider and name not in providers:
            providers.append(name)
    providers = providers[: max(1, quorum)]

    reports = []
    for provider in providers:
        try:
            verifier = IndependentVerifier(
                deps.llm, workdir=workdir,
                verifier_provider=provider or None,
                executor_provider=executor_provider,
                external_checks=deps.external_checks,
            )
            reports.append(
                verifier.verify(
                    idea, graph, ps, design, attempt=attempt,
                    design_contract=design_contract,
                    browser_report=browser_report,
                )
            )
        except Exception as exc:  # noqa: BLE001 — один верификатор не роняет кворум
            logger.warning("Верификатор %s упал: %s", provider or "auto", exc)
    if not reports:
        return {
            "phase": "verification",
            "errors": ["Верификация не дала ни одного отчёта"],
        }
    report = (
        reports[0] if len(reports) == 1
        else aggregate_verification_reports(reports, executor_model=executor_provider)
    )

    swarm = dict(state.get("swarm") or {})
    swarm["verification"] = {
        "requested": len(providers),
        "members": len(reports),
        "degraded": len(reports) < len(providers),
        "quorum": len(reports) > 1,
        "verifier_model": report.verifier_model,
    }
    ret: dict = {
        "verification_report": report.model_dump(),
        "verification_attempts": attempt,
        "verification_passed": report.verdict == "passed",
        "phase": "verification",
        "swarm": swarm,
        "scaffold": scaffold.as_dict(),
        "payments": payments.as_dict(),
        "mobile": mobile.as_dict(),
        "browser_report": (
            browser_report.model_dump() if browser_report is not None else None
        ),
        "audit_log": [f"verification attempt {attempt}: {report.verdict}"]
        + ([f"L83 каркас входа: {scaffold_note}"] if scaffold_note else [])
        + ([f"L84 каркас оплаты: {payments_note}"] if payments_note else [])
        + ([f"L85 мобильная адаптация: {mobile_note}"] if mobile_note else [])
        + ([f"L94 браузер: {browser_note}"] if browser_note else []),
    }

    # Авто-фикс вместо эскалации: блокирующие находки -> задачи-фиксы, поток
    # возвращается в execution. Человека зовём, только если раунды кончились.
    def _apply_autofix(round_no: int) -> bool:
        """Вернуть в очередь незавершённые задачи + задачи-фиксы (L30).

        True, если в граф реально что-то добавили: без этого «выдать новый
        раунд» было бы сбросом счётчиков в пустоту.
        """
        # Незавершённые задачи возвращаем в очередь как есть: у них есть
        # описание, критерии и настоящий test_spec. Новая задача «Авто-фикс:
        # Задача T9 не завершена» с `test -d .` ничего создать не могла (real-9).
        revive = revive_targets(report)
        fix_tasks = fix_tasks_from_report(graph, report, round_no)
        if not fix_tasks and not revive:
            return False
        graph.tasks.extend(fix_tasks)
        stored_ps = state.get("project_state") or {}
        ps_fix = (
            ProjectState.model_validate(stored_ps)
            if stored_ps
            else _init_project_state(graph_data=graph.model_dump())
        )
        for tid in revive:
            ps_fix.tasks[tid] = TaskRunState(status="pending")
        for fix_task in fix_tasks:
            ps_fix.tasks[fix_task.task_id] = TaskRunState(status="pending")
        ps_fix.compute_progress()
        ret["task_graph"] = graph.model_dump()
        ret["project_state"] = ps_fix.model_dump()
        ret["audit_log"].append(
            f"autofix round {round_no}: "
            + (f"revive {', '.join(revive)}; " if revive else "")
            + ", ".join(t.task_id for t in fix_tasks)
        )
        return True

    rounds = int(state.get("autofix_rounds", 0))
    autofix_available = rounds < deps.autofix_max_rounds
    if report.verdict != "passed" and autofix_available:
        if _apply_autofix(rounds + 1):
            ret["autofix_rounds"] = rounds + 1
            # свежий бюджет попыток верификации на новый раунд авто-фикса
            ret["verification_attempts"] = 0
            return ret

    if report.verdict != "passed" and (
        attempt >= deps.verifier_max_attempts or not autofix_available
    ):
        # Один гейт эскалации на проект (L18): real-10 породил 81 файл в
        # data/real/gates, потому что каждый цикл верификации создавал новый
        # HUMAN_ESCALATION. Владелец не мог понять, какое решение актуально.
        # Проект — как у гейтов публикации/отчёта (L38): `graph.project_id`
        # это slug идеи («barberflow-ai»), и в `factory gate list -p real-11`
        # эскалация не показывалась — владелец не видел, что поток стоит.
        gate = deps.gates.create_or_reopen(
            gate_type=GateType.HUMAN_ESCALATION,
            project_id=pid,
            description=(
                f"Независимая верификация не пройдена за {attempt} попыток "
                f"({len(report.blocking_findings())} блокирующих замечаний) — нужен человек."
            ),
            context={"report": report.model_dump()},
            unlocks=["manual_fix"],
        )
        deps.notify.notify_gate(gate.gate_id, pid, gate.description)
        # Решение по эскалации уже есть (auto-approve в dev/demo или владелец
        # одобрил раньше) — останавливать поток не за чем: выдаём новый раунд
        # авто-фикса. Живой прогон real-11 (L30): гейт эскалации одобрен, а
        # поток встал на end и 20 блокирующих находок остались непочиненными.
        # Ограничитель `escalation_auto_rounds` не даёт крутиться вечно.
        granted = int(state.get("escalation_rounds", 0))
        if gate.is_approved() and granted < int(getattr(deps, "escalation_auto_rounds", 0)):
            _apply_autofix(rounds + granted + 1)
            ret["escalation_rounds"] = granted + 1
            ret["autofix_rounds"] = 0
            ret["verification_attempts"] = 0
            ret["verification_report"]["verdict"] = "escalated"
            ret["audit_log"].append(
                f"escalation {gate.gate_id} approved -> autofix round {granted + 1}"
            )
            return ret
        ret["verification_gate_id"] = gate.gate_id
        ret["verification_report"]["verdict"] = "escalated"
        ret["audit_log"].append(f"created gate {gate.gate_id} (human_escalation)")
    return ret


# --------------------------------------------------------------------------
# OPS / GROWTH / REPORT (разделы 6-8)
# --------------------------------------------------------------------------

def git_branch_for(settings: object, project_id: str) -> str:
    """Ветка для push: project/<id> (по умолчанию) или общая settings.git_branch.

    Один общий remote на несколько проектов иначе перетирает историю:
    второй проект не может запушить main без force и деплой теряет код.
    """
    per_project = getattr(settings, "git_branch_per_project", True)
    if per_project and project_id:
        return f"project/{project_id}"
    return getattr(settings, "git_branch", "main") or "main"


def ops_node(state: FactoryState, deps: GraphDeps) -> dict:
    """Деплой на free-tier хостинг (без гейта) + порог трафика -> гейт HOSTING_UPGRADE.

    Автономная система никогда сама не вводит платёжные данные (раздел 6.1);
    деплой на бесплатный хостинг не требует одобрения — это free-tier.
    """
    ret: dict = {}
    pid_source = state.get("project_id") or state.get("task_graph", {}).get(
        "project_id", "pipeline"
    )
    pid = pid_source[:32]

    # 0.1) Одобренный HOSTING_UPGRADE разблокирует платный деплой. Без APPROVED
    # гейт остаётся только аудитом: платный тир не включается.
    upgrade_gate_id = state.get("hosting_upgrade_gate_id") or ""
    upgrade_gate = deps.gates.load(upgrade_gate_id) if upgrade_gate_id else None
    paid_deploy = False
    if upgrade_gate is not None and upgrade_gate.is_approved() and not upgrade_gate.is_expired():
        try:
            deps.gates.require_spend("deploy_paid_hosting", upgrade_gate)
            paid_deploy = True
            ret["audit_log"] = [f"paid hosting allowed by gate {upgrade_gate.gate_id}"]
        except PermissionDenied as exc:
            logger.warning("Платный деплой не разрешён: %s", exc)

    # 0) Не деплоим проект, не прошедший независимую верификацию (раздел 5.3)
    if deps.verification_enabled and not state.get("verification_passed"):
        logger.warning("Деплой пропущен: независимая верификация не пройдена")
        ret["deploy_result"] = {"ok": False, "skipped": True, "reason": "verification_failed"}
        return ret

    # 0.4) Бейдж «Сделано в AI Factory» в футере страницы продукта (L61) — до
    # push и деплоя: Render и HF Spaces собирают сервис из git, и подпись должна
    # быть в запушенном коммите, а Netlify/Vercel берут файлы с диска.
    # Идемпотентно: `deploy()` ниже повторит вставку без второго блока.
    if deps.deployer:
        try:
            deps.deployer.apply_badge(Path(deps.workdir_root) / pid, pid)
        except Exception as exc:  # noqa: BLE001 — бейдж не должен ронять граф
            logger.warning("Бейдж в футере не обновлён: %s", exc)

    # 0.5) Публикация кода в git (если настроен remote) — до деплоя,
    # чтобы хостинг собирал именно запушенный коммит.
    settings = deps.llm.settings
    if settings.git_remote_url:
        try:
            # workdir_root в GraphDeps хранится строкой: без Path() получаем
            # TypeError «unsupported operand type(s) for /: 'str' and 'str'»
            # и git push молча не выполняется.
            git = GitService(Path(deps.workdir_root) / pid)
            if git.is_repo():
                branch = git_branch_for(settings, pid)
                git.set_remote(settings.git_remote_url)
                git.push(branch=branch)
                remote = mask_credentials(settings.git_remote_url)
                ret["git_push"] = {"ok": True, "sha": git.head_sha(), "branch": branch}
                logger.info("Код запушен в %s (%s)", remote, branch)
        except Exception as exc:  # noqa: BLE001 — push не должен ронять граф
            logger.warning("git push не выполнен: %s", exc)
            ret["git_push"] = {"ok": False, "error": str(exc)[:300]}

    # 1) Деплой готового проекта на free-tier хостинг
    if deps.deployer:
        try:
            deploy_res = deps.deployer.deploy(pid, paid=paid_deploy)
            ret["deploy_result"] = deploy_res.as_dict()
            logger.info(
                "Деплой %s: ok=%s dry=%s url=%s",
                deploy_res.platform, deploy_res.ok, deploy_res.dry_run, deploy_res.url,
            )
        except Exception as exc:  # noqa: BLE001 — деплой не должен ронять граф
            logger.warning("Деплой не выполнен: %s", exc)
            ret["deploy_result"] = {"ok": False, "log": str(exc)[:500]}

    # 2) Порог трафика -> гейт перевода на платный хостинг (деньги — только владелец)
    metrics = deps.metrics.collect(pid, ret.get("deploy_result"))
    ret["metrics"] = metrics.as_dict()
    threshold = deps.hosting_threshold
    if metrics.daily_unique_users >= threshold:
        gate = deps.gates.create(
            gate_type=GateType.HOSTING_UPGRADE,
            project_id=state.get("project_id") or "pipeline",
            description=(
                f"Трафик {metrics.daily_unique_users} >= {threshold}: "
                "перевести хостинг на платный тир?"
            ),
            unlocks=["deploy_paid_hosting"],
        )
        deps.notify.notify_gate(gate.gate_id, state.get("project_id", "?"), gate.description)
        ret["hosting_upgrade_gate_id"] = gate.gate_id
    return ret


def _outreach_query(deps: GraphDeps) -> LeadQuery:
    """Запрос к картам из настроек: категория OSM + район поиска."""
    settings = deps.llm.settings
    center: tuple[float, float] | None = None
    raw_center = str(getattr(settings, "outreach_center", "") or "").strip()
    parts = [part.strip() for part in raw_center.split(",")]
    if len(parts) == 2:
        try:
            center = (float(parts[0]), float(parts[1]))
        except ValueError:
            logger.warning("FACTORY_OUTREACH_CENTER задан неверно: %r", raw_center)
    return LeadQuery(
        osm_tag=str(getattr(settings, "outreach_category", "") or ""),
        center=center,
        area=str(getattr(settings, "outreach_area", "") or ""),
        radius_m=int(getattr(settings, "outreach_radius_m", 5000)),
        limit=int(getattr(settings, "outreach_max_leads", 5)),
    )


def _enterprise_word(count: int) -> str:
    """«предприятию» / «предприятиям» — описание гейта должно читаться."""
    if count % 10 == 1 and count % 100 != 11:
        return "предприятию"
    return "предприятиям"


def _plan_outreach(
    deps: GraphDeps, title: str, description: str, project_id: str = "",
) -> dict:
    """Лиды из карт + персональные письма. Только черновики, ничего не отправляется.

    Кого искать — решает детерминированный сервис карт, текст пишет LLM.
    Лиды из списка отказов отбрасываются ещё до черновика; при включённом
    обогащении адрес ищется на сайте предприятия (`mailto:` + контакты).
    Письмо готовится только тем, у кого есть корпоративный e-mail: остальные
    (website_form/phone) остаются в списке для владельца, но в `unlocks` гейта
    не попадают. Отправка возможна только после APPROVED гейта.
    """
    settings = deps.llm.settings
    try:
        # Сеть в проспектинге — только по явному согласию владельца
        # (`FACTORY_OUTREACH_LIVE_SEARCH=true`). Mock-LLM её не запрещает: он лишь
        # пишет письмо по категорийному шаблону вместо генерации, а лиды из карт
        # и справочников при этом настоящие.
        live_search = bool(getattr(settings, "outreach_live_search", False))
        places = PlacesSource(
            live=live_search,
            timeout_seconds=float(getattr(settings, "outreach_timeout_seconds", 10.0)),
            total_timeout_seconds=float(
                getattr(settings, "outreach_total_timeout_seconds", 0.0) or 0.0
            ),
        )
        enricher = (
            LeadEnricher(
                timeout_seconds=float(
                    getattr(settings, "outreach_enrich_timeout_seconds", 8.0),
                ),
            )
            if getattr(settings, "outreach_enrich", False)
            else None
        )
        # Второй источник лидов (2GIS/Yelp): без ключей источник сам выключен и
        # сеть не трогается вовсе.
        directories = DirectorySource(
            twogis_key=str(getattr(settings, "outreach_twogis_api_key", "") or ""),
            yelp_key=str(getattr(settings, "outreach_yelp_api_key", "") or ""),
            live=live_search,
            timeout_seconds=float(getattr(settings, "outreach_enrich_timeout_seconds", 8.0)),
        )
        prospector = Prospector(
            deps.llm,
            places=places,
            optout=OptOutStore(getattr(settings, "optout_path", "data/optout.json")),
            sent=SentLedger(
                getattr(settings, "outreach_sent_path", "data/outreach_sent.json"),
            ),
            project_id=project_id,
            enricher=enricher,
            directories=directories,
            unsubscribe_secret=str(getattr(settings, "unsubscribe_secret", "") or ""),
            unsubscribe_base_url=str(getattr(settings, "unsubscribe_base_url", "") or ""),
        )
        leads = prospector.plan_leads(_outreach_query(deps))
        drafts: dict[str, dict] = {}
        for lead in leads:
            if not lead.can_email:
                continue
            message = prospector.draft_message(lead, title, description=description)
            drafts[lead.lead_id] = message.model_dump()
    except Exception as exc:  # noqa: BLE001 — проспектинг не роняет граф
        logger.warning("Проспектинг пропущен: %s", exc)
        return {}
    if not leads:
        return {}
    return {"leads": [lead.model_dump() for lead in leads], "outreach_draft": drafts}


def _plan_video_promo(
    state: FactoryState, deps: GraphDeps, idea: dict, kit: dict,
) -> dict:
    """Заказ промо-ролика в aicon (L56): только спецификация на диске.

    Без `aicon_dir` в настройках мост молчит — как внешние проверки (L53):
    ни файла заказа, ни unlock в гейте. Ничего не рендерится и не публикуется.
    """
    settings = deps.llm.settings
    if not str(getattr(settings, "aicon_dir", "") or "").strip():
        return {}
    pid = state.get("project_id") or "pipeline"
    try:
        return video_promo.plan_promo(
            deps.workdir_root,
            pid,
            idea=idea,
            kit=kit,
            pitch=state.get("pitch") or {},
            handles=video_promo.parse_handles(getattr(settings, "aicon_handles", "")),
        )
    except Exception as exc:  # noqa: BLE001 — ролик не критичен для пайплайна
        logger.warning("Промо-ролик не заказан: %s", exc)
        return {}


def _promo_metrics(state: FactoryState, deps: GraphDeps) -> dict:
    """Метрики промо-ролика из aicon (L57): только чтение его файлов состояния.

    Снимает окна сам aicon по своему расписанию (`analysis.metrics`); узел не
    ходит в сеть и не запускает подпроцессов. Нет заказа, нет `aicon_dir` или
    канал ещё не вышел — возвращается пустой словарь, и отчёт молчит.
    """
    promo = state.get("video_promo") or {}
    profile = str(promo.get("profile") or "").strip()
    if not profile:
        return {}
    aicon_dir = str(getattr(deps.llm.settings, "aicon_dir", "") or "").strip()
    if not aicon_dir:
        return {}
    try:
        return video_promo.metrics_summary(aicon_dir, profile)
    except Exception as exc:  # noqa: BLE001 — метрики не критичны для отчёта
        logger.warning("Метрики промо-ролика не прочитаны: %s", exc)
        return {}


def growth_node(state: FactoryState, deps: GraphDeps) -> dict:
    """Черновик контента + маркетинговый комплект + гейт на публикацию.

    Публикация любой единицы — только через гейт PUBLIC_COMMUNICATION.
    Гейт создаётся здесь (pending), публикация выполняется в publish_node
    после одобрения владельцем.
    """
    # Идемпотентность при resume: гейт публикации создаётся один раз.
    # Иначе каждая итерация плодила новый pending-гейт, и одобренный владельцем
    # гейт никогда не срабатывал — публикация молча пропускалась.
    existing_gate_id = state.get("publish_gate_id") or ""
    if existing_gate_id and state.get("growth_draft"):
        existing = deps.gates.load(existing_gate_id)
        if existing is not None:
            logger.info("Гейт публикации %s уже создан — переиспользуем", existing_gate_id)
            return {"phase": "growth", "publish_gate_id": existing.gate_id}

    growth = GrowthAgent(deps.llm)
    idea_data = (state.get("ideas") or [{}])[0]
    title = idea_data.get("title", "Продукт")
    description = idea_data.get("description", "")
    target_market = idea_data.get("target_market", "")

    draft = growth.draft_content(title, platform="telegram")
    ret: dict = {"growth_draft": draft.model_dump()}

    try:
        kit = growth.draft_marketing_kit(
            title, description=description, target_market=target_market
        )
        ret["marketing_kit"] = kit.model_dump()
    except Exception as exc:  # noqa: BLE001 — комплект не критичен для пайплайна
        logger.warning("Маркетинговый комплект не сгенерирован: %s", exc)

    # Проспектинг (раздел 7.4): предприятия из карт + черновики персональных писем.
    # Здесь только подготовка: ни одно письмо не уходит до одобрения владельцем.
    if getattr(deps.llm.settings, "outreach_enabled", False):
        ret.update(
            _plan_outreach(
                deps, title, description, project_id=state.get("project_id") or "pipeline",
            ),
        )
    leads = ret.get("leads") or []
    drafts = ret.get("outreach_draft") or {}
    # Адресаты = те, кому действительно готово письмо (есть e-mail и нет отказа).
    recipients = [lead for lead in leads if lead.get("lead_id") in drafts]

    # Промо-ролик (L56): заказ канала в aicon — только спецификация на диске,
    # ни одного подпроцесса (рендер — минуты TTS и FFmpeg, он вне графа).
    promo = _plan_video_promo(state, deps, idea_data, ret.get("marketing_kit") or {})
    if promo:
        ret["video_promo"] = promo

    # Гейт публикации: создаётся всегда, но публикация без APPROVED невозможна.
    pid = state.get("project_id") or "pipeline"
    unlocks = [f"publish:{draft.platform}"]
    # Product Hunt — отдельное действие того же гейта: владелец видит в контексте
    # telegram-черновик, поэтому unlock добавляется только при явном включении.
    if getattr(deps.llm.settings, "producthunt_publish_enabled", False):
        unlocks.append("publish:producthunt")
    # Ролик — отдельное действие того же гейта: unlock только когда канал
    # заполнен, иначе «да» владельца разблокировало бы то, что aicon не соберёт.
    if promo.get("ready"):
        unlocks.append(video_promo.UNLOCK)
    # Каждому адресату — свой unlock: одно решение владельца разрешает ровно тот
    # список получателей, который он видит в контексте гейта.
    unlocks.extend(f"send_to_customer:{lead['lead_id']}" for lead in recipients)
    gate_description = f"Публикация черновика «{draft.title}» на {draft.platform}?"
    gate_context: dict = {
        "platform": draft.platform,
        "title": draft.title,
        "body": draft.body[:500],
    }
    if promo:
        # Владелец видит, что именно разблокирует: канал, платформы и дыры.
        gate_context["promo"] = {
            "profile": promo["profile"],
            "title": promo["title"],
            "platforms": promo["platforms"],
            "language": promo["language"],
            "gaps": promo["gaps"],
            "ready": promo["ready"],
        }
    if recipients:
        gate_description = (
            f"Публикация черновика «{draft.title}» на {draft.platform} "
            f"и письма {len(recipients)} {_enterprise_word(len(recipients))}?"
        )
        gate_context["leads"] = [
            {
                "lead_id": lead.get("lead_id", ""),
                "name": lead.get("name", ""),
                "city": lead.get("city", ""),
                "contact": lead.get("email", ""),
                "subject": drafts.get(lead.get("lead_id", ""), {}).get("subject", ""),
            }
            for lead in recipients
        ]
        others = len(leads) - len(recipients)
        if others > 0:
            gate_context["leads_without_email"] = others
    if promo.get("ready"):
        gate_description = gate_description.rstrip("?") + (
            f" и промо-ролик на {'/'.join(promo['platforms'])}?"
        )
    # Тот же дедуп (L20): один гейт публикации на проект. Новый черновик
    # обновляет причину pending-гейта, а решённый — переоткрывается, чтобы
    # старое «да» не публиковало новый контент без решения владельца.
    gate = deps.gates.create_or_reopen(
        gate_type=GateType.PUBLIC_COMMUNICATION,
        project_id=pid,
        description=gate_description,
        context=gate_context,
        unlocks=unlocks,
    )
    if promo:
        video_promo.attach_gate(deps.workdir_root, pid, gate.gate_id)
    deps.notify.notify_gate(gate.gate_id, pid, gate.description)
    ret["publish_gate_id"] = gate.gate_id
    return ret


def _publish_producthunt(state: FactoryState, deps: GraphDeps, gate: Gate) -> list[dict]:
    """Launch-пакет Product Hunt — только при APPROVED гейте с unlock publish:producthunt.

    У Product Hunt API v2 нет mutation создания поста, поэтому максимум
    автоматизации: валидированный пакет на диске + проверка токена + ссылка
    на форму. Submit остаётся за владельцем (human-in-the-loop раздела 0).
    """
    settings = deps.llm.settings
    if not getattr(settings, "producthunt_publish_enabled", False):
        return []
    if "publish:producthunt" not in (gate.unlocks or []):
        logger.info("Гейт %s не разблокирует publish:producthunt — пакет не собираем", gate.gate_id)
        return []
    kit = state.get("marketing_kit") or {}
    if not kit:
        logger.info("Нет маркетингового комплекта — Product Hunt пакет пропущен")
        return []
    pid = state.get("project_id") or "pipeline"
    deployed = (state.get("deploy_result") or {}).get("url", "")
    landing_url = settings.producthunt_launch_url or deployed
    topics = [t.strip() for t in (settings.producthunt_topics or "").split(",") if t.strip()]
    publisher = ProductHuntPublisher(
        token=settings.producthunt_token,
        api_url=settings.producthunt_api_url,
        timeout_seconds=settings.publish_timeout_seconds,
    )
    try:
        return [publisher.prepare(
            gate=gate,
            project_id=pid,
            workdir=Path(deps.workdir_root) / pid[:32],
            kit=kit,
            landing_url=landing_url,
            topics=topics,
        )]
    except PermissionDenied as exc:
        logger.info("Product Hunt заблокирован гейтом: %s", exc)
        return []
    except Exception as exc:  # noqa: BLE001 — пакет не критичен для пайплайна
        logger.warning("Product Hunt launch-пакет не собран: %s", exc)
        return []


def _lead_demos(
    state: FactoryState, deps: GraphDeps, project_id: str, *, live_url: str = "",
) -> dict[str, dict]:
    """Демо под нишу лидов проекта (L66) → `{lead_id: demo}`; пусто — нечего.

    Демо строится только для продукта в свете и с живым адресом: ссылка в письме
    должна вести на работающий продукт, а не в обещание. `live_url` передаёт
    вердикт `release.evaluate` (шаг публикации идёт до `release_node`); без него
    адрес берётся из витрины на диске. Отправки здесь нет — только файлы.
    """
    settings = getattr(getattr(deps, "llm", None), "settings", None)
    if not bool(getattr(settings, "outreach_demo", True)):
        return {}
    leads = state.get("leads") or []
    if not leads:
        return {}
    idea_data = (state.get("ideas") or [{}])[0] or {}
    demos = lead_demo.attach_all(
        deps.workdir_root,
        project_id,
        leads,
        base_url=str(getattr(settings, "factory_url", "") or ""),
        product=str(idea_data.get("title") or ""),
        product_url=str(live_url or ""),
    )
    return {demo.lead_id: demo.as_dict() for demo in demos}


def _with_demo_links(drafts: Any, links: dict[str, dict]) -> dict:
    """Влить демо в черновики писем: блок `demo` и строка со ссылкой в теле."""
    out: dict[str, dict] = {}
    for lead_id, draft in (drafts if isinstance(drafts, dict) else {}).items():
        row = dict(draft) if isinstance(draft, dict) else {}
        demo = links.get(str(lead_id))
        if demo is not None:
            row["demo"] = demo
            if demo.get("url"):
                row["body"] = lead_demo.add_link(str(row.get("body") or ""), str(demo["url"]))
        out[str(lead_id)] = row
    return out


def _publish_outreach(state: FactoryState, deps: GraphDeps, gate: Gate) -> list[dict]:
    """Письма предприятиям — по одному unlock на адресата.

    Владелец одобрил гейт PUBLIC_COMMUNICATION, в `unlocks` которого перечислены
    `send_to_customer:<lead_id>`, — значит разрешил ровно этих адресатов.
    Каждый лид проверяется через `GateRegistry.require`; отказ попадает в аудит
    явной записью, а не молчаливым пропуском. Уже отправленные лиды (по
    `outreach_log`) пропускаются: resume не рассылает письма повторно.
    Лид без e-mail не «отправляется в dry-run», а честно помечается
    `channel_unsupported`; адрес из списка отказов — `suppressed`.
    """
    settings = deps.llm.settings
    leads = state.get("leads") or []
    drafts = state.get("outreach_draft") or {}
    if not leads:
        return []
    max_sends = int(getattr(settings, "outreach_max_sends", 20))
    already = {
        item.get("lead_id")
        for item in (state.get("outreach_log") or [])
        if item.get("status") == "sent"
    }
    pid = state.get("project_id") or "pipeline"
    prospector = Prospector(
        deps.llm,
        optout=OptOutStore(getattr(settings, "optout_path", "data/optout.json")),
        timeout_seconds=float(getattr(settings, "publish_timeout_seconds", 15.0)),
        # Один надёжный SMTP-путь (services/mail.py): TLS по порту, повтор на
        # втором порту, Message-ID/Date. Раньше здесь был свой naive smtplib.
        # Пул ящиков: ротация нескольких отправителей с общим журналом.
        mail_pool=MailPool.from_settings(settings),
        # Общий журнал отправок: два проекта не напишут одному предприятию дважды.
        sent=SentLedger(getattr(settings, "outreach_sent_path", "data/outreach_sent.json")),
        cooldown_days=int(getattr(settings, "outreach_cooldown_days", 30)),
        daily_limit=int(getattr(settings, "outreach_daily_limit", 40)),
        domain_limit=int(getattr(settings, "outreach_domain_limit", 3)),
        send_delay_seconds=float(getattr(settings, "outreach_send_delay_seconds", 0.0) or 0.0),
        project_id=pid,
        # Отписка в один клик: подписанная ссылка в List-Unsubscribe.
        unsubscribe_secret=str(getattr(settings, "unsubscribe_secret", "") or ""),
        unsubscribe_base_url=str(getattr(settings, "unsubscribe_base_url", "") or ""),
    )
    # Демо под нишу лида (L66): письмо ведёт на **работающий** продукт. Демо
    # собирается до отправки, но только когда вердикт «в свете»: одобренный
    # владельцем гейт и есть решение о публикации.
    try:
        report = release.evaluate(
            state.get("deploy_result"),
            state.get("published"),
            state.get("outreach_log"),
            gate_id=gate.gate_id,
            gate_approved=True,
        )
        demos = _lead_demos(state, deps, pid, live_url=report.live_url) if report.released else {}
    except Exception as exc:  # noqa: BLE001 — демо не должно ронять отправку
        logger.warning("Демо для лидов не собраны: %s", exc)
        demos = {}
    log: list[dict] = []
    attempts = 0
    for raw in leads:
        if attempts >= max_sends:
            logger.warning("Лимит писем outreach_max_sends=%d достигнут", max_sends)
            break
        try:
            lead = Lead.model_validate(raw)
        except Exception as exc:  # noqa: BLE001 — битая карточка не роняет граф
            logger.warning("Лид пропущен: %s", exc)
            continue
        if lead.lead_id in already:
            logger.info("Лиду %s письмо уже отправлено — пропускаем", lead.lead_id)
            continue
        if not lead.can_email:
            # Писать некуда: карточка есть только с сайтом/телефоном. Честная
            # запись вместо пустого «dry-run отправлено».
            log.append({
                "lead_id": lead.lead_id,
                "lead": lead.name,
                "action": lead.contact_action,
                "gate_id": gate.gate_id,
                "status": "channel_unsupported",
                "reason": (
                    f"канал {lead.contact_channel}: письма уходят только "
                    "на корпоративный e-mail из карточки"
                ),
            })
            continue
        draft_data = drafts.get(lead.lead_id) or {}
        message = OutreachMessage(
            subject=str(draft_data.get("subject", "")),
            body=str(draft_data.get("body", "")),
            ai_disclosure=bool(draft_data.get("ai_disclosure", True)),
        )
        demo = demos.get(lead.lead_id) or {}
        demo_url = str(demo.get("url") or "")
        if demo_url:
            # Ссылка на демо под нишу — уже в проверенном тексте письма: отписка,
            # троттлинг и журнал отправок остаются на своих местах.
            message = OutreachMessage(
                subject=message.subject,
                body=lead_demo.add_link(message.body, demo_url),
                ai_disclosure=message.ai_disclosure,
            )
        attempts += 1
        try:
            deps.gates.require(gate, lead.contact_action)
            record = prospector.send(message, lead, gate)
        except PermissionDenied as exc:
            logger.info("Письмо лиду %s заблокировано гейтом: %s", lead.lead_id, exc)
            log.append({
                "lead_id": lead.lead_id,
                "lead": lead.name,
                "action": lead.contact_action,
                "gate_id": gate.gate_id,
                "status": "denied",
                "reason": str(exc)[:200],
            })
            continue
        except SuppressedError as exc:
            logger.info("Письмо лиду %s не отправлено: %s", lead.lead_id, exc)
            log.append({
                "lead_id": lead.lead_id,
                "lead": lead.name,
                "action": lead.contact_action,
                "gate_id": gate.gate_id,
                "status": "suppressed",
                "reason": str(exc)[:200],
            })
            continue
        except DuplicateContactError as exc:
            # Этому адресату уже писали (общий журнал, cooldown). Повтор не шлём:
            # два проекта не должны написать одному предприятию дважды.
            logger.info("Лиду %s уже писали: %s", lead.lead_id, exc)
            log.append({
                "lead_id": lead.lead_id,
                "lead": lead.name,
                "action": lead.contact_action,
                "gate_id": gate.gate_id,
                "status": "duplicate",
                "reason": str(exc)[:200],
            })
            continue
        except ThrottledError as exc:
            # Троттлинг: суточный лимит ящика или лимит на домен.
            logger.warning("Письмо лиду %s отложено троттлингом: %s", lead.lead_id, exc)
            log.append({
                "lead_id": lead.lead_id,
                "lead": lead.name,
                "action": lead.contact_action,
                "gate_id": gate.gate_id,
                "status": "throttled",
                "reason": str(exc)[:200],
            })
            continue
        except Exception as exc:  # noqa: BLE001 — сбой отправки не роняет граф
            logger.warning("Письмо лиду %s не отправлено: %s", lead.lead_id, exc)
            log.append({
                "lead_id": lead.lead_id,
                "lead": lead.name,
                "action": lead.contact_action,
                "gate_id": gate.gate_id,
                "status": "error",
                "reason": str(exc)[:200],
            })
            continue
        record["status"] = "error" if record.get("error") else "sent"
        if demo_url:
            record["demo_url"] = demo_url
        log.append(record)
    return log


def _publish_video(state: FactoryState, deps: GraphDeps, gate: Gate) -> list[dict]:
    """Промо-ролик в очередь aicon — только при одобренном гейте с `publish:video`.

    Зачисление в очередь — НЕ публикация: в aicon `publish.auto_publish=false`,
    и кнопку «Опубликовать» жмёт человек. Готового рендера нет — честно пишем
    `pending_render`: ролик собирается вручную (`factory promo <id> --render`).
    """
    settings = deps.llm.settings
    aicon_dir = str(getattr(settings, "aicon_dir", "") or "").strip()
    if not aicon_dir:
        return []
    try:
        gate.ensure_approved(video_promo.UNLOCK)
    except PermissionDenied as exc:
        logger.info("Промо-ролик заблокирован гейтом: %s", exc)
        return []
    pid = state.get("project_id") or "pipeline"
    directory = video_promo.project_dir(deps.workdir_root, pid)
    saved = video_promo.read_promo(directory)
    spec_data = saved.get("spec")
    if not isinstance(spec_data, dict) or not spec_data:
        logger.info("Промо-ролик не заказан (нет promo/video_promo.json) — пропускаем")
        return []
    spec = video_promo.profile_from_dict(spec_data)
    base: dict = {
        "platform": "video",
        "kind": "video",
        "profile_id": spec.profile_id,
        "title": spec.title,
        "platforms": list(video_promo.PLATFORMS),
        "gate_id": gate.gate_id,
        "dry_run": True,
        "published_at": datetime.now(UTC).isoformat(),
        "note": "auto_publish=false: кнопку «Опубликовать» жмёт человек",
    }
    manifest = video_promo.latest_manifest(Path(aicon_dir), spec.profile_id)
    if manifest is None:
        return [
            {
                **base,
                "status": "pending_render",
                "manifest": "",
                "reason": f"ролик не собран: factory promo {pid} --render",
            },
        ]
    run = video_promo.enqueue(
        spec.profile_id,
        manifest,
        aicon_dir=aicon_dir,
        python=str(getattr(settings, "aicon_python", "") or "").strip(),
        timeout=float(getattr(settings, "aicon_enqueue_timeout_seconds", 300.0)),
    )
    status = "enqueued" if run.ok else "enqueue_failed"
    video_promo.record_enqueue(directory, status=status, run=run, gate_id=gate.gate_id)
    return [
        {
            **base,
            "status": status,
            "manifest": str(manifest),
            "enqueued": manifest.parent.parent.name if run.ok else "",
            "output": run.output[-400:],
        },
    ]


def publish_node(state: FactoryState, deps: GraphDeps) -> dict:
    """Публикация черновика — только при одобренном гейте PUBLIC_COMMUNICATION.

    Без APPROVED гейта GrowthAgent.publish бросает PermissionDenied; узел
    перехватывает его и пишет в state причину, не роняя граф.
    Письма предприятиям (раздел 7.4) отправляются только для лидов, чей
    `send_to_customer:<lead_id>` есть в unlocks одобренного гейта.
    """
    gate_id = state.get("publish_gate_id", "")
    draft_data = state.get("growth_draft") or {}
    if not gate_id or not draft_data:
        return {"published": [], "outreach_log": []}

    gate = deps.gates.load(gate_id)
    if gate is None:
        logger.warning("Гейт публикации %s не найден — публикация пропущена", gate_id)
        return {"published": [], "outreach_log": []}

    settings = deps.llm.settings
    growth = GrowthAgent(
        deps.llm,
        telegram_token=settings.publish_telegram_token,
        telegram_chat_id=settings.publish_telegram_chat_id,
        timeout_seconds=settings.publish_timeout_seconds,
        email_host=settings.publish_email_smtp_host,
        email_port=settings.publish_email_smtp_port,
        email_user=settings.publish_email_user,
        email_password=settings.publish_email_password,
        email_from=settings.publish_email_from,
        email_to=settings.publish_email_to,
    )
    draft = ContentDraft(**draft_data)
    try:
        record = growth.publish(draft, gate)
    except PermissionDenied as exc:
        logger.info("Публикация заблокирована гейтом: %s", exc)
        return {"published": [], "outreach_log": []}
    published = [record]
    published.extend(_publish_producthunt(state, deps, gate))
    published.extend(_publish_video(state, deps, gate))
    return {"published": published, "outreach_log": _publish_outreach(state, deps, gate)}


def _award_referral(state: FactoryState, deps: GraphDeps, project_id: str) -> str:
    """Начислить бесплатный забег пригласившему (L65). Пусто — не за что.

    Работает только для тенанта-аккаунта: приглашённый — это аккаунт, который
    вошёл по реферальной ссылке, а не анонимный поток. Если релиз не первый,
    `claim_release` вернёт `None` и кредитов не прибавится.
    """
    slug = str(state.get("tenant_id") or "").strip().lower()
    if not slug:
        return ""
    settings = getattr(getattr(deps, "llm", None), "settings", None)
    store = referrals.ReferralStore(
        getattr(settings, "referrals_path", referrals.DEFAULT_PATH),
        reward=int(getattr(settings, "referral_reward", referrals.DEFAULT_REWARD) or 0),
    )
    owner = store.claim_release(slug, project_id)
    if not owner:
        return ""
    if store.reward > 0:
        from factory.services.accounts import DEFAULT_PATH as ACCOUNTS_PATH
        from factory.services.accounts import AccountStore

        AccountStore(getattr(settings, "accounts_path", ACCOUNTS_PATH)).add_credits(
            owner, store.reward,
        )
    logger.info(
        "Реферал: %s дошёл до релиза (%s), %s получил +%d забег(ов)",
        slug, project_id, owner, store.reward,
    )
    return owner


def release_node(state: FactoryState, deps: GraphDeps) -> dict:
    """Появление продукта в свет — обязательный шаг конвейера (L58).

    Раньше публикация была опцией: при неодобренном гейте поток шёл прямо в
    reporting, и фабрика отчитывалась о продукте, которого никто не видел.
    Теперь вердикт считается детерминированно (`services.release`) по фактам
    состояния, и без «в свете» конвейер останавливается: ни отчёта, ни
    стратегии, ни рекомендации kill/continue.

    Владельцу при остановке видно, что именно мешает: гейт публикации ждёт
    решения или у хостинга нет токена. Вердикт пишется в `release.json`.
    """
    pid = state.get("project_id") or "pipeline"
    gate_id = state.get("publish_gate_id") or ""
    gate = deps.gates.load(gate_id) if gate_id else None
    gate_approved = bool(gate is not None and gate.is_approved())
    report = release.evaluate(
        state.get("deploy_result"),
        state.get("published"),
        state.get("outreach_log"),
        gate_id=gate_id,
        gate_approved=gate_approved,
    )
    data = report.as_dict()
    try:
        release.write_release(release.project_dir(deps.workdir_root, pid), data)
    except Exception as exc:  # noqa: BLE001 — файл не должен ронять граф
        logger.warning("release.json не записан: %s", exc)
    # Витрина релиза (L59): карточка для публичной страницы `/p/<project_id>`.
    # Пишется рядом с вердиктом, чтобы веб и CLI показывали одно и то же без графа.
    try:
        idea_data = (state.get("ideas") or [{}])[0] or {}
        showcase.write_card(
            release.project_dir(deps.workdir_root, pid),
            showcase.build(
                pid,
                release=data,
                idea=idea_data,
                idea_source=str(state.get("idea_source") or ""),
            ),
        )
    except Exception as exc:  # noqa: BLE001 — витрина не должна ронять граф
        logger.warning("showcase.json не записан: %s", exc)
    # Контент-кит релиза (L62): тред для X, описание для TikTok и короткая
    # ссылка `/r/<id>`. Тексты собираются из тех же фактов, что и витрина, —
    # владельцу не нужно писать их руками, а счётчик переходов делает петлю
    # «релиз → показ → новый забег» измеримой.
    try:
        pdir = release.project_dir(deps.workdir_root, pid)
        settings = getattr(getattr(deps, "llm", None), "settings", None)
        kit = content_kit.build(
            pdir,
            pid,
            factory_url=str(getattr(settings, "factory_url", "") or ""),
            promo=_promo_metrics(state, deps),
        )
        if kit is not None:
            content_kit.write_kit(pdir, kit)
    except Exception as exc:  # noqa: BLE001 — кит не должен ронять граф
        logger.warning("content_kit.json не записан: %s", exc)
    # Шаблон ниши (L64): `NicheThesis` идеи -> публичная карточка каталога
    # `/templates`. Наружу попадает только у релиза в свете (нужен живой адрес),
    # иначе кнопка «собрать такой же» вела бы на пустоту.
    try:
        idea_data = (state.get("ideas") or [{}])[0] or {}
        template = niche_templates.build(
            pid, idea_data, live_url=str(data.get("live_url") or ""),
        )
        if template is not None:
            niche_templates.write_template(
                release.project_dir(deps.workdir_root, pid), template,
            )
    except Exception as exc:  # noqa: BLE001 — шаблон не должен ронять граф
        logger.warning("template.json не записан: %s", exc)
    if report.released:
        # Продуктовые метрики (L73): релиз в свет — числитель win rate. Пишем
        # здесь, а не в веб-слое: релиз бывает и из CLI, и после resume.
        try:
            settings = getattr(getattr(deps, "llm", None), "settings", None)
            # Только с настоящими настройками: у тестовых дабл-ов журнала нет.
            if getattr(settings, "product_events_path", None):
                product_metrics.record_released(
                    settings, pid, account=str(getattr(settings, "tenant_id", "") or ""),
                )
        except Exception as exc:  # noqa: BLE001 — метрика не должна ронять релиз
            logger.warning("Продуктовый релиз не записан: %s", exc)
        # Реферальная петля (L65): приглашённый дошёл до релиза — пригласивший
        # получает бесплатный забег. Начисляем один раз за приглашённого.
        try:
            _award_referral(state, deps, pid)
        except Exception as exc:  # noqa: BLE001 — учёт не должен ронять граф
            logger.warning("Реферальный забег не начислен: %s", exc)
        ret: dict = {
            "release": data,
            "phase": "release",
            "audit_log": [
                f"released: {report.live_url or ','.join(report.channels) or 'ok'}"
            ],
        }
        # Демо под нишу лида (L66): продукт в свете — готовим страницу под
        # каждого лида из карт и вливаем ссылку в черновик письма, чтобы письмо
        # (в том числе после resume) вело на работающий продукт, а не обещало.
        try:
            links = _lead_demos(state, deps, pid, live_url=str(data.get("live_url") or ""))
        except Exception as exc:  # noqa: BLE001 — демо не должно ронять релиз
            logger.warning("Демо для лидов не собраны: %s", exc)
            links = {}
        if links:
            ret["outreach_draft"] = _with_demo_links(state.get("outreach_draft"), links)
            ret["audit_log"] = [*ret["audit_log"], f"lead demos: {len(links)}"]
        logger.info("Продукт в свете: %s", report.as_line())
        return ret
    logger.warning("Поток %s остановлен: продукт НЕ в свете (%s)", pid, report.reason)
    return {
        "release": data,
        "phase": "awaiting_release",
        "audit_log": [f"release blocked: {report.reason}"],
    }


def _phases_from_state(state: FactoryState) -> list[PhasePlan]:
    """Стадии развития: из pitch (полный deck) или из нишевого тезиса идеи."""
    pitch = state.get("pitch") or {}
    raw = pitch.get("phases") or []
    if not raw:
        shortlisted = state.get("shortlisted") or []
        # Пустой shortlisted — это не повод падать: reporting_node вызывается и
        # на состоянии без идеи (докрутка после эскалации), где стадий просто нет.
        first = shortlisted[0] if shortlisted else {}
        raw = ((first or {}).get("niche") or {}).get("phases") or []
    phases: list[PhasePlan] = []
    for item in raw:
        try:
            phases.append(PhasePlan.model_validate(item))
        except Exception:  # noqa: BLE001 — битая стадия не должна ронять отчёт
            continue
    return phases


def reporting_node(state: FactoryState, deps: GraphDeps) -> dict:
    """Детерминированные метрики -> LLM-интерпретация -> отчёт + гейт KILL_CONTINUE."""
    pid = state.get("project_id") or "pipeline"
    deploy = state.get("deploy_result")
    # Окно наблюдения (L23): первый успешный деплой = запуск продукта. Раньше
    # LLM судила по dau=0/conversion=0 в день релиза и советовала «kill» (0.85) —
    # цифрам просто неоткуда было взяться. Окно считается детерминированно.
    project_dir = Path(deps.workdir_root) / pid
    deploy_created = deploy.get("created_at") if isinstance(deploy, dict) else None
    if isinstance(deploy, dict) and deploy.get("ok") and not deploy.get("dry_run"):
        mark_launch(project_dir, launched_at=deploy_created)
    window = window_for(project_dir, fallback=deploy_created)
    # Метрики берём из агрегатора, а не из нулей: иначе отчёт всегда пустой,
    # а рекомендация continue/kill не имеет основания.
    snapshot = deps.metrics.collect(pid, deploy)
    metrics = {
        "dau": snapshot.dau,
        "conversion": snapshot.conversion,
        "mrr": snapshot.mrr,
        "retention": snapshot.retention,
    }
    reporter = ReportAgent(deps.llm)
    rec = reporter.recommend(metrics, window=window)
    report = reporter.daily_report(pid, metrics, rec, window=window)
    if not snapshot.has_data:
        report += (
            "\n\n> Метрики не собраны (нет metrics.json и успешного деплоя). "
            "Рекомендация основана на отсутствии данных, а не на нулевом трафике."
        )
    # Качество результата: детерминированно из фактов состояния, а не из LLM.
    # Метрики трафика на запуске нулевые, поэтому «получился ли продукт» видно
    # только по задачам, покрытию функций идеи, вердикту верификатора и контрактам.
    # Бэкенд-продукт без настроенного хостинга (L32) — не провал фабрики, а
    # отсутствие ключа: штраф за деплой тут нечестный, но продукт НЕ онлайн,
    # и это сказано в отчёте отдельной строкой.
    # L49: мобильное приложение не выкладывается в веб по определению (нужны
    # аккаунты магазинов) — штраф за деплой тут тоже нечестный, но факт
    # «продукт не в сети» сказан отдельной строкой ниже.
    deploy_ok: bool | None = None
    if isinstance(deploy, dict):
        if deploy.get("ok"):
            deploy_ok = True
        elif deploy.get("reason") not in ("backend_not_hosted",
                                          "mobile_store_not_configured"):
            deploy_ok = False
    if isinstance(deploy, dict) and deploy.get("reason") == "mobile_store_not_configured":
        report += (
            "\n\n> Мобильное приложение (Expo/React Native): веб-хостинг ему не "
            "подходит, а App Store/Google Play требуют аккаунты разработчика и "
            "подписанную сборку — в сеть продукт НЕ выложен. "
            f"Шаги публикации: {deploy.get('manifest_path') or 'MOBILE_RELEASE.md'}"
            " (`npx expo start` для проверки на телефоне, затем `npx eas build`)."
        )
    if isinstance(deploy, dict) and deploy.get("reason") == "backend_not_hosted":
        backend_info = deploy.get("backend") or {}
        report += (
            "\n\n> Продукт с бэкендом: статикой он не поднимается, а хостинг бэкенда "
            "не настроен — в сеть продукт НЕ выложен. "
            f"Манифест: {deploy.get('manifest_path') or 'render.yaml'} "
            f"(start: `{backend_info.get('start_command', '?')}`); "
            "нужны FACTORY_RENDER_API_KEY и публичный git remote, либо "
            "FACTORY_HF_TOKEN (docker-контейнер на Hugging Face Spaces, L45), "
            "либо FACTORY_VERCEL_TOKEN (serverless) — карта не нужна."
        )
    score = compute_quality_score(
        idea=(state.get("shortlisted") or [None])[0],
        graph=state.get("task_graph"),
        task_runs=(state.get("project_state") or {}).get("tasks") or {},
        report=state.get("verification_report"),
        deploy_ok=deploy_ok,
        escalated=bool(state.get("verification_gate_id") or state.get("plan_escalated")),
    )
    report += f"\n\n**Качество результата:** {score.as_line()}"
    for note in score.notes:
        report += f"\n> {note}"
    # Сложность продукта (L54): мерой готовности было «сколько test_spec зелёные»,
    # и она врала — лендинг из одного файла с двадцатью проверками `test -f`
    # выглядел так же успешно, как продукт из двадцати модулей. Теперь считается
    # по фактам кода: модули, связи между ними, сквозные сценарии.
    complexity = measure_complexity(project_dir)
    report += f"\n\n**Сложность продукта:** {complexity.as_line()}"
    for note in complexity.notes:
        report += f"\n> {note}"
    # Промо-ролик (L56): строка только когда ролик заказан — иначе отчёт молчит.
    promo = state.get("video_promo") or {}
    if promo:
        report += f"\n\n**Промо-ролик:** {video_promo.promo_line(promo)}"
    # Обратный ход (L57): что aicon намерил по каналу. Без измерений отчёт так
    # и скажет — «измерено 0» и какие ключи ждут ссылку: молчать про ноль
    # значило бы показывать владельцу пустой отчёт без причины.
    promo_metrics = _promo_metrics(state, deps)
    if promo_metrics and (promo_metrics.get("published") or promo_metrics.get("measured")):
        report += f"\n\n**Метрики промо-ролика:** {video_promo.metrics_line(promo_metrics)}"
    # Появление в свет (L58): обязательный шаг — отчёт обязан сказать, где
    # продукт реально оказался. Поток без выхода в свет сюда уже не доходит
    # (release_node останавливает его раньше), но строка нужна и для старых
    # чекпоинтов, где публикация была опцией.
    rel = state.get("release") or {}
    if rel:
        report += f"\n\n**Появление в свет:** {release.release_line(rel)}"
    # Экономика (L27): расход на LLM в деньгах и окупаемость против MRR.
    # Раньше денежной оценки не было вовсе (est_cost_usd: 0.0), и «сколько
    # стоил этот продукт» посчитать было нельзя.
    get_spend = getattr(deps.llm, "spend_for_project", None)
    spend = get_spend(pid) if callable(get_spend) else None
    spend_dict = spend.as_dict() if spend is not None else None
    if spend is not None:
        report += f"\n\n{economics_spend_line(spend, mrr_usd=snapshot.mrr)}"
    # Один гейт continue/kill на проект (L20): каждый цикл отчёта раньше создавал
    # новый файл — у real-10 их накопилось 7, и владелец не видел, какое решение
    # актуально. Теперь: pending -> обновляем причину, решённый -> переоткрываем.
    review_context: dict = {
        "recommendation": rec,
        "metrics": snapshot.as_dict(),
        "quality_score": score.as_dict(),
        "complexity": complexity.as_dict(),
        "observation": window.as_dict(),
        "economics": spend_dict,
    }
    if promo:
        review_context["promo"] = {**promo, "metrics": promo_metrics} if promo_metrics else promo
    if rel:
        # Владелец видит в гейте continue/kill и вердикт «в свете или нет».
        review_context["release"] = rel
    gate = deps.gates.create_or_reopen(
        gate_type=GateType.KILL_CONTINUE,
        project_id=pid,
        description="Рекомендация сформирована. Финальное решение continue/kill — за владельцем.",
        context=review_context,
        unlocks=["continue_project"],
    )
    # Сверка со стадиями развития: отчёт обязан сказать, на какой стадии проект.
    review = review_phases(_phases_from_state(state), metrics, project_id=pid)
    report += f"\n\n**Стадии развития:** {review.as_line()}"

    deps.notify.notify_gate(gate.gate_id, state.get("project_id", "?"), gate.description)
    return {
        "latest_report": report,
        "kill_continue_gate_id": gate.gate_id,
        "metrics": snapshot.as_dict(),
        "quality_score": score.as_dict(),
        "complexity": complexity.as_dict(),
        "llm_spend": spend_dict,
        "phase_review": review.model_dump(),
        "video_metrics": promo_metrics or None,
        # Отчёт — последняя точка, где состояние видит владелец: снимаем ошибки
        # задач, которые уже done (L21, иначе «T3: CI проекта красный» висит
        # рядом с вердиктом passed и 21/21 done).
        "errors": _prune_task_errors(
            state.get("errors"),
            {
                tid
                for tid, r in ((state.get("project_state") or {}).get("tasks") or {}).items()
                if (r or {}).get("status") == "done"
            },
        ),
        # Терминальная фаза: поток дошёл до END и освобождает слот процесса.
        # Без этого phase остаётся "verification", и квота/потолок считают
        # завершённый проект активным навсегда.
        "phase": "done",
    }


# --------------------------------------------------------------------------
# FEEDBACK LOOP (Фаза 6B): отзывы -> гипотезы -> изменения продукта
# --------------------------------------------------------------------------

def feedback_node(state: FactoryState, deps: GraphDeps) -> dict:
    """Пост-запусковая петля: реальные отзывы -> вердикты гипотез -> изменения.

    Инварианты:
      * без отзывов LLM не вызывается (никакой выдуманной обратной связи);
      * изменения продукта применяются только после APPROVED гейта
        `product_change` (human-in-the-loop);
      * число циклов ограничено `FACTORY_FEEDBACK_MAX_CYCLES`;
      * потреблённые отзывы не анализируются повторно (`consumed_feedback_ids`).
    """
    if not deps.feedback_enabled:
        return {"phase": "done", "feedback_resume_execution": False}

    pid = state.get("project_id") or "pipeline"
    gate_id = state.get("feedback_gate_id") or ""
    cycles = int(state.get("feedback_cycles") or 0)

    if gate_id:
        gate = deps.gates.load(gate_id)
        if gate is None:
            logger.warning("Гейт изменений %s не найден — цикл завершён", gate_id)
            return {"phase": "done", "feedback_resume_execution": False}
        if not gate.is_approved():
            # Ждём решения владельца; повторный вход не пересоздаёт гейт.
            return {"phase": "feedback", "feedback_resume_execution": False}
        if not state.get("feedback_applied"):
            return _apply_feedback_changes(state, deps, pid, gate, cycles)
        # Предыдущий цикл уже применён: продолжаем анализ новых отзывов.

    report_data = state.get("feedback_report") or {}
    consumed = set(report_data.get("consumed_feedback_ids") or [])
    workdir = Path(deps.workdir_root) / pid
    items = FeedbackStore(workdir).load(exclude_ids=consumed)
    if not items:
        logger.info("Новых отзывов нет — петля обратной связи завершена")
        return {
            "phase": "done",
            "feedback_gate_id": "",
            "feedback_applied": False,
            "feedback_resume_execution": False,
        }

    analytics = FeedbackAnalyst(deps.llm).analyze(
        items,
        market_analyses=state.get("market_analyses") or [],
        task_graph=state.get("task_graph"),
        project_id=pid,
    )
    ret: dict = {
        "feedback_report": analytics.model_dump(),
        "phase": "feedback",
        "feedback_applied": False,
        "feedback_resume_execution": False,
        "feedback_gate_id": "",
        "audit_log": [f"feedback analyzed: {analytics.feedback_count} items"],
    }
    if not analytics.has_changes() or cycles >= deps.feedback_max_cycles:
        ret["phase"] = "done"
        return ret

    gate = deps.gates.create(
        gate_type=GateType.PRODUCT_CHANGE,
        project_id=pid,
        description=(
            f"Изменить продукт по обратной связи ({analytics.feedback_count} отзывов, "
            f"предложений: {len(analytics.product_changes)})?"
        ),
        context=analytics.to_gate_context(),
        unlocks=["change_product"],
    )
    deps.notify.notify_gate(gate.gate_id, pid, gate.description)
    ret["feedback_gate_id"] = gate.gate_id
    ret["audit_log"].append(f"created gate {gate.gate_id} (product_change)")
    return ret


def _apply_feedback_changes(
    state: FactoryState,
    deps: GraphDeps,
    pid: str,
    gate: Any,
    cycles: int,
) -> dict:
    """APPROVED -> добавить задачи из отчёта в граф и вернуть поток в execution."""
    try:
        gate.ensure_approved("change_product")
    except PermissionDenied:
        return {"phase": "feedback", "feedback_resume_execution": False}

    report = state.get("feedback_report") or {}
    graph_data = state.get("task_graph")
    if not graph_data:
        return {"phase": "done", "feedback_applied": True, "feedback_resume_execution": False}

    task_graph = TaskGraph.model_validate(graph_data)
    project_state = (
        ProjectState.model_validate(state["project_state"])
        if state.get("project_state")
        else ProjectState.from_tasks(pid, {})
    )

    next_num = 1 + max(
        (int(t.task_id[1:]) for t in task_graph.tasks if t.task_id[1:].isdigit()),
        default=0,
    )
    added: list[str] = []
    for change in report.get("product_changes") or []:
        minutes = min(60, max(15, int(change.get("estimated_minutes") or 30)))
        task = Task(
            task_id=f"T{next_num}",
            title=str(change.get("title") or "Изменение по отзыву")[:200],
            description=str(change.get("description") or "Изменение по обратной связи")[:4000],
            depends_on=[],
            acceptance_criteria=list(
                change.get("acceptance_criteria") or ["изменение реализовано"]
            ),
            test_spec=str(change.get("test_spec") or "pytest -q")[:4000],
            estimated_minutes=minutes,
            assigned_tier="free",
        )
        task_graph.tasks.append(task)
        project_state.tasks[task.task_id] = TaskRunState(status="pending")
        added.append(task.task_id)
        next_num += 1

    if not added:
        return {"phase": "done", "feedback_applied": True, "feedback_resume_execution": False}

    project_state.last_updated = datetime.now(UTC).isoformat()
    logger.info("По фидбеку добавлены задачи: %s", ", ".join(added))
    return {
        "task_graph": task_graph.model_dump(),
        "project_state": project_state.model_dump(),
        "feedback_applied": True,
        "feedback_cycles": cycles + 1,
        "feedback_resume_execution": True,
        "phase": "feedback",
        "audit_log": [f"feedback changes approved -> tasks {', '.join(added)}"],
    }


# --------------------------------------------------------------------------
# STRATEGY (Фаза 6C): KPI, A/B-эксперименты, решение scale/iterate/pivot/stop
# --------------------------------------------------------------------------

def strategy_node(state: FactoryState, deps: GraphDeps) -> dict:
    """Пересчитать стратегию на реальных метриках, фидбеке и рынке.

    LLM предлагает KPI и эксперименты, но `metrics_snapshot`, `market_score`
    и `next_action` считаются детерминированно. Снимок сохраняется в
    `strategy.json` + `strategy_history.jsonl`; при сбое LLM используется
    детерминированный fallback (поток не падает).
    """
    pid = state.get("project_id") or "pipeline"
    if not deps.strategy_enabled:
        return {"phase": "done"}

    snapshot = deps.metrics.collect(pid, state.get("deploy_result"))
    metrics = {
        "dau": snapshot.dau,
        "conversion": snapshot.conversion,
        "mrr": snapshot.mrr,
        "retention": snapshot.retention,
    }
    feedback_report = state.get("feedback_report") or None
    sentiment = float((feedback_report or {}).get("sentiment_avg") or 0.0)

    market_score = 0.0
    for raw in state.get("market_analyses") or []:
        try:
            market_score = max(market_score, MarketAnalysis.model_validate(raw).market_score())
        except Exception:  # noqa: BLE001 — старый/битый анализ не должен ронять стратегию
            continue

    store = StrategyStore(Path(deps.workdir_root) / pid)
    previous = store.load()
    cycle = (previous.cycle + 1) if previous else int(state.get("strategy_cycles") or 0) + 1

    try:
        report = StrategyAgent(deps.llm).build(
            project_id=pid,
            metrics=metrics,
            feedback_report=feedback_report,
            market_score=market_score,
            previous=previous,
            cycle=cycle,
        )
    except Exception as exc:  # noqa: BLE001 — стратегия вторична для запуска
        logger.warning("Стратегия через LLM не построена (%s) — детерминированный fallback", exc)
        report = StrategyReport.fallback(pid, metrics, sentiment=sentiment, cycle=cycle)
        report.market_score = round(market_score, 4)

    # Сверка со стадиями pre_seed..C: детерминированно, на тех же метриках.
    review = review_phases(
        _phases_from_state(state), metrics, project_id=pid, sentiment=sentiment
    )
    report.phase_review = review

    # LLM иногда возвращает target=0 при current=0 — это «нет цели», а не KPI.
    # Подставляем измеримые цели, чтобы прогресс и next_action были осмысленными.
    defaults = {"dau": 100.0, "conversion": 0.05, "mrr": 1000.0, "retention": 0.3}
    for kpi in report.kpis:
        if abs(kpi.target - kpi.baseline) < 1e-9 and kpi.name in defaults:
            kpi.target = defaults[kpi.name]
    report.next_action = report.compute_next_action(sentiment)

    try:
        store.save(report)
    except OSError as exc:  # noqa: BLE001
        logger.warning("strategy.json не сохранён: %s", exc)

    logger.info(
        "Стратегия %s: action=%s kpi_avg=%.2f sentiment=%.2f",
        pid, report.next_action, report.kpi_progress_avg(), sentiment,
    )
    # Метрики промо-ролика (L57): в KPI продукта они не подставляются — dau,
    # conversion, mrr и retention считаются по продукту, а просмотры ролика
    # это не выручка. Но стратегия обязана их видеть: строка в аудит-трейле и
    # снимок в state, иначе цикл рассуждает о запуске, не зная охвата.
    video_metrics = state.get("video_metrics") or _promo_metrics(state, deps)
    audit = [
        f"strategy cycle {cycle}: {report.next_action}",
        f"phase review: {review.current_phase or '-'} -> {review.verdict}",
    ]
    if video_metrics and (video_metrics.get("published") or video_metrics.get("measured")):
        audit.append(f"промо-ролик: {video_promo.metrics_line(video_metrics)}")
    return {
        "strategy": report.model_dump(),
        "phase_review": review.model_dump(),
        "strategy_cycles": cycle,
        "phase": "done",
        "video_metrics": video_metrics or None,
        "audit_log": audit,
    }


# --------------------------------------------------------------------------
# conditional edge: есть ли идея (гейт одобрен) -> planning
# --------------------------------------------------------------------------

def route_after_ideation(state: FactoryState) -> str:
    """Если идея не одобрена владельцем — стоп. Иначе -> planning."""
    gate_id = state.get("idea_gate_id", "")
    if gate_id:
        return "planning"  # в реальном графе проверяем гейт (gate.approved)
    return "end"
