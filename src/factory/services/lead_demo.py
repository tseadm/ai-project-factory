"""Демо под нишу лида (L66): страница под конкретное предприятие.

Петля C («лид → демо под нишу → письмо») до L66 опиралась на один текст: письмо
обещало «покажем, как это выглядит на вашей точке», а показать было нечего —
человек получал предложение без доказательства. Теперь фабрика **сначала**
собирает демо: страницу, сделанную под нишу и название конкретного предприятия
и ведущую на **уже работающий** продукт (витрина L59 → живой адрес).

Правила проспектинга не меняются:

* письмо по-прежнему уходит только по APPROVED гейту `PUBLIC_COMMUNICATION` с
  `send_to_customer:<lead_id>`; демо — подготовка ссылки, а не отправка;
* спама не прибавляется: демо строится **только** когда продукт в свете и у него
  есть живой адрес (`showcase.is_public` / вердикт `release.evaluate`), а ссылка
  вставляется в письмо, которое уже прошло отписку, троттлинг и общий журнал
  отправок (`services/sentlog`);
* из карточки берутся только публичные данные (название, категория, город) —
  ничего о человеке фабрика не придумывает;
* демо не для поиска: страница отдаётся с `noindex` и закрыта в `robots.txt`
  (`Disallow: /d/`), потому что в ней есть название предприятия.

Ни LLM, ни сети: текст демо — детерминированный шаблон ниши
([`services/templates.py`](templates.py), тот же, что у письма), факты — карточка
лида и витрина релиза. Демо пишется рядом с проектом (`demos/<lead_id>.json` и
`.html`), поэтому его показывает и `factory demos`, и веб `/d/<id>/<lead_id>`.
"""

from __future__ import annotations

import html
import json
import logging
import os
import re
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from factory.services import release as release_service
from factory.services import showcase
from factory.services import templates as templates_service
from factory.services.showcase import BADGE, safe_url, valid_project_id

logger = logging.getLogger("factory.services.lead_demo")

DEMOS_DIR = "demos"
# Метка канала в счётчике переходов (`services/clicks`): переход по демо — это
# B2B-показ релиза, он же попадает в звено «показов на релиз» счётчика K.
DEMO_CHANNEL = "outreach"
MAX_DEMOS = 200
NAME_LIMIT = 120
TEXT_LIMIT = 240
TITLE_LIMIT = 120
BODY_LIMIT = 1200
LINK_LABEL = "Демо под вашу нишу:"

# ID лида приходит из карты (`lead-<12 hex>`) или из мок-выборки. Проверяем
# форму: он попадает в путь на диске и в адрес страницы.
LEAD_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,47}$")

_CSS = """
:root { color-scheme: dark; }
* { box-sizing: border-box; }
body { margin: 0; background: #0b0f14; color: #e6edf3;
  font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, sans-serif; }
main { width: min(760px, 94vw); margin: 0 auto; padding: 34px 0 40px; }
.badge { display: inline-block; margin: 0 0 14px; padding: 4px 10px;
  border-radius: 999px; background: #16233a; color: #7cc4ff; font-size: 13px; }
h1 { margin: 0 0 8px; font-size: 30px; line-height: 1.15; }
.lead { margin: 0 0 22px; color: #a8b6c6; font-size: 17px; line-height: 1.5; }
p { margin: 0 0 12px; color: #a8b6c6; font-size: 15px; line-height: 1.55; }
.cta { display: inline-block; margin: 12px 0 0; padding: 12px 22px; border-radius: 10px;
  background: #2f81f7; color: #ffffff; text-decoration: none; font-weight: 600; }
.meta { margin: 20px 0 0; color: #7d8b9a; font-size: 14px; }
.meta a { color: #7cc4ff; text-decoration: none; margin-right: 14px; }
.facts { margin: 18px 0 0; padding: 0; list-style: none; color: #8b9aab; font-size: 14px; }
.facts li { margin-bottom: 4px; }
.muted { color: #7d8b9a; font-size: 15px; line-height: 1.5; }
footer { margin-top: 28px; padding-top: 16px; border-top: 1px solid #1f2937;
  display: flex; gap: 16px; flex-wrap: wrap; font-size: 14px; }
footer a { color: #7cc4ff; text-decoration: none; }
"""


def _now() -> str:
    return datetime.now(UTC).isoformat(timespec="seconds")


def _clean(value: Any, limit: int) -> str:
    """Одна строка без переводов строк: демо собирается из данных карты."""
    text = " ".join(str(value or "").split())
    return text[: max(0, limit)]


def _e(value: Any) -> str:
    return html.escape(str(value or ""), quote=True)


def valid_lead_id(lead_id: Any) -> bool:
    """Годится ли ID лида для пути на диске и адреса страницы."""
    return bool(LEAD_RE.match(str(lead_id or "").strip()))


