"""Промо-ролик в графе (L56): заказ из `growth_node` и unlock в гейте.

Ролик — третье действие того же гейта PUBLIC_COMMUNICATION. Заказ (спецификация
канала в `promo/video_promo.json`) пишется в `growth_node` без единого
подпроцесса: рендер — минуты TTS и FFmpeg, ему не место в узле графа. В очередь
aicon ролик попадает только после одобрения гейта с unlock `publish:video`.
Публикации нет и здесь: в aicon `auto_publish=false`, кнопку жмёт человек.
"""

from __future__ import annotations

import json
import subprocess
from pathlib import Path
from types import SimpleNamespace

from factory.config import Settings
from factory.domain.gate import GateType
from factory.graph.nodes import GraphDeps, growth_node, publish_node, reporting_node
from factory.llm import LLMClient
from factory.services import video_promo as vp
from factory.services.metrics import MetricsAggregator
from factory.services.permissions import GateRegistry

IDEA = {
    "title": "BarberFlow AI",
    "description": "Запись клиентов и напоминания для барбершопов",
    "target_market": "малый бизнес в России",
}

# --------------------------------------------------------------------------- helpers


def _settings(tmp_path: Path, *, aicon: str = "") -> Settings:
    settings = Settings(
        env="test",
        llm_backend="mock",
        gates_dir=str(tmp_path / "gates"),
        workdir_root=str(tmp_path / "projects"),
        checkpoint_db_path=str(tmp_path / "ckpt.sqlite3"),
        feedback_enabled=False,
        aicon_dir=aicon,
    )
    settings.ensure_dirs()
    return settings


def _deps(settings: Settings) -> GraphDeps:
    return GraphDeps(
        gates=GateRegistry(settings),
        llm=LLMClient(settings),
        router=None,
        reality=None,
        notion=None,
        notify=SimpleNamespace(notify_gate=lambda *a, **k: None),
        workdir_root=str(settings.workdir_root),
        metrics=MetricsAggregator(settings.workdir_root),
    )


def _aicon(tmp_path: Path) -> Path:
    """Каталог aicon-двойника: пустой config.json и папки стадий."""
    root = tmp_path / "aicon"
    (root / "ops").mkdir(parents=True)
    (root / "publish").mkdir(parents=True)
    (root / "config.json").write_text(json.dumps({"profiles": []}), encoding="utf-8")
    return root


def _manifest(root: Path, profile: str, *, series: str = "lesson", index: int = 1) -> Path:
    path = root / "outbox" / profile / "video" / f"{series}_{index:02d}" / "final" / "compose.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        json.dumps(
            {
                "profile": profile,
                "series_id": series,
                "index": index,
                "ok": True,
                "duration_sec": 31.5,
                "beats": 6,
                "targets": [{"file": str(path.parent / "final_1080x1920.mp4"), "ok": True}],
            },
        ),
        encoding="utf-8",
    )
    return path


def _approved_gate(deps: GraphDeps, unlocks: list[str]) -> object:
    gate = deps.gates.create(
        gate_type=GateType.PUBLIC_COMMUNICATION,
        project_id="p1",
        description="Публикация черновика",
        unlocks=unlocks,
    )
    return deps.gates.decide(gate.gate_id, approved=True, decided_by="test")


def _publish_state(gate_id: str) -> dict:
    return {
        "project_id": "p1",
        "growth_draft": {"platform": "telegram", "title": "BarberFlow AI", "body": "Черновик"},
        "publish_gate_id": gate_id,
    }


def _fake_run(
    monkeypatch, *, code: int = 0, out: str = "в очередь добавлено: 3",
) -> list[list[str]]:
    calls: list[list[str]] = []

    def fake(argv, **kwargs):  # noqa: ANN001, ANN003, ANN202
        calls.append(list(argv))
        return SimpleNamespace(returncode=code, stdout=out, stderr="")

    monkeypatch.setattr(subprocess, "run", fake)
    return calls


# --------------------------------------------------------------------------- сервис


def test_project_dir_truncates_a_long_project_id(tmp_path: Path):
    assert vp.project_dir(tmp_path, "x" * 60).name == "x" * 32
    assert vp.project_dir(tmp_path, "").name == "pipeline"


