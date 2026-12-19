"""Product Hunt (Фаза 4+): launch-пакет, лимиты PH и enforcement гейта.

Автопостинга нет по вине внешнего API (у PH API v2 нет mutation создания
поста), поэтому проверяем то, что фабрика обязана гарантировать:
детерминированный пакет, проверку токена и запрет без APPROVED гейта.
"""

from __future__ import annotations

import json
import os
from pathlib import Path

import pytest

from factory.config import get_settings
from factory.domain.gate import Gate, GateType, PermissionDenied
from factory.services.producthunt import (
    DESCRIPTION_MAX,
    NAME_MAX,
    TAGLINE_MAX,
    ProductHuntPublisher,
    _error_text,
    _parse_viewer,
)

KIT = {
    "product_name": "Brevity — планировщик беговых тренировок на неделю",
    "tagline": "План тренировок, который подстраивается под вашу усталость",
    "producthunt_description": (
        "AI-планировщик бега: учитывает сон, пульс и загрузку, чтобы не загнать "
        "вас в перетренированность. Один план на неделю, корректируется ежедневно."
    ),
    "target_audience": "любители бега 25-40 лет",
}


@pytest.fixture()
def env(tmp_path, monkeypatch):
    monkeypatch.setenv("FACTORY_ENV", "test")
    monkeypatch.setenv("FACTORY_LLM_BACKEND", "mock")
    monkeypatch.setenv("FACTORY_CHECKPOINT_DB_PATH", str(tmp_path / "ckpt.sqlite3"))
    monkeypatch.setenv("FACTORY_WORKDIR_ROOT", str(tmp_path / "projects"))
    monkeypatch.setenv("FACTORY_GATES_DIR", str(tmp_path / "gates"))
    monkeypatch.setenv("FACTORY_PRODUCTHUNT_PUBLISH_ENABLED", "true")
    monkeypatch.setenv("FACTORY_PRODUCTHUNT_TOKEN", "")
    # Кэш настроек живёт между тестами: без сброса флаг PH не подхватится.
    get_settings.cache_clear()
    yield tmp_path
    os.environ.pop("FACTORY_PRODUCTHUNT_PUBLISH_ENABLED", None)
    get_settings.cache_clear()


def test_build_respects_product_hunt_limits():
    """Пакет режется по лимитам PH и не выдумывает поля."""
    publisher = ProductHuntPublisher()
    sub = publisher.build(
        {**KIT, "product_name": "Очень длинное название продукта " * 5},
        landing_url="https://brevity.example",
        topics=["artificial-intelligence", "health"],
    )
    assert len(sub.name) <= NAME_MAX
    assert len(sub.tagline) <= TAGLINE_MAX
    assert len(sub.description) <= DESCRIPTION_MAX
    assert sub.topics == ["artificial-intelligence", "health"]
    assert sub.url == "https://brevity.example"
    assert "AI" in sub.maker_comment or "ИИ" in sub.maker_comment
    assert "posts/new" in sub.form_url()


def test_viewer_parsing_matches_product_hunt_schema():
    """PH: Viewer -> user -> username; ошибки приходят в 200-ответе."""
    ok = {"data": {"viewer": {"user": {"id": "1", "name": "gafur adm", "username": "gafur_adm1"}}}}
    assert _parse_viewer(ok) == "gafur_adm1"
    assert _parse_viewer({"data": {"viewer": None}}) == ""
    err = {"error": "invalid_oauth_token", "error_description": "Please supply a valid token."}
    assert _error_text([err]).startswith("Please supply")


def test_prepare_requires_approved_gate(env):
    """Без APPROVED гейта публикация невозможна (fail-closed)."""
    gate = Gate.create(
        GateType.PUBLIC_COMMUNICATION, "ph-pending", "Публикация", unlocks=["publish:producthunt"],
    )
    with pytest.raises(PermissionDenied):
        ProductHuntPublisher().prepare(
            gate=gate, project_id="ph-pending", workdir=env / "projects" / "ph-pending", kit=KIT,
        )


def test_prepare_rejects_wrong_gate_type(env):
    """Одобренный гейт идеи не даёт права публиковать."""
    gate = Gate.create(
        GateType.IDEA_APPROVAL, "ph-idea", "Идея", unlocks=["publish:producthunt"],
    )
    gate.approve(decided_by="test")
    with pytest.raises(PermissionDenied):
        ProductHuntPublisher().prepare(
            gate=gate, project_id="ph-idea", workdir=env / "projects" / "ph-idea", kit=KIT,
        )


def test_prepare_without_token_writes_package_and_manual_step(env):
    """Без токена PH пакет всё равно собран, статус — manual_required."""
    gate = Gate.create(
        GateType.PUBLIC_COMMUNICATION, "ph-ok", "Публикация", unlocks=["publish:producthunt"],
    )
    gate.approve(decided_by="test")
    workdir = env / "projects" / "ph-ok"

    record = ProductHuntPublisher().prepare(
        gate=gate, project_id="ph-ok", workdir=workdir, kit=KIT,
        landing_url="https://brevity.example", topics=["health"],
    )

    assert record["platform"] == "producthunt"
    assert record["dry_run"] is True, "API v2 не создаёт пост — автопубликации быть не может"
    assert record["status"] == "manual_required"
    assert record["token_check"]["status"] == "no_token"
    assert "posts/new" in record["launch_url"]
    payload = json.loads(Path(record["package_json"]).read_text(encoding="utf-8"))
    assert payload["name"] and payload["gate_id"] == gate.gate_id
    assert Path(record["package_md"]).exists()
    assert "Первый комментарий" in Path(record["package_md"]).read_text(encoding="utf-8")


def test_publish_node_appends_producthunt_record_only_with_unlock(env):
    """unlock publish:producthunt -> вторая запись аудита; без unlock — только telegram."""
    from factory.graph.builder import create_factory_graph
    from factory.graph.nodes import publish_node

    g = create_factory_graph()
    try:
        state_base = {
            "project_id": "ph-proj",
            "growth_draft": {"platform": "telegram", "title": "Brevity", "body": "Черновик"},
            "marketing_kit": KIT,
        }

        telegram_only = g.gates.create(
            gate_type=GateType.PUBLIC_COMMUNICATION,
            project_id="ph-proj",
            description="Публикация (telegram)",
            unlocks=["publish:telegram"],
        )
        telegram_only = g.gates.decide(telegram_only.gate_id, approved=True, decided_by="test")
        out = publish_node({**state_base, "publish_gate_id": telegram_only.gate_id}, g.deps)
        assert [p["platform"] for p in out["published"]] == ["telegram"]

        both = g.gates.create(
            gate_type=GateType.PUBLIC_COMMUNICATION,
            project_id="ph-proj",
            description="Публикация (telegram + Product Hunt)",
            unlocks=["publish:telegram", "publish:producthunt"],
        )
        both = g.gates.decide(both.gate_id, approved=True, decided_by="test")
        out = publish_node({**state_base, "publish_gate_id": both.gate_id}, g.deps)
        platforms = [p["platform"] for p in out["published"]]
        assert platforms == ["telegram", "producthunt"]
        assert out["published"][1]["gate_id"] == both.gate_id
    finally:
        g.close()
