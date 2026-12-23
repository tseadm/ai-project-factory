"""L48: манифест зависимостей приложения — по факту импортов, без LLM и сети.

Приложение без `requirements.txt` (или с неполным манифестом) на деплое падает
на сборке (`pip install -r requirements.txt`), а тесты в CI зелёные только
потому, что пакет случайно стоит в окружении фабрики. Здесь проверяем:

  * состав сторонних импортов (stdlib, локальные модули и dev-инструменты — нет);
  * сверку с `requirements.txt` (по нормализованному имени и по карте
    «модуль → дистрибутив»);
  * авто-фикс манифеста с ТОЧНОЙ установленной версией — и честный `unresolved`
    вместо выдуманной версии;
  * проверку `deps` в проектном CI.
"""

from __future__ import annotations

from importlib import metadata
from pathlib import Path

from factory.services.deps_manifest import (
    REQUIREMENTS_FILE,
    autofix_requirements,
    declared_requirements,
    external_imports,
    missing_requirements,
    requirements_block,
)
from factory.services.project_check import detect_checks, run_project_checks

FAKE_PACKAGE = "definitely_not_installed_pkg_l48"


def _write(root: Path, name: str, content: str) -> Path:
    path = root / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content, encoding="utf-8")
    return path


def test_external_imports_skip_stdlib_local_and_dev(tmp_path):
    _write(tmp_path, "app/main.py", "import os\nimport fastapi\nfrom app.utils import x\n")
    _write(tmp_path, "app/utils.py", "def x():\n    return 1\n")
    _write(tmp_path, "tests/test_api.py", "import pytest\nimport fastapi\n")

    found = external_imports(tmp_path)

    assert set(found) == {"fastapi"}
    assert "app/main.py" in found["fastapi"]
    assert "tests/test_api.py" in found["fastapi"]


def test_missing_requirements_lists_undeclared(tmp_path):
    _write(tmp_path, "app/main.py", "import httpx\n")

    assert missing_requirements(tmp_path) == ["httpx"]

    _write(tmp_path, REQUIREMENTS_FILE, "httpx\n")
    assert missing_requirements(tmp_path) == []


def test_declared_name_matches_module_and_distribution(tmp_path):
    """`yaml` объявляется дистрибутивом `PyYAML`, `PIL` — `Pillow`."""
    _write(tmp_path, "app/main.py", "import yaml\nfrom PIL import Image\n")
    _write(tmp_path, REQUIREMENTS_FILE, "PyYAML==6.0.1\npillow>=10\n")

    assert declared_requirements(tmp_path) == {"pyyaml", "pillow"}
    assert missing_requirements(tmp_path) == []


def test_autofix_creates_manifest_with_installed_versions(tmp_path):
    _write(tmp_path, "app/main.py", "import httpx\n")
    version = metadata.version("httpx")

    result = autofix_requirements(tmp_path)

    assert result.created and result.ok
    assert result.added == [f"httpx=={version}"]
    text = (tmp_path / REQUIREMENTS_FILE).read_text(encoding="utf-8")
    assert f"httpx=={version}" in text
    assert missing_requirements(tmp_path) == []

    again = autofix_requirements(tmp_path)
    assert not again.added and again.note() == "", "повторный проход ничего не дописывает"


def test_autofix_keeps_existing_lines(tmp_path):
    _write(tmp_path, "app/main.py", "import httpx\n")
    _write(tmp_path, REQUIREMENTS_FILE, "fastapi\n")

    autofix_requirements(tmp_path)

    lines = (tmp_path / REQUIREMENTS_FILE).read_text(encoding="utf-8").splitlines()
    assert lines[0] == "fastapi"
    assert any(line.startswith("httpx==") for line in lines)
    assert declared_requirements(tmp_path) == {"fastapi", "httpx"}


def test_autofix_does_not_invent_versions(tmp_path):
    """Пакета нет в окружении — версия не выдумывается, долг честно попадает в отчёт."""
    _write(tmp_path, "app/main.py", f"import {FAKE_PACKAGE}\n")

    result = autofix_requirements(tmp_path)

    assert result.unresolved == [FAKE_PACKAGE]
    assert not result.ok
    assert not result.added
    assert not (tmp_path / REQUIREMENTS_FILE).exists()
    assert FAKE_PACKAGE in result.note()


def test_requirements_block_lists_undeclared_imports(tmp_path):
    _write(tmp_path, "app/main.py", "import httpx\n")

    block = requirements_block(tmp_path)

    assert "httpx" in block
    assert REQUIREMENTS_FILE in block


# ------------------------------------------------------------------ проектный CI

def test_deps_check_flags_undeclared_import(tmp_path):
    root = tmp_path / "proj"
    _write(root, "app/main.py", "import httpx\n")

    assert "deps" in detect_checks(root)
    result = run_project_checks(root, kinds=["deps"])

    assert not result.ok
    assert result.kind == "deps"
    assert "httpx" in result.detail


def test_deps_check_green_when_manifest_declares(tmp_path):
    root = tmp_path / "proj"
    _write(root, "app/main.py", "import httpx\n")
    _write(root, REQUIREMENTS_FILE, "httpx==0.28.1\n")

    result = run_project_checks(root, kinds=["deps"])

    assert result.ok, result.detail


def test_deps_check_not_detected_for_stdlib_only_project(tmp_path):
    root = tmp_path / "proj"
    _write(root, "app/main.py", "import os\n\nVALUE = 1\n")

    assert "deps" not in detect_checks(root)
