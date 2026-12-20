"""Гейты и permission-система.

Спецификация (раздел 0): система должна быть спроектирована как
human-in-the-loop на трёх ОБЯЗАТЕЛЬНЫХ гейтах:
  (а) одобрение идеи,
  (б) одобрение денежных/внешних интеграций,
  (в) одобрение публичных коммуникаций с реальными клиентами.

Это ограничение на уровне кода (permission-система), а не "договорённость"
с агентами. Ни один агент не может выполнить действие, требующее гейта,
не пройдя его.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from enum import StrEnum
from uuid import uuid4

from pydantic import Field, field_validator

from . import FactoryModel


class GateType(StrEnum):
    """Типы обязательных гейтов (раздел 0)."""

    IDEA_APPROVAL = "idea_approval"          # (а) одобрение идеи
    SPEND_APPROVAL = "spend_approval"        # (б) деньги / внешние интеграции
    PUBLIC_COMMUNICATION = "public_comm"     # (в) публичные коммуникации с клиентами
    # Дополнительные операционные гейты
    HOSTING_UPGRADE = "hosting_upgrade"      # перевод на платный хостинг (раздел 6.1)
    KILL_CONTINUE = "kill_continue"          # решение продолжить/остановить (раздел 8.3)
    HUMAN_ESCALATION = "human_escalation"    # эскалация по лимиту попыток QA (раздел 5.1)
    DESIGN_APPROVAL = "design_approval"      # утверждение макета до разработки (раздел 3.2)
    PRODUCT_CHANGE = "product_change"        # изменение продукта по фидбеку (Фаза 6B)


class GateStatus(StrEnum):
    PENDING = "pending"
    APPROVED = "approved"
    REJECTED = "rejected"
    EXPIRED = "expired"


class PermissionDenied(PermissionError):
    """Защищённое действие заблокировано гейтом.

    Единый тип ошибки для permission-системы: и Gate.ensure_approved, и
    GateRegistry.require бросают именно его. Класс живёт в domain, чтобы
    не было циклического импорта между domain.gate и services.permissions.
    """


class GateDecision(FactoryModel):
    """Решение владельца по гейту (аудит-трейл)."""

    gate_id: str
    decision: str  # "approved" | "rejected"
    decided_by: str = "owner"
    comment: str = ""
    decided_at: str = Field(default_factory=lambda: datetime.now(UTC).isoformat())


class Gate(FactoryModel):
    """Гейт — блокирующее решение человека.

    Агент не может выполнить protected-действие, пока gate.status != APPROVED.
    GateRegistry гарантирует это на уровне кода (см. services/permissions.py).
    """

    gate_id: str
    gate_type: GateType
    project_id: str
    description: str
    # Владелец записи (L29). Пусто — single-tenant (глобальные настройки).
    # Изоляция арендаторов была только файловой (каталоги), а сама запись не
    # знала, чья она: реестр другого тенанта читал и решал чужой гейт, если
    # каталоги пересекались. Теперь владелец — часть записи, и он проверяется.
    tenant_id: str = ""
    created_at: str = Field(default_factory=lambda: datetime.now(UTC).isoformat())
    expires_at: str = ""
    status: GateStatus = GateStatus.PENDING
    context: dict = Field(
        default_factory=dict,
        description="Данные, на основе которых владелец решает",
    )
    decision: GateDecision | None = None
    # Аудит повторных эскалаций (L18): гейт живёт один на (проект, тип),
    # поэтому прошлые решения владельца копятся здесь, а не в новых файлах.
    history: list[GateDecision] = Field(default_factory=list)
    escalations: int = Field(default=0, ge=0)
    # Действия, которые гейт разблокирует (имена protected-функций/нод)
    unlocks: list[str] = Field(default_factory=list)

    def is_approved(self) -> bool:
        return self.status == GateStatus.APPROVED

    def is_expired(self) -> bool:
        if not self.expires_at:
            return False
        exp = datetime.fromisoformat(self.expires_at)
        return datetime.now(UTC) > exp.astimezone(UTC)

    def approve(self, decided_by: str = "owner", comment: str = "") -> None:
        if self.is_expired():
            self.status = GateStatus.EXPIRED
            raise PermissionDenied(f"Гейт {self.gate_id} истёк")
        self.status = GateStatus.APPROVED
        self.decision = GateDecision(
            gate_id=self.gate_id,
            decision="approved",
            decided_by=decided_by,
            comment=comment,
        )

    def reject(self, decided_by: str = "owner", comment: str = "") -> None:
        if self.is_expired():
            self.status = GateStatus.EXPIRED
            raise PermissionDenied(f"Гейт {self.gate_id} истёк")
        self.status = GateStatus.REJECTED
        self.decision = GateDecision(
            gate_id=self.gate_id,
            decision="rejected",
            decided_by=decided_by,
            comment=comment,
        )

    def reopen(
        self,
        description: str,
        context: dict | None = None,
        unlocks: list[str] | None = None,
        timeout_hours: int = 72,
    ) -> None:
        """Переоткрыть решённый гейт под новую эскалацию (дедуп, L18).

        Инцидент real-10: каждый цикл верификации после провала создавал
        владельцу НОВЫЙ HUMAN_ESCALATION — 81 файл в data/real/gates, и понять,
        какое решение ещё актуально, было нельзя. Гейт один на (проект, тип):
        прошлое решение уходит в `history`, `escalations` показывает, сколько
        раз поток возвращался к владельцу.
        """
        if self.decision is not None:
            self.history = [*self.history, self.decision]
        now = datetime.now(UTC)
        self.decision = None
        self.status = GateStatus.PENDING
        self.description = description
        if context is not None:
            self.context = context
        if unlocks:
            self.unlocks = list(dict.fromkeys([*self.unlocks, *unlocks]))
        self.escalations = self.escalations + 1
        self.created_at = now.isoformat()
        if self.expires_at:
            self.expires_at = (now + timedelta(hours=timeout_hours)).isoformat()

    def ensure_approved(self, action: str) -> None:
        """Вызывается перед protected-действием. Гарантия на уровне кода.

        Проверяет:
          1) публичные действия требуют гейта PUBLIC_COMMUNICATION (раздел 0в);
          2) статус гейта (APPROVED и не истёк);
          3) действие входит в unlocks.

        Внимание: денежные действия ДОПОЛНИТЕЛЬНО проверяются в
        GateRegistry.require() — вызывать protected-действия следует через
        реестр, а не напрямую (иначе теряется сверка типа гейта для трат).
        """
        if action.startswith("publish:") and self.gate_type != GateType.PUBLIC_COMMUNICATION:
            raise PermissionDenied(
                f"Действие '{action}' — публичная коммуникация: требуется гейт "
                f"PUBLIC_COMMUNICATION, а передан гейт {self.gate_type.value} ({self.gate_id})"
            )
        if self.is_expired():
            self.status = GateStatus.EXPIRED
        if self.status != GateStatus.APPROVED:
            raise PermissionDenied(
                f"Действие '{action}' заблокировано: гейт {self.gate_id} "
                f"({self.gate_type.value}) не одобрен владельцем"
            )
        if action not in self.unlocks:
            raise PermissionDenied(
                f"Действие '{action}' не входит в unlocks гейта {self.gate_id}: {self.unlocks}"
            )

    @field_validator("expires_at", mode="after")
    @classmethod
    def _normalize(cls, v: str) -> str:
        if not v:
            return ""
        return v

    @classmethod
    def create(
        cls,
        gate_type: GateType,
        project_id: str,
        description: str,
        context: dict | None = None,
        unlocks: list[str] | None = None,
        timeout_hours: int = 72,
        gate_id: str | None = None,
        tenant_id: str = "",
    ) -> Gate:
        now = datetime.now(UTC)
        # ID обязан быть уникальным: формат с точностью до секунды приводил к тому,
        # что два гейта одного проекта, созданные в одну секунду, перезаписывали
        # друг друга на диске (владелец мог решить не тот гейт).
        return cls(
            gate_id=gate_id or f"gate-{project_id[:8]}-{now.strftime('%H%M%S')}-{uuid4().hex[:6]}",
            gate_type=gate_type,
            project_id=project_id,
            description=description,
            tenant_id=tenant_id,
            context=context or {},
            unlocks=unlocks or [],
            created_at=now.isoformat(),
            expires_at=(now + timedelta(hours=timeout_hours)).isoformat(),
        )
