"""L85: мобильная адаптация продукта — узкий экран, а не десктоп в миниатюре.

Что проверяется:

* что именно считается «нужна адаптация» (`needs_mobile`) и что план продукта
  получает требование (viewport, медиа-запросы, один столбец, цели 44 px, поля
  16 px, без фиксированных ширин шире телефона);
* что `ensure()` дописывает `mobile.css` и патчит страницы, ничего не перетирая,
  идемпотентен, ставит `<link>` последним и работает с вложенными страницами;
* что разбор CSS честный: `@media` отделяется от плоских правил, широкая
  ширина смягчается переопределением в медиа-блоке или глобальным
  предохранителем `* { max-width }`, а `max-width: 1280px` — не «фиксированная
  ширина»;
* что `check_mobile()` видит пропуски (нет viewport, нет медиа-правил, широкая
  фиксированная ширина, поле ввода меньше 16 px), не считает служебное превью
  макета страницей продукта и не ходит в `node_modules`;
* что верификатор превращает пропуски в `error` (а зум поля ввода — в
  `warning`), а узел верификации графа дописывает каркас до проверки;
* что браузерная проверка сообщает о горизонтальной прокрутке на 390 px.
"""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

from factory.agents.planner import PlanningCouncil
from factory.agents.verifier import IndependentVerifier
from factory.config import Settings
from factory.domain.idea import Idea, RevenueEstimate
from factory.domain.task import Task, TaskGraph
from factory.domain.verification import VerificationReport
from factory.graph import nodes as nodes_mod
from factory.graph.nodes import GraphDeps, verification_node
from factory.services import external_checks as ec
from factory.services import mobile_layout
from factory.services.mobile_layout import (
    MOBILE_CSS,
    SERVICE_PAGES,
    _is_narrow_query,
    _px,
    _split_media,
    _tokens,
    _wide_declarations,
    _zoom_declarations,
    check_mobile,
    ensure,
    needs_mobile,
    plan_line,
    requirements,
    start_page,
)
from factory.services.permissions import GateRegistry

VIEWPORT_META = '<meta name="viewport" content="width=device-width, initial-scale=1">'

# ------------------------------------------------------------------- helpers


def _project(tmp_path: Path, name: str = "mobprod") -> Path:
    wd = tmp_path / name
    wd.mkdir(parents=True, exist_ok=True)
    return wd


def _write(wd: Path, rel: str, text: str) -> Path:
    path = wd / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return path


def _page(body: str = "<h1>Привет</h1>", *, viewport: bool = False) -> str:
    head = f"  {VIEWPORT_META}\n" if viewport else ""
    return (
        "<!doctype html>\n<html lang=\"ru\">\n<head>\n"
        "  <meta charset=\"utf-8\">\n"
        f"{head}  <title>Продукт</title>\n  <link rel=\"stylesheet\" href=\"style.css\">\n"
        f"</head>\n<body>\n{body}\n</body>\n</html>\n"
    )


def _desktop_project(tmp_path: Path, name: str = "mobprod") -> Path:
    """Десктопная вёрстка: нет viewport, нет медиа-правил, ширина 1200 px."""
    wd = _project(tmp_path, name)
    _write(wd, "index.html", _page())
    _write(
        wd, "style.css",
        ".container { width: 1200px; margin: 0 auto; }\n"
        "input { font-size: 14px; }\n"
        "button { background: #111; }\n",
    )
    return wd


def _adaptive_project(tmp_path: Path, name: str = "adaptive") -> Path:
    """Адаптивная вёрстка: viewport, медиа-правила и сжатие на телефоне."""
    wd = _project(tmp_path, name)
    _write(wd, "index.html", _page(viewport=True))
    _write(
        wd, "style.css",
        ".container { width: 1200px; margin: 0 auto; }\n"
        "input { font-size: 14px; }\n"
        "@media (max-width: 768px) {\n"
        "  .container { width: 100%; }\n"
        "  input { font-size: 16px; }\n"
        "}\n",
    )
    return wd


def _idea(title: str, description: str, features: list[str]) -> Idea:
    return Idea(
        title=title,
        description=description,
        target_market="Малый бизнес",
        revenue_estimate_monthly_usd=RevenueEstimate(low=100, mid=500, high=2000),
        effort_estimate_days=10,
        competition_score=0.3,
        confidence=0.7,
        core_features=features,
    )


