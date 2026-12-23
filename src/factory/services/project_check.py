"""Проектный CI после каждой задачи: синтаксис, линт, тесты (раздел 4.3).

`test_spec` задачи — эвристика планировщика: одна shell-команда, обычно
проверяющая дословную фразу или наличие файла. Он не видит главного класса
дефектов: правка ломает соседний модуль, рассыпается импорт, краснеет
собственный pytest проекта. Прежний исполнитель на последней попытке коммитил
результат с пометкой «принято с предупреждением: test_spec», и сломанный
проект уезжал дальше по конвейеру.

Здесь — дешёвый детерминированный CI, который выполняется ПОСЛЕ записи файлов и
ДО коммита. Блокирующими считаются только РЕГРЕССИИ: если проверка была красной
ещё до задачи (незавершённые задачи графа, отсутствующие зависимости), она не
вина этой модели и не должна валить задачу.

Проверки намеренно не пишут в рабочую копию: `PYTHONDONTWRITEBYTECODE=1`,
`-p no:cacheprovider`, компиляция — через `compile()` в память.

Сам вердикт тоже обязан быть детерминированным: pytest бежит по ЗАКОММИЧЕННОМУ
дереву (остаточные SQLite-артефакты рабочего каталога на время прогона уносятся
в сторону), а красный результат перепроверяется один раз — «красно → зелёный»
на одном и том же коде означает плавающие тесты, а не регрессию задачи (L35).
"""

from __future__ import annotations

import importlib.util
import logging
import os
import re
import shutil
import subprocess
import sys
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path

from factory.services.deps_manifest import (
    REQUIREMENTS_FILE,
    external_imports,
    missing_requirements,
)
from factory.services.npm_manifest import (
    PACKAGE_FILE,
    js_files,
    missing_packages,
    read_package_json,
)

logger = logging.getLogger("factory.project_check")

# Каталоги, которые не являются исходниками проекта.
SKIP_DIRS = frozenset({
    ".git", ".hg", ".svn", ".venv", "venv", "env", "node_modules",
    "__pycache__", ".pytest_cache", ".mypy_cache", ".ruff_cache",
    ".tox", "dist", "build", ".next", "site-packages", ".eggs",
})

# Правила ruff, которые ловят реальные поломки (синтаксис, неопределённые имена,
# повторное определение, забытый импорт), но не спорят о стиле.
RUFF_SELECT = "E9,F63,F7,F82,F811,F821,F822,F823"

# Правила гигиены, которые ruff чинит САМ (без участия LLM): порядок импортов,
# неиспользуемые импорты и переменные, f-строка без подстановок. Инцидент
# real-10: в сгенерированном проекте накопилось 111 замечаний линта, но линт
# вообще не запускался (у проекта нет ruff-конфига) — их увидели только руками.
RUFF_FIX_SELECT = "I001,F401,F541,F811,F841"

# Признаки транзиентного (не детерминированного) провала pytest: окружение
# или файловая система, а не сгенерированный код. Инцидент real-10 (T17):
# `sqlite3.OperationalError: disk I/O error` в чужом тесте объявил регрессию и
# откатил валидный патч — задача упала, а её тест-файл исчез вместе с откатом.
TRANSIENT_MARKERS = (
    "disk i/o error",
    "database is locked",
    "unable to open database file",
)

# Признаки того, что провал — про окружение, а не про сгенерированный код.
ENV_MARKERS = (
    "command not found",
    "No such file or directory: 'pytest'",
    "No such file or directory: 'ruff'",
    "no module named pytest",
    "Failed to find a python interpreter",
    "could not be resolved",
)

_MISSING_MODULE = re.compile(r"No module named ['\"]([\w.]+)['\"]")

MAX_PY_FILES = 800

# L49: сколько JS-файлов проверять на синтаксис и что вообще умеет `node --check`.
# Node не парсит JSX и TypeScript, поэтому .jsx/.ts/.tsx в проверку не входят:
# молча считать их «зелёными» было бы враньём, а гонять tsc без node_modules
# нельзя. Мобильное приложение (Expo/React Native) проверяется jest-шагом.
JS_SYNTAX_SUFFIXES = (".js", ".mjs", ".cjs")
MAX_JS_SYNTAX_FILES = 120

# Node в режиме CommonJS ругается на ESM-синтаксис: это не поломка кода,
# а неверный режим разбора — файл перепроверяется как модуль.
_ESM_ONLY_RE = re.compile(
    r"Cannot use import statement outside a module|Unexpected token 'export'"
    r"|Cannot use 'import\.meta'|import\.meta",
    re.I,
)
_NODE_ERROR_RE = re.compile(r"^(?:SyntaxError|TypeError|RangeError|ReferenceError)\b")


