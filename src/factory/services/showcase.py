"""Витрина релиза — публичная страница продукта (L59, индексация — L78).

Единица виральности у Lovable, Base44 и Bolt.new — не пост о продукте, а сам
продукт пользователя: публичный адрес, подпись «сделано здесь» и кнопка «сделай
такой же». У фабрики обязательное появление в свет появилось в L58
(`services.release`), но вердикт видел только владелец: `release.json` лежал в
рабочем каталоге, показать его людям было нечем.

Здесь — детерминированная карточка релиза и её HTML: ни LLM, ни сети, ни
секретов. Через витрину наружу отдаётся ровно то, что уже в свете: проект без
живого адреса и без публичного канала витриной не показывается.

L78: страница витрины — не только «показать человеку», но и «объяснить
краулеру». У неё есть собственный `canonical` (`/p/<id>`, а не живой адрес
продукта), `og:url` с тем же адресом, микроразметка schema.org и `robots`
(`index,follow` только для релиза в свете). Живой адрес продукта остаётся
кнопкой «Открыть продукт», но каноническим адресом страницы не является:
иначе поиск склеил бы витрину фабрики с чужим доменом.
"""

from __future__ import annotations

import html
import json
import re
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from factory.services.release import CHANNEL_NAMES, read_release

SHOWCASE_FILE = "showcase.json"
BADGE = "Сделано в AI Factory"
TITLE_LIMIT = 120
DESCRIPTION_LIMIT = 280
MAX_LINK_CHARS = 300
# Столько же, сколько принимает идея владельца в API и CLI (RunRequest.idea).
IDEA_LIMIT = 2000

# Идентификатор проекта — как имя каталога: без слэшей, без `..`, без пробелов.
ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")
SAFE_URL_RE = re.compile(r"^https?://", re.IGNORECASE)

_CSS = """
:root { color-scheme: dark; }
* { box-sizing: border-box; }
body { margin: 0; min-height: 100vh; display: flex; align-items: center;
  justify-content: center; background: #0b0f14; color: #e6edf3;
  font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, sans-serif; }
main { width: min(680px, 92vw); padding: 32px 28px 26px; border-radius: 18px;
  background: #121821; border: 1px solid #1f2937; }
.badge { display: inline-block; margin: 0 0 14px; padding: 4px 10px;
  border-radius: 999px; background: #16233a; color: #7cc4ff; font-size: 13px; }
h1 { margin: 0 0 10px; font-size: 30px; line-height: 1.15; }
.lead { margin: 0 0 22px; color: #a8b6c6; font-size: 17px; line-height: 1.5; }
.cta { display: inline-block; padding: 12px 22px; border-radius: 10px;
  background: #2f81f7; color: #ffffff; text-decoration: none; font-weight: 600; }
.muted { color: #7d8b9a; font-size: 15px; line-height: 1.5; }
.facts { margin: 22px 0 0; padding: 0; list-style: none; color: #8b9aab; font-size: 14px; }
.facts li { margin-bottom: 4px; }
footer { margin-top: 26px; padding-top: 16px; border-top: 1px solid #1f2937;
  display: flex; gap: 16px; flex-wrap: wrap; font-size: 14px; }
footer a { color: #7cc4ff; text-decoration: none; }
"""

SOURCE_NAMES: dict[str, str] = {
    "owner": "идея владельца",
    "scout": "идея фабрики",
    "remix": "ремейк чужого релиза",
}
# Префикс источника идеи для режима «хочу такой же» (L60).
REMIX_PREFIX = "remix"


def _now() -> str:
    return datetime.now(UTC).isoformat()


def _e(value: Any) -> str:
    """Экранировать значение для HTML (в витрину попадает текст из LLM)."""
    return html.escape(str(value or ""), quote=True)


def _one_line(value: Any, limit: int) -> str:
    """Однострочный текст без переводов строк и длиннее `limit` не бывает."""
    text = " ".join(str(value or "").split())
    if len(text) <= limit:
        return text
    return text[: limit - 1].rstrip() + "…"


def valid_project_id(project_id: str) -> bool:
    """Годится ли идентификатор для пути и публичной ссылки."""
    raw = str(project_id or "")
    return bool(ID_RE.fullmatch(raw)) and ".." not in raw


