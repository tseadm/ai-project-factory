"""Первый пиксель (L86): продукт виден за секунды, а не через минуты забега.

Быстрый старт (`POST /api/quickstart`, L69) отдаёт адрес превью сразу, но сам
адрес до L86 отвечал честной страницей «ещё не собрано»: пока граф идёт от
идеи до макета и кода, смотреть было нечего. Владелец нажал «собрать» и видел
тишину — самый дорогой момент воронки.

Здесь появляется **черновик превью**: по словам идеи детерминированно (без
LLM, без сети, за миллисекунды) собирается страница-обещание — заголовок из
идеи, сама идея, лестница шагов сборки и бейдж «черновик». Показывается она по
тому же адресу `/preview/<id>/`, а когда настоящий продукт собран — уступает
ему место: `preview_entry` (L69) всегда главнее черновика.

Три правила, без которых «быстрый эффект» стал бы обманом:

* **черновик не лежит в каталоге продукта.** Проверки (верификатор, L80/L81,
  L83, L85) сканируют страницы продукта — черновик со своими id и стилями дал
  бы ложные замечания, а деплой увёз бы его в свет. Поэтому файл живёт в
  `first_paints/` рядом с `projects/`, а не внутри;
* **черновик помечен.** В странице стоит `meta name="generator"` с меткой
  `factory:first-paint` и `noindex`; `is_draft` отличает его от настоящего
  продукта, а не полагается на имя файла;
* **черновик не вечен.** Если продукт так и не собрался, через
  `STALE_SECONDS` (30 минут) черновик перестаёт отдаваться — вместо вечного
  «сейчас обновится» владелец получает честное «ещё не собрано» с советом
  заглянуть в поток на дашборде.

Замер честный: секунды от нажатия «собрать» до готового черновика пишутся в
журнал продуктовых метрик отдельным видом события `first_paint` (L73, L86) —
рядом с TTFV, а не вместо него. TTFV по-прежнему считает время до настоящего
продукта.
"""

from __future__ import annotations

import html
import logging
import re
import time
from pathlib import Path
from typing import Any

logger = logging.getLogger("factory.first_paint")

# Каталог черновиков: рядом с `projects/` (общий родитель workdir_root), а не
# внутри каталога продукта — см. правило «черновик не лежит в каталоге продукта».
DRAFT_DIR = "first_paints"
DRAFT_SUFFIX = ".html"

# Метка черновика в `meta name="generator"`: по ней `is_draft` отличает
# страницу-обещание от настоящего продукта модели.
DRAFT_MARK = "factory:first-paint"

# Как часто страница-черновик переспрашивает сервер: настоящий продукт
# появляется по тому же адресу, и черновик сам уступает ему место.
REFRESH_SECONDS = 5

# Сколько черновик считается обещанием: дальше это уже заглушка, а не «вот-вот».
STALE_SECONDS = 30 * 60

# Заголовок из идеи: первая фраза, но не длиннее строки.
TITLE_LIMIT = 70
DEFAULT_TITLE = "Новый продукт"

# Тот же идентификатор проекта, что допускает API (`qs-5e19fb9f`, `real-13`).
PROJECT_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,80}")

# Первая фраза идеи: точка, восклицательный, вопрос (в том числе китайские) —
# владелец пишет и по-русски, и по-английски, и по-китайски.
_SENTENCE_END = re.compile(r"[.!?。！？\n]")


def draft_dir(workdir_root: Path | str) -> Path:
    """Каталог черновиков: `first_paints/` рядом с `projects/`."""
    return Path(workdir_root).parent / DRAFT_DIR


def draft_path(workdir_root: Path | str, project_id: str) -> Path | None:
    """Файл черновика для проекта; `None` — идентификатор небезопасен.

    Fail-closed: `..`, слэши, пробелы и пустой id отвергаются до любого
    обращения к диску — черновик не должен стать способом записать файл куда
    угодно по имени потока из запроса.
    """
    if not PROJECT_ID.fullmatch(project_id or ""):
        return None
    return draft_dir(workdir_root) / f"{project_id}{DRAFT_SUFFIX}"