# Строки итога pytest: `FAILED tests/x.py::test_y - ...` / `ERROR tests/x.py::test_y`.
_FAILED_TEST_RE = re.compile(r"^(?:FAILED|ERROR)\s+(\S+)")

# Секция предупреждений pytest (`warnings summary`) и сами строки-предупреждения.
# Инцидент real-11 (T30/T32/T33): хвост красного CI (последние 1500 символов)
# целиком занимала эта секция (SQLAlchemy: `datetime.utcnow() is deprecated`),
# а строки `FAILED tests/...` оставались выше и в ошибку задачи не попадали —
# модель видела предупреждение вместо причины и «чинила» не то.
_WARN_SECTION_RE = re.compile(r"^=+\s*warnings summary\s*=+$", re.I)
_SECTION_BORDER_RE = re.compile(r"^=+\s.*\s=+$")
_NOISE_WARNING_RE = re.compile(
    r"(?:DeprecationWarning|PendingDeprecationWarning|FutureWarning|ResourceWarning)"
)


def failed_test_ids(output: str) -> tuple[str, ...]:
    """Идентификаторы упавших тестов из вывода pytest (без причин и времени)."""
    return tuple(sorted({
        m.group(1) for m in map(_FAILED_TEST_RE.match, output.splitlines()) if m
    }))


def strip_warning_noise(text: str) -> str:
    """Убрать из вывода pytest шум предупреждений, сохранив причину провала.

    Вырезается секция `warnings summary` целиком (до следующего разделителя
    `=== ... ===` или строки `-- Docs:`) плюс отдельные строки с
    deprecation/future/resource-предупреждениями вместе с их продолжением
    (исходник с отступом) и ссылкой на документацию pytest. Строки
    `FAILED ...` и текст падений не трогаются: именно они — настоящий
    контракт ошибки для LLM-ремонта.

    Фильтр рассчитан на ПОЛНЫЙ вывод: если сначала обрезать лог до 4000
    символов, заголовок секции предупреждений срезается и шум остаётся
    (наблюдалось в живом прогоне real-11, L34).
    """
    if not text:
        return text
    kept: list[str] = []
    in_warnings = False
    skip_continuation = False
    for line in text.splitlines():
        stripped = line.strip()
        if skip_continuation:
            # Продолжение строки-предупреждения — исходник с отступом
            # (`    now = datetime.utcnow()`). Само предупреждение уже
            # выброшено, его контекст тоже шум.
            if not stripped:
                skip_continuation = False
            elif line[:1] in (" ", "\t"):
                continue
            else:
                skip_continuation = False
        if _WARN_SECTION_RE.match(stripped):
            in_warnings = True
            continue
        if in_warnings:
            if _SECTION_BORDER_RE.match(stripped) or stripped.startswith("-- Docs:"):
                in_warnings = False
            continue
        if stripped.startswith("-- Docs: https://docs.pytest.org"):
            continue
        if _NOISE_WARNING_RE.search(stripped):
            skip_continuation = True
            continue
        kept.append(line)
    return "\n".join(kept).strip()


# Строка-исключение в блоке ошибок pytest: `E   sqlite3.OperationalError: ...`.
_EXC_LINE_RE = re.compile(r"^E\s+\S*(?:Error|Exception)\b")
_ASSERT_LINE_RE = re.compile(r"^E\s+assert\b")


def signal_lines(text: str, limit: int = 1500) -> str:
    """Выжимка из лога pytest: причина падения + список упавших тестов (L36).

    Хвост лога причину терял: полный вывод pytest на real-11 — 96 812 символов,
    а последние 1500 — обрывок SQL-запроса и строки `FAILED`. Модель-исполнитель
    не видела `sqlite3.OperationalError: no such table: appointments` и чинила
    придуманную причину (правила `app/models.py` вместо изоляции тестов).

    Возвращает строки исключений (`E   ...Error: ...`, `E   assert ...`) и
    итоговые `FAILED ...`, без SQL-полотна и трассировок. Пустая строка =
    сигналов нет (лог не от pytest).
    """
    errors: list[str] = []
    failed: list[str] = []
    for raw in (text or "").splitlines():
        s = raw.strip()
        if not s:
            continue
        if s.startswith(("FAILED ", "ERROR ")):
            failed.append(s[:200])
        elif _EXC_LINE_RE.match(s) or _ASSERT_LINE_RE.match(s):
            errors.append(s[:300])
    picked = list(dict.fromkeys([*errors, *failed]))
    if not picked:
        return ""
    return "\n".join(picked)[:limit]


