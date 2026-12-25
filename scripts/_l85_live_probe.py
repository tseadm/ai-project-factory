"""Живой прогон мобильной адаптации продукта (L85) — ручной пробник, не тест.

Что показывает: продукт фабрики открывается с телефона, а не показывается
в миниатюре с лупой. Мобильная адаптация — не пожелание модели, а каркас
плюс проверка: браузер меряет `scrollWidth` на экране 390×844.

Фазы:

  * **scaffold** — на копии живого продукта `data/real/projects/real-13`:
    `check_mobile()` до каркаса (одна придирка — поле ввода со шрифтом 14 px),
    `ensure()` дописывает `mobile.css` и подключает его в шесть страниц,
    после чего `check_mobile()` чист, а второй `ensure()` — идемпотентен;
  * **gaps** — «жёсткий десктоп» руками: страница без `viewport`, `.wrap`
    шириной 1180 px, поле ввода 13 px. Проверка находит четыре пропуска,
    верификатор даёт три `error` и один `warning`, вердикт `failed`;
  * **verifier** — тот же продукт после каркаса: находок нет, вердикт `passed`;
    и сам real-13: придирка ровно одна и это про поле ввода;
  * **plan** — промпт архитектора требует `viewport`, `@media (max-width: 768px)`,
    касания 44 px и шрифт 16 px; у нативного мобильного приложения — молчит;
  * **node** — узел верификации графа дописывает каркас **до** проверки, пишет
    это в audit-лог, а мобильному приложению ничего не делает;
  * **browser** — настоящий chromium: на узком экране 390×844 у «жёсткого
    десктопа» горизонтальная прокрутка, после каркаса прокрутки нет;
    адаптивный продукт (real-13) проходит браузерную проверку без каркаса;
  * **real13** — сам real-13 не тронут: `mobile.css` в оригинале не появился,
    хотя вёрстка адаптивна (медиа-запросы и viewport на месте).

    python scripts/_l85_live_probe.py [каталог_прогона]

Пробник работает в копиях продукта: оригинал real-13 не меняется, сеть наружу
не используется, токены не нужны.
"""

from __future__ import annotations

import json
import shutil
import sys
import tempfile
from pathlib import Path
from types import SimpleNamespace
from typing import Any

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "src"))

from factory.agents.planner import PlanningCouncil  # noqa: E402
from factory.agents.verifier import IndependentVerifier  # noqa: E402
from factory.config import Settings  # noqa: E402
from factory.domain.idea import Idea, RevenueEstimate  # noqa: E402
from factory.domain.task import Task, TaskGraph  # noqa: E402
from factory.domain.verification import VerificationReport  # noqa: E402
from factory.graph import nodes as nodes_mod  # noqa: E402
from factory.graph.nodes import GraphDeps, verification_node  # noqa: E402
from factory.services.external_checks import check_playwright_page  # noqa: E402
from factory.services.mobile_layout import (  # noqa: E402
    MIN_INPUT_FONT_PX,
    MOBILE_CSS,
    check_mobile,
    ensure,
    needs_mobile,
    plan_line,
    requirements,
    start_page,
)
from factory.services.permissions import GateRegistry  # noqa: E402

REAL = ROOT / "data" / "real" / "projects" / "real-13"
VIEWPORT_META = '<meta name="viewport" content="width=device-width, initial-scale=1">'
HARD_HTML = (
    "<!doctype html>\n"
    "<html lang=\"ru\">\n"
    "<head>\n"
    "  <meta charset=\"utf-8\">\n"
    "  <title>Прайс-лист студии</title>\n"
    "  <link rel=\"stylesheet\" href=\"style.css\">\n"
    "</head>\n"
    "<body>\n"
    "  <div class=\"wrap\">\n"
    "    <h1>Прайс-лист студии</h1>\n"
    "    <p>Смета на месяц: считаем стоимость работ по вашему заказу.</p>\n"
    "    <input id=\"price\" type=\"text\" placeholder=\"Сумма\">\n"
    "  </div>\n"
    "</body>\n"
    "</html>\n"
)
HARD_CSS = (
    "body { margin: 0; font-family: sans-serif; }\n"
    ".wrap { width: 1180px; min-width: 960px; margin: 0 auto; }\n"
    "input { font-size: 13px; }\n"
)


# ------------------------------------------------------------------- хелперы


def _copy_real(dst: Path) -> Path:
    """Копия живого продукта: пробник не имеет права менять оригинал."""
    if dst.is_dir():
        shutil.rmtree(dst)
    dst.parent.mkdir(parents=True, exist_ok=True)
    shutil.copytree(REAL, dst)
    return dst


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


def _hard_product(dst: Path) -> Path:
    """«Жёсткий десктоп»: так выглядит вёрстка, если про телефон не подумали."""
    if dst.is_dir():
        shutil.rmtree(dst)
    dst.mkdir(parents=True, exist_ok=True)
    (dst / "index.html").write_text(HARD_HTML, encoding="utf-8")
    (dst / "style.css").write_text(HARD_CSS, encoding="utf-8")
    return dst


def _verifier(workdir: Path) -> IndependentVerifier:
    return IndependentVerifier(llm=None, workdir=workdir)


