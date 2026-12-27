"""L102: публичный лендинг и деплой — то, что можно проверить без сети.

Тесты держат три вещи, которые легко сломать незаметно:

1. `requirements.txt` не расходится с `pyproject.toml` — иначе платформа
   поставит не тот набор пакетов, и стенд упадёт на импорте;
2. демо-точка входа `api/index.py` поднимает приложение в демо-профиле
   (`mock`-модель, запись только в `/tmp`) и не тащит секреты;
3. лендинг самодостаточен: ни одного внешнего скрипта/шрифта — страница
   должна открываться там, где CDN недоступен.
"""

from __future__ import annotations

import json
import re
import subprocess
import sys
import tomllib
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


def _dep_name(spec: str) -> str:
    """Имя пакета без версии и маркеров: `fastapi>=0.111.0` → `fastapi`."""
    return re.split(r"[<>=!~\[;]", spec.strip(), maxsplit=1)[0].strip().lower()


def _pyproject_deps() -> set[str]:
    data = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    return {_dep_name(s) for s in data["project"]["dependencies"]}


def _requirements_deps() -> set[str]:
    lines = (ROOT / "requirements.txt").read_text(encoding="utf-8").splitlines()
    return {
        _dep_name(line)
        for line in lines
        if line.strip() and not line.strip().startswith("#")
    }


class TestRequirements:
    def test_requirements_matches_pyproject(self):
        """Платформы ставят по requirements.txt — он обязан совпадать с pyproject."""
        assert _requirements_deps() == _pyproject_deps()

    def test_no_dev_tools_in_runtime_requirements(self):
        """pytest/ruff не нужны в рантайме: меньше сборка — быстрее холодный старт."""
        assert not {"pytest", "ruff"} & _requirements_deps()


class TestVercelConfig:
    def test_rewrites_every_path_into_the_function(self):
        cfg = json.loads((ROOT / "vercel.json").read_text(encoding="utf-8"))
        sources = {r["source"] for r in cfg["rewrites"]}
        assert "/(.*)" in sources
        assert cfg["rewrites"][0]["destination"] == "/api"

    def test_the_function_brings_the_sources_with_it(self):
        cfg = json.loads((ROOT / "vercel.json").read_text(encoding="utf-8"))
        fn = cfg["functions"]["api/index.py"]
        assert fn["includeFiles"] == "src/**"
        assert fn["runtime"].startswith("python3")

    def test_secrets_are_excluded_from_the_bundle(self):
        ignore = (ROOT / ".vercelignore").read_text(encoding="utf-8").splitlines()
        ignored = {line.strip() for line in ignore if line.strip().startswith((".env", "data"))}
        assert ".env" in ignored
        assert ".env.real" in ignored
        assert "data" in ignored


class TestDemoEntrypoint:
    def test_demo_profile_is_set_there_not_in_the_panel(self):
        src = (ROOT / "api" / "index.py").read_text(encoding="utf-8")
        assert 'setdefault("FACTORY_LLM_BACKEND", "mock")' in src
        assert 'setdefault("FACTORY_ENV", "dev")' in src

    def test_storage_goes_to_the_only_writable_dir(self):
        src = (ROOT / "api" / "index.py").read_text(encoding="utf-8")
        assert 'DEMO_ROOT = Path("/tmp/factory-demo")' in src
        assert "FACTORY_CHECKPOINT_DB_PATH" in src
        assert "FACTORY_WORKDIR_ROOT" in src

    def test_importing_the_entrypoint_gives_a_live_app(self):
        """Реальный импорт в отдельном процессе: env не должен течь в тесты."""
        code = (
            "import json, sys; sys.path.insert(0, '.');"
            "import api.index as demo;"
            "import os;"
            "print(json.dumps({'routes': len(demo.app.routes),"
            " 'backend': os.environ.get('FACTORY_LLM_BACKEND'),"
            " 'db': os.environ.get('FACTORY_CHECKPOINT_DB_PATH', '')}))"
        )
        out = subprocess.run(  # noqa: S603 — свой же интерпретатор, аргументы фиксированы
            [sys.executable, "-c", code],
            cwd=str(ROOT),
            capture_output=True,
            text=True,
            timeout=120,
        )
        assert out.returncode == 0, out.stderr[-2000:]
        payload = json.loads(out.stdout.strip().splitlines()[-1])
        assert payload["routes"] > 50
        assert payload["backend"] == "mock"
        assert payload["db"].startswith("/tmp/factory-demo")


