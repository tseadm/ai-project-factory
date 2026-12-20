"""Политика «устаревший pending-гейт прошлого потока -> archive/» (L25).

Инцидент real-10: в data/real/gates висели 10 pending-гейтов, из них 5 —
human_escalation неизвестных потоков (ноябрь) и истёкший public_comm real3.
Список решений владельца перестал читаться: актуальные real-10 терялись среди
мусора прошлых проб.
"""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from pathlib import Path

from factory.config import Settings
from factory.domain.gate import GateStatus, GateType
from factory.services.permissions import GateRegistry


def _settings(tmp_path: Path) -> Settings:
    settings = Settings(
        env="test",
        llm_backend="mock",
        gates_dir=str(tmp_path / "gates"),
        workdir_root=str(tmp_path / "projects"),
        checkpoint_db_path=str(tmp_path / "ckpt.sqlite3"),
    )
    settings.ensure_dirs()
    return settings


def _reg(tmp_path: Path) -> GateRegistry:
    return GateRegistry(_settings(tmp_path))


def _gate(
    reg: GateRegistry,
    gate_type: GateType,
    project_id: str = "old-flow",
    *,
    created_days_ago: float = 0.0,
    expires_in_days: float | None = 3.0,
    project_dir: bool = True,
) -> str:
    if project_dir:
        # Каталог потока: иначе гейт считался бы сиротой (см. ORPHAN_GATE_DAYS).
        (reg._workdir_root / project_id).mkdir(parents=True, exist_ok=True)
    gate = reg.create(
        gate_type=gate_type, project_id=project_id, description="эскалация",
        unlocks=["publish:telegram"] if gate_type is GateType.PUBLIC_COMMUNICATION else None,
    )
    now = datetime.now(UTC)
    gate.created_at = (now - timedelta(days=created_days_ago)).isoformat()
    if expires_in_days is None:
        gate.expires_at = ""
    else:
        gate.expires_at = (now + timedelta(days=expires_in_days)).isoformat()
    reg.save(gate)
    return gate.gate_id


def _gate_files(tmp_path: Path) -> list[Path]:
    return sorted((tmp_path / "gates").glob("*.json"))


def _index_lines(tmp_path: Path) -> list[dict]:
    path = tmp_path / "gates" / "archive" / "index.jsonl"
    if not path.exists():
        return []
    return [json.loads(ln) for ln in path.read_text(encoding="utf-8").splitlines() if ln.strip()]


def test_expired_pending_gate_is_archived(tmp_path):
    reg = _reg(tmp_path)
    gate_id = _gate(reg, GateType.PUBLIC_COMMUNICATION, expires_in_days=-1)

    report = reg.archive_stale()

    assert report["archived_ids"] == [gate_id]
    assert "истёк" in report["reasons"][gate_id]
    assert reg.list_gates() == []
    assert _gate_files(tmp_path) == []
    assert len(list((tmp_path / "gates" / "archive").glob("*.json"))) == 1


def test_expired_status_gate_is_archived(tmp_path):
    """Гейт, помеченный EXPIRED при попытке решения, тоже мусор в списке."""
    reg = _reg(tmp_path)
    gate_id = _gate(reg, GateType.SPEND_APPROVAL, expires_in_days=-1)
    gate = reg.load(gate_id)
    gate.status = GateStatus.EXPIRED
    reg.save(gate)

    report = reg.archive_stale()

    assert report["archived_ids"] == [gate_id]


def test_old_human_escalation_is_archived_by_ttl(tmp_path):
    """Эскалация — сигнал, а не разрешение: через 2 дня она уже не актуальна."""
    reg = _reg(tmp_path)
    gate_id = _gate(reg, GateType.HUMAN_ESCALATION, created_days_ago=5, expires_in_days=10)

    report = reg.archive_stale()

    assert report["archived_ids"] == [gate_id]
    assert "эскалация ждёт" in report["reasons"][gate_id]


def test_fresh_human_escalation_is_kept(tmp_path):
    reg = _reg(tmp_path)
    gate_id = _gate(reg, GateType.HUMAN_ESCALATION, created_days_ago=1, expires_in_days=2)

    report = reg.archive_stale()

    assert report["archived_ids"] == []
    assert report["kept_ids"] == [gate_id]
    assert reg.load(gate_id) is not None


def test_recent_permission_gate_is_kept(tmp_path):
    """Разрешение (kill/публикация) ждёт владельца долго — его не архивируем."""
    reg = _reg(tmp_path)
    gate_id = _gate(reg, GateType.KILL_CONTINUE, created_days_ago=3, expires_in_days=3)

    report = reg.archive_stale()

    assert report["archived_ids"] == []
    assert report["kept_ids"] == [gate_id]


def test_very_old_pending_gate_is_archived_by_age(tmp_path):
    reg = _reg(tmp_path)
    gate_id = _gate(reg, GateType.KILL_CONTINUE, created_days_ago=20, expires_in_days=30)

    report = reg.archive_stale()

    assert report["archived_ids"] == [gate_id]
    assert "ждёт решения" in report["reasons"][gate_id]


