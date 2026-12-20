"""Fail-closed enforcement гейтов: класс действия ↔ тип гейта и авто-одобрение.

Тесты закрывают две конкретные дыры:

1. **Незарегистрированная платная интеграция.** Раньше «денежность» действия
   определялась только явным набором `SPEND_ACTIONS`: новое действие вроде
   `deploy_paid_postgres` можно было разблокировать ЛЮБЫМ одобренным гейтом,
   добавив его в `unlocks` (например, гейтом идеи). Теперь класс действия
   выводится из имени (паттерны) + явного реестра, а тип гейта обязан совпадать.
2. **Авто-одобрение.** `FACTORY_AUTO_APPROVE_GATES=true` пробивало и денежные, и
   публичные гейты. Теперь обязательные human-гейты раздела 0
   (`SPEND_APPROVAL`, `PUBLIC_COMMUNICATION`) и `HOSTING_UPGRADE` авто-одобрению
   не подлежат, а при `FACTORY_ENV=prod` такой флаг вообще запрещён.
"""

from __future__ import annotations

import pytest
from pydantic import ValidationError

from factory.config import Settings
from factory.domain.gate import Gate, GateStatus, GateType, PermissionDenied
from factory.services.permissions import (
    HUMAN_ONLY_GATES,
    GateRegistry,
    is_public_action,
    is_spend_action,
)


def _settings(tmp_path, **overrides) -> Settings:
    base: dict = {
        "env": "test",
        "gates_dir": str(tmp_path / "gates"),
        "workdir_root": str(tmp_path / "projects"),
        "checkpoint_db_path": str(tmp_path / "ckpt.sqlite3"),
    }
    base.update(overrides)
    s = Settings(**base)
    s.ensure_dirs()
    return s


def _approved_gate(reg: GateRegistry, gate_type: GateType, action: str) -> Gate:
    """Создать гейт, разрешающий ровно одно действие, и одобрить его владельцем."""
    gate = reg.create(gate_type, "p1", "тестовый гейт", unlocks=[action])
    reg.decide(gate.gate_id, approved=True, decided_by="owner", comment="ок")
    loaded = reg.load(gate.gate_id)
    assert loaded is not None
    return loaded


class TestSpendActionHeuristics:
    """Распознавание денежных действий по имени — fail-closed по умолчанию."""

    @pytest.mark.parametrize(
        "action",
        [
            "deploy_paid_hosting",        # явный реестр
            "enable_paid_provider",       # явный реестр
            "deploy_paid_postgres",       # новая интеграция, забыли зарегистрировать
            "pay_sms_gateway",            # новая интеграция
            "purchase_domain_name",       # новая интеграция
            "renew_subscription",         # оплата подписки
            "charge_customer_card",       # платёж
            "top_up_balance",             # пополнение
        ],
    )
    def test_recognized_as_spend(self, action):
        assert is_spend_action(action) is True, f"{action} должен требовать SPEND_APPROVAL"

    @pytest.mark.parametrize(
        "action",
        [
            "deploy_free_hosting",
            "generate_landing_page",
            "read_invoice",               # только чтение
            "list_billing_history",       # только чтение
            "draft_payment_terms",        # черновик
            "estimate_monthly_cost",      # оценка
            "send_internal_digest",
        ],
    )
    def test_not_spend(self, action):
        assert is_spend_action(action) is False, f"{action} не является тратой"

    def test_extra_actions_from_settings(self):
        # Регистрация новой платной интеграции без правки кода.
        assert is_spend_action("activate_sms_gateway", extra=["activate_sms_gateway"]) is True
        assert is_spend_action("activate_sms_gateway") is False

    def test_public_action_detection(self):
        assert is_public_action("publish:linkedin") is True
        assert is_public_action("reply_customer_email") is True
        assert is_public_action("draft_linkedin_post") is False


