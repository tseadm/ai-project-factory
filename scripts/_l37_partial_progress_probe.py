"""Живой зонд L37 (#121): частичный прогресс задачи-фикса не выбрасывается.

Левый живой замер (посев задачи-фикса на `real-11`, коммит 1d4e416) показал:
модель сокращала падения 6 -> 2 -> 1, но КАЖДАЯ попытка откатывалась как
«регрессия», потому что критерий приёмки был «CI полностью зелёный». Теперь у
задачи с `fixes` критерий «не хуже baseline»: меньше падений — принимаем.

Зонд проверяет это на НАСТОЯЩЕМ pytest, без LLM (вердикт детерминирован):

  1. копируем рабочее дерево продукта `real-11` в /tmp (git init + commit);
  2. добавляем `tests/test_probe_broken.py` с ТРЕМЯ падающими тестами —
     красный baseline (как 6 падений `test_analytics` в живом прогоне);
  3. настоящий `run_project_checks` -> baseline: 3 падения;
  4. «результат фикса»: файл переписан так, что падает ОДИН тест из трёх;
  5. `TaskExecutor._verify_written(фикс-задача, baseline)` — раньше такой
     результат был бы откачен, теперь должен быть принят с заметкой
     «частичный прогресс: падений 3 -> 1»;
  6. контроль: тот же файл, падений снова 3 — «фикс не сдвинул CI» (провал);
     обычная задача (без `fixes`) при том же наборе падений — «не регрессия».

Запуск:
    PYTHONPATH=src python3 scripts/_l37_partial_progress_probe.py
"""

from __future__ import annotations

import shutil
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from factory.agents.executor import TaskExecutor  # noqa: E402
from factory.config import Settings  # noqa: E402
from factory.domain.state import ProjectState, TaskRunState  # noqa: E402
from factory.domain.task import Task  # noqa: E402
from factory.llm import LLMClient  # noqa: E402
from factory.services.budget_router import BudgetRouter  # noqa: E402
from factory.services.git_service import GitService  # noqa: E402
from factory.services.project_check import run_project_checks  # noqa: E402

SRC_PROJECT = ROOT / "data/real/projects/real-11"
BROKEN = "tests/test_probe_broken.py"

THREE_FAILURES = (
    "def test_alpha():\n"
    "    assert 1 == 2, 'alpha сломан'\n\n\n"
    "def test_beta():\n"
    "    assert 2 == 3, 'beta сломан'\n\n\n"
    "def test_gamma():\n"
    "    assert 3 == 4, 'gamma сломан'\n"
)

ONE_FAILURE = (
    "def test_alpha():\n"
    "    assert 1 == 2, 'alpha сломан'\n"
)


def _task(*, fixes: str) -> Task:
    return Task(
        task_id="T41",
        title="Авто-фикс (раунд 1): CI-тесты падают",
        description="починить красный CI",
        acceptance_criteria=["готово"],
        test_spec="test -d .",
        estimated_minutes=30,
        fixes=fixes,
    )


def main() -> None:
    t0 = time.time()
    tmp = Path(tempfile.mkdtemp(prefix="l37-probe-"))
    workdir = tmp / "proj"
    shutil.copytree(
        SRC_PROJECT, workdir,
        ignore=shutil.ignore_patterns(".git", "__pycache__", "*.pyc", ".pytest_cache"),
    )
    print(f"копия продукта: {workdir}")

    git = GitService(workdir)
    git.init()
    (workdir / BROKEN).write_text(THREE_FAILURES, encoding="utf-8")
    git.commit_all("probe: три падающих теста (baseline)")

    print(f"\n=== 1. Красный baseline (настоящий pytest) [{time.time() - t0:6.1f}s] ===")
    baseline = run_project_checks(workdir, timeout=300)
    print(f"ok={baseline.ok} kind={baseline.kind} failed({len(baseline.failed)}):")
    for tid in baseline.failed:
        print(f"  - {tid}")

    settings = Settings(
        env="test",
        llm_backend="mock",
        gates_dir=str(tmp / "gates"),
        workdir_root=str(tmp),
        checkpoint_db_path=str(tmp / "ckpt.sqlite3"),
    )
    settings.ensure_dirs()
    llm = LLMClient(settings)
    executor = TaskExecutor(
        llm, git, BudgetRouter(llm, mock_fallback=True),
        ProjectState.from_tasks("l37", {"T41": TaskRunState(status="pending")}),
    )

    print(f"\n=== 2. Фикс сократил падения 3 -> 1 [{time.time() - t0:6.1f}s] ===")
    (workdir / BROKEN).write_text(ONE_FAILURE, encoding="utf-8")
    failure, notes = executor._verify_written(_task(fixes="T0"), baseline)
    print(f"отказ={failure!r}")
    print(f"заметки={notes}")
    print("вердикт:", "ПРИНЯТО (частичный прогресс сохранён)" if not failure
          else "ОТКЛОНЕНО — регресс L37")

    print(f"\n=== 3. Контроль: тот же фикс ничего не сдвинул (3 -> 3) "
          f"[{time.time() - t0:6.1f}s] ===")
    (workdir / BROKEN).write_text(THREE_FAILURES, encoding="utf-8")
    failure2, notes2 = executor._verify_written(_task(fixes="T0"), baseline)
    print(f"отказ={failure2[:160]!r}")
    print(f"заметки={notes2}")
    print("вердикт:", "ПРОВАЛ как и должно" if failure2 else "ПРИНЯТО (дыра!)")

    print(f"\n=== 4. Контроль: обычная задача при тех же падениях [{time.time() - t0:6.1f}s] ===")
    failure3, notes3 = executor._verify_written(_task(fixes=""), baseline)
    print(f"отказ={failure3[:160]!r}")
    print(f"заметки={notes3}")

    after = run_project_checks(workdir, timeout=300)
    print(f"\n=== 5. CI после (файл вернули к 3 падениям) [{time.time() - t0:6.1f}s] ===")
    print(f"ok={after.ok} failed({len(after.failed)})")
    print(f"деталь (сигнальные строки):\n{after.detail[:400]}")
    print(f"\nИТОГО: {time.time() - t0:.1f} c; копия осталась в {workdir}")


if __name__ == "__main__":
    main()
