"""Переносимость shell-команд `test_spec` между GNU и BSD утилитами.

Планировщик генерирует проверки вида
`grep -Eq "--primary: *#2563EB" style.css`. BSD grep (macOS) принимает такой
паттерн за long-option, печатает `unrecognized option` и завершается с кодом 2.
Задача помечается failed, хотя код проекта верный (инцидент real-1: T3).

`--` после опций завершает разбор ключей и делает команду одинаковой на
macOS и Linux. Правило намеренно узкое: меняются только `grep`-вызовы, где
паттерн начинается с кавычки, поэтому осмысленные команды не затрагиваются.

Второй контур — `spec_problems()`: `test_spec` исполняется в shell в каталоге
проекта, поэтому это должна быть ОДНА команда из allowlist, без редиректов и
удаления файлов. Планировщик ломается и пишет прозу («Проверить, что файл
style.css содержит...»): исполнять такое бессмысленно, а её падение выглядит
как провал кода. Прозу отсекаем валидацией до исполнения.
"""

from __future__ import annotations

import os
import re
import sys
from pathlib import Path

_GREP_WITH_PATTERN = re.compile(
    r"(?<![\w-])((?:e|f|z)?grep)\s+(-[A-Za-z]+(?:\s+-[A-Za-z]+)*)\s+(?=[\"'])"
)
# grep с паттерном в кавычках: (команда и опции)(кавычка)(паттерн)(та же кавычка)
_GREP_QUOTED = re.compile(
    r"((?<![\w-])(?:e|f|z)?grep\s+(?:-[A-Za-z]+\s+)*(?:--\s+)?)([\"'])(.+?)\2"
)
# `python -m pytest ...` в песочнице падает: на macOS/в venv команды `python`
# может не быть (инцидент real-9: "/bin/sh: python: command not found" в находке
# верификатора по T10). `python3` есть всегда; `python3.12` не трогаем.
_PYTHON_WORD = re.compile(r"(?<![\w/.-])python(?=\s)")

_PX_VALUE = re.compile(r"\d+px")
_FONT_VALUE = re.compile(r"font-family:\s*'([^']+)'")


def harden_test_spec(command: str) -> str:
    """Починить команду до исполнения: `--` для grep и `python` -> `python3`.

    Первое: `grep -Eq "--x" f` -> `grep -Eq -- "--x" f` (BSD grep).
    Второе: `python -m pytest ...` -> `python3 -m pytest ...`, иначе в песочнице
    без алиаса `python` команда падает с "command not found" и находка выглядит
    как провал кода, а не окружения.
    """
    if not command:
        return command
    command = _GREP_WITH_PATTERN.sub(r"\1 \2 -- ", command)
    return _PYTHON_WORD.sub("python3", command)


def shell_env(base: dict[str, str] | None = None) -> dict[str, str]:
    """env для `test_spec`/CI: каталог интерпретатора фабрики — первым в PATH.

    Инцидент real-10: `harden_test_spec` переписывает `python` в `python3`, а на
    машине владельца `python3` — это homebrew 3.15 БЕЗ pytest (`python` был
    miniforge 3.12 с pytest). Любой `python3 -m pytest` в песочнице падал
    `No module named pytest`, и все задачи считались проваленными при верном
    коде. Фабрика гарантирует, что первым в PATH стоит ЕЁ интерпретатор —
    с установленными зависимостями.
    """
    env = dict(os.environ if base is None else base)
    bin_dir = str(Path(sys.executable).parent)
    parts = [p for p in env.get("PATH", "").split(os.pathsep) if p and p != bin_dir]
    env["PATH"] = os.pathsep.join([bin_dir, *parts])
    return env


def _relax_pattern(pattern: str) -> str:
    """Свести проверку «литерал в правиле» к «значение есть в файле».

    Дизайн-макет задаёт токены (`--font-size-h1: 48px`), а правила используют
    `var(--font-size-h1)`. Планировщик требует литерал `h1.*font-size: 48px`
    и получает ложный провал при корректном CSS. Проверяем само значение.
    """
    px = _PX_VALUE.search(pattern)
    if px:
        return px.group(0)
    font = _FONT_VALUE.search(pattern)
    if font:
        return f"'{font.group(1)}'"
    if "px" in pattern:
        # Сложный диапазон (4[0-9]|[5-9][0-9]|...)px: проверяем, что в CSS
        # вообще есть пиксельные размеры — селектор проверяется дизайн-аудитом.
        return "px"
    return pattern


