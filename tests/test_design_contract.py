"""Приёмка макета внешним детерминированным судьёй (Design Contract Enforcer).

Покрывают три слоя интеграции:
  * контракт DCE (`tokens.json` + `rules.json`) собирается из `DesignSpec`
    детерминированно — без LLM и без ручного труда;
  * спека экрана (`artifact.spec`) собирается из узлов макета и содержит
    только компоненты контракта (гейту `forbidden` не на что жаловаться);
  * вердикт `dce` (pass/fail/error/skipped) парсится в `DceReport` и попадает
    в `state.design_contract`, в аудит и в отчёт верификатора.

Реальный `dce` (node + headless Chrome) в CI не запускается: бинарь подменяется
скриптом, который пишет фикстурный отчёт в `--out`.
"""

from __future__ import annotations

import json
import os
import re
import stat
from pathlib import Path

import pytest

from factory.agents.verifier import IndependentVerifier
from factory.domain.design import DesignNode, DesignSpec, DesignToken
from factory.domain.design_contract import DceDefect, DceGateResult, DceReport
from factory.domain.verification import VerificationReport
from factory.services.design_contract import (
    COLOR_ROLES,
    CONTRAST_LARGE,
    CONTRAST_TEXT,
    MAX_LENGTH,
    DceRunner,
    build_artifact_spec,
    build_contract,
    parse_report,
)

SCREEN = "Главная #1"

GREEN_REPORT = {
    "contract": "design-contract",
    "status": "pass",
    "screens": [
        {
            "screen": SCREEN,
            "baseline": "baseline/01-glavnaa",
            "report": {
                "gates": {
                    "status": "pass",
                    "results": [
                        {"gate": "forbidden", "status": "pass", "defects": []},
                        {"gate": "contrast", "status": "pass", "defects": []},
                    ],
                },
                "states": [{"id": "empty", "source": "harness", "status": "pass"}],
                "buildIssues": [],
            },
        }
    ],
}

RED_REPORT = {
    "contract": "design-contract",
    "status": "fail",
    "screens": [
        {
            "screen": SCREEN,
            "report": {
                "gates": {
                    "status": "fail",
                    "results": [
                        {"gate": "contrast", "status": "pass", "defects": []},
                        {
                            "gate": "spacing",
                            "status": "fail",
                            "defects": [
                                {
                                    "pointer": "/root/slots/children/0/props/padding",
                                    "message": "13px вне шкалы отступов",
                                }
                            ],
                        },
                    ],
                },
                "states": [{"id": "empty", "source": "harness", "status": "fail", "defects": []}],
                "buildIssues": [],
            },
        }
    ],
}


class _StubLLM:
    """LLM не нужен: судья детерминированный."""

    def complete_json(self, *args, **kwargs):  # pragma: no cover - не вызывается
        raise AssertionError("LLM не должен вызываться")


def _design(criteria: list[str] | None = None) -> DesignSpec:
    """Макет с токенами всех групп и экраном из трёх узлов."""
    tokens = [
        DesignToken(name="surface", value="#FFFFFF", kind="color"),
        DesignToken(name="text", value="#10151C", kind="color"),
        DesignToken(name="primary", value="#2563eb", kind="color"),
        DesignToken(name="xs", value="4px", kind="spacing"),
        DesignToken(name="md", value="16px", kind="spacing"),
        DesignToken(name="body", value="16px", kind="size"),
        DesignToken(name="title", value="32px", kind="size"),
        DesignToken(name="radius-md", value="8px", kind="radius"),
    ]
    screen = DesignNode(
        name="Главная",
        type="FRAME",
        width=1440,
        height=900,
        children=[
            DesignNode(name="Заголовок", type="TEXT", text="Сканировать документы", font_size=32),
            DesignNode(name="Подзаголовок", type="TEXT", text="я" * 400, font_size=16),
            DesignNode(
                name="Карточка",
                type="COMPONENT",
                children=[
                    DesignNode(name="Кнопка", type="TEXT", text="Начать", font_size=16),
                ],
            ),
        ],
    )
    return DesignSpec(
        title="Landing",
        tokens=tokens,
        screens=[screen],
        components=["Hero"],
        conformance_criteria=criteria or [],
    )


