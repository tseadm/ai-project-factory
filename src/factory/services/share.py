"""Публичный адрес продукта и «Поделиться» (L88).

У фабрики есть витрина `/p/<id>` (L59) и короткая ссылка `/r/<id>` (L62), но у
самого продукта **не было адреса по умолчанию**: пока владелец не задеплоил
продукт на Netlify/Vercel/Render, поделиться было нечем — в ответах API жил
только относительный путь `/preview/<id>/`, а у витрины `canonical` брался из
запроса как есть, то есть за обратным прокси — `http://…`.

У Lovable и Base44 продукт после сборки сразу имеет публичный адрес, и рядом с
ним — готовые кнопки «поделиться». L88 добавляет ровно это и ничего не
выдумывает:

* **один адрес по умолчанию** — `address()`: живой деплой, иначе превью фабрики
  (`/preview/<id>/`), иначе витрина релиза (`/p/<id>`); пока есть только
  черновик — адрес превью, но поделиться им нельзя (это обещание, не продукт);
* **домен + HTTPS** — `normalize_base()`: публичный домен из `FACTORY_PUBLIC_URL`
  или из запроса (`X-Forwarded-Proto`/`X-Forwarded-Host` главнее прямых
  заголовков) всегда получает `https`, а локальный хост (`localhost`, `127.*`,
  имя без точки) остаётся `http`, чтобы не сломать разработку;
* **«Поделиться»** — `share_data()`: адрес продукта, короткая ссылка `/r/<id>`
  (только для релиза в свете), готовая ссылка на Telegram, X, WhatsApp и
  ВКонтакте с меткой площадки `?c=<name>` (её считает `services.clicks`, L62),
  плюс текст-подпись и HTML-блок `block_html()` для витрины — без скриптов.

Ни сети, ни LLM, ни секретов: только строки и разметка. Идентификатор проекта
проверяется регуляркой витрины (L59), текст экранируется, а придумывать адрес
фабрики без `FACTORY_PUBLIC_URL` и без заголовков запроса модуль не умеет —
тогда он честно отдаёт пустоту.
"""

from __future__ import annotations

import html
import re
from pathlib import Path
from typing import Any
from urllib.parse import urlencode

from factory.services import branding, content_kit, quickstart, showcase
from factory.services.showcase import MAX_LINK_CHARS, valid_project_id

#: Маркер блока «Поделиться» в готовой странице (как маркер бейджа L61).
MARKER = "<!-- ai-factory:share -->"
MARKER_END = "<!-- /ai-factory:share -->"

#: Площадки, для которых есть готовая ссылка «поделиться».
PLATFORMS: tuple[str, ...] = ("telegram", "x", "whatsapp", "vk")
PLATFORM_NAMES: dict[str, str] = {
    "telegram": "Telegram",
    "x": "X",
    "whatsapp": "WhatsApp",
    "vk": "ВКонтакте",
}
#: Шаблоны «поделиться»: у каждой площадки свои имена параметров.
_TEMPLATES: dict[str, str] = {
    "telegram": "https://t.me/share/url",
    "x": "https://twitter.com/intent/tweet",
    "whatsapp": "https://wa.me/",
    "vk": "https://vk.com/share.php",
}
TEXT_LIMIT = 200
TITLE_LIMIT = showcase.TITLE_LIMIT
#: Виды адреса продукта: живой деплой → превью фабрики → витрина → черновик.
KIND_DOMAIN = "domain"
KIND_LIVE = "live"
KIND_PREVIEW = "preview"
KIND_SHOWCASE = "showcase"
KIND_DRAFT = "draft"

_SCHEME_RE = re.compile(r"^[a-zA-Z][a-zA-Z0-9+.-]*://")
_LOCAL_NAMES = frozenset({"localhost", "::1", "0.0.0.0", "[::1]"})


def _e(value: Any) -> str:
    """Экранировать значение для HTML (в блок попадает текст из LLM)."""
    return html.escape(str(value or ""), quote=True)


