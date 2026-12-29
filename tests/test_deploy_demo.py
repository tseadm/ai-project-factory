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
from contextlib import contextmanager
from pathlib import Path

import pytest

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
        """Платформы ставят по requirements.txt — он обязан совпадать с pyproject.

        Драйвер Postgres (`psycopg[binary]`) обязан быть в **основных**
        зависимостях: Vercel читает pyproject.toml и про необязательные extra не
        знает — с DSN в секретах, но без драйвера в основных, стенд отвечал
        `connected: false, detail: "нет пакета psycopg"`. Extra `[postgres]`
        оставлен псевдонимом, чтобы старые команды из документации работали.
        """
        data = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))
        main = _pyproject_deps()
        assert "psycopg" in main, "драйвер базы должен ставиться по умолчанию"
        postgres = {
            _dep_name(s) for s in data["project"]["optional-dependencies"]["postgres"]
        }
        assert _requirements_deps() == main | postgres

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
        # Рантайм НЕ задаётся здесь: Vercel ждёт `name@version`, а голый
        # `python3.12` валит сборку («Function Runtimes must have a valid
        # version» — проверено живым деплоем). Версию Python берут из
        # `.python-version`, и он обязан уехать в сборку.
        assert "runtime" not in fn
        version = (ROOT / ".python-version").read_text(encoding="utf-8").strip()
        assert version.startswith("3.12")

    def test_the_upload_keeps_what_the_build_needs(self):
        """`.python-version` задаёт Python, `README.md` читает hatchling.

        Оба были в `.vercelignore` — и сборка падала: сначала «Using Python
        3.12 from .python-version» не срабатывало, потом `hatchling.build.build_wheel`
        ругался `OSError: Readme file does not exist: README.md`.
        """
        ignore = (ROOT / ".vercelignore").read_text(encoding="utf-8").splitlines()
        excluded = {
            line.strip()
            for line in ignore
            if line.strip() and not line.strip().startswith("#")
        }
        assert ".python-version" not in excluded
        assert "README.md" not in excluded

    def test_the_function_gets_time_for_a_whole_run(self):
        """L105: забег идёт в потоке функции — минуты ему мало, нужен запас.

        С выключенной очередью (`FACTORY_RUN_QUEUE=false`) `quickstart` поднимает
        забег потоком внутри serverless-функции. На 60 с он обрывался на этапе
        `planning`: живой прогон 29.12 дошёл до 5-го шага и замер, а клиент так и
        не увидел продукт. `maxDuration: 300` (Fluid Compute) даёт забегу пройти.
        """
        cfg = json.loads((ROOT / "vercel.json").read_text(encoding="utf-8"))
        fn = cfg["functions"]["api/index.py"]
        assert fn["maxDuration"] >= 300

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

    def test_the_stand_takes_the_queue_down(self):
        """L105: на serverless воркера нет — очередь обязана быть снята.

        База журналов на стенде задана (Postgres из L74), а очередь включалась
        самим фактом базы: забег ложился в `factory_runs` и ждал вечного
        воркера — клиент нажимал «старт» и не получал ничего.
        """
        src = (ROOT / "api" / "index.py").read_text(encoding="utf-8")
        assert 'setdefault("FACTORY_RUN_QUEUE", "false")' in src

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
        """Ни шрифтов, ни скриптов с CDN: страница должна жить без интернета.

        Единственное исключение — ссылки на живой стенд: витрина обязана вести
        «попробовать», иначе путь клиента обрывается на письме. Внешних
        ресурсов (`src=`) и скриптов по-прежнему нет.
        """
        html = self._index()
        assert "<script" not in html.lower()
        assert not re.search(r'src="https?://', html)
        stand = "https://ai-project-factory-zeta.vercel.app"
        external = set(re.findall(r'href="(https?://[^"]+)"', html))
        assert external, "витрина должна ссылаться на живой стенд"
        assert all(link.startswith(stand) for link in external), external
        assert stand + "/login" in html, "вход на стенд — по ссылке из письма"
        assert stand + "/gallery" in html, "галерея витрин — витрина того же стенда"
        assert stand + "/pricing" in html, "цены — там же, где стенд"

    def test_the_pipeline_and_numbers_are_honest(self):
        html = self._index()
        for node in ("ideation", "pitch", "design", "execution", "release", "strategy"):
            assert node in html
        assert "3751" in html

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