class TestLanding:
    def _index(self) -> str:
        return (ROOT / "landing" / "index.html").read_text(encoding="utf-8")

    def test_the_page_says_what_it_is_and_how_to_get_it(self):
        html = self._index()
        assert "<title>" in html
        assert "AI Project Factory" in html
        assert "Запросить доступ" in html
        assert "Честные границы" in html

    def test_no_external_assets(self):
        """Ни шрифтов, ни скриптов с CDN: страница должна жить без интернета."""
        html = self._index()
        assert "<script" not in html.lower()
        assert not re.search(r'(src|href)="https?://', html)

    def test_the_pipeline_and_numbers_are_honest(self):
        html = self._index()
        for node in ("ideation", "pitch", "design", "execution", "release", "strategy"):
            assert node in html
        assert "3678" in html

    def test_the_real_design_preview_is_shipped(self):
        demo = ROOT / "landing" / "demo" / "design-preview.html"
        assert demo.is_file()
        body = demo.read_text(encoding="utf-8")
        assert "<html" in body and "color-primary" in body

    def test_netlify_publishes_the_landing_folder(self):
        toml = (ROOT / "landing" / "netlify.toml").read_text(encoding="utf-8")
        assert 'publish = "."' in toml


class TestLaunchKit:
    def test_the_launch_doc_keeps_the_honest_parts(self):
        doc = (ROOT / "docs" / "LAUNCH.md").read_text(encoding="utf-8")
        assert "Позиционирование" in doc
        assert "Чего не обещаем" in doc
        assert "Product Hunt" in doc


def _stand_module():
    """Загрузить `scripts/demo_stand.py` как модуль — он не часть пакета."""
    import importlib.util

    path = ROOT / "scripts" / "demo_stand.py"
    spec = importlib.util.spec_from_file_location("demo_stand", path)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class TestDemoStand:
    """Стенд на этой машине (и туннель) — та же гигиена, что у serverless-точки."""

    def test_the_stand_script_exists(self):
        assert (ROOT / "scripts" / "demo_stand.py").is_file()

    def test_owner_keys_are_stripped_not_overridden(self):
        """`FACTORY_*` владельца не просто перебиваются — их в окружении не остаётся."""
        module = _stand_module()
        clean = module.demo_env(
            {
                "FACTORY_OPENROUTER__API_KEY": "sk-or-not-a-real-key",
                "FACTORY_VERCEL_TOKEN": "tok",
                "FACTORY_LLM_BACKEND": "openrouter",
                "PATH": "/usr/bin",
            }
        )
        assert clean == {"PATH": "/usr/bin"}

    def test_the_stand_leaves_the_repo_so_dotenv_is_not_read(self):
        """`Settings` читает `.env` из cwd — стенд уходит в /tmp, иначе ключи владельца рядом."""
        src = (ROOT / "scripts" / "demo_stand.py").read_text(encoding="utf-8")
        assert "os.chdir(DEMO_ROOT)" in src
        assert 'DEMO_ROOT = Path("/tmp/factory-demo")' in src

    def test_check_reports_the_demo_profile_even_with_owner_keys(self):
        """Загрязнённое окружение не должно попадать на стенд: профиль остаётся mock/dev."""
        polluted = {
            "FACTORY_LLM_BACKEND": "openrouter",
            "FACTORY_ENV": "prod",
            "FACTORY_AUTO_APPROVE_GATES": "false",
            "FACTORY_OPENROUTER__API_KEY": "sk-or-not-a-real-key",
        }
        env = {"PATH": "/usr/bin:/bin", "HOME": str(Path.home()), **polluted}
        out = subprocess.run(  # noqa: S603 — свой же интерпретатор, аргументы фиксированы
            [sys.executable, str(ROOT / "scripts" / "demo_stand.py"), "--check"],
            cwd=str(ROOT),
            env=env,
            capture_output=True,
            text=True,
            timeout=180,
        )
        assert out.returncode == 0, out.stderr[-2000:]
        line = out.stdout.strip().splitlines()[-1]
        assert "backend=mock" in line
        assert "env=dev" in line
        assert "auto_approve=True" in line
        assert "/tmp/factory-demo" in line


class TestLocalCi:
    """Локальный CI: в приватном репозитории минуты Actions платные, проверки нужны всё равно."""

    def test_the_pre_push_hook_runs_the_same_checks_as_ci(self):
        hook = ROOT / ".githooks" / "pre-push"
        assert hook.is_file()
        body = hook.read_text(encoding="utf-8")
        assert "-m ruff check" in body
        assert "-m pytest" in body
        # git зовёт хук из корня репозитория, а $0 — путь к самому файлу: поднимаемся
        # ровно на один уровень, иначе ruff ищет src/ и tests/ в родительском каталоге.
        assert 'cd "$(dirname "$0")/.."' in body

    def test_the_hook_is_executable(self):
        """Без бита исполнения git молча пропустит хук."""
        hook = ROOT / ".githooks" / "pre-push"
        assert hook.stat().st_mode & 0o111

    def test_the_deploy_map_explains_the_ci_block(self):
        doc = (ROOT / "docs" / "DEPLOY.md").read_text(encoding="utf-8")
        assert ".githooks" in doc or "core.hooksPath" in doc
        assert "spending limit" in doc