def test_plan_promo_writes_the_order_and_does_not_reset_it(tmp_path: Path):
    root = tmp_path / "projects"
    first = vp.plan_promo(root, "p1", idea=IDEA)
    assert first["status"] == "requested"
    assert first["ready"] is True
    assert first["platforms"] == list(vp.PLATFORMS)
    directory = vp.project_dir(root, "p1")
    assert vp.promo_path(directory).is_file()
    saved = vp.read_promo(directory)
    saved["status"] = "rendered"
    vp.write_promo(directory, saved)

    again = vp.plan_promo(root, "p1", idea=IDEA)
    assert again["status"] == "rendered", "повторный заход не переписывает заказ"


def test_plan_promo_names_the_gaps_of_an_empty_idea(tmp_path: Path):
    summary = vp.plan_promo(tmp_path / "projects", "p1")
    assert summary["ready"] is False
    assert "title" in summary["gaps"]


def test_attach_gate_sets_the_gate_once(tmp_path: Path):
    root = tmp_path / "projects"
    vp.plan_promo(root, "p1", idea=IDEA)
    assert vp.attach_gate(root, "p1", "gate-1") is True
    assert vp.attach_gate(root, "p1", "gate-2") is False
    assert vp.read_promo(vp.project_dir(root, "p1"))["gate_id"] == "gate-1"


def test_attach_gate_without_an_order_does_nothing(tmp_path: Path):
    assert vp.attach_gate(tmp_path / "projects", "p1", "gate-1") is False


def test_record_enqueue_keeps_the_run_and_the_gate(tmp_path: Path):
    root = tmp_path / "projects"
    vp.plan_promo(root, "p1", idea=IDEA)
    run = vp.PromoRun(True, 0, ("python", "-m", "publish.queue"), "в очередь добавлено: 3")
    path = vp.record_enqueue(vp.project_dir(root, "p1"), status="enqueued", run=run, gate_id="g1")
    saved = json.loads(path.read_text(encoding="utf-8"))
    assert saved["status"] == "enqueued"
    assert saved["enqueue"]["ok"] is True
    assert saved["gate_id"] == "g1"


def test_unlock_is_one_for_the_whole_profile():
    """Unlock не по платформе: `publish.queue --enqueue` платформу не фильтрует."""
    assert vp.UNLOCK == "publish:video"
    assert len(vp.PLATFORMS) == 3


# --------------------------------------------------------------------------- growth_node


def test_growth_node_orders_the_video_and_unlocks_it(tmp_path: Path):
    settings = _settings(tmp_path, aicon=str(_aicon(tmp_path)))
    deps = _deps(settings)

    ret = growth_node({"project_id": "p1", "ideas": [dict(IDEA)]}, deps)

    promo = ret["video_promo"]
    assert promo["profile"] == vp.profile_id("p1")
    assert promo["platforms"] == list(vp.PLATFORMS)
    assert promo["ready"] is True
    assert promo["status"] == "requested"

    gate = deps.gates.load(ret["publish_gate_id"])
    assert vp.UNLOCK in gate.unlocks
    assert "publish:telegram" in gate.unlocks
    assert gate.context["promo"]["profile"] == promo["profile"]
    assert "промо-ролик" in gate.description

    saved = vp.read_promo(Path(deps.workdir_root) / "p1")
    assert saved["status"] == "requested"
    assert saved["gate_id"] == gate.gate_id
    assert saved["spec"]["title"]


def test_growth_node_without_aicon_dir_does_not_touch_the_video(tmp_path: Path):
    settings = _settings(tmp_path)
    deps = _deps(settings)

    ret = growth_node({"project_id": "p1", "ideas": [dict(IDEA)]}, deps)

    gate = deps.gates.load(ret["publish_gate_id"])
    assert vp.UNLOCK not in gate.unlocks
    assert "video_promo" not in ret
    assert "promo" not in gate.context
    assert not vp.promo_path(Path(deps.workdir_root) / "p1").exists()


def test_growth_node_does_not_unlock_a_channel_it_cannot_fill(tmp_path: Path, monkeypatch):
    settings = _settings(tmp_path, aicon=str(_aicon(tmp_path)))
    deps = _deps(settings)
    monkeypatch.setattr(
        vp,
        "plan_promo",
        lambda *a, **k: {
            "profile": "factory-p1",
            "title": "",
            "platforms": list(vp.PLATFORMS),
            "language": "ru",
            "gaps": ["title", "topic"],
            "status": "requested",
            "ready": False,
            "path": "",
        },
    )

    ret = growth_node({"project_id": "p1", "ideas": [dict(IDEA)]}, deps)

    gate = deps.gates.load(ret["publish_gate_id"])
    assert vp.UNLOCK not in gate.unlocks
    assert gate.context["promo"]["gaps"] == ["title", "topic"]
    assert "промо-ролик" not in gate.description


