"""Галерея витрин, каталог шаблонов, `sitemap.xml` и `robots.txt` (L64).

Петля D — «витрины и шаблоны → поисковый трафик → новые забеги». До L64 у
фабрики была одна публичная страница на релиз (`/p/<id>`) и ни одной
страницы-списка: поисковику нечего было индексировать, человеку — нечего
смотреть, а `sitemap.xml` не существовало вовсе.

Здесь только детерминированная сборка из того, что уже лежит на диске
(`showcase.json`/`release.json` витрин и `template.json` шаблонов ниш): ни LLM,
ни сети, ни секретов. Наружу отдаётся ровно то же, что и на `/p/<id>` —
релизы, которые уже в свете; непубличные проекты в галерею и карту сайта не
попадают, поэтому перебором id чужой продукт не открыть.

Страницы самодостаточны (инлайновый CSS, без скриптов) и открыты краулерам:
`index,follow` плюс `canonical` на публичный адрес фабрики.
"""

from __future__ import annotations

import html
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from factory.services import niche_templates
from factory.services.niche_templates import PHASE_NAMES, Template
from factory.services.showcase import BADGE, Card, is_public, read_card, remix_url

# Потолок галереи: страница-список не должна расти бесконечно (SEO-мусор).
GALLERY_LIMIT = 200
NICHE_LIMIT = 200
# `lastmod` в sitemap — только дата: время и зоны краулеру не нужны.
DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")

_CSS = """
:root { color-scheme: dark; }
* { box-sizing: border-box; }
body { margin: 0; background: #0b0f14; color: #e6edf3;
  font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, sans-serif; }
main { width: min(880px, 94vw); margin: 0 auto; padding: 34px 0 40px; }
.badge { display: inline-block; margin: 0 0 14px; padding: 4px 10px;
  border-radius: 999px; background: #16233a; color: #7cc4ff; font-size: 13px; }
h1 { margin: 0 0 10px; font-size: 30px; line-height: 1.15; }
h2 { margin: 0 0 6px; font-size: 20px; line-height: 1.25; }
h2 a { color: #e6edf3; text-decoration: none; }
.lead { margin: 0 0 24px; color: #a8b6c6; font-size: 17px; line-height: 1.5; }
.cards { margin: 0; padding: 0; list-style: none; }
.cards li { margin: 0 0 16px; padding: 18px 20px; border-radius: 14px;
  background: #121821; border: 1px solid #1f2937; }
.cards p { margin: 0 0 8px; color: #a8b6c6; font-size: 15px; line-height: 1.5; }
.meta { color: #7d8b9a; font-size: 14px; }
.meta a { color: #7cc4ff; text-decoration: none; margin-right: 12px; }
.facts { margin: 18px 0 0; padding: 0; list-style: none; color: #8b9aab; font-size: 14px; }
.facts li { margin-bottom: 4px; }
table { width: 100%; margin: 18px 0 0; border-collapse: collapse; font-size: 14px; }
th, td { padding: 8px 10px; border-bottom: 1px solid #1f2937; text-align: left;
  vertical-align: top; color: #a8b6c6; }
th { color: #7cc4ff; font-weight: 600; }
.cta { display: inline-block; margin: 22px 12px 0 0; padding: 12px 22px;
  border-radius: 10px; background: #2f81f7; color: #ffffff; text-decoration: none;
  font-weight: 600; }
.cards .cta { margin: 6px 0 10px; padding: 10px 18px; font-size: 15px; }
.muted { color: #7d8b9a; font-size: 15px; line-height: 1.5; }
footer { margin-top: 28px; padding-top: 16px; border-top: 1px solid #1f2937;
  display: flex; gap: 16px; flex-wrap: wrap; font-size: 14px; }
footer a { color: #7cc4ff; text-decoration: none; }
"""


def _e(value: Any) -> str:
    """Экранировать значение для HTML (в галерею попадает текст из LLM)."""
    return html.escape(str(value or ""), quote=True)


def _date(value: Any) -> str:
    """Дата `YYYY-MM-DD` для `lastmod` или пусто."""
    text = str(value or "")[:10]
    return text if DATE_RE.fullmatch(text) else ""