class TestGateTypeEnforcement:
    """Одобренный гейт «не той» категории не разблокирует защищённое действие."""

    def test_unregistered_spend_blocked_by_idea_gate(self, tmp_path):
        """Новая платная интеграция не проходит через гейт IDEA_APPROVAL."""
        reg = GateRegistry(_settings(tmp_path))
        gate = _approved_gate(reg, GateType.IDEA_APPROVAL, "deploy_paid_postgres")
        with pytest.raises(PermissionDenied, match="SPEND_APPROVAL"):
            reg.require(gate, "deploy_paid_postgres")

    def test_registered_spend_allowed_by_spend_gate(self, tmp_path):
        reg = GateRegistry(_settings(tmp_path))
        gate = _approved_gate(reg, GateType.SPEND_APPROVAL, "deploy_paid_hosting")
        reg.require(gate, "deploy_paid_hosting")  # не должно упасть

    def test_public_action_blocked_by_idea_gate(self, tmp_path):
        reg = GateRegistry(_settings(tmp_path))
        gate = _approved_gate(reg, GateType.IDEA_APPROVAL, "publish:linkedin")
        with pytest.raises(PermissionDenied, match="PUBLIC_COMMUNICATION"):
            reg.require(gate, "publish:linkedin")

    def test_public_action_allowed_by_public_gate(self, tmp_path):
        reg = GateRegistry(_settings(tmp_path))
        gate = _approved_gate(reg, GateType.PUBLIC_COMMUNICATION, "publish:linkedin")
        reg.require(gate, "publish:linkedin")

    def test_domain_gate_blocks_publish_with_wrong_type(self):
        """growth.publish() вызывает ensure_approved напрямую — тип тоже проверяется."""
        gate = Gate.create(GateType.IDEA_APPROVAL, "p1", "Идея", unlocks=["publish:linkedin"])
        gate.approve(decided_by="owner")
        with pytest.raises(PermissionDenied, match="PUBLIC_COMMUNICATION"):
            gate.ensure_approved("publish:linkedin")

    def test_denied_action_is_audited(self, tmp_path, caplog):
        reg = GateRegistry(_settings(tmp_path))
        gate = _approved_gate(reg, GateType.IDEA_APPROVAL, "pay_sms_gateway")
        with caplog.at_level("INFO"):
            with pytest.raises(PermissionDenied):
                reg.require(gate, "pay_sms_gateway")
        assert "gate.denied" in caplog.text, "Отказ обязан попадать в аудит-лог"

    def test_extra_registered_action_passes(self, tmp_path):
        """Действие, зарегистрированное через FACTORY_SPEND_ACTIONS_EXTRA, проходит."""
        s = _settings(tmp_path, spend_actions_extra="activate_sms_gateway, legacy_flow")
        assert s.extra_spend_actions() == ["activate_sms_gateway", "legacy_flow"]
        reg = GateRegistry(s)
        gate = _approved_gate(reg, GateType.SPEND_APPROVAL, "activate_sms_gateway")
        reg.require_spend("activate_sms_gateway", gate)  # не должно упасть

    def test_unregistered_require_spend_denied(self, tmp_path):
        reg = GateRegistry(_settings(tmp_path))
        gate = _approved_gate(reg, GateType.SPEND_APPROVAL, "activate_sms_gateway")
        with pytest.raises(PermissionDenied, match="SPEND_ACTIONS_EXTRA"):
            reg.require_spend("activate_sms_gateway", gate)


class TestGateIdUniqueness:
    """Гейты одного проекта, созданные в одну секунду, не должны затирать друг друга."""

    def test_ids_are_unique_within_same_second(self, tmp_path):
        reg = GateRegistry(_settings(tmp_path))
        types = (GateType.IDEA_APPROVAL, GateType.SPEND_APPROVAL,
                 GateType.PUBLIC_COMMUNICATION, GateType.HOSTING_UPGRADE)
        gates = [reg.create(gt, "p1", "одновременные гейты", unlocks=["deploy_paid_hosting"])
                 for gt in types]

        ids = [g.gate_id for g in gates]
        assert len(set(ids)) == len(ids), f"ID гейтов должны быть уникальны: {ids}"

        # На диске сохранены все четыре гейта, а не только последний.
        assert len(reg.list_gates(project_id="p1")) == len(types)
        for gate in gates:
            assert reg.load(gate.gate_id) is not None

    def test_existing_file_is_not_overwritten(self, tmp_path):
        """Если ID уже занят — реестр выдаёт новый, а не перезаписывает файл."""
        reg = GateRegistry(_settings(tmp_path))
        first = reg.create(GateType.IDEA_APPROVAL, "p1", "первый")
        second = GateRegistry(_settings(tmp_path)).create(
            GateType.SPEND_APPROVAL, "p1", "второй", gate_id=first.gate_id
        )
        assert second.gate_id != first.gate_id
        assert reg.load(first.gate_id).gate_type == GateType.IDEA_APPROVAL