# --------------------------------------------------------------------------- publish_node


def test_publish_node_enqueues_the_video_only_with_unlock(tmp_path: Path, monkeypatch):
    aicon = _aicon(tmp_path)
    settings = _settings(tmp_path, aicon=str(aicon))
    deps = _deps(settings)
    project = Path(deps.workdir_root) / "p1"
    vp.request_promo(project, vp.build_profile("p1", idea=IDEA))
    _manifest(aicon, vp.profile_id("p1"))
    calls = _fake_run(monkeypatch)

    telegram_only = _approved_gate(deps, ["publish:telegram"])
    out = publish_node(_publish_state(telegram_only.gate_id), deps)
    assert [p["platform"] for p in out["published"]] == ["telegram"]
    assert not [call for call in calls if "publish.queue" in call]

    both = _approved_gate(deps, ["publish:telegram", vp.UNLOCK])
    out = publish_node(_publish_state(both.gate_id), deps)
    assert [p["platform"] for p in out["published"]] == ["telegram", "video"]
    video = out["published"][1]
    assert video["status"] == "enqueued"
    assert video["gate_id"] == both.gate_id
    assert video["profile_id"] == vp.profile_id("p1")
    assert video["enqueued"]
    queue_call = [call for call in calls if "publish.queue" in call][0]
    assert "--post" not in queue_call, "кнопку «Опубликовать» жмёт человек"
    saved = vp.read_promo(project)
    assert saved["status"] == "enqueued"
    assert saved["gate_id"] == both.gate_id


def test_publish_node_says_when_the_video_is_not_rendered_yet(tmp_path: Path):
    aicon = _aicon(tmp_path)
    settings = _settings(tmp_path, aicon=str(aicon))
    deps = _deps(settings)
    vp.request_promo(Path(deps.workdir_root) / "p1", vp.build_profile("p1", idea=IDEA))
    gate = _approved_gate(deps, ["publish:telegram", vp.UNLOCK])

    out = publish_node(_publish_state(gate.gate_id), deps)

    video = out["published"][1]
    assert video["status"] == "pending_render"
    assert "--render" in video["reason"]


def test_publish_node_skips_the_video_without_an_order(tmp_path: Path, monkeypatch):
    aicon = _aicon(tmp_path)
    settings = _settings(tmp_path, aicon=str(aicon))
    deps = _deps(settings)
    _manifest(aicon, vp.profile_id("p1"))
    calls = _fake_run(monkeypatch)
    gate = _approved_gate(deps, ["publish:telegram", vp.UNLOCK])

    out = publish_node(_publish_state(gate.gate_id), deps)

    assert [p["platform"] for p in out["published"]] == ["telegram"]
    assert not calls


def test_publish_node_keeps_the_video_out_when_aicon_is_off(tmp_path: Path):
    settings = _settings(tmp_path)
    deps = _deps(settings)
    vp.request_promo(Path(deps.workdir_root) / "p1", vp.build_profile("p1", idea=IDEA))
    gate = _approved_gate(deps, ["publish:telegram", vp.UNLOCK])

    out = publish_node(_publish_state(gate.gate_id), deps)

    assert [p["platform"] for p in out["published"]] == ["telegram"]


# --------------------------------------------------------------------------- отчёт


def test_reporting_node_mentions_the_video_only_when_ordered(tmp_path: Path):
    settings = _settings(tmp_path)
    deps = _deps(settings)
    base = {"project_id": "p1", "verification_report": {"project_id": "p1", "verdict": "passed"}}

    quiet = reporting_node(dict(base), deps)
    assert "Промо-ролик" not in quiet["latest_report"]

    loud = reporting_node(
        {
            **base,
            "video_promo": {"profile": "factory-p1", "status": "requested", "gaps": ["accounts"]},
        },
        deps,
    )
    assert "**Промо-ролик:** канал factory-p1, статус requested" in loud["latest_report"]
    assert "не хватает: accounts" in loud["latest_report"]
