"""L101: выборочный пилот гейтов — что решает ИИ, а что остаётся человеку.

Проверяем и пользу, и границы:

* **выбор владельца** — «всё ИИ», «ничего», поимённо `ai:…` / `human:…`, поздний
  кусок спека перекрывает ранний;
* **политика живёт по проекту** (`<gates_dir>/pilot/<проект>.json`), пилот одного
  забега не решает за соседний; глобальный спек из настроек — только запасной;
* **реестр гейтов** одобряет отданное ИИ с записью «кто решил», а неотданное
  оставляет человеку;
* **границы** — публичные коммуникации с клиентами (раздел 0в) пилот не пробивает
  никогда, небезопасный id проекта и опечатка в спеке отклоняются честно.
"""

from __future__ import annotations

import json
from contextlib import contextmanager
from pathlib import Path

import pytest

from factory.config import Settings
from factory.domain.gate import GateStatus, GateType
from factory.services import gate_pilot as gp
from factory.services.permissions import GateRegistry


def _settings(tmp_path: Path, **over) -> Settings:
    """Настройки прогона: свои каталоги гейтов и проектов, пилот выключен."""
    data: dict = {
        "env": "test",
        "gates_dir": str(tmp_path / "gates"),
        "workdir_root": str(tmp_path / "projects"),
        "checkpoint_db_path": str(tmp_path / "ckpt.sqlite3"),
    }
    data.update(over)
    s = Settings(**data)
    s.ensure_dirs()
    return s


# ---------------------------------------------------------------------------
# Спек пилота
# ---------------------------------------------------------------------------

class TestSpec:
    def test_all_hands_the_ai_every_gate_it_may_take(self):
        gates = gp.parse_spec("all")
        assert gates["idea_approval"] == "ai"
        assert gates["spend_approval"] == "ai"
        assert gates["design_approval"] == "ai"

    def test_public_communications_are_never_in_the_spec(self):
        assert "public_comm" not in gp.parse_spec("all")
        assert "public_comm" not in gp.parse_spec("ai:all")

    def test_none_and_empty_give_nothing_to_the_ai(self):
        assert gp.parse_spec("none") == {}
        assert gp.parse_spec("") == {}
        assert gp.parse_spec("   ") == {}

    def test_named_gates_go_to_the_side_asked_for(self):
        gates = gp.parse_spec("ai:idea_approval,design_approval;human:spend_approval")
        assert gates == {
            "idea_approval": "ai",
            "design_approval": "ai",
            "spend_approval": "human",
        }

    def test_a_later_piece_overrides_an_earlier_one(self):
        gates = gp.parse_spec("all;human:spend_approval")
        assert gates["spend_approval"] == "human"
        assert gates["idea_approval"] == "ai"

    @pytest.mark.parametrize(
        "spec", ["ai:ghost", "ai:", "кто:idea_approval", "просто текст", "ai"],
    )
    def test_a_bad_spec_is_refused_not_guessed(self, spec):
        if spec == "ai":
            assert gp.parse_spec(spec)  # «ai» — это то же, что «all»
            return
        with pytest.raises(ValueError):
            gp.parse_spec(spec)


# ---------------------------------------------------------------------------
# Файл политики
# ---------------------------------------------------------------------------

