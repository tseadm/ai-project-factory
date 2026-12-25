"""Реальные внешние проверки продукта (L53).

Проектный CI (`project_check.py`) — статический: синтаксис, ruff, тесты, node.
Зелёный CI значит «код разбирается и юнит-тесты проходят», а не «продукт
поднимается». Живые прогоны показали четыре класса дефектов, которых он не видит:

  * зависимости не ставятся с нуля — `npm ci` падает на расхождении
    `package.json` и `package-lock.json`, и это выясняется только на деплое;
  * `Dockerfile` не собирается — `docker build` падает на отсутствующем файле
    или неверной инструкции, а хостинг отвечает 500 уже после публикации;
  * инициализация схемы не идемпотентна — второй запуск `init_db()` падает на
    «table already exists»: продукт поднимается один раз и ломается на рестарте;
  * страница падает в браузере (`TypeError` в консоли) — юнит-тесты этого не
    видят, а пользователь видит белый экран.

Каждая проверка честно говорит «не запускалась» (`ran=False`), если нет повода
или инструмента: npm/docker/playwright — внешние программы, и их отсутствие не
вина сгенерированного кода. Сеть тоже не вина кода: оффлайн-падение `npm ci`
не блокирует продукт, а помечается как непроверенное.

Проверки идут в копии проекта (для инициализации схемы) и ничего не пишут в
рабочую копию: вердикт не должен зависеть от предыдущего прогона.
"""

from __future__ import annotations

import ast
import importlib.util
import json
import logging
import shutil
import subprocess
import sys
import tempfile
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path

from factory.services.test_spec import shell_env

logger = logging.getLogger("factory.external_checks")

NPM_CI = "npm_ci"
DOCKER_BUILD = "docker_build"
IDEMPOTENT_INIT = "idempotent_init"
PLAYWRIGHT_PAGE = "playwright_page"

NPM_CI_TIMEOUT = 240.0
DOCKER_BUILD_TIMEOUT = 300.0
INIT_TIMEOUT = 120.0
PLAYWRIGHT_TIMEOUT = 90.0

# Функции инициализации схемы: так их называют сгенерированные приложения
# (real-11: `app/db.py: init_db()`), других соглашений фабрика не требует.
INIT_NAMES = (
    "init_db",
    "init_database",
    "create_tables",
    "init_schema",
    "ensure_schema",
)
PAGE_CANDIDATES = (
    "index.html",
    "static/index.html",
    "public/index.html",
    "web/index.html",
)

SKIP_DIRS = frozenset({
    ".git", ".hg", ".svn", ".venv", "venv", "env", "node_modules",
    "__pycache__", ".pytest_cache", ".mypy_cache", ".ruff_cache",
    "dist", "build", ".next", "coverage", ".expo", "site-packages",
})
# В копию для проверки схемы не тянем мусор и следы прошлых прогонов.
COPY_IGNORE = (
    ".git", "node_modules", "__pycache__", ".venv", "venv", "dist", "build",
    ".expo", "coverage", "*.pyc", "*.pyo", "*.db", "*.sqlite3", "*.db-wal",
    "*.db-shm",
)
# `npm ci` за прокси/оффлайн падает не из-за кода: это окружение.
NETWORK_MARKERS = (
    "enotfound", "eai_again", "etimedout", "econnreset", "network ",
    "getaddrinfo", "proxy", "offline",
)

# Телефонный экран для замера (L85): iPhone 12/13/14 — 390×844.
NARROW_VIEWPORT = (390, 844)

_PAGE_PROBE = r"""
import json
import sys

from playwright.sync_api import sync_playwright

url = sys.argv[1]
console: list[str] = []
errors: list[str] = []
narrow_scroll = 0
narrow_width = 0
with sync_playwright() as p:
    browser = p.chromium.launch()
    page = browser.new_page()
    page.on("console", lambda m: console.append(m.text) if m.type == "error" else None)
    page.on("pageerror", lambda e: errors.append(str(e)))
    page.goto(url, wait_until="load", timeout=30000)
    page.wait_for_timeout(500)
    try:
        text = (page.inner_text("body") or "").strip()
    except Exception:
        text = ""
    try:
        narrow = browser.new_page(viewport={"width": 390, "height": 844})
        narrow.goto(url, wait_until="load", timeout=30000)
        narrow.wait_for_timeout(300)
        narrow_scroll = int(narrow.evaluate("() => document.documentElement.scrollWidth"))
        narrow_width = int(narrow.evaluate("() => window.innerWidth"))
    except Exception:
        pass
    browser.close()
print("__PROBE__" + json.dumps(
    {"console": console, "errors": errors, "text_len": len(text),
     "narrow_scroll": narrow_scroll, "narrow_width": narrow_width}
))
"""


