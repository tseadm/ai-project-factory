"""Живой прогон браузерного визуального цикла (L94) — ручной пробник, не тест.

Что показывает: у фабрики появился собственный судья интерфейса —
«скриншот → дифф → находка с адресом → задача-фикс», без вердиктов от LLM.

Фазы:

  * **pixels** — PNG-кодек и попиксельный дифф на синтетических кадрах:
    кодирование/декодирование совпадает байт в байт, один изменённый блок
    даёт долю пикселей, прямоугольник и словесный адрес («верх слева»);
  * **mapping** — `issues_from_payload` на измерениях браузера: белый экран,
    ошибка в консоли, горизонтальная прокрутка, битая картинка, мелкие цели
    нажатия и визуальная регрессия выше порога — каждая находка с экраном и
    файлом; когда всё совпало — находок нет;
  * **verifier** — те же находки внутри `IndependentVerifier`: блокирующая
    регрессия делает вердикт `failed` и попадает в `browser_report`, а
    пропущенный прогон даёт честное предупреждение и зелёного не рисует;
  * **cycle** — настоящий продукт в каталоге прогона: первый проход снимает
    эталон (два экрана), затем правим вёрстку — второй проход ловит
    регрессию с адресом, а `autofix` превращает её в задачу-фикс.

    python scripts/_l94_live_probe.py [каталог_прогона]

Пробник работает в отдельном каталоге: `data/projects` не меняется, сеть
наружу не используется (локальный сервер на loopback).
"""

from __future__ import annotations

import json
import sys
import tempfile
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "src"))

from factory.agents.verifier import IndependentVerifier  # noqa: E402
from factory.domain.browser import BrowserIssue, BrowserReport, ShotDiff  # noqa: E402
from factory.domain.task import TaskGraph  # noqa: E402
from factory.domain.verification import VerificationReport  # noqa: E402
from factory.services import autofix  # noqa: E402
from factory.services.browser_verify import (  # noqa: E402
    BrowserVerifier,
    band_of,
    decode_png,
    diff_images,
    encode_png,
    issues_from_payload,
)

PROJECT = "l94-browser"

_PAGE = """<!DOCTYPE html>
<html lang="ru">
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width, initial-scale=1">
  <title>L94 probe</title>
  <style>
    body { font-family: system-ui, sans-serif; margin: 0; padding: 24px; }
    header { background: #1a1a2e; color: #fff; padding: 24px; }
    main { padding: 16px 0; }
  </style>
</head>
<body>
  <header><h1>Продукт для браузерной приёмки</h1></header>
  <main>
    <p>Страница, которую видит человек: два экрана, эталон и дифф.</p>
    <button type="button">Оставить заявку</button>
  </main>
</body>
</html>
"""


# ------------------------------------------------------------------- хелперы


def _product(workdir: Path) -> Path:
    """Каталог продукта со стартовой страницей."""
    root = workdir / PROJECT
    root.mkdir(parents=True, exist_ok=True)
    (root / "index.html").write_text(_PAGE, encoding="utf-8")
    return root


def _band_of(bbox: tuple[int, int, int, int], w: int, h: int) -> str:
    try:
        return band_of(bbox, w, h)
    except Exception as exc:  # noqa: BLE001 — пробник собирает отчёт, а не падает
        return f"ошибка: {exc}"


# --------------------------------------------------------------------- фазы


def _pixels_phase(workdir: Path) -> dict[str, Any]:
    """PNG-кодек и дифф: доля пикселей, прямоугольник и словесный адрес."""
    w, h = 60, 30
    before_px = bytes([40, 40, 40] * (w * h))
    after_px = bytearray(before_px)
    for y in range(0, 8):
        for x in range(0, 12):
            off = (y * w + x) * 3
            after_px[off:off + 3] = bytes([255, 255, 255])
    before = decode_png(encode_png(w, h, before_px))
    after = decode_png(encode_png(w, h, bytes(after_px)))
    diff = diff_images(before, after)
    checks: dict[str, Any] = {
        "roundtrip": before.rgb == before_px,
        "size": (before.width, before.height) == (w, h),
        "changed_pixels": diff.changed,
        "total_pixels": diff.total,
        "ratio": round(diff.ratio, 2),
        "bbox": list(diff.bbox or ()),
        "band": _band_of(diff.bbox, w, h) if diff.bbox else "",
        "identical": diff_images(before, before).changed == 0,
    }
    ok = bool(
        checks["roundtrip"]
        and checks["size"]
        and checks["changed_pixels"] == 96
        and checks["bbox"] == [0, 0, 11, 7]
        and checks["band"] == "верх слева"
        and checks["identical"]
    )
    return {"ok": ok, "checks": checks}