# ------------------------------------------- 1. каркас на копии real-13


def _scaffold_phase(workdir: Path) -> dict[str, Any]:
    prod = _copy_real(workdir / "prop")
    before = check_mobile(prod)
    result = ensure(prod, _landing_idea())
    after = check_mobile(prod)
    second = ensure(prod, _landing_idea())
    index = (prod / "index.html").read_text(encoding="utf-8")
    return {
        "gaps_before": before.gaps,
        "created": result.created,
        "patched": result.patched,
        "gaps_after": after.gaps,
        "second_run_created": second.created,
        "second_run_already": second.already,
        "mobile_css_on_disk": (prod / MOBILE_CSS).is_file(),
        "linked_in_index": MOBILE_CSS in index,
        "viewport_once": index.count('name="viewport"') == 1,
        "ok": bool(
            len(before.gaps) == 1
            and result.created == [MOBILE_CSS]
            and "index.html" in result.patched
            and after.ok is True
            and after.gaps == []
            and second.created == []
            and second.already is True
            and (prod / MOBILE_CSS).is_file()
            and MOBILE_CSS in index
            and index.count('name="viewport"') == 1
        ),
    }


# ------------------------------------------- 2. «жёсткий десктоп»: пропуски


def _gaps_phase(workdir: Path) -> dict[str, Any]:
    prod = _hard_product(workdir / "hard")
    report = check_mobile(prod)
    ver = VerificationReport(project_id="hard")
    _verifier(prod)._check_mobile(ver)
    errors = [f for f in ver.findings if f.severity == "error"]
    warnings = [f for f in ver.findings if f.severity == "warning"]
    return {
        "no_viewport": list(report.no_viewport),
        "has_media": report.has_media,
        "fixed_widths": list(report.fixed_widths),
        "input_zoom": list(report.input_zoom),
        "gaps": report.gaps,
        "as_lines": report.as_lines(),
        "errors": [f.title for f in errors],
        "warnings": [f.title for f in warnings],
        "verdict": ver.compute_verdict().verdict,
        "checks_run": ver.checks_run,
        "ok": bool(
            report.ok is False
            and list(report.no_viewport) == ["index.html"]
            and report.has_media is False
            and len(report.fixed_widths) == 2
            and len(report.input_zoom) == 1
            and len(report.gaps) == 5
            and len(errors) == 4
            and len(warnings) == 1
            and ver.compute_verdict().verdict == "failed"
            and "mobile:layout" in ver.checks_run
        ),
    }


# ------------------------------------ 3. после каркаса придирок нет


def _verifier_phase(workdir: Path) -> dict[str, Any]:
    prod = workdir / "hard"
    if not (prod / MOBILE_CSS).is_file():
        _hard_product(prod)
        ensure(prod, _landing_idea())
    report = check_mobile(prod)
    ver = VerificationReport(project_id="hard")
    _verifier(prod)._check_mobile(ver)
    real = check_mobile(REAL)
    return {
        "report_ok": report.ok,
        "gaps": report.gaps,
        "findings": [f.title for f in ver.findings],
        "verdict": ver.compute_verdict().verdict,
        "real13_gaps": real.gaps,
        "real13_ok": real.ok,
        "ok": bool(
            report.ok is True
            and ver.findings == []
            and ver.compute_verdict().verdict == "passed"
            and len(real.gaps) == 1
            and "16 px" in real.gaps[0]
            and MIN_INPUT_FONT_PX == 16.0
        ),
    }


# ------------------------------------------------- 4. план и требования


def _plan_phase(workdir: Path) -> dict[str, Any]:
    council = PlanningCouncil(llm=None)  # type: ignore[arg-type]
    prompt = council._architect_prompt(_landing_idea(), None, "", None)
    mobile_prompt = council._architect_prompt(_mobile_idea(), None, "", None)
    items = requirements(_landing_idea())
    return {
        "line": plan_line(_landing_idea()),
        "requirements": items,
        "in_prompt": "МОБИЛЬНАЯ АДАПТАЦИЯ (L85)" in prompt,
        "viewport_in_prompt": "width=device-width" in prompt,
        "mobile_app_line": plan_line(_mobile_idea()),
        "mobile_app_in_prompt": "МОБИЛЬНАЯ АДАПТАЦИЯ (L85)" in mobile_prompt,
        "needs_landing": needs_mobile(_landing_idea()),
        "needs_mobile_app": needs_mobile(_mobile_idea()),
        "ok": bool(
            "МОБИЛЬНАЯ АДАПТАЦИЯ (L85)" in prompt
            and "width=device-width" in prompt
            and "МОБИЛЬНАЯ АДАПТАЦИЯ (L85)" not in mobile_prompt
            and len(items) == 6
            and plan_line(_mobile_idea()) == ""
            and needs_mobile(_landing_idea()) is True
            and needs_mobile(_mobile_idea()) is False
        ),
    }


# ------------------------------------------------------- 5. узел графа