def _app_idea() -> Idea:
    return _idea(
        "Запись клиентов BarberPro",
        "Приложение для барбершопа: онлайн-запись, кабинет мастера, роли и вход",
        ["онлайн-запись", "авторизация клиента", "роли мастеров"],
    )


def _landing_idea() -> Idea:
    return _idea(
        "Лендинг кофейни «Утро»",
        "Одностраничная витрина: меню, часы работы и карта проезда",
        ["меню", "часы работы", "карта проезда"],
    )


def _mobile_idea() -> Idea:
    return _idea(
        "Мобильное приложение тренировок",
        "Мобильное приложение для iOS и Android: тренировки, push-уведомления, офлайн-режим",
        ["тренировки", "push-уведомления", "офлайн-режим"],
    )


def _verifier(workdir: Path) -> IndependentVerifier:
    return IndependentVerifier(llm=None, workdir=workdir)


# ------------------------------------------------------------ что нужно продукту


def test_a_landing_needs_mobile_layout():
    assert needs_mobile(_landing_idea()) is True


def test_an_app_needs_mobile_layout():
    assert needs_mobile(_app_idea()) is True


def test_a_mobile_app_needs_no_mobile_layout():
    """Нативное приложение само мобильное: HTML-вёрстки у него нет."""
    assert needs_mobile(_mobile_idea()) is False


def test_no_idea_means_no_mobile_layout():
    assert needs_mobile(None) is False


def test_plan_line_names_viewport_media_and_touch_targets():
    line = plan_line(_app_idea())

    assert "МОБИЛЬНАЯ АДАПТАЦИЯ (L85)" in line
    assert "meta name=\"viewport\"" in line
    assert "@media (max-width: 768px)" in line
    assert "44 px" in line
    assert "font-size: 16px" in line
    assert "390 px" in line


def test_plan_line_is_empty_for_a_mobile_app():
    assert plan_line(_mobile_idea()) == ""


def test_plan_line_goes_into_the_architect_prompt():
    council = PlanningCouncil(llm=None)  # type: ignore[arg-type]
    prompt = council._architect_prompt(_app_idea(), None, "", None)

    assert "МОБИЛЬНАЯ АДАПТАЦИЯ (L85)" in prompt
    assert "width=device-width" in prompt


def test_the_architect_prompt_of_a_mobile_app_says_nothing_about_layout():
    council = PlanningCouncil(llm=None)  # type: ignore[arg-type]
    prompt = council._architect_prompt(_mobile_idea(), None, "", None)

    assert "МОБИЛЬНАЯ АДАПТАЦИЯ (L85)" not in prompt


def test_requirements_lists_the_six_mandatory_things():
    items = requirements(_landing_idea())

    assert len(items) == 6
    assert any("viewport" in item for item in items)
    assert any("@media" in item for item in items)
    assert any("44" in item for item in items)
    assert any("16" in item for item in items)
    assert any("480" in item for item in items)


def test_requirements_are_empty_for_a_mobile_app():
    assert requirements(_mobile_idea()) == []


# ----------------------------------------------------------------- разбор CSS


def test_px_understands_important():
    assert _px("16px") == 16.0
    assert _px("16px !important") == 16.0
    assert _px("16px!important") == 16.0
    assert _px("100%") is None
    assert _px("auto") is None


def test_tokens_are_the_last_part_of_every_selector():
    assert _tokens(".card .title, #hero") == {".title", "#hero"}
    assert _tokens("main > .board") == {".board"}


def test_only_max_width_queries_count_as_narrow():
    assert _is_narrow_query("(max-width: 768px)") is True
    assert _is_narrow_query("screen and (max-width: 480px)") is True
    assert _is_narrow_query("(min-width: 1200px)") is False


def test_split_media_keeps_flat_rules_apart():
    css = (
        ".a { width: 10px; }\n"
        "@media (max-width: 768px) { .a { width: 100%; } }\n"
        ".b { color: red; }\n"
    )
    plain, media = _split_media(css)

    assert len(media) == 1
    assert media[0][0] == "(max-width: 768px)"
    assert ".a { width: 100%; }" in media[0][1]
    assert "width: 100%" not in plain
    assert ".b { color: red; }" in plain


def test_split_media_survives_nested_braces():
    css = (
        "@media (max-width: 480px) { .a { color: red; } .b { color: blue; } }\n"
        ".c { color: green; }"
    )
    plain, media = _split_media(css)

    assert len(media) == 1
    assert ".b { color: blue; }" in media[0][1]
    assert ".c { color: green; }" in plain


