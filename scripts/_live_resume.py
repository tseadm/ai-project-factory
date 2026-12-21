"""Живой resume потока с замером «до/после» (для реальных прогонов фабрики).

Зачем: `factory resume --thread real-11` в один прогон тратит деньги и минуты,
а сравнить результат (находки, задачи, гейты, расход) после него нечем.
Здесь то же самое плюс снимок состояния до и после.

Запуск (живой LLM, ключи из `.env.real`):
    PYTHONPATH=src python3 scripts/_live_resume.py real-11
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


def load_env(path: Path = ROOT / ".env.real") -> None:
    for line in path.read_text().splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, v = line.split("=", 1)
        os.environ.setdefault(k.strip(), v.strip().strip('"').strip("'"))


load_env()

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
        data = json.loads(path.read_text())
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
        "critical": sum(1 for f in findings if f.get("severity") in ("critical", "error")),
        "tasks": dict(Counter((v or {}).get("status") for v in runs.values())),
        "graph_tasks": len((state.get("task_graph") or {}).get("tasks") or []),
        "quality_score": (state.get("quality_score") or {}).get("score"),
        "gates": state.get("pending_gate_id") or state.get("escalation_gate_id") or "",
        "deploy": (state.get("deploy") or {}).get("url") or "",
        "published": len(state.get("published") or []),
        "checks_run": len(report.get("checks_run") or []),
        "findings_titles": [
            f"{f.get('severity')}: {f.get('title')}" for f in findings[:12]
        ],
    }


def main() -> None:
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


if __name__ == "__main__":
    main()