def _fill(text: Any, context: dict[str, str]) -> str:
    """Подставить данные карточки в шаблон ниши (кривой шаблон не роняет демо)."""
    raw = str(text or "")
    try:
        return raw.format(**context)
    except Exception:  # noqa: BLE001 — лишняя скобка в шаблоне не повод падать
        return raw


@dataclass(frozen=True)
class Demo:
    """Демо одного лида: страница под его нишу со ссылкой на рабочий продукт."""

    project_id: str
    lead_id: str
    name: str
    category: str = ""
    niche: str = ""
    niche_title: str = ""
    city: str = ""
    product: str = ""
    product_url: str = ""
    pitch: str = ""
    cta: str = ""
    base_url: str = ""
    created_at: str = ""

    @property
    def path(self) -> str:
        """Путь страницы демо (без хоста)."""
        return f"/d/{self.project_id}/{self.lead_id}"

    @property
    def url(self) -> str:
        """Публичный адрес демо; без адреса фабрики — пусто (не выдумываем)."""
        base = str(self.base_url or "").rstrip("/")
        return f"{base}{self.path}" if base else ""

    def as_dict(self) -> dict[str, Any]:
        return {
            "project_id": self.project_id,
            "lead_id": self.lead_id,
            "name": self.name,
            "category": self.category,
            "niche": self.niche,
            "niche_title": self.niche_title,
            "city": self.city,
            "product": self.product,
            "product_url": self.product_url,
            "pitch": self.pitch,
            "cta": self.cta,
            "base_url": self.base_url,
            "path": self.path,
            "url": self.url,
            "created_at": self.created_at or _now(),
        }

    def as_line(self) -> str:
        """Строка для CLI: лид, ниша, адрес демо и рабочий продукт."""
        parts = [self.lead_id, self.name or "лид"]
        if self.niche_title:
            parts.append(self.niche_title)
        parts.append(self.url or self.path)
        if self.product_url:
            parts.append(self.product_url)
        return " | ".join(parts)

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> Demo:
        return cls(
            project_id=str(data.get("project_id") or ""),
            lead_id=str(data.get("lead_id") or ""),
            name=_clean(data.get("name"), NAME_LIMIT) or "предприятие",
            category=_clean(data.get("category"), NAME_LIMIT),
            niche=_clean(data.get("niche"), 40),
            niche_title=_clean(data.get("niche_title"), 80),
            city=_clean(data.get("city"), 120),
            product=_clean(data.get("product"), TITLE_LIMIT),
            product_url=safe_url(data.get("product_url")),
            pitch=_clean(data.get("pitch"), TEXT_LIMIT),
            cta=_clean(data.get("cta"), TEXT_LIMIT),
            base_url=str(data.get("base_url") or "").rstrip("/"),
            created_at=str(data.get("created_at") or ""),
        )


# ------------------------------------------------------------------- ссылки


def link_line(url: str) -> str:
    """Строка письма со ссылкой на демо (единственная точка правды для текста)."""
    return f"{LINK_LABEL} {url}"


def add_link(body: str, url: str) -> str:
    """Добавить в тело письма ссылку на демо, не выходя за лимит письма.

    Ссылка не дублируется (повторный проход по тем же черновикам) и не
    вставляется без адреса: без `FACTORY_PUBLIC_URL` относительный путь в письме
    бесполезен, а выдумывать хост фабрика не умеет.
    """
    text = str(body or "").strip()
    target = safe_url(url)
    if not target or target in text:
        return text
    line = link_line(target)
    room = BODY_LIMIT - len(line) - 2
    if room > 0 and len(text) > room:
        text = text[:room].rstrip()
    return f"{text}\n\n{line}".strip()


# -------------------------------------------------------------------- файлы


def demos_dir(workdir_root: Path | str, project_id: str) -> Path:
    return release_service.project_dir(workdir_root, project_id) / DEMOS_DIR


def demo_path(workdir_root: Path | str, project_id: str, lead_id: str) -> Path:
    return demos_dir(workdir_root, project_id) / f"{lead_id}.json"


def html_path(workdir_root: Path | str, project_id: str, lead_id: str) -> Path:
    return demos_dir(workdir_root, project_id) / f"{lead_id}.html"


def _write(path: Path, text: str) -> bool:
    """Атомарная запись файла (`tmp` + `os.replace`): половина демо не нужна."""
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_name(path.name + ".tmp")
        tmp.write_text(text, encoding="utf-8")
        os.replace(tmp, path)
    except OSError as exc:
        logger.warning("Демо не записано (%s): %s", path, exc)
        return False
    return True