def test_wide_declarations_see_width_and_min_width():
    css = ".a { width: 1200px; } .b { min-width: 900px; } .c { max-width: 1280px; }"
    wide = _wide_declarations(css)

    assert [(sel, prop) for sel, prop, _ in wide] == [(".a", "width"), (".b", "min-width")]


def test_zoom_declarations_see_only_inputs_below_sixteen():
    css = "input { font-size: 14px; } .out { font-size: 12px; } textarea { font-size: 16px; }"
    zoom = _zoom_declarations(css)

    assert zoom == [("input", 14.0)]


# --------------------------------------------------------------------- каркас


def test_ensure_writes_mobile_css_and_patches_the_page(tmp_path):
    wd = _desktop_project(tmp_path)
    result = ensure(wd, _landing_idea())

    assert result.applicable is True
    assert result.created == [MOBILE_CSS]
    assert result.patched == ["index.html"]
    assert (wd / MOBILE_CSS).is_file()
    text = (wd / "index.html").read_text(encoding="utf-8")
    assert VIEWPORT_META in text
    assert '<link rel="stylesheet" href="mobile.css">' in text


def test_the_scaffold_makes_a_desktop_product_clean(tmp_path):
    wd = _desktop_project(tmp_path)
    before = check_mobile(wd)
    assert before.ok is False
    assert len(before.gaps) == 4

    ensure(wd, _landing_idea())

    after = check_mobile(wd)
    assert after.ok is True
    assert after.gaps == []
    assert after.has_media is True
    assert after.no_viewport == ()


def test_ensure_adds_the_viewport_only_when_it_is_missing(tmp_path):
    wd = _project(tmp_path)
    _write(wd, "index.html", _page(viewport=True))
    _write(
        wd,
        "style.css",
        "@media (max-width: 768px) { .a { width: 100%; } }\n.hero { width: 1200px; }",
    )

    result = ensure(wd, _landing_idea())

    text = (wd / "index.html").read_text(encoding="utf-8")
    assert text.count("name=\"viewport\"") == 1
    assert MOBILE_CSS in result.created
    assert result.patched == ["index.html"]
    assert check_mobile(wd).ok is True


def test_ensure_does_not_overwrite_the_models_own_mobile_css(tmp_path):
    wd = _desktop_project(tmp_path)
    _write(wd, MOBILE_CSS, "/* свой файл продукта */\n")

    result = ensure(wd, _landing_idea())

    assert result.created == []
    assert MOBILE_CSS in result.skipped
    assert (wd / MOBILE_CSS).read_text(encoding="utf-8") == "/* свой файл продукта */\n"


def test_ensure_is_idempotent(tmp_path):
    wd = _desktop_project(tmp_path)
    ensure(wd, _landing_idea())

    second = ensure(wd, _landing_idea())

    assert second.created == []
    assert second.patched == []
    assert second.already is True
    assert check_mobile(wd).ok is True


def test_ensure_does_nothing_when_the_layout_is_already_adaptive(tmp_path):
    wd = _adaptive_project(tmp_path)

    result = ensure(wd, _landing_idea())

    assert result.already is True
    assert result.created == []
    assert result.patched == []
    assert result.note() == "вёрстка уже адаптивна"
    assert not (wd / MOBILE_CSS).exists()


def test_ensure_does_nothing_for_a_mobile_app(tmp_path):
    wd = _desktop_project(tmp_path)

    result = ensure(wd, _mobile_idea())

    assert result.applicable is False
    assert result.created == []
    assert not (wd / MOBILE_CSS).exists()


def test_ensure_on_a_missing_directory_is_quiet(tmp_path):
    result = ensure(tmp_path / "нет-такого-каталога", _landing_idea())

    assert result.applicable is False
    assert result.created == []
    assert result.needs_manual == ""


def test_ensure_reports_a_project_without_pages(tmp_path):
    wd = _project(tmp_path)
    _write(wd, "app/main.py", "print('backend')\n")

    result = ensure(wd, _app_idea())

    assert result.patched == []
    assert result.created == []
    assert "нет HTML-страниц" in result.needs_manual


