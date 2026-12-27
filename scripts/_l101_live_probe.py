"""Живой прогон выборочного пилота гейтов (L101) — ручной пробник, не тест.

Что показывает: владелец **в самом начале** говорит, какие гейты он оставляет
себе, а какие передаёт ИИ — «всё ИИ», «ничего», поимённо `ai:…` / `human:…`.
Политика лежит по проекту (`<gates_dir>/pilot/<проект>.json`), реестр гейтов
одобряет отданное ИИ с записью «кто решил» (`ai_pilot (owner policy)`), а
неотданное оставляет человеку. Публичные коммуникации с клиентами (раздел 0в)
пилот не пробивает даже при «всё ИИ».

Фазы:

  * **spec** — спек разбирается однозначно: `all`, `none`, поимённо, поздний
    кусок перекрывает ранний, опечатка отклоняется, `public_comm` в `all` не входит;
  * **policy** — файл политики пишется/читается/снимается, небезопасный id и
    плохой спек отклоняются, битый файл читается как «все гейты человеку»;
  * **registry** — `GateRegistry`: ИИ одобряет отданные ему гейты, деньги и
    публичные коммуникации остаются `pending`, проект без политики — `pending`;
  * **http** — те же действия через `/api/pilot/<id>` (GET, POST, DELETE);
  * **cli** — `factory pilot <id> --all --json` и `--show`;
  * **spa** — карточка пилота в консоли на месте.

    python scripts/_l101_live_probe.py [каталог_прогона]

Пробник работает в отдельном каталоге, сеть не нужна вовсе.
"""

from __future__ import annotations

import json
import os
import sys
import tempfile
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "src"))

from factory.config import Settings  # noqa: E402
from factory.domain.gate import GateStatus, GateType  # noqa: E402
from factory.services import gate_pilot as gp  # noqa: E402
from factory.services.permissions import GateRegistry  # noqa: E402

PROJECT = "l101-pilot"
SPA = ROOT / "src" / "factory" / "web" / "static" / "index.html"


# ------------------------------------------------------------------- хелперы


def _settings(workdir: Path, **over: Any) -> Settings:
    """Настройки прогона: свои каталоги гейтов и проектов, пилот выключен."""
    base = workdir / "reg"
    base.mkdir(parents=True, exist_ok=True)
    data: dict[str, Any] = {
        "env": "test",
        "gates_dir": str(base / "gates"),
        "workdir_root": str(base / "projects"),
        "checkpoint_db_path": str(base / "ckpt.sqlite3"),
    }
    data.update(over)
    s = Settings(**data)
    s.ensure_dirs()
    return s


def _html() -> str:
    """Текст консоли (SPA) — проверяем, что карточка пилота на месте."""
    return SPA.read_text(encoding="utf-8")


# --------------------------------------------------------------------- фазы


def _spec_phase(workdir: Path) -> dict[str, Any]:
    """Спек пилота: `all`, `none`, поимённо, поздний кусок сильнее, опечатка — отказ."""
    all_gates = gp.parse_spec("all")
    mixed = gp.parse_spec("ai:idea_approval,design_approval;human:spend_approval")
    override = gp.parse_spec("all;human:spend_approval")
    bad = ""
    try:
        gp.parse_spec("ai:ghost")
    except ValueError as exc:
        bad = str(exc)
    checks: dict[str, Any] = {
        "all_ai_idea": all_gates.get("idea_approval") == "ai",
        "all_ai_spend": all_gates.get("spend_approval") == "ai",
        "all_ai_design": all_gates.get("design_approval") == "ai",
        "public_comm_never_in_spec": "public_comm" not in all_gates,
        "none_empty": gp.parse_spec("none") == {},
        "mixed_ai": mixed.get("design_approval") == "ai",
        "mixed_human": mixed.get("spend_approval") == "human",
        "later_piece_wins": override.get("spend_approval") == "human",
        "rest_ai": override.get("idea_approval") == "ai",
        "bad_spec_refused": "неизвестный гейт" in bad,
    }
    return {"ok": all(checks.values()), "checks": checks}


