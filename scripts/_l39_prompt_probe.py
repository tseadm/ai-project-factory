"""Живой замер L39: resume потока + запись того, что реально попало в промпт задачи.

Зачем: подсказки (обязательные файлы `test_spec` и битые импорты) бесполезны, если
исполнитель до них не доходит. Здесь промпт каждой задачи перехватывается и в лог
пишется, были ли в нём оба блока и какие именно строки.

Запуск (живой LLM, ключи из `.env.real`):
    PYTHONPATH=src python3 scripts/_l39_prompt_probe.py real-11
"""

from __future__ import annotations

import json
import os
import sys
import time
from collections import Counter
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

# Логи держим в `data/` проекта: `/tmp` на этой машине вычистили посреди прогона
# (живой замер L39 оборвался на третьей попытке T8).
PROBE_DIR = ROOT / "data/l39_probe"
PROMPT_LOG = PROBE_DIR / "prompts.jsonl"
REQUIRED_MARK = "ОБЯЗАТЕЛЬНЫЕ ФАЙЛЫ ИЗ test_spec"
GAPS_MARK = "ОТСУТСТВУЮЩИЕ ИМЕНА В ИМПОРТАХ"


def load_env(path: Path = ROOT / ".env.real") -> None:
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, v = line.split("=", 1)
        os.environ.setdefault(k.strip(), v.strip().strip('"').strip("'"))


load_env()

from factory.agents.executor import TaskExecutor  # noqa: E402
from factory.graph.builder import create_factory_graph  # noqa: E402

THREAD = sys.argv[1] if len(sys.argv) > 1 else "real-11"
T0 = time.time()


def stamp() -> str:
    return f"[t={time.time() - T0:6.1f}s]"


def spend(pid: str) -> tuple[float, int]:
    path = ROOT / "data/real/llm_spend.json"
    if not path.is_file():
        return 0.0, 0
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except Exception:  # noqa: BLE001
        return 0.0, 0
    per = (data.get("projects") or {}).get(pid) or {}
    return float(per.get("est_cost_usd") or 0.0), int(per.get("requests") or 0)


def snapshot(state: dict) -> dict:
    ps = state.get("project_state") or {}
    runs = ps.get("tasks") or {}
    report = state.get("verification_report") or {}
    findings = report.get("findings") or []
    return {
        "phase": state.get("phase"),
        "verdict": report.get("verdict"),
        "findings": len(findings),
        "tasks": dict(Counter((v or {}).get("status") for v in runs.values())),
        "quality_score": (state.get("quality_score") or {}).get("score"),
        "gates": state.get("pending_gate_id") or state.get("escalation_gate_id") or "",
        "deploy": (state.get("deploy") or {}).get("url") or "",
        "checks_run": len(report.get("checks_run") or []),
        "findings_titles": [
            f"{f.get('severity')}: {f.get('title')}" for f in findings[:12]
        ],
    }


_orig_build_prompt = TaskExecutor._build_prompt


def _spy_build_prompt(self, task, write_mode: str = "files") -> str:  # noqa: ANN001
    prompt = _orig_build_prompt(self, task, write_mode)
    bullets = [
        ln.strip() for ln in prompt.splitlines()
        if ln.strip().startswith("* ")
    ]
    rec = {
        "task": task.task_id,
        "prompt_len": len(prompt),
        "required_block": REQUIRED_MARK in prompt,
        "gaps_block": GAPS_MARK in prompt,
        "bullets": bullets[:14],
        "test_spec": (task.test_spec or "")[:160],
    }
    PROBE_DIR.mkdir(parents=True, exist_ok=True)
    with PROMPT_LOG.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps(rec, ensure_ascii=False) + "\n")
    print(
        f"PROMPT {task.task_id}: len={rec['prompt_len']} "
        f"required={rec['required_block']} gaps={rec['gaps_block']} "
        f"bullets={bullets[:6]}"
    )
    return prompt


TaskExecutor._build_prompt = _spy_build_prompt


def main() -> None:
    PROMPT_LOG.unlink(missing_ok=True)
    graph = create_factory_graph()
    before_state = graph.get_state(THREAD)
    print(f"=== ПОТОК {THREAD} ДО resume {stamp()} ===")
    print(json.dumps(snapshot(before_state), ensure_ascii=False, indent=2))
    cost0, req0 = spend(THREAD)

    print(f"\n=== resume {stamp()} ===")
    out = graph.run(THREAD)

    cost1, req1 = spend(THREAD)
    print(f"\n=== ПОТОК {THREAD} ПОСЛЕ resume {stamp()} ===")
    print(json.dumps(snapshot(out), ensure_ascii=False, indent=2))
    print(
        f"\nSPEND: ${cost0:.4f}/{req0}req -> ${cost1:.4f}/{req1}req "
        f"(+${cost1 - cost0:.4f}, +{req1 - req0} запросов)"
    )
    print(f"ИТОГО время: {time.time() - T0:.1f} c")
    gates = out.get("pending_gate_id") or out.get("escalation_gate_id")
    if gates:
        print(f"ОТКРЫТЫЙ ГЕЙТ: {gates}")
    if PROMPT_LOG.is_file():
        print("\n--- ЧТО ПОПАЛО В ПРОМПТЫ ---")
        print(PROMPT_LOG.read_text(encoding="utf-8"))
    else:
        print("\n--- промптов не было ---")


if __name__ == "__main__":
    main()
