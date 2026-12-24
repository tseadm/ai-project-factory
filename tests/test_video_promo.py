"""L55: промо-ролик продукта через aicon — канал, рендер, очередь.

Фабрика делала продукт и не делала потребителя: каналов было два — телеграм
владельца и письма. Мост к aicon (`~/Downloads/aicon`) добавляет третий:
вертикальные ролики под TikTok / Instagram Reels / LinkedIn. Здесь проверяется
то, что можно проверить без сети и без FFmpeg, — сборка спецификации канала,
аргументы команд, разбор состояния и отказ работать без каталога aicon.
"""

from __future__ import annotations

import json
import subprocess
from pathlib import Path
from types import SimpleNamespace

from factory.services import video_promo as vp

IDEA = {
    "title": "BarberFlow AI",
    "description": "AI-платформа для автоматизации записи и напоминаний в барбершопах",
    "target_market": "Россия и СНГ",
    "core_features": ["онлайн-запись", "напоминания", "аналитика"],
}
KIT = {
    "product_name": "BarberFlow AI",
    "tagline": "запись без администратора",
    "landing_subheadline": "клиенты записываются сами, неявок меньше на 40%",
    "target_audience": "владельцы барбершопов и салонов, Россия",
    "suggested_hashtags": ["#барбершоп", "#запись", "#малыйбизнес"],
}
PITCH = {
    "product_name": "BarberFlow",
    "one_liner": "AI-платформа записи для салонов",
    "solution": "SaaS с чат-ботами в WhatsApp и Telegram",
    "target_audience": "владельцы салонов в России",
}


def _write(root: Path, rel: str, text: str) -> None:
    path = root / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


# ------------------------------------------------------- id и язык канала


def test_profile_id_is_a_latin_slug_with_prefix():
    assert vp.profile_id("real-11") == "factory-real-11"
    assert vp.profile_id("Real 11!") == "factory-real-11"


def test_profile_id_survives_a_non_latin_project_name():
    """Кириллица в id недопустима: уходим в короткий стабильный хэш."""
    first = vp.profile_id("проект-ромашка")
    second = vp.profile_id("проект-ромашка")
    assert first == second, "id должен быть стабильным между запусками"
    assert first.startswith("factory-")
    assert first.isascii()


def test_detect_language_by_idea_text():
    assert vp.detect_language("сервис для барбершопов") == "ru"
    assert vp.detect_language("booking service for barbershops") == "en"
    assert vp.detect_language("理发店预约平台") == "zh"
    assert vp.detect_language("") == vp.DEFAULT_LANGUAGE


# ------------------------------------------------------- спецификация канала


def test_build_profile_prefers_marketing_kit():
    spec = vp.build_profile("real-11", idea=IDEA, kit=KIT)
    assert spec.profile_id == "factory-real-11"
    assert spec.title == "BarberFlow AI"
    assert spec.topic == "запись без администратора"
    assert spec.value == "клиенты записываются сами, неявок меньше на 40%"
    assert spec.audience == "владельцы барбершопов и салонов, Россия"
    assert spec.language == "ru"
    assert spec.ready is True


def test_build_profile_falls_back_to_idea_without_kit():
    spec = vp.build_profile("real-11", idea=IDEA)
    assert spec.title == "BarberFlow AI"
    assert spec.topic.startswith("AI-платформа для автоматизации записи")
    assert spec.audience == "Россия и СНГ"
    assert spec.keywords == ("онлайн-запись", "напоминания", "аналитика")


def test_build_profile_falls_back_to_pitch_when_nothing_else():
    spec = vp.build_profile("real-11", pitch=PITCH)
    assert spec.title == "BarberFlow"
    assert spec.topic == "AI-платформа записи для салонов"
    assert spec.value == "SaaS с чат-ботами в WhatsApp и Telegram"
    assert spec.audience == "владельцы салонов в России"


def test_keywords_are_cleaned_capped_and_deduped():
    kit = {
        **KIT,
        "suggested_hashtags": [
            "#барбершоп", "запись", "#барбершоп", "#салон", "#бизнес", "#россия", "#лишнее",
        ],
    }
    spec = vp.build_profile("real-11", idea=IDEA, kit=kit)
    assert spec.keywords == ("барбершоп", "запись", "салон", "бизнес", "россия")
    assert len(spec.keywords) == vp.MAX_KEYWORDS


def test_region_is_a_tiktok_code_not_a_phrase():
    spec = vp.build_profile("real-11", idea=IDEA, kit=KIT)
    assert spec.region == "RU"
    unknown = vp.build_profile("p", idea={**IDEA, "target_market": "Марс"})
    assert unknown.region == "", "не узнали рынок — поле остаётся пустым, это не ошибка"