def _fake_dce(
    tmp_path: Path,
    report: dict | None,
    *,
    rc: int = 0,
    baseline_rc: int = 0,
) -> Path:
    """Фейковый `dce`: на `baseline` молчит, на `screens` копирует отчёт в `--out`."""
    payload = tmp_path / "fake-report.json"
    payload.write_text(json.dumps(report or {}, ensure_ascii=False), encoding="utf-8")
    copy = f'cp "{payload}" "$out"\n' if report is not None else ""
    script = tmp_path / "dce"
    script.write_text(
        "#!/bin/sh\n"
        f'if [ "$1" = "baseline" ]; then exit {baseline_rc}; fi\n'
        'out=""\n'
        "while [ $# -gt 0 ]; do\n"
        '  if [ "$1" = "--out" ]; then out="$2"; shift 2; continue; fi\n'
        "  shift\n"
        "done\n"
        + copy
        + f"exit {rc}\n",
        encoding="utf-8",
    )
    script.chmod(script.stat().st_mode | stat.S_IEXEC)
    return script


# ---------------------------------------------------------------- контракт


def _token_paths(tokens: dict, prefix: str = "") -> dict[str, dict]:
    """Вложенное дерево токенов -> `{путь: токен}`, как его читает DCE."""
    out: dict[str, dict] = {}
    for key, value in tokens.items():
        if key.startswith("$") or not isinstance(value, dict):
            continue
        path = f"{prefix}{key}"
        if "$value" in value:
            out[path] = value
        else:
            out.update(_token_paths(value, f"{path}."))
    return out


def _ratio(one: str, other: str) -> float:
    """Контраст WCAG 2.x: независимая от модуля проверка палитры."""

    def luminance(color: str) -> float:
        channels = [int(color[index : index + 2], 16) / 255 for index in (1, 3, 5)]
        linear = [
            channel / 12.92 if channel <= 0.03928 else ((channel + 0.055) / 1.055) ** 2.4
            for channel in channels
        ]
        return 0.2126 * linear[0] + 0.7152 * linear[1] + 0.0722 * linear[2]

    bright, dark = sorted((luminance(one), luminance(other)), reverse=True)
    return (bright + 0.05) / (dark + 0.05)


def test_contract_tokens_have_all_groups_and_roles():
    contract = build_contract(_design())
    tokens = contract.tokens
    for group in ("version", "color", "space", "fontSize", "radius", "shadow", "breakpoint"):
        assert group in tokens, f"схема контракта требует группу {group}"

    paths = _token_paths(tokens)
    for role in COLOR_ROLES:
        token = paths.get(f"color.{role}")
        assert token is not None, f"примитивы DCE читают цвет роли {role}"
        assert token["$type"] == "color"
        assert _ratio(token["$value"], token["$value"]) == 1.0
    # Цвет макета занял свою роль: белая поверхность и тёмный текст — как в макете.
    assert paths["color.surface.default"]["$value"] == "#FFFFFF"
    assert paths["color.accent.surface"]["$value"] == "#2563EB"
    # Размеры, тени и брейкпоинты — объекты DTCG: «голое» значение схема не примет.
    assert paths["space.md"] == {"$type": "dimension", "$value": "16px"}
    assert paths["fontSize.md"]["$value"] == "16px"
    assert paths["radius.md"]["$value"] == "8px"
    assert set(paths["shadow.sm"]["$value"]) == {
        "color",
        "offsetX",
        "offsetY",
        "blur",
        "spread",
    }
    assert paths["breakpoint.md"]["$value"] == "1024px"
    # Сборка детерминирована: одинаковый макет -> одинаковый хеш контракта.
    assert contract.digest() == build_contract(_design()).digest()


def test_contract_palette_is_contrast_safe():
    """Гейт `contrast` и axe-core не знают «примерно»: пары обязаны читаться."""
    paths = _token_paths(build_contract(_design()).tokens)

    def color(role: str) -> str:
        return paths[f"color.{role}"]["$value"]

    surfaces = ("surface.default", "surface.raised")
    for foreground in ("text.primary", "text.secondary", "text.danger", "accent.surface"):
        for surface in surfaces:
            assert _ratio(color(foreground), color(surface)) >= CONTRAST_TEXT, foreground
    assert _ratio(color("accent.on"), color("accent.surface")) >= CONTRAST_TEXT
    assert _ratio(color("text.danger"), color("danger.surface")) >= CONTRAST_TEXT
    for border in ("border.subtle", "border.strong"):
        for surface in surfaces:
            assert _ratio(color(border), color(surface)) >= CONTRAST_LARGE, border