def test_ensure_links_pages_in_subfolders_with_a_relative_path(tmp_path):
    wd = _project(tmp_path)
    _write(wd, "index.html", _page())
    _write(wd, "static/about.html", _page())
    _write(wd, "style.css", ".container { width: 1200px; }\n")

    ensure(wd, _landing_idea())

    root_page = (wd / "index.html").read_text(encoding="utf-8")
    sub_page = (wd / "static" / "about.html").read_text(encoding="utf-8")
    assert 'href="mobile.css"' in root_page
    assert 'href="../mobile.css"' in sub_page
    assert (wd / MOBILE_CSS).is_file()


def test_ensure_keeps_the_link_last_in_the_head(tmp_path):
    wd = _desktop_project(tmp_path)
    ensure(wd, _landing_idea())

    text = (wd / "index.html").read_text(encoding="utf-8")
    assert text.index("style.css") < text.index("mobile.css")
    assert text.index("mobile.css") < text.index("</head>")


def test_ensure_patches_a_page_without_a_head(tmp_path):
    wd = _project(tmp_path)
    _write(wd, "index.html", "<html><body><p>страница</p></body></html>")
    _write(wd, "style.css", ".container { width: 1200px; }\n")

    result = ensure(wd, _landing_idea())

    text = (wd / "index.html").read_text(encoding="utf-8")
    assert result.patched == ["index.html"]
    assert text.index("viewport") < text.index("<body")


def test_note_names_the_files_and_the_wiring(tmp_path):
    wd = _desktop_project(tmp_path)
    note = ensure(wd, _landing_idea()).note()

    assert "создано: mobile.css" in note
    assert "подключено: index.html" in note


def test_the_generated_css_hits_the_phone_screen():
    css = mobile_layout._MOBILE_CSS_CODE

    assert "@media (max-width: 768px)" in css
    assert "@media (max-width: 480px)" in css
    assert "max-width: 100%" in css
    assert "min-height: 44px" in css
    assert "font-size: 16px !important" in css
    assert "overflow-x: hidden" not in css


def test_the_guard_is_important_enough_to_beat_a_class_width():
    """`body *` слабее класса модели: без !important `width: 1180px` побеждает."""
    css = mobile_layout._MOBILE_CSS_CODE

    assert "max-width: 100% !important" in css
    assert "min-width: 0 !important" in css


# ------------------------------------------------------------------ проверка


def test_check_mobile_is_not_applicable_without_pages(tmp_path):
    wd = _project(tmp_path)
    _write(wd, "app/main.py", "print('x')\n")

    report = check_mobile(wd)

    assert report.applicable is False
    assert report.gaps == []


def test_check_mobile_on_a_missing_directory_is_empty(tmp_path):
    report = check_mobile(tmp_path / "нет")

    assert report.applicable is False
    assert report.ok is True


def test_check_mobile_is_clean_on_an_adaptive_product(tmp_path):
    report = check_mobile(_adaptive_project(tmp_path))

    assert report.applicable is True
    assert report.gaps == []
    assert report.ok is True
    assert report.has_media is True
    assert report.no_viewport == ()
    assert report.fixed_widths == ()
    assert report.input_zoom == ()


def test_check_mobile_names_a_page_without_viewport(tmp_path):
    wd = _project(tmp_path)
    _write(wd, "index.html", _page())
    _write(wd, "style.css", "@media (max-width: 768px) { .a { width: 100%; } }")

    report = check_mobile(wd)

    assert report.no_viewport == ("index.html",)
    assert any("meta name=\"viewport\"" in gap for gap in report.gaps)
    assert report.ok is False


def test_check_mobile_names_missing_media_rules(tmp_path):
    wd = _project(tmp_path)
    _write(wd, "index.html", _page(viewport=True))
    _write(wd, "style.css", ".container { width: 100%; }\n")

    report = check_mobile(wd)

    assert report.has_media is False
    assert any("нет ни одного `@media" in gap for gap in report.gaps)


def test_check_mobile_names_a_wide_fixed_width(tmp_path):
    wd = _project(tmp_path)
    _write(wd, "index.html", _page(viewport=True))
    _write(
        wd, "style.css",
        ".container { width: 1200px; }\n@media (max-width: 768px) { .other { color: red; } }\n",
    )

    report = check_mobile(wd)

    assert report.fixed_widths == ("style.css: .container { width: 1200px }",)
    assert any("фиксированная ширина шире телефона" in gap for gap in report.gaps)