@dataclass(frozen=True)
class Item:
    """Одна карточка галереи: релиз в свете и его шаблон ниши, если он есть."""

    project_id: str
    title: str
    description: str = ""
    live_url: str = ""
    built_at: str = ""
    template: str = ""

    @property
    def remix_url(self) -> str:
        """Вход «сделай такой же» в SPA: идея подставлена, источник — этот релиз (L71)."""
        return remix_url(self.project_id)

    def as_dict(self) -> dict[str, Any]:
        return {
            "project_id": self.project_id,
            "title": self.title,
            "description": self.description,
            "live_url": self.live_url,
            "built_at": self.built_at,
            "template": self.template,
            "remix_url": self.remix_url,
        }

    def as_line(self) -> str:
        parts = [self.project_id, self.title]
        if self.template:
            parts.append(f"/t/{self.template}")
        if self.live_url:
            parts.append(self.live_url)
        return " | ".join(parts)


def _project_dirs(workdir_root: Path | str) -> list[Path]:
    root = Path(workdir_root)
    if not root.is_dir():
        return []
    try:
        entries = sorted(root.iterdir(), key=lambda p: p.name)
    except OSError:
        return []
    return [p for p in entries if p.is_dir() and not p.name.startswith(".")]


def cards(workdir_root: Path | str, *, limit: int = GALLERY_LIMIT) -> list[Card]:
    """Витрины релизов в свете, свежие сверху (непубличные не показываются)."""
    out: list[Card] = []
    for directory in _project_dirs(workdir_root):
        card = read_card(directory)
        if card is None or not is_public(card):
            continue
        out.append(card)
    out.sort(key=lambda c: (c.built_at or "", c.project_id), reverse=True)
    return out[: max(0, limit)]


def niche_catalog(workdir_root: Path | str, *, limit: int = NICHE_LIMIT) -> list[Template]:
    """Шаблоны ниш вышедших в свет продуктов (лучший балл сверху)."""
    return niche_templates.scan(workdir_root)[: max(0, limit)]


def items(workdir_root: Path | str, *, limit: int = GALLERY_LIMIT) -> list[Item]:
    """Карточки галереи: витрина релиза + ссылка на его шаблон ниши."""
    by_project = {t.project_id: t.slug for t in niche_catalog(workdir_root)}
    return [
        Item(
            project_id=card.project_id,
            title=card.title,
            description=card.description,
            live_url=card.live_url,
            built_at=card.built_at,
            template=by_project.get(card.project_id, ""),
        )
        for card in cards(workdir_root, limit=limit)
    ]


# --------------------------------------------------------------------- HTML


def public_page(
    *,
    title: str,
    description: str,
    body: list[str],
    canonical: str = "",
    index: bool = True,
) -> str:
    """Каркас публичной страницы: мета, Open Graph, инлайновый CSS.

    Публичный (L79): этим же каркасом собирается страница метрик — одна
    вёрстка у всех страниц, которые видит человек из поиска.
    """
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


def public_footer(*, with_metrics: bool = True) -> list[str]:
    """Футер публичных страниц: одна дорога — галерея, ниши, числа, вход (L79).

    `with_metrics=False` нужен самой странице метрик: ссылка на себя в её
    футере — шум.
    """
    lines = [
        "    <footer>",
        '      <a href="/gallery">Галерея релизов</a>',
        '      <a href="/templates">Шаблоны ниш</a>',
    ]
    if with_metrics:
        lines.append('      <a href="/metrics">Числа фабрики</a>')
    lines.extend([
        '      <a href="/">Собрать свой продукт</a>',
        '      <a href="/login">Вход</a>',
        "    </footer>",
    ])
    return lines


def _item_html(item: Item) -> list[str]:
    """Карточка галереи: «Хочу такой же» — главная кнопка, остальное справка (L71).

    До L71 кнопка ремейка стояла четвёртой ссылкой в строке `meta` наравне с
    витриной и шаблоном: человек с поиска видел список и не понимал, что с ним
    делать. Теперь вход один — быстрый старт SPA с готовой идеей и источником.
    """
    lines = [
        "    <li>",
        f'      <h2><a href="/p/{_e(item.project_id)}">{_e(item.title)}</a></h2>',
    ]
    if item.description:
        lines.append(f"      <p>{_e(item.description)}</p>")
    links = [f'<a href="/p/{_e(item.project_id)}">Витрина</a>']
    if item.live_url:
        links.append(
            f'<a href="{_e(item.live_url)}" rel="noopener">Открыть продукт</a>'
        )
    if item.template:
        links.append(f'<a href="/t/{_e(item.template)}">Шаблон ниши</a>')
    remix = item.remix_url
    if remix:
        lines.append(f'      <p><a class="cta" href="{_e(remix)}">Хочу такой же</a></p>')
    if links:
        lines.append(f'      <p class="meta">{"".join(links)}</p>')
    lines.append("    </li>")
    return lines


