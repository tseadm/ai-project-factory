"""Живой зонд L35 (#118): одна задача-фикс «почини CI» на real-11.

Проверяет главный вопрос: сходится ли CI-фикс за ОДИН раунд (одна задача
графа), а не за шесть (T19/T22/T25/T28/T34/T37 в прошлом прогоне).

Путь ровно как у графа:
    свежий лог CI -> Finding(«CI-тесты падают», critical) -> VerificationReport
    -> fix_tasks_from_report(round_no=3) -> TaskExecutor.execute()

Инструментация (без неё не видно, что делала модель):
  * каждый вызов `_project_checks` печатается с номером и вердиктом;
  * каждый ответ LLM дампится в /tmp/l35_attempt_N.json (файлы + диагноз);
  * расход читается из `data/real/llm_spend.json` -> projects.<pid>.

Запуск (живой LLM, deepseek):
    PYTHONPATH=src python3 scripts/_l35_ci_fix_probe.py
"""

from __future__ import annotations

import json
import os
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))


def load_env(path: Path = ROOT / ".env.real") -> None:
    for line in path.read_text().splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, v = line.split("=", 1)
        os.environ.setdefault(k.strip(), v.strip().strip('"').strip("'"))


load_env()

from factory.agents.executor import TaskExecutor  # noqa: E402
from factory.domain.state import ProjectState  # noqa: E402
from factory.domain.task import TaskGraph  # noqa: E402
from factory.domain.verification import Finding, VerificationReport  # noqa: E402
from factory.graph.builder import create_factory_graph  # noqa: E402
from factory.services.autofix import fix_tasks_from_report  # noqa: E402
from factory.services.git_service import GitService  # noqa: E402
from factory.services.project_check import (  # noqa: E402
    log_detail,
    run_project_checks,
    strip_warning_noise,
)

PID = "real-11"
T0 = time.time()


def stamp() -> str:
    return f"[t={time.time() - T0:6.1f}s]"


def spend() -> tuple[float, int]:
    path = ROOT / "data/real/llm_spend.json"
    if not path.is_file():
        return 0.0, 0
    try:
        data = json.loads(path.read_text())
    except Exception:  # noqa: BLE001
        return 0.0, 0
    per = (data.get("projects") or {}).get(PID) or {}
    return float(per.get("est_cost_usd") or 0.0), int(per.get("requests") or 0)


def main() -> None:
    graph = create_factory_graph()
    state = graph.get_state(PID)
    task_graph = TaskGraph.model_validate(state["task_graph"])
    ps = ProjectState.model_validate(state["project_state"])

    workdir = Path(graph.deps.workdir_root) / PID
    print(f"workdir: {workdir}")
    print(f"max_task_retries={graph.deps.max_retries} (-> max_patch_attempts)")

    print(f"\n=== 1. CI ДО задачи {stamp()} ===")
    before = run_project_checks(workdir, timeout=600)
    print(f"ok={before.ok} kind={before.kind} flaky={before.flaky} rc={before.returncode}")
    print(f"failed({len(before.failed)}): {list(before.failed)}")

    log = strip_warning_noise(before.detail)
    # L36: деталь находки = сигнальные строки (исключение + FAILED), как в
    # verifier._check_functional, а не хвост лога.
    detail = log_detail(log, 1500) or "<пустой лог>"
    print(f"деталь находки ({len(detail)} символов):\n{detail[:900]}")
    print(f"  'no such table' в детали: {'no such table' in detail}")
    finding = Finding(
        area="functional",
        severity="critical",
        title="CI-тесты падают",
        detail=detail,
    )
    report = VerificationReport(
        project_id=PID, verdict="failed", findings=[finding], test_log=detail,
    )
    tasks = fix_tasks_from_report(task_graph, report, round_no=3)
    print(f"\n=== 2. Задача-фикс: {len(tasks)} шт. {stamp()} ===")
    task = tasks[0]
    print(f"task_id={task.task_id} tier={task.assigned_tier} spec={task.test_spec!r}")
    print(f"title: {task.title}")
    print("description(head):\n" + task.description[:700])

    git = GitService(workdir)
    git.init()
    executor = TaskExecutor(
        graph.deps.llm, git, graph.deps.router, ps,
        design=None, max_patch_attempts=graph.deps.max_retries,
    )
    prompt = executor._build_prompt(task)
    print(f"\n=== 3. Правило изоляции в промпте {stamp()} ===")
    for needle in ("with TestClient(app) as client", "tmp_path", "drop_all"):
        print(f"  {needle!r} in prompt: {needle in prompt}")
    print(f"  длина промпта: {len(prompt)} символов")
    Path("/tmp/l35_prompt.txt").write_text(prompt, encoding="utf-8")

    # --- инструментация: считаем прогоны CI и дампим ответы модели ---
    ci_calls: list[str] = []
    orig_checks = executor._project_checks

    def counted_checks():  # noqa: ANN202
        res = orig_checks()
        ci_calls.append(f"{res.kind}:ok={res.ok}:failed={len(res.failed)}")
        print(f"    CI#{len(ci_calls)} {res.kind}: ok={res.ok} failed={len(res.failed)} "
              f"{list(res.failed)[:3]} {stamp()}")
        return res

    executor._project_checks = counted_checks  # type: ignore[method-assign]

    llm = graph.deps.llm
    orig_complete_json = llm.complete_json

    def spy(prompt, *, schema, provider=None, temperature=None, **kw):  # noqa: ANN001, ANN202
        resp = orig_complete_json(prompt, schema=schema, provider=provider,
                                  temperature=temperature, **kw)
        payload = resp.model_dump()
        n = len(list(Path("/tmp").glob("l35_attempt_*.json"))) + 1
        Path(f"/tmp/l35_attempt_{n}.json").write_text(
            json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8",
        )
        files = payload.get("files") or []
        print(f"    LLM#{n} provider={provider} файлов={len(files)}: "
              f"{[f.get('path') for f in files]} {stamp()}")
        print(f"      diagnosis: {str(payload.get('diagnosis'))[:300]}")
        return resp

    llm.complete_json = spy  # type: ignore[method-assign]

    for old in Path("/tmp").glob("l35_attempt_*.json"):
        old.unlink()

    print(f"\n=== 4. Живое исполнение {stamp()} ===")
    cost0, req0 = spend()
    result = executor.execute(task)
    cost1, req1 = spend()
    run = result.run_state
    print(f"ok={result.ok} status={run.status} message={result.message[:200]}")
    print(f"commit={run.commit} notes={run.notes[:300]}")
    print(f"files_changed={result.files_changed}")
    print(f"CI-прогонов внутри задачи: {len(ci_calls)} -> {ci_calls}")
    print(f"SPEND: ${cost0:.4f}/{req0}req -> ${cost1:.4f}/{req1}req "
          f"(+${cost1 - cost0:.4f}, +{req1 - req0} запросов)")

    ps.tasks[task.task_id] = run
    ps.compute_progress()
    ps.save(workdir / "state.json")

    print(f"\n=== 5. CI ПОСЛЕ задачи {stamp()} ===")
    after = run_project_checks(workdir, timeout=600)
    print(f"ok={after.ok} kind={after.kind} flaky={after.flaky} rc={after.returncode}")
    print(f"failed({len(after.failed)}): {list(after.failed)}")
    print(f"\nИТОГО: {time.time() - T0:.1f} c, вердикт: "
          + ("ЗЕЛЁНЫЙ за одну задачу" if after.ok else "всё ещё красный"))


if __name__ == "__main__":
    main()