def headline(idea: str) -> str:
    """Заголовок черновика из слов идеи: первая фраза, обрезанная по словам."""
    text = " ".join((idea or "").split())
    if not text:
        return DEFAULT_TITLE
    first = _SENTENCE_END.split(text, maxsplit=1)[0].strip() or text
    if len(first) <= TITLE_LIMIT:
        return first
    cut = first[:TITLE_LIMIT].rsplit(" ", 1)[0].rstrip(" ,;:—-")
    return (cut or first[:TITLE_LIMIT]) + "…"


def is_draft(text: str) -> bool:
    """Это черновик-обещание фабрики, а не страница продукта."""
    return DRAFT_MARK in (text or "")


def read_draft(
    workdir_root: Path | str,
    project_id: str,
    *,
    max_age: float | None = STALE_SECONDS,
) -> str:
    """Текст черновика или пустая строка: нет файла, устарел, не читается.

    Никогда не бросает: превью не должно ломаться из-за черновика. `max_age`
    — сколько секунд черновик ещё считается обещанием (по времени записи).
    """
    path = draft_path(workdir_root, project_id)
    if path is None or not path.is_file():
        return ""
    if max_age is not None:
        try:
            age = time.time() - path.stat().st_mtime
        except OSError:
            return ""
        if age > max_age:
            return ""
    try:
        return path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError):
        return ""


def has_draft(workdir_root: Path | str, project_id: str) -> bool:
    """Есть ли что показать по адресу превью, пока продукт не собран."""
    return bool(read_draft(workdir_root, project_id))


def write_draft(workdir_root: Path | str, project_id: str, idea: str) -> Path | None:
    """Записать черновик превью. `None` — не записалось (не ломает забег)."""
    path = draft_path(workdir_root, project_id)
    if path is None:
        return None
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(draft_html(idea, project_id), encoding="utf-8")
    except OSError as exc:
        logger.warning("Черновик первого пикселя не записан (%s): %s", project_id, exc)
        return None
    logger.info("Первый пиксель %s: черновик превью записан", project_id)
    return path


def retire_draft(workdir_root: Path | str, project_id: str) -> bool:
    """Снять черновик: настоящий продукт собран, обещание исполнено."""
    path = draft_path(workdir_root, project_id)
    if path is None or not path.is_file():
        return False
    try:
        path.unlink()
    except OSError as exc:
        logger.warning("Черновик первого пикселя не снят (%s): %s", project_id, exc)
        return False
    logger.info("Первый пиксель %s: черновик снят — продукт собран", project_id)
    return True


# ------------------------------------------------------------------- страница

_DRAFT_CSS = """\
:root { color-scheme: light dark; }
* { box-sizing: border-box; }
body { margin: 0; font: 16px/1.5 system-ui, -apple-system, "Segoe UI", sans-serif;
  background: #f6f8fb; color: #131820; }
.bar { display: flex; gap: 10px; align-items: center; background: #0f172a;
  color: #e6edf7; padding: 10px 16px; font-size: 14px; }
.bar b { flex: 0 0 auto; }
.dot { width: 9px; height: 9px; border-radius: 50%; background: #7aa7ff; flex: 0 0 auto;
  animation: pulse 1.4s ease-in-out infinite; }
@keyframes pulse { 0%, 100% { opacity: 1; } 50% { opacity: 0.35; } }
main { max-width: 720px; margin: 0 auto; padding: 40px 20px 64px; }
.kicker { margin: 0 0 8px; font-size: 12px; letter-spacing: 0.08em;
  text-transform: uppercase; color: #5b6675; }
h1 { margin: 0 0 16px; font-size: clamp(24px, 6vw, 40px); line-height: 1.15; }
.lead { margin: 0 0 32px; font-size: 18px; color: #33404f; }
.steps { display: grid; gap: 10px; margin: 0 0 32px; padding: 0; list-style: none;
  counter-reset: step; }
.steps li { display: flex; gap: 12px; align-items: center; padding: 12px 14px;
  background: #fff; border: 1px solid #dfe5ee; border-radius: 12px; counter-increment: step; }
.steps li::before { content: counter(step); display: grid; place-items: center;
  flex: 0 0 auto; width: 28px; height: 28px; border-radius: 50%; background: #e8eef8;
  color: #33404f; font-size: 13px; }
.steps li.done { color: #0a7f4b; border-color: #bfe6d1; }
.steps li.done::before { content: "✓"; background: #d8f3e3; }
.steps li.now { border-color: #7aa7ff; font-weight: 600;
  box-shadow: 0 0 0 3px rgba(122, 167, 255, 0.15); }
.hint { margin: 0; font-size: 14px; color: #5b6675; }
code { padding: 1px 6px; border-radius: 6px; background: #eef2f8; font-size: 13px;
  font-family: ui-monospace, SFMono-Regular, Menlo, monospace; }
@media (max-width: 480px) { main { padding: 28px 16px 48px; } }
@media (prefers-color-scheme: dark) {
  body { background: #0d1117; color: #e6edf7; }
  .kicker, .lead, .hint { color: #9aa7b8; }
  .steps li { background: #161b22; border-color: #2a323d; }
  .steps li.done { color: #4ade80; border-color: #1f4d33; }
  .steps li.done::before { background: #14331f; }
  .steps li.now { border-color: #4c7dff; }
  code { background: #1c2430; }
}
"""