def test_contract_color_pairs_are_two_segment_paths():
    """Схема требует `color.<группа>.<имя>`: плоский путь она не примет."""
    contract = build_contract(_design())
    paths = _token_paths(contract.tokens)
    pattern = re.compile(r"^color\.[a-z][A-Za-z0-9]*(\.[a-z][A-Za-z0-9]*)+$")
    pairs = [pair for item in contract.rules["components"] for pair in item.get("colorPairs", [])]
    assert pairs, "без пар цветов гейт contrast отвечает error, а не судит экран"
    for pair in pairs:
        for key in ("fg", "bg"):
            assert pattern.match(pair[key]), pair[key]
            assert pair[key] in paths, f"пара ссылается на неизвестный токен {pair[key]}"


def test_contract_required_states_split_by_owner():
    """Harness-owned (`empty`/`overflow`/`long-text`/`rtl`) + авторские `loading`/`error`."""
    required = build_contract(_design()).rules["requiredStates"]
    assert {item["id"] for item in required} == {
        "empty",
        "overflow",
        "long-text",
        "rtl",
        "loading",
        "error",
    }
    assert all(item["description"].strip() for item in required), (
        "состояние без описания человеку не прочитать"
    )


def test_contract_rules_have_required_keys():
    rules = build_contract(_design()).rules
    for key in ("version", "name", "components", "composition", "forbidden",
                "requiredStates", "spacing"):
        assert key in rules, f"в rules.json нет обязательного ключа {key}"
    # Без лимитов длины гейт `content` отвечает error, а не судит экран.
    assert rules["content"]["maxLength"]
    assert rules["content"]["placeholders"]
    assert rules["spacing"]["baseStep"] == "xs"
    assert rules["visual"]["maxDiffRatio"] == 0
    names = {item["name"] for item in rules["components"]}
    assert {"Box", "Stack", "Text", "Heading", "Card", "Divider", "Button"} <= names


def test_contract_reports_bad_token_values():
    design = DesignSpec(
        title="Bad tokens",
        tokens=[
            DesignToken(name="brand", value="синий", kind="color"),
            DesignToken(name="heading", value="Inter", kind="font"),
        ],
        screens=[DesignNode(name="Home", type="FRAME")],
    )
    contract = build_contract(design)
    assert any("не hex" in note for note in contract.notes)
    assert any("не входит" in note for note in contract.notes)
    # Без цветов макета палитра и шкалы всё равно полны: роль, которую примитив
    # читает по имени, не может остаться пустой — иначе спека не соберётся.
    assert contract.tokens["color"]
    assert contract.tokens["fontSize"]
    assert all(_token_paths(contract.tokens).get(f"color.{role}") for role in COLOR_ROLES)


# ---------------------------------------------------------------- спека экрана


def _walk(node: dict) -> list[dict]:
    out = [node]
    for child in (node.get("slots") or {}).get("children", []):
        out.extend(_walk(child))
    return out


def test_artifact_spec_uses_only_contract_components():
    design = _design()
    contract = build_contract(design)
    spec = build_artifact_spec(design, design.screens[0], index=0, contract=contract)

    assert spec["version"] == contract.rules["version"]
    assert spec["root"]["component"] == "Box"
    allowed = {item["name"] for item in contract.rules["components"]}
    nodes = _walk(spec["root"])
    assert nodes, "спека пустая"
    for node in nodes:
        assert node["component"] in allowed, node["component"]
        assert node["intent"].strip(), "intent обязателен для DCE"
        assert "style" not in node.get("props", {}), "инлайн-стили запрещены контрактом"


def test_artifact_spec_token_values_have_no_group_prefix():
    """`validateSpec` приписывает `tokenGroup` сам: пишем `tone: "text.primary"`."""
    design = _design()
    contract = build_contract(design)
    spec = build_artifact_spec(design, design.screens[0], index=0, contract=contract)
    tokens = _token_paths(contract.tokens)
    components = {item["name"]: item for item in contract.rules["components"]}
    for node in _walk(spec["root"]):
        declared = components[node["component"]]["props"]
        for key, value in (node.get("props") or {}).items():
            prop = declared[key]
            if prop["type"] != "tokenRef":
                continue
            assert isinstance(value, str)
            assert f"{prop['tokenGroup']}.{value}" in tokens, (node["component"], key, value)


