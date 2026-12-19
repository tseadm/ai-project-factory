"""Приёмка макета детерминированными гейтами (Design Contract Enforcer).

Внешний слой приёмки (aidesign / `@design-contract-enforcer/*`) судит артефакт
десятью чистыми функциями-гейтами: `forbidden`, `contrast`, `spacing`, `type`,
`content`, `overflow`, `alignment`, `a11y`, `visual-diff`, `states`. Здесь
лежат только результаты этого прогона — данные, по которым фабрика выносит
вердикт. Ни один из этих вердиктов не приходит от LLM: `fail` — нарушение
контракта, `error` — проверка не состоялась (это НЕ зелёный).

Терминологическое разделение: «гейт» здесь — детерминированная проверка
интерфейса (DCE), а не гейт human-in-the-loop из `services/permissions.py`.
Решение человека по-прежнему живёт в `domain/gate.py` (`DESIGN_APPROVAL`).
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime

from pydantic import Field

from . import FactoryModel

DCE_GATE_IDS = (
    "forbidden",
    "contrast",
    "spacing",
    "type",
    "content",
    "overflow",
    "alignment",
    "a11y",
    "visual-diff",
    "states",
)

DCE_STATUSES = ("pass", "fail", "error")
# `skipped` — прогона не было (выключено флагом или нет бинаря dce):
# это не «зелёный» и не «красный», а отсутствие вердикта.
DCE_VERDICTS = ("pass", "fail", "error", "skipped")


class DceDefect(FactoryModel):
    """Одно нарушение контракта: JSON Pointer до узла + текст для человека."""

    pointer: str = Field(default="/", max_length=500)
    message: str = Field(default="", max_length=2000)


class DceGateResult(FactoryModel):
    """Вердикт одного гейта по одному экрану."""

    gate: str = Field(min_length=1, max_length=64)
    status: str = Field(default="error", pattern=r"^(pass|fail|error)$")
    defects: list[DceDefect] = Field(default_factory=list)
    # Чей это `error`: `author` — виновата спека, `harness` — эталон/измерение
    # или контракт. По этому признаку цикл понимает, есть ли автору что чинить.
    blame: str = Field(default="", pattern=r"^(|author|harness)$")
    screen: str = Field(default="", max_length=200)


class DceStateReport(FactoryModel):
    """Вердикт обязательного состояния экрана (empty/loading/error/риск…)."""

    state_id: str = Field(default="", max_length=80)
    source: str = Field(default="", max_length=20)
    status: str = Field(default="error", pattern=r"^(pass|fail|error)$")
    defects: list[DceDefect] = Field(default_factory=list)
    blame: str = Field(default="", pattern=r"^(|author|harness)$")


class DceReport(FactoryModel):
    """Итог приёмки макета: вердикт по гейтам, состояниям и артефактам."""

    report_id: str = Field(default_factory=lambda: f"dce-{uuid.uuid4().hex[:8]}")
    project_id: str = ""
    verdict: str = Field(default="skipped", pattern=r"^(pass|fail|error|skipped)$")
    gates: list[DceGateResult] = Field(default_factory=list)
    states: list[DceStateReport] = Field(default_factory=list)
    # Замечания сборки: спека не отрендерилась / сравнение с эталоном не снято.
    build_issues: list[str] = Field(default_factory=list)
    screens: list[str] = Field(default_factory=list)
    tool: str = "dce"
    exit_code: int = 0
    duration_ms: int = Field(default=0, ge=0)
    contract_hash: str = ""
    report_path: str = ""
    reason: str = Field(default="", max_length=2000)
    ran_at: str = Field(default_factory=lambda: datetime.now(UTC).isoformat())

    # ------------------------------------------------------------------

    def passed_gates(self) -> list[DceGateResult]:
        return [g for g in self.gates if g.status == "pass"]

    def blocking_gates(self) -> list[DceGateResult]:
        """`fail` и `error` одинаково блокируют: непроверенное не принимается."""
        return [g for g in self.gates if g.status in ("fail", "error")]

    def defect_count(self) -> int:
        return sum(len(g.defects) for g in self.blocking_gates())

    def conformance_pct(self) -> float:
        """Доля пройденных гейтов, 0–100. Детерминированная замена самоотчёту."""
        if not self.gates:
            return 0.0
        return round(len(self.passed_gates()) / len(self.gates) * 100.0, 1)

    def first_defects(self, limit: int = 5) -> list[DceGateResult]:
        return [g for g in self.blocking_gates() if g.defects][:limit]

    def has_verdict(self) -> bool:
        """Был ли прогон: `skipped` и `error` вердикта об интерфейсе не дают."""
        return self.verdict in ("pass", "fail")

    def summary_line(self) -> str:
        if self.verdict == "skipped":
            return f"приёмка макета пропущена: {self.reason or 'нет dce'}"
        if self.verdict == "error":
            return f"приёмка макета не состоялась: {self.reason or 'прогон не выполнен'}"
        return (
            f"гейтов пройдено {len(self.passed_gates())} из {len(self.gates)} "
            f"({self.conformance_pct():.0f}%), дефектов {self.defect_count()}"
        )