class TestPublicRepoPublish:
    """Публичный репозиторий под своим аккаунтом: CI там бесплатный (L102).

    В приватном репозитории Actions не стартуют из-за биллинга, поэтому фабрика
    умеет выложить себя в публичное зеркало. Проверяем то, что можно проверить
    без сети: синтаксис скрипта, гигиену токена и текст ошибок.
    """

    SCRIPT = ROOT / "scripts" / "publish_public_repo.sh"

    def _body(self) -> str:
        return self.SCRIPT.read_text(encoding="utf-8")

    def test_the_script_is_there_and_executable(self):
        assert self.SCRIPT.is_file()
        assert self.SCRIPT.stat().st_mode & 0o111

    def test_the_script_parses_as_shell(self):
        """`sh -n` ловит опечатку в шелле раньше, чем её увидит владелец."""
        result = subprocess.run(
            ["sh", "-n", str(self.SCRIPT)], capture_output=True, text=True, check=False
        )
        assert result.returncode == 0, result.stderr

    def test_the_token_never_lands_in_argv_or_git_config(self):
        body = self._body()
        # Пароль отдаёт временный askpass-хелпер, а не URL с токеном.
        assert "GIT_ASKPASS" in body
        assert "@{upstream}" not in body
        assert "x-access-token:" not in body
        assert "oauth2:" not in body
        assert '$TOKEN@github.com' not in body
        # Заголовок с токеном читается из файла, а не подставляется в аргументы curl.
        assert '-H @"$AUTH_HDR"' in body
        assert '-H "Authorization: Bearer $TOKEN"' not in body

    def test_a_foreign_token_is_refused_before_anything_is_created(self):
        """Токен gafuradm не должен молча создать репозиторий в чужом аккаунте."""
        body = self._body()
        assert 'LOGIN=$(printf' in body
        assert '[ "$LOGIN" = "$OWNER" ]' in body
        assert "токен от $LOGIN" in body

    def test_the_repository_is_created_public_and_shows_actions_url(self):
        body = self._body()
        assert "POST /user/repos" in body
        assert '"private": false' in body
        assert "/actions" in body
        assert "GIT_TERMINAL_PROMPT=0" in body


class TestVercelEnvScript:
    """Секрет уезжает в Vercel со stdin — и скрипт обязан жить на системном python3.

    Системный `python3` на macOS — 3.9, а аннотация вида `dict | None` без
    `from __future__ import annotations` валит скрипт с TypeError: поймано живьём
    на `FACTORY_DATABASE_URL`, когда база наконец появилась.
    """

    SCRIPT = ROOT / "scripts" / "set_vercel_env.sh"

    def test_value_goes_through_stdin_and_the_inline_python_is_portable(self):
        body = self.SCRIPT.read_text(encoding="utf-8")
        result = subprocess.run(
            ["sh", "-n", str(self.SCRIPT)], capture_output=True, text=True, check=False
        )
        assert result.returncode == 0, result.stderr
        assert "stty -echo" in body and "IFS= read -r VALUE" in body
        # `read` возвращает 1 на строке без перевода строки (`pbpaste > file`),
        # а `set -e` из-за этого молча ронял установку переменной — поймано живьём
        # на FACTORY_MAIL_API_KEY: rc=1 и ни одного сообщения.
        assert "IFS= read -r VALUE || true" in body
        assert "python3 - <<'PY'" in body
        assert "from __future__ import annotations" in body


