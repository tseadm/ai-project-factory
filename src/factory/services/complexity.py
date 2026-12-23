"""Сложность продукта по фактам кода, а не по числу зелёных тестов (L54).

Пятая стена разбора «почему фабрика делает простое, но не сложное» — измерение.
Единственной мерой готовности было «сколько `test_spec` зелёные», и она врёт:
лендинг из одного `index.html` с двадцатью проверками `test -f index.html`
выглядит ровно так же успешно, как продукт из двадцати модулей. Зелёный тест
говорит «команда вернула 0», а не «продукт сложный».

Сложность здесь — свойство кода, которое считается без LLM и без сети:

  * `modules` — модули продукта (без тестов, конфигов и вендоров);
  * `contracts` — связи между модулями: кто кого импортирует (роуты → сервисы →
    модели). Это и есть швы, по которым продукт собирается;
  * `broken` — нарушенные контракты: импорты локальных имён, которых в этих
    модулях нет (`import_audit`);
  * `e2e` — сценарии, которые ходят через несколько модулей разом: HTTP-клиент
    приложения (`TestClient`, `httpx`, `requests`) или браузер (playwright), а
    также файлы с именем сценария (`e2e`, `test_flow`, `test_smoke`);
  * `tests` — все тестовые функции проекта. Считаются, чтобы честно сравнить с
    `e2e`, но мерой сложности НЕ являются.

Вердикт `confirmed` — контракты есть, они не нарушены и есть хотя бы один
сквозной сценарий. Иначе продукт признан простым, и причина названа: один
модуль, модули не связаны, контракты разорваны или сценариев нет.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from factory.services.import_audit import missing_imports
from factory.services.symbol_index import build_index

CODE_SUFFIXES = frozenset({".py", ".js", ".mjs", ".cjs", ".ts", ".tsx", ".jsx"})
JS_SUFFIXES = frozenset({".js", ".mjs", ".cjs", ".ts", ".tsx", ".jsx"})
TEST_DIRS = frozenset({"tests", "test", "__tests__", "e2e", "integration"})

PY_TEST_FUNC = re.compile(r"^\s*(?:async\s+)?def\s+test_\w+", re.MULTILINE)
JS_TEST_CASE = re.compile(r"^\s*(?:it|test)\s*\(", re.MULTILINE)

# Чем сквозной сценарий отличается от юнит-теста: он поднимает приложение
# целиком (HTTP-клиент) или открывает страницу в браузере.
E2E_MARKERS = (
    "testclient",
    "asgi_lifespan",
    "httpx.",
    "requests.get(",
    "requests.post(",
    "sync_playwright",
    "async_playwright",
    "page.goto(",
)
E2E_PATH_MARKERS = ("e2e", "test_flow", "test_full", "test_smoke", "test_integration")


@dataclass(frozen=True)
class ComplexityReport:
    """Замер сложности продукта: факты кода и вердикт с причиной."""

    modules: int = 0
    contracts: int = 0
    broken: int = 0
    e2e: int = 0
    tests: int = 0
    confirmed: bool = False
    notes: tuple[str, ...] = ()

    def as_dict(self) -> dict[str, Any]:
        return {
            "modules": self.modules,
            "contracts": self.contracts,
            "broken": self.broken,
            "e2e": self.e2e,
            "tests": self.tests,
            "confirmed": self.confirmed,
            "notes": list(self.notes),
        }

    def as_line(self) -> str:
        """Строка для отчёта владельцу (без LLM)."""
        head = (
            f"модулей {self.modules}, связей между ними {self.contracts}, "
            f"e2e-сценариев {self.e2e}, тестовых функций {self.tests}"
        )
        if self.confirmed:
            return f"{head} — сложность подтверждена: контракты целы, сценарии сквозные"
        why = "; ".join(self.notes[:2]) or "оснований для сложности нет"
        return f"{head} — сложность НЕ подтверждена: {why}"


def _is_code(rel: str) -> bool:
    return Path(rel).suffix.lower() in CODE_SUFFIXES


def _is_test_path(rel: str) -> bool:
    """Тестовый файл: лежит в каталоге тестов или назван как тест."""
    path = Path(rel)
    if any(part.lower() in TEST_DIRS for part in path.parts[:-1]):
        return True
    name = path.name.lower()
    if name.startswith("test_"):
        return True
    return name.endswith((
        "_test.py", ".test.ts", ".test.tsx", ".test.js", ".test.jsx",
        ".spec.ts", ".spec.tsx", ".spec.js",
    ))


def _read(path: Path) -> str:
    try:
        return path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return ""


def _test_cases(rel: str, text: str) -> int:
    """Сколько тестовых функций (сценариев) в файле."""
    if Path(rel).suffix.lower() in JS_SUFFIXES:
        return len(JS_TEST_CASE.findall(text))
    return len(PY_TEST_FUNC.findall(text))


def measure_complexity(workdir: Path | str) -> ComplexityReport:
    """Посчитать сложность продукта по его коду (детерминированно, без запуска)."""
    root = Path(workdir)
    if not root.is_dir():
        return ComplexityReport(notes=("каталога проекта нет — мерить нечего",))

    modules = build_index(root)
    product = [m for m in modules if _is_code(m.path) and not _is_test_path(m.path)]
    product_paths = {m.path for m in product}
    contracts = sum(
        1 for module in product for edge in module.imports if edge.target in product_paths
    )

    tests = 0
    e2e = 0
    for module in modules:
        if not _is_code(module.path) or not _is_test_path(module.path):
            continue
        text = _read(root / module.path)
        cases = _test_cases(module.path, text)
        tests += cases
        low_path = module.path.lower()
        low_text = text.lower()
        if any(mark in low_path for mark in E2E_PATH_MARKERS) or any(
            mark in low_text for mark in E2E_MARKERS
        ):
            e2e += cases

    gaps = missing_imports(root)
    broken = len(gaps)
    confirmed = len(product) >= 2 and contracts >= 1 and broken == 0 and e2e >= 1

    notes: list[str] = []
    if len(product) < 2:
        notes.append(
            f"модулей продукта {len(product)}: связей между модулями нет, "
            "сложности не из чего состоять"
        )
    elif contracts == 0:
        notes.append(
            "модули есть, но они не импортируют друг друга — это набор файлов, а не продукт"
        )
    if broken:
        notes.append(f"нарушенных контрактов {broken}: {gaps[0]}")
    if e2e == 0:
        notes.append("e2e-сценариев нет: тесты проверяют файлы и функции по отдельности")
    if tests and e2e < tests:
        notes.append(f"из {tests} тестовых функций сквозных {e2e}")

    return ComplexityReport(
        modules=len(product),
        contracts=contracts,
        broken=broken,
        e2e=e2e,
        tests=tests,
        confirmed=confirmed,
        notes=tuple(notes),
    )