def test_artifact_spec_truncates_text_to_contract_limit():
    design = _design()
    contract = build_contract(design)
    spec = build_artifact_spec(design, design.screens[0], index=0, contract=contract)
    values = [
        node["props"]["value"]
        for node in _walk(spec["root"])
        if "value" in (node.get("props") or {})
    ]
    assert values, "в спеке нет текстовых узлов"
    assert all(len(v) <= MAX_LENGTH["Text"] for v in values)
    assert any("Сканировать документы" in v for v in values)


def test_artifact_spec_authors_loading_and_error_states():
    """Авторские состояния: вариант на каждое не-harness состояние контракта."""
    design = _design()
    contract = build_contract(design)
    spec = build_artifact_spec(design, design.screens[0], index=0, contract=contract)

    harness = {"empty", "overflow", "long-text", "rtl"}
    required = {item["id"] for item in contract.rules["requiredStates"]}
    authored = set(spec["states"])
    assert authored == required - harness, (
        "объявленное в контракте состояние без варианта в спеке даёт гейту states "
        "нечего проверять"
    )

    allowed = {item["name"] for item in contract.rules["components"]}
    components = {item["name"]: item for item in contract.rules["components"]}
    tokens = _token_paths(contract.tokens)
    shapes = {json.dumps(spec["root"], sort_keys=True, ensure_ascii=False)}
    for state_id, variant in spec["states"].items():
        assert variant["name"].strip(), f"у состояния {state_id} нет человеческого имени"
        assert variant["root"]["component"] == "Box", "корень варианта — Box под правилом $root"
        dumped = json.dumps(variant["root"], sort_keys=True, ensure_ascii=False)
        assert dumped not in shapes, (
            f"вариант {state_id} повторяет основную спеку или другое состояние — "
            "DCE отвергает такое как «состояние не описано»"
        )
        shapes.add(dumped)
        for node in _walk(variant["root"]):
            assert node["component"] in allowed, node["component"]
            assert node["intent"].strip(), "intent обязателен и в варианте состояния"
            for key, value in (node.get("props") or {}).items():
                prop = components[node["component"]]["props"][key]
                if prop["type"] != "tokenRef":
                    continue
                assert f"{prop['tokenGroup']}.{value}" in tokens, (state_id, key, value)


# ---------------------------------------------------------------- разбор отчёта


def test_parse_report_green():
    report = parse_report(GREEN_REPORT, exit_code=0, project_id="p1")
    assert report.verdict == "pass"
    assert report.has_verdict() is True
    assert report.conformance_pct() == 100.0
    assert report.defect_count() == 0
    assert report.screens == [SCREEN]
    assert report.states and report.states[0].state_id == "empty"
    assert "гейтов пройдено 2 из 2" in report.summary_line()


def test_parse_report_red_keeps_pointers():
    report = parse_report(RED_REPORT, exit_code=1, project_id="p1")
    assert report.verdict == "fail"
    assert report.has_verdict() is True
    assert report.conformance_pct() == 50.0
    assert report.defect_count() == 1
    blocking = report.blocking_gates()
    assert [gate.gate for gate in blocking] == ["spacing"]
    defect = blocking[0].defects[0]
    assert defect.pointer == "/root/slots/children/0/props/padding"
    assert blocking[0].screen == SCREEN


def test_parse_report_error_is_not_green():
    """`error` — проверка не состоялась. Это не «зелёный» и не вердикт о макете."""
    raw = {
        "screens": [
            {
                "screen": SCREEN,
                "report": {
                    "gates": {
                        "results": [
                            {"gate": "visual-diff", "status": "error",
                             "blame": "harness", "defects": []},
                        ]
                    }
                },
            }
        ]
    }
    report = parse_report(raw, exit_code=2, project_id="p1")
    assert report.verdict == "error"
    assert report.has_verdict() is False
    assert report.blocking_gates()[0].blame == "harness"


def test_parse_report_without_gates_has_no_verdict():
    report = parse_report({}, exit_code=1, project_id="p1")
    assert report.verdict == "error"
    assert report.has_verdict() is False
    assert report.reason, "причина отсутствия вердикта должна быть видна человеку"


