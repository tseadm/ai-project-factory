"""L57: метрики aicon возвращаются в отчёт и стратегию.

Ролик — не самоцель, а охват: без обратного хода фабрика ставила бы ролики в
очередь и никогда не узнавала, что из этого вышло. Снимки окон делает сам
aicon (`analysis/metrics.py`) по своему расписанию; здесь проверяется, что мост
читает его файлы состояния (`metrics.json`, `published.json`, `links.json`),
честно говорит «измерено 0», если окна ещё не снимались, и умеет вписать
ссылку на пост — без неё aicon окна не находит, потому что `publish.queue`
вызывает `mark_published` без `url`.
"""

from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace

from factory.config import Settings
from factory.graph.nodes import GraphDeps, reporting_node, strategy_node
from factory.llm import LLMClient
from factory.services import video_promo as vp
from factory.services.metrics import MetricsAggregator
from factory.services.permissions import GateRegistry

PROFILE = "factory-p1"


# --------------------------------------------------------------------------- helpers


def _write(root: Path, rel: str, data: dict) -> Path:
    path = root / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
    return path


def _aicon(tmp_path: Path, *, published: list[dict] | None = None,
           windows: dict | None = None, links: dict | None = None,
           profile: str = PROFILE) -> Path:
    """Двойник каталога aicon: только файлы состояния канала."""
    root = tmp_path / "aicon"
    state = root / "state" / "profiles" / profile
    state.mkdir(parents=True, exist_ok=True)
    if published is not None:
        _write(root, f"state/profiles/{profile}/published.json", {"items": published})
    if windows is not None:
        _write(
            root,
            f"state/profiles/{profile}/metrics.json",
            {"profile": profile, "updated_at": "2026-12-24T08:04:00+00:00", "items": windows},
        )
    if links is not None:
        _write(root, f"state/profiles/{profile}/links.json", links)
    return root


def _record(item_id: str, platform: str, *, status: str = "published", url: str = "") -> dict:
    return {
        "id": item_id,
        "platform": platform,
        "series_id": "2026-12-23_1419",
        "index": 1,
        "status": status,
        "published_at": "2026-12-23T15:27:04",
        "url": url,
    }


def _window(views: int, *, hours: str = "24", url: str = "https://tiktok.com/@x/video/1") -> dict:
    return {
        "windows": {
            hours: {
                "at": "2026-12-24T15:27:04+00:00",
                "age_hours": 24.0,
                "url": url,
                "source": "tikwm",
                "views": views,
                "likes": 30,
                "comments": 4,
                "shares": 2,
                "engagement": 36,
                "score": views,
            },
        },
        "attempts": 0,
        "platform": "tiktok",
    }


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


# --------------------------------------------------------------------------- состояние канала


def test_state_dir_points_at_the_profile_of_aicon(tmp_path: Path):
    assert vp.state_dir(tmp_path, PROFILE) == tmp_path / "state" / "profiles" / PROFILE


def test_item_key_is_the_queue_id_or_platform_series_index():
    assert vp.item_key(_record("k1", "tiktok")) == "k1"
    assert vp.item_key({"platform": "tiktok", "series_id": "s", "index": 2}) == "tiktok:s:2"


def test_published_records_ignore_form_ready(tmp_path: Path):
    """`form_ready` — подготовленная форма без нажатия «Опубликовать»: не публикация."""
    root = _aicon(
        tmp_path,
        published=[
            _record("k1", "tiktok", status="published"),
            _record("k2", "linkedin", status="form_ready"),
        ],
    )

    live = vp.published_records(root, PROFILE)

    assert [r["id"] for r in live] == ["k1"]


def test_published_records_of_unknown_profile_are_empty(tmp_path: Path):
    assert vp.published_records(tmp_path / "aicon", "нет-такого") == []


# --------------------------------------------------------------------------- links.json


def test_read_links_of_missing_file_is_empty(tmp_path: Path):
    assert vp.read_links(tmp_path, PROFILE) == {}


def test_write_links_keeps_previous_entries(tmp_path: Path):
    root = _aicon(tmp_path, links={"k1": "https://www.tiktok.com/@x/video/1"})

    path = vp.write_links(root, PROFILE, {"k2": "https://www.linkedin.com/posts/1"})

    saved = json.loads(path.read_text(encoding="utf-8"))
    assert saved == {
        "k1": "https://www.tiktok.com/@x/video/1",
        "k2": "https://www.linkedin.com/posts/1",
    }


def test_write_links_drops_empty_keys_and_urls(tmp_path: Path):
    root = _aicon(tmp_path)

    path = vp.write_links(root, PROFILE, {"": "https://x", "k1": "   "})

    assert json.loads(path.read_text(encoding="utf-8")) == {}