def safe_url(url: Any) -> str:
    """Только http(s)-адрес становится ссылкой: `javascript:` и прочее — нет."""
    text = str(url or "").strip()
    if not text or len(text) > MAX_LINK_CHARS or not SAFE_URL_RE.match(text):
        return ""
    return text


def canonical_url(project_id: str, base_url: str = "") -> str:
    """Канонический адрес витрины `/p/<id>` (L78): без базы — пусто.

    Протокол `canonical` требует абсолютного адреса, поэтому относительную
    ссылку не выдумываем: адрес страницы знает только тот, кто её отдаёт
    (`FACTORY_PUBLIC_URL` или хост запроса).
    """
    base = str(base_url or "").rstrip("/")
    if not base or not valid_project_id(project_id):
        return ""
    return f"{base}/p/{project_id}"


@dataclass(frozen=True)
class Card:
    """Карточка релиза: что показать людям и что про продукт известно."""

    project_id: str
    title: str
    description: str = ""
    live_url: str = ""
    channels: tuple[str, ...] = ()
    released: bool = False
    reason: str = ""
    idea_source: str = ""
    built_at: str = ""

    def as_dict(self) -> dict[str, Any]:
        return {
            "project_id": self.project_id,
            "title": self.title,
            "description": self.description,
            "live_url": self.live_url,
            "channels": list(self.channels),
            "released": self.released,
            "reason": self.reason,
            "idea_source": self.idea_source,
            "built_at": self.built_at or _now(),
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> Card:
        return cls(
            project_id=str(data.get("project_id") or ""),
            title=_one_line(data.get("title"), TITLE_LIMIT) or "Проект",
            description=_one_line(data.get("description"), DESCRIPTION_LIMIT),
            live_url=safe_url(data.get("live_url")),
            channels=tuple(str(c) for c in (data.get("channels") or [])),
            released=bool(data.get("released")),
            reason=_one_line(data.get("reason"), DESCRIPTION_LIMIT),
            idea_source=str(data.get("idea_source") or ""),
            built_at=str(data.get("built_at") or ""),
        )


def channels_line(card: Card) -> str:
    """Каналы по-человечески: «Telegram, письма»."""
    return ", ".join(CHANNEL_NAMES.get(c, c) for c in card.channels)


def build(
    project_id: str,
    *,
    release: dict[str, Any] | None = None,
    idea: dict[str, Any] | None = None,
    idea_source: str = "",
) -> Card:
    """Карточка из вердикта о релизе и идеи проекта (без LLM и без сети)."""
    rel = release if isinstance(release, dict) else {}
    idea_data = idea if isinstance(idea, dict) else {}
    title = _one_line(idea_data.get("title"), TITLE_LIMIT) or f"Проект {project_id}"
    description = _one_line(idea_data.get("description"), DESCRIPTION_LIMIT)
    return Card(
        project_id=str(project_id),
        title=title,
        description=description,
        live_url=safe_url(rel.get("live_url")),
        channels=tuple(str(c) for c in (rel.get("channels") or [])),
        released=bool(rel.get("released")),
        reason=_one_line(rel.get("reason"), DESCRIPTION_LIMIT),
        idea_source=str(idea_source or ""),
        built_at=str(rel.get("checked_at") or "") or _now(),
    )


def is_public(card: Card) -> bool:
    """Показывать ли карточку людям: только то, что уже в свете."""
    return bool(card.released) and bool(card.live_url or card.channels)


def remix_idea(card: Card) -> str:
    """Текст идеи для кнопки «Хочу такой же» (L60).

    Название и одна строка описания — ровно то, что человек увидел на витрине.
    Дальше он может поправить текст в форме: фабрика строит то, что подтвердили.
    """
    title = _one_line(card.title, TITLE_LIMIT)
    description = _one_line(card.description, DESCRIPTION_LIMIT)
    text = f"{title}. {description}" if description else title
    return _one_line(text, IDEA_LIMIT)


def remix_source(project_id: str) -> str:
    """Источник идеи режима «хочу такой же»: `remix:<project_id>` (L60)."""
    pid = str(project_id or "").strip()
    if not pid or not valid_project_id(pid):
        return ""
    return f"{REMIX_PREFIX}:{pid}"


def remix_url(project_id: str) -> str:
    """Адрес входа «сделай такой же»: `/?remix=<id>` — основной вход SPA (L71).

    Галерея, каталог шаблонов и витрина ведут по одному и тому же адресу: SPA
    открывает быстрый старт с готовой идеей и источником `remix:<id>`. Для
    негодного id адреса нет — лучше пустая ссылка, чем форма с чужого имени.
    """
    if not remix_source(project_id):
        return ""
    return f"/?remix={str(project_id).strip()}"


def is_remix(idea_source: Any) -> bool:
    """Пришла ли идея с витрины чужого релиза."""
    return str(idea_source or "").split(":")[0] == REMIX_PREFIX


def showcase_path(project_dir: Path | str) -> Path:
    return Path(project_dir) / SHOWCASE_FILE


def write_card(project_dir: Path | str, card: Card) -> Path:
    """Записать карточку в `showcase.json` проекта."""
    path = showcase_path(project_dir)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        json.dumps(card.as_dict(), ensure_ascii=False, indent=2), encoding="utf-8",
    )
    return path