def _policy_phase(workdir: Path) -> dict[str, Any]:
    """Файл политики: запись, чтение, снятие, небезопасный id, битый файл."""
    gates_dir = workdir / "gates"
    panel = gp.set_policy(gates_dir, PROJECT, "all;human:spend_approval")
    path = Path(panel["file"]) if panel.get("file") else Path()
    written = path.exists()
    unsafe = gp.set_policy(gates_dir, "../evil", "all")
    bad = gp.set_policy(gates_dir, f"{PROJECT}-bad", "ai:ghost")
    broken_dir = workdir / "gates-broken"
    gp.set_policy(broken_dir, PROJECT, "all")
    (broken_dir / gp.SUB_DIR / f"{PROJECT}.json").write_text("{не json", encoding="utf-8")
    broken = gp.payload(broken_dir, PROJECT)
    cleared = gp.clear_policy(gates_dir, PROJECT)
    again = gp.clear_policy(gates_dir, PROJECT)
    checks: dict[str, Any] = {
        "set_ok": panel.get("ok") is True,
        "file_under_pilot": path.name == f"{PROJECT}.json" and path.parent.name == gp.SUB_DIR,
        "file_written": written,
        "ai_count": len(panel.get("ai_gates") or []),
        "spend_human": "spend_approval" in (panel.get("human_gates") or []),
        "unsafe_refused": unsafe.get("ok") is False and "безопасный id" in unsafe.get("note", ""),
        "bad_spec_refused": bad.get("ok") is False
        and "неизвестный гейт" in bad.get("note", "")
        and not (gates_dir / gp.SUB_DIR / f"{PROJECT}-bad.json").exists(),
        "broken_honest": "битый" in broken.get("source", "")
        and (broken.get("ai_gates") or []) == [],
        "cleared": cleared.get("cleared") is True and (cleared.get("ai_gates") or []) == [],
        "policy_file_gone": not (gates_dir / gp.SUB_DIR / f"{PROJECT}.json").exists(),
        "clear_again_honest": again.get("cleared") is False and "не было" in again.get("note", ""),
    }
    return {"ok": all(checks.values()), "checks": checks}


def _registry_phase(workdir: Path) -> dict[str, Any]:
    """Реестр гейтов: ИИ одобряет отданное, остальное остаётся человеку."""
    s = _settings(workdir)
    reg = GateRegistry(s)
    gp.set_policy(s.gates_dir, PROJECT, "ai:idea_approval,design_approval")
    idea = reg.create(GateType.IDEA_APPROVAL, PROJECT, "Одобрить идею")
    design = reg.create(GateType.DESIGN_APPROVAL, PROJECT, "Утвердить макет")
    spend = reg.create(
        GateType.SPEND_APPROVAL, PROJECT, "Траты", unlocks=["enable_paid_provider"],
    )
    stranger = reg.create(GateType.IDEA_APPROVAL, "no-policy", "Одобрить идею")
    gp.set_policy(s.gates_dir, PROJECT, "all")
    public = reg.create(GateType.PUBLIC_COMMUNICATION, PROJECT, "Пост в X")
    checks: dict[str, Any] = {
        "idea_approved_by_ai": idea.status == GateStatus.APPROVED
        and idea.decision is not None
        and idea.decision.decided_by == gp.PILOT_DECIDED_BY,
        "design_approved_by_ai": design.status == GateStatus.APPROVED,
        "decided_by_recorded": (design.decision.comment if design.decision else "").startswith(
            "политика владельца"
        ),
        "spend_pending": spend.status == GateStatus.PENDING and spend.decision is None,
        "no_policy_pending": stranger.status == GateStatus.PENDING,
        "public_comm_pending": public.status == GateStatus.PENDING
        and public.decision is None,
        "persisted": reg.load(idea.gate_id).status == GateStatus.APPROVED,
    }
    return {"ok": all(checks.values()), "checks": checks}


def _http_phase(workdir: Path) -> dict[str, Any]:
    """Те же действия через роуты: GET/POST/DELETE `/api/pilot/<id>`."""
    os.environ["FACTORY_ENV"] = "test"
    os.environ["FACTORY_LLM_BACKEND"] = "mock"
    os.environ["FACTORY_AUTO_APPROVE_GATES"] = "false"
    os.environ["FACTORY_GATE_PILOT"] = ""
    os.environ["FACTORY_WORKDIR_ROOT"] = str(workdir / "http-projects")
    os.environ["FACTORY_GATES_DIR"] = str(workdir / "http-gates")
    os.environ["FACTORY_CHECKPOINT_DB_PATH"] = str(workdir / "http-ckpt.sqlite3")
    from fastapi.testclient import TestClient

    from factory.config import clear_settings_cache
    from factory.web import app as web_app

    clear_settings_cache()
    with TestClient(web_app.app) as client:
        before = client.get(f"/api/pilot/{PROJECT}")
        set_r = client.post(f"/api/pilot/{PROJECT}", json={"spec": "all;human:spend_approval"})
        bad = client.post(f"/api/pilot/{PROJECT}", json={"spec": "ai:ghost"})
        cleared = client.delete(f"/api/pilot/{PROJECT}")
        after = client.get(f"/api/pilot/{PROJECT}")
    clear_settings_cache()
    first, saved = before.json(), set_r.json()
    checks: dict[str, Any] = {
        "before_code": before.status_code == 200,
        "before_ok": first.get("ok") is True,
        "before_no_ai": (first.get("ai_gates") or []) == [],
        "always_human": first.get("always_human") == ["public_comm"],
        "set_code": set_r.status_code == 200,
        "set_ai": "idea_approval" in (saved.get("ai_gates") or []),
        "set_spend_human": "spend_approval" not in (saved.get("ai_gates") or [])
        and "spend_approval" in (saved.get("human_gates") or []),
        "bad_refused": bad.json().get("ok") is False
        and "неизвестный гейт" in bad.json().get("note", ""),
        "cleared": cleared.json().get("cleared") is True,
        "after_no_ai": (after.json().get("ai_gates") or []) == [],
    }
    return {"ok": all(checks.values()), "checks": checks}


