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
import re
from collections.abc import Iterable
from datetime import UTC, datetime
from pathlib import Path
from uuid import uuid4

from factory.config import Settings
from factory.domain.gate import Gate, GateStatus, GateType, PermissionDenied
from factory.logging_setup import audit_json
from factory.services import gate_pilot

logger = logging.getLogger("factory.permissions")

# ---------------------------------------------------------------- реестр действий
# Действия, которые считаются "денежными" — требуют гейта SPEND_APPROVAL.
# База явная; расширение без правки кода — через env:
#   FACTORY_SPEND_ACTIONS_EXTRA="deploy_paid_postgres,pay_sms_gateway"
SPEND_ACTIONS = {
    "deploy_paid_hosting",
    "create_payment_entity",
    "purchase_paid_llm",
    "enable_paid_provider",
    "pay_invoice",
}

# Эвристика по имени действия (fail-closed): новая платная интеграция, которую
# забыли внести в реестр, всё равно будет заблокирована.
SPEND_ACTION_PATTERNS = (
    r"(^|_)(paid|pay|purchase|payment|billing|invoice|charge|subscribe|subscription"
    r"|spend|top_?up|buy)(_|$)",
)

# Действия, которые лишь читают/готовят черновик денежной операции. Тратами не
# являются — иначе эвристика заблокировала бы безобидное чтение счетов.
READONLY_ACTION_PREFIXES = (
    "read_", "list_", "get_", "show_", "display_", "draft_", "preview_",
    "quote_", "estimate_", "calculate_", "dry_run_",
)

# Публичные коммуникации (раздел 0в) — требуют гейта PUBLIC_COMMUNICATION.
PUBLIC_ACTION_PREFIXES = (
    "publish:", "publish_", "post_public_", "send_to_customer", "reply_customer", "dm_customer",
)

# Гейты, которые АВТО-ОДОБРЕНИЕ не имеет права пробивать: два обязательных гейта
# раздела 0 (деньги, публичные коммуникации), HOSTING_UPGRADE (платный хостинг)
# и DESIGN_APPROVAL (утверждение макета до разработки — раздел 3.2).
# IDEA_APPROVAL авто-одобрять допустимо (демо/тесты).
HUMAN_ONLY_GATES = frozenset({
    GateType.SPEND_APPROVAL,
    GateType.PUBLIC_COMMUNICATION,
    GateType.HOSTING_UPGRADE,
    GateType.DESIGN_APPROVAL,
    GateType.PRODUCT_CHANGE,
})

# ---------------------------------------------------------------------------
# L69: «доверенный профиль» быстрого старта.
# Идея и траты забега решаются заранее политикой владельца (он нажал «старт»),
# чтобы человек не сидел над каждым шагом. Публикация (раздел 0в) и всё, что
# меняет продукт или платит за хостинг, остаётся человеку — политика их не
# пробивает ни при каких настройках.
TRUSTED_AUTO_GATES = frozenset({
    GateType.IDEA_APPROVAL,
    GateType.SPEND_APPROVAL,
})
TRUSTED_ALWAYS_HUMAN = frozenset({
    GateType.PUBLIC_COMMUNICATION,
    GateType.HOSTING_UPGRADE,
    GateType.DESIGN_APPROVAL,
    GateType.PRODUCT_CHANGE,
    GateType.KILL_CONTINUE,
    GateType.HUMAN_ESCALATION,
})
TRUSTED_DECIDED_BY = "trusted_policy (quick start)"

# Политика «устаревший pending-гейт прошлого потока -> archive/» (L25).
# В data/real/gates копились pending-гейты давно закрытых проб: 5
# human_escalation неизвестных потоков и истёкший public_comm real3 — список
# решений владельца перестал читаться. human_escalation — не разрешение, а
# сигнал «нужен человек»: если ответа нет HUMAN_ESCALATION_TTL_DAYS, поток уже
# уехал вперёд, и такой гейт ничего не разблокирует. Настоящее разрешение
# (kill/публикация/трата) ждёт владельца дольше — порог STALE_PENDING_DAYS.
HUMAN_ESCALATION_TTL_DAYS = 2.0
STALE_PENDING_DAYS = 14.0