def _idea_from_pitch(project_dir: Path) -> dict[str, Any]:
    """Название и одна строка из `pitch.json` — для потоков без `showcase.json`."""
    try:
        data = json.loads((project_dir / "pitch.json").read_text(encoding="utf-8"))
    except Exception:  # noqa: BLE001 — нет файла/битый JSON не повод падать
        return {}
    if not isinstance(data, dict):
        return {}
    return {
        "title": data.get("product_name") or "",
        "description": data.get("one_liner") or "",
    }


def read_card(project_dir: Path | str) -> Card | None:
    """Карточка с диска: `showcase.json`, иначе пересборка из `release.json`.

    Старые потоки (до L59) писали только `release.json` — витрина для них всё
    равно собирается: имя и одну строку берём из `pitch.json`, если он есть.
    """
    directory = Path(project_dir)
    try:
        data = json.loads(showcase_path(directory).read_text(encoding="utf-8"))
    except Exception:  # noqa: BLE001 — нет файла/битый JSON не повод падать
        data = None
    if isinstance(data, dict) and data:
        return Card.from_dict(data)
    rel = read_release(directory)
    if not rel:
        return None
    return build(directory.name, release=rel, idea=_idea_from_pitch(directory))


# --------------------------------------------------------------------- HTML

def _json_ld(card: Card, canonical: str) -> str:
    """Микроразметка schema.org витрины (L78): что это за продукт и где он живёт.

    JSON экранируется (`<`, `>`, `&` — в `\\uXXXX`), чтобы текст из LLM с
    `</script>` внутри названия не закрыл тег и не превратился в скрипт.
    """
    data: dict[str, Any] = {
        "@context": "https://schema.org",
        "@type": "SoftwareApplication",
        "name": card.title,
        "url": canonical,
        "applicationCategory": "WebApplication",
    }
    if card.description:
        data["description"] = card.description
    built = str(card.built_at or "")[:10]
    if built:
        data["datePublished"] = built
    if card.live_url:
        data["installUrl"] = card.live_url
    payload = json.dumps(data, ensure_ascii=False, separators=(",", ":"))
    payload = payload.replace("&", "\\u0026").replace("<", "\\u003c").replace(">", "\\u003e")
    return f'  <script type="application/ld+json">{payload}</script>'


def _head(card: Card, *, canonical: str) -> str:
    title = _e(card.title)
    description = _e(card.description or f"Продукт, собранный фабрикой AI Factory: {card.title}")
    public = is_public(card)
    lines = [
        "<!doctype html>",
        '<html lang="ru">',
        "<head>",
        '  <meta charset="utf-8">',
        '  <meta name="viewport" content="width=device-width, initial-scale=1">',
        f"  <title>{title} — {_e(BADGE)}</title>",
        f'  <meta name="description" content="{description}">',
        # Краулер пускается только на релиз в свете: непубличная витрина — noindex.
        f'  <meta name="robots" content="{"index,follow" if public else "noindex"}">',
        f'  <meta property="og:site_name" content="{_e(BADGE)}">',
        f'  <meta property="og:title" content="{title}">',
        f'  <meta property="og:description" content="{description}">',
        '  <meta property="og:type" content="website">',
        '  <meta name="twitter:card" content="summary">',
    ]
    if canonical:
        lines.append(f'  <meta property="og:url" content="{_e(canonical)}">')
        lines.append(f'  <link rel="canonical" href="{_e(canonical)}">')
        lines.append(_json_ld(card, canonical))
    lines.append(f"  <style>{_CSS}</style>")
    lines.append("</head>")
    return "\n".join(lines)


