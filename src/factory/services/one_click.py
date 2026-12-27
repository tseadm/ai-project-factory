"""Один клик (L98): всё включено — от одной фразы до ссылки, без инженерных слов.

L96 дал набросок за миллисекунды, L97 — настоящую IDE, но человек без
инженерии всё равно тонул в подробностях: какой эндпоинт звать, что уже
настроено, где ссылка, что он получит и что осталось сделать. L98 собирает
это в один ответ и одну страницу:

* **один вход** — `POST /api/oneclick` (или `factory oneclick`): по одной фразе
  человека фабрика отдаёт набросок (суть и выгоды), запускает сборку,
  показывает превью-черновик и отдаёт ссылки;
* **«что включено»** — `included()`: честный список возможностей, которые уже
  работают по умолчанию, и тех, что требуют токена администратора (публикация,
  красивый адрес). Включённое не выдумывается: нет токена — так и сказано;
* **панель «всё готово»** — `checklist()`: пять шагов человеческими словами
  (`sketch → draft → product → link → ide`), галочки «сделано», подсказка «что
  дальше», итоговая фраза и ссылки; и человеческая страница `/done/<id>`
  (`page()`), которая сама обновляется, пока идёт сборка;
* **обещание** — `plan()`: что человек получит, перечислено до нажатия.

Модуль ничего не отправляет и не публикует: он описывает состояние и отдаёт
ссылки. Дверь, которая остаётся человеку (публикация, свой домен), так и
названа — в панели и в подсказке.
"""

from __future__ import annotations

import html
import json
import logging
import re
import shutil
from pathlib import Path
from typing import Any

from factory.services import first_paint, quickstart, share
from factory.services import sketch as sk

logger = logging.getLogger("factory.one_click")

# Идентификатор проекта: та же регулярка, что у витрины и быстрого старта.
PROJECT_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,80}")

#: Маркер готовой страницы: по нему видно, что это панель фабрики, а не продукт.
MARKER = "<!-- ai-factory:oneclick -->"

#: Сколько секунд страница ждёт перед очередным обновлением (сборка идёт).
REFRESH_SECONDS = 10

#: Что человек получит — по-русски, без техножаргона.
PROMISE: tuple[tuple[str, str], ...] = (
    ("sketch", "Суть и выгоды — за секунды, простыми словами"),
    ("draft", "Страница-черновик откроется сразу, пока идёт сборка"),
    ("product", "Настоящий продукт: страницы, стили, тексты"),
    ("link", "Ссылка, которой можно поделиться с людьми"),
    ("ide", "IDE — если захочется поправить файл руками"),
)

#: Пять шагов пути: ключ, человеческое название, подсказка «что сделать».
STEPS: tuple[tuple[str, str, str], ...] = (
    (
        "sketch",
        "Суть и выгоды",
        "Напишите идею одной фразой — набросок появится за секунды.",
    ),
    (
        "draft",
        "Страница-черновик",
        "Черновик пишется сам, как только вы нажали «Один клик».",
    ),
    (
        "product",
        "Настоящий продукт",
        "Нажмите «Один клик»: фабрика сама напишет макет и код.",
    ),
    (
        "link",
        "Ссылка для людей",
        "Ссылка появится, когда продукт собран. Свой домен — в разделе «Домен».",
    ),
    (
        "ide",
        "IDE — правка руками",
        "IDE открывается, когда есть файлы продукта.",
    ),
)

DONE = "done"
TODO = "todo"

#: Как назвать адрес продукта человеческими словами.
_KIND_RU: dict[str, str] = {
    share.KIND_DOMAIN: "свой домен",
    share.KIND_LIVE: "живой деплой",
    share.KIND_PREVIEW: "превью фабрики",
    share.KIND_SHOWCASE: "витрина релиза",
    share.KIND_DRAFT: "черновик (делиться рано)",
}

#: Подписи шагов для короткой строки (CLI, логи).
_STEP_TITLE = {key: title for key, title, _ in STEPS}
_STEP_HINT = {key: hint for key, _, hint in STEPS}


# ------------------------------------------------------------------ слова

