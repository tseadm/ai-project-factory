"""Сборка LangGraph-графа с checkpointing (раздел 1).

Каждый узел атомарен; состояние сохраняется в SQLite-чекпоинт. Если процесс
упал на слое EXECUTION — перезапуск начинается с последнего успешного
чекпоинта, а не с нуля. Human-in-the-loop гейты останавливают граф до
решения владельца.
"""

from __future__ import annotations

import logging
import sqlite3
from typing import Any

from langgraph.checkpoint.sqlite import SqliteSaver
from langgraph.graph import END, StateGraph

from factory.config import Settings, get_settings, get_tenant_settings
from factory.domain.gate import GateStatus, GateType, PermissionDenied
from factory.domain.task import TaskGraph
from factory.graph.nodes import (
    design_node,
    execution_node,
    feedback_node,
    growth_node,
    ideation_node,
    ops_node,
    pitch_node,
    planning_node,
    publish_node,
    qa_node,
    release_node,
    reporting_node,
    strategy_node,
    verification_node,
)
from factory.graph.state import FactoryState
from factory.llm import LLMClient, bind_project
from factory.logging_setup import audit_json
from factory.services.budget_router import BudgetRouter
from factory.services.deployer import Deployer
from factory.services.metrics import MetricsAggregator
from factory.services.notifier import Notifier
from factory.services.notion import NotionClient
from factory.services.permissions import GateRegistry
from factory.services.reality_filter import RealityFilter
from factory.services.signal_sources import build_signal_sources

logger = logging.getLogger("factory.graph")