def render(card: Card, *, base_url: str = "", share: str = "") -> str:
    """HTML витрины одного релиза (самодостаточный, без скриптов).

    `base_url` (L78) — публичный адрес фабрики: из него собирается `canonical`
    самой витрины (`/p/<id>`). Без него (локальный файл, CLI) ссылка не
    появляется: относительный `canonical` краулеру бесполезен.

    `share` (L88) — готовый блок «Поделиться» (`services.share.block_html`):
    витрина остаётся без скриптов, а ссылки площадок и адрес продукта видны
    человеку сразу. Пустая строка — блока нет (делиться нечем).
    """
    public = is_public(card)
    url = card.live_url if public else ""
    canonical = canonical_url(card.project_id, base_url) if public else ""
    if url:
        action = (
            f'    <a class="cta" href="{_e(url)}" rel="noopener">Открыть продукт</a>'
        )
    elif public:
        action = (
            f'    <p class="muted">Продукт в свете — публикация: {_e(channels_line(card))}.</p>'
        )
    else:
        action = (
            '    <p class="muted">Продукт ещё не в свете — публичной ссылки пока нет.</p>'
        )

    facts: list[str] = []
    if public and card.channels:
        facts.append(f"    <li>Каналы: {_e(channels_line(card))}</li>")
    source = SOURCE_NAMES.get(card.idea_source.split(":")[0], "")
    if source:
        facts.append(f"    <li>Источник: {_e(source)}</li>")
    if card.built_at:
        facts.append(f"    <li>Собрано: {_e(card.built_at[:10])}</li>")
    facts_block = ""
    if facts:
        facts_block = '    <ul class="facts">\n' + "\n".join(facts) + "\n    </ul>\n"

    lead = f'    <p class="lead">{_e(card.description)}</p>\n' if card.description else ""
    remix = f"/?remix={_e(card.project_id)}"
    body = "\n".join(
        [
            "<body>",
            "  <main>",
            f'    <p class="badge">{_e(BADGE)}</p>',
            f"    <h1>{_e(card.title)}</h1>",
            lead.rstrip("\n") if lead else "",
            action,
            facts_block.rstrip("\n") if facts_block else "",
            share.rstrip("\n") if share else "",
            "    <footer>",
            # Одна дорога (L78): витрина → галерея → «хочу такой же».
            f'      <a href="{_e(remix)}">Хочу такой же</a>',
            '      <a href="/gallery">Галерея релизов</a>',
            '      <a href="/">Собрать свой продукт</a>',
            "    </footer>",
            "  </main>",
            "</body>",
            "</html>",
        ]
    )
    return _head(card, canonical=canonical) + "\n" + body + "\n"


def render_missing() -> str:
    """Страница «нет такого релиза»: 404 без данных чужого проекта."""
    lines = [
        "<!doctype html>",
        '<html lang="ru">',
        "<head>",
        '  <meta charset="utf-8">',
        '  <meta name="viewport" content="width=device-width, initial-scale=1">',
        '  <meta name="robots" content="noindex">',
        f"  <title>Релиз не найден — {_e(BADGE)}</title>",
        f"  <style>{_CSS}</style>",
        "</head>",
        "<body>",
        "  <main>",
        f'    <p class="badge">{_e(BADGE)}</p>',
        "    <h1>Релиз не найден</h1>",
        '    <p class="muted">Такого продукта нет или он ещё не вышел в свет.</p>',
        "    <footer>",
        '      <a href="/">Собрать свой продукт</a>',
        "    </footer>",
        "  </main>",
        "</body>",
        "</html>",
    ]
    return "\n".join(lines) + "\n"