def _clip(text: Any, limit: int) -> str:
    """Одна строка не длиннее `limit` — чтобы ответ не расплывался."""
    line = " ".join(str(text or "").split())
    if len(line) <= limit:
        return line
    cut = line[:limit].rsplit(" ", 1)[0].rstrip(" ,;:—-")
    return (cut or line[:limit]) + "…"


def _step(key: str, state: str, note: str = "") -> dict[str, Any]:
    """Шаг пути: ключ, название по-русски, состояние и honest-заметка."""
    return {
        "key": key,
        "title": _STEP_TITLE.get(key, key),
        "state": state,
        "done": state == DONE,
        "note": _clip(note, 200),
        "hint": "" if state == DONE else _STEP_HINT.get(key, ""),
    }


# ------------------------------------------------------------------ план

def plan(idea: str) -> dict[str, Any]:
    """Что человек получит по своей фразе — до нажатия, за миллисекунды.

    Набросок здесь детерминированный (без сети и без модели): это обещание,
    которое фабрика уже держит в руках, а не реклама.
    """
    text = _clip(idea, 400)
    data: dict[str, Any] = {}
    if text:
        try:
            data = sk.draft_sketch(text).as_dict()
        except Exception:  # noqa: BLE001 — план важнее наброска
            logger.warning("Набросок плана не собран")
            data = {}
    return {
        "idea": text,
        "title": first_paint.headline(text) if text else "",
        "promise": [{"key": key, "title": title} for key, title in PROMISE],
        "steps": [key for key, _, _ in STEPS],
        "sketch": data,
    }


# ------------------------------------------------------- что включено

def included(settings: Any = None) -> list[dict[str, Any]]:
    """Что работает по умолчанию, а что требует токена администратора.

    Честность важнее полноты: если токена хостинга нет, пункт «публикация»
    выключен и в заметке написано, что делать. Выдуманного «всё готово»
    здесь не бывает.
    """
    has_git = bool(shutil.which("git"))
    backend = str(getattr(settings, "llm_backend", "mock") or "mock")
    real_model = backend == "real"
    token = bool(quickstart.has_hosting_token(settings)) if settings is not None else False
    public = str(getattr(settings, "public_url", "") or "").strip()
    items: list[dict[str, Any]] = []
    items.append({
        "key": "sketch",
        "title": "Набросок: суть и выгоды за секунды",
        "on": True,
        "note": "Считается без модели и без сети — ответ в миллисекундах.",
    })
    items.append({
        "key": "draft",
        "title": "Страница-черновик превью",
        "on": True,
        "note": "Пишется сразу при нажатии «Один клик», пока идёт сборка.",
    })
    items.append({
        "key": "ide",
        "title": "IDE: дерево файлов, правка, проверки, git",
        "on": True,
        "note": "Включена всегда: /ide/<проект>. Git в системе: "
                + ("есть" if has_git else "не найден"),
    })
    items.append({
        "key": "llm",
        "title": "Модель уточняет набросок",
        "on": real_model,
        "note": (
            "Модель подключена: набросок становится точнее."
            if real_model
            else "Демо-режим (FACTORY_LLM_BACKEND=mock): набросок без модели."
        ),
    })
    items.append({
        "key": "publish",
        "title": "Публикация в интернет",
        "on": token,
        "note": (
            "Токен хостинга есть — продукт уходит в свет сам."
            if token
            else "Токена хостинга нет: публикуете сами или просите администратора."
        ),
    })
    items.append({
        "key": "share",
        "title": "Красивая ссылка и кнопки «поделиться»",
        "on": bool(public),
        "note": (
            "Адрес фабрики задан — ссылкой можно делиться."
            if public
            else "FACTORY_PUBLIC_URL не задан: ссылка будет локальной."
        ),
    })
    return items


# ------------------------------------------------------------ проверка

def _idea_for(workdir_root: Path | str, project_id: str) -> str:
    """Идея продукта: из черновика, иначе из `pitch.json` (пусто — не знаем)."""
    idea = first_paint.idea_of(workdir_root, project_id)
    if idea:
        return idea
    path = Path(workdir_root) / project_id / "pitch.json"
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return ""
    if not isinstance(data, dict):
        return ""
    name = str(data.get("product_name") or "").strip()
    line = str(data.get("one_liner") or "").strip()
    return " ".join(f"{name}. {line}".split()).strip(" .")