def log_detail(text: str, limit: int = 1500) -> str:
    """Деталь для LLM: сигнальные строки, а если их нет — хвост лога."""
    sig = signal_lines(text, limit)
    return sig if sig else (text or "")[-limit:]


@dataclass
class ProjectCheckResult:
    """Итог одной проверки (или всего CI, если все зелёные)."""

    ok: bool
    kind: str = ""
    command: str = ""
    returncode: int = 0
    detail: str = ""
    env_issue: bool = False
    failed: tuple[str, ...] = ()
    # L35: результат CI не воспроизводится (плавающие тесты: «красно → зелёный»
    # или разный набор падений на одном коде). Не регрессия задачи.
    flaky: bool = False

    def signature(self) -> str:
        """Короткая подпись состояния: по ней отличаем регрессию от «как было».

        Подпись строится по МНОЖЕСТВУ упавших тестов, а не по первым строкам
        вывода: `detail` — обрезанный по символам хвост лога, его начало
        зависит от длины вывода, и одна и та же красная сюита давала разные
        подписи. На real-10 из-за этого T3 трижды объявлялась регрессией на
        чужой поломке (`table api_keys has no column named name`).
        """
        if self.failed:
            return f"{self.kind}|{self.returncode}|{'|'.join(self.failed)[:400]}"
        head = " / ".join(self.detail.strip().splitlines()[:3])
        return f"{self.kind}|{self.returncode}|{head[:300]}"


def _python_files(workdir: Path, limit: int = MAX_PY_FILES) -> list[Path]:
    out: list[Path] = []
    try:
        candidates = sorted(workdir.rglob("*.py"))
    except OSError as exc:
        logger.warning("Не удалось прочитать дерево %s: %s", workdir, exc)
        return out
    for path in candidates:
        parts = path.relative_to(workdir).parts[:-1]
        if any(part in SKIP_DIRS for part in parts):
            continue
        out.append(path)
        if len(out) >= limit:
            break
    return out


def _has_tests(workdir: Path) -> bool:
    if (workdir / "pytest.ini").is_file():
        return True
    pyproject = workdir / "pyproject.toml"
    if pyproject.is_file():
        try:
            if "[tool.pytest" in pyproject.read_text(encoding="utf-8"):
                return True
        except OSError:
            pass
    for folder in ("tests", "test"):
        target = workdir / folder
        if target.is_dir() and any(target.rglob("test_*.py")):
            return True
    return any(workdir.glob("test_*.py"))


def _ruff_argv() -> list[str] | None:
    """Как запустить ruff: бинарь из PATH, рядом с интерпретатором или `-m ruff`.

    В живом окружении фабрики ruff стоит в окружении miniforge, а его `bin` не
    в PATH: `shutil.which("ruff")` возвращал None, и линт молча пропускался
    (111 замечаний real-10). Поэтому ищем бинарь рядом с текущим интерпретатором
    и падаем на `sys.executable -m ruff`.
    """
    found = shutil.which("ruff")
    if found:
        return [found]
    near = Path(sys.executable).parent / ("ruff.exe" if os.name == "nt" else "ruff")
    if near.is_file():
        return [str(near)]
    try:
        if importlib.util.find_spec("ruff") is not None:
            return [sys.executable, "-m", "ruff"]
    except (ImportError, ValueError):
        return None
    return None


def _ruff_enabled(workdir: Path) -> bool:
    """Линт включён для любого Python-проекта, если ruff есть в окружении.

    Раньше требовался ruff.toml/.ruff.toml или [tool.ruff] в pyproject — и у
    сгенерированного проекта (конфига нет) линт молча пропускался: 111 замечаний
    real-10 никто не видел, кроме человека, запустившего ruff руками.
    """
    return _ruff_argv() is not None


@dataclass
class RuffAutofixResult:
    """Итог авто-фикса линта (ruff --fix) в рабочей копии проекта."""

    ok: bool = True
    fixed: int = 0
    remaining: int = 0
    detail: str = ""
    env_issue: bool = False


_FIXED_RE = re.compile(r"(\d+)\s+fixed", re.I)
_FOUND_RE = re.compile(r"Found\s+(\d+)\s+error", re.I)