def render_gallery(
    cards_items: list[Item],
    *,
    templates: list[Template] | None = None,
    base_url: str = "",
) -> str:
    """SSR-галерея релизов в свете: список карточек со ссылками на витрины."""
    base = str(base_url or "").rstrip("/")
    niches = templates or []
    body = [
        f'    <p class="badge">{_e(BADGE)}</p>',
        "    <h1>Галерея релизов</h1>",
        '    <p class="lead">Продукты, которые фабрика уже вывела в свет. Любой можно '
        "открыть и заказать такой же — вместе с нишевой стратегией, из которой он "
        "вырос. Кнопка «Хочу такой же» открывает быстрый старт с готовой идеей: "
        "текст можно поправить, источник забега останется за этим релизом.</p>",
    ]
    if cards_items:
        body.append('    <ul class="cards">')
        for item in cards_items:
            body.extend(_item_html(item))
        body.append("    </ul>")
    else:
        body.append(
            '    <p class="muted">Пока ни одного релиза в свете: галерея наполнится, '
            "как только продукт получит живой адрес или публикацию.</p>"
        )
    if niches:
        body.append(
            f'    <p class="meta">Шаблонов ниш в каталоге: {len(niches)} '
            '(<a href="/templates">смотреть</a>)</p>'
        )
    body.extend(public_footer())
    canonical = f"{base}/gallery" if base else ""
    return public_page(
        title=f"Галерея релизов — {BADGE}",
        description="Продукты, собранные фабрикой AI Factory: витрина, шаблон ниши и "
        "кнопка «хочу такой же».",
        body=body,
        canonical=canonical,
    )


def _niche_card(template: Template) -> list[str]:
    lines = [
        "    <li>",
        f'      <h2><a href="/t/{_e(template.slug)}">{_e(template.title)}</a></h2>',
    ]
    if template.audience:
        lines.append(f"      <p>Аудитория: {_e(template.audience)}</p>")
    if template.moats:
        lines.append(f"      <p>Рвы: {_e('; '.join(template.moats[:3]))}</p>")
    remix = remix_url(template.project_id)
    if remix:
        lines.append(f'      <p><a class="cta" href="{_e(remix)}">Собрать такой же</a></p>')
    lines.append(f'      <p class="meta">Балл ниши: {template.score:.2f}</p>')
    lines.append("    </li>")
    return lines


def render_niches(templates: list[Template], *, base_url: str = "") -> str:
    """SSR-каталог шаблонов ниш: что можно взять за основу нового забега."""
    base = str(base_url or "").rstrip("/")
    body = [
        f'    <p class="badge">{_e(BADGE)}</p>',
        "    <h1>Шаблоны ниш</h1>",
        '    <p class="lead">Нишевые стратегии релизов, которые уже в свете: рвы, '
        "ширина и глубина рынка, преимущество по издержкам и фазы роста. Шаблон — "
        "готовая основа забега, а не обещание результата.</p>",
    ]
    if templates:
        body.append('    <ul class="cards">')
        for template in templates:
            body.extend(_niche_card(template))
        body.append("    </ul>")
    else:
        body.append(
            '    <p class="muted">Шаблонов пока нет: они появляются из нишевой '
            "стратегии (`NicheThesis`) релизов в свете.</p>"
        )
    body.extend(public_footer())
    return public_page(
        title=f"Шаблоны ниш — {BADGE}",
        description="Готовые нишевые стратегии релизов AI Factory: рвы, рынок, "
        "издержки и фазы роста.",
        body=body,
        canonical=f"{base}/templates" if base else "",
    )