def test_a_width_overridden_in_media_is_not_a_gap(tmp_path):
    wd = _project(tmp_path)
    _write(wd, "index.html", _page(viewport=True))
    _write(
        wd, "style.css",
        ".container { width: 1200px; }\n"
        "@media (max-width: 768px) { .container { width: 100%; } }\n",
    )

    report = check_mobile(wd)

    assert report.fixed_widths == ()
    assert report.ok is True


def test_a_global_guard_in_media_covers_fixed_widths(tmp_path):
    """Предохранитель каркаса `body * { max-width: 100% }` сжимает ширины модели."""
    wd = _project(tmp_path)
    _write(wd, "index.html", _page(viewport=True))
    _write(wd, "style.css", ".container { width: 1200px; }\n")
    _write(
        wd, MOBILE_CSS,
        "@media (max-width: 768px) { body * { max-width: 100%; } }\n",
    )

    report = check_mobile(wd)

    assert report.fixed_widths == ()
    assert report.ok is True


def test_a_wide_width_inside_media_is_not_reported(tmp_path):
    wd = _project(tmp_path)
    _write(wd, "index.html", _page(viewport=True))
    _write(
        wd, "style.css",
        "@media (min-width: 1400px) { .container { width: 1200px; } }\n",
    )

    report = check_mobile(wd)

    assert report.fixed_widths == ()
    assert report.has_media is False


def test_max_width_is_not_a_fixed_width(tmp_path):
    wd = _project(tmp_path)
    _write(wd, "index.html", _page(viewport=True))
    _write(
        wd, "style.css",
        ".container { max-width: 1280px; }\n@media (max-width: 480px) { .a { width: 100%; } }\n",
    )

    report = check_mobile(wd)

    assert report.fixed_widths == ()
    assert report.ok is True


def test_check_mobile_names_an_input_that_zooms_on_ios(tmp_path):
    wd = _project(tmp_path)
    _write(wd, "index.html", _page(viewport=True))
    _write(
        wd, "style.css",
        "input { font-size: 13px; }\n@media (max-width: 768px) { .a { width: 100%; } }\n",
    )

    report = check_mobile(wd)

    assert report.input_zoom == ("style.css: input { font-size: 13px }",)
    assert any("iOS зумит" in gap for gap in report.gaps)
    assert report.ok is False


def test_an_input_font_overridden_in_media_is_not_a_zoom_gap(tmp_path):
    wd = _project(tmp_path)
    _write(wd, "index.html", _page(viewport=True))
    _write(
        wd, "style.css",
        "input { font-size: 14px; }\n"
        "@media (max-width: 768px) { input { font-size: 16px; } }\n",
    )

    report = check_mobile(wd)

    assert report.input_zoom == ()
    assert report.ok is True


def test_an_input_named_by_id_is_closed_by_the_shared_input_rule(tmp_path):
    """real-13: `#task-title-input` — поле ввода, и общее правило `input` его закрывает."""
    wd = _project(tmp_path)
    _write(wd, "index.html", _page(viewport=True))
    _write(
        wd, "style.css",
        "#task-title-input { font-size: 14px; }\n"
        "@media (max-width: 768px) { input, select, textarea { font-size: 16px !important; } }\n",
    )

    report = check_mobile(wd)

    assert report.input_zoom == ()
    assert report.ok is True


def test_the_scaffold_closes_a_zoom_gap_on_an_id_named_input(tmp_path):
    wd = _project(tmp_path)
    _write(wd, "index.html", _page(viewport=True))
    _write(
        wd, "style.css",
        "#task-title-input { font-size: 14px; }\n"
        "@media (max-width: 768px) { .board { grid-template-columns: 1fr; } }\n",
    )
    assert len(check_mobile(wd).input_zoom) == 1

    ensure(wd, _landing_idea())

    assert check_mobile(wd).input_zoom == ()
    assert check_mobile(wd).ok is True


def test_check_mobile_does_not_walk_into_node_modules(tmp_path):
    wd = _desktop_project(tmp_path)
    _write(
        wd, "node_modules/pkg/index.html", _page(),
    )
    _write(wd, "node_modules/pkg/bad.css", ".a { width: 2000px; }\n")

    report = check_mobile(wd)

    assert all("node_modules" not in page for page in report.pages)
    assert all("node_modules" not in item for item in report.fixed_widths)


def test_the_service_design_preview_is_not_a_product_page(tmp_path):
    wd = _adaptive_project(tmp_path)
    _write(wd, "design-preview.html", "<html><body>макет</body></html>")

    report = check_mobile(wd)

    assert "design-preview.html" not in report.pages
    assert report.ok is True
    assert "design-preview.html" in SERVICE_PAGES


