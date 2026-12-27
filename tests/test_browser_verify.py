"""Браузерный визуальный цикл (L94): скриншот → дифф → находка → фикс.

Покрывают слои, которые можно проверить без настоящего браузера:

  * PNG-кодек и попиксельный дифф — доля пикселей, прямоугольник, словесный
    адрес («верх слева»), «кадр изменил размер»;
  * `issues_from_payload` — измерения браузера превращаются в находки с
    экраном и файлом, а когда всё совпало, находок нет;
  * верификатор — находка браузера становится находкой отчёта, блокирующая
    роняет вердикт, а пропущенный прогон даёт честное предупреждение и
    зелёного не рисует;
  * авто-фикс — регрессия превращается в задачу с исполняемой проверкой;
  * `BrowserVerifier.run` — честные `skipped`/`error` (выключено, нет
    страницы, нет playwright) и полный проход на подменённом зонде:
    эталон → регрессия → `fail`.

Реальный playwright в тестах не запускается: зонд подменяется.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from factory.agents.verifier import IndependentVerifier
from factory.domain.browser import BrowserIssue, BrowserReport, ShotDiff
from factory.domain.task import TaskGraph
from factory.domain.verification import VerificationReport
from factory.services import autofix, browser_verify
from factory.services.browser_verify import (
    DIFF_THRESHOLD_PCT,
    BrowserVerifier,
    PngError,
    band_of,
    decode_png,
    diff_images,
    encode_png,
    issues_as_lines,
    issues_from_payload,
)

PAGE = "index.html"


# --------------------------------------------------------------------- PNG/дифф


def test_png_roundtrip_keeps_pixels() -> None:
    """Свой PNG-кодек читает то, что сам записал (без pillow)."""
    rgb = bytes([10, 20, 30, 40, 50, 60, 70, 80, 90, 1, 2, 3])
    image = decode_png(encode_png(2, 2, rgb))
    assert (image.width, image.height) == (2, 2)
    assert image.rgb == rgb


def test_decode_png_rejects_foreign_bytes() -> None:
    with pytest.raises(PngError):
        decode_png(b"\x89not-a-png-at-all")


def test_diff_reports_ratio_bbox_and_address() -> None:
    """Изменившийся блок даёт долю, прямоугольник и словесный адрес."""
    w, h = 60, 30
    before = bytes([40, 40, 40] * (w * h))
    after = bytearray(before)
    for y in range(0, 8):
        for x in range(0, 12):
            off = (y * w + x) * 3
            after[off:off + 3] = bytes([255, 255, 255])
    diff = diff_images(
        decode_png(encode_png(w, h, before)),
        decode_png(encode_png(w, h, bytes(after))),
    )
    assert diff.changed == 96
    assert diff.total == w * h
    assert diff.bbox == (0, 0, 11, 7)
    assert diff.ratio == pytest.approx(96 / (w * h) * 100, rel=1e-3)
    assert band_of(diff.bbox, w, h) == "верх слева"
    assert not diff.resized


def test_diff_of_identical_frames_is_zero() -> None:
    image = decode_png(encode_png(4, 4, bytes([7, 7, 7] * 16)))
    diff = diff_images(image, image)
    assert diff.changed == 0
    assert diff.bbox is None


def test_diff_flags_resized_frame() -> None:
    small = decode_png(encode_png(2, 2, bytes([0, 0, 0] * 4)))
    big = decode_png(encode_png(4, 2, bytes([0, 0, 0] * 8)))
    assert diff_images(small, big).resized


def test_band_of_names_every_corner() -> None:
    w, h = 90, 90
    assert band_of((0, 0, 10, 10), w, h) == "верх слева"
    assert band_of((80, 0, 90, 10), w, h) == "верх справа"
    assert band_of((0, 80, 10, 90), w, h) == "низ слева"
    assert band_of((80, 80, 90, 90), w, h) == "низ справа"
    assert band_of((40, 40, 50, 50), w, h) == "середина по центру"
    assert band_of(None, w, h) == ""


# ------------------------------------------------------- измерения → находки


def _payload(**over: Any) -> dict:
    base: dict[str, Any] = {
        "errors": [],
        "console": [],
        "failed": [],
        "viewports": {
            "desktop": {"innerWidth": 1280, "scrollWidth": 1280, "textLen": 90, "images": [],
                        "targets": []},
        },
    }
    base.update(over)
    return base


def _kinds(issues: list[BrowserIssue]) -> set[str]:
    return {i.title.split(":")[0] for i in issues}


def test_page_errors_and_console_become_functional_findings() -> None:
    issues = issues_from_payload(
        _payload(errors=["TypeError: x is not a function"], console=["Uncaught ReferenceError"]),
        [], page=PAGE,
    )
    areas = {i.title.split(":")[0]: i for i in issues}
    err = next(i for i in issues if "падает в браузере" in i.title)
    con = next(i for i in issues if "консоли" in i.title)
    assert err.area == "functional" and err.severity == "error"
    assert con.area == "functional" and con.severity == "error"
    assert "TypeError" in err.title
    assert all(i.file == PAGE for i in issues)
    assert areas  # не пустой разбор


def test_failed_requests_ignore_browser_noise() -> None:
    """favicon и data:-URL браузер запрашивает сам — это не находка."""
    quiet = issues_from_payload(
        _payload(failed=["http://127.0.0.1/favicon.ico", "data:image/png;base64,AAA"]),
        [], page=PAGE,
    )
    assert quiet == []
    loud = issues_from_payload(_payload(failed=["http://127.0.0.1/app.js"]), [], page=PAGE)
    assert [i.severity for i in loud] == ["warning"]
    assert "Не загрузилось" in loud[0].title


def test_white_screen_is_critical() -> None:
    issues = issues_from_payload(
        _payload(viewports={"mobile": {"innerWidth": 390, "scrollWidth": 390, "textLen": 0}}),
        [], page=PAGE,
    )
    white = next(i for i in issues if "Белый экран" in i.title)
    assert white.severity == "critical"
    assert white.viewport == "mobile"
    assert white.area == "design"


def test_horizontal_overflow_names_the_viewport() -> None:
    issues = issues_from_payload(
        _payload(viewports={
            "desktop": {"innerWidth": 1280, "scrollWidth": 1344, "textLen": 90},
        }),
        [], page=PAGE,
    )
    overflow = next(i for i in issues if "Горизонтальная прокрутка" in i.title)
    assert "desktop" in overflow.title and "64 px" in overflow.title
    assert overflow.severity == "error"
    assert overflow.viewport == "desktop"


def test_broken_images_and_small_touch_targets() -> None:
    issues = issues_from_payload(
        _payload(viewports={
            "desktop": {"innerWidth": 1280, "scrollWidth": 1280, "textLen": 90,
                        "images": [{"src": "logo.png", "ok": False}]},
            "mobile": {"innerWidth": 390, "scrollWidth": 390, "textLen": 90,
                       "targets": [{"tag": "button", "text": "Оставить заявку",
                                    "w": 20, "h": 18}]},
        }),
        [], page=PAGE,
    )
    broken = next(i for i in issues if "Битые изображения" in i.title)
    small = next(i for i in issues if "Мелкие цели нажатия" in i.title)
    assert broken.severity == "error" and "logo.png" in broken.detail
    assert small.severity == "warning" and small.viewport == "mobile"


def test_regression_over_threshold_is_error_with_address() -> None:
    diff = ShotDiff(
        viewport="desktop", width=1280, height=800, changed_pixels=4000,
        total_pixels=1024000, ratio=5.0, bbox=(900, 600, 1200, 780), band="низ справа",
    )
    issues = issues_from_payload(_payload(), [diff], diff_threshold=DIFF_THRESHOLD_PCT, page=PAGE)
    regression = next(i for i in issues if "Визуальная регрессия" in i.title)
    assert regression.severity == "error"
    assert regression.viewport == "desktop"
    assert "низ справа" in regression.title
    assert "5.0%" in regression.title
    assert regression.file == PAGE


def test_small_diff_is_info_and_not_blocking() -> None:
    diff = ShotDiff(
        viewport="mobile", width=390, height=844, changed_pixels=39, total_pixels=329160,
        ratio=0.4, band="верх по центру",
    )
    issues = issues_from_payload(_payload(), [diff], diff_threshold=2.0, page=PAGE)
    assert [i.severity for i in issues] == ["info"]
    assert not [i for i in issues if i.severity in ("error", "critical")]


def test_fresh_baseline_is_not_a_regression() -> None:
    """Эталон снят в этом же прогоне: сравнивать было не с чем."""
    diff = ShotDiff(
        viewport="desktop", width=1280, height=800, ratio=99.0, baseline_created=True,
    )
    assert issues_from_payload(_payload(), [diff], page=PAGE) == []


def test_clean_measurements_produce_no_issues() -> None:
    assert issues_from_payload(_payload(), [], page=PAGE) == []


# ------------------------------------------------------------------ верификатор


def _verifier(workdir: Path) -> IndependentVerifier:
    return IndependentVerifier(llm=None, workdir=workdir)


def _regression(ratio: float = 5.0) -> BrowserReport:
    return BrowserReport(
        project_id="p", verdict="fail", page=PAGE, viewports=["desktop", "mobile"],
        diffs=[ShotDiff(
            viewport="desktop", width=1280, height=800, changed_pixels=4000,
            total_pixels=1024000, ratio=ratio, band="верх слева",
            diff_image="browser-verify/diff/desktop.png",
        )],
        issues=[BrowserIssue(
            area="design", severity="error",
            title=f"Визуальная регрессия на desktop: {ratio:.1f}% пикселей изменилось",
            detail="изменилось 4000 из 1024000 пикселей", viewport="desktop", file=PAGE,
        )],
    )


def test_browser_findings_reach_the_report_with_an_address(tmp_path: Path) -> None:
    browser = _regression()
    # Находка без экрана в заголовке: экран обязан доехать в деталях.
    browser.issues.append(BrowserIssue(
        area="design", severity="warning",
        title="Мелкие цели нажатия на телефоне: 1 (меньше 30 px)",
        detail="button «Оставить заявку» 20×18 px", viewport="mobile", file=PAGE,
    ))
    report = VerificationReport(project_id="p")
    _verifier(tmp_path)._check_browser(report, browser)
    finding = next(f for f in report.findings if "Визуальная регрессия" in f.title)
    assert finding.area == "design"
    assert finding.severity == "error"
    assert finding.file == PAGE
    assert "изменилось 4000" in finding.detail
    small = next(f for f in report.findings if "Мелкие цели" in f.title)
    assert "экран mobile" in small.detail
    assert "20×18" in small.detail
    assert "browser:screenshot" in report.checks_run
    assert "browser:diff:desktop" in report.checks_run
    assert report.browser_report is not None
    assert report.browser_report["verdict"] == "fail"
    assert len(report.browser_report["issues"]) == 2


def test_blocking_browser_finding_fails_the_verdict(tmp_path: Path) -> None:
    report = VerificationReport(project_id="p")
    _verifier(tmp_path)._check_browser(report, _regression())
    assert report.compute_verdict().verdict == "failed"


def test_info_only_browser_report_keeps_the_verdict_passed(tmp_path: Path) -> None:
    soft = BrowserReport(
        project_id="p", verdict="pass", page=PAGE, viewports=["desktop"],
        diffs=[ShotDiff(viewport="desktop", width=1280, height=800, ratio=0.3, band="верх слева")],
        issues=[BrowserIssue(
            area="design", severity="info",
            title="Небольшие отличия от эталона на desktop: 0.3% пикселей", file=PAGE,
        )],
    )
    report = VerificationReport(project_id="p")
    _verifier(tmp_path)._check_browser(report, soft)
    assert report.compute_verdict().verdict == "passed"


def test_skipped_and_failed_runs_are_honest_warnings(tmp_path: Path) -> None:
    """`skipped`/`error` — не зелёный, но и не приговор: предупреждение."""
    verifier = _verifier(tmp_path)
    skipped = VerificationReport(project_id="p")
    verifier._check_browser(
        skipped,
        BrowserReport(project_id="p", verdict="skipped", reason="playwright не установлен"),
    )
    assert skipped.findings[0].severity == "warning"
    assert "пропущена" in skipped.findings[0].title
    assert "playwright не установлен" in skipped.findings[0].detail
    assert skipped.compute_verdict().verdict == "passed"
    assert "browser:screenshot:skipped" in skipped.checks_run

    broken = VerificationReport(project_id="p")
    verifier._check_browser(
        broken, BrowserReport(project_id="p", verdict="error", reason="браузер не дал измерений"),
    )
    assert "не состоялась" in broken.findings[0].title
    assert broken.compute_verdict().verdict == "passed"


def test_no_browser_report_adds_nothing(tmp_path: Path) -> None:
    report = VerificationReport(project_id="p")
    _verifier(tmp_path)._check_browser(report, None)
    assert report.findings == []
    assert report.browser_report is None


# ------------------------------------------------------------------- авто-фикс


def test_regression_becomes_a_fix_task_with_a_runnable_check(tmp_path: Path) -> None:
    """Находка с адресом уходит в тот же авто-фикс, что и остальные дефекты."""
    report = VerificationReport(project_id="p")
    _verifier(tmp_path)._check_browser(report, _regression())
    report.compute_verdict()
    graph = TaskGraph(
        project_id="p",
        architecture_summary="Статическая страница продукта для браузерной приёмки.",
    )
    tasks = autofix.fix_tasks_from_report(graph, report)
    assert tasks, "блокирующая находка обязана стать задачей-фиксом"
    assert "Визуальная регрессия" in tasks[0].title
    assert tasks[0].test_spec == f"test -f {PAGE}"


# ------------------------------------------------------ полный проход (без браузера)


def _product(tmp_path: Path) -> Path:
    tmp_path.mkdir(parents=True, exist_ok=True)
    (tmp_path / PAGE).write_text(
        "<!DOCTYPE html><html><body><h1>Привет</h1></body></html>", encoding="utf-8",
    )
    return tmp_path


def test_run_skipped_when_disabled(tmp_path: Path) -> None:
    report = BrowserVerifier(enabled=False).run(_product(tmp_path), project_id="p")
    assert report.verdict == "skipped"
    assert "выключен" in report.reason


def test_run_skipped_without_a_start_page(tmp_path: Path) -> None:
    report = BrowserVerifier(enabled=True).run(tmp_path, project_id="p")
    assert report.verdict == "skipped"
    assert "страницы нет" in report.reason


def test_run_skipped_without_playwright(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(browser_verify, "playwright_available", lambda: False)
    report = BrowserVerifier(enabled=True).run(_product(tmp_path), project_id="p")
    assert report.verdict == "skipped"
    assert "playwright" in report.reason


def _fake_shoot(root: Path, diff_ratio: float) -> tuple[dict, str]:
    """Подменить зонд: кадры пишем сами, измерения — как отдал бы браузер."""
    shots = root / BrowserVerifier.ARTIFACT_DIR / BrowserVerifier.SHOTS_DIR
    shots.mkdir(parents=True, exist_ok=True)
    png = encode_png(4, 4, bytes([30, 30, 30] * 16))
    payload: dict[str, Any] = {"viewports": {}, "diffs": {}, "console": [], "errors": [],
                               "failed": []}
    for name in ("desktop", "mobile"):
        shot = shots / f"{name}.png"
        shot.write_bytes(png)
        payload["viewports"][name] = {
            "innerWidth": 1280, "scrollWidth": 1280, "textLen": 90,
            "images": [], "targets": [], "shot": str(shot),
        }
        payload["diffs"][name] = {
            "changed": int(diff_ratio * 100), "total": 10000, "ratio": diff_ratio,
            "bbox": [0, 0, 4, 4], "width": 1280, "height": 800,
        }
    return payload, "fake-probe ok"


def test_run_takes_the_baseline_then_catches_the_regression(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Первый проход снимает эталон, второй — ловит регрессию с адресом."""
    root = _product(tmp_path)
    monkeypatch.setattr(browser_verify, "playwright_available", lambda: True)
    monkeypatch.setattr(
        BrowserVerifier, "_shoot",
        lambda self, r, rel: _fake_shoot(r, 0.0),
    )
    verifier = BrowserVerifier(enabled=True, diff_threshold_pct=0.5)
    first = verifier.run(root, project_id="p")
    assert first.verdict == "pass"
    assert sorted(d.viewport for d in first.diffs if d.baseline_created) == ["desktop", "mobile"]
    assert first.issues == []

    monkeypatch.setattr(
        BrowserVerifier, "_shoot",
        lambda self, r, rel: _fake_shoot(r, 5.0),
    )
    second = verifier.run(root, project_id="p")
    assert second.verdict == "fail"
    regression = next(i for i in second.issues if "Визуальная регрессия" in i.title)
    assert regression.viewport == "desktop"
    assert regression.severity == "error"
    assert "верх слева" in regression.title
    assert not any(d.baseline_created for d in second.diffs)


