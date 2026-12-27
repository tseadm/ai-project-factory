"""Состояние LangGraph-графа фабрики (раздел 1).

Persisted checkpoint: каждый узел атомарен, при падении процесс возобновляется
с последнего успешного чекпоинта. В state лежат все артефакты слоёв:
идеи, план, state.json, результаты, ошибки, эскалации.
"""

from __future__ import annotations

from typing import Annotated, Any

from langgraph.graph import MessagesState
from langgraph.graph.message import add_messages
from pydantic import Field


# Reducer для audit_log (append): аудит-трейл не должен затираться узлами.
def append_audit(current: list[str], update: Any) -> list[str]:
    if update is None:
        return current
    if isinstance(update, list):
        return current + update
    return current + [update]


class FactoryState(MessagesState):
    """Состояние всего графа.

    Наследует MessagesState (массив сообщений агентов через add_messages).
    Остальные поля — Plain (перезапись) или reduce по ключам.
    """

    # ---- идентификация ----
    project_id: str = ""
    thread_id: str = ""
    brief: str = ""                                          # пожелание владельца для скаутов
    # Два режима идеации (L58): ИИ ищет идею сам (brief + скауты) или владелец
    # приносит свою идею текстом — тогда скауты не вызываются, а фабрика
    # строит продукт ровно по ней (идея всё равно проходит анализ рынка).
    user_idea: str = ""
    idea_source: str = "ai"                                  # ai | owner | remix:<id>
    # Ремейк (L60): id релиза, с витрины которого взята идея («хочу такой же»).
    remix_of: str = ""
    # Владелец потока (L29). Пусто — single-tenant. Записывается в чекпоинт:
    # без него изоляция арендаторов держалась только на разных путях к БД, и
    # при общем хранилище поток одного тенанта читался как поток другого.
    tenant_id: str = ""

    # ---- IDEATION ----
    ideas: list[dict] = Field(default_factory=list)          # сериализованные Idea
    shortlisted: list[dict] = Field(default_factory=list)    # после RealityFilter
    market_analyses: list[dict] = Field(default_factory=list)  # MarketAnalysis (dict)
    idea_gate_id: str = ""

    # ---- PITCH (презентация идеи до дизайна) ----
    pitch: dict | None = None                                 # PitchDeck (dict)
    pitch_path: str = ""                                      # путь к pitch.md

    # ---- DESIGN ----
    design_spec: dict | None = None                           # DesignSpec (dict)
    design_gate_id: str = ""
    design_approved: bool = False
    # Приёмка макета детерминированными гейтами DCE (DceReport, dict):
    # verdict=pass|fail|error|skipped + дефекты с JSON Pointer'ами.
    design_contract: dict | None = None
    # L94: браузерный визуальный цикл (BrowserReport, dict) — скриншоты двух
    # экранов, дифф с эталоном и находки с адресом «где разошлось».
    browser_report: dict | None = None

    # ---- PLANNING ----
    task_graph: dict | None = None                            # TaskGraph (dict)
    plan_escalated: str = ""                                  # причина эскалации планирования
    plan_gate_id: str = ""                                    # гейт HUMAN_ESCALATION плана
    notion_ref: str = ""

    # ---- EXECUTION ----
    project_state: dict = Field(default_factory=dict)         # state.json (ProjectState)
    current_task_id: str = ""
    exec_results: list[dict] = Field(default_factory=list)
    workdir: str = ""
    spend_gate_id: str = ""                                   # гейт SPEND_APPROVAL (раздел 0б)

    # ---- QA ----
    qa_outcomes: list[dict] = Field(default_factory=list)
    qa_escalated_to_owner: bool = False

    # ---- VERIFICATION (независимый второй агент) ----
    verification_report: dict | None = None                   # VerificationReport (dict)
    verification_attempts: int = 0
    verification_passed: bool = False
    verification_gate_id: str = ""
    # Раунды авто-фикса (lever 7): провал верификации -> задачи-фиксы.
    # Человека зовём (HUMAN_ESCALATION), только когда раунды кончились.
    autofix_rounds: int = 0
    # Сколько раз уже одобренная эскалация выдала новый раунд авто-фикса (L30).
    # Ограничитель: без него «решение есть -> продолжай» крутилось бы вечно.
    escalation_rounds: int = 0

    # ---- OPS / GROWTH / REPORT ----
    hosting_upgrade_gate_id: str = ""
    git_push: dict | None = None                              # результат push в remote
    # Без этих полей ops_node писал их «в никуда»: LangGraph отбрасывает
    # ключи, отсутствующие в схеме состояния, и UI не видел деплой/метрики.
    deploy_result: dict | None = None                         # DeployResult (dict)
    metrics: dict | None = None                               # снимок метрик проекта
    growth_draft: dict | None = None
    marketing_kit: dict | None = None
    # Промо-ролик продукта через aicon (services.video_promo, L56): канал,
    # платформы, дыры канала и статус заказа. Живёт по файлу
    # promo/video_promo.json в каталоге проекта; здесь — сводка для отчёта.
    video_promo: dict | None = None
    # Обратный ход (L57): что aicon намерил по каналу — платформы, счётчики,
    # окна и ключи без ссылки на пост. Читается из state/profiles/<id>/ уже
    # снятых снимков; сеть и съём остаются за aicon по его расписанию.
    video_metrics: dict | None = None
    publish_gate_id: str = ""                                 # гейт PUBLIC_COMMUNICATION
    published: list[dict] = Field(default_factory=list)       # факты публикации (аудит)
    # Появление в свет (L58): обязательный шаг между growth/publish и отчётом.
    # services.release.ReleaseReport.as_dict(): released, live_url, channels,
    # reason. Пока released=False, конвейер НЕ идёт в reporting: отчёт о
    # продукте, которого никто не видел, — самообман.
    release: dict | None = None
    # ---- OUTREACH (раздел 7.4: лиды из карт и письма предприятиям) ----
    leads: list[dict] = Field(default_factory=list)            # Lead (dict) из карт
    outreach_draft: dict | None = None                         # lead_id -> OutreachMessage
    outreach_log: list[dict] = Field(default_factory=list)     # отправлено/отказано (аудит)
    latest_report: str = ""
    kill_continue_gate_id: str = ""
    # Оценка качества результата (services.quality_score.QualityScore.as_dict()):
    # 0..100 + разложение по компонентам и штрафы. Считается в reporting_node.
    quality_score: dict | None = None
    # Сложность продукта (services.complexity.ComplexityReport.as_dict(), L54):
    # модули, связи между ними, сквозные сценарии. Зелёные тесты мерой не были.
    complexity: dict | None = None
    # Экономика потока (services.economics.ProjectSpend.as_dict()): сколько
    # денег стоил LLM. Заполняется в reporting_node (L27).
    llm_spend: dict | None = None

    # ---- FEEDBACK LOOP (Фаза 6B) ----
    feedback_report: dict | None = None                       # FeedbackReport (dict)
    feedback_gate_id: str = ""                                # гейт PRODUCT_CHANGE
    feedback_applied: bool = False                            # изменения уже внесены
    feedback_cycles: int = 0                                  # сколько циклов прошло
    feedback_resume_execution: bool = False                   # вернуть поток в execution

    # ---- STRATEGY (Фаза 6C) ----
    strategy: dict | None = None                              # StrategyReport (dict)
    phase_review: dict | None = None                          # PhaseReview: стадии pre_seed..C
    strategy_cycles: int = 0                                  # номер периода стратегии

    # ---- SWARM (Фаза 7) ----
    swarm: dict = Field(default_factory=dict)                 # метаданные роя по этапам

    # ---- служебное ----
    errors: list[str] = Field(default_factory=list)
    audit_log: Annotated[list[str], append_audit] = Field(default_factory=list)
    phase: str = "ideation"                                   # текущая фаза графа


# Тип сообщений для add_messages (нужен в reduce-полях с сообщениями)
MessageList = Annotated[list[dict], add_messages]