# ---------------------------------------------------------------- запуск dce


def test_runner_skips_when_disabled(tmp_path):
    report = DceRunner(enabled=False).run(tmp_path, _design(), project_id="p1")
    assert report.verdict == "skipped"
    assert "выключена" in report.reason
    assert not (tmp_path / DceRunner.CONTRACT_DIR).exists(), "входы не пишутся без прогона"


def test_runner_skips_when_binary_missing(tmp_path):
    report = DceRunner(binary=str(tmp_path / "нет-такого-dce")).run(
        tmp_path, _design(), project_id="p1"
    )
    assert report.verdict == "skipped"
    assert "не найден" in report.reason


def test_runner_writes_inputs_and_parses_fake_report(tmp_path):
    workdir = tmp_path / "proj"
    workdir.mkdir()
    runner = DceRunner(binary=str(_fake_dce(tmp_path, GREEN_REPORT)), timeout_seconds=30)
    report = runner.run(workdir, _design(), project_id="p42")

    assert report.verdict == "pass"
    assert report.project_id == "p42"
    assert report.has_verdict() is True
    assert report.contract_hash, "хеш контракта нужен, чтобы видеть, против чего судили"
    assert report.duration_ms >= 0

    contract_dir = workdir / DceRunner.CONTRACT_DIR
    assert (contract_dir / "tokens.json").is_file()
    assert (contract_dir / "rules.json").is_file()
    manifest = json.loads((contract_dir / "manifest.json").read_text(encoding="utf-8"))
    assert len(manifest["screens"]) == 1
    entry = manifest["screens"][0]
    assert (contract_dir / entry["spec"]).is_file(), "спека экрана не записана"
    assert entry["baseline"].startswith("baseline/")
    assert (contract_dir / DceRunner.REPORT_NAME).is_file()


def test_runner_reports_failed_baseline(tmp_path):
    workdir = tmp_path / "proj"
    workdir.mkdir()
    runner = DceRunner(binary=str(_fake_dce(tmp_path, GREEN_REPORT, baseline_rc=2)))
    report = runner.run(workdir, _design(), project_id="p1")
    assert report.verdict == "error"
    assert "эталон не снят" in report.reason
    assert report.exit_code == 2


def test_runner_reports_missing_report_file(tmp_path):
    workdir = tmp_path / "proj"
    workdir.mkdir()
    # Бинарь отработал «вхолостую»: файла отчёта нет.
    runner = DceRunner(binary=str(_fake_dce(tmp_path, None, rc=1)))
    report = runner.run(workdir, _design(), project_id="p1")
    assert report.verdict == "error"
    assert "отчёт dce не прочитан" in report.reason


def _baseline_dce(tmp_path: Path, report: dict, *, marker: Path) -> Path:
    """Фейковый `dce`, который отмечает вызов `baseline` файлом-маркером."""
    payload = tmp_path / "fake-report.json"
    payload.write_text(json.dumps(report, ensure_ascii=False), encoding="utf-8")
    script = tmp_path / "dce-baseline"
    script.write_text(
        "#!/bin/sh\n"
        'if [ "$1" = "baseline" ]; then\n'
        f'  : > "{marker}"\n'
        "  exit 0\n"
        "fi\n"
        'out=""\n'
        "while [ $# -gt 0 ]; do\n"
        '  if [ "$1" = "--out" ]; then out="$2"; shift 2; continue; fi\n'
        "  shift\n"
        "done\n"
        f'cp "{payload}" "$out"\n'
        "exit 0\n",
        encoding="utf-8",
    )
    script.chmod(script.stat().st_mode | stat.S_IEXEC)
    return script


def _seed_baseline(workdir: Path, design: DesignSpec) -> Path:
    """Положить в workdir уже снятый эталон: `fingerprint.json` в каталоге экрана."""
    runner = DceRunner()
    contract_dir = workdir / DceRunner.CONTRACT_DIR
    for path in runner._baseline_dirs(contract_dir, design):
        path.mkdir(parents=True, exist_ok=True)
        (path / runner.FINGERPRINT_NAME).write_text("{}", encoding="utf-8")
    return contract_dir