def test_decided_gates_are_never_archived(tmp_path):
    """История решений владельца — это аудит, её не трогаем даже через год."""
    reg = _reg(tmp_path)
    approved = _gate(reg, GateType.KILL_CONTINUE, created_days_ago=365, expires_in_days=30)
    reg.decide(approved, approved=True, decided_by="owner")
    rejected = _gate(reg, GateType.PUBLIC_COMMUNICATION, created_days_ago=365, expires_in_days=30)
    reg.decide(rejected, approved=False, decided_by="owner")

    report = reg.archive_stale()

    assert report["archived_ids"] == []
    assert len(reg.list_gates()) == 2


def test_dry_run_reports_but_changes_nothing(tmp_path):
    reg = _reg(tmp_path)
    gate_id = _gate(reg, GateType.HUMAN_ESCALATION, created_days_ago=30, expires_in_days=10)

    report = reg.archive_stale(dry_run=True)

    assert report["dry_run"] is True
    assert report["archived_ids"] == [gate_id]
    assert len(_gate_files(tmp_path)) == 1
    assert _index_lines(tmp_path) == []


def test_prune_is_idempotent(tmp_path):
    reg = _reg(tmp_path)
    _gate(reg, GateType.HUMAN_ESCALATION, created_days_ago=30, expires_in_days=10)

    first = reg.archive_stale()
    second = reg.archive_stale()

    assert first["archived"] == 1
    assert second["archived"] == 0
    assert len(_index_lines(tmp_path)) == 1


def test_prune_respects_project_filter(tmp_path):
    reg = _reg(tmp_path)
    old = _gate(reg, GateType.HUMAN_ESCALATION, project_id="old-flow",
                created_days_ago=30, expires_in_days=10)
    alive = _gate(reg, GateType.HUMAN_ESCALATION, project_id="real-10",
                  created_days_ago=30, expires_in_days=10)

    report = reg.archive_stale(project_id="real-10")

    assert report["archived_ids"] == [alive]
    assert reg.load(old) is not None


def test_archive_index_records_reason(tmp_path):
    reg = _reg(tmp_path)
    gate_id = _gate(reg, GateType.PUBLIC_COMMUNICATION, project_id="real3",
                    created_days_ago=29, expires_in_days=-26)

    reg.archive_stale()

    lines = _index_lines(tmp_path)
    assert len(lines) == 1
    entry = lines[0]
    assert entry["gate_id"] == gate_id
    assert entry["project_id"] == "real3"
    assert entry["type"] == "public_comm"
    assert entry["reason"]
    assert entry["archived_at"]


def test_archived_gate_is_neither_listed_nor_loadable(tmp_path):
    reg = _reg(tmp_path)
    gate_id = _gate(reg, GateType.HUMAN_ESCALATION, created_days_ago=30, expires_in_days=10)

    reg.archive_stale()

    assert reg.list_gates() == []
    assert reg.load(gate_id) is None


def test_orphan_gate_of_vanished_flow_is_archived(tmp_path):
    """Потока нет в workdir_root — решение по его эскалации уже ничего не решает."""
    reg = _reg(tmp_path)
    gate_id = _gate(reg, GateType.HUMAN_ESCALATION, project_id="domain_trust_api_2026",
                    created_days_ago=2.5, expires_in_days=10, project_dir=False)

    report = reg.archive_stale()

    assert report["archived_ids"] == [gate_id]
    assert "поток не найден" in report["reasons"][gate_id]


def test_young_orphan_gate_is_kept(tmp_path):
    """Гейт создан до первого коммита (каталога ещё нет) — это не сирота."""
    reg = _reg(tmp_path)
    gate_id = _gate(reg, GateType.IDEA_APPROVAL, project_id="brand-new",
                    created_days_ago=0.5, expires_in_days=3, project_dir=False)

    report = reg.archive_stale()

    assert report["archived_ids"] == []
    assert report["kept_ids"] == [gate_id]


def test_orphan_rule_can_be_disabled(tmp_path):
    """Правило сирот отключаемо: без него свежий гейт без каталога живёт."""
    reg = _reg(tmp_path)
    gate_id = _gate(reg, GateType.KILL_CONTINUE, project_id="тихий-поток",
                    created_days_ago=3, expires_in_days=10, project_dir=False)

    off = reg.archive_stale(orphan_days=None)

    assert off["archived_ids"] == []
    assert reg.load(gate_id) is not None  # правило выключено — гейт на месте

    on = reg.archive_stale()

    assert on["archived_ids"] == [gate_id]
    assert "поток не найден" in on["reasons"][gate_id]


def test_custom_thresholds_are_honoured(tmp_path):
    reg = _reg(tmp_path)
    gate_id = _gate(reg, GateType.KILL_CONTINUE, created_days_ago=10, expires_in_days=30)

    assert reg.archive_stale(escalation_days=2, pending_days=14)["archived_ids"] == []
    assert reg.archive_stale(pending_days=7)["archived_ids"] == [gate_id]