# Шаги сборки: черновик показывает лестницу, а не пустое место. Первый шаг
# уже случился (идея принята), второй идёт.
_DRAFT_STEPS = (
    ("done", "Идея принята — доверенный профиль решил идею и траты этого забега"),
    ("now", "Макет и код: фабрика пишет настоящие страницы"),
    ("", "Проверка: тесты, связность, мобильный экран"),
    ("", "Продукт в свете: деплой и витрина"),
)


def draft_html(idea: str, project_id: str) -> str:
    """Страница-обещание: слова идеи, лестница шагов и честный бейдж «черновик»."""
    text = " ".join((idea or "").split())
    title = html.escape(headline(text))
    lead = html.escape(text or "Идея отправлена в работу.")
    pid = html.escape(str(project_id or ""))
    steps = "".join(
        f'<li class="{cls}">{html.escape(label)}</li>' if cls
        else f"<li>{html.escape(label)}</li>"
        for cls, label in _DRAFT_STEPS
    )
    return (
        "<!DOCTYPE html>\n"
        '<html lang="ru">\n<head>\n'
        '<meta charset="utf-8">\n'
        '<meta name="viewport" content="width=device-width, initial-scale=1">\n'
        f'<meta name="generator" content="{DRAFT_MARK}">\n'
        '<meta name="robots" content="noindex">\n'
        f'<meta http-equiv="refresh" content="{REFRESH_SECONDS}">\n'
        f"<title>{title} — черновик</title>\n"
        f"<style>\n{_DRAFT_CSS}</style>\n"
        "</head>\n<body>\n"
        '<header class="bar"><span class="dot" aria-hidden="true"></span>'
        "<span><b>Черновик.</b> Настоящая версия ещё собирается — страница "
        "обновится сама, как только продукт появится.</span></header>\n"
        "<main>\n"
        '<p class="kicker">Идея в работе</p>\n'
        f"<h1>{title}</h1>\n"
        f'<p class="lead">{lead}</p>\n'
        f'<ol class="steps">{steps}</ol>\n'
        '<p class="hint">Проект <code>'
        f"{pid}</code> — шаги сборки видны в потоке на дашборде.</p>\n"
        "</main>\n</body>\n</html>\n"
    )


def as_dict(workdir_root: Path | str, project_id: str) -> dict[str, Any]:
    """Короткая сводка для API и логов: есть ли черновик и где он лежит."""
    path = draft_path(workdir_root, project_id)
    fresh = has_draft(workdir_root, project_id)
    return {
        "draft": fresh,
        "path": str(path) if path is not None else "",
        "stale_s": STALE_SECONDS,
        "refresh_s": REFRESH_SECONDS,
    }
