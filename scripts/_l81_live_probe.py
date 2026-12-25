"""Живой прогон сверки селекторов JS с разметкой (L81) — ручной пробник, не тест.

L80 свела id с id и пропустила живой дефект `real-13`: доска была пустой, потому
что `app.js` искал колонки как `[data-status="…"]`, а в разметке они помечены
`data-column`. Здесь это видно на настоящем продукте, без сети и без токенов —
шесть фаз:

  * **real13** — `check_wiring` по починенному продукту: `selectors_missing`
    пуст, `ok` истинно, в отчёте есть строка «селекторов без разметки: нет»;
  * **defect** — в копии продукта селектор возвращается к `[data-status="…"]`
    (правится только строка поиска, `dataset.column` остаётся): сверка снова
    видит пропажу и называет, чего именно не хватает — «атрибут data-status»;
  * **verdict** — `IndependentVerifier._check_wiring`: на дефектной копии
    находка `error` «JS ищет элемент по селектору, которого нет в разметке» и
    вердикт `failed`, на починенном продукте — `passed` без блокирующих;
  * **created** — имена, которые скрипт создаёт сам, пропажей не считаются:
    `classList.add('dragging')` + `querySelector('.dragging')` и
    `dataset.dndBound` + `querySelector('[data-dnd-bound]')` — чисто, а вот
    `.ghost`, которого не создаёт никто, — пропажа;
  * **dynamic** — то, что считается на ходу, не сверяется: `querySelector(sel)`,
    `'#row-' + i`, значение `[data-column="${status}"]`; а статическое значение
    `[data-column="done"]`, которого нет в разметке и в литералах, — пропажа;
  * **score** — штраф в качестве: блокирующая находка о селекторе снимает те же
    −30 (компонент верификации + находка), что и пропавший id.

    python scripts/_l81_live_probe.py [каталог_прогона]

Пробник ничего не меняет в `real-13`: копия живёт во временном каталоге.
"""

from __future__ import annotations

import json
import sys
import tempfile
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "src"))

REAL13 = ROOT / "data/real/projects/real-13"
CORE_FILES = ("index.html", "app.js", "style.css")

# Селектор, которым скрипт спрашивал колонки до починки, и разметка, которая
# помечает их `data-column`. Строка поиска правится отдельно: `dataset.column`
# в копии остаётся, иначе скрипт «создавал» бы `data-status` сам и пропажа
# считалась бы законной.
DEFECT_FROM = ".cards[data-column="
DEFECT_TO = ".cards[data-status="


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


def _real13_phase(real: Path) -> dict[str, Any]:
    """Фаза 1: сверка настоящего продукта после починки."""
    from factory.services.dom_wiring import check_wiring

    report = check_wiring(real)
    lines = report.as_lines()
    return {
        "applicable": report.applicable,
        "ok": report.ok,
        "pages": len(report.pages),
        "scripts": len(report.scripts),
        "missing": sorted(report.missing),
        "selectors_missing": sorted(report.selectors_missing),
        "broken": list(report.broken),
        "lines": lines,
        "selectors_line": lines[3] if len(lines) > 3 else "",
    }


def _defect_phase(real: Path, workdir: Path) -> dict[str, Any]:
    """Фаза 2: дефект real-13, возвращённый в копию продукта."""
    from factory.services.dom_wiring import check_wiring

    broken = workdir / "defect"
    copied = _copy_core(real, broken)
    app = broken / "app.js"
    if not app.is_file():
        return {"copied": copied, "mutation_landed": False}
    text = app.read_text(encoding="utf-8")
    mutated = text.replace(DEFECT_FROM, DEFECT_TO)
    app.write_text(mutated, encoding="utf-8")

    report = check_wiring(broken)
    selector = DEFECT_TO + '"${status}"]'
    return {
        "copied": copied,
        "mutation_landed": mutated != text,
        "applicable": report.applicable,
        "ok": report.ok,
        "missing": sorted(report.missing),
        "selectors_missing": sorted(report.selectors_missing),
        "selector_in_report": selector in " ".join(sorted(report.selectors_missing)),
        "tokens": {key: list(value) for key, value in sorted(report.selector_tokens.items())},
        "names_the_attribute": any(
            "атрибут data-status" in tokens for tokens in report.selector_tokens.values()
        ),
    }