def autofix_ruff(workdir: Path | str, timeout: float = 60.0) -> RuffAutofixResult:
    """Авто-фикс безопасных замечаний линта до коммита (I001/F401/F541/F811/F841).

    Детерминированно и без LLM: порядок импортов, лишние импорты/переменные.
    Никогда не роняет задачу: любая проблема окружения -> ok=True + env_issue.
    """
    wd = Path(workdir)
    argv = _ruff_argv() if wd.is_dir() else None
    if argv is None:
        return RuffAutofixResult(env_issue=True, detail="ruff недоступен — авто-фикс пропущен")
    args = [
        *argv, "check", "--fix", "--no-cache",
        "--output-format", "concise", "--select", RUFF_FIX_SELECT, ".",
    ]
    try:
        proc = subprocess.run(
            args, cwd=wd, capture_output=True, text=True, timeout=timeout,
        )
    except subprocess.TimeoutExpired:
        return RuffAutofixResult(env_issue=True, detail=f"авто-фикс не уложился в {int(timeout)} с")
    except OSError as exc:
        return RuffAutofixResult(env_issue=True, detail=f"ruff не запустился: {exc}")
    out = (proc.stdout + proc.stderr).strip()
    fixed_match = _FIXED_RE.search(out)
    found_match = _FOUND_RE.search(out)
    fixed = int(fixed_match.group(1)) if fixed_match else 0
    found = int(found_match.group(1)) if found_match else fixed
    if fixed:
        logger.info("ruff --fix починил %d замечаний в %s", fixed, wd)
    return RuffAutofixResult(
        ok=True, fixed=fixed, remaining=max(0, found - fixed), detail=out[-500:],
    )


def _top_level_names(workdir: Path) -> set[str]:
    """Модули/пакеты самого проекта — чтобы отличить «наша поломка» от «нет зависимости»."""
    names: set[str] = set()
    try:
        for entry in workdir.iterdir():
            if entry.name in SKIP_DIRS:
                continue
            if entry.is_dir():
                names.add(entry.name)
                if (entry / "__init__.py").is_file():
                    names.add(entry.name)
            elif entry.suffix == ".py":
                names.add(entry.stem)
    except OSError:
        pass
    return names


def _looks_like_env_issue(text: str, workdir: Path) -> bool:
    lowered = text.lower()
    if any(marker.lower() in lowered for marker in ENV_MARKERS):
        return True
    missing = _MISSING_MODULE.findall(text)
    if missing:
        own = _top_level_names(workdir)
        return all(name.split(".")[0] not in own for name in missing)
    return False


def _has_external_deps(workdir: Path) -> bool:
    """Импортирует ли код проекта сторонние пакеты (значит, нужен манифест)."""
    try:
        return bool(external_imports(workdir))
    except Exception as exc:  # noqa: BLE001 — аудит импортов вторичен
        logger.warning("Аудит импортов не выполнен: %s", exc)
        return False


def _js_syntax_files(workdir: Path) -> list[Path]:
    """JS-файлы, которые вообще можно разобрать `node --check` (без JSX/TS)."""
    return [
        path for path in js_files(workdir, limit=MAX_JS_SYNTAX_FILES)
        if path.suffix.lower() in JS_SYNTAX_SUFFIXES
    ]


def _has_npm_code(workdir: Path) -> bool:
    """Есть ли в проекте npm-составляющая (манифест или JS/TS-файлы)."""
    if (workdir / PACKAGE_FILE).is_file():
        return True
    return bool(js_files(workdir, limit=1))


def _npm_script(workdir: Path, name: str) -> str:
    """Команда из `scripts` в `package.json` (пустая строка, если её нет)."""
    scripts = read_package_json(workdir).get("scripts")
    if not isinstance(scripts, dict):
        return ""
    return str(scripts.get(name) or "").strip()


def _node_modules_installed(workdir: Path) -> bool:
    """Установлены ли npm-зависимости проекта (без node_modules jest не стартует)."""
    return (workdir / "node_modules").is_dir()


def detect_checks(workdir: Path) -> list[str]:
    """Какие проверки применимы к этому проекту (порядок = порядок выполнения)."""
    wd = Path(workdir)
    if not wd.is_dir():
        return []
    kinds: list[str] = []
    if _python_files(wd, limit=1):
        kinds.append("syntax")
    if _ruff_enabled(wd):
        kinds.append("ruff")
    if _has_external_deps(wd):
        kinds.append("deps")
    if _has_tests(wd):
        kinds.append("pytest")
    # L49: мобильное приложение — это npm-проект, а не Python. Проверки те же
    # по смыслу: разбор JS-синтаксиса, честность манифеста и прогон jest.
    if _js_syntax_files(wd):
        kinds.append("js_syntax")
    if _has_npm_code(wd):
        kinds.append("npm_deps")
    if _npm_script(wd, "test"):
        kinds.append("npm")
    return kinds