@pytest.fixture()
def demo_env(tmp_path, monkeypatch):
    """Герметичный mock-режим забега: свои каталоги, БД чекпоинтов и гейты."""
    monkeypatch.setenv("FACTORY_ENV", "test")
    monkeypatch.setenv("FACTORY_LLM_BACKEND", "mock")
    monkeypatch.setenv("FACTORY_AUTO_APPROVE_GATES", "true")
    monkeypatch.setenv("FACTORY_CHECKPOINT_DB_PATH", str(tmp_path / "ckpt.sqlite3"))
    monkeypatch.setenv("FACTORY_WORKDIR_ROOT", str(tmp_path / "projects"))
    monkeypatch.setenv("FACTORY_GATES_DIR", str(tmp_path / "gates"))
    from factory.config import clear_settings_cache

    clear_settings_cache()
    yield tmp_path
    clear_settings_cache()


class TestGitLessServerless:
    """Vercel-рантайм без бинарника git: забег обязан идти, версионирование — нет.

    Инцидент: `POST /api/threads/run` на Vercel отвечал 500 — `git.init()` в узле
    execution падал `FileNotFoundError: [Errno 2] No such file or directory: 'git'`.
    Поток оставался не-терминальным и занимал слот параллельных проектов, поэтому
    следующий запуск получал 429 «потолок параллельных проектов процесса: 1/1».
    """

    @staticmethod
    def _service(workdir: Path, monkeypatch):
        from factory.services import git_service

        monkeypatch.setattr(git_service, "git_available", lambda: False)
        return git_service.GitService(workdir)

    def test_the_service_sees_that_git_is_gone(self, tmp_path, monkeypatch):
        svc = self._service(tmp_path, monkeypatch)
        assert svc.available is False
        assert svc.is_repo() is False

    def test_scaffold_commit_and_rollback_are_quiet_no_ops(self, tmp_path, monkeypatch):
        svc = self._service(tmp_path, monkeypatch)
        svc.init()
        assert svc.commit_all("chore: initial scaffold") == ""
        assert svc.changed_paths() == []
        svc.rollback()
        assert not (tmp_path / ".git").exists()

    def test_files_are_still_written_whole(self, tmp_path, monkeypatch):
        """Продукт собирается записью файлов — без git она работает как раньше."""
        svc = self._service(tmp_path, monkeypatch)
        assert svc.write_files({"index.html": "<h1>ok</h1>"}) == ["index.html"]
        assert (tmp_path / "index.html").read_text(encoding="utf-8") == "<h1>ok</h1>"

    def test_patch_asks_for_git_loudly(self, tmp_path, monkeypatch):
        """Патч применить нечем — это GitError, а не тихая «зелень»."""
        from factory.services.git_service import GitError

        svc = self._service(tmp_path, monkeypatch)
        with pytest.raises(GitError, match="git недоступен"):
            svc.apply_patch("--- a/x\n+++ b/x\n@@ -1 +1 @@\n-a\n+b\n")

    def test_a_full_run_finishes_without_git(self, demo_env, monkeypatch):
        """Тот самый 500: забег целиком, но без единого вызова git."""
        from factory.graph.builder import create_factory_graph
        from factory.services import git_service

        monkeypatch.setattr(git_service, "git_available", lambda: False)
        g = create_factory_graph()
        try:
            out = g.run("no-git", initial={"project_id": "no-git", "thread_id": "no-git"})
        finally:
            g.close()
        assert out["phase"] == "awaiting_release"
        project = Path(demo_env) / "projects" / "no-git"
        assert not (project / ".git").exists(), "git init всё-таки случился"
        assert list(project.iterdir()), "продукт пуст: файлы не записались"


