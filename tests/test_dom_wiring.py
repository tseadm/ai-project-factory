"""L80: связность JS и HTML — детерминированная проверка вместо зелёного отчёта.

Живой прогон real-12 показал дыру: 29 проверок зелёные, качество 100/A, деплой
ок, а в опубликованном продукте кнопка «добавить позицию» мертва — `app.js`
искал `#add-item-btn`, в разметке был `#add-item-button`. Файлы по отдельности
валидны, ломается связь между ними; статический CI её не видит, LLM-судья тоже.

Здесь проверяются четыре части L80:
  * модуль `dom_wiring` — разбор id, сверка «JS → HTML», «HTML → потребитель»,
    битые ссылки на файлы и ассеты, которые никто не грузит;
  * `IndependentVerifier._check_wiring` — находка `error` на пропавший id,
    из-за которой вердикт детерминированно становится `failed`;
  * `external:playwright_page` — обязательная проверка веб-продукта: отсутствие
    браузера больше не «неприменимо», а маркер `:not-run` в отчёте;
  * `quality_score` — явный штраф за непроведённую браузерную проверку.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from factory.agents.verifier import IndependentVerifier
from factory.domain.verification import Finding, VerificationReport
from factory.services import external_checks as ec
from factory.services.dom_wiring import (
    WiringReport,
    check_wiring,
    css_id_refs,
    html_ids,
    html_markup_refs,
    html_script_srcs,
    html_style_hrefs,
    js_id_literals,
    js_id_reads,
)
from factory.services.external_checks import PLAYWRIGHT_PAGE, ExternalCheckResult
from factory.services.quality_score import (
    UNVERIFIED_BROWSER_MARK,
    compute_quality_score,
)

# --------------------------------------------------------------- вспомогательное


def _project(tmp_path: Path) -> Path:
    wd = tmp_path / "proj"
    wd.mkdir(exist_ok=True)
    return wd


def _write(wd: Path, name: str, text: str) -> Path:
    path = wd / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return path


# --------------------------------------------------------------------- разбор id


def test_js_id_reads_covers_three_ways_to_ask_the_document() -> None:
    text = (
        "document.getElementById('a');"
        "document.querySelector('#b');"
        "node.closest('#c');"
    )

    assert js_id_reads(text) == {"a", "b", "c"}


def test_js_id_reads_skips_dynamic_id_in_a_template_literal() -> None:
    assert js_id_reads("document.getElementById(`${prefix}-item`);") == set()


def test_js_id_reads_skips_an_id_glued_from_pieces() -> None:
    """`getElementById('col-' + status)` — префикс, а не id: сверять нечего."""
    assert js_id_reads("document.getElementById('col-' + status);") == set()
    assert js_id_reads("document.querySelector('#row-' + i);") == set()
    assert js_id_reads("node.closest('#row-' + i);") == set()


def test_js_id_reads_ignores_empty_garbage() -> None:
    assert js_id_reads("") == set()
    assert js_id_reads("document.getElementById();") == set()


def test_js_string_literals_are_uses_too() -> None:
    text = "setSpan('preview-client-name', value);"

    assert "preview-client-name" in js_id_literals(text)


def test_html_ids_skips_template_placeholders() -> None:
    html = (
        '<div id="a"></div>'
        '<div id="${ident}"></div>'
        '<div id="{{ thing }}"></div>'
    )

    assert html_ids(html) == {"a"}


def test_markup_refs_cover_label_aria_and_anchor() -> None:
    html = (
        '<label for="name"></label>'
        '<div aria-labelledby="t1 t2"></div>'
        '<a href="#top"></a>'
    )

    assert html_markup_refs(html) == {"name", "t1", "t2", "top"}


def test_script_srcs_are_listed_and_only_css_links_are_styles() -> None:
    html = (
        '<script src="app.js"></script>'
        '<script src="https://cdn.example/x.js"></script>'
        '<link href="style.css">'
        '<link href="style.css?v=2">'
        '<link href="favicon.ico">'
    )

    assert html_script_srcs(html) == ["app.js", "https://cdn.example/x.js"]
    assert html_style_hrefs(html) == ["style.css", "style.css?v=2"]


def test_css_id_refs_are_collected() -> None:
    css = "#premium-controls { display: none; } .card #preview-table td { color: red; }"

    assert css_id_refs(css) == {"premium-controls", "preview-table"}


# ------------------------------------------------------------------ сверка связей


def test_missing_directory_gives_an_empty_report(tmp_path: Path) -> None:
    assert check_wiring(tmp_path / "нет-такого") == WiringReport()


def test_project_without_pages_gives_an_empty_report(tmp_path: Path) -> None:
    wd = _project(tmp_path)
    _write(wd, "README.md", "# проект без страниц")

    report = check_wiring(wd)

    assert report.pages == ()
    assert report.applicable is False


def test_page_without_scripts_is_not_applicable(tmp_path: Path) -> None:
    wd = _project(tmp_path)
    _write(wd, "index.html", "<html><body><div id=root></div></body></html>")

    report = check_wiring(wd)

    assert report.pages == ("index.html",)
    assert report.applicable is False
    assert report.missing == {}
    assert report.unused == {}


def test_wired_page_is_clean(tmp_path: Path) -> None:
    wd = _project(tmp_path)
    _write(
        wd, "index.html",
        '<html><body><input id="client-name"><button id="add">+</button>'
        '<script src="app.js"></script></body></html>',
    )
    _write(
        wd, "app.js",
        "var b = document.getElementById('add');"
        "var n = document.getElementById('client-name');",
    )

    report = check_wiring(wd)

    assert report.applicable is True
    assert report.ok is True
    assert report.missing == {}
    assert report.unused == {}
    assert report.broken == ()
    assert report.orphans == ()


def test_missing_id_is_the_real_12_defect(tmp_path: Path) -> None:
    """Тот самый баг: `app.js` спрашивает `add-item-btn`, в разметке `add-item-button`."""
    wd = _project(tmp_path)
    _write(
        wd, "index.html",
        '<html><body><button id="add-item-button">+</button>'
        '<script src="app.js"></script></body></html>',
    )
    _write(
        wd, "app.js",
        "document.getElementById('add-item-btn').addEventListener('click', go);",
    )

    report = check_wiring(wd)

    assert report.ok is False
    assert report.missing == {"add-item-btn": ("index.html",)}
    assert "add-item-button" in report.unused


def test_dynamic_id_prefix_is_not_a_missing_id(tmp_path: Path) -> None:
    """real-13: `getElementById('col-' + status)` — не пропавший id `col-`."""
    wd = _project(tmp_path)
    _write(
        wd, "index.html",
        '<html><body><section class="column" id="col-todo"></section>'
        '<script src="app.js"></script></body></html>',
    )
    _write(wd, "app.js", "var column = document.getElementById('col-' + status);")

    report = check_wiring(wd)

    assert report.missing == {}
    assert report.ok is True


def test_id_taken_through_a_variable_is_not_unused(tmp_path: Path) -> None:
    wd = _project(tmp_path)
    _write(
        wd, "index.html",
        '<html><body><div id="root"></div><span id="preview-client-name"></span>'
        '<script src="app.js"></script></body></html>',
    )
    _write(
        wd, "app.js",
        "var root = document.getElementById('root');"
        "function setSpan(id, v) { return id + v; }"
        "setSpan('preview-client-name', 'Иван');",
    )

    report = check_wiring(wd)

    assert report.missing == {}
    assert report.unused == {}


def test_id_styled_by_linked_css_is_not_unused(tmp_path: Path) -> None:
    wd = _project(tmp_path)
    _write(
        wd, "index.html",
        '<html><head><link href="style.css"></head>'
        '<body><div id="root"></div><div id="panel"></div>'
        '<script src="app.js"></script></body></html>',
    )
    _write(wd, "style.css", "#panel { display: none; }")
    _write(wd, "app.js", "document.getElementById('root');")

    report = check_wiring(wd)

    assert report.unused == {}


def test_id_styled_by_an_inline_style_is_not_unused(tmp_path: Path) -> None:
    wd = _project(tmp_path)
    _write(
        wd, "index.html",
        '<html><head><style>@media print { #panel { display: none; } }</style></head>'
        '<body><div id="root"></div><div id="panel"></div>'
        '<script src="app.js"></script></body></html>',
    )
    _write(wd, "app.js", "document.getElementById('root');")

    report = check_wiring(wd)

    assert report.unused == {}


def test_broken_script_and_style_refs_are_reported(tmp_path: Path) -> None:
    wd = _project(tmp_path)
    _write(
        wd, "index.html",
        '<html><head><link href="missing.css"></head>'
        '<body><div id="root"></div><script src="app.js"></script></body></html>',
    )

    report = check_wiring(wd)

    assert report.ok is False
    assert report.broken == ("index.html -> app.js", "index.html -> missing.css")


def test_assets_that_no_page_loads_are_orphans(tmp_path: Path) -> None:
    wd = _project(tmp_path)
    _write(
        wd, "index.html",
        '<html><body><div id="root"></div>'
        '<script src="app.js"></script></body></html>',
    )
    _write(wd, "app.js", "document.getElementById('root');")
    _write(wd, "style.css", "body { color: #000; }")
    _write(wd, "unused.js", "var x = 1;")

    report = check_wiring(wd)

    assert report.orphans == ("style.css", "unused.js")


def test_import_inside_a_linked_script_is_not_an_orphan(tmp_path: Path) -> None:
    wd = _project(tmp_path)
    _write(
        wd, "index.html",
        '<html><body><div id="root"></div>'
        '<script src="app.js"></script></body></html>',
    )
    _write(wd, "app.js", "import './utils.js';\ndocument.getElementById('root');")
    _write(wd, "utils.js", "export const x = 1;")

    report = check_wiring(wd)

    assert report.orphans == ()


def test_remote_refs_are_not_broken_links(tmp_path: Path) -> None:
    wd = _project(tmp_path)
    _write(
        wd, "index.html",
        '<html><body><div id="root"></div>'
        '<script src="https://cdn.example/x.js"></script>'
        '<script src="app.js"></script></body></html>',
    )
    _write(wd, "app.js", "document.getElementById('root');")

    report = check_wiring(wd)

    assert report.broken == ()
    assert report.ok is True


def test_ids_are_shared_across_the_pages_of_one_product(tmp_path: Path) -> None:
    """Общий скрипт на нескольких страницах: id с другой страницы — не пропажа."""
    wd = _project(tmp_path)
    _write(
        wd, "index.html",
        '<html><body><div id="root"></div>'
        '<script src="shared.js"></script></body></html>',
    )
    _write(wd, "about.html", '<html><body><div id="only-here"></div></body></html>')
    _write(wd, "shared.js", "document.getElementById('only-here');")

    report = check_wiring(wd)

    assert report.pages == ("about.html", "index.html")
    assert report.missing == {}


def test_inline_script_is_counted_as_a_script(tmp_path: Path) -> None:
    wd = _project(tmp_path)
    _write(
        wd, "index.html",
        '<html><body><div id="root"></div>'
        "<script>document.getElementById('ghost');</script></body></html>",
    )

    report = check_wiring(wd)

    assert "index.html#inline" in report.scripts
    assert report.missing == {"ghost": ("index.html",)}


def test_node_modules_is_not_scanned(tmp_path: Path) -> None:
    wd = _project(tmp_path)
    _write(
        wd, "node_modules/pkg/index.html",
        '<html><body><script src="app.js"></script></body></html>',
    )
    _write(wd, "node_modules/pkg/app.js", "document.getElementById('ghost');")

    report = check_wiring(wd)

    assert report.pages == ()
    assert report.missing == {}


def test_as_lines_prints_the_six_answers(tmp_path: Path) -> None:
    wd = _project(tmp_path)
    _write(
        wd, "index.html",
        '<html><body><button id="add-item-button">+</button>'
        '<script src="app.js"></script></body></html>',
    )
    _write(wd, "app.js", "document.getElementById('add-item-btn');")

    lines = check_wiring(wd).as_lines()

    assert len(lines) == 6
    assert "страниц 1, скриптов 1" in lines[0]
    assert "add-item-btn" in lines[1]
    assert "add-item-button" in lines[2]
    assert lines[3] == "селекторов без разметки: нет"
    assert lines[4] == "битых ссылок на файлы: нет"


# -------------------------------------------------------------- верификатор: wiring


def _verifier(workdir: Path) -> IndependentVerifier:
    return IndependentVerifier(llm=None, workdir=workdir)


def test_verifier_fails_the_verdict_on_a_missing_id(tmp_path: Path) -> None:
    wd = _project(tmp_path)
    _write(
        wd, "index.html",
        '<html><body><button id="add-item-button">+</button>'
        '<script src="app.js"></script></body></html>',
    )
    _write(wd, "app.js", "document.getElementById('add-item-btn');")
    report = VerificationReport(project_id="p")

    _verifier(wd)._check_wiring(report)

    assert "wiring:dom" in report.checks_run
    errors = [f for f in report.findings if f.severity == "error"]
    assert len(errors) == 1
    assert errors[0].title == "JS ищет id, которого нет в разметке"
    assert "add-item-btn" in errors[0].detail
    assert errors[0].file == "index.html"
    assert report.compute_verdict().verdict == "failed"


def test_verifier_passes_a_clean_wired_product(tmp_path: Path) -> None:
    wd = _project(tmp_path)
    _write(
        wd, "index.html",
        '<html><body><div id="root"></div>'
        '<script src="app.js"></script></body></html>',
    )
    _write(wd, "app.js", "document.getElementById('root');")
    report = VerificationReport(project_id="p")

    _verifier(wd)._check_wiring(report)

    assert report.checks_run == ["wiring:dom"]
    assert report.findings == []
    assert report.compute_verdict().verdict == "passed"


def test_verifier_skips_wiring_for_a_product_without_pages(tmp_path: Path) -> None:
    wd = _project(tmp_path)
    _write(wd, "main.py", "print('это не веб-продукт')")
    report = VerificationReport(project_id="p")

    _verifier(wd)._check_wiring(report)

    assert report.checks_run == []
    assert report.findings == []


def test_unused_ids_are_a_warning_not_a_blocker(tmp_path: Path) -> None:
    wd = _project(tmp_path)
    _write(
        wd, "index.html",
        '<html><body><div id="root"></div><div id="ghost"></div>'
        '<script src="app.js"></script></body></html>',
    )
    _write(wd, "app.js", "document.getElementById('root');")
    report = VerificationReport(project_id="p")

    _verifier(wd)._check_wiring(report)

    warnings = [f for f in report.findings if f.severity == "warning"]
    assert len(warnings) == 1
    assert "никто не использует" in warnings[0].title
    assert "ghost" in warnings[0].detail
    assert report.blocking_findings() == []
    assert report.compute_verdict().verdict == "passed"


def test_broken_refs_are_an_error_with_the_page_as_file(tmp_path: Path) -> None:
    wd = _project(tmp_path)
    _write(
        wd, "index.html",
        '<html><body><div id="root"></div><script src="app.js"></script></body></html>',
    )
    report = VerificationReport(project_id="p")

    _verifier(wd)._check_wiring(report)

    errors = [f for f in report.findings if f.severity == "error"]
    assert len(errors) == 1
    assert errors[0].title == "Страница ссылается на файл, которого нет"
    assert errors[0].file == "index.html"
    assert report.compute_verdict().verdict == "failed"


# ---------------------------------------------------- обязательная браузерная проверка


def test_playwright_check_is_required_when_the_package_is_missing(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    wd = _project(tmp_path)
    _write(wd, "index.html", "<html><body>ok</body></html>")
    monkeypatch.setattr(ec, "_has_playwright", lambda: False)

    res = ec.check_playwright_page(wd)

    assert res.name == PLAYWRIGHT_PAGE
    assert res.required is True
    assert res.ran is False
    assert "playwright не установлен" in res.detail


def test_playwright_check_is_not_required_without_a_start_page(tmp_path: Path) -> None:
    res = ec.check_playwright_page(_project(tmp_path))

    assert res.required is False
    assert res.ran is False


def test_playwright_check_is_required_when_chromium_did_not_start(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    wd = _project(tmp_path)
    _write(wd, "index.html", "<html><body>ok</body></html>")
    monkeypatch.setattr(ec, "_has_playwright", lambda: True)
    monkeypatch.setattr(
        ec, "_run",
        lambda args, cwd, timeout: (-1, "Executable doesn't exist at .../Chromium"),
    )

    res = ec.check_playwright_page(wd)

    assert res.required is True
    assert res.ran is False
    assert "браузер не запустился" in res.detail
    assert "playwright install chromium" in res.detail


def test_an_ok_browser_run_is_not_marked_required(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    wd = _project(tmp_path)
    _write(wd, "index.html", "<html><body>ok</body></html>")
    monkeypatch.setattr(ec, "_has_playwright", lambda: True)
    payload = '{"errors": [], "console": [], "text_len": 2}'
    monkeypatch.setattr(ec, "_run", lambda args, cwd, timeout: (0, "__PROBE__" + payload))

    res = ec.check_playwright_page(wd)

    assert res.ran is True
    assert res.ok is True
    assert res.required is False


def test_verifier_marks_the_unverified_browser_and_warns(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    monkeypatch.setattr(
        "factory.agents.verifier.run_external_checks",
        lambda workdir: [
            ExternalCheckResult(
                PLAYWRIGHT_PAGE, detail="playwright не установлен", required=True,
            ),
        ],
    )
    verifier = IndependentVerifier(llm=None, workdir=tmp_path, external_checks=True)
    report = VerificationReport(project_id="p")

    verifier._check_external(report)

    assert report.checks_run == [f"external:{PLAYWRIGHT_PAGE}:not-run"]
    assert len(report.findings) == 1
    finding = report.findings[0]
    assert finding.severity == "warning"
    assert finding.title == "Браузерная проверка не выполнялась"
    assert "playwright не установлен" in finding.detail


def test_optional_skip_stays_a_plain_skip(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    monkeypatch.setattr(
        "factory.agents.verifier.run_external_checks",
        lambda workdir: [
            ExternalCheckResult(PLAYWRIGHT_PAGE, detail="стартовой страницы нет"),
        ],
    )
    verifier = IndependentVerifier(llm=None, workdir=tmp_path, external_checks=True)
    report = VerificationReport(project_id="p")

    verifier._check_external(report)

    assert report.checks_run == [f"external:{PLAYWRIGHT_PAGE}:skipped"]
    assert report.findings == []


# --------------------------------------------------------------- штраф в качестве


def test_unverified_browser_takes_ten_points_off_the_score() -> None:
    clean = compute_quality_score(
        report=VerificationReport(project_id="p", verdict="passed"),
    )
    dirty = compute_quality_score(
        report=VerificationReport(
            project_id="p", verdict="passed", checks_run=[UNVERIFIED_BROWSER_MARK],
        ),
    )

    assert dirty.total == clean.total - 10.0
    assert any("браузерная проверка" in line for line in dirty.penalties)
    assert not any("браузерная проверка" in line for line in clean.penalties)


def test_missing_id_costs_the_verification_component_and_a_penalty() -> None:
    clean = compute_quality_score(
        report=VerificationReport(project_id="p", verdict="passed"),
    )
    broken = compute_quality_score(
        report=VerificationReport(
            project_id="p",
            verdict="failed",
            checks_run=["wiring:dom"],
            findings=[
                Finding(
                    area="functional",
                    severity="error",
                    title="JS ищет id, которого нет в разметке",
                    detail="getElementById('add-item-btn') не находит элемент",
                ),
            ],
        ),
    )

    assert broken.total == clean.total - 30.0
    assert any("блокирующих находок 1" in line for line in broken.penalties)