def test_runner_reuses_frozen_baseline(tmp_path):
    """Готовый эталон не переснимается: спека сравнивается с ним, а не сама с собой."""
    workdir = tmp_path / "proj"
    workdir.mkdir()
    design = _design()
    contract_dir = _seed_baseline(workdir, design)
    marker = tmp_path / "baseline-called"

    runner = DceRunner(binary=str(_baseline_dce(tmp_path, GREEN_REPORT, marker=marker)))
    report = runner.run(workdir, design, project_id="p1")

    assert report.verdict == "pass"
    assert not marker.exists(), (
        "эталон переснят без --rebaseline: visual-diff судил бы спеку саму с собой"
    )
    assert any("взят из прошлого прогона" in note for note in report.build_issues)
    assert not (contract_dir / DceRunner.BASELINE_STAMP).exists(), (
        "отпечаток пишется только при съёмке эталона"
    )


def test_runner_rebaseline_resnaps_baseline(tmp_path):
    """`rebaseline=True` — единственный способ переснять эталон."""
    workdir = tmp_path / "proj"
    workdir.mkdir()
    design = _design()
    contract_dir = _seed_baseline(workdir, design)
    marker = tmp_path / "baseline-called"

    runner = DceRunner(
        binary=str(_baseline_dce(tmp_path, GREEN_REPORT, marker=marker)), rebaseline=True
    )
    report = runner.run(workdir, design, project_id="p1")

    assert marker.exists(), "эталон не переснят по явному требованию"
    assert any("снят заново" in note for note in report.build_issues)
    assert (contract_dir / DceRunner.BASELINE_STAMP).is_file(), "отпечаток спек не записан"


def test_runner_marks_design_changed_after_baseline(tmp_path):
    """Макет изменился после эталона — человек видит это в замечаниях прогона."""
    workdir = tmp_path / "proj"
    workdir.mkdir()
    design = _design()
    contract_dir = _seed_baseline(workdir, design)
    (contract_dir / DceRunner.BASELINE_STAMP).write_text("старый-макет", encoding="utf-8")
    marker = tmp_path / "baseline-called"

    runner = DceRunner(binary=str(_baseline_dce(tmp_path, GREEN_REPORT, marker=marker)))
    report = runner.run(workdir, design, project_id="p1")

    assert not marker.exists(), "изменение макета не повод молча переснимать эталон"
    assert any("макет изменился после снятия эталона" in note for note in report.build_issues)
    assert any("--rebaseline" in note for note in report.build_issues)


# ---------------------------------------------------------------- узел DESIGN


class _Deps:
    """Минимальный носитель настроек приёмки (без графа и сервисов)."""

    def __init__(self, dce_bin: str, enabled: bool = True):
        self.design_contract_enabled = enabled
        self.dce_bin = dce_bin
        self.dce_widths = "320,768"
        self.dce_timeout_seconds = 30.0


def test_design_contract_check_is_off_by_default(tmp_path):
    from factory.graph.nodes import _design_contract_check

    deps = _Deps(dce_bin=str(tmp_path / "dce"), enabled=False)
    assert _design_contract_check(deps, tmp_path, _design(), "p1") is None


def test_design_contract_check_returns_verdict_dict(tmp_path):
    from factory.graph.nodes import _design_contract_check

    workdir = tmp_path / "proj"
    workdir.mkdir()
    deps = _Deps(dce_bin=str(_fake_dce(tmp_path, RED_REPORT, rc=1)))
    verdict = _design_contract_check(deps, workdir, _design(), "p1")

    assert verdict is not None
    assert verdict["verdict"] == "fail"
    assert verdict["gates"][0]["gate"] == "contrast"
    # Узел обязан пережить любой исход приёмки: dict пригоден для чекпоинта.
    assert json.dumps(verdict, ensure_ascii=False)


def test_design_contract_check_never_raises(tmp_path):
    from factory.graph.nodes import _design_contract_check

    deps = _Deps(dce_bin=str(tmp_path / "dce"))
    deps.dce_widths = ""  # без --widths
    verdict = _design_contract_check(deps, tmp_path, _design(), "p1")
    # Бинаря нет -> skipped (нет вердикта), а не исключение и не «зелёный».
    assert verdict is not None
    assert verdict["verdict"] == "skipped"


# ---------------------------------------------------------------- верификатор


def _verifier(tmp_path: Path) -> IndependentVerifier:
    return IndependentVerifier(_StubLLM(), workdir=tmp_path)