class TestPolicy:
    def test_the_policy_is_stored_under_the_project_file(self, tmp_path):
        gates_dir = tmp_path / "gates"
        panel = gp.set_policy(gates_dir, "p1", "ai:idea_approval")
        assert panel["ok"] is True
        assert panel["ai_gates"] == ["idea_approval"]
        assert panel["has_policy"] is True
        path = Path(panel["file"])
        assert path.exists() and path.name == "p1.json"
        assert path.parent.name == gp.SUB_DIR

    @pytest.mark.parametrize("bad", ["../evil", "a/b", "", "проект", ".."])
    def test_an_unsafe_project_id_is_refused(self, tmp_path, bad):
        panel = gp.set_policy(tmp_path / "gates", bad, "all")
        assert panel["ok"] is False
        assert "безопасный id" in panel["note"]

    def test_a_bad_spec_leaves_no_half_written_policy(self, tmp_path):
        gates_dir = tmp_path / "gates"
        panel = gp.set_policy(gates_dir, "p1", "ai:ghost")
        assert panel["ok"] is False
        assert "неизвестный гейт" in panel["note"]
        assert not (gates_dir / gp.SUB_DIR / "p1.json").exists()

    def test_the_map_form_is_accepted_too(self, tmp_path):
        panel = gp.set_policy(
            tmp_path / "gates", "p1", gates={"design_approval": "ai"},
        )
        assert panel["ok"] is True
        assert panel["ai_gates"] == ["design_approval"]

    def test_clearing_brings_every_gate_back_to_a_human(self, tmp_path):
        gates_dir = tmp_path / "gates"
        gp.set_policy(gates_dir, "p1", "all")
        cleared = gp.clear_policy(gates_dir, "p1")
        assert cleared["ok"] is True
        assert cleared["cleared"] is True
        assert cleared["ai_gates"] == []
        assert not (gates_dir / gp.SUB_DIR / "p1.json").exists()
        again = gp.clear_policy(gates_dir, "p1")
        assert again["cleared"] is False
        assert "не было" in again["note"]

    def test_a_broken_policy_file_is_honest_about_it(self, tmp_path):
        gates_dir = tmp_path / "gates"
        gp.set_policy(gates_dir, "p1", "all")
        (gates_dir / gp.SUB_DIR / "p1.json").write_text("{не json", encoding="utf-8")
        panel = gp.payload(gates_dir, "p1")
        assert panel["ai_gates"] == []
        assert "битый" in panel["source"]
        assert gp.decide(gates_dir, "p1", GateType.IDEA_APPROVAL)[0] == "human"

    def test_the_settings_spec_is_the_fallback_not_the_boss(self, tmp_path):
        gates_dir = tmp_path / "gates"
        fallback = gp.payload(gates_dir, "p1", default="all")
        assert fallback["ai_gates"], "глобальный спек должен работать без файла проекта"
        assert fallback["source"] == "настройки фабрики"
        gp.set_policy(gates_dir, "p1", "ai:idea_approval")
        own = gp.payload(gates_dir, "p1", default="all")
        assert own["ai_gates"] == ["idea_approval"]
        assert own["source"] == "файл проекта"

    def test_the_snapshot_splits_gates_between_the_sides(self, tmp_path):
        panel = gp.payload(tmp_path / "gates", "p1", default="all;human:spend_approval")
        assert panel["ai_gates"] and "spend_approval" not in panel["ai_gates"]
        assert "spend_approval" in panel["human_gates"]
        assert panel["always_human"] == ["public_comm"]
        assert gp.as_line(panel).startswith("пилот p1:")


# ---------------------------------------------------------------------------
# Решение
# ---------------------------------------------------------------------------

class TestDecision:
    def test_a_listed_gate_goes_to_the_ai(self, tmp_path):
        gates_dir = tmp_path / "gates"
        gp.set_policy(gates_dir, "p1", "ai:design_approval")
        side, reason = gp.decide(gates_dir, "p1", GateType.DESIGN_APPROVAL)
        assert side == "ai"
        assert "политика владельца" in reason

    def test_an_unlisted_gate_stays_with_a_human(self, tmp_path):
        gates_dir = tmp_path / "gates"
        gp.set_policy(gates_dir, "p1", "ai:design_approval")
        assert gp.decide(gates_dir, "p1", GateType.SPEND_APPROVAL)[0] == "human"

    def test_no_policy_means_every_gate_is_human(self, tmp_path):
        side, reason = gp.decide(tmp_path / "gates", "p1", GateType.IDEA_APPROVAL)
        assert side == "human"
        assert "не настроен" in reason

    def test_public_communications_are_never_given_to_the_ai(self, tmp_path):
        gates_dir = tmp_path / "gates"
        gp.set_policy(gates_dir, "p1", "all")
        side, reason = gp.decide(gates_dir, "p1", GateType.PUBLIC_COMMUNICATION)
        assert side == "blocked"
        assert "раздел 0в" in reason

    def test_another_project_policy_does_not_leak(self, tmp_path):
        gates_dir = tmp_path / "gates"
        gp.set_policy(gates_dir, "p1", "all")
        assert gp.decide(gates_dir, "p2", GateType.IDEA_APPROVAL)[0] == "human"


# ---------------------------------------------------------------------------
# Реестр гейтов
# ---------------------------------------------------------------------------