def _verdict_phase(real: Path, workdir: Path) -> dict[str, Any]:
    """Фаза 3: вердикт верификатора — селектор блокирует, починка проходит."""
    from factory.agents.verifier import IndependentVerifier
    from factory.domain.verification import VerificationReport

    clean_report = VerificationReport(project_id="real-13")
    IndependentVerifier(llm=None, workdir=real)._check_wiring(clean_report)

    broken = workdir / "defect"
    broken_report = VerificationReport(project_id="real-13-defect")
    IndependentVerifier(llm=None, workdir=broken)._check_wiring(broken_report)
    errors = [f for f in broken_report.findings if f.severity == "error"]

    return {
        "clean_checks_run": list(clean_report.checks_run),
        "clean_blocking": len(clean_report.blocking_findings()),
        "clean_verdict": clean_report.compute_verdict().verdict,
        "broken_error_titles": [f.title for f in errors],
        "broken_error_file": errors[0].file if errors else "",
        "broken_error_quotes_selector": bool(errors)
        and "data-status" in errors[0].detail,
        "broken_verdict": broken_report.compute_verdict().verdict,
    }


def _created_phase(workdir: Path) -> dict[str, Any]:
    """Фаза 4: имена, созданные скриптом, — не пропажа; чужой класс — пропажа."""
    from factory.services.dom_wiring import check_wiring

    tiny = workdir / "created"
    tiny.mkdir(parents=True, exist_ok=True)
    (tiny / "index.html").write_text(
        '<section class="column"></section><script src="app.js"></script>',
        encoding="utf-8",
    )
    (tiny / "app.js").write_text(
        "card.classList.add('dragging');\n"
        "container.dataset.dndBound = 'true';\n"
        "document.querySelector('.dragging');\n"
        "document.querySelector('[data-dnd-bound]');\n",
        encoding="utf-8",
    )
    clean = check_wiring(tiny)

    ghost = workdir / "ghost"
    ghost.mkdir(parents=True, exist_ok=True)
    (ghost / "index.html").write_text(
        '<section class="column"></section><script src="app.js"></script>',
        encoding="utf-8",
    )
    (ghost / "app.js").write_text(
        "card.classList.add('dragging');\n"
        "document.querySelector('.ghost');\n",
        encoding="utf-8",
    )
    dirty = check_wiring(ghost)
    return {
        "clean_selectors_missing": sorted(clean.selectors_missing),
        "clean_ok": clean.ok,
        "ghost_selectors_missing": sorted(dirty.selectors_missing),
        "ghost_tokens": {key: list(value) for key, value in sorted(dirty.selector_tokens.items())},
        "ghost_ok": dirty.ok,
    }


def _dynamic_phase(workdir: Path) -> dict[str, Any]:
    """Фаза 5: динамика не сверяется, статическое значение — сверяется."""
    from factory.services.dom_wiring import check_wiring

    tiny = workdir / "dynamic-sel"
    tiny.mkdir(parents=True, exist_ok=True)
    (tiny / "index.html").write_text(
        '<section class="cards" data-column="todo"></section>'
        '<script src="app.js"></script>',
        encoding="utf-8",
    )
    (tiny / "app.js").write_text(
        "document.querySelector(selector);\n"
        "document.querySelector('#row-' + index);\n"
        'document.querySelector(`.cards[data-column="${status}"]`);\n',
        encoding="utf-8",
    )
    clean = check_wiring(tiny)

    wrong_value = workdir / "wrong-value"
    wrong_value.mkdir(parents=True, exist_ok=True)
    (wrong_value / "index.html").write_text(
        '<section class="cards" data-column="todo"></section>'
        '<script src="app.js"></script>',
        encoding="utf-8",
    )
    (wrong_value / "app.js").write_text(
        "document.querySelector('.cards[data-column=\"done\"]');\n",
        encoding="utf-8",
    )
    dirty = check_wiring(wrong_value)
    return {
        "dynamic_selectors_missing": sorted(clean.selectors_missing),
        "dynamic_ok": clean.ok,
        "wrong_value_selectors_missing": sorted(dirty.selectors_missing),
        "wrong_value_tokens": {
            key: list(value) for key, value in sorted(dirty.selector_tokens.items())
        },
    }


