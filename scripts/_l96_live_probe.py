"""Живой прогон наброска за секунды (L96) — ручной пробник, не тест.

Что показывает: человек вводит идею своими словами и **сразу** видит суть
проекта и выгоды — без сети, без модели и без ожидания забега. Модель может
переписать набросок живее, но не может задержать ответ: таймаут, сбой и пустой
ответ оставляют черновик с честной причиной.

Фазы:

  * **speed** — десять разных идей: каждая получает набросок быстрее секунды,
    повтор даёт тот же ответ (никакой случайности), пустая идея — не падение;
  * **content** — суть, кому, выгоды, шаги и кнопка; выгоды не повторяются, в
    тексте нет выдуманных процентов, «$» и отзывов;
  * **model** — уточнение моделью: ответ модели меняет суть (`source = llm`),
    зависшая модель обрывается по таймауту, сбой и пустой ответ — причина в
    `note`, черновик цел;
  * **page** — черновик превью: набросок на странице, `set_sketch` обновляет его
    на живом черновике, шаг забега его не стирает, разметка экранируется;
  * **cli** — `factory sketch <идея> --json` печатает тот же ответ, а без идеи
    честно выходит с кодом 2.

    python scripts/_l96_live_probe.py [каталог_прогона]

Пробник работает в отдельном каталоге, сеть не нужна вовсе.
"""

from __future__ import annotations

import json
import os
import sys
import tempfile
import time
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "src"))

from factory.services import first_paint as fp  # noqa: E402
from factory.services import sketch as sk  # noqa: E402

IDEAS: tuple[str, ...] = (
    "Страница записи для барбершопа: три мастера, услуги и цены, клиент бронирует сам",
    "Магазин: каталог товаров, корзина и доставка по городу",
    "Сервис подписки на коробки кофе: выбор вкуса, доставка раз в месяц",
    "Учёт личных расходов: категории, лимиты и отчёт по месяцам",
    "Платформа курсов: уроки, тесты и прогресс ученика",
    "Календарь мероприятий города: афиша, фильтры и покупка билета",
    "Внутренний портал для найма: вакансии, отклики и статусы кандидатов",
    "Тренер тренировок: план на неделю, отметки и график",
    "Доставка обедов в офис: меню на неделю, заказ до 11:00",
    "CRM для малого бизнеса: клиенты, сделки и напоминания",
)

BAD_NUMBERS = ("%", "$", "₽", "отзыв", "★")


class _FakeLLM:
    """Модель, которая отвечает заданным `LlmSketch` (или падает, или молчит)."""

    def __init__(self, answer: Any = None, *, delay: float = 0.0, boom: bool = False):
        self._answer = answer
        self._delay = delay
        self._boom = boom
        self.calls = 0

    def complete_json(self, prompt: str, *, schema: Any = None, **kwargs: Any) -> Any:
        self.calls += 1
        if self._delay:
            time.sleep(self._delay)
        if self._boom:
            raise RuntimeError("провайдер лёг (ключ sk-не-показывать)")
        return self._answer


def _answer(**over: Any) -> sk.LlmSketch:
    """Ответ модели: живая суть, три выгоды, три шага и кнопка."""
    data: dict[str, Any] = {
        "one_liner": "Запись в барбершоп без звонков",
        "essence": (
            "Клиент заходит на страницу и сам выбирает мастера и время. "
            "Администратору не нужно вести записи в тетради."
        ),
        "audience": "Барбершопы с тремя мастерами и их клиенты",
        "benefits": [
            sk.Benefit(title="Запись круглосуточно", detail="Клиент бронирует сам, без звонка"),
            sk.Benefit(title="Мастера заняты ровно", detail="Слот нельзя занять дважды"),
            sk.Benefit(title="Администратор свободен", detail="Меньше переписок в мессенджере"),
        ],
        "how": [
            "Клиент открывает страницу и выбирает мастера",
            "Видит свободные часы и бронирует нужный",
            "Администратор получает запись целиком",
        ],
        "cta": "Записаться",
    }
    data.update(over)
    return sk.LlmSketch(**data)


# ------------------------------------------------------------------- хелперы


def _drafts(ideas: tuple[str, ...] = IDEAS) -> list[sk.Sketch]:
    """Набросок по каждой идее (быстро и без сети)."""
    return [sk.draft_sketch(idea) for idea in ideas]


# --------------------------------------------------------------------- фазы