@dataclass(frozen=True)
class ExternalCheckResult:
    """Итог одной внешней проверки. `ran=False` — проверка не запускалась.

    `required=True` (L80) — проверка обязательна для этого продукта: её
    отсутствие не «неприменимо», а непроверенный продукт. У веб-продукта со
    стартовой страницей обязательна браузерная проверка: иначе белый экран и
    мёртвые кнопки уезжают в свет с зелёным вердиктом.
    """

    name: str
    ok: bool = True
    ran: bool = False
    command: str = ""
    detail: str = ""
    required: bool = False


def _tail(text: str, limit: int = 1200) -> str:
    return (text or "").strip()[-limit:]


def _which(name: str) -> str | None:
    return shutil.which(name)


def _run(args: list[str], cwd: Path, timeout: float) -> tuple[int, str]:
    """Запустить внешнюю программу; -1 означает «не запустилась/таймаут»."""
    try:
        proc = subprocess.run(
            args, cwd=cwd, env=shell_env(), capture_output=True, text=True,
            timeout=timeout,
        )
    except subprocess.TimeoutExpired as exc:
        return -1, f"таймаут {int(timeout)} с: {exc}"
    except OSError as exc:
        return -1, f"команда не запустилась: {exc}"
    return proc.returncode, (proc.stdout or "") + (proc.stderr or "")


def _looks_offline(text: str) -> bool:
    low = (text or "").lower()
    return any(marker in low for marker in NETWORK_MARKERS)


# --------------------------------------------------------------- обнаружение


def _python_files(workdir: Path, limit: int = 400) -> list[Path]:
    out: list[Path] = []
    try:
        for path in sorted(workdir.rglob("*.py")):
            if any(part in SKIP_DIRS for part in path.parts):
                continue
            out.append(path)
            if len(out) >= limit:
                break
    except OSError:
        return out
    return out


def _module_dotted(path: Path, workdir: Path) -> str:
    rel = path.relative_to(workdir)
    parts = list(rel.with_suffix("").parts)
    if parts and parts[0] == "src" and len(parts) > 1:
        parts = parts[1:]
    if parts and parts[-1] == "__init__":
        parts = parts[:-1]
    return ".".join(parts)


def init_entrypoints(workdir: Path | str) -> list[tuple[str, str]]:
    """`(модуль, функция)` инициализации схемы в проекте (по AST, без импорта)."""
    wd = Path(workdir)
    if not wd.is_dir():
        return []
    found: list[tuple[str, str]] = []
    for path in _python_files(wd):
        if path.name == "__init__.py":
            continue
        try:
            tree = ast.parse(path.read_text(encoding="utf-8"))
        except (OSError, UnicodeDecodeError, SyntaxError):
            continue
        for node in tree.body:
            if not isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef):
                continue
            if node.name in INIT_NAMES:
                found.append((_module_dotted(path, wd), node.name))
    return found


def page_entry(workdir: Path | str) -> Path | None:
    """Стартовая страница продукта — то, что открывает браузер пользователя."""
    wd = Path(workdir)
    for rel in PAGE_CANDIDATES:
        path = wd / rel
        if path.is_file():
            return path
    return None


def detect_external(workdir: Path | str) -> list[str]:
    """Какие внешние проверки применимы к этому проекту (порядок = порядок)."""
    wd = Path(workdir)
    if not wd.is_dir():
        return []
    kinds: list[str] = []
    if (wd / "package.json").is_file() and (wd / "package-lock.json").is_file():
        kinds.append(NPM_CI)
    if (wd / "Dockerfile").is_file():
        kinds.append(DOCKER_BUILD)
    if init_entrypoints(wd):
        kinds.append(IDEMPOTENT_INIT)
    if page_entry(wd) is not None:
        kinds.append(PLAYWRIGHT_PAGE)
    return kinds


# ------------------------------------------------------------------- проверки


