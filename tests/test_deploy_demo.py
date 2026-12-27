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