def _speed_phase(_workdir: Path) -> dict[str, Any]:
    """Десять идей: каждый набросок быстрее секунды, повтор — тот же ответ."""
    started = time.perf_counter()
    sketches = _drafts()
    total_ms = int((time.perf_counter() - started) * 1000)
    repeat = sk.draft_sketch(IDEAS[0]).as_dict()
    once = sketches[0].as_dict()
    # Замер времени сравнивать нельзя — он и должен отличаться; всё остальное обязано совпасть.
    steady = {k: v for k, v in repeat.items() if k != "elapsed_ms"}
    steady_once = {k: v for k, v in once.items() if k != "elapsed_ms"}
    empty = sk.draft_sketch("")
    checks: dict[str, Any] = {
        "count": len(sketches),
        "total_ms": total_ms,
        "max_elapsed_ms": max(item.elapsed_ms for item in sketches),
        "median_ms": sorted(item.elapsed_ms for item in sketches)[len(sketches) // 2],
        "under_a_second": all(item.elapsed_ms < 1000 for item in sketches),
        "deterministic": steady == steady_once,
        "empty_idea_is_a_page": bool(empty.title) and bool(empty.cta),
        "all_draft_source": all(item.source == "draft" for item in sketches),
        "no_note_when_clean": all(not item.note for item in sketches),
    }
    ok = bool(
        checks["under_a_second"]
        and checks["deterministic"]
        and checks["empty_idea_is_a_page"]
        and checks["all_draft_source"]
        and checks["no_note_when_clean"]
    )
    return {"ok": ok, "checks": checks}


def _content_phase(_workdir: Path) -> dict[str, Any]:
    """Что именно человек читает: суть, выгоды, шаги, кнопка — без вранья."""
    sketches = _drafts()
    first = sketches[0]
    benefit_titles = [item.title for item in first.benefits]
    texts = [
        f"{item.essence} {item.one_liner} {item.how} "
        + " ".join(f"{b.title} {b.detail}" for b in item.benefits)
        for item in sketches
    ]
    checks: dict[str, Any] = {
        "essence_starts_plain": all(item.essence.startswith("Что это:") for item in sketches),
        "audience_named": all(bool(item.audience) for item in sketches),
        "benefits_count": len(benefit_titles),
        "benefits_unique": len(set(benefit_titles)) == len(benefit_titles),
        "how_steps": len(first.how),
        "cta_of_booking": first.cta,
        "niche_booking": sk.niche_of(IDEAS[0]).key,
        "niche_shop": sk.niche_of(IDEAS[1]).key,
        "kind_hint": first.kind,
        # Ни одной выдуманной цифры, цены, отзыва или рейтинга — обещание, а не отчёт.
        "no_invented_numbers": not any(
            token in text.lower() for text in texts for token in BAD_NUMBERS
        ),
        "has_accent": all(item.accent.startswith("#") for item in sketches),
    }
    ok = bool(
        checks["essence_starts_plain"]
        and checks["audience_named"]
        and checks["benefits_count"] >= 2
        and checks["benefits_unique"]
        and checks["how_steps"] >= 2
        and checks["cta_of_booking"]
        and checks["no_invented_numbers"]
    )
    return {"ok": ok, "checks": checks}


def _model_phase(_workdir: Path) -> dict[str, Any]:
    """Модель может уточнить набросок, но не может задержать или сломать его."""
    idea = IDEAS[0]
    base = sk.draft_sketch(idea)

    good = sk.sketch_of(idea, llm=_FakeLLM(_answer()), timeout_seconds=5)
    slow = sk.sketch_of(idea, llm=_FakeLLM(_answer(), delay=3), timeout_seconds=0.2)
    boom = sk.sketch_of(idea, llm=_FakeLLM(boom=True), timeout_seconds=5)
    silent = sk.sketch_of(idea, llm=_FakeLLM(_answer(one_liner="", essence="", benefits=[],
                                                   how=[], cta="", audience="")),
                          timeout_seconds=5)
    partial = sk.sketch_of(idea, llm=_FakeLLM(_answer(how=[], cta="")), timeout_seconds=5)

    started = time.perf_counter()
    sk.sketch_of(idea, llm=_FakeLLM(_answer(), delay=3), timeout_seconds=0.2)
    slow_wall = time.perf_counter() - started

    checks: dict[str, Any] = {
        "model_rewrote": good.source == "llm" and good.essence != base.essence,
        "model_essence_kept": "выбирает мастера" in good.essence,
        "model_benefits": len(good.benefits),
        "timeout_keeps_draft": slow.source == "draft" and slow.essence == base.essence,
        "timeout_note": slow.note,
        "timeout_wall_under_second": slow_wall < 1.0,
        "error_note_hides_secret": "sk-" not in boom.note and "RuntimeError" in boom.note,
        "error_keeps_draft": boom.source == "draft" and bool(boom.benefits),
        "empty_answer_keeps_draft": silent.source == "draft" and silent.essence == base.essence,
        "empty_answer_note": silent.note,
        # Модель не обязана заполнять всё: пустые шаги остаются из черновика.
        "partial_fills_what_it_can": partial.source == "llm"
        and bool(partial.how)
        and partial.cta == "Записаться",
    }
    ok = bool(
        checks["model_rewrote"]
        and checks["model_essence_kept"]
        and checks["timeout_keeps_draft"]
        and checks["timeout_wall_under_second"]
        and checks["error_note_hides_secret"]
        and checks["error_keeps_draft"]
        and checks["empty_answer_keeps_draft"]
        and checks["partial_fills_what_it_can"]
    )
    return {"ok": ok, "checks": checks}


def _page_phase(workdir: Path) -> dict[str, Any]:
    """Набросок на черновике превью: видно сразу, модель уточняет, шаги не стирают."""
    root = workdir / "projects"
    project = "l96-probe"
    sketch = sk.draft_sketch(IDEAS[0])
    fp.write_draft(root, project, IDEAS[0], sketch=sketch)
    page = fp.read_draft(root, project, max_age=None)

    sharp = sk.enrich(sketch, _FakeLLM(_answer()), timeout_seconds=5)
    fp.set_sketch(root, project, sharp)
    page_sharp = fp.read_draft(root, project, max_age=None)

    fp.record_step(root, project, "planning", {"phase": "planning"})
    page_after_step = fp.read_draft(root, project, max_age=None)
    meta = fp.meta_path(root, project)
    meta_data = json.loads(meta.read_text(encoding="utf-8")) if meta else {}

    raw_page = fp.draft_html('<b>идея</b>', project, sketch=sketch)

    checks: dict[str, Any] = {
        "page_has_essence": "Что это:" in page and "Для кого:" in page,
        "page_has_benefits": "Что вы получите" in page,
        "page_has_cta": sketch.cta in page,
        "page_is_draft": fp.is_draft(page),
        "stamp_says_no_model": "Набросок собран без модели" in page,
        "sharpen_lands_on_page": "Запись круглосуточно" in page_sharp and "уточнён моделью"
        in page_sharp,
        "step_keeps_sketch": "Запись круглосуточно" in page_after_step,
        "step_lands_too": "фаза planning" in page_after_step,
        "meta_has_sketch": bool(meta_data.get("sketch")),
        "meta_sketch_source": meta_data.get("sketch", {}).get("source"),
        "draft_is_not_a_product": not (root / project / "index.html").exists(),
        "markup_escaped": "<script>" not in raw_page,
        "as_dict_knows": fp.as_dict(root, project).get("sketch") is True,
    }
    ok = bool(
        checks["page_has_essence"]
        and checks["page_has_benefits"]
        and checks["page_has_cta"]
        and checks["page_is_draft"]
        and checks["sharpen_lands_on_page"]
        and checks["step_keeps_sketch"]
        and checks["meta_has_sketch"]
        and checks["draft_is_not_a_product"]
        and checks["markup_escaped"]
    )
    return {"ok": ok, "checks": checks}


def _cli_phase(workdir: Path) -> dict[str, Any]:
    """`factory sketch <идея> --json`: тот же набросок из консоли."""
    os.environ.setdefault("FACTORY_ENV", "test")
    os.environ.setdefault("FACTORY_LLM_BACKEND", "mock")
    os.environ["FACTORY_WORKDIR_ROOT"] = str(workdir / "projects")
    from typer.testing import CliRunner

    from factory.cli import app as cli_app
    from factory.config import clear_settings_cache

    clear_settings_cache()
    runner = CliRunner()
    good = runner.invoke(cli_app, ["sketch", IDEAS[0], "--json"])
    payload: dict[str, Any] = {}
    if good.exit_code == 0 and good.stdout.strip():
        try:
            payload = json.loads(good.stdout)
        except ValueError:
            payload = {}
    empty = runner.invoke(cli_app, ["sketch"])
    checks: dict[str, Any] = {
        "exit_code": good.exit_code,
        "has_essence": bool(payload.get("essence")),
        "has_benefits": len(payload.get("benefits") or []),
        "source": payload.get("source"),
        "empty_idea_exit": empty.exit_code,
    }
    ok = bool(
        checks["exit_code"] == 0
        and checks["has_essence"]
        and checks["has_benefits"] >= 2
        and checks["source"] == "draft"
        and checks["empty_idea_exit"] == 2
    )
    return {"ok": ok, "checks": checks}


# --------------------------------------------------------------------- сборка


def _line(report: dict[str, Any]) -> str:
    """Короткая строка отчёта: скорость, выгоды и поведение модели."""
    phases = report["phases"]
    speed = phases.get("speed", {}).get("checks", {})
    content = phases.get("content", {}).get("checks", {})
    model = phases.get("model", {}).get("checks", {})
    worst = speed.get("max_elapsed_ms", "?")
    median = speed.get("median_ms", "?")
    return (
        f"набросок: {worst} мс (медиана {median} мс); "
        f"выгод: {content.get('benefits_count', '?')}; "
        f"модель: уточнила={model.get('model_rewrote', '?')}, "
        f"таймаут={model.get('timeout_wall_under_second', '?')}"
    )


def main() -> int:
    workdir = Path(sys.argv[1]) if len(sys.argv) > 1 else Path(tempfile.mkdtemp(prefix="l96-"))
    workdir.mkdir(parents=True, exist_ok=True)
    report: dict[str, Any] = {"workdir": str(workdir), "phases": {}}
    order = [
        ("speed", _speed_phase),
        ("content", _content_phase),
        ("model", _model_phase),
        ("page", _page_phase),
        ("cli", _cli_phase),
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
