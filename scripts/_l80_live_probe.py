"""Живой прогон проверки связности JS и HTML (L80) — ручной пробник, не тест.

Показывает на настоящем продукте `real-12` (том самом инвойс-генераторе, что
уехал в свет) ровно ту разницу, из-за которой живой прогон вскрыл дефект при
зелёном отчёте: 29 проверок прошли, качество 100/A, а кнопка «+ Добавить
позицию» была мертва (app.js спрашивал `#add-item-btn`, в разметке был
`#add-item-button`). Шесть фаз, без сети и без токенов:

  * **real12** — `check_wiring` по починенному продукту: страница и скрипт
    связаны, `missing` пуст, печатаются все пять ответов `as_lines()`;
  * **broken** — тот же продукт копируется во временный каталог, в копии
    возвращается исходный дефект (`add-item-button` → `add-item-btn`):
    сверка снова видит пропажу, `add-item-button` попадает в «никому не нужен»;
  * **verdict** — `IndependentVerifier._check_wiring`: на дефектной копии
    находка `error` и вердикт `failed`, на починенном продукте — `passed` и
    ни одной блокирующей находки;
  * **browser** — `external:playwright_page` обязательна для веб-продукта:
    при отсутствии браузера отчёт получает `external:playwright_page:not-run` и
    предупреждение, а не тихое `:skipped` (здесь playwright гасится намеренно,
    чтобы пробник был воспроизводим офлайн);
  * **score** — штраф в качестве: −10 за непроведённую браузерную проверку и
    разложение −30 за пропавший id (компонент верификации + блокирующая находка);
  * **dynamic** — id, собранный на ходу (`getElementById('col-' + status)`),
    не считается пропажей: иначе живой продукт `real-13` получал бы «error»
    за префикс `col-`, которого в разметке и не должно быть.

    python scripts/_l80_live_probe.py [каталог_прогона]

Пробник ничего не меняет в `real-12`: копия живёт во временном каталоге.
"""

from __future__ import annotations

import json
import sys
import tempfile
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "src"))

REAL = ROOT / "data/real/projects/real-12"
REAL13 = ROOT / "data/real/projects/real-13"
CORE_FILES = ("index.html", "app.js", "style.css")


# ------------------------------------------------------------------- фазы


def _copy_core(source: Path, target: Path) -> list[str]:
    copied: list[str] = []
    for name in CORE_FILES:
        path = source / name
        if not path.is_file():
            continue
        target.mkdir(parents=True, exist_ok=True)
        (target / name).write_text(path.read_text(encoding="utf-8"), encoding="utf-8")
        copied.append(name)
    return copied


def _real12_phase(real: Path) -> dict[str, Any]:
    """Фаза 1: сверка настоящего product-а после починки."""
    from factory.services.dom_wiring import check_wiring

    report = check_wiring(real)
    return {
        "applicable": report.applicable,
        "ok": report.ok,
        "pages": len(report.pages),
        "scripts": len(report.scripts),
        "missing": sorted(report.missing),
        "unused": sorted(report.unused),
        "broken": list(report.broken),
        "orphans": list(report.orphans),
        "lines": report.as_lines(),
    }


def _broken_phase(real: Path, workdir: Path) -> dict[str, Any]:
    """Фаза 2: дефект real-12, возвращённый в копию продукта."""
    from factory.services.dom_wiring import check_wiring

    broken = workdir / "broken"
    copied = _copy_core(real, broken)
    app = broken / "app.js"
    if not app.is_file():
        return {"copied": copied, "mutation_landed": False}
    text = app.read_text(encoding="utf-8")
    mutated = text.replace("'add-item-button'", "'add-item-btn'")
    app.write_text(mutated, encoding="utf-8")

    report = check_wiring(broken)
    return {
        "copied": copied,
        "mutation_landed": mutated != text,
        "applicable": report.applicable,
        "ok": report.ok,
        "missing": sorted(report.missing),
        "missing_on_page": report.missing.get("add-item-btn"),
        "unused_has_old_id": "add-item-button" in report.unused,
    }