def test_start_page_prefers_index_over_other_pages(tmp_path):
    wd = _project(tmp_path)
    _write(wd, "about.html", _page())
    _write(wd, "index.html", _page())

    assert start_page(wd) == wd / "index.html"
    assert start_page(tmp_path / "нет") is None


def test_report_lines_print_the_answers(tmp_path):
    report = check_mobile(_desktop_project(tmp_path))
    lines = report.as_lines()

    assert any("без meta viewport: index.html" in line for line in lines)
    assert any("медиа-запросы: нет" in line for line in lines)
    assert any("итог: пропуски есть" in line for line in lines)


def test_report_as_dict_has_the_flags(tmp_path):
    data = check_mobile(_desktop_project(tmp_path)).as_dict()

    assert data["applicable"] is True
    assert data["has_media"] is False
    assert data["no_viewport"] == ["index.html"]
    assert data["ok"] is False
    assert len(data["gaps"]) == 4


# ----------------------------------------------------------------- верификатор


def test_verifier_fails_a_desktop_page_without_viewport(tmp_path):
    wd = _desktop_project(tmp_path)
    report = VerificationReport(project_id="p")

    _verifier(wd)._check_mobile(report)

    assert "mobile:layout" in report.checks_run
    errors = [f for f in report.findings if f.severity == "error"]
    assert any(f.title == "Страница открывается на телефоне как десктоп" for f in errors)
    assert any(f.title == "В вёрстке нет мобильных правил" for f in errors)
    assert any(f.title == "Фиксированная ширина ломает узкий экран" for f in errors)
    assert report.compute_verdict().verdict == "failed"


def test_verifier_passes_an_adaptive_product(tmp_path):
    wd = _adaptive_project(tmp_path)
    report = VerificationReport(project_id="p")

    _verifier(wd)._check_mobile(report)

    assert "mobile:layout" in report.checks_run
    assert report.findings == []
    assert report.compute_verdict().verdict == "passed"


def test_verifier_skips_mobile_for_a_product_without_pages(tmp_path):
    wd = _project(tmp_path)
    _write(wd, "app/main.py", "print('x')\n")
    report = VerificationReport(project_id="p")

    _verifier(wd)._check_mobile(report)

    assert report.checks_run == []
    assert report.findings == []


def test_verifier_warns_about_the_ios_zoom_but_does_not_fail(tmp_path):
    wd = _project(tmp_path)
    _write(wd, "index.html", _page(viewport=True))
    _write(
        wd, "style.css",
        "input { font-size: 13px; }\n@media (max-width: 768px) { .a { width: 100%; } }\n",
    )
    report = VerificationReport(project_id="p")

    _verifier(wd)._check_mobile(report)

    zoom = [f for f in report.findings if "зумит" in f.title]
    assert len(zoom) == 1
    assert zoom[0].severity == "warning"
    assert zoom[0].file == "style.css"
    assert report.compute_verdict().verdict == "passed"


def test_verifier_reports_a_wide_fixed_width_with_its_file(tmp_path):
    wd = _project(tmp_path)
    _write(wd, "index.html", _page(viewport=True))
    _write(
        wd, "style.css",
        ".container { width: 1200px; }\n@media (max-width: 768px) { .other { color: red; } }\n",
    )
    report = VerificationReport(project_id="p")

    _verifier(wd)._check_mobile(report)

    wide = [f for f in report.findings if "узкий экран" in f.title]
    assert len(wide) == 1
    assert wide[0].file == "style.css"


# ------------------------------------------------------------- узел верификации


def _deps(tmp_path: Path) -> GraphDeps:
    settings = Settings(
        env="test",
        llm_backend="mock",
        gates_dir=str(tmp_path / "gates"),
        workdir_root=str(tmp_path / "projects"),
        checkpoint_db_path=str(tmp_path / "ckpt.sqlite3"),
    )
    settings.ensure_dirs()
    return GraphDeps(
        gates=GateRegistry(settings),
        llm=SimpleNamespace(settings=SimpleNamespace(provider_names=lambda: [])),
        router=None,
        reality=None,
        notion=None,
        notify=SimpleNamespace(notify_gate=lambda *a, **k: None),
        workdir_root=str(settings.workdir_root),
        verification_enabled=True,
        verifier_max_attempts=1,
        autofix_max_rounds=1,
        verifier_agents=1,
        swarm_enabled=False,
        swarm_budget_calls=0,
    )


