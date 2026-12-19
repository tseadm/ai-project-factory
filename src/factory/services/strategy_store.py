"""Хранилище стратегии (Фаза 6C).

Каждый цикл пересчёта сохраняет снимок:
  * `strategy.json` — последняя стратегия (для API/дашборда);
  * `strategy_history.jsonl` — история периодов (append-only).
"""

from __future__ import annotations

import logging
from pathlib import Path

from factory.domain.strategy import StrategyReport

logger = logging.getLogger("factory.services.strategy")


class StrategyStore:
    def __init__(self, workdir: str | Path):
        self.workdir = Path(workdir)
        self.latest_path = self.workdir / "strategy.json"
        self.history_path = self.workdir / "strategy_history.jsonl"

    def load(self) -> StrategyReport | None:
        if not self.latest_path.exists():
            return None
        try:
            return StrategyReport.model_validate_json(
                self.latest_path.read_text(encoding="utf-8")
            )
        except Exception as exc:  # noqa: BLE001 — битый файл не должен ронять поток
            logger.warning("strategy.json не прочитан: %s", exc)
            return None

    def history(self, limit: int = 50) -> list[StrategyReport]:
        if not self.history_path.exists():
            return []
        out: list[StrategyReport] = []
        for line in self.history_path.read_text(encoding="utf-8").splitlines()[-limit:]:
            line = line.strip()
            if not line:
                continue
            try:
                out.append(StrategyReport.model_validate_json(line))
            except Exception as exc:  # noqa: BLE001
                logger.warning("Битая запись strategy_history.jsonl: %s", exc)
        return out

    def save(self, report: StrategyReport) -> None:
        self.workdir.mkdir(parents=True, exist_ok=True)
        self.latest_path.write_text(report.model_dump_json(indent=2), encoding="utf-8")
        with self.history_path.open("a", encoding="utf-8") as fh:
            fh.write(report.model_dump_json() + "\n")