class FactoryGraph:
    """Оркестратор: граф + checkpointing + зависимости."""

    def __init__(self, settings: Settings | None = None):
        self.settings = settings or get_settings()
        self.settings.ensure_dirs()
        # Владелец потока (L29). Раньше арендатор определялся только путями:
        # чекпоинт-БД одна на тенанта, но сама запись не знала, чья она.
        self.tenant_id = (self.settings.tenant_id or "").strip().lower()

        # --- инфраструктура ---
        self.llm = LLMClient(self.settings)
        self.gates = GateRegistry(self.settings)
        self.router = BudgetRouter(
            self.llm,
            daily_spend_limit_usd=self.settings.daily_llm_spend_limit_usd,
            mock_fallback=(self.settings.llm_backend == "mock"),
        )
        self.reality = RealityFilter(
            dup_threshold=self.settings.dup_threshold,
            # В mock-режиме сеть не нужна: фильтр работает на эвристиках.
            live_search=(
                self.settings.reality_live_search
                and self.settings.llm_backend != "mock"
            ),
            timeout_seconds=self.settings.reality_search_timeout_seconds,
            cache_ttl_seconds=self.settings.reality_cache_ttl_seconds,
            github_token=self.settings.github_token,
            producthunt_token=self.settings.producthunt_token,
        )
        self.notifier = Notifier(
            bot_token=self.settings.telegram.get("bot_token", ""),
            chat_id=self.settings.telegram.get("chat_id", ""),
        )
        self.notion = NotionClient(
            api_key=self.settings.notion.get("api_key", ""),
            ideas_db=self.settings.notion.get("ideas_db_id", ""),
            projects_db=self.settings.notion.get("projects_db_id", ""),
            tasks_db=self.settings.notion.get("tasks_db_id", ""),
            snapshot_dir=self.settings.notion_snapshot_dir,
        )

        # --- реальные источники сигналов (HackerNews/GitHub; PH при токене) ---
        self.signal_sources = build_signal_sources(
            mock=(self.settings.llm_backend == "mock"),
            producthunt_token=self.settings.producthunt_token,
        )
        # --- деплой на free-tier хостинг (Netlify/Vercel) ---
        # L72: один конструктор `from_settings` — иначе новые поля (инфраструктура
        # продукта, `FACTORY_SUPABASE_*`) снова не доедут до одного из входов.
        self.deployer = Deployer.from_settings(self.settings)
        # --- метрики: Plausible (трафик) + Stripe (MRR/retention) при токенах ---
        self.metrics = MetricsAggregator(
            workdir_root=str(self.settings.workdir_root),
            plausible_api_key=self.settings.plausible_api_key,
            plausible_site_id=self.settings.plausible_site_id,
            timeout_seconds=self.settings.metrics_timeout_seconds,
            stripe_api_key=self.settings.stripe_api_key,
            cache_ttl_seconds=self.settings.metrics_cache_ttl_seconds,
            umami_api_key=getattr(self.settings, "umami_api_key", ""),
            umami_website_id=getattr(self.settings, "umami_website_id", ""),
            umami_base_url=getattr(self.settings, "umami_base_url", "https://api.umami.is/v1"),
            goatcounter_site=getattr(self.settings, "goatcounter_site", ""),
            goatcounter_token=getattr(self.settings, "goatcounter_token", ""),
            goatcounter_base_url=getattr(self.settings, "goatcounter_base_url", ""),
        )

        # --- зависимости узлов ---
        from factory.graph.nodes import GraphDeps

        self.deps = GraphDeps(
            gates=self.gates,
            llm=self.llm,
            router=self.router,
            reality=self.reality,
            notion=self.notion,
            notify=self.notifier,
            workdir_root=str(self.settings.workdir_root),
            max_retries=self.settings.max_task_retries,
            infra_task_attempts=self.settings.infra_task_attempts,
            hosting_threshold=self.settings.traffic_upgrade_threshold_daily_users,
            signal_sources=self.signal_sources,
            deployer=self.deployer,
            design_enabled=self.settings.design_enabled,
            design_gate_required=self.settings.design_gate_required,
            figma_token=self.settings.figma_token,
            design_contract_enabled=self.settings.design_contract_enabled,
            dce_bin=self.settings.dce_bin,
            dce_widths=self.settings.dce_widths,
            dce_timeout_seconds=self.settings.dce_timeout_seconds,
            dce_rebaseline=self.settings.dce_rebaseline,
            verification_enabled=self.settings.verification_enabled,
            verifier_provider=self.settings.verifier_provider,
            metrics=self.metrics,
            verifier_max_attempts=self.settings.verifier_max_attempts,
            autofix_max_rounds=self.settings.autofix_max_rounds,
            escalation_auto_rounds=self.settings.escalation_auto_rounds,
            external_checks=self.settings.external_checks,
            browser_verify_enabled=self.settings.browser_verify_enabled,
            browser_diff_threshold_pct=self.settings.browser_diff_threshold_pct,
            browser_timeout_seconds=self.settings.browser_timeout_seconds,
            browser_rebaseline=self.settings.browser_rebaseline,
            market_analysis_enabled=self.settings.market_analysis_enabled,
            market_analysis_top_n=self.settings.market_analysis_top_n,
            feedback_enabled=self.settings.feedback_enabled,
            feedback_max_cycles=self.settings.feedback_max_cycles,
            strategy_enabled=self.settings.strategy_enabled,
            pitch_enabled=self.settings.pitch_enabled,
            swarm_enabled=self.settings.swarm_enabled,
            swarm_max_agents=self.settings.swarm_max_agents,
            qa_candidates=self.settings.swarm_qa_candidates,
            verifier_agents=self.settings.swarm_verifier_agents,
            swarm_budget_calls=self.settings.swarm_budget_calls,
        )

        # --- checkpointing (SQLite) ---
        # from_conn_string — это @contextmanager (закрывает соединение при выходе из with),
        # поэтому для долгоживущего графа открываем соединение сами и держим открытым
        # на время жизни FactoryGraph (resume с того же чекпоинта).
        self.settings.checkpoint_db_path.parent.mkdir(parents=True, exist_ok=True)
        self._ckpt_conn = sqlite3.connect(
            str(self.settings.checkpoint_db_path),
            check_same_thread=False,
        )
        self.checkpointer = SqliteSaver(self._ckpt_conn)

        self.graph = self._build()

    # ------------------------------------------------------------------

    def _build(self):
        g = StateGraph(FactoryState)

        # узлы слоёв
        g.add_node("ideation", lambda s: ideation_node(s, self.deps))
        g.add_node("pitch", lambda s: pitch_node(s, self.deps))
        g.add_node("design", lambda s: design_node(s, self.deps))
        g.add_node("planning", lambda s: planning_node(s, self.deps))
        g.add_node("execution", lambda s: execution_node(s, self.deps))
        g.add_node("qa", lambda s: qa_node(s, self.deps))
        g.add_node("verification", lambda s: verification_node(s, self.deps))
        g.add_node("ops", lambda s: ops_node(s, self.deps))
        g.add_node("growth", lambda s: growth_node(s, self.deps))
        g.add_node("publish", lambda s: publish_node(s, self.deps))
        # Появление в свет (L58) — обязательный шаг, а не опция.
        g.add_node("release", lambda s: release_node(s, self.deps))
        g.add_node("reporting", lambda s: reporting_node(s, self.deps))
        g.add_node("feedback", lambda s: feedback_node(s, self.deps))
        g.add_node("strategy", lambda s: strategy_node(s, self.deps))

        # потоки
        g.set_entry_point("ideation")
        # Гейт идеи -> PITCH (презентация) -> DESIGN (макет)
        g.add_conditional_edges(
            "ideation", self._route_after_ideation, {"design": "pitch", "end": END}
        )
        g.add_edge("pitch", "design")
        # DESIGN -> PLANNING (гейт макета, если включён)
        g.add_conditional_edges(
            "design",
            self._route_after_design,
            {"planning": "planning", "end": END},
        )
        # PLANNING -> EXECUTION: если совет не выдал план, покрывающий продукт
        # (plan_escalated), поток ОСТАНАВЛИВАЕТСЯ, а не идёт исполнять пустой граф.
        g.add_conditional_edges(
            "planning",
            self._route_after_planning,
            {"execution": "execution", "end": END},
        )
        # Цикл исполнения: пока есть готовые задачи -> снова execution; иначе -> QA
        g.add_conditional_edges(
            "execution",
            self._route_after_execution,
            {"execution": "execution", "qa": "qa", "end": END},
        )
        # QA -> исполнение (если после починки освободились задачи) -> верификация.
        # Жёсткое ребро qa -> verification оставляло такие задачи навсегда pending.
        g.add_conditional_edges(
            "qa",
            self._route_after_qa,
            {"execution": "execution", "verification": "verification"},
        )
        # Верификация: провал -> повторная разработка (execution), успех -> ops
        g.add_conditional_edges(
            "verification",
            self._route_after_verification,
            {"execution": "execution", "ops": "ops", "end": END},
        )
        g.add_edge("ops", "growth")
        # Публикация — только после одобрения гейта PUBLIC_COMMUNICATION.
        # Дальше ОБА пути ведут в release (L58): отчёт о продукте, которого
        # никто не видел, — самообман, поэтому без «в свете» конвейер стоит.
        g.add_conditional_edges(
            "growth",
            self._route_after_growth,
            {"publish": "publish", "release": "release"},
        )
        g.add_edge("publish", "release")
        g.add_conditional_edges(
            "release",
            self._route_after_release,
            {"reporting": "reporting", "end": END},
        )
        # Пост-запусковая петля: отзывы -> изменения продукта (при APPROVED)
        g.add_edge("reporting", "feedback")
        g.add_conditional_edges(
            "feedback",
            self._route_after_feedback,
            {"execution": "execution", "strategy": "strategy", "end": END},
        )
        # Стратегия пересчитывается в конце каждого цикла и завершает поток.
        g.add_edge("strategy", END)

        return g.compile(checkpointer=self.checkpointer)

    # ------------------------------------------------------------------

    def _route_after_ideation(self, state: FactoryState) -> str:
        """Гейт одобрения идеи (раздел 0): без APPROVED — стоп до решения владельца.

        Если гейт из state не найден (потерян файл, сменился каталог гейтов),
        ищем одобренный idea_approval того же проекта: иначе resume после
        пересоздания гейта навсегда упирался бы в end.
        """
        gate_id = state.get("idea_gate_id", "")
        if not gate_id:
            return "end"
        gate = self.gates.load(gate_id)
        if gate is None:
            project_id = state.get("project_id") or "pipeline"
            approved = [
                g for g in self.gates.list_gates(project_id=project_id)
                if g.gate_type == GateType.IDEA_APPROVAL and g.is_approved()
            ]
            if approved:
                logger.warning(
                    "Гейт %s не найден, но у проекта %s есть одобренный %s — продолжаем",
                    gate_id, project_id, approved[-1].gate_id,
                )
                return "design"
            logger.info("Гейт %s не найден и одобренных нет — граф остановлен", gate_id)
            return "end"
        if gate.is_approved():
            return "design"
        logger.info(
            "Гейт %s (idea_approval) не одобрен — граф остановлен до решения владельца", gate_id
        )
        return "end"

    # ------------------------------------------------------------------

    def _route_after_planning(self, state: FactoryState) -> str:
        """Эскалация планирования останавливает поток до решения владельца."""
        if state.get("plan_escalated"):
            logger.info("Планирование эскалировано — граф остановлен: %.200s",
                        state["plan_escalated"])
            return "end"
        return "execution"

    # ------------------------------------------------------------------

    def _route_after_design(self, state: FactoryState) -> str:
        """Гейт макета (раздел 3.2): при design_gate_required без APPROVED — стоп."""
        gate_id = state.get("design_gate_id", "")
        if not gate_id:
            return "planning"
        gate = self.gates.load(gate_id)
        if gate and gate.is_approved():
            return "planning"
        logger.info(
            "Гейт %s (design_approval) не одобрен — граф остановлен до решения владельца", gate_id
        )
        return "end"

    # ------------------------------------------------------------------

    def _route_after_growth(self, state: FactoryState) -> str:
        """Публикация только при одобренном гейте PUBLIC_COMMUNICATION.

        Гейт создаётся в growth_node (pending). Если владелец одобрил —
        идём в publish, иначе мимо публикации, но всё равно в release (L58):
        появление в свет обязательно, и без него поток останавливается.
        """
        gate_id = state.get("publish_gate_id", "")
        if not gate_id:
            return "release"
        gate = self.gates.load(gate_id)
        if gate and gate.is_approved():
            return "publish"
        logger.info(
            "Гейт %s (public_comm) не одобрен — публикация пропущена, идём в release",
            gate_id,
        )
        return "release"

    # ------------------------------------------------------------------

    def _route_after_release(self, state: FactoryState) -> str:
        """Отчёт только после того, как продукт реально появился в свете (L58).

        Released=True (есть живой URL деплоя или реальная публикация) —
        идём в reporting. Иначе поток останавливается на фазе awaiting_release,
        а продолжение выполняет `_resume_release` по решению владельца.
        """
        rel = state.get("release") or {}
        if rel.get("released"):
            return "reporting"
        logger.info(
            "Продукт НЕ в свете (%s) — поток остановлен до решения владельца",
            rel.get("reason") or "нет публичной точки входа",
        )
        return "end"

    # ------------------------------------------------------------------

    def _route_after_feedback(self, state: FactoryState) -> str:
        """Изменения по фидбеку вернулись в execution только после APPROVED гейта.

        `feedback_resume_execution` выставляется ровно в момент применения
        изменений, поэтому после нового круга reporting -> feedback поток
        не зацикливается: узел сбрасывает флаг и анализирует только новые отзывы.
        """
        gate_id = state.get("feedback_gate_id", "")
        gate = self.gates.load(gate_id) if gate_id else None
        if not state.get("feedback_resume_execution"):
            # Ожидание решения владельца: не уходим в стратегию, пока гейт pending.
            if gate is not None and not gate.is_approved():
                return "end"
            return "strategy"
        if gate is None or not gate.is_approved():
            return "strategy"
        cycles = int(state.get("feedback_cycles") or 0)
        if cycles > self.settings.feedback_max_cycles:
            logger.info("Лимит циклов фидбека исчерпан (%d) — завершаем", cycles)
            return "strategy"
        logger.info("Изменения продукта одобрены — возвращаемся в execution (цикл %d)", cycles)
        return "execution"

    # ------------------------------------------------------------------

    def _route_after_verification(self, state: FactoryState) -> str:
        """Независимая верификация: провал -> повторная разработка, успех -> ops.

        Предохранитель: если верификатор исчерпал попытки и создан гейт
        HUMAN_ESCALATION — поток ОСТАНАВЛИВАЕТСЯ (end). Раньше здесь был переход
        в ops: деплой пропускался, но growth/reporting всё равно выполнялись, и
        непрошедший верификацию проект получал маркетинговый комплект и отчёт.
        """
        if state.get("verification_passed"):
            return "ops"
        if state.get("verification_gate_id"):
            return "end"  # эскалация создана; человек решает судьбу проекта
        return "execution"

    # ------------------------------------------------------------------

    def _route_after_execution(self, state: FactoryState) -> str:
        """Цикл исполнения (execution -> execution) с предохранителями.

        Продолжаем исполнять, пока есть готовые НЕзапущенные задачи (pending).
        Уходим в QA если:
          - готовых pending-задач не осталось (все done) — валидация CI;
          - любая задача в статусе failed/blocked, а чинить больше нечего —
            QA-цикл вместо бесконечного повтора.

        Незапущенные задачи приоритетнее упавших: после провала верификации
        туда попадают задачи авто-фикса (lever 7), и уход в QA по старой
        упавшей задаче оставил бы фиксы невыполненными.

        Если задача заблокирована бюджетом (phase=spend_approval), граф
        останавливается до решения владельца по гейту SPEND_APPROVAL (раздел 0б).
        """
        if state.get("phase") == "spend_approval":
            return "end"
        if not state.get("task_graph"):
            return "qa"
        tasks = state.get("project_state", {}).get("tasks", {})
        graph = TaskGraph.model_validate(state["task_graph"])
        done_ids = {tid for tid, r in tasks.items() if r.get("status") == "done"}
        ready = graph.ready_tasks(done_ids)
        if any(
            tasks.get(t.task_id, {}).get("status", "pending") == "pending" for t in ready
        ):
            return "execution"
        if any(r.get("status") in ("failed", "blocked") for r in tasks.values()):
            return "qa"
        return "execution" if ready else "qa"

    # ------------------------------------------------------------------

    def _route_after_qa(self, state: FactoryState) -> str:
        """После QA: доделать освободившиеся задачи или идти на верификацию.

        Инцидент real-9: QA «починил» T3, из-за чего T9/T10 (`depends_on T3`)
        стали готовы — но жёсткое ребро `qa -> verification` уводило поток
        мимо исполнения. T9/T10 остались `pending` навсегда, и верификация
        выдала 6 блокирующих находок «Задача Tn не завершена».
        """
        if not state.get("task_graph"):
            return "verification"
        # Предохранитель от петли qa -> execution -> qa -> ...
        if len(state.get("qa_outcomes") or []) >= 8:
            return "verification"
        tasks = state.get("project_state", {}).get("tasks", {})
        graph = TaskGraph.model_validate(state["task_graph"])
        done_ids = {tid for tid, r in tasks.items() if r.get("status") == "done"}
        ready = graph.ready_tasks(done_ids)
        if any(
            tasks.get(t.task_id, {}).get("status", "pending") == "pending" for t in ready
        ):
            return "execution"
        return "verification"

    # ------------------------------------------------------------------

    def run(
        self,
        thread_id: str,
        initial: dict | None = None,
        on_step: Any = None,
    ) -> dict:
        """Запустить/продолжить поток. Возвращает итоговое состояние.

        `on_step` (L76) — зритель «театра шагов»: граф идёт потоком и после
        каждого узла отдаёт `(узел, что он вернул)` наружу. Без зрителя забег
        исполняется одним `invoke`, как раньше.

        Обработчик KILL_CONTINUE: решение владельца по гейту ежедневного отчёта
        не имеет собственного узла графа, поэтому применяется при resume:
        approve -> phase="monitoring" (проект продолжает жить), reject ->
        phase="killed" (поток закрыт, повторный запуск не выполняется).

        Отложенная публикация: если цикл уже завершился, а владелец одобрил
        гейт PUBLIC_COMMUNICATION позже, resume выполняет publish_node и
        записывает результат в state — иначе одобрение «повисало» без эффекта.

        Расход LLM за весь прогон засчитывается потоку (юнит-экономика L27):
        без привязки деньги растворялись в дневном счётчике провайдеров, и
        «сколько стоил этот продукт» посчитать было нельзя.
        """
        raw = self._raw_state(thread_id)
        if self._owner_mismatch(raw):
            self._audit_foreign_thread(thread_id, str(raw.get("tenant_id") or ""), "run")
            raise PermissionDenied(
                f"Поток {thread_id} принадлежит другому тенанту "
                f"({raw.get('tenant_id') or '<global>'}) — запуск запрещён"
            )
        project_id = (
            (initial or {}).get("project_id")
            or (raw.get("project_id") if raw else "")
            or thread_id
        )
        with bind_project(str(project_id)):
            if on_step is None:
                return self._run(thread_id, initial)
            return self._run(thread_id, initial, on_step)

    def publish_from_gate(self, gate_id: str, thread_id: str = "") -> dict:
        """Последняя миля публикации: одобренный гейт -> черновик уходит в свет (L28).

        Раньше одобрение `public_comm` было только половиной действия: чтобы
        черновик реально ушёл в Telegram/Product Hunt, владелец должен был
        помнить, какой поток продолжать, и вручную звать `factory resume`.
        `factory gate decide` печатал статус и на этом всё заканчивалось.

        Идемпотентно: по одному гейту публикация ровно одна (повторный вызов
        возвращает already=True и ничего не отправляет). Никогда не бросает —
        CLI и веб показывают причину отказа.
        """
        gate = self.gates.load(gate_id)
        if gate is None:
            return {"ok": False, "gate_id": gate_id, "error": f"Гейт {gate_id} не найден"}
        if not gate.is_approved():
            return {
                "ok": False,
                "gate_id": gate_id,
                "status": gate.status.value,
                "error": "гейт не одобрен — публикация запрещена (human-in-the-loop)",
            }
        tid = thread_id or gate.project_id or ""
        st = self.get_state(tid) if tid else {}
        if not st:
            return {
                "ok": False,
                "gate_id": gate_id,
                "thread_id": tid,
                "error": f"поток {tid or '?'} не найден (нет чекпоинтов)",
            }
        if not st.get("growth_draft"):
            return {
                "ok": False,
                "gate_id": gate_id,
                "thread_id": tid,
                "error": "в потоке нет черновика (growth_draft) — публиковать нечего",
            }
        published_before = [
            r
            for r in (st.get("published") or [])
            if isinstance(r, dict) and r.get("gate_id") == gate_id
        ]
        if published_before:
            return {
                "ok": True,
                "gate_id": gate_id,
                "thread_id": tid,
                "already": True,
                "published": published_before,
                "outreach_log": st.get("outreach_log") or [],
            }
        update = publish_node({**st, "publish_gate_id": gate_id}, self.deps)
        published = list(update.get("published") or [])
        if not published:
            return {
                "ok": False,
                "gate_id": gate_id,
                "thread_id": tid,
                "error": "публикация не выполнена (гейт не разблокирует publish:<platform>?)",
            }
        # История публикаций и журнал отправок не затираются: update_state
        # заменяет список целиком, поэтому склеиваем со старыми записями.
        merged = {
            "published": list(st.get("published") or []) + published,
            "outreach_log": list(st.get("outreach_log") or [])
            + list(update.get("outreach_log") or []),
        }
        self.graph.update_state({"configurable": {"thread_id": tid}}, merged)
        logger.info(
            "Публикация по гейту %s выполнена: %d записей (поток %s)",
            gate_id,
            len(published),
            tid,
        )
        return {
            "ok": True,
            "gate_id": gate_id,
            "thread_id": tid,
            "already": False,
            **merged,
        }

    def _resume_release(self, config: dict, st: dict) -> dict:
        """Продолжение остановленного релиза (L58): в свет -> отчёт -> фидбек.

        Поток на фазе `awaiting_release` уже прошёл growth (и, возможно, publish),
        но продукт никто не увидел: гейт публикации ждал решения или у хостинга
        не было токена. Повторный `invoke` перезапустил бы граф с идеации, поэтому
        шаги доделываются здесь — тем же порядком, что и в графе.

        Идемпотентно: публикация по гейту не дублируется, отчёт и фидбек
        выполняются только когда релиз состоялся.
        """
        thread_id = str((config.get("configurable") or {}).get("thread_id") or "")
        gate_id = st.get("publish_gate_id") or ""
        gate = self.gates.load(gate_id) if gate_id else None
        if gate is not None and gate.is_approved() and st.get("growth_draft"):
            already = [
                r
                for r in (st.get("published") or [])
                if isinstance(r, dict) and r.get("gate_id") == gate_id
            ]
            if not already:
                result = self.publish_from_gate(gate_id, thread_id)
                if not result.get("ok") and not result.get("already"):
                    logger.info(
                        "Продолжение релиза: публикация не выполнена — %s",
                        result.get("error") or "",
                    )
                st = self.get_state(thread_id)
        st = self._retry_deploy(config, st)
        update = release_node(st, self.deps)
        self.graph.update_state(config, self._apply_update(st, update))
        st = self.get_state(thread_id)
        rel = st.get("release") or {}
        if not rel.get("released"):
            logger.info("Релиз не состоялся: %s", rel.get("reason") or "причина неясна")
            return st
        for step in (reporting_node, feedback_node):
            update = step(st, self.deps)
            self.graph.update_state(config, self._apply_update(st, update))
            st = self.get_state(thread_id)
        if self._route_after_feedback(st) == "strategy":
            update = strategy_node(st, self.deps)
            self.graph.update_state(config, self._apply_update(st, update))
            st = self.get_state(thread_id)
        return st

    def _retry_deploy(self, config: dict, st: dict) -> dict:
        """Повторная попытка деплоя перед вердиктом о релизе (L58).

        Живой URL — самый честный признак «в свете». Если продукт прошёл
        верификацию, а деплой в прошлый раз не состоялся (не было токена),
        пробуем ещё раз: токен владелец мог добавить ровно перед resume.
        """
        current = st.get("deploy_result") or {}
        if current.get("ok") and not current.get("dry_run") and current.get("url"):
            return st
        project_id = st.get("project_id") or ""
        if not project_id or not st.get("verification_passed"):
            return st
        try:
            result = self.deployer.deploy(project_id)
        except Exception as exc:  # noqa: BLE001 — сбой деплоя не роняет resume
            logger.warning("Повторный деплой %s не выполнен: %s", project_id, exc)
            return st
        data = result.as_dict() if hasattr(result, "as_dict") else dict(result)
        self.graph.update_state(config, {"deploy_result": data})
        logger.info(
            "Повторный деплой %s: ok=%s url=%s",
            project_id,
            data.get("ok"),
            data.get("url") or "-",
        )
        return {**st, "deploy_result": data}

    @staticmethod
    def _apply_update(st: dict, update: dict) -> dict:
        """Склеить списки-истории перед `update_state` (он заменяет их целиком)."""
        merged = dict(update)
        for field in ("published", "outreach_log", "errors", "qa_outcomes"):
            if field in merged and isinstance(merged[field], list):
                merged[field] = list(st.get(field) or []) + list(merged[field] or [])
        return merged

    def _run(
        self,
        thread_id: str,
        initial: dict | None = None,
        on_step: Any = None,
    ) -> dict:
        """Тело прогона (без привязки расхода к потоку)."""
        config = {"configurable": {"thread_id": thread_id}}
        if not initial:
            st = self.get_state(thread_id)
            if st.get("phase") == "killed":
                return st
            # L58: продукт не в свете — продолжаем релиз, а не перезапускаем граф.
            if st.get("phase") == "awaiting_release":
                return self._resume_release(config, st)
            publish_gate_id = st.get("publish_gate_id") or ""
            if (
                publish_gate_id
                and st.get("phase") in ("done", "monitoring")
                and not (st.get("published") or [])
                and st.get("growth_draft")
            ):
                result = self.publish_from_gate(publish_gate_id, thread_id)
                if result.get("ok") and not result.get("already"):
                    return self.get_state(thread_id)
            st = self._resume_after_escalation(config, st)
            pending_escalation = self._pending_escalation(st)
            if pending_escalation:
                # L38: resume при нерешённом гейте эскалации — no-op. Раньше он
                # молча прогонял раунд верификации (real-11: 191 с, +$0.03) и
                # возвращал то же состояние — владелец платил за пустой запуск.
                logger.info(
                    "Поток %s ждёт решения владельца по гейту %s — resume не запускаю",
                    thread_id, pending_escalation,
                )
                return st
            if st.get("phase") == "monitoring":
                return st
            gate_id = st.get("kill_continue_gate_id") or ""
            gate = self.gates.load(gate_id) if gate_id else None
            # Решение KILL_CONTINUE применяется только на терминальной фазе.
            # Иначе одобренный continue (в т.ч. авто-одобрение в dev/тестах)
            # перехватывал бы resume и петля обратной связи (Фаза 6B) никогда
            # бы не запускалась.
            if (
                gate is not None
                and gate.decision is not None
                and st.get("phase") == "done"
                and not st.get("feedback_gate_id")
            ):
                phase = "monitoring" if gate.is_approved() else "killed"
                self.graph.update_state(config, {"phase": phase})
                logger.info("KILL_CONTINUE %s -> phase=%s", gate_id, phase)
                return self.get_state(thread_id)
        payload = dict(initial or {})
        # Владелец потока — часть записи (L29): без него чекпоинт нельзя
        # проверить на принадлежность, если БД общая для нескольких тенантов.
        payload["tenant_id"] = self.tenant_id
        if on_step is None:
            out = self.graph.invoke(payload, config=config)
        else:
            out = _streamed(self.graph, payload, config, on_step)
        return out

    def _resume_after_escalation(self, config: dict, st: dict) -> dict:
        """Одобренная эскалация верификации = «продолжаем»: вернуть бюджет авто-фикса.

        Инцидент real-10: гейт HUMAN_ESCALATION одобрен, но `verification_gate_id`
        остаётся в состоянии, `_route_after_verification` снова уводит поток в
        `end`, а `autofix_rounds` уже исчерпан — машина не может ни починить
        продукт, ни пройти верификацию. Решение владельца «продолжаем» должно
        выдавать новый цикл авто-фикса, иначе одобрение гейта не имеет эффекта.
        """
        gate_id = st.get("verification_gate_id") or ""
        if not gate_id:
            return st
        gate = self.gates.load(gate_id)
        if gate is None or not gate.is_approved():
            return st
        reset = {
            "verification_gate_id": "",
            "autofix_rounds": 0,
            "verification_attempts": 0,
            "qa_escalated_to_owner": False,
            # Явное решение владельца (resume) — новый бюджет эскалаций (L30).
            "escalation_rounds": 0,
        }
        self.graph.update_state(config, reset)
        logger.info("Эскалация %s одобрена — выдан новый цикл авто-фикса", gate_id)
        return {**st, **reset}

    def _pending_escalation(self, st: dict) -> str:
        """ID гейта эскалации, который ещё ждёт решения владельца (иначе "").

        Продолжать поток может только решение владельца: `_resume_after_escalation`
        и авто-раунд срабатывают на APPROVED-гейт. Пока он pending, любой запуск
        графа — это повторная верификация впустую и тот же самый `escalated`.
        """
        gate_id = st.get("verification_gate_id") or ""
        if not gate_id:
            return ""
        gate = self.gates.load(gate_id)
        if gate is None:
            return ""
        return gate_id if gate.status == GateStatus.PENDING else ""

    def _raw_state(self, thread_id: str) -> dict:
        """Состояние потока без проверки владельца (пустой dict, если потока нет)."""
        config = {"configurable": {"thread_id": thread_id}}
        snapshot = self.graph.get_state(config)
        return snapshot.values if snapshot else {}

    def _owner_mismatch(self, state: dict) -> bool:
        """Поток записан другим тенантом (L29)."""
        if not state:
            return False
        return str(state.get("tenant_id") or "") != self.tenant_id

    def _audit_foreign_thread(self, thread_id: str, owner: str, action: str) -> None:
        logger.warning(
            "Тенант %s: доступ к потоку %s (владелец %s) отклонён: %s",
            self.tenant_id or "<global>",
            thread_id,
            owner or "<global>",
            action,
        )
        logger.info("AUDIT %s", audit_json(
            "tenant.access_denied",
            kind="thread",
            tenant=self.tenant_id or "",
            owner=owner or "",
            thread_id=thread_id,
            action=action,
        ))

    def get_state(self, thread_id: str) -> dict:
        """Состояние потока. Чужой поток — пусто + запись в аудит (fail-closed)."""
        st = self._raw_state(thread_id)
        if self._owner_mismatch(st):
            self._audit_foreign_thread(thread_id, str(st.get("tenant_id") or ""), "get_state")
            return {}
        return st

    def close(self) -> None:
        self.llm.close()
        self._ckpt_conn.close()