def _verdict_phase(real: Path, workdir: Path) -> dict[str, Any]:
    """Фаза 3: вердикт верификатора — дефект блокирует, починка проходит."""
    from factory.agents.verifier import IndependentVerifier
    from factory.domain.verification import VerificationReport

    clean_report = VerificationReport(project_id="real-12")
    IndependentVerifier(llm=None, workdir=real)._check_wiring(clean_report)

    broken = workdir / "broken"
    broken_report = VerificationReport(project_id="real-12-broken")
    IndependentVerifier(llm=None, workdir=broken)._check_wiring(broken_report)
    errors = [f for f in broken_report.findings if f.severity == "error"]

    return {
        "clean_checks_run": list(clean_report.checks_run),
        "clean_blocking": len(clean_report.blocking_findings()),
        "clean_verdict": clean_report.compute_verdict().verdict,
        "broken_checks_run": list(broken_report.checks_run),
        "broken_error_titles": [f.title for f in errors],
        "broken_error_file": errors[0].file if errors else "",
        "broken_error_quotes_id": bool(errors) and "add-item-btn" in errors[0].detail,
        "broken_verdict": broken_report.compute_verdict().verdict,
    }


def _browser_phase(real: Path) -> dict[str, Any]:
    """Фаза 4: браузер не поднялся — это непроверенный веб-продукт, а не «неприменимо»."""
    from factory.agents import verifier as verifier_mod
    from factory.domain.verification import VerificationReport
    from factory.services import external_checks as ec

    page = ec.page_entry(real)
    installed = ec._has_playwright()
    original = ec._has_playwright
    ec._has_playwright = lambda: False  # noqa: E731 — гасим намеренно, офлайн-воспроизводимость
    try:
        res = ec.check_playwright_page(real)
    finally:
        ec._has_playwright = original

    original_run = verifier_mod.run_external_checks
    verifier_mod.run_external_checks = lambda workdir: [res]  # noqa: E731
    try:
        report = VerificationReport(project_id="real-12")
        verifier_mod.IndependentVerifier(
            llm=None, workdir=real, external_checks=True,
        )._check_external(report)
    finally:
        verifier_mod.run_external_checks = original_run

    return {
        "start_page": page.name if page else "",
        "playwright_installed_here": installed,
        "required": res.required,
        "ran": res.ran,
        "detail_mentions_install": "pip install playwright" in res.detail,
        "checks_run": list(report.checks_run),
        "warning_titles": [f.title for f in report.findings if f.severity == "warning"],
        "blocking": len(report.blocking_findings()),
    }


def _score_phase() -> dict[str, Any]:
    """Фаза 5: штрафы качества — за браузер и за пропавший id."""
    from factory.domain.verification import Finding, VerificationReport
    from factory.services.quality_score import (
        UNVERIFIED_BROWSER_MARK,
        compute_quality_score,
    )

    clean = compute_quality_score(
        report=VerificationReport(project_id="real-12", verdict="passed"),
    )
    unverified = compute_quality_score(
        report=VerificationReport(
            project_id="real-12", verdict="passed", checks_run=[UNVERIFIED_BROWSER_MARK],
        ),
    )
    broken_report = VerificationReport(
        project_id="real-12",
        verdict="failed",
        checks_run=["wiring:dom"],
        findings=[
            Finding(
                area="functional",
                severity="error",
                title="JS ищет id, которого нет в разметке",
                detail="getElementById('add-item-btn') не находит элемент ни на одной странице",
            ),
        ],
    )
    broken = compute_quality_score(report=broken_report)
    return {
        "clean_total": clean.total,
        "unverified_total": unverified.total,
        "browser_delta": round(clean.total - unverified.total, 1),
        "broken_total": broken.total,
        "wiring_delta": round(clean.total - broken.total, 1),
        "clean_penalties": list(clean.penalties),
        "unverified_penalties": list(unverified.penalties),
        "broken_penalties": list(broken.penalties),
    }