def _summary(
    *, ready: bool, product: bool, draft: bool, where: dict[str, str], todo: int,
) -> str:
    """Итоговая фраза человеческими словами: что уже есть и что осталось."""
    if ready:
        return (
            "Всё готово: продукт собран, ссылка есть — "
            f"{where['url']}. Осталось рассказать о нём людям."
        )
    if product:
        return (
            "Продукт собран. Публичной ссылки пока нет: привяжите свой домен "
            "или задайте адрес фабрики (FACTORY_PUBLIC_URL)."
        )
    if draft:
        return (
            "Сборка идёт: по адресу превью уже открыт черновик с сутью и "
            "выгодами — он сам обновится, когда появится продукт."
        )
    return (
        "Пока ничего не собрано. Напишите идею одной фразой и нажмите "
        "«Один клик» — остальное фабрика сделает сама."
        + (f" Шагов до конца: {todo}." if todo else "")
    )


def checklist(
    workdir_root: Path | str,
    project_id: str,
    *,
    idea: str = "",
    base_url: str = "",
    custom_url: str = "",
    live_url: str = "",
    card: Any = None,
) -> dict[str, Any]:
    """Панель «всё включено»: пять шагов, ссылки, итог и процент (L98).

    Только локальные факты и уже существующие сервисы: что лежит на диске,
    куда ведёт превью, есть ли публичный адрес. Ни сети, ни LLM, ни выдумок.
    """
    pid = str(project_id or "").strip()
    if not PROJECT_ID.fullmatch(pid):
        note = "Проект не найден: имя проекта — из латинских букв, цифр и знаков «._-»."
        return {
            "project_id": pid,
            "error": note,
            "steps": [],
            "done": [],
            "todo": [],
            "links": {},
            "sketch": {},
            "percent": 0,
            "ready": False,
            "summary": note,
        }
    view = quickstart.preview_view(workdir_root, pid)
    product = view["kind"] == "product"
    draft = view["kind"] == "draft"
    word_idea = _clip(idea, 400) or _idea_for(workdir_root, pid)
    data = first_paint.sketch_of_draft(workdir_root, pid)
    if not data and word_idea:
        try:
            data = sk.draft_sketch(word_idea).as_dict()
        except Exception:  # noqa: BLE001 — панель важнее наброска
            logger.warning("Набросок панели не собран: %s", pid)
            data = {}

    steps: list[dict[str, Any]] = []
    if data:
        essence = _clip(data.get("essence") or "", 120)
        steps.append(_step("sketch", DONE, essence))
    else:
        steps.append(_step("sketch", TODO))
    if draft:
        steps.append(_step("draft", DONE, "открыт по адресу превью"))
    elif product:
        steps.append(_step("draft", DONE, "черновик снят: продукт уже собран"))
    else:
        steps.append(_step("draft", TODO))
    steps.append(_step(
        "product", DONE if product else TODO,
        f"готов: {view['entry']}" if product else "",
    ))
    where = share.address(
        workdir_root, pid, base_url=base_url, live_url=live_url, card=card,
        custom_url=custom_url,
    )
    link_ready = bool(where["url"]) and where["kind"] != share.KIND_DRAFT
    steps.append(_step(
        "link", DONE if link_ready else TODO,
        _clip(f"{_KIND_RU.get(where['kind'], where['kind'])}: {where['url']}", 160)
        if link_ready else "",
    ))
    files = _product_files(workdir_root, pid)
    steps.append(_step(
        "ide", DONE if files else TODO,
        f"файлов продукта: {files}" if files else "",
    ))
    done = [s for s in steps if s["done"]]
    todo = [s for s in steps if not s["done"]]
    percent = int(round(100 * len(done) / len(steps))) if steps else 0
    ready = product and link_ready
    links = {
        "preview": quickstart.preview_url(pid),
        "ide": f"/ide/{pid}",
        "done": f"/done/{pid}",
        "public": where["url"],
        "share": share.share_data(
            workdir_root, pid, base_url=base_url, live_url=live_url, card=card,
            custom_url=custom_url,
        ) or {},
    }
    return {
        "project_id": pid,
        "error": "",
        "steps": steps,
        "done": [s["key"] for s in done],
        "todo": [s["key"] for s in todo],
        "links": links,
        "sketch": data,
        "idea": word_idea,
        "percent": percent,
        "ready": ready,
        "summary": _summary(
            ready=ready, product=product, draft=draft, where=where,
            todo=len(todo),
        ),
    }