class TestRegistry:
    def test_the_ai_approves_what_the_owner_gave_it(self, tmp_path):
        s = _settings(tmp_path)
        reg = GateRegistry(s)
        gp.set_policy(s.gates_dir, "p1", "ai:idea_approval,design_approval")
        gate = reg.create(GateType.DESIGN_APPROVAL, "p1", "Утвердить макет")
        assert gate.status == GateStatus.APPROVED
        assert gate.decision is not None
        assert gate.decision.decided_by == gp.PILOT_DECIDED_BY
        assert "политика владельца" in gate.decision.comment
        assert reg.load(gate.gate_id).status == GateStatus.APPROVED

    def test_a_gate_left_to_a_human_stays_pending(self, tmp_path):
        s = _settings(tmp_path)
        reg = GateRegistry(s)
        gp.set_policy(s.gates_dir, "p1", "ai:idea_approval")
        gate = reg.create(GateType.SPEND_APPROVAL, "p1", "Траты", unlocks=["enable_paid_provider"])
        assert gate.status == GateStatus.PENDING
        assert gate.decision is None

    def test_a_public_post_is_never_approved_by_the_pilot(self, tmp_path):
        s = _settings(tmp_path)
        reg = GateRegistry(s)
        gp.set_policy(s.gates_dir, "p1", "all")
        gate = reg.create(GateType.PUBLIC_COMMUNICATION, "p1", "Пост в X")
        assert gate.status == GateStatus.PENDING
        assert gate.decision is None

    def test_without_a_policy_nothing_is_approved(self, tmp_path):
        reg = GateRegistry(_settings(tmp_path))
        gate = reg.create(GateType.IDEA_APPROVAL, "p1", "Одобрить идею")
        assert gate.status == GateStatus.PENDING

    def test_the_global_spec_works_from_settings(self, tmp_path):
        s = _settings(tmp_path, gate_pilot="ai:idea_approval")
        reg = GateRegistry(s)
        gate = reg.create(GateType.IDEA_APPROVAL, "p1", "Одобрить идею")
        assert gate.status == GateStatus.APPROVED
        assert gate.decision.decided_by == gp.PILOT_DECIDED_BY

    def test_a_reopened_gate_follows_the_same_policy(self, tmp_path):
        s = _settings(tmp_path)
        reg = GateRegistry(s)
        gp.set_policy(s.gates_dir, "p1", "ai:idea_approval")
        first = reg.create(GateType.IDEA_APPROVAL, "p1", "Одобрить идею")
        reg.decide(first.gate_id, approved=False, decided_by="owner")
        reopened = reg.create_or_reopen(GateType.IDEA_APPROVAL, "p1", "Одобрить заново")
        assert reopened.gate_id == first.gate_id
        assert reopened.status == GateStatus.APPROVED
        assert reopened.escalations == 1


# ---------------------------------------------------------------------------
# Роуты, старт забега, SPA
# ---------------------------------------------------------------------------