def render_niche(template: Template) -> str:
    """SSR-страница одного шаблона ниши: разбор тезиса и кнопки действий."""
    facts: list[str] = []
    if template.audience:
        size = f" — {template.audience_size:,}".replace(",", " ") if template.audience_size else ""
        facts.append(f"    <li>Аудитория: {_e(template.audience)}{_e(size)}</li>")
    if template.channels:
        facts.append(f"    <li>Каналы: {_e(', '.join(template.channels))}</li>")
    if template.market_width:
        facts.append(f"    <li>Ширина рынка: {_e(template.market_width)}</li>")
    if template.market_depth:
        facts.append(f"    <li>Глубина рынка: {_e(template.market_depth)}</li>")
    if template.cost_advantage:
        facts.append(f"    <li>Преимущество по издержкам: {_e(template.cost_advantage)}</li>")
    if template.cost_gap_pct:
        facts.append(f"    <li>Издержки ниже отраслевых на {template.cost_gap_pct:g}%</li>")
    if template.platform_layer:
        facts.append(f"    <li>Платформенный слой: {_e(template.platform_layer)}</li>")
    facts.append(f"    <li>Балл ниши: {template.score:.2f}</li>")

    body = [
        f'    <p class="badge">{_e(BADGE)}</p>',
        f"    <h1>{_e(template.title)}</h1>",
        f'    <p class="lead">{_e(template.idea_text)}</p>',
        '    <ul class="facts">',
        *facts,
        "    </ul>",
    ]
    if template.moats:
        body.append("    <h2>Рвы</h2>")
        body.append('    <ul class="facts">')
        body.extend(f"      <li>{_e(m)}</li>" for m in template.moats)
        body.append("    </ul>")
    if template.phases:
        body.append("    <h2>Фазы роста</h2>")
        body.append("    <table>")
        body.append("      <tr><th>Фаза</th><th>Цель</th></tr>")
        for phase, goal in template.phases:
            name = PHASE_NAMES.get(phase, phase)
            body.append(f"      <tr><td>{_e(name)}</td><td>{_e(goal)}</td></tr>")
        body.append("    </table>")
    body.append(
        f'    <a class="cta" href="/?remix={_e(template.project_id)}">Собрать такой же</a>'
    )
    if template.live_url:
        body.append(
            f'    <a class="cta" href="{_e(template.live_url)}" rel="noopener">'
            "Открыть продукт</a>"
        )
    body.append('    <p class="meta"><a href="/gallery">Галерея релизов</a></p>')
    body.extend(public_footer())
    return public_page(
        title=f"{template.title} — шаблон ниши — {BADGE}",
        description=template.idea_text or template.title,
        body=body,
    )


def render_missing() -> str:
    """Страница «нет такого шаблона»: 404 без данных чужого проекта."""
    body = [
        f'    <p class="badge">{_e(BADGE)}</p>',
        "    <h1>Шаблон не найден</h1>",
        '    <p class="muted">Такой ниши нет или продукт ещё не вышел в свет.</p>',
        *public_footer(),
    ]
    return public_page(
        title=f"Шаблон не найден — {BADGE}",
        description="Шаблон ниши не найден.",
        body=body,
        index=False,
    )


# ------------------------------------------------------- sitemap и robots


def sitemap(
    *,
    base_url: str,
    cards_items: list[Item] | None = None,
    templates: list[Template] | None = None,
) -> str:
    """`sitemap.xml`: главная, галерея, каталог ниш и все публичные страницы.

    Пустой `base_url` — пустая карта: протокол sitemap требует абсолютных
    адресов, поэтому относительные ссылки в файл не попадают.
    """
    base = str(base_url or "").rstrip("/")
    if not base:
        return ""
    urls: list[tuple[str, str]] = [
        (f"{base}/", ""),
        (f"{base}/gallery", ""),
        (f"{base}/templates", ""),
        (f"{base}/metrics", ""),
        (f"{base}/pricing", ""),
    ]
    for item in cards_items or []:
        urls.append((f"{base}/p/{item.project_id}", _date(item.built_at)))
    for template in templates or []:
        urls.append((f"{base}/t/{template.slug}", ""))
    lines = [
        '<?xml version="1.0" encoding="UTF-8"?>',
        '<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">',
    ]
    for loc, lastmod in urls:
        lines.append("  <url>")
        lines.append(f"    <loc>{_e(loc)}</loc>")
        if lastmod:
            lines.append(f"    <lastmod>{_e(lastmod)}</lastmod>")
        lines.append("  </url>")
    lines.append("</urlset>")
    return "\n".join(lines) + "\n"


def robots(base_url: str = "") -> str:
    """`robots.txt`: пускать краулеров на публичные страницы, не на API и вход.

    `/r/<id>` закрыт намеренно: короткая ссылка считает переходы людей, и
    краулер не должен накручивать счётчик петли B. `/d/` — демо под нишу
    конкретного предприятия (L66): в нём название и город лида, в поиск это
    попадать не должно.
    """
    lines = [
        "User-agent: *",
        "Allow: /",
        "Disallow: /api/",
        "Disallow: /login",
        "Disallow: /auth/",
        "Disallow: /r/",
        "Disallow: /d/",
    ]
    base = str(base_url or "").rstrip("/")
    if base:
        lines.extend(["", f"Sitemap: {base}/sitemap.xml"])
    return "\n".join(lines) + "\n"