def _one_line(value: Any, limit: int) -> str:
    """Однострочный текст: переводы строк схлопнуты, длиннее `limit` не бывает."""
    text = " ".join(str(value or "").split())
    if len(text) <= limit:
        return text
    return text[: max(0, limit - 1)].rstrip() + "…"


def _first(value: Any) -> str:
    """Первое значение из списка заголовка (`a, b` → `a`)."""
    return str(value or "").split(",", 1)[0].strip()


def host_of(url: Any) -> str:
    """Хост из адреса без схемы, пути и порта (IPv6 — без квадратных скобок)."""
    rest = _SCHEME_RE.sub("", str(url or "").strip())
    rest = rest.split("/", 1)[0].split("?", 1)[0].split("#", 1)[0]
    if rest.startswith("["):
        return rest[1:].split("]", 1)[0].strip().lower()
    if rest.count(":") == 1:
        return rest.rsplit(":", 1)[0].strip().lower()
    return rest.strip().lower()


def is_local_host(host: Any) -> bool:
    """Локальный ли хост: на нём HTTPS не нужен и обычно не работает.

    Локальным считается `localhost`, петля `127.*`, `::1`, `0.0.0.0`, имена
    `*.local`/`*.localhost` и любое имя без точки (`testserver`, `factory`, имя
    контейнера в docker compose). Такой адрес остаётся `http`.
    """
    name = str(host or "").strip().lower().strip("[]")
    if not name:
        return True
    if name in _LOCAL_NAMES:
        return True
    if name.startswith("127."):
        return True
    if name.endswith(".local") or name.endswith(".localhost"):
        return True
    return "." not in name


def normalize_base(base: Any, *, proto: str = "") -> str:
    """Публичный адрес фабрики канонически: домен + HTTPS (L88).

    * адрес обязан быть http(s) — придумывать его нельзя (`branding.base_url`);
    * публичный домен получает `https`: за обратным прокси схема запроса врёт,
      а ссылка `http://…` в чужом мессенджере выглядит как «не защищено»;
    * локальный хост остаётся `http` (см. `is_local_host`);
    * `proto="https"` из `X-Forwarded-Proto` поднимает схему до `https`.
    """
    url = branding.base_url(base)
    if not url:
        return ""
    scheme = "https" if url.lower().startswith("https://") else "http"
    if _first(proto).lower() == "https":
        scheme = "https"
    if scheme == "http" and not is_local_host(host_of(url)):
        scheme = "https"
    return _SCHEME_RE.sub(f"{scheme}://", url, count=1)


def base_from_request(
    *,
    scheme: str = "http",
    host: str = "",
    forward_proto: str = "",
    forward_host: str = "",
) -> str:
    """Адрес фабрики из запроса: `X-Forwarded-*` главнее прямых заголовков."""
    proto = _first(forward_proto) or str(scheme or "").strip() or "http"
    hostname = _first(forward_host) or str(host or "").strip()
    if not hostname:
        return ""
    return normalize_base(f"{proto}://{hostname}")


def public_base(
    settings: Any,
    *,
    scheme: str = "http",
    host: str = "",
    forward_proto: str = "",
    forward_host: str = "",
) -> str:
    """Публичный адрес фабрики: `FACTORY_PUBLIC_URL` главнее заголовков запроса."""
    configured = normalize_base(getattr(settings, "factory_url", "") or "")
    if configured:
        return configured
    return base_from_request(
        scheme=scheme, host=host, forward_proto=forward_proto, forward_host=forward_host,
    )


def _card_of(workdir_root: Path | str, project_id: str) -> Any:
    """Карточка витрины с диска (или None): без исключений и без сети."""
    try:
        return showcase.read_card(Path(workdir_root) / project_id)
    except Exception:  # noqa: BLE001 — карточка не важнее ответа «делиться нечем»
        return None