def _mapping_phase(_workdir: Path) -> dict[str, Any]:
    """Измерения браузера → находки с адресом (без запуска браузера)."""
    page = "index.html"
    payload = {
        "errors": ["TypeError: cannot read properties of undefined"],
        "console": ["Uncaught ReferenceError: foo is not defined"],
        "failed": ["http://127.0.0.1/app.js"],
        "viewports": {
            "desktop": {
                "innerWidth": 1280, "scrollWidth": 1400, "textLen": 120,
                "images": [{"src": "logo.png", "ok": False}],
                "targets": [],
            },
            "mobile": {
                "innerWidth": 390, "scrollWidth": 390, "textLen": 0,
                "images": [],
                "targets": [{"tag": "button", "text": "Оставить заявку", "w": 24, "h": 18}],
            },
        },
    }
    diff = ShotDiff(
        viewport="desktop", width=1280, height=800, changed_pixels=4000,
        total_pixels=1024000, ratio=0.39, bbox=(900, 600, 1200, 780), band="низ справа",
    )
    issues = issues_from_payload(payload, [diff], diff_threshold=0.1, page=page)
    titles = [i.title for i in issues]
    kinds = {
        "page_error": any("падает в браузере" in t for t in titles),
        "console": any("консоли" in t for t in titles),
        "failed_requests": any("Не загрузилось" in t for t in titles),
        "empty_screen": any("Белый экран" in t for t in titles),
        "overflow": any("Горизонтальная прокрутка на desktop" in t for t in titles),
        "broken_image": any("Битые изображения" in t for t in titles),
        "small_targets": any("Мелкие цели нажатия" in t for t in titles),
        "regression": any("Визуальная регрессия на desktop" in t for t in titles),
        "addressed": all(i.file == page for i in issues),
    }
    clean = issues_from_payload(
        {"viewports": {"desktop": {"innerWidth": 1280, "scrollWidth": 1280, "textLen": 80}}},
        [ShotDiff(viewport="desktop", width=1280, height=800, ratio=0.0)],
        diff_threshold=0.1, page=page,
    )
    checks: dict[str, Any] = {
        "issues": len(issues),
        "kinds": kinds,
        "clean_count": len(clean),
        "severity": sorted({i.severity for i in issues}),
    }
    ok = all(kinds.values()) and not clean
    return {"ok": ok, "checks": checks}


def _verifier_phase(_workdir: Path) -> dict[str, Any]:
    """Те же находки внутри верификатора: вердикт, отчёт и честный пропуск."""
    verifier = IndependentVerifier(llm=None, workdir=Path("."))
    failed_report = VerificationReport(project_id="l94-probe")
    browser = BrowserReport(
        project_id="l94-probe", verdict="fail", page="index.html",
        viewports=["desktop", "mobile"],
        diffs=[ShotDiff(
            viewport="desktop", width=1280, height=800, changed_pixels=4000,
            total_pixels=1024000, ratio=0.39, band="верх слева",
            diff_image="browser-verify/diff/desktop.png",
        )],
        issues=[BrowserIssue(
            area="design", severity="error",
            title="Визуальная регрессия на desktop: 0.4% пикселей изменилось (верх слева)",
            detail="изменилось 4000 из 1024000 пикселей, порог 0.1%",
            viewport="desktop", file="index.html",
        )],
    )
    verifier._check_browser(failed_report, browser)
    failed_report.compute_verdict()
    blocked = [
        f for f in failed_report.findings
        if f.area == "design" and f.severity in ("error", "critical")
    ]
    skipped_report = VerificationReport(project_id="l94-probe")
    verifier._check_browser(
        skipped_report,
        BrowserReport(
            project_id="l94-probe", verdict="skipped",
            reason="playwright не установлен",
        ),
    )
    skipped_report.compute_verdict()
    checks: dict[str, Any] = {
        "failed_verdict": failed_report.verdict,
        "blocking_findings": len(blocked),
        "browser_report_attached": bool(failed_report.browser_report),
        "checks_run": failed_report.checks_run,
        "skipped_verdict": skipped_report.verdict,
        "skipped_warnings": [f.title for f in skipped_report.findings],
    }
    ok = (
        failed_report.verdict == "failed"
        and len(blocked) == 1
        and bool(failed_report.browser_report)
        and "browser:diff:desktop" in failed_report.checks_run
        and bool(skipped_report.findings)
        and "пропущена" in skipped_report.findings[0].title
    )
    return {"ok": ok, "checks": checks}


