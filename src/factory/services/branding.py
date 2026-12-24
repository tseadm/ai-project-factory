"""Бейдж «Сделано в AI Factory» в футере продукта (L61).

Петли A (`релиз → витрина → ремейк`, L59–L60) мало: витрина живёт на фабрике, а
сам продукт уезжает к людям **без подписи и без обратной ссылки**. У Lovable,
Base44 и Bolt.new на странице продукта стоит «сделано здесь» и кнопка «сделай
такой же» — каждый релиз работает рекламным носителем, и цена привлечения
падает до нуля.

Здесь — детерминированная вставка бейджа в страницу продукта перед деплоем:
подпись «Сделано в AI Factory», обратная ссылка на фабрику и «Хочу такой же» с
UTM-метками (`utm_source=<проект>`, `utm_medium=footer`, `utm_campaign=ai-factory`,
`utm_content=badge|remix`) — видно, какой релиз и какая ссылка привели человека.

Инварианты:

* ни LLM, ни сети — только HTML и разметка;
* адрес фабрики не выдумывается: без `FACTORY_PUBLIC_URL` остаётся подпись без
  ссылки (и это сказано в отчёте деплоя причиной `no_factory_url`);
* текст экранируется, идентификатор проекта проверяется регуляркой (L59), так
  что подставить в ссылку чужой путь или `javascript:` нельзя;
* вставка идемпотентна: повторный деплой не плодит блоки, а выключенный
  владельцем бейдж (`FACTORY_PRODUCT_BADGE=false`) снимается со страницы.
"""

from __future__ import annotations

import html
import re
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import quote, urlencode

from factory.services.showcase import MAX_LINK_CHARS, valid_project_id

BADGE = "Сделано в AI Factory"
MARKER_START = "<!-- ai-factory:badge -->"
MARKER_END = "<!-- /ai-factory:badge -->"
UTM_MEDIUM = "footer"
UTM_CAMPAIGN = "ai-factory"
# Подпись ссылки «Хочу такой же» — тот же текст, что на витрине /p/<id> (L59).
REMIX_LABEL = "Хочу такой же"

# Порядок тот же, что у деплоера (`Deployer._netlify_publish_dir`): бейдж ставится
# на ту страницу, которую реально отдаёт хостинг. `templates/index.html` —
# последний шанс для продукта с бэкендом (FastAPI/Flask отдаёт шаблон).
PAGE_CANDIDATES: tuple[str, ...] = (
    "index.html",
    "static/index.html",
    "public/index.html",
    "dist/index.html",
    "build/index.html",
    "templates/index.html",
)

BASE_URL_RE = re.compile(r"^https?://", re.IGNORECASE)

# Оформление инлайновое: стилей продукта фабрика не знает, а внешний CSS-файл
# мог бы не подключиться. Цвет наследуется от страницы — бейдж читается и на
# светлой, и на тёмной теме.
_STYLE_BOX = (
    "margin:40px auto 24px;padding-top:16px;border-top:1px solid rgba(128,128,128,.3);"
    "display:flex;gap:16px;flex-wrap:wrap;align-items:center;"
    "font-size:14px;line-height:1.4;color:inherit;opacity:.75"
)
_STYLE_LINK = "color:inherit;text-decoration:underline"


def _e(value: object) -> str:
    """Экранировать значение для HTML (в бейдж попадает идентификатор проекта)."""
    return html.escape(str(value or ""), quote=True)


def base_url(value: object) -> str:
    """Адрес фабрики для обратных ссылок: только http(s), без слэша на конце."""
    url = str(value or "").strip().rstrip("/")
    if not url or len(url) > MAX_LINK_CHARS or not BASE_URL_RE.match(url):
        return ""
    return url


def utm_params(project_id: str, content: str) -> dict[str, str]:
    """Метки UTM: какой релиз (`source`) и какая ссылка (`content`) дали переход."""
    return {
        "utm_source": str(project_id or ""),
        "utm_medium": UTM_MEDIUM,
        "utm_campaign": UTM_CAMPAIGN,
        "utm_content": content,
    }


def backlink(base: str, project_id: str, *, content: str = "badge") -> str:
    """Обратная ссылка на фабрику с UTM. Пусто, если адрес фабрики не задан."""
    root = base_url(base)
    if not root:
        return ""
    return f"{root}/?{urlencode(utm_params(project_id, content))}"


def remix_link(base: str, project_id: str) -> str:
    """Ссылка «Хочу такой же»: форма забега с предзаполненной идеей (L60) + UTM."""
    root = base_url(base)
    if not root:
        return ""
    pid = quote(str(project_id or ""), safe="")
    return f"{root}/?remix={pid}&{urlencode(utm_params(project_id, 'remix'))}"