def address(
    workdir_root: Path | str,
    project_id: str,
    *,
    base_url: str = "",
    live_url: str = "",
    card: Any = None,
    custom_url: str = "",
) -> dict[str, str]:
    """Единственный публичный адрес продукта по умолчанию (L88).

    Порядок честный и без выдумок: свой домен (`domain`, L90) → живой деплой
    (`live`) → превью фабрики (`preview`) → витрина релиза (`showcase`) →
    черновик (`draft`) → ничего. Свой домен главнее площадки: владелец привязал
    его именно для того, чтобы люди видели его, а не `*.netlify.app`. Адрес
    берётся только http(s) (`showcase.safe_url`): `javascript:` и мусор адресом
    не становятся. Без базы адреса нет — относительную ссылку наружу отдать
    нельзя.
    """
    base = normalize_base(base_url)
    pid = str(project_id or "").strip()
    if not base or not valid_project_id(pid):
        return {"url": "", "kind": "", "base": base}
    own = showcase.safe_url(custom_url)
    if own.startswith("https://") and len(own) <= MAX_LINK_CHARS:
        return {"url": own, "kind": KIND_DOMAIN, "base": base}
    live = showcase.safe_url(live_url)
    if live and len(live) <= MAX_LINK_CHARS:
        return {"url": live, "kind": KIND_LIVE, "base": base}
    if quickstart.preview_entry(workdir_root, pid):
        return {"url": f"{base}{quickstart.preview_url(pid)}", "kind": KIND_PREVIEW,
                "base": base}
    board = card if card is not None else _card_of(workdir_root, pid)
    if board is not None and showcase.is_public(board):
        return {"url": showcase.canonical_url(pid, base), "kind": KIND_SHOWCASE,
                "base": base}
    if quickstart.preview_view(workdir_root, pid)["kind"] == "draft":
        return {"url": f"{base}{quickstart.preview_url(pid)}", "kind": KIND_DRAFT,
                "base": base}
    return {"url": "", "kind": "", "base": base}


def _platform_query(platform: str, link: str, text: str) -> str:
    """Параметры ссылки «поделиться» конкретной площадки."""
    if platform == "whatsapp":
        return urlencode({"text": f"{text}\n{link}"})
    if platform == "vk":
        return urlencode({"url": link, "title": text})
    return urlencode({"url": link, "text": text})


def channel_links(
    project_id: str,
    base_url: str,
    public_url: str,
    text: str,
    *,
    in_light: bool = False,
) -> tuple[tuple[str, str], ...]:
    """Готовые ссылки «поделиться» по площадкам: (платформа, адрес).

    Ссылка площадки — короткая `/r/<id>?c=<платформа>` (её считает `clicks`,
    L62), если релиз в свете; иначе — сам публичный адрес продукта. Метка
    канала даёт владельцу знать, какая площадка привела человека, а не
    «сколько-то переходов вообще».
    """
    pid = str(project_id or "").strip()
    public = showcase.safe_url(public_url)
    if not public:
        return ()
    line = _one_line(text, TEXT_LIMIT)
    out: list[tuple[str, str]] = []
    for platform in PLATFORMS:
        link = content_kit.channel_link(pid, base_url, platform) if in_light else ""
        target = link or public
        query = _platform_query(platform, target, line)
        out.append((platform, f"{_TEMPLATES[platform]}?{query}"))
    return tuple(out)