def _score_phase() -> dict[str, Any]:
    """Фаза 6: блокирующая находка о селекторе стоит те же −30."""
    from factory.domain.verification import Finding, VerificationReport
    from factory.services.quality_score import compute_quality_score

    clean = compute_quality_score(
        report=VerificationReport(project_id="real-13", verdict="passed"),
    )
    broken = compute_quality_score(
        report=VerificationReport(
            project_id="real-13",
            verdict="failed",
            checks_run=["wiring:dom"],
            findings=[
                Finding(
                    area="functional",
                    severity="error",
                    title="JS ищет элемент по селектору, которого нет в разметке",
                    detail="querySelector('[data-status]') не находит ничего ни на одной странице",
                ),
            ],
        ),
    )
    return {
        "clean_total": clean.total,
        "broken_total": broken.total,
        "selector_delta": round(clean.total - broken.total, 1),
        "clean_penalties": list(clean.penalties),
        "broken_penalties": list(broken.penalties),
    }


# ------------------------------------------------------------------- сборка


def main() -> int:
    if not REAL13.is_dir():
        print(json.dumps({"ok": False, "error": f"нет каталога {REAL13}"}, ensure_ascii=False))
        return 1
    workdir = (
        Path(sys.argv[1]) if len(sys.argv) > 1
        else Path(tempfile.mkdtemp(prefix="l81-probe-"))
    )
    workdir.mkdir(parents=True, exist_ok=True)

    report: dict[str, Any] = {
        "real": str(REAL13),
        "workdir": str(workdir),
        "real13": _real13_phase(REAL13),
        "defect": _defect_phase(REAL13, workdir),
        "verdict": _verdict_phase(REAL13, workdir),
        "created": _created_phase(workdir),
        "dynamic": _dynamic_phase(workdir),
        "score": _score_phase(),
    }

    checks = [
        report["real13"]["applicable"],
        report["real13"]["ok"],
        report["real13"]["pages"] >= 1,
        report["real13"]["scripts"] >= 1,
        report["real13"]["missing"] == [],
        report["real13"]["selectors_missing"] == [],
        report["real13"]["selectors_line"] == "селекторов без разметки: нет",
        report["defect"]["mutation_landed"],
        report["defect"]["applicable"],
        not report["defect"]["ok"],
        report["defect"]["missing"] == [],
        report["defect"]["selectors_missing"] != [],
        report["defect"]["selector_in_report"],
        report["defect"]["names_the_attribute"],
        report["verdict"]["clean_checks_run"] == ["wiring:dom"],
        report["verdict"]["clean_blocking"] == 0,
        report["verdict"]["clean_verdict"] == "passed",
        report["verdict"]["broken_verdict"] == "failed",
        report["verdict"]["broken_error_titles"]
        == ["JS ищет элемент по селектору, которого нет в разметке"],
        report["verdict"]["broken_error_file"] == "index.html",
        report["verdict"]["broken_error_quotes_selector"],
        report["created"]["clean_selectors_missing"] == [],
        report["created"]["clean_ok"],
        report["created"]["ghost_selectors_missing"] == [".ghost"],
        report["created"]["ghost_tokens"] == {".ghost": [".ghost"]},
        not report["created"]["ghost_ok"],
        report["dynamic"]["dynamic_selectors_missing"] == [],
        report["dynamic"]["dynamic_ok"],
        report["dynamic"]["wrong_value_selectors_missing"]
        == ['.cards[data-column="done"]'],
        report["dynamic"]["wrong_value_tokens"]
        == {'.cards[data-column="done"]': ["data-column=done"]},
        report["score"]["selector_delta"] == 30.0,
        report["score"]["clean_penalties"] == [],
        any("блокирующих находок 1" in p for p in report["score"]["broken_penalties"]),
    ]
    report["ok"] = all(checks)
    report["failed"] = [index for index, ok in enumerate(checks) if not ok]
    print(json.dumps(report, ensure_ascii=False, indent=2))
    return 0 if report["ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