def test_link_of_prefers_the_url_of_published_json(tmp_path: Path):
    """Порядок aicon: сначала `published.json -> url`, потом `links.json`."""
    root = _aicon(tmp_path, links={"k2": "https://www.linkedin.com/posts/2"})
    links = vp.read_links(root, PROFILE)

    assert vp.link_of(_record("k1", "tiktok", url="https://www.tiktok.com/@x/video/1"), links) == (
        "https://www.tiktok.com/@x/video/1"
    )
    assert vp.link_of(_record("k2", "linkedin"), links) == "https://www.linkedin.com/posts/2"
    assert vp.link_of(_record("k3", "linkedin"), links) == ""


# --------------------------------------------------------------------------- окна


def test_live_window_takes_the_oldest_live_snapshot():
    windows = {
        "24": {"views": 10},
        "72": {"views": 99},
        "6": {"missed": True},
        "48": {"failed": True, "error": "нет ссылки"},
    }

    best = vp.live_window(windows)

    assert best is not None and best[0] == 72
    assert best[1]["views"] == 99


def test_live_window_of_only_broken_windows_is_none():
    assert vp.live_window({"24": {"missed": True}, "72": {"failed": True}}) is None


# --------------------------------------------------------------------------- сводка


def test_metrics_summary_reads_platforms_and_totals(tmp_path: Path):
    root = _aicon(
        tmp_path,
        published=[
            _record("k1", "tiktok", url="https://www.tiktok.com/@x/video/1"),
            _record("k2", "linkedin"),
        ],
        windows={"k1": _window(1200), "k2": _window(15, url="")},
        links={"k2": "https://www.linkedin.com/posts/2"},
    )

    summary = vp.metrics_summary(root, PROFILE)

    assert summary["published"] == 2
    assert summary["with_link"] == 2
    assert summary["missing_links"] == []
    assert summary["measured"] == 2
    assert summary["platforms"]["tiktok"]["views"] == 1200
    assert summary["platforms"]["tiktok"]["window_hours"] == 24
    assert summary["platforms"]["linkedin"]["views"] == 15
    assert summary["totals"]["views"] == 1215
    assert summary["totals"]["likes"] == 60


def test_metrics_summary_without_files_is_all_zeros(tmp_path: Path):
    summary = vp.metrics_summary(tmp_path / "aicon", PROFILE)

    assert summary["published"] == 0
    assert summary["measured"] == 0
    assert summary["platforms"] == {}
    assert summary["totals"]["views"] == 0


def test_metrics_summary_names_the_keys_without_a_link(tmp_path: Path):
    """Ровно та дыра, из-за которой в живом aicon пусто: url в published.json нет."""
    root = _aicon(
        tmp_path,
        published=[_record("k1", "tiktok"), _record("k2", "linkedin")],
        windows={},
    )

    summary = vp.metrics_summary(root, PROFILE)

    assert summary["measured"] == 0
    assert summary["missing_links"] == ["k1", "k2"]
    assert summary["with_link"] == 0


def test_metrics_summary_carries_the_weekly_review(tmp_path: Path):
    root = _aicon(tmp_path, published=[], windows={})
    _write(
        root,
        f"state/profiles/{PROFILE}/metrics.json",
        {
            "profile": PROFILE,
            "items": {},
            "weekly": {"at": "2026-12-28T10:00:00", "summary": "хук-вопрос сработал", "samples": 3},
        },
    )

    summary = vp.metrics_summary(root, PROFILE)

    assert summary["weekly"]["summary"] == "хук-вопрос сработал"
    assert summary["weekly"]["samples"] == 3


# --------------------------------------------------------------------------- строка отчёта


def test_metrics_line_of_empty_summary():
    assert vp.metrics_line({}) == "метрик промо-ролика нет"


def test_metrics_line_names_the_link_gap_when_nothing_was_measured(tmp_path: Path):
    root = _aicon(tmp_path, published=[_record("k1", "tiktok")], windows={})
    line = vp.metrics_line(vp.metrics_summary(root, PROFILE))

    assert "опубликовано роликов 1" in line
    assert "измерено 0" in line
    assert "окон съёма нет" in line
    assert "links.json" in line
    assert "--link" in line


def test_metrics_line_shows_the_numbers(tmp_path: Path):
    root = _aicon(
        tmp_path,
        published=[_record("k1", "tiktok", url="https://www.tiktok.com/@x/video/1")],
        windows={"k1": _window(1200)},
    )
    line = vp.metrics_line(vp.metrics_summary(root, PROFILE))

    assert "tiktok: 1200 просмотров" in line
    assert "лайков 30" in line
    assert "окно 24 ч" in line