class _PassVerifier:
    """Верификатор-двойник: всегда «прошло» — проверяется только каркас."""

    def __init__(self, *args, **kwargs) -> None:
        pass

    def verify(self, *args, **kwargs) -> VerificationReport:
        return VerificationReport(project_id="p1", verdict="passed", verifier_model="stub")


def _state(idea: Idea) -> dict[str, Any]:
    task = Task(
        task_id="T1",
        title="Страница прайса",
        description="HTML-страница продукта",
        acceptance_criteria=["страница открывается"],
        test_spec="test -f index.html",
        estimated_minutes=30,
    )
    graph = TaskGraph(architecture_summary="Статический сайт", tech_stack=["html"], tasks=[task])
    return {
        "project_id": "p1",
        "shortlisted": [idea.model_dump()],
        "task_graph": graph.model_dump(),
        "project_state": {"project_id": "p1", "tasks": {"T1": {"status": "done"}}},
        "verification_attempts": 0,
    }


def _node_phase(workdir: Path) -> dict[str, Any]:
    settings = Settings(
        env="test",
        llm_backend="mock",
        gates_dir=str(workdir / "gates"),
        workdir_root=str(workdir / "projects"),
        checkpoint_db_path=str(workdir / "ckpt.sqlite3"),
    )
    settings.ensure_dirs()
    deps = GraphDeps(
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
    original = nodes_mod.IndependentVerifier
    nodes_mod.IndependentVerifier = _PassVerifier
    wd = Path(deps.workdir_root) / "p1"
    # Каталог продукта к моменту верификации уже есть: задачи выполнены.
    _hard_product(wd)
    try:
        out = verification_node(_state(_landing_idea()), deps)
        out_mobile = verification_node(_state(_mobile_idea()), deps)
    finally:
        nodes_mod.IndependentVerifier = original
    return {
        "mobile": out.get("mobile"),
        "audit": [line for line in out.get("audit_log", []) if "L85" in line],
        "mobile_css_on_disk": (wd / MOBILE_CSS).is_file(),
        "mobile_app": out_mobile.get("mobile"),
        "ok": bool(
            (out.get("mobile") or {}).get("created") == [MOBILE_CSS]
            and (wd / MOBILE_CSS).is_file()
            and any("L85 мобильная адаптация" in line for line in out.get("audit_log", []))
            and (out_mobile.get("mobile") or {}).get("created") == []
            and (out_mobile.get("mobile") or {}).get("applicable") is False
        ),
    }


# ---------------------------------------- 6. настоящий браузер, 390×844


def _browser_phase(workdir: Path) -> dict[str, Any]:
    prod = _hard_product(workdir / "browser")
    before = check_playwright_page(prod)
    ensure(prod, _landing_idea())
    after = check_playwright_page(prod)
    adaptive = _copy_real(workdir / "browser-real")
    real = check_playwright_page(adaptive)
    return {
        "before_ok": before.ok,
        "before_ran": before.ran,
        "before_detail": before.detail,
        "after_ok": after.ok,
        "after_ran": after.ran,
        "after_detail": after.detail,
        "adaptive_ok": real.ok,
        "adaptive_ran": real.ran,
        "adaptive_detail": real.detail,
        "ok": bool(
            before.ran is True
            and before.ok is False
            and "узком экране" in before.detail
            and "L85" in before.detail
            and after.ran is True
            and after.ok is True
            and real.ran is True
            and real.ok is True
        ),
    }


# --------------------------------------------- 7. сам real-13 не тронут


def _real13_phase(workdir: Path) -> dict[str, Any]:
    report = check_mobile(REAL)
    page = start_page(REAL)
    index = (REAL / "index.html").read_text(encoding="utf-8", errors="replace")
    viewport = 'name="viewport"' in index
    return {
        "pages": report.pages,
        "styles": report.styles,
        "has_media": report.has_media,
        "no_viewport": list(report.no_viewport),
        "fixed_widths": list(report.fixed_widths),
        "input_zoom": list(report.input_zoom),
        "start_page": page.name if page else "",
        "viewport_in_index": viewport,
        "probe_never_wrote_mobile_css": not (REAL / MOBILE_CSS).exists(),
        "ok": bool(
            report.has_media is True
            and list(report.no_viewport) == []
            and list(report.fixed_widths) == []
            and viewport is True
            and page is not None
            and page.name == "index.html"
        ),
    }


# ---------------------------------------------------------------------- сборка


def main() -> int:
    if not REAL.is_dir():
        print(json.dumps({"ok": False, "reason": f"нет продукта {REAL}"}, ensure_ascii=False))
        return 1
    workdir = Path(sys.argv[1]) if len(sys.argv) > 1 else Path(
        tempfile.mkdtemp(prefix="l85-"),
    )
    workdir.mkdir(parents=True, exist_ok=True)
    report: dict[str, Any] = {"workdir": str(workdir), "phases": {}}
    order = [
        ("scaffold", _scaffold_phase),
        ("gaps", _gaps_phase),
        ("verifier", _verifier_phase),
        ("plan", _plan_phase),
        ("node", _node_phase),
        ("browser", _browser_phase),
        ("real13", _real13_phase),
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
    print(json.dumps(report, ensure_ascii=False, indent=2))
    return 0 if report["ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
