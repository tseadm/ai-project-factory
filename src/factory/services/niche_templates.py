"""Шаблоны ниш из `NicheThesis` (L64): каталог ниш для поискового трафика.

Петля D («витрины и шаблоны → SEO → новые забеги») до L64 не крутилась: витрина
`/p/<id>` отвечала одной страницей, каталога не было, а нишевая стратегия —
самая содержательная часть идеи (`NicheThesis`: рвы, ширина и глубина рынка,
преимущество по издержкам, платформенный слой, фазы `pre_seed..C`) — оставалась
внутри рабочего каталога проекта и людям не показывалась.

Здесь — детерминированный шаблон ниши: из `ideas[0].niche` (то, что уже написал
скаут и что прошло `niche_score`) собирается публичная карточка с готовым
текстом идеи. Ни LLM, ни сети: шаблон — это факты проекта, собранные на диске
(`template.json` рядом с витриной, пишется в `release_node`).

Публичность та же, что у витрины: шаблон показывается, только если продукт
вышел в свет и у него есть живой адрес — иначе кнопка «собрать такой же» вела бы
на пустоту (`/?remix=<id>` работает только по релизу в свете).
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from factory.services.showcase import IDEA_LIMIT, TITLE_LIMIT, safe_url, valid_project_id

TEMPLATE_FILE = "template.json"
SLUG_LIMIT = 48
# Потолки карточки: шаблон — выжимка, а не копия состояния проекта.
MAX_MOATS = 6
MAX_PHASES = 6
MAX_CHANNELS = 6
TEXT_LIMIT = 240
GOAL_LIMIT = 200

# Ниже этого детерминированного балла `NicheThesis.niche_score()` тезис не
# считаем шаблоном: пустая ниша в каталоге — это SEO-мусор.
MIN_SCORE = 0.25

SLUG_RE = re.compile(r"^[a-z0-9][a-z0-9-]{0,47}$")

PHASE_NAMES: dict[str, str] = {
    "pre_seed": "pre-seed",
    "seed": "seed",
    "a": "A",
    "b": "B",
    "c": "C",
}

_TRANSLIT: dict[str, str] = {
    "а": "a", "б": "b", "в": "v", "г": "g", "д": "d", "е": "e", "ё": "e",
    "ж": "zh", "з": "z", "и": "i", "й": "y", "к": "k", "л": "l", "м": "m",
    "н": "n", "о": "o", "п": "p", "р": "r", "с": "s", "т": "t", "у": "u",
    "ф": "f", "х": "h", "ц": "ts", "ч": "ch", "ш": "sh", "щ": "sch",
    "ъ": "", "ы": "y", "ь": "", "э": "e", "ю": "yu", "я": "ya",
}


def _one_line(value: Any, limit: int) -> str:
    """Однострочный текст: без переводов строк и длиннее `limit` не бывает."""
    text = " ".join(str(value or "").split())
    if len(text) <= limit:
        return text
    return text[: limit - 1].rstrip() + "…"


def _int(value: Any, default: int = 0) -> int:
    try:
        return max(0, int(value))
    except (TypeError, ValueError):
        return default


def _float(value: Any, default: float = 0.0) -> float:
    try:
        return max(0.0, float(value))
    except (TypeError, ValueError):
        return default


def _as_list(value: Any) -> list[Any]:
    """Список из файла: строка и словарь списком не считаются (иначе по буквам)."""
    if isinstance(value, list):
        return value
    if isinstance(value, tuple):
        return list(value)
    return []


def slugify(value: Any, fallback: str = "") -> str:
    """Slug шаблона: латиница из названия, иначе — из id проекта.

    Кириллица транслитерируется, всё непонятное становится дефисом: адрес
    `/t/<slug>` должен читаться человеком и не ломать URL.
    """
    text = str(value or "").strip().lower()
    out = "".join(_TRANSLIT.get(ch, ch) for ch in text)
    out = re.sub(r"[^a-z0-9]+", "-", out).strip("-")
    if len(out) > SLUG_LIMIT:
        out = out[:SLUG_LIMIT].rstrip("-")
    if not out:
        tail = str(fallback or "").strip().lower()
        tail = re.sub(r"[^a-z0-9]+", "-", tail).strip("-")
        out = tail[:SLUG_LIMIT].rstrip("-")
    return out


def valid_slug(slug: str) -> bool:
    """Годится ли slug для публичного адреса `/t/<slug>`."""
    raw = str(slug or "")
    return bool(SLUG_RE.fullmatch(raw)) and "--" not in raw


@dataclass(frozen=True)
class Template:
    """Шаблон ниши: то, что человек видит на `/t/<slug>` и берёт в забег."""

    slug: str
    project_id: str
    title: str
    audience: str = ""
    audience_size: int = 0
    channels: tuple[str, ...] = ()
    moats: tuple[str, ...] = ()
    market_width: str = ""
    market_depth: str = ""
    cost_advantage: str = ""
    cost_gap_pct: float = 0.0
    platform_layer: str = ""
    phases: tuple[tuple[str, str], ...] = ()
    score: float = 0.0
    idea_text: str = ""
    live_url: str = ""

    def as_dict(self) -> dict[str, Any]:
        return {
            "slug": self.slug,
            "project_id": self.project_id,
            "title": self.title,
            "audience": self.audience,
            "audience_size": self.audience_size,
            "channels": list(self.channels),
            "moats": list(self.moats),
            "market_width": self.market_width,
            "market_depth": self.market_depth,
            "cost_advantage": self.cost_advantage,
            "cost_gap_pct": self.cost_gap_pct,
            "platform_layer": self.platform_layer,
            "phases": [[phase, goal] for phase, goal in self.phases],
            "score": self.score,
            "idea_text": self.idea_text,
            "live_url": self.live_url,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> Template:
        moats = tuple(
            _one_line(m, TEXT_LIMIT)
            for m in _as_list(data.get("moats"))
            if str(m or "").strip()
        )
        phases: list[tuple[str, str]] = []
        for row in _as_list(data.get("phases")):
            if isinstance(row, (list, tuple)) and len(row) >= 2:
                phase, goal = str(row[0] or ""), _one_line(row[1], GOAL_LIMIT)
            elif isinstance(row, dict):
                phase = str(row.get("phase") or "")
                goal = _one_line(row.get("goal") or "", GOAL_LIMIT)
            else:
                continue
            if phase:
                phases.append((phase, goal))
        return cls(
            slug=str(data.get("slug") or ""),
            project_id=str(data.get("project_id") or ""),
            title=_one_line(data.get("title"), TITLE_LIMIT),
            audience=_one_line(data.get("audience"), TEXT_LIMIT),
            audience_size=_int(data.get("audience_size")),
            channels=tuple(
                _one_line(c, 40) for c in _as_list(data.get("channels")) if str(c or "").strip()
            ),
            moats=moats,
            market_width=_one_line(data.get("market_width"), TEXT_LIMIT),
            market_depth=_one_line(data.get("market_depth"), TEXT_LIMIT),
            cost_advantage=_one_line(data.get("cost_advantage"), TEXT_LIMIT),
            cost_gap_pct=_float(data.get("cost_gap_pct")),
            platform_layer=_one_line(data.get("platform_layer"), TEXT_LIMIT),
            phases=tuple(phases),
            score=_float(data.get("score")),
            idea_text=_one_line(data.get("idea_text"), IDEA_LIMIT),
            live_url=safe_url(data.get("live_url")),
        )

    def as_line(self) -> str:
        """Строка для консоли: адрес шаблона, балл и живой продукт."""
        parts = [f"/t/{self.slug}", f"{self.score:.2f}", self.title]
        if self.live_url:
            parts.append(self.live_url)
        return " | ".join(parts)


def niche_score(niche: dict[str, Any]) -> float:
    """Детерминированный балл ниши (`NicheThesis.niche_score`), а не мнение LLM."""
    if not isinstance(niche, dict) or not niche:
        return 0.0
    from factory.domain.idea import NicheThesis

    try:
        return float(NicheThesis.model_validate(niche).niche_score())
    except Exception:  # noqa: BLE001 — битый тезис не должен ронять каталог
        return 0.0


def _moats_of(niche: dict[str, Any]) -> tuple[str, ...]:
    rows: list[str] = []
    for moat in _as_list(niche.get("moats")):
        if isinstance(moat, dict):
            name = _one_line(moat.get("name"), 80)
            kind = _one_line(moat.get("kind"), 40)
            text = f"{name} ({kind})" if name and kind else name
        else:
            text = _one_line(moat, TEXT_LIMIT)
        if text:
            rows.append(text)
        if len(rows) >= MAX_MOATS:
            break
    return tuple(rows)


def _phases_of(niche: dict[str, Any]) -> tuple[tuple[str, str], ...]:
    rows: list[tuple[str, str]] = []
    for row in _as_list(niche.get("phases")):
        if not isinstance(row, dict):
            continue
        phase = str(row.get("phase") or "").strip()
        goal = row.get("goal") or ""
        if not goal:
            must_do = [str(x) for x in (row.get("must_do") or []) if str(x).strip()]
            goal = "; ".join(must_do)
        if not phase:
            continue
        rows.append((phase, _one_line(goal, GOAL_LIMIT)))
        if len(rows) >= MAX_PHASES:
            break
    return tuple(rows)


def build(
    project_id: str,
    idea: dict[str, Any] | None,
    *,
    live_url: str = "",
) -> Template | None:
    """Шаблон ниши из идеи проекта. `None` — ниши нет или она пустая."""
    if not valid_project_id(str(project_id or "")) or not isinstance(idea, dict):
        return None
    niche = idea.get("niche")
    if not isinstance(niche, dict) or not niche:
        return None
    score = niche_score(niche)
    if score < MIN_SCORE:
        return None
    title = _one_line(idea.get("title"), TITLE_LIMIT)
    if not title:
        return None
    slug = slugify(title, fallback=str(project_id))
    if not valid_slug(slug):
        return None
    audience = niche.get("audience") if isinstance(niche.get("audience"), dict) else {}
    description = _one_line(idea.get("description"), 280)
    idea_text = _one_line(
        f"{title}. {description}" if description else title, IDEA_LIMIT,
    )
    channels = tuple(
        _one_line(c, 40)
        for c in (audience.get("reachable_channels") or [])
        if str(c or "").strip()
    )[:MAX_CHANNELS]
    return Template(
        slug=slug,
        project_id=str(project_id),
        title=title,
        audience=_one_line(audience.get("segment"), TEXT_LIMIT),
        audience_size=_int(audience.get("size_users")),
        channels=channels,
        moats=_moats_of(niche),
        market_width=_one_line(niche.get("market_width"), TEXT_LIMIT),
        market_depth=_one_line(niche.get("market_depth"), TEXT_LIMIT),
        cost_advantage=_one_line(niche.get("cost_advantage"), TEXT_LIMIT),
        cost_gap_pct=_float(niche.get("cost_gap_pct")),
        platform_layer=_one_line(niche.get("platform_layer"), TEXT_LIMIT),
        phases=_phases_of(niche),
        score=round(score, 4),
        idea_text=idea_text,
        live_url=safe_url(live_url),
    )


def template_path(project_dir: Path | str) -> Path:
    return Path(project_dir) / TEMPLATE_FILE


def write_template(project_dir: Path | str, template: Template) -> Path:
    """Записать шаблон в `template.json` проекта."""
    path = template_path(project_dir)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        json.dumps(template.as_dict(), ensure_ascii=False, indent=2), encoding="utf-8",
    )
    return path


def read_template(project_dir: Path | str) -> Template | None:
    """Шаблон с диска. Нет файла, битый JSON, пустой slug — шаблона нет."""
    try:
        data = json.loads(template_path(project_dir).read_text(encoding="utf-8"))
    except Exception:  # noqa: BLE001 — нет файла/битый JSON не повод падать
        return None
    if not isinstance(data, dict) or not data:
        return None
    template = Template.from_dict(data)
    if not valid_slug(template.slug) or not template.title:
        return None
    return template


def scan(workdir_root: Path | str) -> list[Template]:
    """Каталог шаблонов: только ниши вышедших в свет продуктов, без дублей slug.

    Дубли slug (одинаковое название у двух проектов) схлопываются в один шаблон
    с лучшим баллом: `/t/<slug>` — публичный адрес, и он должен открывать один
    и тот же продукт.
    """
    root = Path(workdir_root)
    if not root.is_dir():
        return []
    best: dict[str, Template] = {}
    try:
        entries = sorted(root.iterdir(), key=lambda p: p.name)
    except OSError:
        return []
    for entry in entries:
        if not entry.is_dir() or entry.name.startswith("."):
            continue
        template = read_template(entry)
        if template is None or not template.live_url:
            continue
        current = best.get(template.slug)
        if current is None or template.score > current.score:
            best[template.slug] = template
    return sorted(best.values(), key=lambda t: (-t.score, t.title.lower()))