def _trim(directory: Path) -> None:
    """Оставить самые свежие демо: каталог лида не должен расти бесконечно."""
    try:
        files = sorted(
            directory.glob("*.json"),
            key=lambda p: (p.stat().st_mtime, p.name),
            reverse=True,
        )
    except OSError:
        return
    for stale in files[MAX_DEMOS:]:
        for path in (stale, stale.with_suffix(".html")):
            try:
                path.unlink()
            except OSError:
                continue


def write(workdir_root: Path | str, project_id: str, demo: Demo) -> Path | None:
    """Записать демо (json + html). Непишемый путь — `None`, без исключения."""
    pid = str(project_id or demo.project_id or "").strip()
    if not valid_project_id(pid) or not valid_lead_id(demo.lead_id):
        return None
    path = demo_path(workdir_root, pid, demo.lead_id)
    if not _write(path, json.dumps(demo.as_dict(), ensure_ascii=False, indent=2)):
        return None
    _write(html_path(workdir_root, pid, demo.lead_id), render_html(demo))
    _trim(demos_dir(workdir_root, pid))
    return path


def read(workdir_root: Path | str, project_id: str, lead_id: str) -> Demo | None:
    """Демо с диска; битый файл или чужой id — `None`."""
    if not valid_project_id(str(project_id or "")) or not valid_lead_id(lead_id):
        return None
    path = demo_path(workdir_root, project_id, lead_id)
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(data, dict):
        return None
    return Demo.from_dict(data)


def list_demos(workdir_root: Path | str, project_id: str) -> list[Demo]:
    """Все демо проекта, свежие сверху."""
    if not valid_project_id(str(project_id or "")):
        return []
    directory = demos_dir(workdir_root, project_id)
    try:
        files = list(directory.glob("*.json"))
    except OSError:
        return []
    out: list[Demo] = []
    for path in files:
        demo = read(workdir_root, project_id, path.stem)
        if demo is not None:
            out.append(demo)
    out.sort(key=lambda d: (d.created_at or "", d.lead_id), reverse=True)
    return out


# ------------------------------------------------------------------- сборка


def build(
    workdir_root: Path | str,
    project_id: str,
    lead: Any,
    *,
    base_url: str = "",
    product: str = "",
    product_url: str = "",
) -> Demo | None:
    """Демо под нишу одного лида. `None` — продукт ещё не в свете.

    Живой адрес берётся из аргумента (вердикт `release.evaluate` на шаге
    публикации) или из витрины на диске (`showcase.json`, когда релиз уже
    записан). Нет адреса — нет демо: ссылка в письме должна вести на работающий
    продукт, а не в обещание.
    """
    pid = str(project_id or "").strip()
    if not valid_project_id(pid):
        return None
    data = lead if isinstance(lead, dict) else {}
    lead_id = str(data.get("lead_id") or "").strip()
    name = _clean(data.get("name"), NAME_LIMIT)
    if not valid_lead_id(lead_id) or not name:
        return None
    card = showcase.read_card(release_service.project_dir(workdir_root, pid))
    live = safe_url(product_url) or (safe_url(card.live_url) if card is not None else "")
    if not live:
        # Витрины нет, а вердикт не передан — проверить «в свете» нечем.
        return None
    title = (
        _clean(product, TITLE_LIMIT)
        or (card.title if card is not None else "")
        or f"Проект {pid}"
    )
    category = _clean(data.get("category"), NAME_LIMIT)
    template = templates_service.template_for(category)
    context = {
        "name": name,
        "city": _clean(data.get("city"), 120),
        "product": title,
        "description": (_clean(card.description, TEXT_LIMIT) if card is not None else ""),
        "sender": "владелец продукта",
    }
    return Demo(
        project_id=pid,
        lead_id=lead_id,
        name=name,
        category=category,
        niche=str(template.key or ""),
        niche_title=_clean(template.title, 80),
        city=context["city"],
        product=title,
        product_url=live,
        pitch=_clean(_fill(template.pitch, context), TEXT_LIMIT),
        cta=_clean(_fill(template.cta, context), TEXT_LIMIT),
        base_url=str(base_url or "").rstrip("/"),
        created_at=_now(),
    )


def attach_all(
    workdir_root: Path | str,
    project_id: str,
    leads: list[Any] | None,
    *,
    base_url: str = "",
    product: str = "",
    product_url: str = "",
) -> list[Demo]:
    """Собрать и записать демо для всех лидов проекта. Ничего не отправляет."""
    out: list[Demo] = []
    for raw in leads or []:
        demo = build(
            workdir_root,
            project_id,
            raw,
            base_url=base_url,
            product=product,
            product_url=product_url,
        )
        if demo is None:
            continue
        if write(workdir_root, project_id, demo) is None:
            continue
        out.append(demo)
    return out


# --------------------------------------------------------------------- HTML