def test_verifier_takes_conformance_from_dce(tmp_path):
    report = VerificationReport(project_id="p1")
    red = DceReport(
        verdict="fail",
        gates=[
            DceGateResult(gate="contrast", status="pass"),
            DceGateResult(
                gate="spacing",
                status="fail",
                screen=SCREEN,
                defects=[DceDefect(pointer="/root/props/padding", message="13px вне шкалы")],
            ),
        ],
    )
    _verifier(tmp_path)._check_design(report, _design(), red)

    assert "design:contract" in report.checks_run
    assert report.design_conformance_pct == 50.0
    assert report.design_contract["verdict"] == "fail"
    errors = [f for f in report.findings if f.severity == "error"]
    assert errors, "красный гейт обязан блокировать"
    assert "spacing" in errors[0].title
    assert any("/root/props/padding" in f.detail for f in errors)
    assert report.compute_verdict().verdict == "failed"


def test_verifier_green_contract_passes(tmp_path):
    report = VerificationReport(project_id="p1")
    green = DceReport(
        verdict="pass",
        gates=[
            DceGateResult(gate="contrast", status="pass"),
            DceGateResult(gate="spacing", status="pass"),
        ],
    )
    _verifier(tmp_path)._check_design(report, _design(), green)

    assert report.design_conformance_pct == 100.0
    assert not [f for f in report.findings if f.severity == "error"]
    assert report.compute_verdict().verdict == "passed"


def test_verifier_legacy_criteria_are_only_info_when_dce_judged(tmp_path):
    """Когда судил DCE, grep-критерии макета — справка, а не приговор."""
    report = VerificationReport(project_id="p1")
    green = DceReport(verdict="pass", gates=[DceGateResult(gate="contrast", status="pass")])
    _verifier(tmp_path)._check_design(
        report, _design(criteria=["наличие <form>"]), green
    )

    criteria = [f for f in report.findings if f.title == "Несоответствие макету"]
    assert criteria and all(f.severity == "info" for f in criteria)
    assert report.design_conformance_pct == 100.0, "процент берётся из DCE"
    assert report.compute_verdict().verdict == "passed"


def test_verifier_warns_when_contract_not_produced(tmp_path):
    report = VerificationReport(project_id="p1")
    skipped = DceReport(verdict="skipped", reason="dce не найден")
    _verifier(tmp_path)._check_design(report, _design(), skipped)

    warnings = [f for f in report.findings if f.title == "Приёмка макета не состоялась"]
    assert warnings and warnings[0].severity == "warning"
    assert "не найден" in warnings[0].detail
    assert "design:contract" not in report.checks_run


def test_verifier_without_contract_keeps_old_behaviour(tmp_path):
    """Проект без установленного dce не остаётся вовсе без проверки макета."""
    report = VerificationReport(project_id="p1")
    _verifier(tmp_path)._check_design(report, _design(), None)
    assert "design:conformance" in report.checks_run
    assert report.design_contract is None


@pytest.mark.parametrize("verdict,expected", [("pass", "passed"), ("fail", "failed")])
def test_verify_accepts_contract_kwarg(tmp_path, verdict, expected):
    gates = (
        [DceGateResult(gate="contrast", status="pass")]
        if verdict == "pass"
        else [DceGateResult(gate="contrast", status="fail")]
    )
    report = _verifier(tmp_path).verify(
        None,
        None,
        None,
        _design(),
        attempt=1,
        design_contract=DceReport(verdict=verdict, gates=gates),
    )
    assert report.design_contract["verdict"] == verdict
    design_errors = [f for f in report.findings if f.area == "design" and f.severity == "error"]
    assert bool(design_errors) is (verdict == "fail")
    assert report.verdict == expected


# ---------------------------------------------------------------- граф целиком