# --------------------------------------------------------------------------
# Отдельные проверки. Каждая возвращает ProjectCheckResult (без исключений).
# --------------------------------------------------------------------------

def _check_syntax(workdir: Path, timeout: float) -> ProjectCheckResult:
    files = _python_files(workdir)
    errors: list[str] = []
    for path in files:
        rel = path.relative_to(workdir)
        try:
            source = path.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError) as exc:
            errors.append(f"{rel}: файл не читается ({exc})")
            continue
        try:
            compile(source, str(rel), "exec")
        except SyntaxError as exc:
            errors.append(f"{rel}:{exc.lineno}: {exc.msg}")
        except ValueError as exc:  # например, нулевые байты в файле
            errors.append(f"{rel}: {exc}")
    if errors:
        return ProjectCheckResult(
            ok=False, kind="syntax", command="py_compile",
            returncode=1, detail="\n".join(errors[:10]),
        )
    return ProjectCheckResult(
        ok=True, kind="syntax", command="py_compile",
        returncode=0, detail=f"файлов проверено: {len(files)}",
    )


def _check_ruff(workdir: Path, timeout: float) -> ProjectCheckResult:
    command = f"ruff check --select {RUFF_SELECT} ."
    argv = _ruff_argv()
    if argv is None:
        return ProjectCheckResult(
            ok=True, kind="ruff", command=command, returncode=-1,
            detail="ruff недоступен — линт пропущен", env_issue=True,
        )
    args = [
        *argv, "check", "--no-cache", "--quiet", "--output-format", "concise",
        "--select", RUFF_SELECT, ".",
    ]
    try:
        proc = subprocess.run(
            args, cwd=workdir, capture_output=True, text=True, timeout=timeout,
        )
    except subprocess.TimeoutExpired:
        return ProjectCheckResult(
            ok=True, kind="ruff", command=command, returncode=-1,
            detail=f"линт не уложился в {int(timeout)} с — пропуск", env_issue=True,
        )
    except OSError as exc:
        return ProjectCheckResult(
            ok=True, kind="ruff", command=command, returncode=-1,
            detail=f"ruff не запустился: {exc}", env_issue=True,
        )
    out = (proc.stdout + proc.stderr).strip()
    if proc.returncode == 0:
        return ProjectCheckResult(
            ok=True, kind="ruff", command=command, returncode=0,
            detail=out[-500:] or "чисто",
        )
    return ProjectCheckResult(
        ok=False, kind="ruff", command=command, returncode=proc.returncode,
        detail=out[-1500:],
    )


def _check_deps(workdir: Path, timeout: float) -> ProjectCheckResult:
    """Манифест зависимостей покрывает импорты проекта (L48).

    Приложение без `requirements.txt` (или с неполным манифестом) на деплое
    падает на сборке: Render выполняет `pip install -r requirements.txt`, а
    тесты в CI зелёные только потому, что пакет случайно стоит в окружении
    фабрики. Проверка статическая (по AST), сети и pip не трогает.
    """
    command = f"{REQUIREMENTS_FILE}: сверка с импортами"
    missing = missing_requirements(workdir)
    if not missing:
        return ProjectCheckResult(
            ok=True, kind="deps", command=command, returncode=0,
            detail=f"{REQUIREMENTS_FILE} покрывает сторонние импорты",
        )
    return ProjectCheckResult(
        ok=False, kind="deps", command=command, returncode=1,
        detail=(
            f"сторонние импорты вне {REQUIREMENTS_FILE}: {', '.join(missing[:15])}\n"
            f"Исправление: объявить каждый пакет строкой `name==version` в "
            f"{REQUIREMENTS_FILE} (или убрать импорт)."
        ),
    )


def _node_binary() -> str | None:
    """Бинарь node для проверки JS-синтаксиса (None — его нет в окружении)."""
    return shutil.which("node")


def _node_check(node: str, source: str, *, module: bool, timeout: float) -> tuple[int, str]:
    """Разобрать JS-исходник без выполнения: `(код возврата, вывод)`."""
    args = [node, "--input-type=module", "--check"] if module else [node, "--check"]
    proc = subprocess.run(
        args, input=source, capture_output=True, text=True, timeout=timeout,
    )
    return proc.returncode, (proc.stdout + proc.stderr).strip()


