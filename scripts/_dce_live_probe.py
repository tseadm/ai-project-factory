"""Живой прогон приёмки макета (DCE) — ручной пробник, не тест.

Берёт макет из Design-агента в mock-режиме, собирает контракт/спеки нашим
сервисом и запускает настоящий `dce` (aidesign). Печатает вердикт по гейтам,
дефекты и замечания сборки — по этому выводу доводятся контракт и спека.

    python scripts/_dce_live_probe.py [каталог_прогона] [--mutate] [--rebaseline]

Сценарии, которые пробник умеет показать:

  * чистый каталог — эталон visual-diff снимается один раз;
  * повторный прогон — эталон берётся из прошлого прогона (в замечаниях это видно);
  * `--mutate` — меняем текст экрана: visual-diff сравнивает новую спеку со
    старым эталоном и показывает разницу (визуальная регрессия макета);
  * `--mutate --rebaseline` — принимаем изменение: эталон переснимается.

Бинарь берётся из `FACTORY_DCE_BIN`, иначе `dce` из PATH, иначе локальная
обёртка `scripts/dce.sh`.
"""

from __future__ import annotations

import argparse
import json
import os
import shutil
import sys
from pathlib import Path

os.environ.setdefault("FACTORY_ENV", "test")
os.environ.setdefault("FACTORY_LLM_BACKEND", "mock")
os.environ.setdefault("FACTORY_AUTO_APPROVE_GATES", "true")

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "src"))

from factory.agents.designer import DesignAgent, default_tokens  # noqa: E402
from factory.config import Settings  # noqa: E402
from factory.domain.idea import Idea, RevenueEstimate  # noqa: E402
from factory.llm import LLMClient  # noqa: E402
from factory.services.design_contract import DceRunner  # noqa: E402


def _binary() -> str:
    """Чем запускать dce: явный путь, PATH, локальная обёртка."""
    explicit = os.environ.get("FACTORY_DCE_BIN", "").strip()
    if explicit and (Path(explicit).exists() or shutil.which(explicit)):
        return explicit
    if shutil.which("dce"):
        return "dce"
    return str(ROOT / "scripts" / "dce.sh")


def _mutate(spec) -> None:
    """Поменять текст первого экрана: visual-diff обязан это заметить."""
    for screen in spec.screens:
        for child in screen.children:
            if child.type == "TEXT":
                child.text = f"{child.text} (правка макета)"
                return
        screen.name = f"{screen.name} (правка макета)"
        return


def main() -> int:
    parser = argparse.ArgumentParser(description="Живой прогон приёмки макета (DCE)")
    parser.add_argument("workdir", nargs="?", default="/tmp/dce-live")
    parser.add_argument("--mutate", action="store_true", help="Изменить макет после снятия эталона")
    parser.add_argument("--rebaseline", action="store_true", help="Переснять эталон visual-diff")
    args = parser.parse_args()

    workdir = Path(args.workdir)
    workdir.mkdir(parents=True, exist_ok=True)

    settings = Settings()
    llm = LLMClient(settings)
    idea = Idea(
        title="Трекер тренировок",
        description="Планировщик беговых тренировок с AI-ассистентом",
        target_market="бегуны-любители",
        revenue_estimate_monthly_usd=RevenueEstimate(low=200.0, mid=900.0, high=2500.0),
        effort_estimate_days=14,
        competition_score=0.5,
        confidence=0.6,
    )
    spec = DesignAgent(llm, workdir=workdir).design(idea)
    if not spec.tokens:
        spec.tokens = default_tokens()
    if args.mutate:
        _mutate(spec)
    print(f"макет: экранов={len(spec.screens)} токенов={len(spec.tokens)} mutate={args.mutate}")

    binary = _binary()
    print(f"dce: {binary}   rebaseline={args.rebaseline}")
    runner = DceRunner(
        binary=binary,
        widths="320,768",
        timeout_seconds=300,
        rebaseline=args.rebaseline,
    )
    report = runner.run(workdir, spec, project_id="live-probe")
    print(f"\nвердикт: {report.verdict}  ({report.summary_line()})")
    if report.reason:
        print(f"причина: {report.reason}")
    for gate in report.gates:
        print(f"  [{gate.status:5}] {gate.gate} {gate.screen} blame={gate.blame or '-'}")
        for defect in gate.defects[:6]:
            print(f"          {defect.pointer} — {defect.message[:160]}")
    for state in report.states:
        print(f"  state {state.state_id} [{state.status}] source={state.source or '-'} "
              f"blame={state.blame or '-'}")
        for defect in state.defects[:3]:
            print(f"          {defect.pointer} — {defect.message[:160]}")
    if report.build_issues:
        print("замечания сборки:")
        for issue in report.build_issues[:10]:
            print(f"  - {issue[:200]}")
    print(f"\nотчёт: {report.report_path}")
    print(f"хеш контракта: {report.contract_hash}  ({report.duration_ms} ms)")

    raw_path = Path(report.report_path)
    if raw_path.is_file():
        raw = json.loads(raw_path.read_text(encoding="utf-8"))
        out = workdir / "raw-report.json"
        out.write_text(json.dumps(raw, ensure_ascii=False, indent=2), encoding="utf-8")
        print(f"сырой отчёт: {out}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