# Гейт-сирота: каталога проекта в workdir_root уже нет (проба удалена или
# переименована), поток никто не продолжит — решение по такому гейту ничего не
# разблокирует. Порог отделяет сироту от молодого гейта, созданного до первого
# коммита (каталог появляется на этапе pitch).
ORPHAN_GATE_DAYS = 2.0


def is_spend_action(action: str, extra: Iterable[str] = ()) -> bool:
    """Является ли действие тратой денег (явный реестр + эвристика по имени)."""
    if action in SPEND_ACTIONS:
        return True
    if action in set(extra):
        return True
    low = action.lower()
    if low.startswith(READONLY_ACTION_PREFIXES):
        return False
    return any(re.search(p, low) for p in SPEND_ACTION_PATTERNS)


def is_public_action(action: str) -> bool:
    """Публичная коммуникация с реальными клиентами (раздел 0в)."""
    return action.lower().startswith(PUBLIC_ACTION_PREFIXES)


class GateRegistry:
    """Хранилище гейтов + единственная точка enforcement protected-действий."""

    def __init__(self, settings: Settings):
        self._dir = settings.gates_dir
        self._dir.mkdir(parents=True, exist_ok=True)
        self._workdir_root = Path(settings.workdir_root)
        self.auto_approve = settings.auto_approve_gates
        # L69: доверенный профиль быстрого старта (idea/spend — политикой,
        # публикация и изменения продукта — всегда человеком).
        self.trusted = bool(getattr(settings, "trusted_gates", False))
        # L101: выборочный пилот — глобальный спек из настроек. Политика проекта
        # (`<gates_dir>/pilot/<проект>.json`) сильнее него и читается на каждом
        # гейте, поэтому «передать ИИ» можно в самом начале забега.
        self.pilot_default = str(getattr(settings, "gate_pilot", "") or "")
        self.default_timeout_hours = settings.default_gate_timeout_hours
        self._spend_extra = set(settings.extra_spend_actions())
        # Владелец записей этого реестра (L29). Изоляция арендаторов была
        # только файловой: каталоги разные, а запись не знала, чья она.
        self.tenant_id = (getattr(settings, "tenant_id", "") or "").strip().lower()
        # Страховка на случай, если объект настроек мутировали после валидации.
        if self.auto_approve and settings.env == "prod" and not settings.allow_auto_approve_in_prod:
            raise RuntimeError(
                "GateRegistry: auto_approve_gates=true при env=prod отключает human-in-the-loop "
                "(раздел 0). Уберите флаг или выставьте FACTORY_ALLOW_AUTO_APPROVE_IN_PROD=true."
            )

    # ------------------------------------------------------------------ CRUD

    def _path(self, gate_id: str) -> Path:
        return self._dir / f"{gate_id}.json"

    def save(self, gate: Gate) -> None:
        self._path(gate.gate_id).write_text(
            json.dumps(gate.model_dump(), indent=2, ensure_ascii=False), encoding="utf-8"
        )

    def _owned(self, gate: Gate) -> bool:
        """Принадлежит ли запись этому тенанту (пусто == пусто — single-tenant)."""
        return (gate.tenant_id or "") == self.tenant_id

    def _audit_foreign(self, gate: Gate, action: str) -> None:
        """Чужой гейт — не «не найден», а отказ с владельцем в аудите (L29)."""
        logger.warning(
            "Тенант %s: доступ к гейту %s (владелец %s) отклонён: %s",
            self.tenant_id or "<global>",
            gate.gate_id,
            gate.tenant_id or "<global>",
            action,
        )
        logger.info("AUDIT %s", audit_json(
            "tenant.access_denied",
            kind="gate",
            tenant=self.tenant_id or "",
            owner=gate.tenant_id or "",
            gate_id=gate.gate_id,
            action=action,
        ))

    def _read(self, gate_id: str) -> Gate | None:
        """Прочитать файл гейта без проверки владельца (нужно, чтобы отличить
        «чужой гейт» от «гейта нет»)."""
        p = self._path(gate_id)
        if not p.exists():
            return None
        return Gate.model_validate(json.loads(p.read_text(encoding="utf-8")))

    def load(self, gate_id: str) -> Gate | None:
        gate = self._read(gate_id)
        if gate is None:
            return None
        if not self._owned(gate):
            self._audit_foreign(gate, "load")
            return None
        return gate

    def list_gates(self, project_id: str | None = None,
        status: GateStatus | None = None) -> list[Gate]:
        out: list[Gate] = []
        denied = 0
        for p in sorted(self._dir.glob("*.json")):
            g = Gate.model_validate(json.loads(p.read_text(encoding="utf-8")))
            if not self._owned(g):
                denied += 1
                continue
            if project_id and g.project_id != project_id:
                continue
            if status and g.status != status:
                continue
            out.append(g)
        if denied:
            logger.info("AUDIT %s", audit_json(
                "tenant.access_denied",
                kind="gate_list",
                tenant=self.tenant_id or "",
                denied=denied,
            ))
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
        gate_id: str | None = None,
    ) -> Gate:
        """Создать новый гейт.

        При auto_approve (ТОЛЬКО dev/demo) гейт помечается APPROVED, НО не для
        HUMAN_ONLY_GATES: обязательные гейты раздела 0 (деньги, публичные
        коммуникации) и HOSTING_UPGRADE требуют реального решения владельца.
        """
        gate = Gate.create(
            gate_type=gate_type,
            project_id=project_id,
            description=description,
            context=context,
            unlocks=unlocks,
            timeout_hours=timeout_hours or self.default_timeout_hours,
            gate_id=gate_id,
            tenant_id=self.tenant_id,
        )
        # Страховка от коллизии ID: молчаливая перезапись чужого гейта уничтожила бы
        # аудит-трейл решения владельца.
        if self._path(gate.gate_id).exists():
            gate.gate_id = f"{gate.gate_id}-{uuid4().hex[:4]}"
        self._auto_approve(gate)
        self.save(gate)
        logger.info("Гейт создан: %s (%s) project=%s status=%s",
                    gate.gate_id, gate.gate_type.value, project_id, gate.status.value)
        logger.info(
            "AUDIT %s",
            audit_json(
                "gate.created",
                gate_id=gate.gate_id,
                type=gate.gate_type.value,
                project_id=project_id,
            ),
        )
        return gate

    def _apply_pilot(self, gate: Gate) -> bool:
        """L101: выборочный пилот — ИИ решает те гейты, что владелец ему отдал.

        Возвращает `True`, если гейт уже решён пилотом: остальным авто-одобрениям
        тогда делать нечего (иначе они перезаписали бы `decided_by`). Публичные
        коммуникации (раздел 0в) пилот не пробивает никогда — говорит «нельзя»
        и пишет причину в аудит.
        """
        side, reason = gate_pilot.decide(
            self._dir, gate.project_id, gate.gate_type, default=self.pilot_default,
        )
        if side == "blocked":
            logger.warning(
                "Пилот гейтов НЕ применён к %s (%s): %s",
                gate.gate_id, gate.gate_type.value, reason,
            )
            logger.info("AUDIT %s", audit_json(
                "gate.pilot_blocked",
                gate_id=gate.gate_id, type=gate.gate_type.value,
                project_id=gate.project_id, reason=reason,
            ))
            return False
        if side != "ai":
            return False
        try:
            gate.approve(decided_by=gate_pilot.PILOT_DECIDED_BY, comment=reason)
        except PermissionDenied as exc:  # гейт уже истёк — человеку, не пилоту
            logger.warning("Пилот не одобрил гейт %s: %s", gate.gate_id, exc)
            return False
        logger.info("AUDIT %s", audit_json(
            "gate.pilot_ai_approved",
            gate_id=gate.gate_id, type=gate.gate_type.value,
            project_id=gate.project_id, decided_by=gate_pilot.PILOT_DECIDED_BY,
            reason=reason,
        ))
        return True

    def _auto_approve(self, gate: Gate) -> None:
        """Авто-одобрение (ТОЛЬКО dev/demo) — обязательные гейты раздела 0 не пробивает."""
        # L101: выборочный пилот — владелец в начале забега сказал, что отдаёт ИИ.
        if self._apply_pilot(gate):
            return
        # L69: доверенный профиль быстрого старта. Решение принимает политика
        # владельца, поэтому оно попадает в аудит: кто и почему одобрил гейт.
        if (
            self.trusted
            and gate.gate_type in TRUSTED_AUTO_GATES
            and gate.gate_type not in TRUSTED_ALWAYS_HUMAN
        ):
            gate.approve(decided_by=TRUSTED_DECIDED_BY)
            logger.info(
                "AUDIT %s",
                audit_json(
                    "gate.trusted_auto_approved",
                    gate_id=gate.gate_id,
                    type=gate.gate_type.value,
                    project_id=gate.project_id,
                    decided_by=TRUSTED_DECIDED_BY,
                ),
            )
            return
        if not self.auto_approve:
            return
        if gate.gate_type not in HUMAN_ONLY_GATES:
            gate.approve(decided_by="auto_approve (dev/demo)")
            return
        logger.warning(
            "Авто-одобрение НЕ применено к гейту %s (%s): обязательный human-гейт раздела 0",
            gate.gate_id, gate.gate_type.value,
        )
        logger.info("AUDIT %s", audit_json(
            "gate.auto_approve_skipped",
            gate_id=gate.gate_id, type=gate.gate_type.value, reason="human_only_gate",
        ))

    def create_or_reopen(
        self,
        gate_type: GateType,
        project_id: str,
        description: str,
        context: dict | None = None,
        unlocks: list[str] | None = None,
        timeout_hours: int | None = None,
    ) -> Gate:
        """Эскалация владельцу: один гейт на (проект, тип) вместо файла на цикл.

        Инцидент real-10: 81 файл в data/real/gates, десятки из них — повторные
        HUMAN_ESCALATION одного проекта. Владелец не понимал, какое решение ещё
        актуально, а `factory gate list` тонул в дублях.

        * гейт ждёт решения -> тот же файл, обновляем причину и контекст;
        * гейт уже решён     -> переоткрываем (решение уходит в history);
        * гейта ещё нет      -> создаём как обычно.
        """
        timeout = timeout_hours or self.default_timeout_hours
        existing = [
            g for g in self.list_gates(project_id=project_id)
            if g.gate_type == gate_type
        ]
        if not existing:
            return self.create(
                gate_type=gate_type,
                project_id=project_id,
                description=description,
                context=context,
                unlocks=unlocks,
                timeout_hours=timeout,
            )
        gate = max(existing, key=lambda g: (g.escalations, g.created_at))
        if gate.status == GateStatus.PENDING:
            gate.description = description
            if context is not None:
                gate.context = context
            if unlocks:
                gate.unlocks = list(dict.fromkeys([*gate.unlocks, *unlocks]))
            self.save(gate)
            logger.info(
                "Гейт %s (%s) уже ждёт решения — переиспользую, новый файл не создаю",
                gate.gate_id, gate.gate_type.value,
            )
            return gate
        gate.reopen(description, context=context, unlocks=unlocks, timeout_hours=timeout)
        self._auto_approve(gate)
        self.save(gate)
        logger.info(
            "Гейт %s (%s) переоткрыт (эскалация #%d) — владелец решает заново",
            gate.gate_id, gate.gate_type.value, gate.escalations,
        )
        logger.info("AUDIT %s", audit_json(
            "gate.reopened",
            gate_id=gate.gate_id,
            type=gate.gate_type.value,
            project_id=project_id,
            escalations=gate.escalations,
        ))
        return gate

    # ------------------------------------------------------------------ compact

    @staticmethod
    def _canonical_key(gate: Gate) -> tuple:
        """Кого из дублей оставить главным: разрешение > решение > история.

        Последний элемент — `gate_id`: он уникален, поэтому выбор канонического
        гейта детерминирован даже для полностью одинаковых pending-дублей
        (иначе результат зависит от порядка обхода каталога).
        """
        approved = 1 if (gate.status == GateStatus.APPROVED and not gate.is_expired()) else 0
        decided = 1 if gate.decision is not None else 0
        return (approved, decided, gate.escalations, gate.created_at, gate.gate_id)

    def compact(self, project_id: str | None = None, dry_run: bool = False) -> dict:
        """Схлопнуть дубли гейтов: один файл на (проект, тип), остальные — в archive/.

        Инцидент real-10: до дедупа (L18/L20) каждый цикл создавал новый гейт — в
        data/real/gates накопилось 93 файла, из них 92 дубля. Новый код дублей не
        плодит, но старые надо убрать из рабочего каталога: иначе `factory gate
        list` тонет в них, а решения владельца теряются среди одинаковых описаний.

        Канонический гейт выбирается детерминированно (действующее APPROVED-разрешение
        важнее свежего pending — иначе владелец молча терял бы доступ). Решения
        дублей НЕ выбрасываются: их `decision` переносится в `history` канонического.
        Файлы дублей не удаляются, а переносятся в `<gates_dir>/archive/`, и каждая
        архивация пишется строкой в `archive/index.jsonl` (аудит-трейл).
        """
        groups: dict[tuple[str, str], list[Gate]] = {}
        for gate in self.list_gates(project_id=project_id):
            groups.setdefault((gate.project_id, gate.gate_type.value), []).append(gate)
        archive_dir = self._dir / "archive"
        archived: list[str] = []
        kept: list[str] = []
        merged = 0
        now = datetime.now(UTC)
        for _key, gates in sorted(groups.items()):
            gates.sort(key=self._canonical_key, reverse=True)
            canonical, duplicates = gates[0], gates[1:]
            kept.append(canonical.gate_id)
            if not duplicates:
                continue
            group_merged = False
            for dup in duplicates:
                if dup.decision is not None:
                    canonical.history = [*canonical.history, dup.decision]
                    merged += 1
                    group_merged = True
                archived.append(dup.gate_id)
                if dry_run:
                    continue
                source = self._path(dup.gate_id)
                if source.exists():
                    archive_dir.mkdir(parents=True, exist_ok=True)
                    source.replace(archive_dir / source.name)
                with (archive_dir / "index.jsonl").open("a", encoding="utf-8") as fh:
                    fh.write(json.dumps(
                        {
                            "archived_at": now.isoformat(),
                            "gate_id": dup.gate_id,
                            "type": dup.gate_type.value,
                            "project_id": dup.project_id,
                            "status": dup.status.value,
                            "kept_gate_id": canonical.gate_id,
                            "decision": dup.decision.decision if dup.decision else "",
                        },
                        ensure_ascii=False,
                    ) + "\n")
            if not dry_run and group_merged:
                self.save(canonical)
        if archived and not dry_run:
            logger.info("AUDIT %s", audit_json(
                "gate.compacted",
                kept=len(kept),
                archived=len(archived),
                decisions_merged=merged,
            ))
        return {
            "kept": len(kept),
            "archived": len(archived),
            "decisions_merged": merged,
            "kept_ids": kept,
            "archived_ids": archived,
            "dry_run": dry_run,
        }

    # ------------------------------------------------------------------ stale

    @staticmethod
    def _moment(value: str, fallback: datetime | None = None) -> datetime | None:
        """ISO-строка -> aware datetime (None, если строка пустая или битая)."""
        if not value:
            return fallback
        try:
            moment = datetime.fromisoformat(value)
        except (TypeError, ValueError):
            return fallback
        return moment if moment.tzinfo else moment.replace(tzinfo=UTC)

    def _project_exists(self, project_id: str) -> bool:
        """Есть ли каталог потока (если проверить не смогли — считаем, что жив)."""
        try:
            return (self._workdir_root / project_id).is_dir()
        except OSError:
            return True

    def stale_reason(
        self,
        gate: Gate,
        now: datetime | None = None,
        *,
        escalation_days: float = HUMAN_ESCALATION_TTL_DAYS,
        pending_days: float = STALE_PENDING_DAYS,
        orphan_days: float | None = ORPHAN_GATE_DAYS,
    ) -> str:
        """Почему pending-гейт уже не ждёт решения владельца ("" — актуален)."""
        if gate.status not in (GateStatus.PENDING, GateStatus.EXPIRED):
            return ""
        moment = now or datetime.now(UTC)
        expires_at = self._moment(gate.expires_at)
        if gate.status is GateStatus.EXPIRED or (expires_at and moment > expires_at):
            return "истёк срок ответа"
        created = self._moment(gate.created_at, fallback=moment) or moment
        age = (moment - created).total_seconds() / 86400
        if (
            orphan_days is not None
            and age > orphan_days
            and not self._project_exists(gate.project_id)
        ):
            return f"поток не найден (нет каталога проекта), висит {age:.0f} дн."
        if gate.gate_type is GateType.HUMAN_ESCALATION and age > escalation_days:
            return f"эскалация ждёт {age:.0f} дн. > {escalation_days:.0f}"
        if age > pending_days:
            return f"ждёт решения {age:.0f} дн. > {pending_days:.0f}"
        return ""

    def archive_stale(
        self,
        project_id: str | None = None,
        dry_run: bool = False,
        *,
        now: datetime | None = None,
        escalation_days: float = HUMAN_ESCALATION_TTL_DAYS,
        pending_days: float = STALE_PENDING_DAYS,
        orphan_days: float | None = ORPHAN_GATE_DAYS,
    ) -> dict:
        """Перенести в archive/ pending-гейты, которые уже не ждут (L25).

        Ничего не удаляется: файл уезжает в `<gates_dir>/archive/`, причина
        пишется в `archive/index.jsonl`, факт — в аудит (`gate.stale_archived`).
        Права это не расширяет: гейт и так pending (действие заблокировано).
        Если поток вернётся к тому же вопросу, `create_or_reopen` создаст
        эскалацию заново.
        """
        moment = now or datetime.now(UTC)
        archive_dir = self._dir / "archive"
        archived: list[str] = []
        reasons: dict[str, str] = {}
        kept: list[str] = []
        for gate in self.list_gates(project_id=project_id):
            reason = self.stale_reason(
                gate, moment, escalation_days=escalation_days,
                pending_days=pending_days, orphan_days=orphan_days,
            )
            if not reason:
                kept.append(gate.gate_id)
                continue
            archived.append(gate.gate_id)
            reasons[gate.gate_id] = reason
            if dry_run:
                continue
            source = self._path(gate.gate_id)
            if source.exists():
                archive_dir.mkdir(parents=True, exist_ok=True)
                source.replace(archive_dir / source.name)
            with (archive_dir / "index.jsonl").open("a", encoding="utf-8") as fh:
                fh.write(json.dumps(
                    {
                        "archived_at": moment.isoformat(),
                        "gate_id": gate.gate_id,
                        "type": gate.gate_type.value,
                        "project_id": gate.project_id,
                        "status": gate.status.value,
                        "reason": reason,
                    },
                    ensure_ascii=False,
                ) + "\n")
        if archived and not dry_run:
            logger.info("AUDIT %s", audit_json(
                "gate.stale_archived", archived=len(archived), kept=len(kept),
            ))
        return {
            "kept": len(kept),
            "archived": len(archived),
            "kept_ids": kept,
            "archived_ids": archived,
            "reasons": reasons,
            "dry_run": dry_run,
        }

    # ------------------------------------------------------------------ decide

    def decide(
        self,
        gate_id: str,
        approved: bool,
        decided_by: str = "owner",
        comment: str = "",
    ) -> Gate:
        gate = self._read(gate_id)
        if not gate:
            raise KeyError(f"Гейт {gate_id} не найден")
        if not self._owned(gate):
            self._audit_foreign(gate, "decide")
            raise PermissionDenied(
                f"Гейт {gate_id} принадлежит другому тенанту "
                f"({gate.tenant_id or '<global>'}) — решение запрещено"
            )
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

        Агент вызывает require(gate, action) перед действием. Проверяется
        трёхчастная гарантия:
          1) класс действия соответствует типу гейта (нельзя разблокировать
             трату одобренным гейтом идеи);
          2) гейт APPROVED и не истёк;
          3) действие входит в gate.unlocks.
        Нарушение любого пункта — PermissionDenied (не молчаливый пропуск).
        """
        if not self._owned(gate):
            self._audit_foreign(gate, f"require:{action}")
            raise PermissionDenied(
                f"Гейт {gate.gate_id} принадлежит другому тенанту "
                f"({gate.tenant_id or '<global>'}) — действие '{action}' запрещено"
            )
        self._ensure_gate_type_matches(gate, action)
        gate.ensure_approved(action)  # статус/срок + проверка unlocks
        logger.info("AUDIT %s", audit_json("gate.allowed", gate_id=gate.gate_id,
                                           action=action, type=gate.gate_type.value))

    def _ensure_gate_type_matches(self, gate: Gate, action: str) -> None:
        """Класс действия обязан соответствовать типу гейта (раздел 0).

        Закрывает обход «взяли любой одобренный гейт и добавили действие в unlocks»:
        денежное действие требует SPEND_APPROVAL, публикация — PUBLIC_COMMUNICATION.
        Проверка по эвристике имени + явному реестру, поэтому новые платные
        интеграции блокируются даже без регистрации в SPEND_ACTIONS.
        """
        if is_spend_action(action, self._spend_extra) and gate.gate_type != GateType.SPEND_APPROVAL:
            self._deny(gate, action, (
                f"Действие '{action}' распознано как денежное: требуется гейт SPEND_APPROVAL, "
                f"а передан гейт {gate.gate_type.value} ({gate.gate_id})"
            ))
        if is_public_action(action) and gate.gate_type != GateType.PUBLIC_COMMUNICATION:
            self._deny(gate, action, (
                f"Действие '{action}' — публичная коммуникация: "
                "требуется гейт PUBLIC_COMMUNICATION, "
                f"а передан гейт {gate.gate_type.value} ({gate.gate_id})"
            ))

    @staticmethod
    def _deny(gate: Gate, action: str, reason: str) -> None:
        logger.error("PermissionDenied: %s", reason)
        logger.info("AUDIT %s", audit_json("gate.denied", gate_id=gate.gate_id,
                                           action=action, reason=reason))
        raise PermissionDenied(reason)

    def require_spend(self, action: str, gate: Gate | None = None) -> None:
        """Короткая форма для денежных действий (fail-closed).

        Неизвестное действие не считается безопасным: если это новая платная
        интеграция, её регистрируют в FACTORY_SPEND_ACTIONS_EXTRA, иначе вызов
        отклоняется — «забыли зарегистрировать» не превращается в разрешение.
        """
        if not is_spend_action(action, self._spend_extra):
            raise PermissionDenied(
                f"Действие '{action}' не распознано как денежное. Если это новая платная "
                'интеграция — зарегистрируйте её: FACTORY_SPEND_ACTIONS_EXTRA="action_a,action_b" '
                "(CSV) или добавьте в SPEND_ACTIONS (services/permissions.py)."
            )
        if gate is None:
            raise PermissionDenied(f"Действие '{action}' требует гейта SPEND_APPROVAL")
        self.require(gate, action)

    # ------------------------------------------------------------------ auto

    def pending_for(self, project_id: str) -> list[Gate]:
        return self.list_gates(project_id=project_id, status=GateStatus.PENDING)