def check_npm_ci(workdir: Path, timeout: float = NPM_CI_TIMEOUT) -> ExternalCheckResult:
    """`npm ci` с нуля: ставятся ли зависимости проекта по его же lock-файлу."""
    wd = Path(workdir)
    npm = _which("npm")
    if not npm:
        return ExternalCheckResult(
            NPM_CI, detail="npm не найден в PATH — установка зависимостей не проверялась",
        )
    command = "npm ci --no-audit --no-fund"
    rc, out = _run([npm, "ci", "--no-audit", "--no-fund"], wd, timeout)
    if rc == 0:
        return ExternalCheckResult(
            NPM_CI, ok=True, ran=True, command=command, detail="зависимости встали с нуля",
        )
    if rc == -1:
        return ExternalCheckResult(
            NPM_CI, ok=True, ran=False, command=command, detail=_tail(out),
        )
    if _looks_offline(out):
        return ExternalCheckResult(
            NPM_CI, ok=True, ran=False, command=command,
            detail=f"сеть недоступна — установка не проверена\n{_tail(out)}",
        )
    return ExternalCheckResult(
        NPM_CI, ok=False, ran=True, command=command, detail=_tail(out),
    )


def check_docker_build(workdir: Path, timeout: float = DOCKER_BUILD_TIMEOUT) -> ExternalCheckResult:
    """`docker build` продукта: соберётся ли образ, который поедет на хостинг."""
    wd = Path(workdir)
    docker = _which("docker")
    if not docker:
        return ExternalCheckResult(
            DOCKER_BUILD, detail="docker не найден в PATH — сборка образа не проверялась",
        )
    info_rc, info_out = _run([docker, "info"], wd, 20.0)
    if info_rc != 0:
        return ExternalCheckResult(
            DOCKER_BUILD, detail=f"docker-демон недоступен: {_tail(info_out, 300)}",
        )
    tag = "factory-external-check:l53"
    command = f"docker build -t {tag} ."
    rc, out = _run([docker, "build", "-t", tag, "."], wd, timeout)
    # Образ — побочный продукт проверки: за собой убираем, иначе диск кончится.
    _run([docker, "rmi", "-f", tag], wd, 30.0)
    if rc == 0:
        return ExternalCheckResult(
            DOCKER_BUILD, ok=True, ran=True, command=command, detail="образ собрался",
        )
    if rc == -1:
        return ExternalCheckResult(
            DOCKER_BUILD, ok=True, ran=False, command=command, detail=_tail(out),
        )
    return ExternalCheckResult(
        DOCKER_BUILD, ok=False, ran=True, command=command, detail=_tail(out),
    )


def project_python(workdir: Path) -> str:
    """Интерпретатор проекта: свой venv, если он есть, иначе интерпретатор фабрики."""
    for rel in (".venv/bin/python", "venv/bin/python", "env/bin/python"):
        candidate = Path(workdir) / rel
        if candidate.is_file():
            return str(candidate)
    return sys.executable


@contextmanager
def _project_copy(workdir: Path) -> Iterator[Path]:
    """Копия проекта без `.git`/`node_modules`/баз: проверка не пачкает работу."""
    tmp = Path(tempfile.mkdtemp(prefix="factory-ext-"))
    dest = tmp / "project"
    try:
        shutil.copytree(workdir, dest, ignore=shutil.ignore_patterns(*COPY_IGNORE))
        yield dest
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def check_idempotent_init(
    workdir: Path, timeout: float = INIT_TIMEOUT,
) -> ExternalCheckResult:
    """Два запуска инициализации схемы подряд: рестарт не должен ломать продукт."""
    wd = Path(workdir)
    entries = init_entrypoints(wd)
    if not entries:
        return ExternalCheckResult(
            IDEMPOTENT_INIT, detail="функции инициализации схемы не найдено",
        )
    module, func = entries[0]
    script = f"import {module} as m\nm.{func}()\nm.{func}()\nprint('init twice ok')\n"
    command = f"python -c '{script.strip()}' (дважды, в копии проекта)"
    # Свой venv проекта в копию не тянется (COPY_IGNORE), но интерпретатор из
    # рабочей копии жив: запускаем его с cwd=копия, и модули читаются из копии.
    python = project_python(wd)
    with _project_copy(wd) as copy:
        rc, out = _run([python, "-c", script], copy, timeout)
    if rc == 0:
        return ExternalCheckResult(
            IDEMPOTENT_INIT, ok=True, ran=True, command=command,
            detail=f"{module}.{func}() дважды — ок",
        )
    if rc == -1:
        return ExternalCheckResult(
            IDEMPOTENT_INIT, ok=True, ran=False, command=command, detail=_tail(out),
        )
    if "no module named" in out.lower():
        return ExternalCheckResult(
            IDEMPOTENT_INIT, ok=True, ran=False, command=command,
            detail=f"зависимости проекта не установлены: {_tail(out, 300)}",
        )
    return ExternalCheckResult(
        IDEMPOTENT_INIT, ok=False, ran=True, command=command, detail=_tail(out),
    )