def badge_html(project_id: str, factory_url: str = "") -> str:
    """HTML-блок бейджа: подпись, обратная ссылка и «Хочу такой же»."""
    root = base_url(factory_url)
    if root:
        href = backlink(root, project_id, content="badge")
        label = f'<a href="{_e(href)}" rel="noopener" style="{_STYLE_LINK}">{_e(BADGE)}</a>'
        links = [label]
        remix = remix_link(root, project_id)
        if remix:
            links.append(
                f'<a href="{_e(remix)}" rel="noopener" style="{_STYLE_LINK}">'
                f"{_e(REMIX_LABEL)}</a>"
            )
    else:
        # Адрес фабрики не задан — ссылку не выдумываем, остаётся подпись.
        links = [f"<span>{_e(BADGE)}</span>"]
    return "\n".join(
        [
            MARKER_START,
            f'<div style="{_STYLE_BOX}">',
            *links,
            "</div>",
            MARKER_END,
        ]
    )


def strip(page: str) -> str:
    """Снять ранее вставленный бейдж (владелец выключил подпись)."""
    text = str(page or "")
    start = text.find(MARKER_START)
    if start == -1:
        return text
    end = text.find(MARKER_END, start)
    if end == -1:
        return text
    end += len(MARKER_END)
    # Съедаем перевод строки, который вставка добавила после маркера.
    while end < len(text) and text[end] in "\r\n":
        end += 1
    return text[:start] + text[end:]


def insert(page: str, block: str) -> str:
    """Вставить блок перед `</body>` (идемпотентно: старая вставка снимается)."""
    cleaned = strip(page)
    index = cleaned.lower().rfind("</body>")
    if index == -1:
        return cleaned.rstrip("\n") + "\n" + block + "\n"
    return cleaned[:index] + block + "\n" + cleaned[index:]


def page_path(project_dir: Path | str) -> Path | None:
    """Страница продукта, которую отдаёт хостинг (первый существующий кандидат)."""
    root = Path(project_dir)
    for name in PAGE_CANDIDATES:
        candidate = root / name
        if candidate.is_file():
            return candidate
    return None


@dataclass(frozen=True)
class BadgeResult:
    """Что случилось с бейджем при подготовке проекта к деплою."""

    applied: bool = False
    page: str = ""
    linked: bool = False
    reason: str = ""

    def as_dict(self) -> dict:
        return {
            "applied": self.applied,
            "page": self.page,
            "linked": self.linked,
            "reason": self.reason,
        }

    def as_line(self) -> str:
        """Строка для отчёта и лога — без вранья про то, чего нет."""
        if self.reason == "disabled":
            return "бейдж выключен владельцем (FACTORY_PRODUCT_BADGE=false)"
        if self.reason == "no_page":
            return "бейдж не вставлен: у продукта нет HTML-страницы"
        if self.reason == "bad_id":
            return "бейдж не вставлен: недопустимый идентификатор проекта"
        if self.reason == "unreadable":
            return f"бейдж не вставлен: страница {self.page} не читается"
        if not self.applied:
            return f"бейдж не вставлен: {self.reason or 'неизвестная причина'}"
        if not self.linked:
            return (
                f"подпись «{BADGE}» в футере {self.page} без ссылки: "
                "не задан FACTORY_PUBLIC_URL"
            )
        return f"бейдж «{BADGE}» в футере {self.page}: ссылка на фабрику и «{REMIX_LABEL}» с UTM"


def apply(
    project_dir: Path | str,
    project_id: str,
    *,
    enabled: bool = True,
    factory_url: str = "",
) -> BadgeResult:
    """Поставить (или снять) бейдж в странице продукта перед деплоем.

    Идемпотентно: повторный вызов заменяет блок, а не добавляет второй. При
    `enabled=False` ранее вставленный бейдж снимается — владелец выключил
    подпись и передеплоил проект, и в свете не должно остаться старой ссылки.
    """
    root = Path(project_dir)
    page = page_path(root)
    if page is None:
        return BadgeResult(reason="no_page")
    rel = page.relative_to(root).as_posix()
    pid = str(project_id or "").strip()
    if not valid_project_id(pid):
        return BadgeResult(page=rel, reason="bad_id")
    try:
        text = page.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError):
        return BadgeResult(page=rel, reason="unreadable")
    if not enabled:
        updated = strip(text)
        if updated != text:
            _write(page, updated)
        return BadgeResult(page=rel, reason="disabled")
    root_url = base_url(factory_url)
    updated = insert(text, badge_html(pid, root_url))
    if updated != text:
        _write(page, updated)
    return BadgeResult(
        applied=True,
        page=rel,
        linked=bool(root_url),
        reason="" if root_url else "no_factory_url",
    )


def _write(page: Path, text: str) -> None:
    page.write_text(text, encoding="utf-8")
