"""Оценка качества результата фабрики (0..100) — детерминированная.

Зачем: отчёт фабрики рассказывал про трафик и выручку, но не отвечал на
главный вопрос владельца — «а продукт-то получился качественный?». Метрики
лейкоцитов (DAU/MRR) на этапе запуска нулевые, и по ним качество не видно
вообще. Здесь качество считается из фактов, которые уже есть в state:

  * `tasks_done`   — доля задач плана в статусе done (вес 0.35);
  * `coverage`     — доля функций идеи, закрытых задачами (вес 0.25);
  * `verification` — вердикт независимого верификатора (вес 0.25);
  * `contracts`    — договорённости между задачами не нарушены (вес 0.15).

Плюс штрафы: блокирующие находки верификатора, провал деплоя, эскалация
владельцу. Всё считается без LLM и без сети: одна и та же фаза даёт одну и
ту же оценку, а разложение по компонентам объясняет, откуда взялось число.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from factory.domain.idea import Idea
from factory.domain.task import TaskGraph
from factory.domain.verification import VerificationReport
from factory.services.plan_contracts import dependency_gaps
from factory.services.plan_coverage import core_features, uncovered_features

WEIGHTS = {"tasks_done": 0.35, "coverage": 0.25, "verification": 0.25, "contracts": 0.15}

# Блокирующая находка верификатора — минус 5 баллов, но не больше 25 суммарно:
# одна и та же поломка обычно порождает несколько находок.
FINDING_PENALTY = 5.0
FINDING_PENALTY_CAP = 25.0
DEPLOY_PENALTY = 10.0
ESCALATION_PENALTY = 10.0
# L80: веб-продукт со стартовой страницей, который в браузере не открывали.
# Это не «неприменимо», а непроверенный продукт: белый экран и мёртвые кнопки
# живут именно там, где статический CI молчит.
UNVERIFIED_BROWSER_PENALTY = 10.0
UNVERIFIED_BROWSER_MARK = "external:playwright_page:not-run"

GRADES = ((85.0, "A"), (70.0, "B"), (55.0, "C"), (0.0, "D"))


@dataclass
class QualityScore:
    """Итог оценки: число 0..100, разложение по компонентам и штрафы."""

    total: float = 0.0
    grade: str = "D"
    components: dict[str, float] = field(default_factory=dict)
    penalties: list[str] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)

    def as_dict(self) -> dict[str, Any]:
        return {
            "total": round(self.total, 1),
            "grade": self.grade,
            "components": {k: round(v, 3) for k, v in self.components.items()},
            "penalties": list(self.penalties),
            "notes": list(self.notes),
        }

    def as_line(self) -> str:
        """Короткая строка для отчёта владельцу (без LLM)."""
        parts = [
            f"задачи {self.components.get('tasks_done', 0.0) * 100:.0f}%",
            f"покрытие функций идеи {self.components.get('coverage', 0.0) * 100:.0f}%",
            f"верификация {self.components.get('verification', 0.0) * 100:.0f}%",
            f"контракты {self.components.get('contracts', 0.0) * 100:.0f}%",
        ]
        line = f"{self.total:.1f}/100 ({self.grade}): " + ", ".join(parts)
        if self.penalties:
            line += ". Штрафы: " + "; ".join(self.penalties)
        return line


def _as_idea(value: Any) -> Idea | None:
    if value is None:
        return None
    if isinstance(value, Idea):
        return value
    try:
        return Idea.model_validate(value)
    except Exception:  # noqa: BLE001 — оценка не должна ронять отчёт
        return None


def _as_graph(value: Any) -> TaskGraph | None:
    if value is None:
        return None
    if isinstance(value, TaskGraph):
        return value
    try:
        return TaskGraph.model_validate(value)
    except Exception:  # noqa: BLE001
        return None


def _as_report(value: Any) -> VerificationReport | None:
    if value is None:
        return None
    if isinstance(value, VerificationReport):
        return value
    try:
        return VerificationReport.model_validate(value)
    except Exception:  # noqa: BLE001
        return None


def _status_of(run: Any) -> str:
    if isinstance(run, dict):
        return str(run.get("status") or "")
    return str(getattr(run, "status", "") or "")


def _tasks_done(graph: TaskGraph | None, runs: dict[str, Any] | None) -> float:
    """Доля задач плана в статусе done (0..1)."""
    ids = [t.task_id for t in graph.tasks] if graph is not None else []
    if not ids and runs:
        ids = list(runs)
    if not ids:
        return 0.0
    done = sum(1 for tid in ids if _status_of((runs or {}).get(tid)) == "done")
    return done / len(ids)


def _coverage(idea: Idea | None, graph: TaskGraph | None) -> tuple[float, list[str]]:
    """Доля функций идеи, закрытых задачами плана (0..1)."""
    features = core_features(idea)
    if not features:
        return 1.0, []
    missing = uncovered_features(idea, graph)
    return max(0.0, 1.0 - len(missing) / len(features)), missing


def _verification(report: VerificationReport | None) -> float:
    """Вердикт верификатора: passed 1.0, failed/escalated 0.0, нет отчёта 0.5."""
    if report is None:
        return 0.5
    return 1.0 if report.verdict == "passed" else 0.0


def _contracts(graph: TaskGraph | None) -> tuple[float, int]:
    """Доля задач без разрыва контрактов (0..1) и число разрывов."""
    if graph is None or not graph.tasks:
        return 1.0, 0
    gaps = dependency_gaps(graph)
    if not gaps:
        return 1.0, 0
    consumers = {g[0] for g in gaps}
    return max(0.0, 1.0 - len(consumers) / len(graph.tasks)), len(gaps)


def compute_quality_score(
    *,
    idea: Any = None,
    graph: Any = None,
    task_runs: dict[str, Any] | None = None,
    report: Any = None,
    deploy_ok: bool | None = None,
    escalated: bool = False,
) -> QualityScore:
    """Посчитать оценку качества по фактам состояния (без LLM и сети)."""
    parsed_idea = _as_idea(idea)
    parsed_graph = _as_graph(graph)
    parsed_report = _as_report(report)

    notes: list[str] = []
    penalties: list[str] = []

    coverage, missing_features = _coverage(parsed_idea, parsed_graph)
    contracts, gap_count = _contracts(parsed_graph)
    components = {
        "tasks_done": _tasks_done(parsed_graph, task_runs),
        "coverage": coverage,
        "verification": _verification(parsed_report),
        "contracts": contracts,
    }
    total = 100.0 * sum(WEIGHTS[k] * components[k] for k in WEIGHTS)

    if parsed_report is None:
        notes.append("отчёта верификатора нет — компонент 50% (неизвестно)")
    if parsed_report is not None:
        blocking = len(parsed_report.blocking_findings())
        if blocking:
            penalty = min(FINDING_PENALTY_CAP, FINDING_PENALTY * blocking)
            total -= penalty
            penalties.append(f"блокирующих находок {blocking} (-{penalty:.0f})")
        if UNVERIFIED_BROWSER_MARK in {str(c) for c in parsed_report.checks_run}:
            total -= UNVERIFIED_BROWSER_PENALTY
            penalties.append(
                f"браузерная проверка не выполнялась (-{UNVERIFIED_BROWSER_PENALTY:.0f})"
            )
    if missing_features:
        notes.append("функции идеи без задач: " + ", ".join(missing_features[:5]))
    if gap_count:
        # Разрывы контрактов уже учтены компонентом `contracts` (вес 0.15):
        # отдельного штрафа нет, иначе один дефект вычитался бы дважды.
        notes.append(
            f"разрывов контрактов {gap_count} — контракты {contracts * 100:.0f}% "
            f"(учтено компонентом с весом {WEIGHTS['contracts']})"
        )
    if deploy_ok is False:
        total -= DEPLOY_PENALTY
        penalties.append(f"деплой не удался (-{DEPLOY_PENALTY:.0f})")
    if escalated:
        total -= ESCALATION_PENALTY
        penalties.append(f"эскалация владельцу (-{ESCALATION_PENALTY:.0f})")

    total = max(0.0, min(100.0, total))
    grade = next(letter for threshold, letter in GRADES if total >= threshold)
    return QualityScore(
        total=round(total, 1),
        grade=grade,
        components=components,
        penalties=penalties,
        notes=notes,
    )