class TestAutoApproveSafety:
    """Авто-одобрение не должно пробивать обязательные human-гейты."""

    def test_human_only_gates_set(self):
        assert HUMAN_ONLY_GATES == {
            GateType.SPEND_APPROVAL,
            GateType.PUBLIC_COMMUNICATION,
            GateType.HOSTING_UPGRADE,
            GateType.DESIGN_APPROVAL,
            GateType.PRODUCT_CHANGE,
        }

    def test_auto_approve_skips_human_only_gates(self, tmp_path):
        s = _settings(tmp_path, auto_approve_gates=True)
        reg = GateRegistry(s)

        for gate_type in (GateType.SPEND_APPROVAL, GateType.PUBLIC_COMMUNICATION,
                          GateType.HOSTING_UPGRADE, GateType.PRODUCT_CHANGE):
            gate = reg.create(gate_type, "p1", "обязательный гейт", unlocks=["deploy_paid_hosting"])
            assert gate.status == GateStatus.PENDING, (
                f"{gate_type.value} не должен авто-одобряться"
            )

    def test_auto_approve_still_works_for_demo_gates(self, tmp_path):
        s = _settings(tmp_path, auto_approve_gates=True)
        reg = GateRegistry(s)
        idea = reg.create(GateType.IDEA_APPROVAL, "p1", "демо-прогон")
        assert idea.status == GateStatus.APPROVED
        assert idea.decision and idea.decision.decided_by.startswith("auto_approve")

    def test_auto_approve_forbidden_in_prod_settings(self, tmp_path):
        with pytest.raises(ValidationError, match="human-in-the-loop"):
            _settings(tmp_path, env="prod", auto_approve_gates=True)

    def test_auto_approve_allowed_in_prod_with_explicit_flag(self, tmp_path):
        s = _settings(tmp_path, env="prod", auto_approve_gates=True,
                      allow_auto_approve_in_prod=True)
        assert s.auto_approve_gates is True

    def test_registry_rejects_mutated_settings_in_prod(self, tmp_path):
        """Страховка: настройки мутировали после валидации — реестр откажется стартовать."""
        s = _settings(tmp_path, env="prod")
        s.auto_approve_gates = True
        with pytest.raises(RuntimeError, match="human-in-the-loop"):
            GateRegistry(s)


class TestEscalationDedup:
    """Один гейт эскалации на (проект, тип) вместо файла на каждый цикл (L18).

    Инцидент real-10: 81 файл в data/real/gates, десятки из них — повторные
    HUMAN_ESCALATION одного проекта. Владелец не мог понять, какое решение ещё
    актуально, а `factory gate list` тонул в дублях.
    """

    def test_pending_escalation_is_reused(self, tmp_path):
        reg = GateRegistry(_settings(tmp_path, auto_approve_gates=False))

        first = reg.create_or_reopen(GateType.HUMAN_ESCALATION, "p-esc", "верификация 1")
        second = reg.create_or_reopen(GateType.HUMAN_ESCALATION, "p-esc", "верификация 2")

        assert second.gate_id == first.gate_id, "второй файл гейта не создаётся"
        assert len(reg.list_gates(project_id="p-esc")) == 1
        assert second.status == GateStatus.PENDING
        assert second.description == "верификация 2", "причина обновляется на свежую"
        assert second.escalations == 0, "решения ещё не было — переоткрывать нечего"

    def test_decided_escalation_is_reopened_not_duplicated(self, tmp_path):
        reg = GateRegistry(_settings(tmp_path, auto_approve_gates=False))
        first = reg.create_or_reopen(GateType.HUMAN_ESCALATION, "p-esc", "верификация 1")
        reg.decide(first.gate_id, approved=True, decided_by="owner", comment="продолжаем")

        again = reg.create_or_reopen(GateType.HUMAN_ESCALATION, "p-esc", "верификация 2")

        assert again.gate_id == first.gate_id, "тот же файл, а не новый гейт"
        assert len(reg.list_gates(project_id="p-esc")) == 1
        assert again.status == GateStatus.PENDING, "владелец обязан решить заново"
        assert again.decision is None
        assert again.escalations == 1
        assert [d.decision for d in again.history] == ["approved"], "прошлое решение в аудите"
        assert again.description == "верификация 2"
        # Решение по переоткрытому гейту снова работает и не теряет историю.
        decided = reg.decide(again.gate_id, approved=True, decided_by="owner", comment="ещё раз")
        assert decided.is_approved()
        assert [d.decision for d in decided.history] == ["approved"]
        assert decided.decision is not None and decided.decision.comment == "ещё раз"

    def test_other_gate_types_stay_separate(self, tmp_path):
        reg = GateRegistry(_settings(tmp_path, auto_approve_gates=False))
        esc = reg.create_or_reopen(GateType.HUMAN_ESCALATION, "p-esc", "нужен человек")
        idea = reg.create_or_reopen(GateType.IDEA_APPROVAL, "p-esc", "идея")

        assert esc.gate_id != idea.gate_id, "дедуп только внутри типа гейта"
        assert len(reg.list_gates(project_id="p-esc")) == 2

    def test_reopen_does_not_grant_permission_by_itself(self, tmp_path):
        """Переоткрытие — не одобрение: protected-действие по-прежнему закрыто."""
        reg = GateRegistry(_settings(tmp_path, auto_approve_gates=False))
        gate = reg.create_or_reopen(
            GateType.HUMAN_ESCALATION, "p-esc", "верификация 1", unlocks=["manual_fix"],
        )
        reg.decide(gate.gate_id, approved=True, decided_by="owner")
        reopened = reg.create_or_reopen(GateType.HUMAN_ESCALATION, "p-esc", "верификация 2")

        with pytest.raises(PermissionDenied):
            reg.require(reopened, "manual_fix")