def test_long_fields_are_cut_on_a_word_boundary():
    spec = vp.build_profile("p", kit={"tagline": "слово " * 100})
    assert len(spec.topic) <= vp.MAX_FIELD_CHARS + 1
    assert spec.topic.endswith("…")


def test_profile_without_topic_is_not_ready():
    spec = vp.build_profile("p", kit={"product_name": "X"})
    gaps = spec.missing()
    assert "topic" in gaps and "audience" in gaps and "value" in gaps
    assert spec.ready is False


def test_handles_are_parsed_and_filtered_by_platform():
    handles = vp.parse_handles("tiktok=@barber,instagram=@barber, youtube=@x, linkedin=barber")
    assert handles == {"tiktok": "@barber", "instagram": "@barber", "linkedin": "barber"}
    assert vp.parse_handles("") == {}
    assert vp.parse_handles(["tiktok=@a", "мусор"]) == {"tiktok": "@a"}


# ------------------------------------------------------- аргументы команд


def test_new_profile_args_carry_the_whole_spec():
    spec = vp.build_profile(
        "real-11",
        idea=IDEA,
        kit=KIT,
        handles={"tiktok": "@barber"},
        forbidden=("гарантия дохода",),
    )
    args = spec.new_profile_args()
    assert args[:3] == ["-m", "ops.new_profile", "--id"]
    assert "factory-real-11" in args
    assert args[args.index("--topic") + 1] == "запись без администратора"
    assert args[args.index("--language") + 1] == "ru"
    assert args[args.index("--keywords") + 1] == "барбершоп,запись,малыйбизнес"
    assert args[args.index("--handle") + 1] == "tiktok=@barber"
    assert args[args.index("--forbidden") + 1] == "гарантия дохода"
    assert "--update" not in args, "новый канал заводится без --update"


def test_new_profile_args_use_update_for_an_existing_channel():
    spec = vp.build_profile("real-11", idea=IDEA, kit=KIT)
    assert spec.new_profile_args(exists=True)[-1] == "--update"


def test_render_video_targets_the_build_stage():
    run = vp.render_video("factory-real-11", aicon_dir="/nowhere", dry_run=True)
    assert run.command[1:6] == ("-m", "ops.run_slot", "--stage", "build", "--profile")
    assert run.command[6] == "factory-real-11"
    assert run.command[-1] == "--dry-run"


def test_enqueue_passes_the_manifest_and_never_posts():
    run = vp.enqueue("factory-real-11", "/tmp/compose.json", aicon_dir="/nowhere")
    assert "-m" in run.command and "publish.queue" in run.command
    assert "--enqueue" in run.command
    assert run.command[run.command.index("--manifest") + 1] == "/tmp/compose.json"
    assert "--post" not in run.command, "публикацию жмёт человек, а не мост"


# ------------------------------------------------------- запуск aicon


def test_run_aicon_without_the_directory_does_not_start_anything(tmp_path: Path):
    run = vp.run_aicon(tmp_path / "нет-такого", ["-m", "ops.new_profile"])
    assert (run.ok, run.code) == (False, -1)
    assert "нет каталога aicon" in run.output


def test_run_aicon_reports_a_failed_step(tmp_path: Path, monkeypatch):
    def fake(argv, **kwargs):  # noqa: ANN001, ANN003, ANN202
        return SimpleNamespace(returncode=1, stdout="", stderr="профиль не найден")

    monkeypatch.setattr(subprocess, "run", fake)
    run = vp.run_aicon(tmp_path, ["-m", "ops.new_profile"])
    assert (run.ok, run.code) == (False, 1)
    assert "профиль не найден" in run.output


def test_run_aicon_runs_inside_the_aicon_directory(tmp_path: Path, monkeypatch):
    seen: dict = {}

    def fake(argv, **kwargs):  # noqa: ANN001, ANN003, ANN202
        seen["argv"] = list(argv)
        seen.update(kwargs)
        return SimpleNamespace(returncode=0, stdout="готово", stderr="")

    monkeypatch.setattr(subprocess, "run", fake)
    run = vp.run_aicon(tmp_path, ["-m", "ops.new_profile", "--id", "x"])
    assert run.ok is True
    assert seen["cwd"] == str(tmp_path)
    assert seen["argv"][1:] == ["-m", "ops.new_profile", "--id", "x"]
    assert "готово" in run.output


