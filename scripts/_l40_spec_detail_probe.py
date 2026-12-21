"""Живой зонд L40: провал `test_spec` в тексте ошибки задачи — без шума.

Что мерим: после L39 модель создала `tests/test_integrations.py`, pytest его
прогнал, три теста упали — но текст ошибки задачи (последние 1200 символов
вывода `test_spec`) целиком занимала секция `warnings summary`
(`DeprecationWarning: on_event is deprecated`, `datetime.utcnow()`), поэтому
причин падений модель не видела.

Зонд перехватывает:
  * вход/выход `strip_warning_noise` — сколько было шума и сколько осталось;
  * результат `_verify_written` — что реально попало в ошибку задачи.

Логи пишутся в `data/l40_probe/` (живучка: `/tmp` на этой машине чистят).

Запуск (живой LLM, ключи из `.env.real`):
    PYTHONPATH=src python3 -u scripts/_l40_spec_detail_probe.py real-11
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

PROBE_DIR = ROOT / "data/l40_probe"
DETAIL_LOG = PROBE_DIR / "details.jsonl"


def load_env(path: Path = ROOT / ".env.real") -> None:
    for line in path.read_text().splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, v = line.split("=", 1)
        os.environ.setdefault(k.strip(), v.strip().strip('"').strip("'"))


load_env()

import factory.agents.executor as ex  # noqa: E402
from factory.agents.executor import TaskExecutor  # noqa: E402
from factory.graph.builder import create_factory_graph  # noqa: E402

THREAD = sys.argv[1] if len(sys.argv) > 1 else "real-11"
T0 = time.time()
PROBE_DIR.mkdir(parents=True, exist_ok=True)


def record(kind: str, **data) -> None:  # noqa: ANN003
    with DETAIL_LOG.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps({"kind": kind, **data}, ensure_ascii=False) + "\n")


# --- шум в сыром выводе test_spec и что от него осталось
_orig_strip = ex.strip_warning_noise


def spy_strip(text: str) -> str:  # noqa: ANN001
    cleaned = _orig_strip(text)
    raw_has = "DeprecationWarning" in text
    cleaned_has = "DeprecationWarning" in cleaned
    signal = [
        line.strip() for line in cleaned.splitlines()
        if line.strip().startswith(("FAILED ", "ERROR ", "E "))
    ]
    record(
        "strip",
        raw_len=len(text),
        raw_deprecation=raw_has,
        cleaned_len=len(cleaned),
        cleaned_deprecation=cleaned_has,
        signals=len(signal),
        signals_head=signal[:6],
    )
    if raw_has or signal:
        print(
            f"STRIP: сырой вывод {len(text)} симв. (DeprecationWarning={raw_has}) -> "
            f"{len(cleaned)} симв. (DeprecationWarning={cleaned_has}), "
            f"сигнальных строк {len(signal)}",
            flush=True,
        )
    return cleaned


ex.strip_warning_noise = spy_strip

# --- что попало в текст ошибки задачи
_orig_verify = TaskExecutor._verify_written


def spy_verify(self, task, baseline):  # noqa: ANN001, ANN002
    failure, notes = _orig_verify(self, task, baseline)
    if failure:
        body = {
            "task": task.task_id,
            "len": len(failure),
            "has_deprecation": "DeprecationWarning" in failure,
            "has_warning_section": "warnings summary" in failure,
            "has_failed_lines": "FAILED " in failure,
            "has_e_lines": "\nE " in failure,
            "head": failure[:1500],
        }
        record("failure", **body)
        print(
            f"FAILURE {task.task_id}: len={len(failure)} "
            f"DeprecationWarning={body['has_deprecation']} "
            f"FAILED={body['has_failed_lines']} E-строки={body['has_e_lines']}",
            flush=True,
        )
        print("---- текст ошибки ----\n" + failure[:1500] + "\n----------------------", flush=True)
    return failure, notes


TaskExecutor._verify_written = spy_verify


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
        "tasks": dict(Counter((v or {}).get("status") for v in runs.values())),
        "quality_score": (state.get("quality_score") or {}).get("score"),
        "gates": state.get("pending_gate_id") or state.get("escalation_gate_id") or "",
        "checks_run": len(report.get("checks_run") or []),
        "findings_titles": [
            f"{f.get('severity')}: {f.get('title')}" for f in findings[:12]
        ],
    }


def t8_error_log(state: dict) -> str:
    runs = (state.get("project_state") or {}).get("tasks") or {}
    return str((runs.get("T8") or {}).get("error_log") or "")


def main() -> None:
    graph = create_factory_graph()
    before_state = graph.get_state(THREAD)
    print(f"=== ПОТОК {THREAD} ДО resume (t={time.time() - T0:.1f}s) ===")
    print(json.dumps(snapshot(before_state), ensure_ascii=False, indent=2))
    cost0, req0 = spend(THREAD)

    print(f"\n=== resume (t={time.time() - T0:.1f}s) ===", flush=True)
    out = graph.run(THREAD)

    cost1, req1 = spend(THREAD)
    print(f"\n=== ПОТОК {THREAD} ПОСЛЕ resume (t={time.time() - T0:.1f}s) ===")
    print(json.dumps(snapshot(out), ensure_ascii=False, indent=2))
    print(
        f"\nSPEND: ${cost0:.4f}/{req0}req -> ${cost1:.4f}/{req1}req "
        f"(+${cost1 - cost0:.4f}, +{req1 - req0} запросов)"
    )
    print(f"ИТОГО время: {time.time() - T0:.1f} c")

    log = t8_error_log(out)
    print("\n=== T8 error_log (из state.json потока) ===")
    print(f"длина={len(log)} DeprecationWarning={'DeprecationWarning' in log} "
          f"FAILED={'FAILED ' in log}")
    print(log[:1500])

    gates = out.get("pending_gate_id") or out.get("escalation_gate_id")
    if gates:
        print(f"ОТКРЫТЫЙ ГЕЙТ: {gates}")

    print("\n=== ЖУРНАЛ ЗОНДА (data/l40_probe/details.jsonl) ===")
    if DETAIL_LOG.is_file():
        print(DETAIL_LOG.read_text(encoding="utf-8")[:6000])


if __name__ == "__main__":
    main()