class TestPublicDemoMode:
    """Публичный стенд: аноним — только mock-LLM и с лимитом, ключ — настоящая модель.

    Раньше `FACTORY_REQUIRE_API_KEY` был единственным способом не пустить прохожих
    к `/api/*`, а без него открытый стенд пускал всех. Как только в секретах
    хостинга появляются настоящие ключи провайдеров, это превращает стенд в
    бесплатный шлюз к платным моделям владельца. `FACTORY_PUBLIC_DEMO` разводит
    два случая: аноним получает `mock` и отдельное ведро лимита, владелец
    (X-Tenant-Id + Bearer) — те настройки, что заданы в секретах.
    """

    @staticmethod
    @contextmanager
    def _client(tmp_path, monkeypatch, **env: str):
        """TestClient в герметичном окружении: свои каталоги, свой корень тенантов."""
        monkeypatch.setenv("FACTORY_ENV", "test")
        monkeypatch.setenv("FACTORY_AUTO_APPROVE_GATES", "true")
        monkeypatch.setenv("FACTORY_CHECKPOINT_DB_PATH", str(tmp_path / "ckpt.sqlite3"))
        monkeypatch.setenv("FACTORY_WORKDIR_ROOT", str(tmp_path / "projects"))
        monkeypatch.setenv("FACTORY_GATES_DIR", str(tmp_path / "gates"))
        monkeypatch.setenv("FACTORY_TENANTS_ROOT", str(tmp_path / "tenants"))
        monkeypatch.chdir(tmp_path)
        for key, value in env.items():
            monkeypatch.setenv(key, value)

        from factory.config import clear_settings_cache
        from factory.web.app import _rate_limiter

        clear_settings_cache()
        _rate_limiter.reset()

        from fastapi.testclient import TestClient

        from factory.web.app import app

        try:
            with TestClient(app) as tc:
                yield tc
        finally:
            _rate_limiter.reset()
            clear_settings_cache()

    OWNER = {"X-Tenant-Id": "acme", "Authorization": "Bearer secret"}

    def test_entrypoint_enables_the_demo_and_moves_tenants_to_tmp(self):
        """Стенд включает демо-режим и уводит тенантов из read-only каталога."""
        src = (ROOT / "api" / "index.py").read_text(encoding="utf-8")
        assert 'setdefault("FACTORY_PUBLIC_DEMO", "true")' in src
        assert 'setdefault("FACTORY_TENANTS_ROOT"' in src
        assert "DEMO_ROOT" in src

    def test_the_demo_copy_is_not_a_mutation(self):
        """Аноним получает КОПИЮ настроек: владелец в том же процессе — настоящую."""
        from factory.config import Settings
        from factory.web.app import public_demo_settings

        s = Settings(_env_file=None, env="test", llm_backend="real", public_demo=True)
        demo = public_demo_settings(s, "")
        assert demo.llm_backend == "mock"
        assert s.llm_backend == "real", "кэш настроек владельца испорчен"
        assert public_demo_settings(s, "acme") is s, "ключу тенанта урезана модель"
        off = Settings(_env_file=None, env="test", llm_backend="real", public_demo=False)
        assert public_demo_settings(off, "") is off, "вне демо-режима настройки не трогаем"

    def test_anonymous_is_welcome_but_only_on_the_mock_model(self, tmp_path, monkeypatch):
        """Прохожий получает работающий стенд, но не платные вызовы провайдеров."""
        env = {
            "FACTORY_LLM_BACKEND": "real",
            "FACTORY_PUBLIC_DEMO": "true",
            "FACTORY_REQUIRE_API_KEY": "true",
            "FACTORY_TENANT_API_KEYS": "acme:secret",
        }
        with self._client(tmp_path, monkeypatch, **env) as tc:
            anon = tc.get("/api/health")
            assert anon.status_code == 200
            assert anon.json()["llm_backend"] == "mock"

            assert tc.get("/api/threads").status_code == 200, "аноним должен видеть стенд"

            owner = tc.get("/api/health", headers=self.OWNER)
            assert owner.status_code == 200
            assert owner.json()["llm_backend"] == "real", "ключ владельца теряет модель"

    def test_anonymous_never_receives_owner_secrets(self, tmp_path, monkeypatch):
        """Демо-профиль анонима: ни токена хостинга, ни провайдеров моделей.

        Иначе `POST /api/deploy` от прохожего разворачивал бы продукт в аккаунте
        владельца, а «настоящая модель» тратила бы его ключ.
        """
        env = {
            "FACTORY_LLM_BACKEND": "real",
            "FACTORY_PUBLIC_DEMO": "true",
            "FACTORY_REQUIRE_API_KEY": "true",
            "FACTORY_TENANT_API_KEYS": "acme:secret",
            "FACTORY_VERCEL_TOKEN": "tok-vercel",
            "FACTORY_NETLIFY_TOKEN": "tok-netlify",
            "FACTORY_DEEPSEEK__ENABLED": "true",
            "FACTORY_DEEPSEEK__API_KEY": "sk-deepseek",
            "FACTORY_DEEPSEEK__MODEL": "deepseek-chat",
        }
        with self._client(tmp_path, monkeypatch, **env) as tc:
            anon = tc.get("/api/config").json()
            assert anon["llm_backend"] == "mock"
            assert anon["has_vercel_token"] is False
            assert anon["has_netlify_token"] is False
            assert anon["providers_enabled"] == []

            owner = tc.get("/api/config", headers=self.OWNER).json()
            assert owner["llm_backend"] == "real"
            assert owner["has_vercel_token"] is True
            assert "deepseek" in owner["providers_enabled"]

    def test_a_wrong_key_never_gets_the_real_model(self, tmp_path, monkeypatch):
        """Неверный Bearer не поднимает права: с чужим тенантом — 401."""
        env = {
            "FACTORY_LLM_BACKEND": "real",
            "FACTORY_PUBLIC_DEMO": "true",
            "FACTORY_REQUIRE_API_KEY": "true",
            "FACTORY_TENANT_API_KEYS": "acme:secret",
        }
        with self._client(tmp_path, monkeypatch, **env) as tc:
            bad = {"X-Tenant-Id": "acme", "Authorization": "Bearer wrong"}
            assert tc.get("/api/threads", headers=bad).status_code == 401
            # Без заголовка тенанта ключ просто не опознан — но модель всё равно mock.
            only_key = tc.get(
                "/api/health", headers={"Authorization": "Bearer wrong"},
            )
            assert only_key.status_code == 200
            assert only_key.json()["llm_backend"] == "mock"

    def test_the_anonymous_bucket_has_its_own_quota(self, tmp_path, monkeypatch):
        """Лимит анонима не сжигает квоту владельца и наоборот."""
        env = {
            "FACTORY_LLM_BACKEND": "real",
            "FACTORY_PUBLIC_DEMO": "true",
            "FACTORY_REQUIRE_API_KEY": "true",
            "FACTORY_TENANT_API_KEYS": "acme:secret",
            "FACTORY_API_DAILY_QUOTA": "2",
            "FACTORY_API_RATE_LIMIT_RPS": "0",
        }
        with self._client(tmp_path, monkeypatch, **env) as tc:
            assert tc.get("/api/threads").status_code == 200
            assert tc.get("/api/threads").status_code == 200
            blocked = tc.get("/api/threads")
            assert blocked.status_code == 429
            assert "daily quota exceeded" in blocked.json()["detail"]
            assert blocked.headers.get("X-RateLimit-Remaining") == "0"

            owner = tc.get("/api/threads", headers=self.OWNER)
            assert owner.status_code == 200, "квота владельца не должна зависеть от анонима"

    def test_the_guard_is_closed_when_the_demo_is_off(self, tmp_path, monkeypatch):
        """Без демо-режима поведение прежнее: аноним получает 401."""
        env = {
            "FACTORY_LLM_BACKEND": "mock",
            "FACTORY_REQUIRE_API_KEY": "true",
            "FACTORY_TENANT_API_KEYS": "acme:secret",
        }
        with self._client(tmp_path, monkeypatch, **env) as tc:
            assert tc.get("/api/threads").status_code == 401

    def test_tenant_storage_follows_the_configured_root(self, tmp_path, monkeypatch):
        """`FACTORY_TENANTS_ROOT` уводит хранилища тенантов, иначе mkdir падал бы."""
        from factory.config import Settings

        root = tmp_path / "tenants"
        s = Settings(_env_file=None, env="test", tenant_id="acme", tenants_root=root)
        assert s.checkpoint_db_path == root / "acme" / "checkpoints.sqlite3"
        assert s.workdir_root == root / "acme" / "projects"
        assert s.gates_dir == root / "acme" / "gates"