def _page(
    *,
    title: str,
    description: str,
    body: list[str],
    canonical: str = "",
    index: bool = False,
) -> str:
    """Каркас страницы демо: `noindex` по умолчанию (в демо есть имя лида)."""
    head = [
        "<!doctype html>",
        '<html lang="ru">',
        "<head>",
        '  <meta charset="utf-8">',
        '  <meta name="viewport" content="width=device-width, initial-scale=1">',
        f"  <title>{_e(title)}</title>",
        f'  <meta name="description" content="{_e(description)}">',
        f'  <meta name="robots" content="{"index,follow" if index else "noindex"}">',
        f'  <meta property="og:site_name" content="{_e(BADGE)}">',
        f'  <meta property="og:title" content="{_e(title)}">',
        f'  <meta property="og:description" content="{_e(description)}">',
        '  <meta property="og:type" content="website">',
        '  <meta name="twitter:card" content="summary">',
    ]
    if canonical:
        head.append(f'  <meta property="og:url" content="{_e(canonical)}">')
        head.append(f'  <link rel="canonical" href="{_e(canonical)}">')
    head.append(f"  <style>{_CSS}</style>")
    head.append("</head>")
    return "\n".join(head + ["<body>", "  <main>", *body, "  </main>", "</body>", "</html>"]) + "\n"


def render_html(demo: Demo, *, base_url: str = "") -> str:
    """Страница демо: ниша лида + кнопка на **работающий** продукт.

    Адрес фабрики — из настроек (`base_url`), иначе из самого демо; он нужен для
    `canonical` и кнопки «Хочу такой же» (`/?remix=<id>`, L60). Сам текст из
    карточки экранируется: карта — внешние данные, а не наш верстка.
    """
    base = str(base_url or demo.base_url or "").rstrip("/")
    canonical = f"{base}{demo.path}" if base else ""
    remix = f"{base}/?remix={demo.project_id}" if base else f"/?remix={demo.project_id}"
    subtitle = " · ".join(part for part in (demo.niche_title, demo.city) if part)
    body = [
        f'    <p class="badge">Демо под вашу нишу · {_e(BADGE)}</p>',
        f"    <h1>{_e(demo.name)}</h1>",
    ]
    if subtitle:
        body.append(f'    <p class="lead">{_e(subtitle)}</p>')
    body.append(
        f'    <p class="lead">Так может выглядеть страница «{_e(demo.product)}» для '
        f"{_e(demo.name)}: ниша и текст собраны под вашу категорию, а кнопка ведёт "
        "на уже работающий продукт — его можно открыть и потрогать.</p>"
    )
    if demo.pitch:
        body.append(f"    <p>{_e(demo.pitch)}</p>")
    if demo.product_url:
        body.append(
            f'    <a class="cta" href="{_e(demo.product_url)}" rel="noopener">'
            "Открыть рабочий продукт</a>"
        )
    else:
        body.append('    <p class="muted">Живой адрес продукта ещё не получен.</p>')
    if demo.cta:
        body.append(f'    <p class="meta">{_e(demo.cta)}</p>')
    body.append(
        f'    <p class="meta"><a href="{_e(remix)}">Хочу такой же</a>'
        f'<a href="/p/{_e(demo.project_id)}">Витрина продукта</a></p>'
    )
    facts = [f"Ниша: {demo.niche_title or 'не указана'}", f"Продукт: {demo.product}"]
    if demo.category:
        facts.append(f"Категория карточки: {demo.category}")
    if demo.city:
        facts.append(f"Город: {demo.city}")
    body.append('    <ul class="facts">')
    body.extend(f"      <li>{_e(fact)}</li>" for fact in facts)
    body.append("    </ul>")
    body.extend([
        "    <footer>",
        '      <a href="/gallery">Галерея релизов</a>',
        '      <a href="/templates">Шаблоны ниш</a>',
        '      <a href="/">Собрать свой продукт</a>',
        "    </footer>",
    ])
    return _page(
        title=f"{demo.name} — демо под нишу «{demo.niche_title or demo.product}»",
        description=(
            f"Демо под нишу: {demo.niche_title or 'страница под вашу категорию'} — "
            f"рабочий продукт «{demo.product}»."
        ),
        body=body,
        canonical=canonical,
    )


def render_missing() -> str:
    """Страница 404 для демо: без данных лида и без подсказок о чужих id."""
    body = [
        f'    <p class="badge">{_e(BADGE)}</p>',
        "    <h1>Демо не найдено</h1>",
        '    <p class="muted">Демо готовится только для релиза в свете и только под '
        "конкретное предприятие. Проверьте ссылку из письма.</p>",
        '    <p class="meta"><a href="/">Собрать свой продукт</a></p>',
    ]
    return _page(
        title=f"Демо не найдено — {BADGE}",
        description="Страница демо недоступна.",
        body=body,
    )