def share_data(
    workdir_root: Path | str,
    project_id: str,
    *,
    base_url: str = "",
    live_url: str = "",
    title: str = "",
    description: str = "",
    card: Any = None,
    custom_url: str = "",
) -> dict[str, Any] | None:
    """Всё для «Поделиться» одним словарём (или None — делиться нечем).

    `public_url` — адрес продукта по умолчанию (`address`), `short_url` —
    короткая `/r/<id>` (только для релиза в свете), `links` — площадки,
    `text` — подпись, `https` — идёт ли адрес по защищённой схеме. Свой домен
    (L90, `custom_url`) главнее площадки. Черновиком делиться нельзя: это
    обещание, а не продукт, поэтому `kind == "draft"` возвращает None.
    """
    pid = str(project_id or "").strip()
    if not valid_project_id(pid):
        return None
    base = normalize_base(base_url)
    board = card if card is not None else _card_of(workdir_root, pid)
    live = showcase.safe_url(live_url) or (board.live_url if board is not None else "")
    where = address(
        workdir_root, pid, base_url=base, live_url=live, card=board,
        custom_url=custom_url,
    )
    if not where["url"] or where["kind"] == KIND_DRAFT:
        return None
    in_light = bool(board is not None and showcase.is_public(board))
    name = _one_line(title or (board.title if board is not None else ""), TITLE_LIMIT)
    name = name or f"Проект {pid}"
    desc = _one_line(description or (board.description if board is not None else ""),
                     showcase.DESCRIPTION_LIMIT)
    text = _one_line(f"{name}. {desc}" if desc else name, TEXT_LIMIT)
    short = content_kit.short_link(pid, base) if in_light else ""
    links = channel_links(pid, base, where["url"], text, in_light=in_light)
    return {
        "project_id": pid,
        "title": name,
        "text": text,
        "public_url": where["url"],
        "kind": where["kind"],
        "short_url": short,
        "canonical": showcase.canonical_url(pid, base) if in_light else "",
        "base": base,
        "https": base.startswith("https://"),
        "links": dict(links),
        "link_list": [
            {"name": name_, "label": PLATFORM_NAMES.get(name_, name_), "url": url}
            for name_, url in links
        ],
    }


_SHARE_STYLE = (
    "margin:26px 0 0;padding:16px 18px;border-radius:14px;background:#121821;"
    "border:1px solid #1f2937;color:#a8b6c6;font-size:14px;line-height:1.6"
)
_SHARE_TITLE_STYLE = "display:block;margin-bottom:8px;color:#e6edf3;font-weight:600"
_SHARE_LINK_STYLE = (
    "display:inline-block;margin:0 10px 8px 0;padding:7px 12px;border-radius:9px;"
    "background:#16233a;color:#7cc4ff;text-decoration:none"
)
_SHARE_CODE_STYLE = (
    "display:block;margin-top:6px;padding:8px 10px;border-radius:8px;"
    "background:#0b0f14;color:#c9d6e4;font-size:13px;word-break:break-all"
)


def block_html(data: dict[str, Any] | None) -> str:
    """HTML-блок «Поделиться» для витрины: ссылки площадок и адрес текстом.

    Без скриптов: витрина L78 самодостаточна, и JS в ней не обязателен. Стили
    инлайновые (как бейдж L61) — стилей страницы фабрика не знает. Пустой
    `data` даёт пустую строку: блока нет, если делиться нечем.
    """
    if not isinstance(data, dict):
        return ""
    public = showcase.safe_url(data.get("public_url"))
    links = data.get("link_list") or []
    if not public or not links:
        return ""
    parts = [
        MARKER,
        f'<div class="share" style="{_SHARE_STYLE}">',
        f'  <span style="{_SHARE_TITLE_STYLE}">Поделиться</span>',
    ]
    for item in links:
        url = str(item.get("url") or "").strip()
        if not url.lower().startswith(("http://", "https://")):
            continue
        label = _e(item.get("label") or item.get("name"))
        parts.append(
            f'  <a href="{_e(url)}" rel="noopener" style="{_SHARE_LINK_STYLE}">{label}</a>'
        )
    parts.append(f'  <code style="{_SHARE_CODE_STYLE}">{_e(public)}</code>')
    parts.append("</div>")
    parts.append(MARKER_END)
    return "\n".join(parts)


def as_line(data: dict[str, Any] | None) -> str:
    """Короткая строка для CLI и отчёта: «адрес · площадки · HTTPS»."""
    if not isinstance(data, dict) or not data.get("public_url"):
        return "публичного адреса нет"
    names = ", ".join(PLATFORM_NAMES.get(n, n) for n in (data.get("links") or {}))
    scheme = "https" if data.get("https") else "http"
    return f"{data['public_url']} ({scheme}, {data.get('kind') or '?'}: {names})"