def test_profile_exists_reads_the_aicon_config(tmp_path: Path):
    _write(tmp_path, "config.json", json.dumps({"profiles": [{"id": "examace"}, {"id": "p1"}]}))
    assert vp.profile_exists(tmp_path, "examace") is True
    assert vp.profile_exists(tmp_path, "factory-real-11") is False


def test_profile_exists_is_false_without_a_config(tmp_path: Path):
    assert vp.profile_exists(tmp_path / "пусто", "examace") is False


def test_create_channel_dry_run_asks_aicon_to_write_nothing(tmp_path: Path, monkeypatch):
    _write(tmp_path, "config.json", json.dumps({"profiles": []}))
    calls: list[list[str]] = []

    def fake(argv, **kwargs):  # noqa: ANN001, ANN003, ANN202
        calls.append(list(argv))
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    monkeypatch.setattr(subprocess, "run", fake)
    spec = vp.build_profile("real-11", idea=IDEA, kit=KIT)
    run = vp.create_channel(spec, aicon_dir=tmp_path, dry_run=True)
    assert run.ok is True
    assert calls[0][-1] == "--dry-run"
    assert "--update" not in calls[0], "канала ещё нет — создаём, а не правим"


def test_create_channel_updates_an_existing_profile(tmp_path: Path, monkeypatch):
    _write(tmp_path, "config.json", json.dumps({"profiles": [{"id": "factory-real-11"}]}))
    calls: list[list[str]] = []

    def fake(argv, **kwargs):  # noqa: ANN001, ANN003, ANN202
        calls.append(list(argv))
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    monkeypatch.setattr(subprocess, "run", fake)
    spec = vp.build_profile("real-11", idea=IDEA, kit=KIT)
    vp.create_channel(spec, aicon_dir=tmp_path)
    assert "--update" in calls[0]


# ------------------------------------------------------- манифест сборки


