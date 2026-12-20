"""Прод-обвязка фабрики (L26): dev-зависимости, Dockerfile, Makefile, CI-воркфлоу.

Тесты не запускают docker и не ходят в сеть — они стерегут контракт обвязки:
файлы есть, в них есть линт/тесты/дымовой прогон, команды совпадают с тем,
что видит пользователь (`factory demo`), а секреты не уезжают в образ.
Иначе обвязка тихо устаревает вместе с командами.
"""

from __future__ import annotations

import re
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]


def _text(name: str) -> str:
    path = ROOT / name
    assert path.is_file(), f"нет {name} в корне проекта"
    return path.read_text(encoding="utf-8")


def _dev_extras() -> str:
    pyproject = _text("pyproject.toml")
    section = pyproject.split("[project.optional-dependencies]", 1)[1]
    return section.split("[project.scripts]", 1)[0]


def test_dev_extras_include_ruff_so_ci_lint_is_reproducible():
    dev = _dev_extras()
    assert "ruff" in dev, "ruff должен ставиться вместе с dev-зависимостями"
    assert "pytest" in dev


def test_dockerfile_builds_the_package_and_runs_as_non_root():
    dockerfile = _text("Dockerfile")
    assert "pip install" in dockerfile, "образ обязан ставить сам пакет, а не только зависимости"
    assert "COPY src" in dockerfile
    assert "EXPOSE 8000" in dockerfile
    assert "USER factory" in dockerfile, "сервис не должен работать под root"
    cmd = dockerfile.split("CMD", 1)[1]
    assert "factory" in cmd and "web" in cmd


def test_dockerfile_healthcheck_probes_the_real_endpoint():
    dockerfile = _text("Dockerfile")
    assert "/api/health" in dockerfile
    # Эндпоинт, который дёргает HEALTHCHECK, действительно есть в приложении.
    web = _text("src/factory/web/app.py")
    assert '"/api/health"' in web


def test_dockerfile_keeps_factory_data_inside_the_volume():
    dockerfile = _text("Dockerfile")
    assert 'VOLUME ["/data"]' in dockerfile
    assert "FACTORY_WORKDIR_ROOT=/data/projects" in dockerfile
    assert "FACTORY_GATES_DIR=/data/gates" in dockerfile
    assert "FACTORY_CHECKPOINT_DB_PATH=/data/checkpoints.sqlite3" in dockerfile
    assert "FACTORY_ENV=prod" in dockerfile


def test_dockerignore_keeps_secrets_and_live_data_out_of_the_image():
    ignore = _text(".dockerignore")
    entries = {ln.strip() for ln in ignore.splitlines() if ln.strip() and not ln.startswith("#")}
    assert ".env" in entries
    assert "data/" in entries, "живые данные фабрики не должны вшиваться в образ"
    assert ".git" in entries


@pytest.mark.parametrize(
    "target",
    ["install-dev", "install-check", "lint", "lint-fix", "test", "smoke", "web", "docker-build"],
)
def test_makefile_exposes_the_expected_targets(target: str):
    makefile = _text("Makefile")
    assert re.search(rf"^{re.escape(target)}:", makefile, re.M), f"нет цели make {target}"


@pytest.mark.parametrize("target", ["smoke", "demo", "web"])
def test_makefile_checks_install_before_running_the_cli(target: str):
    """Без `make install-dev` CLI падает с ModuleNotFoundError — лучше явная подсказка."""
    makefile = _text("Makefile")
    assert re.search(rf"^{target}:.*install-check", makefile, re.M)


def test_makefile_smoke_uses_mock_and_isolated_data():
    makefile = _text("Makefile")
    smoke = makefile.split("\nsmoke:", 1)[1].split("\n\n", 1)[0]
    assert "FACTORY_AUTO_APPROVE_GATES=true" in smoke
    assert "FACTORY_LLM_BACKEND=mock" in smoke
    assert "FACTORY_REALITY_LIVE_SEARCH=false" in smoke, "дымовой прогон не должен ходить в сеть"
    assert ".smoke/" in smoke, "дымовой прогон не должен трогать живые data/"


def test_makefile_test_needs_no_manual_pythonpath():
    pyproject = _text("pyproject.toml")
    assert 'pythonpath = ["src"]' in pyproject
    makefile = _text("Makefile")
    test_line = makefile.split("\ntest:", 1)[1].split("\n\n", 1)[0]
    assert "PYTHONPATH" not in test_line


def test_ci_workflow_runs_lint_tests_and_smoke_on_supported_pythons():
    ci = _text(".github/workflows/ci.yml")
    assert "ruff check src tests" in ci
    assert "pytest" in ci
    assert 'pip install -e ".[dev]"' in ci
    assert "FACTORY_AUTO_APPROVE_GATES" in ci
    assert "3.11" in ci and "3.12" in ci, "CI должен покрывать обе поддерживаемые версии"


def test_ci_smoke_calls_the_same_command_as_the_user():
    ci = _text(".github/workflows/ci.yml")
    assert "factory demo" in ci
    pyproject = _text("pyproject.toml")
    assert 'factory = "factory.cli:app"' in pyproject
    # CLI-команда demo существует и требует auto-approve — иначе смоук упадёт на гейте.
    cli = _text("src/factory/cli.py")
    assert "@app.command()\ndef demo()" in cli
    assert "FACTORY_AUTO_APPROVE_GATES" in cli


def test_ci_also_builds_the_docker_image():
    ci = _text(".github/workflows/ci.yml")
    assert "docker build" in ci
