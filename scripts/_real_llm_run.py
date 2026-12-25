"""Живой забег фабрики на РЕАЛЬНОМ LLM — ручной прогон, не тест.

Зачем: все «вау»-числа фабрики (L73, L76) измерены на mock-LLM. Этот забег —
честный: настоящий провайдер (`deepseek` из `.env.real`), настоящий продукт,
настоящий деплой. Скрипт ничего не подменяет: те же настройки, что у
`factory run`, плюс доверенный профиль гейтов (идея и траты решаются политикой
владельца — L69). Публикация, макет и изменения продукта остаются человеку.

Печатает шаги узлов по мере хода, расход LLM после каждого узла и итог одной
JSON-строкой (`{"ok": ..., "thread": ..., ...}`).

Запуск:
    .venv/bin/python scripts/_real_llm_run.py real-12 "идея своими словами"
    .venv/bin/python scripts/_real_llm_run.py real-12 --resume
"""

from __future__ import annotations

import json
import sys
import time
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(ROOT / "scripts"))

from _live_resume import load_env  # noqa: E402  — один и тот же разбор .env.real

load_env()

from factory.config import clear_settings_cache, get_settings  # noqa: E402
from factory.graph.builder import create_factory_graph  # noqa: E402

# Идея по умолчанию: статический продукт (один экран, без бэкенда) — такой
# хостинг Netlify принимает без танцев, а браузер пользователю ничего не должен.
DEFAULT_IDEA = (
    "Инвойс-генератор для фрилансеров: одна страница, где заполняешь свои "
    "реквизиты и позиции счёта, сразу видишь готовый документ и печатаешь его "
    "в PDF. Без регистрации и без сервера — всё считается в браузере, данные "
    "лежат в localStorage."
)

SPEND_FILE = ROOT / "data/real/llm_spend.json"
T0 = time.time()
STATE: dict[str, Any] = {"spent": 0.0}


def stamp() -> str:
    return f"[{time.time() - T0:6.1f}s]"


def spend_of(project_id: str) -> tuple[float, int]:
    """Расход потока по накопителю фабрики: (деньги, число запросов)."""
    if not SPEND_FILE.is_file():
        return 0.0, 0
    try:
        data = json.loads(SPEND_FILE.read_text())
    except Exception:  # noqa: BLE001 — журнал не повод падать
        return 0.0, 0
    per = (data.get("projects") or {}).get(project_id) or {}
    return float(per.get("est_cost_usd") or 0.0), int(per.get("requests") or 0)


def _short(value: Any, limit: int = 110) -> str:
    if isinstance(value, dict):
        bits = []
        for key in ("ok", "url", "released", "verdict", "phase", "reason", "status"):
            if key in value:
                bits.append(f"{key}={value[key]}")
        text = ", ".join(bits) or json.dumps(value, ensure_ascii=False)[:limit]
    elif isinstance(value, list):
        text = f"list({len(value)})"
    else:
        text = str(value)
    return text[:limit]


def make_printer() -> Any:
    """Зритель «театра шагов»: строка на каждый узел графа, с расходом."""

    def on_step(node: str, update: Any) -> None:
        cost, calls = spend_of(THREAD)
        delta = cost - STATE["spent"]
        STATE["spent"] = cost
        bits: list[str] = []
        if isinstance(update, dict):
            for key in (
                "phase",
                "verification_passed",
                "deploy_result",
                "release",
                "idea_gate_id",
                "design_gate_id",
                "publish_gate_id",
                "escalation_gate_id",
            ):
                if key in update and update[key] not in (None, "", [], {}):
                    bits.append(f"{key}={_short(update[key], 70)}")
        tail = " ".join(bits)
        print(
            f"{stamp()} {node:<13} {tail}  "
            f"[LLM ${cost:.4f} / {calls} вызовов, +${delta:.4f}]",
            flush=True,
        )

    return on_step


def summary(g: Any, thread: str) -> dict:
    """Итог забега: фаза, вердикт, деплой, релиз, расход и гейты потока."""
    state = g.get_state(thread) or {}
    cost, calls = spend_of(thread)
    report = state.get("verification_report") or {}
    quality = state.get("quality_score") or {}
    gates = []
    for gate in g.gates.list_gates(project_id=thread):
        gates.append({
            "id": gate.gate_id,
            "type": gate.gate_type.value,
            "status": gate.status.value,
            "description": (gate.description or "")[:120],
        })
    published = state.get("published") or []
    return {
        "thread": thread,
        "phase": state.get("phase"),
        "project_id": state.get("project_id"),
        "verdict": report.get("verdict"),
        "findings": len(report.get("findings") or []),
        "checks_run": len(report.get("checks_run") or []),
        "quality": quality.get("total"),
        "grade": quality.get("grade"),
        "penalties": quality.get("penalties") or [],
        "deploy": {
            "ok": (state.get("deploy_result") or {}).get("ok"),
            "platform": (state.get("deploy_result") or {}).get("platform"),
            "url": (state.get("deploy_result") or {}).get("url"),
            "reason": (state.get("deploy_result") or {}).get("reason"),
        },
        "release": state.get("release") or {},
        "published": [
            {"platform": p.get("platform"), "dry_run": p.get("dry_run"),
             "external_id": p.get("external_id")}
            for p in published if isinstance(p, dict)
        ],
        "gates": gates,
        "spend_usd": round(cost, 4),
        "llm_calls": calls,
        "seconds": round(time.time() - T0, 1),
    }


def main() -> int:
    global THREAD

    args = [a for a in sys.argv[1:] if not a.startswith("--")]
    flags = {a for a in sys.argv[1:] if a.startswith("--")}
    THREAD = args[0] if args else "real-12"
    idea = " ".join(args[1:]).strip() if len(args) > 1 else ""

    clear_settings_cache()
    settings = get_settings()
    # Тот же доверенный профиль, что у быстрого старта: идея и траты — политика
    # владельца (аудит `gate.trusted_auto_approved`), публикация — человек.
    trusted = settings.model_copy(update={"trusted_gates": True})

    print(f"{stamp()} backend={settings.llm_backend} "
          f"провайдеры={settings.provider_names()} "
          f"деплой={settings.deploy_platform} "
          f"хостинг-токен={'да' if settings.netlify_token else 'нет'} "
          f"потолок_дня=${settings.daily_llm_spend_limit_usd}",
          flush=True)

    g = create_factory_graph(settings=trusted)
    try:
        resume = "--resume" in flags
        if resume:
            print(f"{stamp()} resume потока {THREAD}", flush=True)
            out = g.run(THREAD, on_step=make_printer())
        else:
            source = idea or DEFAULT_IDEA
            print(f"{stamp()} новый забег {THREAD}: {source[:120]}", flush=True)
            print(f"{stamp()} ожидаемо: продукт в «{source[:40]}…»", flush=True)
            out = g.run(
                THREAD,
                initial={
                    "project_id": THREAD,
                    "thread_id": THREAD,
                    "brief": "",
                    "user_idea": source,
                    "remix_of": "",
                    "idea_source": "owner",
                },
                on_step=make_printer(),
            )
        print(f"{stamp()} забег остановлен: phase={out.get('phase')}", flush=True)
        print(json.dumps(summary(g, THREAD), ensure_ascii=False), flush=True)
        return 0
    except KeyboardInterrupt:
        print(f"\n{stamp()} прервано владельцем", flush=True)
        return 130
    finally:
        g.close()


if __name__ == "__main__":
    sys.exit(main())