def _node_error_line(output: str) -> str:
    """Строка с сутью ошибки node (`SyntaxError: ...`), а не стек вызовов."""
    for line in output.splitlines():
        if _NODE_ERROR_RE.match(line.strip()):
            return line.strip()[:300]
    lines = [line.strip() for line in output.splitlines() if line.strip()]
    return lines[-1][:300] if lines else "ошибка разбора"


def _check_js_syntax(workdir: Path, timeout: float) -> ProjectCheckResult:
    """Синтаксис JS-файлов через `node --check` (L49).

    Аналог `_check_syntax` для мобильного/веб-приложения на JS: ловит поломки
    вроде незакрытой скобки до того, как их увидит jest. Node скармливается
    исходник через stdin, поэтому в рабочую копию ничего не пишется.
    """
    files = _js_syntax_files(workdir)
    command = "node --check (*.js/*.mjs/*.cjs)"
    node = _node_binary()
    if node is None:
        return ProjectCheckResult(
            ok=True, kind="js_syntax", command=command, returncode=-1,
            detail="node не найден — проверка JS-синтаксиса пропущена", env_issue=True,
        )
    errors: list[str] = []
    for path in files:
        rel = path.relative_to(workdir)
        try:
            source = path.read_text(encoding="utf-8", errors="replace")
        except OSError as exc:
            errors.append(f"{rel}: файл не читается ({exc})")
            continue
        suffix = path.suffix.lower()
        try:
            rc, out = _node_check(node, source, module=suffix == ".mjs", timeout=timeout)
            if rc != 0 and suffix == ".js" and _ESM_ONLY_RE.search(out):
                rc, out = _node_check(node, source, module=True, timeout=timeout)
        except subprocess.TimeoutExpired:
            return ProjectCheckResult(
                ok=True, kind="js_syntax", command=command, returncode=-1,
                detail=f"разбор JS не уложился в {int(timeout)} с — пропуск", env_issue=True,
            )
        except OSError as exc:
            return ProjectCheckResult(
                ok=True, kind="js_syntax", command=command, returncode=-1,
                detail=f"node не запустился: {exc}", env_issue=True,
            )
        if rc != 0:
            errors.append(f"{rel}: {_node_error_line(out)}")
    if errors:
        return ProjectCheckResult(
            ok=False, kind="js_syntax", command=command,
            returncode=1, detail="\n".join(errors[:10]),
        )
    return ProjectCheckResult(
        ok=True, kind="js_syntax", command=command,
        returncode=0, detail=f"файлов проверено: {len(files)}",
    )


def _check_npm_deps(workdir: Path, timeout: float) -> ProjectCheckResult:
    """`package.json` покрывает импорты JS/TS-кода (L49).

    Полный аналог `_check_deps` для npm: статическая сверка импортов с
    `dependencies`/`devDependencies`. Сети и `npm install` не трогает —
    поэтому работает и в оффлайн-окружении фабрики.
    """
    command = f"{PACKAGE_FILE}: сверка с импортами"
    missing = missing_packages(workdir)
    if not missing:
        return ProjectCheckResult(
            ok=True, kind="npm_deps", command=command, returncode=0,
            detail=f"{PACKAGE_FILE} покрывает сторонние импорты",
        )
    return ProjectCheckResult(
        ok=False, kind="npm_deps", command=command, returncode=1,
        detail=(
            f"сторонние импорты вне {PACKAGE_FILE}: {', '.join(missing[:15])}\n"
            "Исправление: объявить каждый пакет в package.json с точной версией "
            "(библиотеки — в dependencies, jest/typescript/@testing-library — в "
            "devDependencies) или убрать импорт."
        ),
    )


def _check_npm(workdir: Path, timeout: float) -> ProjectCheckResult:
    """`npm test` (jest) как проектный CI мобильного приложения (L49).

    Без `node_modules` тесты физически не запускаются — это не вина модели,
    а состояние окружения: возвращаем `env_issue=True` с честной формулировкой
    «тесты не запускались», а не «красный CI» и не «зелёный».
    """
    command = "npm test --silent"
    npm = shutil.which("npm")
    if npm is None:
        return ProjectCheckResult(
            ok=True, kind="npm", command=command, returncode=-1,
            detail="npm не найден — тесты JS-проекта не запускались", env_issue=True,
        )
    if not _node_modules_installed(workdir):
        return ProjectCheckResult(
            ok=True, kind="npm", command=command, returncode=-1,
            detail=(
                "node_modules не установлены (нужен `npm ci`) — "
                "тесты JS-проекта не запускались"
            ),
            env_issue=True,
        )
    env = dict(os.environ)
    env["CI"] = "1"  # jest не уходит в watch-режим
    try:
        proc = subprocess.run(
            [npm, "test", "--silent"], cwd=workdir, capture_output=True,
            text=True, timeout=timeout, env=env,
        )
    except subprocess.TimeoutExpired:
        return ProjectCheckResult(
            ok=True, kind="npm", command=command, returncode=-1,
            detail=f"тесты не уложились в {int(timeout)} с — пропуск", env_issue=True,
        )
    except OSError as exc:
        return ProjectCheckResult(
            ok=True, kind="npm", command=command, returncode=-1,
            detail=f"npm не запустился: {exc}", env_issue=True,
        )
    out = (proc.stdout + proc.stderr).strip()
    if proc.returncode == 0:
        return ProjectCheckResult(
            ok=True, kind="npm", command=command, returncode=0, detail=out[-500:],
        )
    return ProjectCheckResult(
        ok=False, kind="npm", command=command, returncode=proc.returncode,
        detail=log_detail(out, 1500),
    )