def _product_files(workdir_root: Path | str, project_id: str) -> int:
    """Сколько файлов продукта можно править в IDE (0 — править нечего)."""
    try:
        from factory.services import ide as ide_service

        tree = ide_service.tree(workdir_root, project_id)
    except Exception:  # noqa: BLE001 — панель не должна падать из-за дерева
        return 0
    count = tree.get("count")
    return int(count) if isinstance(count, int) and count > 0 else 0


def as_line(panel: dict[str, Any]) -> str:
    """Панель одной строкой — для CLI и логов: «сделано 3 из 5; далее: …»."""
    steps = panel.get("steps") or []
    if not steps:
        return _clip(panel.get("error") or "панели нет", 200)
    done = len(panel.get("done") or [])
    left = ", ".join(panel.get("todo") or []) or "ничего"
    return f"сделано {done} из {len(steps)}; осталось: {left}"


# ------------------------------------------------------------- страница

_PAGE_TITLE = "Ваш продукт"
_PAGE_STYLE = (
    "*{box-sizing:border-box}"
    "body{margin:0;font-family:system-ui,-apple-system,'Segoe UI',Roboto,sans-serif;"
    "background:#0b0f14;color:#e6edf3;line-height:1.55}"
    "main{max-width:760px;margin:0 auto;padding:40px 20px 64px}"
    ".kicker{color:#7cc4ff;font-size:13px;letter-spacing:.14em;text-transform:uppercase;"
    "margin:0 0 6px}"
    "h1{font-size:30px;line-height:1.2;margin:0 0 12px}"
    "h2{font-size:16px;margin:32px 0 12px;color:#c4d0de}"
    ".lead{margin:0 0 14px;color:#c4d0de;font-size:16px}"
    ".bar{height:8px;border-radius:99px;background:#16202c;overflow:hidden;margin:0 0 26px}"
    ".bar span{display:block;height:100%;background:linear-gradient(90deg,#4c7dff,#7cc4ff)}"
    "ol.steps{list-style:none;margin:0;padding:0;display:grid;gap:10px}"
    "ol.steps li{padding:12px 14px;border-radius:12px;background:#121821;"
    "border:1px solid #1f2937;display:grid;grid-template-columns:26px 1fr;gap:10px}"
    "ol.steps li.done{border-color:#1f5136}"
    ".mark{font-weight:700}"
    "li.done .mark{color:#4ade80}"
    "li.todo .mark{color:#f0b429}"
    ".note{display:block;color:#9aa7b8;font-size:14px}"
    ".hint{display:block;color:#7cc4ff;font-size:14px;margin-top:4px}"
    ".links{display:flex;flex-wrap:wrap;gap:10px;margin-top:16px}"
    ".links a{padding:9px 14px;border-radius:10px;background:#16233a;color:#7cc4ff;"
    "text-decoration:none;font-size:14px}"
    "ul.on{list-style:none;margin:0;padding:0;display:grid;gap:8px}"
    "ul.on li{padding:10px 12px;border-radius:10px;background:#0f1620;"
    "border:1px solid #1b2532;font-size:14px;color:#c4d0de}"
    "ul.on li.no{color:#8b98a8;border-style:dashed}"
    ".off{color:#f0b429;font-weight:600}"
    "footer{margin-top:34px;color:#7d8b9c;font-size:13px}"
)