def _cli_phase(workdir: Path) -> dict[str, Any]:
    """Та же политика из консоли: `factory pilot <id> --all --json` и `--show`."""
    os.environ["FACTORY_ENV"] = "test"
    os.environ["FACTORY_LLM_BACKEND"] = "mock"
    os.environ["FACTORY_GATE_PILOT"] = ""
    os.environ["FACTORY_WORKDIR_ROOT"] = str(workdir / "cli-projects")
    os.environ["FACTORY_GATES_DIR"] = str(workdir / "cli-gates")
    os.environ["FACTORY_CHECKPOINT_DB_PATH"] = str(workdir / "cli-ckpt.sqlite3")
    from typer.testing import CliRunner

    from factory.cli import app as cli_app
    from factory.config import clear_settings_cache

    clear_settings_cache()
    runner = CliRunner()
    all_result = runner.invoke(cli_app, ["pilot", PROJECT, "--all", "--json"])
    show_result = runner.invoke(cli_app, ["pilot", PROJECT, "--show"])
    none_result = runner.invoke(cli_app, ["pilot", PROJECT, "--none", "--json"])
    bad_result = runner.invoke(cli_app, ["pilot", PROJECT, "--ai", "ghost", "--json"])
    clear_settings_cache()

    def _json(text: str) -> dict[str, Any]:
        start = text.find("{")
        return json.loads(text[start:]) if start >= 0 else {}

    saved = _json(all_result.stdout).get("pilot") or {}
    cleared = _json(none_result.stdout).get("pilot") or {}
    bad = _json(bad_result.stdout).get("pilot") or {}
    checks: dict[str, Any] = {
        "all_code": all_result.exit_code == 0,
        "all_ai": "idea_approval" in (saved.get("ai_gates") or []),
        "all_public_comm_human": saved.get("always_human") == ["public_comm"],
        "show_line": f"пилот {PROJECT}:" in show_result.output,
        "none_code": none_result.exit_code == 0,
        "none_cleared": cleared.get("cleared") is True
        and (cleared.get("ai_gates") or []) == [],
        "bad_code": bad_result.exit_code == 1,
        "bad_note": "неизвестный гейт" in bad.get("note", ""),
    }
    return {"ok": all(checks.values()), "checks": checks}


def _spa_phase(workdir: Path) -> dict[str, Any]:
    """Консоль: карточка пилота с полем спека и тремя кнопками."""
    html = _html()
    markers = {
        "project_field": 'id="gp-project"',
        "spec_field": 'id="gp-spec"',
        "output": 'id="gp-out"',
        "save_button": 'data-action="gp-save"',
        "show_button": 'data-action="gp-show"',
        "clear_button": 'data-action="gp-clear"',
        "route": "/api/pilot/",
    }
    checks: dict[str, Any] = {name: marker in html for name, marker in markers.items()}
    checks["hint_about_public_comm"] = "public_comm" in html
    ok = all(checks[name] for name in markers) and checks["hint_about_public_comm"]
    return {"ok": ok, "checks": checks}


# --------------------------------------------------------------------- сборка


def _line(report: dict[str, Any]) -> str:
    """Короткая строка отчёта: спек, политика, реестр, роуты, консоль."""
    phases = report["phases"]
    spec = phases.get("spec", {}).get("checks", {})
    policy = phases.get("policy", {}).get("checks", {})
    registry = phases.get("registry", {}).get("checks", {})
    http = phases.get("http", {}).get("checks", {})
    return (
        f"спек: all→ИИ {spec.get('all_ai_idea')}, поздний кусок сильнее"
        f" {spec.get('later_piece_wins')}; политика: файл под pilot/"
        f" {policy.get('file_under_pilot')}, снята {policy.get('cleared')};"
        f" реестр: ИИ одобрил {registry.get('design_approved_by_ai')},"
        f" деньги человеку {registry.get('spend_pending')},"
        f" public_comm человеку {registry.get('public_comm_pending')};"
        f" роуты: политика через POST {http.get('set_ai')}"
    )


def main() -> int:
    workdir = Path(sys.argv[1]) if len(sys.argv) > 1 else Path(tempfile.mkdtemp(prefix="l101-"))
    workdir.mkdir(parents=True, exist_ok=True)
    report: dict[str, Any] = {"workdir": str(workdir), "phases": {}}
    order = [
        ("spec", _spec_phase),
        ("policy", _policy_phase),
        ("registry", _registry_phase),
        ("http", _http_phase),
        ("cli", _cli_phase),
        ("spa", _spa_phase),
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