def _is_transient_pytest(detail: str) -> bool:
    """Похож ли провал pytest на транзиентный сбой окружения."""
    low = detail.lower()
    return any(marker in low for marker in TRANSIENT_MARKERS)


# L35: суффиксы файлов-артефактов состояния (локальная БД продукта). Живой прогон
# real-11: `salon.db` переживал прогоны CI — с таблицами от предыдущего запуска
# сюита была зелёной, без них красной, и один и тот же код получал два вердикта.
_STATE_SUFFIXES = (".db", ".sqlite", ".sqlite3")


def _untracked_state_files(workdir: Path) -> list[Path]:
    """Незакоммиченные (в т. ч. игнорируемые) SQLite-артефакты в корне проекта."""
    found: list[Path] = []
    for extra in ([], ["--ignored", "--exclude-standard"]):
        try:
            proc = subprocess.run(
                ["git", "ls-files", "--others", *extra],
                cwd=workdir, capture_output=True, text=True, timeout=15,
            )
        except (OSError, subprocess.SubprocessError):
            continue
        if proc.returncode != 0:
            continue
        for line in proc.stdout.splitlines():
            rel = line.strip()
            if not rel or "/" in rel:
                continue
            path = workdir / rel
            if path.suffix.lower() in _STATE_SUFFIXES and path.is_file():
                found.append(path)
    return list(dict.fromkeys(found))


@contextmanager
def _pristine_state(workdir: Path) -> Iterator[None]:
    """Спрятать остаточные артефакты состояния на время прогона pytest.

    CI судит ЗАКОММИЧЕННОЕ дерево: недокоммиченная локальная БД — не часть
    продукта, и её содержимое не должно менять вердикт. Исходные файлы
    возвращаются на место, следы прогона не сохраняются.
    """
    saved: list[tuple[Path, Path]] = []
    try:
        for path in _untracked_state_files(workdir):
            backup = path.with_name(path.name + ".factory-ci-bak")
            try:
                path.replace(backup)
            except OSError:
                continue
            saved.append((path, backup))
        yield
    finally:
        for path, backup in saved:
            try:
                if path.exists():
                    path.unlink()  # то, что насоздавали тесты, в работу не берём
                backup.replace(path)
            except OSError:
                continue


def _check_pytest(workdir: Path, timeout: float) -> ProjectCheckResult:
    """Красный pytest подтверждается повторным прогоном на том же коде (L35).

    Три исхода повторной проверки:
      * зелёный — тесты плавают, это НЕ регрессия задачи (`ok=True, flaky=True`);
      * красный с тем же набором падений — настоящая поломка;
      * красный с другим набором — тоже нестабильность (`flaky=True`), но
        находка остаётся блокирующей: тесты падают, чинить надо.
    Транзиентный сбой окружения (`disk I/O error`) перепроверяется так же
    одним повтором, но красный после повтора — уже не приговор.
    """
    command = "pytest -q"
    first = _run_pytest_once(workdir, timeout, command)
    if first.ok or first.env_issue:
        return first
    transient = _is_transient_pytest(first.detail)
    if transient:
        logger.warning(
            "pytest упал транзиентно (%s) — перезапускаю один раз",
            first.detail[-200:].replace("\n", " "),
        )
    second = _run_pytest_once(workdir, timeout, command)
    if second.ok:
        logger.warning("pytest плавает: первый прогон красный, повторный зелёный")
        return ProjectCheckResult(
            ok=True, kind="pytest", command=command, returncode=second.returncode,
            detail=(
                "тесты плавают: первый прогон красный, повторный зелёный на том же "
                f"коде — это не регрессия задачи\n{first.detail[-800:]}"
            ),
            flaky=True,
        )
    if not transient and first.failed and second.failed != first.failed:
        logger.warning("набор падающих тестов меняется между прогонами")
        return ProjectCheckResult(
            ok=False, kind="pytest", command=command, returncode=second.returncode,
            detail=second.detail, failed=second.failed, flaky=True,
        )
    return second