def _dynamic_phase(workdir: Path) -> dict[str, Any]:
    """Фаза 6: id, собранный на ходу, — не пропажа (случай живого продукта real-13)."""
    from factory.services.dom_wiring import check_wiring

    tiny = workdir / "dynamic"
    tiny.mkdir(parents=True, exist_ok=True)
    (tiny / "index.html").write_text(
        '<section class="column" id="col-todo"></section>'
        '<script src="app.js"></script>',
        encoding="utf-8",
    )
    (tiny / "app.js").write_text(
        "var column = document.getElementById('col-' + status);",
        encoding="utf-8",
    )
    small = check_wiring(tiny)
    out: dict[str, Any] = {
        "tiny_missing": sorted(small.missing),
        "tiny_ok": small.ok,
        "real13_present": REAL13.is_dir(),
    }
    if REAL13.is_dir():
        real = check_wiring(REAL13)
        out["real13_missing"] = sorted(real.missing)
        out["real13_ok"] = real.ok
        out["real13_unused"] = sorted(real.unused)
    return out


# ------------------------------------------------------------------- сборка


def main() -> int:
    if not REAL.is_dir():
        print(json.dumps({"ok": False, "error": f"нет каталога {REAL}"}, ensure_ascii=False))
        return 1
    workdir = (
        Path(sys.argv[1]) if len(sys.argv) > 1
        else Path(tempfile.mkdtemp(prefix="l80-probe-"))
    )
    workdir.mkdir(parents=True, exist_ok=True)

    report: dict[str, Any] = {
        "real": str(REAL),
        "workdir": str(workdir),
        "real12": _real12_phase(REAL),
        "broken": _broken_phase(REAL, workdir),
        "verdict": _verdict_phase(REAL, workdir),
        "browser": _browser_phase(REAL),
        "score": _score_phase(),
        "dynamic": _dynamic_phase(workdir),
    }

    checks = [
        report["real12"]["applicable"],
        report["real12"]["ok"],
        report["real12"]["pages"] >= 1,
        report["real12"]["scripts"] >= 1,
        report["real12"]["missing"] == [],
        report["real12"]["broken"] == [],
        "add-item-button" not in report["real12"]["unused"],
        report["broken"]["mutation_landed"],
        report["broken"]["applicable"],
        not report["broken"]["ok"],
        report["broken"]["missing"] == ["add-item-btn"],
        report["broken"]["missing_on_page"] == ("index.html",),
        report["broken"]["unused_has_old_id"],
        report["verdict"]["clean_checks_run"] == ["wiring:dom"],
        report["verdict"]["clean_blocking"] == 0,
        report["verdict"]["clean_verdict"] == "passed",
        report["verdict"]["broken_checks_run"] == ["wiring:dom"],
        report["verdict"]["broken_verdict"] == "failed",
        report["verdict"]["broken_error_titles"] == ["JS ищет id, которого нет в разметке"],
        report["verdict"]["broken_error_file"] == "index.html",
        report["verdict"]["broken_error_quotes_id"],
        report["browser"]["start_page"] != "",
        report["browser"]["required"] is True,
        report["browser"]["ran"] is False,
        report["browser"]["detail_mentions_install"],
        report["browser"]["checks_run"] == ["external:playwright_page:not-run"],
        report["browser"]["warning_titles"] == ["Браузерная проверка не выполнялась"],
        report["score"]["browser_delta"] == 10.0,
        report["score"]["wiring_delta"] == 30.0,
        report["score"]["clean_penalties"] == [],
        any("браузерная проверка" in p for p in report["score"]["unverified_penalties"]),
        any("блокирующих находок 1" in p for p in report["score"]["broken_penalties"]),
        report["dynamic"]["tiny_missing"] == [],
        report["dynamic"]["tiny_ok"],
        report["dynamic"].get("real13_missing", []) == [],
        report["dynamic"].get("real13_ok", True),
    ]
    report["ok"] = all(checks)
    report["failed"] = [index for index, ok in enumerate(checks) if not ok]
    print(json.dumps(report, ensure_ascii=False, indent=2))
    return 0 if report["ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