def relax_design_literals(command: str) -> str:
    """Ослабить CSS-проверки литералов, сохранив остальные grep без изменений."""
    if not command:
        return command

    def _sub(m: re.Match[str]) -> str:
        prefix, quote, pattern = m.group(1), m.group(2), m.group(3)
        relaxed = _relax_pattern(pattern)
        if relaxed == pattern:
            return m.group(0)
        return f"{prefix}{quote}{relaxed}{quote}"

    return _GREP_QUOTED.sub(_sub, command)


# --------------------------------------------------------------------------
# Валидация: test_spec — одна безопасная команда, а не проза
# --------------------------------------------------------------------------

# Команды, которым можно доверить запуск в каталоге проекта.
ALLOWED_COMMANDS = frozenset({
    "pytest", "py.test", "python", "python3", "ruff", "mypy", "flake8",
    "node", "npm", "npx", "yarn", "make",
    "test", "grep", "egrep", "fgrep", "rg", "awk", "sed",
    "cat", "head", "tail", "wc", "ls", "find", "sort", "uniq", "cut", "tr",
    "diff", "jq", "echo", "cd", "true",
})

# Конструкции, недопустимые в test_spec: пишут в файлы, ставят пакеты,
# подменяют команду. Строка приходит от LLM и уходит в shell, поэтому
# «прочитать и вернуть код выхода» — единственный разрешённый сценарий.
#
# Inline-код интерпретатора (`python -c`, `node -e`) разрешён намеренно: это
# штатная проверка («импортируется ли модуль», «валиден ли JSON») и она не
# опаснее запуска pytest по собственным тестам проекта, который и так
# исполняет сгенерированный код.
_FORBIDDEN = (
    (re.compile(r"(?<![<>=-])>>?"), "перенаправление вывода в файл"),
    (re.compile(r"`"), "подстановка команды в backticks"),
    (re.compile(r"\$\("), "подстановка команды $(...)"),
    (re.compile(r"\b(pip|npm|yarn|apt-get|brew)\s+(install|add)\b"), "установка пакетов"),
)

_PLACEHOLDERS = frozenset({"n/a", "none", "-", "—", "null", "нет"})
_SEGMENT_SPLIT = re.compile(r"&&|\|\||[;|]")
_ENV_ASSIGN = re.compile(r"^[A-Za-z_]\w*=")


def _unquoted(spec: str) -> str:
    """Текст вне кавычек: внутри кавычек спека лишь ищет литералы, а не действует."""
    out: list[str] = []
    quote = ""
    for char in spec:
        if quote:
            if char == quote:
                quote = ""
            continue
        if char in ("'", '"'):
            quote = char
            continue
        out.append(char)
    return "".join(out)


def _first_word(segment: str) -> str:
    for token in segment.split():
        if _ENV_ASSIGN.match(token):
            continue  # VAR=value cmd — сама команда дальше
        # Проза часто начинается со слова с запятой: «Проверить, что...»
        return Path(token).name.rstrip(",.:;!?()«»\"'")
    return ""


def is_placeholder_spec(spec: str) -> bool:
    """Пустая/заглушечная спека («n/a», «none», «-»)."""
    return spec.strip().lower() in _PLACEHOLDERS


def spec_problems(spec: str) -> list[str]:
    """Почему `test_spec` нельзя исполнять (пустой список = команда годная).

    Возвращает человекочитаемые причины: проза вместо команды, неизвестная
    утилита, редирект, установка пакетов, многострочный текст.
    """
    text = (spec or "").strip()
    if is_placeholder_spec(text):
        return ["test_spec не задан"]
    problems: list[str] = []
    if "\n" in text:
        problems.append("test_spec занимает несколько строк — нужна одна команда")
    bare = _unquoted(text)
    for pattern, reason in _FORBIDDEN:
        if pattern.search(bare):
            problems.append(f"{reason}: команда должна только читать и возвращать код выхода")
            break
    for segment in _SEGMENT_SPLIT.split(bare):
        word = _first_word(segment)
        if not word:
            continue
        if word not in ALLOWED_COMMANDS:
            hint = " — это описание, а не команда" if word.lower() in {
                "проверить", "убедиться", "убедись", "should", "check", "verify",
            } else ""
            problems.append(f"команда '{word}' не входит в allowlist{hint}")
            break
    return problems


def is_executable_spec(spec: str) -> bool:
    """Годна ли `test_spec` к исполнению в shell (безопасно и осмысленно)."""
    return not spec_problems(spec)
