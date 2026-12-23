"""План файлов задачи и пофайловая запись (L50).

Один ответ модели ограничен `max_tokens` (8192 по умолчанию), а исполнитель
просил вернуть ПОЛНОЕ содержимое ВСЕХ файлов задачи одним JSON. На real-10
ответ обрезался, JSON рвался, и ретрай просил то же самое — объём задачи
упирался в один вызов модели, а не в её умение писать код.

Здесь задача делится на два шага:

  1. дешёвый план файлов — путь + назначение (десяток строк JSON);
  2. по одному вызову на файл: у каждого свой бюджет ответа, свои попытки и
     проверка синтаксиса до записи на диск. Ошибка в пятом файле не переписывает
     первые четыре, а модуль на 700 строк физически влезает в ответ.

Модуль держит только детерминированную часть — схемы ответа, чистку путей,
порядок файлов и тексты промптов. Вызовы LLM и запись на диск остаются в
исполнителе.
"""

from __future__ import annotations

import re

from pydantic import BaseModel, Field

#: Больше файлов в одну задачу не отдаём: план из тридцати файлов — это не
#: задача, а весь продукт, и резать его должен планировщик.
MAX_FILES_PER_TASK = 14

#: Назначение файла в плане — одна строка, а не абзац рассуждений.
MAX_PURPOSE_CHARS = 200

#: Сколько символов текущего файла показать модели, когда файл уже есть.
EXISTING_FILE_CHARS = 3000

#: Сколько существующих файлов репозитория перечислить в промпте плана.
MAX_EXISTING_LISTED = 120

# `http://…`, `file://…` — не путь файла продукта.
_SCHEME_RE = re.compile(r"^[a-z][a-z0-9+.-]*://")
# Выход из каталога проекта запрещён и здесь, и в `write_files()`.
_BAD_PATH_RE = re.compile(r"(^|/)\.\.(/|$)")


class FilePlanItem(BaseModel):
    """Один файл задачи: путь и зачем он нужен."""

    path: str = ""
    purpose: str = ""


class FilePlan(BaseModel):
    """План файлов задачи — первый, самый дешёвый ответ модели (L50)."""

    files: list[FilePlanItem] = Field(default_factory=list)


class OneFile(BaseModel):
    """Ответ на вызов «напиши один файл» (L50)."""

    path: str = ""
    content: str = ""


def clean_relative_path(raw: str) -> str:
    """Путь файла из ответа модели: относительный, без «./», «/» и «..».

    Пустая строка означает «путь непригоден» (абсолютный, с «..», каталог,
    ссылка). Вернуть путь как прислали нельзя: `write_files()` отвергнет его
    исключением уже после того, как модель потратила весь ответ.
    """
    text = str(raw or "").strip().strip("`'\"")
    if not text or _SCHEME_RE.match(text):
        return ""
    text = text.replace("\\", "/")
    while text.startswith("./"):
        text = text[2:]
    text = text.lstrip("/").rstrip()
    if not text or text.endswith("/") or _BAD_PATH_RE.search(text):
        return ""
    return text


def _clean_purpose(raw: str) -> str:
    return " ".join(str(raw or "").split())[:MAX_PURPOSE_CHARS]


def normalize_plan(
    plan: FilePlan,
    required: set[str] | None = None,
    limit: int = MAX_FILES_PER_TASK,
) -> list[FilePlanItem]:
    """План файлов: чистые уникальные пути плюс обязательные файлы из test_spec.

    Модель забывает файл, который test_spec проверяет через `test -f`, или
    называет один путь дважды. Обязательные файлы дописываются детерминированно
    и остаются в плане, даже если лимит уже выбран: без них задача провалится
    на пустом месте.
    """
    seen: dict[str, FilePlanItem] = {}
    for item in plan.files:
        path = clean_relative_path(item.path)
        if not path or path in seen:
            continue
        seen[path] = FilePlanItem(path=path, purpose=_clean_purpose(item.purpose))
    for raw in sorted(required or ()):
        path = clean_relative_path(raw)
        if path and path not in seen:
            seen[path] = FilePlanItem(
                path=path, purpose="обязательный файл из test_spec",
            )
    ordered = list(seen.values())
    if len(ordered) <= limit:
        return ordered
    head = ordered[:limit]
    have = {item.path for item in head}
    missing = [
        item for item in ordered
        if item.path in (required or set()) and item.path not in have
    ]
    if not missing:
        return head
    keep = head[: max(0, limit - len(missing))]
    return [*keep, *missing[:limit]]