def test_run_writes_a_report_next_to_the_artifacts(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    root = _product(tmp_path)
    monkeypatch.setattr(browser_verify, "playwright_available", lambda: True)
    monkeypatch.setattr(BrowserVerifier, "_shoot", lambda self, r, rel: _fake_shoot(r, 0.0))
    BrowserVerifier(enabled=True).run(root, project_id="p")
    written = root / BrowserVerifier.ARTIFACT_DIR / BrowserVerifier.REPORT_NAME
    assert written.is_file()
    payload = json.loads(written.read_text("utf-8"))
    assert payload["project_id"] == "p"
    assert payload["page"] == PAGE
    assert payload["verdict"] == "pass"


def test_run_is_error_when_the_probe_gives_nothing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    root = _product(tmp_path)
    monkeypatch.setattr(browser_verify, "playwright_available", lambda: True)
    monkeypatch.setattr(BrowserVerifier, "_shoot", lambda self, r, rel: (None, "Traceback: boom"))
    report = BrowserVerifier(enabled=True).run(root, project_id="p")
    assert report.verdict == "error"
    assert "измерений" in report.reason


# -------------------------------------------------------------- сводки и строки


def test_issues_as_lines_names_severity_title_and_viewport() -> None:
    report = _regression()
    lines = issues_as_lines(report)
    assert lines and lines[0].startswith("error: ")
    assert "[desktop]" in lines[0]
    assert issues_as_lines(report, limit=0) == []


def test_summary_line_tells_the_worst_diff() -> None:
    report = _regression(ratio=7.5)
    line = report.summary_line()
    assert "экранов 2" in line
    assert "блокирующих 1" in line
    assert "7.5%" in line
    assert report.worst_diff().viewport == "desktop"


def test_summary_line_for_skipped_and_error(tmp_path: Path) -> None:
    assert "пропущен" in BrowserReport(verdict="skipped", reason="нет браузера").summary_line()
    assert "не состоялся" in BrowserReport(verdict="error", reason="нет кадров").summary_line()


def test_has_verdict_is_false_for_skipped_and_error() -> None:
    assert BrowserReport(verdict="pass").has_verdict()
    assert BrowserReport(verdict="fail").has_verdict()
    assert not BrowserReport(verdict="skipped").has_verdict()
    assert not BrowserReport(verdict="error").has_verdict()