def _cycle_phase(workdir: Path) -> dict[str, Any]:
    """Настоящий браузер: эталон → правка вёрстки → регрессия → задача-фикс."""
    root = _product(workdir)
    verifier = BrowserVerifier(enabled=True, timeout_seconds=180.0, diff_threshold_pct=0.5)
    if not verifier.available():
        return {"ok": True, "skipped": True, "checks": {"reason": "playwright не установлен"}}
    first = verifier.run(root, project_id=PROJECT)
    if not first.has_verdict():
        return {
            "ok": False,
            "checks": {"verdict": first.verdict, "reason": first.reason[:300]},
        }
    # Правим вёрстку заметно: большой блок сверху сдвигает всё остальное.
    html = (root / "index.html").read_text(encoding="utf-8")
    (root / "index.html").write_text(
        html.replace(
            "<main>",
            '<main><div style="height:320px;background:#ff0055">Новый блок</div>',
        ),
        encoding="utf-8",
    )
    second = verifier.run(root, project_id=PROJECT)
    # Дальше — как в графе: находки браузера становятся находками отчёта,
    # а блокирующие находки — задачами-фиксами.
    independent = IndependentVerifier(llm=None, workdir=root)
    report_v = VerificationReport(project_id=PROJECT)
    independent._check_browser(report_v, second)
    report_v.compute_verdict()
    plan = TaskGraph(
        project_id=PROJECT,
        architecture_summary="Статическая страница продукта для браузерной приёмки.",
    )
    tasks = autofix.fix_tasks_from_report(plan, report_v)
    regression = [i for i in second.issues if "регрессия" in i.title]
    checks: dict[str, Any] = {
        "first_verdict": first.verdict,
        "first_baselines": [d.viewport for d in first.diffs if d.baseline_created],
        "second_verdict": second.verdict,
        "second_diffs": [
            {"viewport": d.viewport, "ratio": round(d.ratio, 2), "band": d.band}
            for d in second.diffs
        ],
        "regressions": len(regression),
        "first_regression": regression[0].title if regression else "",
        "fix_tasks": [t.title for t in tasks][:4],
        "fix_spec": (tasks[0].test_spec if tasks else "")[:120],
    }
    ok = (
        first.verdict == "pass"
        and len(checks["first_baselines"]) == 2
        and second.verdict == "fail"
        and bool(regression)
        and bool(tasks)
    )
    return {"ok": ok, "checks": checks}


# ---------------------------------------------------------------------- сборка


def _line(report: dict[str, Any]) -> str:
    """Короткая строка отчёта: кадры, находки и вердикт."""
    phases = report["phases"]
    cycle = phases.get("cycle", {}).get("checks", {})
    mapping = phases.get("mapping", {}).get("checks", {})
    return (
        f"находок из измерений: {mapping.get('issues', '?')}; "
        f"первый проход: {cycle.get('first_verdict', '?')}; "
        f"после правки вёрстки: {cycle.get('second_verdict', '?')}; "
        f"задач-фиксов: {len(cycle.get('fix_tasks', []) or [])}"
    )


def main() -> int:
    workdir = Path(sys.argv[1]) if len(sys.argv) > 1 else Path(
        tempfile.mkdtemp(prefix="l94-"),
    )
    workdir.mkdir(parents=True, exist_ok=True)
    report: dict[str, Any] = {"workdir": str(workdir), "phases": {}}
    order = [
        ("pixels", _pixels_phase),
        ("mapping", _mapping_phase),
        ("verifier", _verifier_phase),
        ("cycle", _cycle_phase),
    ]
    failed: list[str] = []
    for name, fn in order:
        try:
            result = fn(workdir)
        except Exception as exc:  # noqa: BLE001 — пробник обязан дойти до отчёта
            result = {"ok": False, "error": f"{type(exc).__name__}: {exc}"[:400]}
        report["phases"][name] = result
        if not result.get("ok"):
            failed.append(name)
    report["ok"] = not failed
    report["failed"] = failed
    report["line"] = _line(report)
    print(json.dumps(report, ensure_ascii=False, indent=2))
    return 0 if report["ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
