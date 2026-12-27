"""Отчёт независимой верификации (этап VERIFICATION, раздел 5.3).

Второй агент-тестировщик (другая модель, не исполнитель) проверяет результат
разработки по трём осям:
  * functional — тесты/CI и acceptance criteria задач;
  * design     — соответствие макету (design conformance);
  * spec       — соответствие исходной идее и плану.

Вердикт детерминированно вычисляется из findings: любой critical/error ->
FAILED. LLM не может «объявить» успех при красных проверках.
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime

from pydantic import Field

from . import FactoryModel

VERDICTS = ("passed", "failed", "escalated")
SEVERITIES = ("info", "warning", "error", "critical")


class Finding(FactoryModel):
    """Одна проблема, найденная верификатором."""

    area: str = Field(default="functional", pattern=r"^(functional|design|spec)$")
    severity: str = Field(default="error", pattern=r"^(info|warning|error|critical)$")
    title: str = Field(min_length=1, max_length=200)
    detail: str = Field(default="", max_length=4000)
    task_id: str = ""
    file: str = ""


class VerificationReport(FactoryModel):
    """Итог независимой проверки проекта вторым агентом."""

    report_id: str = Field(default_factory=lambda: f"verify-{uuid.uuid4().hex[:8]}")
    project_id: str = ""
    verifier_model: str = ""
    executor_model: str = ""
    verdict: str = Field(default="failed", pattern=r"^(passed|failed|escalated)$")
    findings: list[Finding] = Field(default_factory=list)
    checks_run: list[str] = Field(default_factory=list)
    test_log: str = ""
    design_contract: dict | None = None
    # L94: браузерный визуальный цикл (скриншот → дифф → находка). Лежит рядом
    # с вердиктом DCE, чтобы «где разошлось» было видно в самом отчёте.
    browser_report: dict | None = None
    design_conformance_pct: float = Field(default=0.0, ge=0.0, le=100.0)
    attempts: int = Field(default=0, ge=0)
    created_at: str = Field(default_factory=lambda: datetime.now(UTC).isoformat())

    def blocking_findings(self) -> list[Finding]:
        return [f for f in self.findings if f.severity in ("error", "critical")]

    def compute_verdict(self) -> VerificationReport:
        """Детерминированный вердикт: LLM не решает, прошла ли проверка."""
        self.verdict = "failed" if self.blocking_findings() else "passed"
        return self