@pytest.fixture()
def mock_env(tmp_path):
    """Изолированное окружение фабрики: mock-LLM, свои каталоги и бд."""
    keys = (
        "FACTORY_ENV",
        "FACTORY_LLM_BACKEND",
        "FACTORY_AUTO_APPROVE_GATES",
        "FACTORY_CHECKPOINT_DB_PATH",
        "FACTORY_WORKDIR_ROOT",
        "FACTORY_GATES_DIR",
        "FACTORY_DESIGN_CONTRACT_ENABLED",
        "FACTORY_DCE_BIN",
        "FACTORY_DCE_REBASELINE",
    )
    os.environ["FACTORY_ENV"] = "test"
    os.environ["FACTORY_LLM_BACKEND"] = "mock"
    os.environ["FACTORY_AUTO_APPROVE_GATES"] = "true"
    os.environ["FACTORY_CHECKPOINT_DB_PATH"] = str(tmp_path / "ckpt.sqlite3")
    os.environ["FACTORY_WORKDIR_ROOT"] = str(tmp_path / "projects")
    os.environ["FACTORY_GATES_DIR"] = str(tmp_path / "gates")
    from factory.config import clear_settings_cache

    clear_settings_cache()
    yield tmp_path
    for key in keys:
        os.environ.pop(key, None)
    clear_settings_cache()


def test_pipeline_records_contract_verdict(mock_env):
    """Флаг FACTORY_DESIGN_CONTRACT_ENABLED прокинут до узла и до верификатора."""
    os.environ["FACTORY_DESIGN_CONTRACT_ENABLED"] = "true"
    os.environ["FACTORY_DCE_BIN"] = str(_fake_dce(mock_env, GREEN_REPORT))
    from factory.config import clear_settings_cache

    clear_settings_cache()
    from factory.graph.builder import create_factory_graph

    graph = create_factory_graph()
    try:
        out = graph.run("dcetest", initial={"project_id": "dcetest", "thread_id": "dcetest"})
        contract = out.get("design_contract") or {}
        assert contract.get("verdict") == "pass", "вердикт приёмки не доехал до state"
        assert any(
            "design contract: pass" in line for line in out.get("audit_log", [])
        ), "вердикт приёмки не попал в аудит"
        report = out.get("verification_report") or {}
        assert report.get("design_contract", {}).get("verdict") == "pass"
        assert report.get("design_conformance_pct") == 100.0
    finally:
        graph.close()


# ---------------------------------------------------------------- CLI dce-check


def _project_with_design(root: Path, project_id: str) -> Path:
    """Проект с макетом на диске: команда `dce-check` берёт `design.json` оттуда."""
    workdir = root / project_id
    workdir.mkdir(parents=True, exist_ok=True)
    (workdir / "design.json").write_text(_design().model_dump_json(), encoding="utf-8")
    return workdir


def _cli_dce_check(tmp_path: Path, project_id: str, report: dict, rc: int, *args: str):
    """Вызов `factory dce-check` с подменённым `dce`."""
    from typer.testing import CliRunner

    from factory.cli import app as cli_app
    from factory.config import clear_settings_cache

    os.environ["FACTORY_DCE_BIN"] = str(_fake_dce(tmp_path, report, rc=rc))
    clear_settings_cache()
    return CliRunner().invoke(cli_app, ["dce-check", project_id, *args])


def test_cli_dce_check_passes_on_green_report(mock_env):
    _project_with_design(mock_env / "projects", "p-cli")
    res = _cli_dce_check(mock_env, "p-cli", GREEN_REPORT, 0)
    assert res.exit_code == 0, res.output
    assert "pass" in res.output


def test_cli_dce_check_fails_on_red_report(mock_env):
    _project_with_design(mock_env / "projects", "p-red")
    res = _cli_dce_check(mock_env, "p-red", RED_REPORT, 1)
    assert res.exit_code == 1, "красный макет не должен выходить нулём"
    assert "fail" in res.output


def test_cli_dce_check_requires_design_on_disk(mock_env):
    from typer.testing import CliRunner

    from factory.cli import app as cli_app
    from factory.config import clear_settings_cache

    os.environ["FACTORY_DCE_BIN"] = str(_fake_dce(mock_env, GREEN_REPORT))
    clear_settings_cache()
    res = CliRunner().invoke(cli_app, ["dce-check", "нет-такого-проекта"])
    assert res.exit_code == 2
    assert "Нет макета" in res.output


def test_cli_dce_check_prints_json(mock_env):
    _project_with_design(mock_env / "projects", "p-json")
    res = _cli_dce_check(mock_env, "p-json", GREEN_REPORT, 0, "--json")
    assert res.exit_code == 0, res.output
    # Лог прогона идёт в тот же поток вывода: JSON начинается с первой скобки.
    payload = json.loads(res.output[res.output.index("{") :])
    assert payload["verdict"] == "pass"
    assert payload["gates"], "в JSON-отчёте нет гейтов"