def _has_playwright() -> bool:
    """Есть ли пакет playwright — сам браузер может быть и не скачан."""
    try:
        return importlib.util.find_spec("playwright") is not None
    except (ImportError, ValueError):
        return False


def _probe_payload(output: str) -> dict | None:
    for line in (output or "").splitlines():
        if line.startswith("__PROBE__"):
            try:
                return json.loads(line[len("__PROBE__"):])
            except json.JSONDecodeError:
                return None
    return None


def check_playwright_page(
    workdir: Path, timeout: float = PLAYWRIGHT_TIMEOUT,
) -> ExternalCheckResult:
    """Открыть стартовую страницу в браузере: нет ли ошибок в консоли и пустоты."""
    wd = Path(workdir)
    page = page_entry(wd)
    if page is None:
        return ExternalCheckResult(
            PLAYWRIGHT_PAGE, detail="стартовой страницы нет — браузерная проверка не применима",
        )
    if not _has_playwright():
        return ExternalCheckResult(
            PLAYWRIGHT_PAGE, required=True,
            detail=("playwright не установлен — браузерная проверка не выполнялась "
                    "(`pip install playwright && playwright install chromium`)"),
        )
    url = page.resolve().as_uri()
    command = f"playwright chromium open {page.name}"
    rc, out = _run([sys.executable, "-c", _PAGE_PROBE, url], wd, timeout)
    payload = _probe_payload(out)
    if payload is None:
        return ExternalCheckResult(
            PLAYWRIGHT_PAGE, ok=True, ran=False, command=command, required=True,
            detail=(
                "браузер не запустился (нет chromium?): "
                f"{_tail(out, 300)}\n`playwright install chromium`"
            ),
        )
    problems: list[str] = []
    errors = payload.get("errors") or []
    console = payload.get("console") or []
    if errors:
        problems.append("ошибки страницы: " + "; ".join(str(e) for e in errors[:3]))
    if console:
        problems.append("ошибки консоли: " + "; ".join(str(c) for c in console[:3]))
    if int(payload.get("text_len") or 0) == 0:
        problems.append("на странице нет видимого текста (белый экран)")
    # L85: тот же продукт на телефоне — горизонтальная прокрутка видна сразу.
    narrow_scroll = int(payload.get("narrow_scroll") or 0)
    narrow_width = int(payload.get("narrow_width") or 0)
    if narrow_width and narrow_scroll > narrow_width + 1:
        problems.append(
            f"на узком экране ({narrow_width} px) горизонтальная прокрутка: "
            f"страница шире окна на {narrow_scroll - narrow_width} px (L85)"
        )
    if problems:
        return ExternalCheckResult(
            PLAYWRIGHT_PAGE, ok=False, ran=True, command=command,
            detail="\n".join(problems),
        )
    return ExternalCheckResult(
        PLAYWRIGHT_PAGE, ok=True, ran=True, command=command,
        detail=f"{page.name} открылась без ошибок",
    )


_RUNNERS = {
    NPM_CI: check_npm_ci,
    DOCKER_BUILD: check_docker_build,
    IDEMPOTENT_INIT: check_idempotent_init,
    PLAYWRIGHT_PAGE: check_playwright_page,
}


def run_external_checks(
    workdir: Path | str,
    timeout: float | None = None,
    only: list[str] | None = None,
) -> list[ExternalCheckResult]:
    """Прогнать применимые внешние проверки; исключения не выходят наружу."""
    wd = Path(workdir)
    kinds = list(only) if only is not None else detect_external(wd)
    results: list[ExternalCheckResult] = []
    for kind in kinds:
        runner = _RUNNERS.get(kind)
        if runner is None:
            continue
        try:
            results.append(runner(wd, timeout) if timeout is not None else runner(wd))
        except Exception as exc:  # noqa: BLE001 — проверка вторична и не роняет прогон
            logger.warning("Внешняя проверка %s упала внутри: %s", kind, exc)
            results.append(
                ExternalCheckResult(kind, detail=f"проверка не выполнена: {exc}", ran=False),
            )
    return results


def external_summary(results: list[ExternalCheckResult]) -> str:
    """Короткая сводка для отчёта: что проверялось, что прошло, что не запускалось."""
    lines: list[str] = []
    for res in results:
        if not res.ran:
            state = "не запускалась"
        else:
            state = "ок" if res.ok else "ПРОВАЛ"
        lines.append(f"{res.name}: {state}" + (f" — {res.detail[:200]}" if res.detail else ""))
    return "\n".join(lines)