def _page_links(panel: dict[str, Any]) -> str:
    """Кнопки-ссылки панели: превью, IDE и готовый адрес «поделиться»."""
    links = panel.get("links") or {}
    rows: list[tuple[str, str]] = []
    if links.get("preview"):
        rows.append(("Открыть превью", str(links["preview"])))
    if links.get("ide"):
        rows.append(("Открыть IDE", str(links["ide"])))
    public = str(links.get("public") or "")
    if public:
        rows.append(("Ссылка для людей", public))
    if not rows:
        return ""
    items = "".join(
        f'<a href="{html.escape(url)}" rel="noopener">{html.escape(label)}</a>'
        for label, url in rows
    )
    return f'<div class="links">{items}</div>'


def _page_steps(panel: dict[str, Any]) -> str:
    """Пять шагов по-русски: галочка или стрелка, заметка и подсказка."""
    rows: list[str] = []
    for step in panel.get("steps") or []:
        if not isinstance(step, dict):
            continue
        done = bool(step.get("done"))
        cls = "done" if done else "todo"
        mark = "✓" if done else "→"
        note = str(step.get("note") or "")
        hint = str(step.get("hint") or "")
        rows.append(
            f'<li class="{cls}"><span class="mark">{mark}</span><span>'
            f'{html.escape(str(step.get("title") or ""))}'
            f'<span class="note">{html.escape(note)}</span>'
            + (f'<span class="hint">{html.escape(hint)}</span>' if hint else "")
            + "</span></li>"
        )
    return '<ol class="steps">' + "".join(rows) + "</ol>" if rows else ""


def _page_included(items: list[dict[str, Any]]) -> str:
    """Блок «что включено»: работает — плюс, не настроено — честный прочерк."""
    if not items:
        return ""
    rows: list[str] = []
    for item in items:
        on = bool(item.get("on"))
        cls = "" if on else ' class="no"'
        mark = "✓" if on else "—"
        note = str(item.get("note") or "")
        rows.append(
            f"<li{cls}><b>{mark} {html.escape(str(item.get('title') or ''))}</b>"
            f'<span class="note">{html.escape(note)}</span></li>'
        )
    return '<h2>Что включено</h2><ul class="on">' + "".join(rows) + "</ul>"


def page(
    workdir_root: Path | str,
    project_id: str,
    *,
    idea: str = "",
    settings: Any = None,
    base_url: str = "",
    custom_url: str = "",
    live_url: str = "",
    card: Any = None,
    refresh: bool = True,
) -> str:
    """Человеческая страница «всё готово» (L98) — без скриптов и без жаргона.

    Пока продукт собирается, страница сама обновляется (`refresh`), чтобы
    человеку не нужно было ничего нажимать. Галочки и подсказки — из
    `checklist`, «что включено» — из `included`.
    """
    panel = checklist(
        workdir_root, project_id, idea=idea, base_url=base_url,
        custom_url=custom_url, live_url=live_url, card=card,
    )
    title = _clip(panel.get("idea") or _PAGE_TITLE, 90) or _PAGE_TITLE
    percent = max(0, min(100, int(panel.get("percent") or 0)))
    meta = (
        f'<meta http-equiv="refresh" content="{REFRESH_SECONDS}">' if refresh else ""
    )
    body = [
        MARKER,
        '<main>',
        '<p class="kicker">Один клик</p>',
        f"<h1>{html.escape(title)}</h1>",
        f'<p class="lead">{html.escape(str(panel.get("summary") or ""))}</p>',
        f'<p class="bar"><span style="width:{percent}%"></span></p>',
        _page_steps(panel),
        _page_links(panel),
        _page_included(included(settings)),
        "<footer>Страница обновляется сама. Всё, что здесь написано, взято из "
        "вашей же фабрики — без выдуманных адресов и галочек.</footer>",
        "</main>",
    ]
    return (
        "<!DOCTYPE html>\n"
        f'<html lang="ru">\n<head>\n<meta charset="utf-8">\n'
        '<meta name="viewport" content="width=device-width, initial-scale=1">\n'
        '<meta name="robots" content="noindex">\n'
        f"{meta}\n"
        f"<title>{html.escape(title)}</title>\n"
        f"<style>{_PAGE_STYLE}</style>\n</head>\n<body>\n"
        + "\n".join(part for part in body if part)
        + "\n</body>\n</html>"
    )
