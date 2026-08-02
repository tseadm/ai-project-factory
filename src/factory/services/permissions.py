"""GateRegistry — permission-система, реализующая human-in-the-loop на уровне кода.

Спецификация (раздел 0): без явного одобрения владельца система НЕ может
выполнить защищённое действие. Это не "договорённость" с агентами — любой
агент, который пытается выполнить protected-действие через require(), получает
PermissionError, пока соответствующий гейт не APPROVED.

Гейты хранятся на диске (data/gates/*.json) — это persisted checkpoint.
В multi-tenant версии хранилище переносится в БД с изоляцией по клиенту.
"""

from __future__ import annotations

import json
import logging
from pathlib import Path

from factory.config import Settings
from factory.domain.gate import Gate, GateStatus, GateType, PermissionDenied
from factory.logging_setup import audit_json

logger = logging.getLogger("factory.permissions")

# Действия, которые считаются "денежными" — требуют гейта SPEND_APPROVAL
SPEND_ACTIONS = {
    "deploy_paid_hosting",
    "create_payment_entity",
    "purchase_paid_llm",
    "enable_paid_provider",
    "pay_invoice",
}


class GateRegistry:
    """Хранилище гейтов + единственная точка enforcement protected-действий."""

    def __init__(self, settings: Settings):
        self._dir = settings.gates_dir
        self._dir.mkdir(parents=True, exist_ok=True)
        self.auto_approve = settings.auto_approve_gates
        self.default_timeout_hours = settings.default_gate_timeout_hours

    # ------------------------------------------------------------------ CRUD

    def _path(self, gate_id: str) -> Path:
        return self._dir / f"{gate_id}.json"

    def save(self, gate: Gate) -> None:
        self._path(gate.gate_id).write_text(
            json.dumps(gate.model_dump(), indent=2, ensure_ascii=False), encoding="utf-8"
        )

    def load(self, gate_id: str) -> Gate | None:
        p = self._path(gate_id)
        if not p.exists():
            return None
        return Gate.model_validate(json.loads(p.read_text(encoding="utf-8")))

    def list_gates(self, project_id: str | None = None, status: GateStatus | None = None) -> list[Gate]:
        out: list[Gate] = []
        for p in sorted(self._dir.glob("*.json")):
            g = Gate.model_validate(json.loads(p.read_text(encoding="utf-8")))
            if project_id and g.project_id != project_id:
                continue
            if status and g.status != status:
                continue
            out.append(g)
        return out

    # ------------------------------------------------------------------ create

    def create(
        self,
        gate_type: GateType,
        project_id: str,
        description: str,
        context: dict | None = None,
        unlocks: list[str] | None = None,
        timeout_hours: int | None = None,
    ) -> Gate:
        """Создать новый гейт. При auto_approve (ТОЛЬКО dev/demo) — сразу APPROVED."""
        gate = Gate.create(
            gate_type=gate_type,
            project_id=project_id,
            description=description,
            context=context,
            unlocks=unlocks,
            timeout_hours=timeout_hours or self.default_timeout_hours,
        )
        if self.auto_approve:
            gate.approve(decided_by="auto_approve (dev/demo)")
        self.save(gate)
        logger.info("Гейт создан: %s (%s) project=%s status=%s",
                    gate.gate_id, gate.gate_type.value, project_id, gate.status.value)
        logger.info("AUDIT %s", audit_json("gate.created", gate_id=gate.gate_id, type=gate.gate_type.value,
                                           project_id=project_id))
        return gate

    # ------------------------------------------------------------------ decide

    def decide(self, gate_id: str, approved: bool, decided_by: str = "owner", comment: str = "") -> Gate:
        gate = self.load(gate_id)
        if not gate:
            raise KeyError(f"Гейт {gate_id} не найден")
        if approved:
            gate.approve(decided_by=decided_by, comment=comment)
        else:
            gate.reject(decided_by=decided_by, comment=comment)
        self.save(gate)
        logger.info("AUDIT %s", audit_json("gate.decided", gate_id=gate_id,
                                           decision="approved" if approved else "rejected",
                                           decided_by=decided_by, comment=comment))
        return gate

    # ------------------------------------------------------------------ enforce

    def require(self, gate: Gate, action: str) -> None:
        """ЕДИНСТВЕННАЯ точка входа для protected-действий.

        Агент вызывает require(gate, action) перед действием. Если гейт не
        одобрен (или истёк) — PermissionDenied. Гарантия на уровне кода:
        ни один агент не может "обойти" проверку, т.к. все protected-действия
        проходят через здесь.
        """
        gate.ensure_approved(action)  # включает проверку unlocks

    def require_spend(self, action: str, gate: Gate | None = None) -> None:
        """Короткая форма для денежных действий."""
        if action not in SPEND_ACTIONS:
            raise PermissionDenied(f"Действие '{action}' не является известным spend-действием")
        if gate is None:
            raise PermissionDenied(f"Действие '{action}' требует гейта SPEND_APPROVAL")
        self.require(gate, action)

    # ------------------------------------------------------------------ auto

    def pending_for(self, project_id: str) -> list[Gate]:
        return self.list_gates(project_id=project_id, status=GateStatus.PENDING)