def test_metrics_line_says_what_the_weekly_review_found(tmp_path: Path):
    root = _aicon(tmp_path, published=[], windows={})
    _write(
        root,
        f"state/profiles/{PROFILE}/metrics.json",
        {"profile": PROFILE, "items": {}, "weekly": {"at": "2026-12-28T10:00:00",
                                                    "summary": "хук-вопрос сработал"}},
    )
    line = vp.metrics_line(vp.metrics_summary(root, PROFILE))

    assert "недельный разбор: хук-вопрос сработал" in line


# --------------------------------------------------------------------------- reporting_node


def _reporting_state(promo: dict) -> dict:
    return {
        "project_id": "p1",
        "verification_report": {"project_id": "p1", "verdict": "passed"},
        "video_promo": promo,
    }


def test_reporting_node_puts_promo_metrics_into_the_report(tmp_path: Path):
    aicon = _aicon(
        tmp_path,
        published=[_record("k1", "tiktok", url="https://www.tiktok.com/@x/video/1")],
        windows={"k1": _window(1200)},
    )
    deps = _deps(_settings(tmp_path, aicon=str(aicon)))

    ret = reporting_node(_reporting_state({"profile": PROFILE, "status": "enqueued"}), deps)

    assert "**Метрики промо-ролика:**" in ret["latest_report"]
    assert "tiktok: 1200 просмотров" in ret["latest_report"]
    assert ret["video_metrics"]["measured"] == 1


def test_reporting_node_puts_promo_metrics_into_the_gate_context(tmp_path: Path):
    aicon = _aicon(
        tmp_path,
        published=[_record("k1", "tiktok", url="https://www.tiktok.com/@x/video/1")],
        windows={"k1": _window(1200)},
    )
    deps = _deps(_settings(tmp_path, aicon=str(aicon)))

    ret = reporting_node(_reporting_state({"profile": PROFILE, "status": "enqueued"}), deps)

    gate = deps.gates.load(ret["kill_continue_gate_id"])
    assert gate.context["promo"]["metrics"]["totals"]["views"] == 1200
    assert gate.context["promo"]["status"] == "enqueued"


def test_reporting_node_says_zero_measured_instead_of_silence(tmp_path: Path):
    """Ролик вышел, окон нет — отчёт обязан сказать это вслух, а не молчать."""
    aicon = _aicon(tmp_path, published=[_record("k1", "tiktok")], windows={})
    deps = _deps(_settings(tmp_path, aicon=str(aicon)))

    ret = reporting_node(_reporting_state({"profile": PROFILE, "status": "enqueued"}), deps)

    assert "измерено 0" in ret["latest_report"]
    assert "окон съёма нет" in ret["latest_report"]


def test_reporting_node_is_silent_when_aicon_is_off(tmp_path: Path):
    deps = _deps(_settings(tmp_path))

    ret = reporting_node(_reporting_state({"profile": PROFILE, "status": "enqueued"}), deps)

    assert "Метрики промо-ролика" not in ret["latest_report"]
    assert ret["video_metrics"] is None


def test_reporting_node_is_silent_when_nothing_was_published(tmp_path: Path):
    aicon = _aicon(tmp_path, published=[], windows={})
    deps = _deps(_settings(tmp_path, aicon=str(aicon)))

    ret = reporting_node(_reporting_state({"profile": PROFILE, "status": "requested"}), deps)

    assert "Метрики промо-ролика" not in ret["latest_report"]
    assert ret["video_metrics"]["published"] == 0


# --------------------------------------------------------------------------- strategy_node


def _strategy_state(promo: dict | None = None, metrics: dict | None = None) -> dict:
    state: dict = {"project_id": "p1", "market_analyses": []}
    if promo:
        state["video_promo"] = promo
    if metrics:
        state["video_metrics"] = metrics
    return state


def test_strategy_node_writes_the_promo_reach_into_the_audit_trail(tmp_path: Path):
    aicon = _aicon(
        tmp_path,
        published=[_record("k1", "tiktok", url="https://www.tiktok.com/@x/video/1")],
        windows={"k1": _window(1200)},
    )
    settings = _settings(tmp_path, aicon=str(aicon))
    (settings.workdir_root / "p1").mkdir(parents=True, exist_ok=True)
    deps = _deps(settings)

    ret = strategy_node(_strategy_state({"profile": PROFILE, "status": "enqueued"}), deps)

    audit = " ".join(ret["audit_log"])
    assert "промо-ролик: опубликовано роликов 1" in audit
    assert "tiktok: 1200 просмотров" in audit
    assert ret["video_metrics"]["measured"] == 1