def _prepare_env(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setenv("FACTORY_ENV", "test")
    monkeypatch.setenv("FACTORY_LLM_BACKEND", "mock")
    monkeypatch.setenv("FACTORY_AUTO_APPROVE_GATES", "false")
    monkeypatch.setenv("FACTORY_GATE_PILOT", "")
    monkeypatch.setenv("FACTORY_CHECKPOINT_DB_PATH", str(tmp_path / "ckpt.sqlite3"))
    monkeypatch.setenv("FACTORY_WORKDIR_ROOT", str(tmp_path / "projects"))
    monkeypatch.setenv("FACTORY_GATES_DIR", str(tmp_path / "gates"))
    monkeypatch.setenv("FACTORY_PRODUCT_EVENTS_PATH", str(tmp_path / "events.jsonl"))
    monkeypatch.chdir(tmp_path)


@contextmanager
def _client(tmp_path: Path, monkeypatch):
    _prepare_env(tmp_path, monkeypatch)
    from factory.config import clear_settings_cache

    clear_settings_cache()
    from fastapi.testclient import TestClient

    from factory.web import app as web_app

    try:
        with TestClient(web_app.app) as tc:
            yield tc
    finally:
        clear_settings_cache()


@pytest.fixture()
def client(tmp_path, monkeypatch):
    with _client(tmp_path, monkeypatch) as tc:
        yield tc


class TestPilotRoutes:
    def test_the_view_answers_before_any_policy(self, client):
        r = client.get("/api/pilot/p1")
        assert r.status_code == 200
        body = r.json()
        assert body["ok"] is True
        assert body["ai_gates"] == []
        assert body["always_human"] == ["public_comm"]

    def test_the_policy_is_set_over_http(self, client):
        r = client.post("/api/pilot/p1", json={"spec": "all;human:spend_approval"})
        assert r.status_code == 200
        body = r.json()
        assert body["ok"] is True
        assert "idea_approval" in body["ai_gates"]
        assert "spend_approval" not in body["ai_gates"]
        assert "spend_approval" in body["human_gates"]

    def test_a_bad_spec_is_refused_with_a_reason(self, client):
        r = client.post("/api/pilot/p1", json={"spec": "ai:ghost"})
        assert r.status_code == 200
        assert r.json()["ok"] is False
        assert "неизвестный гейт" in r.json()["note"]

    def test_clearing_removes_the_policy(self, client):
        client.post("/api/pilot/p1", json={"spec": "all"})
        r = client.delete("/api/pilot/p1")
        assert r.status_code == 200
        assert r.json()["cleared"] is True
        assert client.get("/api/pilot/p1").json()["ai_gates"] == []

    def test_the_run_models_carry_the_pilot(self):
        from factory.web.app import QuickStartRequest, RunRequest

        assert RunRequest(thread_id="t", pilot="all").pilot == "all"
        assert QuickStartRequest(idea="x", pilot="none").pilot == "none"

    def test_the_start_spec_writes_the_project_policy(self, tmp_path):
        from factory.web.app import _apply_pilot_spec

        s = _settings(tmp_path)
        panel = _apply_pilot_spec(s, "p1", "all")
        assert panel["ok"] is True
        assert panel["ai_gates"] and panel["always_human"] == ["public_comm"]
        assert gp.payload(s.gates_dir, "p1")["has_policy"] is True

    def test_an_empty_start_spec_only_reads_the_policy(self, tmp_path):
        from factory.web.app import _apply_pilot_spec

        s = _settings(tmp_path)
        panel = _apply_pilot_spec(s, "p1", "")
        assert panel["ok"] is True
        assert panel["has_policy"] is False


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------

class TestPilotCli:
    def _run(self, tmp_path, monkeypatch, args: list[str]):
        from typer.testing import CliRunner

        from factory.cli import app as cli_app

        _prepare_env(tmp_path, monkeypatch)
        from factory.config import clear_settings_cache

        clear_settings_cache()
        return CliRunner().invoke(cli_app, args)

    def test_all_sets_the_pilot_and_prints_json(self, tmp_path, monkeypatch):
        result = self._run(tmp_path, monkeypatch, ["pilot", "p1", "--all", "--json"])
        assert result.exit_code == 0, result.output
        payload = json.loads(result.stdout[result.stdout.index("{"):])
        assert payload["pilot"]["ok"] is True
        assert "idea_approval" in payload["pilot"]["ai_gates"]

    def test_named_sides_are_passed_to_the_spec(self, tmp_path, monkeypatch):
        result = self._run(
            tmp_path, monkeypatch,
            ["pilot", "p1", "--ai", "idea_approval", "--human", "spend_approval", "--json"],
        )
        assert result.exit_code == 0, result.output
        panel = json.loads(result.stdout[result.stdout.index("{"):])["pilot"]
        assert panel["ai_gates"] == ["idea_approval"]
        assert "spend_approval" in panel["human_gates"]

    def test_none_clears_the_pilot(self, tmp_path, monkeypatch):
        self._run(tmp_path, monkeypatch, ["pilot", "p1", "--all"])
        result = self._run(tmp_path, monkeypatch, ["pilot", "p1", "--none", "--json"])
        assert result.exit_code == 0, result.output
        panel = json.loads(result.stdout[result.stdout.index("{"):])["pilot"]
        assert panel["cleared"] is True
        assert panel["ai_gates"] == []

    def test_show_reads_without_changing(self, tmp_path, monkeypatch):
        self._run(tmp_path, monkeypatch, ["pilot", "p1", "--all"])
        result = self._run(tmp_path, monkeypatch, ["pilot", "p1", "--show"])
        assert result.exit_code == 0, result.output
        assert "пилот p1:" in result.output

    def test_an_unknown_gate_exits_with_an_error(self, tmp_path, monkeypatch):
        result = self._run(tmp_path, monkeypatch, ["pilot", "p1", "--ai", "ghost", "--json"])
        assert result.exit_code == 1
        payload = json.loads(result.stdout[result.stdout.index("{"):])
        assert payload["pilot"]["ok"] is False
        assert "неизвестный гейт" in payload["pilot"]["note"]


# ---------------------------------------------------------------------------
# SPA
# ---------------------------------------------------------------------------

class TestPilotUi:
    def test_the_spa_has_the_pilot_card(self):
        html = (
            Path(__file__).resolve().parent.parent / "src" / "factory" / "web" / "static"
            / "index.html"
        ).read_text(encoding="utf-8")
        assert 'id="gp-project"' in html
        assert 'data-action="gp-save"' in html
        assert 'data-action="gp-show"' in html
        assert 'data-action="gp-clear"' in html
        assert "/api/pilot/" in html