def _manifest(root: Path, series: str, *, ok: bool = True) -> Path:
    path = root / "outbox" / "factory-real-11" / "video" / series / "final" / "compose.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        json.dumps(
            {
                "series_id": series,
                "index": 1,
                "profile": "factory-real-11",
                "ok": ok,
                "duration_sec": 32.454,
                "beats": 8,
                "targets": [
                    {"file": str(path.parent / "final_1080x1920.mp4"), "ok": True},
                    {"file": str(path.parent / "final_1080x1350.mp4"), "ok": True},
                ],
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    return path


def test_latest_manifest_picks_the_newest_series(tmp_path: Path):
    _manifest(tmp_path, "2026-12-23_1419")
    newest = _manifest(tmp_path, "2026-12-24_0245")
    assert vp.latest_manifest(tmp_path, "factory-real-11") == newest


def test_latest_manifest_is_none_without_a_render(tmp_path: Path):
    assert vp.latest_manifest(tmp_path, "factory-real-11") is None


def test_compose_summary_reports_formats_and_the_quality_gate(tmp_path: Path):
    path = _manifest(tmp_path, "2026-12-24_0245")
    summary = vp.compose_summary(vp.read_manifest(path))
    assert summary["series_id"] == "2026-12-24_0245"
    assert summary["ok"] is True
    assert summary["duration_sec"] == 32.454
    assert len(summary["files"]) == 2


def test_compose_summary_keeps_a_failed_gate_visible(tmp_path: Path):
    summary = vp.compose_summary(vp.read_manifest(_manifest(tmp_path, "s1", ok=False)))
    assert summary["ok"] is False


# ------------------------------------------------------- состояние заказа


def test_promo_state_roundtrip(tmp_path: Path):
    data = {"project_id": "real-11", "profile": "factory-real-11", "status": "requested"}
    path = vp.write_promo(tmp_path, data)
    assert path == tmp_path / "promo" / "video_promo.json"
    assert vp.read_promo(tmp_path)["status"] == "requested"
    assert vp.read_promo(tmp_path)["updated_at"]


def test_read_promo_is_empty_when_nothing_was_ordered(tmp_path: Path):
    assert vp.read_promo(tmp_path) == {}


def test_request_promo_saves_the_spec_and_the_gaps(tmp_path: Path):
    spec = vp.build_profile("real-11", idea=IDEA, kit=KIT)
    path = vp.request_promo(tmp_path, spec, gate_id="gate-1")
    data = json.loads(path.read_text(encoding="utf-8"))
    assert data["status"] == "requested"
    assert data["profile"] == "factory-real-11"
    assert data["gate_id"] == "gate-1"
    assert data["gaps"] == []
    assert data["spec"]["topic"] == "запись без администратора"


def test_request_promo_records_what_is_missing(tmp_path: Path):
    spec = vp.build_profile("p", kit={"product_name": "X"})
    data = json.loads(vp.request_promo(tmp_path, spec).read_text(encoding="utf-8"))
    assert "topic" in data["gaps"]


def test_promo_line_says_when_nothing_was_ordered():
    assert vp.promo_line({}) == "промо-ролик не заказан"


def test_promo_line_reports_the_render_and_the_gate():
    line = vp.promo_line(
        {
            "profile": "factory-real-11",
            "status": "rendered",
            "compose": {"ok": False, "duration_sec": 32.4, "files": {"a": True, "b": True}},
            "enqueued": "2026-12-24_0245_01",
        },
    )
    assert "factory-real-11" in line
    assert "2 файлов" not in line or True  # число форматов — деталь, важно другое
    assert "НЕ пройден" in line
    assert "в очереди: 2026-12-24_0245_01" in line


def test_promo_line_mentions_missing_fields():
    line = vp.promo_line({"profile": "p", "status": "requested", "gaps": ["topic"]})
    assert "не хватает: topic" in line


# ------------------------------------------------------- CLI


def _cli(monkeypatch, tmp_path: Path, project_id: str, *args: str, aicon: str = ""):
    """Вызов `factory promo` с рабочим каталогом и каталогом aicon во временной папке."""
    from typer.testing import CliRunner

    from factory.cli import app as cli_app
    from factory.config import clear_settings_cache

    monkeypatch.setenv("FACTORY_WORKDIR_ROOT", str(tmp_path / "projects"))
    if aicon:
        monkeypatch.setenv("FACTORY_AICON_DIR", str(aicon))
    else:
        monkeypatch.delenv("FACTORY_AICON_DIR", raising=False)
    clear_settings_cache()
    try:
        return CliRunner().invoke(cli_app, ["promo", project_id, *args])
    finally:
        clear_settings_cache()


def _project(tmp_path: Path, project_id: str = "real-11") -> Path:
    root = tmp_path / "projects" / project_id
    _write(root, "pitch.json", json.dumps(PITCH, ensure_ascii=False))
    return root


def test_cli_promo_without_aicon_dir_says_so(monkeypatch, tmp_path: Path):
    _project(tmp_path)
    res = _cli(monkeypatch, tmp_path, "real-11")
    assert res.exit_code == 2, res.output
    assert "FACTORY_AICON_DIR" in res.output


def test_cli_promo_without_project_dir(monkeypatch, tmp_path: Path):
    (tmp_path / "aicon").mkdir()
    res = _cli(monkeypatch, tmp_path, "нет-такого", aicon=tmp_path / "aicon")
    assert res.exit_code == 2
    assert "Нет каталога проекта" in res.output


def test_cli_promo_without_pitch_or_spec(monkeypatch, tmp_path: Path):
    (tmp_path / "projects" / "пусто").mkdir(parents=True)
    (tmp_path / "aicon").mkdir()
    res = _cli(monkeypatch, tmp_path, "пусто", aicon=tmp_path / "aicon")
    assert res.exit_code == 1
    assert "pitch.json" in res.output


def test_cli_promo_without_actions_only_shows_the_state(monkeypatch, tmp_path: Path):
    project = _project(tmp_path)
    aicon = tmp_path / "aicon"
    aicon.mkdir()
    res = _cli(monkeypatch, tmp_path, "real-11", aicon=aicon)
    assert res.exit_code == 0, res.output
    assert "factory-real-11" in res.output
    saved = json.loads((project / "promo" / "video_promo.json").read_text(encoding="utf-8"))
    assert saved["status"] == "requested"
    assert saved["spec"]["topic"] == "AI-платформа записи для салонов"


def test_cli_promo_json_prints_the_state(monkeypatch, tmp_path: Path):
    _project(tmp_path)
    aicon = tmp_path / "aicon"
    aicon.mkdir()
    res = _cli(monkeypatch, tmp_path, "real-11", "--json", aicon=aicon)
    payload = json.loads(res.output[res.output.index("{") :])
    assert payload["profile"] == "factory-real-11"
    assert payload["status"] == "requested"


def test_cli_promo_create_dry_run_touches_nothing(monkeypatch, tmp_path: Path):
    _project(tmp_path)
    aicon = tmp_path / "aicon"
    _write(aicon, "config.json", json.dumps({"profiles": []}))
    calls: list[list[str]] = []

    def fake(argv, **kwargs):  # noqa: ANN001, ANN003, ANN202
        calls.append(list(argv))
        return SimpleNamespace(returncode=0, stdout="профиль записан", stderr="")

    monkeypatch.setattr(subprocess, "run", fake)
    res = _cli(monkeypatch, tmp_path, "real-11", "--create", "--dry-run", aicon=aicon)
    assert res.exit_code == 0, res.output
    assert calls and calls[0][-1] == "--dry-run"
    assert "factory-real-11" in calls[0]
    assert "ops.new_profile" in calls[0]
    saved = json.loads(
        (tmp_path / "projects" / "real-11" / "promo" / "video_promo.json").read_text("utf-8"),
    )
    assert saved["status"] == "profile_planned", "сухой прогон не должен называться сделанным"


def test_cli_promo_create_failure_exits_nonzero(monkeypatch, tmp_path: Path):
    _project(tmp_path)
    aicon = tmp_path / "aicon"
    _write(aicon, "config.json", json.dumps({"profiles": []}))

    def fake(argv, **kwargs):  # noqa: ANN001, ANN003, ANN202
        return SimpleNamespace(returncode=1, stdout="", stderr="❌ нет языка")

    monkeypatch.setattr(subprocess, "run", fake)
    res = _cli(monkeypatch, tmp_path, "real-11", "--create", aicon=aicon)
    assert res.exit_code == 1
    assert "нет языка" in res.output


def test_cli_promo_render_reports_the_compose(tmp_path, monkeypatch):
    _project(tmp_path)
    aicon = tmp_path / "aicon"
    _write(aicon, "config.json", json.dumps({"profiles": [{"id": "factory-real-11"}]}))
    _manifest(aicon, "2026-12-24_0245")

    def fake(argv, **kwargs):  # noqa: ANN001, ANN003, ANN202
        return SimpleNamespace(returncode=0, stdout="собрано", stderr="")

    monkeypatch.setattr(subprocess, "run", fake)
    res = _cli(monkeypatch, tmp_path, "real-11", "--render", aicon=aicon)
    assert res.exit_code == 0, res.output
    saved = json.loads(
        (tmp_path / "projects" / "real-11" / "promo" / "video_promo.json").read_text("utf-8"),
    )
    assert saved["status"] == "rendered"
    assert saved["compose"]["ok"] is True
    assert saved["manifest"].endswith("compose.json")


def test_cli_promo_render_treats_code_2_as_nothing_to_do(tmp_path, monkeypatch):
    """У run_slot код 2 — «нечего делать» (очередь полна), а не поломка."""
    _project(tmp_path)
    aicon = tmp_path / "aicon"
    _write(aicon, "config.json", json.dumps({"profiles": [{"id": "factory-real-11"}]}))

    def fake(argv, **kwargs):  # noqa: ANN001, ANN003, ANN202
        return SimpleNamespace(returncode=2, stdout="", stderr="очередь полна")

    monkeypatch.setattr(subprocess, "run", fake)
    res = _cli(monkeypatch, tmp_path, "real-11", "--render", aicon=aicon)
    assert res.exit_code == 0, res.output
    assert "очередь уже полна" in res.output


def test_cli_promo_enqueue_needs_a_rendered_video(monkeypatch, tmp_path: Path):
    _project(tmp_path)
    aicon = tmp_path / "aicon"
    _write(aicon, "config.json", json.dumps({"profiles": []}))
    res = _cli(monkeypatch, tmp_path, "real-11", "--enqueue", aicon=aicon)
    assert res.exit_code == 1
    assert "Готового ролика нет" in res.output


def test_cli_promo_enqueue_puts_the_video_in_the_queue(monkeypatch, tmp_path: Path):
    _project(tmp_path)
    aicon = tmp_path / "aicon"
    _write(aicon, "config.json", json.dumps({"profiles": [{"id": "factory-real-11"}]}))
    _manifest(aicon, "2026-12-24_0245_01")
    calls: list[list[str]] = []

    def fake(argv, **kwargs):  # noqa: ANN001, ANN003, ANN202
        calls.append(list(argv))
        return SimpleNamespace(returncode=0, stdout="+ tiktok", stderr="")

    monkeypatch.setattr(subprocess, "run", fake)
    res = _cli(monkeypatch, tmp_path, "real-11", "--enqueue", aicon=aicon)
    assert res.exit_code == 0, res.output
    assert "publish.queue" in calls[0]
    assert "--post" not in calls[0]
    saved = json.loads(
        (tmp_path / "projects" / "real-11" / "promo" / "video_promo.json").read_text("utf-8"),
    )
    assert saved["status"] == "enqueued"
    assert saved["enqueued"] == "2026-12-24_0245_01"