def test_strategy_node_does_not_touch_product_kpis(tmp_path: Path):
    """Просмотры ролика — не dau и не выручка: подменять KPI продукта нельзя."""
    aicon = _aicon(
        tmp_path,
        published=[_record("k1", "tiktok", url="https://www.tiktok.com/@x/video/1")],
        windows={"k1": _window(1200)},
    )
    settings = _settings(tmp_path, aicon=str(aicon))
    (settings.workdir_root / "p1").mkdir(parents=True, exist_ok=True)
    deps = _deps(settings)

    ret = strategy_node(_strategy_state({"profile": PROFILE, "status": "enqueued"}), deps)

    assert "dau" in {kpi["name"] for kpi in ret["strategy"]["kpis"]}
    assert all(not k["baseline"] for k in ret["strategy"]["kpis"])


def test_strategy_node_is_silent_without_a_promo(tmp_path: Path):
    settings = _settings(tmp_path)
    (settings.workdir_root / "p1").mkdir(parents=True, exist_ok=True)
    deps = _deps(settings)

    ret = strategy_node(_strategy_state(), deps)

    assert not any("промо-ролик" in line for line in ret["audit_log"])
    assert ret["video_metrics"] is None


# --------------------------------------------------------------------------- CLI


def _cli(monkeypatch, tmp_path: Path, project_id: str, *args: str, aicon: str = ""):
    from typer.testing import CliRunner

    from factory.cli import app as cli_app
    from factory.config import clear_settings_cache

    monkeypatch.setenv("FACTORY_WORKDIR_ROOT", str(tmp_path / "projects"))
    monkeypatch.setenv("FACTORY_AICON_DIR", str(aicon or tmp_path / "aicon"))
    clear_settings_cache()
    try:
        return CliRunner().invoke(cli_app, ["promo", project_id, *args])
    finally:
        clear_settings_cache()


def _project(tmp_path: Path) -> Path:
    root = tmp_path / "projects" / "real-11"
    root.mkdir(parents=True, exist_ok=True)
    (root / "pitch.json").write_text(
        json.dumps({"product_name": "BarberFlow", "one_liner": "запись для салонов"},
                   ensure_ascii=False),
        encoding="utf-8",
    )
    return root


def test_cli_promo_metrics_prints_the_summary(monkeypatch, tmp_path: Path):
    _project(tmp_path)
    aicon = _aicon(
        tmp_path,
        profile="factory-real-11",
        published=[_record("k1", "tiktok", url="https://www.tiktok.com/@x/video/1")],
        windows={"k1": _window(1200)},
    )

    res = _cli(monkeypatch, tmp_path, "real-11", "--metrics", aicon=aicon)

    assert res.exit_code == 0, res.output
    assert "tiktok: 1200 просмотров" in res.output


def test_cli_promo_metrics_json_has_the_numbers(monkeypatch, tmp_path: Path):
    _project(tmp_path)
    aicon = _aicon(
        tmp_path,
        profile="factory-real-11",
        published=[_record("k1", "tiktok", url="https://www.tiktok.com/@x/video/1")],
        windows={"k1": _window(1200)},
    )

    res = _cli(monkeypatch, tmp_path, "real-11", "--metrics", "--json", aicon=aicon)

    payload = json.loads(res.output[res.output.index("{") :])
    assert payload["metrics"]["totals"]["views"] == 1200
    assert payload["metrics"]["platforms"]["tiktok"]["likes"] == 30


def test_cli_promo_link_writes_the_manual_link_map(monkeypatch, tmp_path: Path):
    _project(tmp_path)
    aicon = _aicon(tmp_path)

    res = _cli(
        monkeypatch, tmp_path, "real-11",
        "--link", "k1=https://www.tiktok.com/@x/video/1",
        "--link", "k2=https://www.linkedin.com/posts/2",
        aicon=aicon,
    )

    assert res.exit_code == 0, res.output
    saved = json.loads(
        (aicon / "state" / "profiles" / "factory-real-11" / "links.json").read_text("utf-8"),
    )
    assert saved["k1"].endswith("/video/1")
    assert saved["k2"].endswith("/posts/2")


def test_cli_promo_link_without_url_exits_nonzero(monkeypatch, tmp_path: Path):
    _project(tmp_path)

    res = _cli(monkeypatch, tmp_path, "real-11", "--link", "k1", aicon=_aicon(tmp_path))

    assert res.exit_code == 1
    assert "--link ждёт" in res.output
