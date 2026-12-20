"""Схлопывание дублей гейтов (L22).

Инцидент real-10: до дедупа (L18/L20) каждый цикл создавал новый гейт — в
data/real/gates накопилось 93 файла (92 дубля). `factory gate list` тонул в них,
а решения владельца терялись среди одинаковых описаний.
"""

from __future__ import annotations

import json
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


def _dup(reg: GateRegistry, gate_type: GateType, project_id: str = "p1", n: int = 1,
         unlocks: list[str] | None = None) -> list[str]:
    return [
        reg.create(
            gate_type=gate_type,
            project_id=project_id,
            description=f"эскалация #{i}",
            unlocks=unlocks,
        ).gate_id
        for i in range(n)
    ]


def _gate_files(tmp_path: Path) -> list[Path]:
    return sorted((tmp_path / "gates").glob("*.json"))


def test_duplicate_escalations_collapse_to_one_file(tmp_path):
    reg = _reg(tmp_path)
    _dup(reg, GateType.HUMAN_ESCALATION, n=4)

    report = reg.compact(project_id="p1")

    assert report["kept"] == 1
    assert report["archived"] == 3
    assert len(reg.list_gates(project_id="p1")) == 1
    assert len(_gate_files(tmp_path)) == 1
    archived = sorted((tmp_path / "gates" / "archive").glob("*.json"))
    assert len(archived) == 3
    index = (tmp_path / "gates" / "archive" / "index.jsonl").read_text(encoding="utf-8")
    assert len(index.strip().splitlines()) == 3


def test_compact_is_idempotent(tmp_path):
    reg = _reg(tmp_path)
    _dup(reg, GateType.KILL_CONTINUE, n=3)

    first = reg.compact()
    second = reg.compact()

    assert first["archived"] == 2
    assert second["archived"] == 0
    assert len(_gate_files(tmp_path)) == 1


def test_approved_gate_wins_over_newer_pending(tmp_path):
    """Действующее разрешение не должно исчезнуть из-за свежего pending-дубля."""
    reg = _reg(tmp_path)
    ids = _dup(reg, GateType.PUBLIC_COMMUNICATION, n=1, unlocks=["publish:telegram"])
    reg.decide(ids[0], approved=True, comment="можно публиковать")
    _dup(reg, GateType.PUBLIC_COMMUNICATION, n=2, unlocks=["publish:telegram"])

    report = reg.compact(project_id="p1")

    assert report["kept_ids"] == [ids[0]]
    survivor = reg.list_gates(project_id="p1")[0]
    assert survivor.status == GateStatus.APPROVED
    # Разрешение по-прежнему работает: публикация не заблокирована архивацией.
    reg.require(survivor, "publish:telegram")


def test_decisions_of_duplicates_are_merged_into_history(tmp_path):
    reg = _reg(tmp_path)
    ids = _dup(reg, GateType.KILL_CONTINUE, n=2)
    reg.decide(ids[0], approved=True, comment="продолжаем")
    reg.decide(ids[1], approved=False, comment="стоп")

    report = reg.compact(project_id="p1")

    assert report["decisions_merged"] == 1
    survivor = reg.list_gates(project_id="p1")[0]
    assert survivor.gate_id == ids[0]
    assert survivor.status == GateStatus.APPROVED
    assert [d.decision for d in survivor.history] == ["rejected"]
    assert survivor.history[0].comment == "стоп"


def test_dry_run_reports_but_changes_nothing(tmp_path):
    reg = _reg(tmp_path)
    _dup(reg, GateType.HUMAN_ESCALATION, n=4)

    report = reg.compact(project_id="p1", dry_run=True)

    # 4 одинаковых pending-гейта = 1 канонический + 3 в архив (но только на бумаге).
    assert report["archived"] == 3
    assert report["dry_run"] is True
    assert len(_gate_files(tmp_path)) == 4
    assert not (tmp_path / "gates" / "archive").exists()


def test_compact_does_not_mix_types_or_projects(tmp_path):
    reg = _reg(tmp_path)
    _dup(reg, GateType.HUMAN_ESCALATION, project_id="p1", n=2)
    _dup(reg, GateType.KILL_CONTINUE, project_id="p1", n=2)
    _dup(reg, GateType.HUMAN_ESCALATION, project_id="p2", n=2)

    total = reg.compact()

    assert total["kept"] == 3
    assert total["archived"] == 3
    assert len(_gate_files(tmp_path)) == 3

    only_p2 = reg.compact(project_id="p2")
    assert only_p2["archived"] == 0
    assert len(reg.list_gates(project_id="p1")) == 2


def test_create_or_reopen_still_works_after_compact(tmp_path):
    """После архивации дедуп продолжает переиспользовать единственный гейт."""
    reg = _reg(tmp_path)
    _dup(reg, GateType.HUMAN_ESCALATION, n=3)
    reg.compact(project_id="p1")

    gate = reg.create_or_reopen(
        gate_type=GateType.HUMAN_ESCALATION,
        project_id="p1",
        description="новая эскалация",
    )

    assert len(reg.list_gates(project_id="p1")) == 1
    assert gate.description == "новая эскалация"
    assert len(_gate_files(tmp_path)) == 1


def test_archived_gate_is_not_listed_and_keeps_payload(tmp_path):
    reg = _reg(tmp_path)
    ids = _dup(reg, GateType.IDEA_APPROVAL, n=2)

    report = reg.compact(project_id="p1")

    # Одинаковые pending-дубли неразличимы по смыслу, поэтому канонический
    # выбирается детерминированно по gate_id — проверяем ровно один архивный.
    kept, archived = report["kept_ids"], report["archived_ids"]
    assert len(kept) == 1
    assert archived == [i for i in ids if i != kept[0]]
    assert reg.load(archived[0]) is None
    payload = json.loads(
        (tmp_path / "gates" / "archive" / f"{archived[0]}.json").read_text(encoding="utf-8")
    )
    assert payload["gate_id"] == archived[0]
    assert payload["gate_type"] == GateType.IDEA_APPROVAL.value