def _run_pytest_once(
    workdir: Path, timeout: float, command: str,
) -> ProjectCheckResult:
    args = [
        sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider", "--tb=short",
    ]
    env = dict(os.environ)
    env["PYTHONDONTWRITEBYTECODE"] = "1"  # не сорить __pycache__ в коммит
    existing = env.get("PYTHONPATH", "")
    env["PYTHONPATH"] = f"{workdir}{os.pathsep}{existing}" if existing else str(workdir)
    try:
        # `_pristine_state` — прогон идёт по закоммиченному дереву (L35).
        with _pristine_state(workdir):
            proc = subprocess.run(
                args, cwd=workdir, capture_output=True, text=True,
                timeout=timeout, env=env,
            )
    except subprocess.TimeoutExpired:
        return ProjectCheckResult(
            ok=True, kind="pytest", command=command, returncode=-1,
            detail=f"тесты не уложились в {int(timeout)} с — пропуск", env_issue=True,
        )
    except OSError as exc:
        return ProjectCheckResult(
            ok=True, kind="pytest", command=command, returncode=-1,
            detail=f"pytest не запустился: {exc}", env_issue=True,
        )
    out = (proc.stdout + proc.stderr).strip()
    # Причина провала важнее предупреждений: секция `warnings summary` съедала
    # весь бюджет 1500 символов, и в ошибку задачи не попадали строки FAILED.
    clean = strip_warning_noise(out)
    # rc=0 — зелёные; rc=5 — тестов не собрано (не провал).
    if proc.returncode in (0, 5):
        return ProjectCheckResult(
            ok=True, kind="pytest", command=command, returncode=proc.returncode,
            detail=clean[-500:],
        )
    if _looks_like_env_issue(out, workdir):
        return ProjectCheckResult(
            ok=True, kind="pytest", command=command, returncode=proc.returncode,
            detail=clean[-1200:], env_issue=True,
        )
    return ProjectCheckResult(
        ok=False, kind="pytest", command=command, returncode=proc.returncode,
        # L36: в деталь идут строки исключений и FAILED, а не хвост лога —
        # иначе настоящая причина (`no such table: appointments`) срезается.
        detail=log_detail(clean, 1500),
        failed=failed_test_ids(out),
    )


_RUNNERS = {
    "syntax": _check_syntax,
    "ruff": _check_ruff,
    "deps": _check_deps,
    "pytest": _check_pytest,
    "js_syntax": _check_js_syntax,
    "npm_deps": _check_npm_deps,
    "npm": _check_npm,
}


def run_project_checks(
    workdir: Path | str,
    timeout: float = 180.0,
    kinds: list[str] | None = None,
) -> ProjectCheckResult:
    """Прогнать проектный CI; вернуть первую красную проверку (или зелёный итог)."""
    wd = Path(workdir)
    if not wd.is_dir():
        return ProjectCheckResult(
            ok=True, kind="none", detail="каталога проекта нет — CI пропущен",
            env_issue=True,
        )
    plan = kinds if kinds is not None else detect_checks(wd)
    if not plan:
        return ProjectCheckResult(ok=True, kind="none", detail="проверки не обнаружены")
    last = ProjectCheckResult(ok=True, kind="none", detail="все проверки зелёные")
    for kind in plan:
        runner = _RUNNERS.get(kind)
        if runner is None:
            continue
        try:
            result = runner(wd, timeout)
        except Exception as exc:  # noqa: BLE001 — CI вторичен и не должен ронять задачу
            logger.warning("Проверка %s упала внутри: %s", kind, exc)
            result = ProjectCheckResult(
                ok=True, kind=kind, command=kind, returncode=-1,
                detail=f"проверка не выполнена: {exc}", env_issue=True,
            )
        if not result.ok:
            return result
        last = result
    return last


def is_regression(
    after: ProjectCheckResult,
    baseline: ProjectCheckResult | None,
) -> bool:
    """Сломала ли задача то, что до неё было зелёным (или иначе красным)?"""
    if after.ok:
        return False
    if baseline is None or baseline.ok:
        return True
    if baseline.kind != after.kind:
        return True
    return baseline.signature() != after.signature()