def plan_files_prompt(
    task_text: str,
    required: set[str] | None = None,
    existing: list[str] | None = None,
    limit: int = MAX_FILES_PER_TASK,
) -> str:
    """Промпт первого шага: какие файлы задача создаёт или меняет."""
    parts = [
        "Ты пишешь ОДНУ задачу продукта. Сначала — короткий план файлов; "
        "каждый файл будет запрошен отдельным вызовом, поэтому план должен "
        "быть точным списком путей, а не рассуждением.",
        f"=== ЗАДАЧА ===\n{task_text}",
    ]
    paths = sorted({p for p in (clean_relative_path(r) for r in (required or ())) if p})
    if paths:
        parts.append(
            "=== ОБЯЗАТЕЛЬНЫЕ ФАЙЛЫ ИЗ test_spec ===\n"
            + "\n".join(f"  * {p}" for p in paths)
            + "\nЭти пути обязаны попасть в план именно такими."
        )
    files = [p for p in (existing or []) if p][:MAX_EXISTING_LISTED]
    if files:
        parts.append(
            "=== ФАЙЛЫ, КОТОРЫЕ УЖЕ ЕСТЬ В РЕПОЗИТОРИИ ===\n"
            + "\n".join(f"  * {p}" for p in files)
            + "\nСуществующий файл правим, а не создаём заново под другим именем."
        )
    parts.append(
        "Верни JSON: {\"files\": [{\"path\": \"относительный/путь.py\", "
        "\"purpose\": \"одно предложение — что делает файл\"}]}.\n"
        f" - не больше {limit} файлов: задача — вертикальный срез, а не весь продукт;\n"
        " - путь относительный, без ведущего «/», без «./» и без «..»;\n"
        " - только файлы, нужные этой задаче и её проверкам: не добавляй "
        "файлы «на будущее» и не перечисляй документацию;\n"
        " - порядок: сначала то, от чего зависят остальные (модели, схемы, "
        "конфигурация), потом потребители (роуты, экраны), тесты — последними."
    )
    return "\n\n".join(parts)


def one_file_prompt(  # noqa: PLR0913 — контекст файла собирается из готовых блоков
    task_text: str,
    item: FilePlanItem,
    *,
    plan: list[FilePlanItem] | None = None,
    written: dict[str, str] | None = None,
    current: str = "",
    rules: str = "",
    siblings: str = "",
    index: int = 1,
    total: int = 1,
) -> str:
    """Промпт на ОДИН файл: свой бюджет ответа, свой контекст, свой ретрай."""
    path = clean_relative_path(item.path)
    parts = [
        f"=== ЗАДАЧА ===\n{task_text}",
        f"=== ФАЙЛ {index} ИЗ {total} ===\n{path}",
    ]
    purpose = _clean_purpose(item.purpose)
    if purpose:
        parts.append(f"НАЗНАЧЕНИЕ ФАЙЛА: {purpose}")
    others = [
        f"  * {i.path} — {_clean_purpose(i.purpose) or 'без описания'}"
        for i in (plan or []) if clean_relative_path(i.path) != path
    ]
    if others:
        parts.append(
            "=== ОСТАЛЬНЫЕ ФАЙЛЫ ЗАДАЧИ (их пишет отдельный вызов) ===\n"
            + "\n".join(others[:MAX_FILES_PER_TASK])
            + "\nНе пиши их код здесь и не дублируй их логику: только то, что "
            "нужно ЭТОМУ файлу (импорт вида `from x import y`)."
        )
    done = sorted(p for p in (written or {}) if p != path)
    if done:
        parts.append(
            "=== УЖЕ ЗАПИСАННЫЕ ФАЙЛЫ ЗАДАЧИ ===\n"
            + "\n".join(f"  * {p}" for p in done)
            + "\nИмпортируй из них ровно те имена, которые они объявляют."
        )
    if siblings:
        parts.append(siblings)
    if current.strip():
        parts.append(
            f"=== ТЕКУЩЕЕ СОДЕРЖИМОЕ ЭТОГО ФАЙЛА "
            f"(не больше {EXISTING_FILE_CHARS} символов) ===\n"
            f"{current[:EXISTING_FILE_CHARS]}\n"
            "Файл уже есть: верни его ПОЛНОЕ новое содержимое, сохранив "
            "существующую логику, имена и публичный интерфейс."
        )
    if rules:
        parts.append(rules)
    parts.append(
        "Верни JSON: {\"path\": \"<этот же путь>\", \"content\": \"<ПОЛНОЕ "
        "содержимое файла>\"}.\n"
        " - content — файл целиком, от первой до последней строки; не сокращай "
        "и не заканчивай многоточием;\n"
        " - никаких TODO и заглушек вместо логики;\n"
        " - файл должен быть синтаксически валидным сам по себе."
    )
    return "\n\n".join(p for p in parts if p)