def create_factory_graph(
    tenant_id: str = "", settings: Settings | None = None,
) -> FactoryGraph:
    """Граф для тенанта. Пустой tenant_id -> глобальные настройки.

    `settings` (L69) — готовая копия настроек: быстрый старт включает на ней
    доверенный профиль гейтов, не трогая кэш `get_settings()`.
    """
    if settings is not None:
        return FactoryGraph(settings)
    if tenant_id:
        return FactoryGraph(get_tenant_settings(tenant_id))
    return FactoryGraph(get_settings())


def _chunk(chunk: Any) -> tuple[str, Any]:
    """Чанк потока LangGraph -> (режим, данные). Незнакомая форма — как `values`."""
    if isinstance(chunk, tuple) and len(chunk) == 2 and isinstance(chunk[0], str):
        return chunk[0], chunk[1]
    return "values", chunk


def _streamed(graph: Any, payload: dict, config: dict, on_step: Any) -> dict:
    """Прогнать граф потоком и отдать каждый шаг узла наружу (L76).

    `stream_mode=["updates", "values"]` даёт и шаги (`updates` — что вернул
    узел), и состояние целиком (`values`): последний `values` равен результату
    `invoke`, поэтому итог забега не меняется — меняется только то, что
    владелец видит по дороге к нему.

    Зритель не участвует в забеге: его ошибка — потерянная строка ленты, а не
    отказ продукта. Граф-дабл без `stream` исполняется обычным `invoke`.
    """
    stream = getattr(graph, "stream", None)
    if not callable(stream):
        return graph.invoke(payload, config=config)
    out: dict = {}
    for chunk in stream(payload, config=config, stream_mode=["updates", "values"]):
        mode, data = _chunk(chunk)
        if mode == "values":
            if isinstance(data, dict):
                out = data
        elif mode == "updates" and isinstance(data, dict):
            for node, update in data.items():
                try:
                    on_step(node, update)
                except Exception as exc:  # noqa: BLE001 — зритель не роняет забег
                    logger.warning("Шаг узла %s не отдан зрителю: %s", node, exc)
    if not out:
        logger.warning("Поток графа не дал состояния — итог забега пуст")
    return out