class _PassVerifier:
    """Верификатор-двойник: всегда «прошло» — проверяем только каркас."""

    def __init__(self, *args, **kwargs):
        pass

    def verify(self, *args, **kwargs) -> VerificationReport:
        return VerificationReport(project_id="p1", verdict="passed", verifier_model="stub")


def _state(idea: Idea) -> dict:
    task = Task(
        task_id="T1",
        title="Витрина продукта",
        description="Страница продукта",
        acceptance_criteria=["страница открывается"],
        test_spec="test -f index.html",
        estimated_minutes=20,
    )
    graph = TaskGraph(architecture_summary="Статическая витрина", tech_stack=["html"], tasks=[task])
    return {
        "project_id": "p1",
        "shortlisted": [idea.model_dump()],
        "task_graph": graph.model_dump(),
        "project_state": {"project_id": "p1", "tasks": {"T1": {"status": "done"}}},
        "verification_attempts": 0,
    }


def test_verification_node_scaffolds_mobile_before_checking(tmp_path, monkeypatch):
    monkeypatch.setattr(nodes_mod, "IndependentVerifier", _PassVerifier)
    deps = _deps(tmp_path)
    wd = Path(deps.workdir_root) / "p1"
    wd.mkdir(parents=True, exist_ok=True)
    _write(wd, "index.html", _page())
    _write(wd, "style.css", ".container { width: 1200px; }\n")

    out = verification_node(_state(_landing_idea()), deps)

    assert out["mobile"]["created"] == [MOBILE_CSS]
    assert out["mobile"]["patched"] == ["index.html"]
    assert (wd / MOBILE_CSS).is_file()
    assert any("L85 мобильная адаптация" in line for line in out["audit_log"])


def test_verification_node_skips_mobile_for_a_mobile_app(tmp_path, monkeypatch):
    monkeypatch.setattr(nodes_mod, "IndependentVerifier", _PassVerifier)
    deps = _deps(tmp_path)
    wd = Path(deps.workdir_root) / "p1"
    wd.mkdir(parents=True, exist_ok=True)
    _write(wd, "index.html", _page())

    out = verification_node(_state(_mobile_idea()), deps)

    assert out["mobile"]["applicable"] is False
    assert not (wd / MOBILE_CSS).exists()


# --------------------------------------------------------- браузерная проверка


def test_narrow_overflow_is_a_browser_problem(tmp_path, monkeypatch):
    wd = _project(tmp_path)
    _write(wd, "index.html", _page(viewport=True))
    monkeypatch.setattr(ec, "_has_playwright", lambda: True)
    payload = (
        '{"errors": [], "console": [], "text_len": 20, '
        '"narrow_scroll": 1200, "narrow_width": 390}'
    )
    monkeypatch.setattr(ec, "_run", lambda args, cwd, timeout: (0, "__PROBE__" + payload))

    res = ec.check_playwright_page(wd)

    assert res.ran is True
    assert res.ok is False
    assert "горизонтальная прокрутка" in res.detail
    assert "810" in res.detail


def test_a_clean_narrow_screen_is_not_a_problem(tmp_path, monkeypatch):
    wd = _project(tmp_path)
    _write(wd, "index.html", _page(viewport=True))
    monkeypatch.setattr(ec, "_has_playwright", lambda: True)
    payload = (
        '{"errors": [], "console": [], "text_len": 20, '
        '"narrow_scroll": 390, "narrow_width": 390}'
    )
    monkeypatch.setattr(ec, "_run", lambda args, cwd, timeout: (0, "__PROBE__" + payload))

    res = ec.check_playwright_page(wd)

    assert res.ok is True
    assert res.ran is True
    assert "горизонтальная прокрутка" not in res.detail


def test_a_payload_without_narrow_fields_stays_ok(tmp_path, monkeypatch):
    """Старый формат ответа пробы (без замера 390 px) не ломает проверку."""
    wd = _project(tmp_path)
    _write(wd, "index.html", _page(viewport=True))
    monkeypatch.setattr(ec, "_has_playwright", lambda: True)
    payload = '{"errors": [], "console": [], "text_len": 2}'
    monkeypatch.setattr(ec, "_run", lambda args, cwd, timeout: (0, "__PROBE__" + payload))

    res = ec.check_playwright_page(wd)

    assert res.ok is True
    assert res.ran is True
