"""Авто-фикс задачи по блокирующим находкам верификатора (lever 7).

Раньше провал независимой верификации сразу поднимал HUMAN_ESCALATION:
владелец получал «нужен человек» с сырым отчётом и никаких задач для
исполнителя. Но находки верификатора конкретны и чинимы: «CI проекта красный
(syntax): app/x.py», «test_spec задачи не исполняемый», «функция идеи не
покрыта планом», «контракт app/db.py не реализован».

Здесь находки превращаются в задачи-фиксы (`Task`), которые исполнитель
берёт как обычные задачи графа. Человека зовём только если и авто-фикс
не помог (лимит раундов в `autofix_max_rounds`).

Модуль детерминированный: ни LLM, ни сети.
"""

from __future__ import annotations

import re

from factory.domain.task import Task, TaskGraph
from factory.domain.verification import Finding, VerificationReport
from factory.services.test_spec import is_executable_spec

MAX_FIX_TASKS = 3
FIX_MINUTES = 30

# Безопасный относительный путь к файлу (только для test_spec).
_SAFE_PATH = re.compile(r"^[A-Za-z0-9_][A-Za-z0-9_./-]{0,120}$")

# Находки «задача не сделана»: их закрывает возврат самой задачи в очередь,
# а не новая задача-пустышка с `test_spec = test -d .`.
_TASK_NOT_DONE = re.compile(
    r"^(?:Задача\s+T\d+\s+не завершена|test_spec задачи не проходит)$",
    re.IGNORECASE,
)


def _next_number(graph: TaskGraph) -> int:
    nums = [0]
    for task in graph.tasks:
        m = re.fullmatch(r"T(\d+)", task.task_id)
        if m:
            nums.append(int(m.group(1)))
    return max(nums) + 1


def _dedupe(findings: list[Finding]) -> list[Finding]:
    """Одинаковые находки (по заголовку и файлу) — одна задача."""
    out: list[Finding] = []
    seen: set[tuple[str, str]] = set()
    for f in findings:
        key = (f.title.strip().lower(), (f.file or "").strip())
        if key in seen:
            continue
        seen.add(key)
        out.append(f)
    return out


def revive_targets(report: VerificationReport) -> list[str]:
    """Задачи, которые верификатор считает несделанными: вернуть их в очередь.

    Инцидент real-9: находка «Задача T9 не завершена» превращалась в новую
    задачу «Авто-фикс (раунд 1): Задача T9 не завершена» с `test_spec = test -d .`
    — она физически не могла создать `app/worker.py` (в промпте нет ни файла,
    ни описания задачи). Такие T11..T16 либо падали, либо «проходили» правкой
    state.json. Правильно — перезапустить саму T9: у неё есть описание,
    критерии приёмки и настоящий test_spec.
    """
    out: list[str] = []
    for finding in report.blocking_findings():
        tid = (finding.task_id or "").strip()
        if not tid or not _TASK_NOT_DONE.match(finding.title.strip()):
            continue
        if tid not in out:
            out.append(tid)
    return out[:MAX_FIX_TASKS]


def spec_for_finding(finding: Finding, task_spec: str = "") -> str:
    """Исполняемая shell-команда из allowlist для проверки задачи-фикса.

    Приоритет — `test_spec` исходной задачи: он проверяет суть («есть
    def send_alert в app/notifier.py»), а не только факт существования файла
    из находки. Без спеки — проверяем файл, совсем без зацепки — `test -d .`.
    """
    spec = (task_spec or "").strip()
    if spec and is_executable_spec(spec):
        return spec
    path = (finding.file or "").strip().lstrip("./")
    if path and _SAFE_PATH.fullmatch(path):
        return f"test -f {path}"
    return "test -d ."


def fix_tasks_from_report(
    graph: TaskGraph,
    report: VerificationReport,
    round_no: int = 1,
) -> list[Task]:
    """Задачи-фиксы по блокирующим находкам отчёта (пусто = чинить нечего).

    Находки «задача Tn не завершена / её test_spec не проходит» пропускаются:
    их закрывает `revive_targets()` — возврат самой задачи в очередь.
    """
    task_by_id = {t.task_id: t for t in graph.tasks}
    candidates = [
        f for f in report.blocking_findings()
        if not _TASK_NOT_DONE.match(f.title.strip())
    ]
    findings = _dedupe(candidates)[:MAX_FIX_TASKS]
    if not findings:
        return []
    start = _next_number(graph)
    out: list[Task] = []
    for i, finding in enumerate(findings):
        original = task_by_id.get((finding.task_id or "").strip())
        title = f"Авто-фикс (раунд {round_no}): {finding.title}"[:200]
        detail = (finding.detail or "").strip()
        description = (
            f"Находка верификатора [{finding.area}] «{finding.title}».\n"
            + (f"Детали: {detail}\n" if detail else "")
            + (f"Файл: {finding.file}\n" if finding.file else "")
            + "Починить причину, а не симптом: после правки проектный CI "
            "(синтаксис, ruff, pytest) обязан быть зелёным."
        )
        out.append(Task(
            task_id=f"T{start + i}",
            title=title,
            description=description[:4000],
            depends_on=[],
            acceptance_criteria=[
                f"находка закрыта: {finding.title}"[:200],
                "проектный CI (синтаксис, ruff, pytest) зелёный",
            ],
            test_spec=spec_for_finding(
                finding, original.test_spec if original else "",
            ),
            estimated_minutes=FIX_MINUTES,
            assigned_tier="free",
            # Помечаем, кого чиним: контрактный анализ плана (plan_contracts)
            # обязан игнорировать такие задачи — их test_spec намеренно
            # повторяет проверку цели (инцидент real-10: 10 фантомных разрывов).
            fixes=original.task_id if original else "",
        ))
    return out
