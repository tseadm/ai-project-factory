"""L53: реальные внешние проверки продукта — npm ci, docker build, схема, браузер.

Проектный CI статический: он разбирает файлы и гоняет юнит-тесты, но не ставит
зависимости, не собирает образ, не перезапускает инициализацию схемы и не
открывает страницу. Здесь проверяется, что каждую из четырёх проверок можно
применить к проекту, что живой прогон даёт честный вердикт, а отсутствие
инструмента (npm/docker/playwright/chromium) — «не запускалась», а не провал.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from factory.agents.verifier import IndependentVerifier
from factory.config import Settings
from factory.domain.verification import VerificationReport
from factory.services import external_checks as ec
from factory.services.external_checks import (
    DOCKER_BUILD,
    IDEMPOTENT_INIT,
    NPM_CI,
    PLAYWRIGHT_PAGE,
    ExternalCheckResult,
    check_docker_build,
    check_idempotent_init,
    check_npm_ci,
    check_playwright_page,
    detect_external,
    external_summary,
    init_entrypoints,
    run_external_checks,
)

# --------------------------------------------------------------- вспомогательное


def _project(tmp_path: Path) -> Path:
    wd = tmp_path / "proj"
    wd.mkdir()
    return wd


def _sqlite_project(tmp_path: Path, *, idempotent: bool) -> Path:
    """Проект с `app/db.py: init_db()` — как в real-11."""
    wd = _project(tmp_path)
    (wd / "app").mkdir()
    (wd / "app" / "__init__.py").write_text("", encoding="utf-8")
    if idempotent:
        ddl = "CREATE TABLE IF NOT EXISTS bookings (id INTEGER PRIMARY KEY)"
    else:
        ddl = "CREATE TABLE bookings (id INTEGER PRIMARY KEY)"
    (wd / "app" / "db.py").write_text(
        "import sqlite3\n"
        "\n"
        "DB = 'state.db'\n"
        "\n"
        "\n"
        "def init_db() -> None:\n"
        "    conn = sqlite3.connect(DB)\n"
        "    conn.execute(\n"
        f"        {ddl!r}\n"
        "    )\n"
        "    conn.commit()\n"
        "    conn.close()\n",
        encoding="utf-8",
    )
    return wd


# ----------------------------------------------------------------- обнаружение


def test_empty_project_has_no_external_checks(tmp_path: Path) -> None:
    assert detect_external(_project(tmp_path)) == []


def test_missing_directory_has_no_external_checks(tmp_path: Path) -> None:
    assert detect_external(tmp_path / "нет-такого") == []


def test_lock_manifests_dockerfile_schema_and_page_are_detected(tmp_path: Path) -> None:
    wd = _sqlite_project(tmp_path, idempotent=True)
    (wd / "package.json").write_text("{}", encoding="utf-8")
    (wd / "package-lock.json").write_text("{}", encoding="utf-8")
    (wd / "Dockerfile").write_text("FROM python:3.11-slim\n", encoding="utf-8")
    (wd / "static").mkdir()
    (wd / "static" / "index.html").write_text("<html></html>", encoding="utf-8")

    assert detect_external(wd) == [NPM_CI, DOCKER_BUILD, IDEMPOTENT_INIT, PLAYWRIGHT_PAGE]


def test_package_json_without_lock_does_not_trigger_npm_ci(tmp_path: Path) -> None:
    wd = _project(tmp_path)
    (wd / "package.json").write_text("{}", encoding="utf-8")

    assert NPM_CI not in detect_external(wd)


def test_init_entrypoints_are_found_by_ast_without_importing(tmp_path: Path) -> None:
    wd = _project(tmp_path)
    (wd / "app").mkdir()
    (wd / "app" / "__init__.py").write_text("", encoding="utf-8")
    (wd / "app" / "db.py").write_text(
        "import definitely_missing_module\n\n"
        "def init_db():\n    raise SystemExit('импорт не должен выполняться')\n\n"
        "def helper():\n    pass\n",
        encoding="utf-8",
    )

    assert init_entrypoints(wd) == [("app.db", "init_db")]


def test_src_layout_module_name_drops_the_src_prefix(tmp_path: Path) -> None:
    wd = _project(tmp_path)
    (wd / "src" / "shop").mkdir(parents=True)
    (wd / "src" / "shop" / "db.py").write_text(
        "def create_tables():\n    pass\n", encoding="utf-8",
    )

    assert init_entrypoints(wd) == [("shop.db", "create_tables")]


def test_init_entrypoints_ignore_calls_and_nested_functions(tmp_path: Path) -> None:
    wd = _project(tmp_path)
    (wd / "app.py").write_text(
        "class Holder:\n"
        "    def init_db(self):\n"
        "        pass\n"
        "\n"
        "def setup():\n"
        "    def init_db():\n"
        "        pass\n",
        encoding="utf-8",
    )

    assert init_entrypoints(wd) == []


# ------------------------------------------------- идемпотентность инициализации


def test_idempotent_init_passes_for_if_not_exists_ddl(tmp_path: Path) -> None:
    wd = _sqlite_project(tmp_path, idempotent=True)

    res = check_idempotent_init(wd)

    assert res.ran and res.ok, res.detail
    assert "app.db.init_db() дважды" in res.detail


def test_idempotent_init_fails_for_plain_create_table(tmp_path: Path) -> None:
    wd = _sqlite_project(tmp_path, idempotent=False)

    res = check_idempotent_init(wd)

    assert res.ran and not res.ok
    assert "already exists" in res.detail


def test_idempotent_init_is_not_run_without_an_entrypoint(tmp_path: Path) -> None:
    wd = _project(tmp_path)
    (wd / "app.py").write_text("def value():\n    return 1\n", encoding="utf-8")

    res = check_idempotent_init(wd)

    assert not res.ran and res.ok
    assert "не найдено" in res.detail


def test_idempotent_init_skips_when_project_dependencies_are_missing(tmp_path: Path) -> None:
    wd = _project(tmp_path)
    (wd / "app").mkdir()
    (wd / "app" / "__init__.py").write_text("", encoding="utf-8")
    (wd / "app" / "db.py").write_text(
        "import missing_dependency_xyz\n\n\ndef init_db():\n    pass\n",
        encoding="utf-8",
    )

    res = check_idempotent_init(wd)

    assert not res.ran and res.ok
    assert "не установлены" in res.detail


def test_idempotent_init_does_not_leave_database_in_the_workdir(tmp_path: Path) -> None:
    wd = _sqlite_project(tmp_path, idempotent=True)

    res = check_idempotent_init(wd)

    assert res.ran and res.ok, res.detail
    assert not (wd / "state.db").exists(), "прогон идёт в копии, рабочая копия чистая"


# ------------------------------------------------------------------------ npm ci


def test_npm_ci_is_not_run_without_npm(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setattr(ec, "_which", lambda name: None)

    res = check_npm_ci(_project(tmp_path))

    assert not res.ran and res.ok
    assert "npm не найден" in res.detail


def test_npm_ci_offline_is_not_a_product_failure(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    monkeypatch.setattr(ec, "_which", lambda name: "/usr/local/bin/npm")
    monkeypatch.setattr(
        ec, "_run",
        lambda args, cwd, timeout: (
            1, "npm error code ENOTFOUND\nnpm error network request failed",
        ),
    )

    res = check_npm_ci(_project(tmp_path))

    assert not res.ran and res.ok
    assert "сеть недоступна" in res.detail


def test_npm_ci_lock_mismatch_is_a_failure(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    monkeypatch.setattr(ec, "_which", lambda name: "/usr/local/bin/npm")
    monkeypatch.setattr(
        ec, "_run",
        lambda args, cwd, timeout: (
            1, "npm error `npm ci` can only install packages when your package.json and "
               "package-lock.json are in sync.",
        ),
    )

    res = check_npm_ci(_project(tmp_path))

    assert res.ran and not res.ok
    assert res.command == "npm ci --no-audit --no-fund"


def test_npm_ci_timeout_is_not_checked(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setattr(ec, "_which", lambda name: "/usr/local/bin/npm")
    monkeypatch.setattr(ec, "_run", lambda args, cwd, timeout: (-1, "таймаут 240 с"))

    res = check_npm_ci(_project(tmp_path))

    assert not res.ran and res.ok


# ------------------------------------------------------------------- docker build


def test_docker_build_is_not_run_without_docker(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    monkeypatch.setattr(ec, "_which", lambda name: None)

    res = check_docker_build(_project(tmp_path))

    assert not res.ran and res.ok
    assert "docker не найден" in res.detail


def test_docker_build_skips_when_daemon_is_down(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    monkeypatch.setattr(ec, "_which", lambda name: "/usr/local/bin/docker")
    monkeypatch.setattr(
        ec, "_run",
        lambda args, cwd, timeout: (1, "Cannot connect to the Docker daemon at unix:///var/run"),
    )

    res = check_docker_build(_project(tmp_path))

    assert not res.ran and res.ok
    assert "демон недоступен" in res.detail


def test_docker_build_removes_the_image_it_built(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    calls: list[list[str]] = []

    def fake_run(args, cwd, timeout):  # noqa: ANN001, ANN202
        calls.append(list(args))
        return (0, "Successfully built abc")

    monkeypatch.setattr(ec, "_which", lambda name: "/usr/local/bin/docker")
    monkeypatch.setattr(ec, "_run", fake_run)

    res = check_docker_build(_project(tmp_path))

    assert res.ran and res.ok
    assert calls[0] == ["/usr/local/bin/docker", "info"]
    assert calls[1][:3] == ["/usr/local/bin/docker", "build", "-t"]
    assert calls[-1][:3] == ["/usr/local/bin/docker", "rmi", "-f"], "образ убирается за собой"


def test_docker_build_failure_keeps_the_build_log(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    def fake_run(args, cwd, timeout):  # noqa: ANN001, ANN202
        if "build" in args:
            return (1, "COPY failed: file not found in build context")
        return (0, "")

    monkeypatch.setattr(ec, "_which", lambda name: "/usr/local/bin/docker")
    monkeypatch.setattr(ec, "_run", fake_run)

    res = check_docker_build(_project(tmp_path))

    assert res.ran and not res.ok
    assert "COPY failed" in res.detail


# ----------------------------------------------------------------------- браузер


def test_playwright_is_skipped_when_package_is_missing(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    wd = _project(tmp_path)
    (wd / "index.html").write_text("<html><body>ok</body></html>", encoding="utf-8")
    monkeypatch.setattr(ec, "_has_playwright", lambda: False)

    res = check_playwright_page(wd)

    assert not res.ran and res.ok
    assert "playwright не установлен" in res.detail


def test_playwright_is_skipped_when_there_is_no_start_page(tmp_path: Path) -> None:
    res = check_playwright_page(_project(tmp_path))

    assert not res.ran and res.ok
    assert "стартовой страницы нет" in res.detail


def test_playwright_console_error_and_blank_page_are_a_failure(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    wd = _project(tmp_path)
    (wd / "index.html").write_text("<html><body></body></html>", encoding="utf-8")
    monkeypatch.setattr(ec, "_has_playwright", lambda: True)
    monkeypatch.setattr(
        ec, "_run",
        lambda args, cwd, timeout: (
            0,
            "__PROBE__" + '{"console": ["TypeError: x is not a function"], '
                          '"errors": [], "text_len": 0}',
        ),
    )

    res = check_playwright_page(wd)

    assert res.ran and not res.ok
    assert "ошибки консоли" in res.detail
    assert "нет видимого текста" in res.detail


def test_playwright_page_error_is_a_failure(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    wd = _project(tmp_path)
    (wd / "index.html").write_text("<html><body>ok</body></html>", encoding="utf-8")
    monkeypatch.setattr(ec, "_has_playwright", lambda: True)
    monkeypatch.setattr(
        ec, "_run",
        lambda args, cwd, timeout: (
            0,
            "__PROBE__" + '{"console": [], "errors": ["ReferenceError: app"], "text_len": 200}',
        ),
    )

    res = check_playwright_page(wd)

    assert res.ran and not res.ok
    assert "ошибки страницы" in res.detail


def test_playwright_clean_page_passes(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    wd = _project(tmp_path)
    (wd / "index.html").write_text("<html><body>ok</body></html>", encoding="utf-8")
    monkeypatch.setattr(ec, "_has_playwright", lambda: True)
    monkeypatch.setattr(
        ec, "_run",
        lambda args, cwd, timeout: (
            0, "__PROBE__" + '{"console": [], "errors": [], "text_len": 120}',
        ),
    )

    res = check_playwright_page(wd)

    assert res.ran and res.ok
    assert "index.html открылась без ошибок" in res.detail


def test_playwright_without_chromium_is_not_checked(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    wd = _project(tmp_path)
    (wd / "index.html").write_text("<html><body>ok</body></html>", encoding="utf-8")
    monkeypatch.setattr(ec, "_has_playwright", lambda: True)
    monkeypatch.setattr(
        ec, "_run",
        lambda args, cwd, timeout: (
            1, "BrowserType.launch: Executable doesn't exist at .../chrome-mac/Chromium",
        ),
    )

    res = check_playwright_page(wd)

    assert not res.ran and res.ok
    assert "браузер не запустился" in res.detail


# ------------------------------------------------------------------ общий прогон


def test_runner_crash_does_not_escape(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    def boom(workdir, timeout=0.0):  # noqa: ANN001, ANN202
        raise RuntimeError("внутренняя ошибка проверки")

    monkeypatch.setitem(ec._RUNNERS, NPM_CI, boom)

    results = run_external_checks(_project(tmp_path), only=[NPM_CI])

    assert len(results) == 1
    assert not results[0].ran and results[0].ok
    assert "не выполнена" in results[0].detail


def test_run_external_checks_passes_timeout_through(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    seen: list[float] = []

    def runner(workdir, timeout=0.0):  # noqa: ANN001, ANN202
        seen.append(timeout)
        return ExternalCheckResult(NPM_CI, ok=True, ran=True)

    monkeypatch.setitem(ec._RUNNERS, NPM_CI, runner)

    run_external_checks(_project(tmp_path), timeout=7.0, only=[NPM_CI])

    assert seen == [7.0]


def test_unknown_check_name_is_ignored(tmp_path: Path) -> None:
    assert run_external_checks(_project(tmp_path), only=["выдуманная"]) == []


def test_summary_marks_ok_failure_and_skip(tmp_path: Path) -> None:
    results = [
        ExternalCheckResult(NPM_CI, ok=True, ran=True, detail="встало"),
        ExternalCheckResult(DOCKER_BUILD, ok=False, ran=True, detail="COPY failed"),
        ExternalCheckResult(PLAYWRIGHT_PAGE, detail="нет chromium"),
    ]

    text = external_summary(results)

    assert f"{NPM_CI}: ок — встало" in text
    assert f"{DOCKER_BUILD}: ПРОВАЛ — COPY failed" in text
    assert f"{PLAYWRIGHT_PAGE}: не запускалась — нет chromium" in text


# --------------------------------------------------------------------- верификатор


def _verifier(tmp_path: Path, **kwargs) -> IndependentVerifier:  # noqa: ANN003
    return IndependentVerifier(llm=None, workdir=tmp_path, **kwargs)


def _report() -> VerificationReport:
    return VerificationReport(project_id="p")


def test_external_checks_are_off_by_default_in_the_verifier(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    called: list[Path] = []
    monkeypatch.setattr(
        "factory.agents.verifier.run_external_checks",
        lambda workdir: called.append(Path(workdir)) or [],
    )

    report = _report()
    _verifier(tmp_path)._check_external(report)

    assert called == [], "юнит-тесты верификатора не тянут живой браузер и докер"
    assert report.checks_run == []


def test_external_failure_becomes_a_functional_finding(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    monkeypatch.setattr(
        "factory.agents.verifier.run_external_checks",
        lambda workdir: [
            ExternalCheckResult(
                NPM_CI, ok=False, ran=True, command="npm ci --no-audit --no-fund",
                detail="package.json и package-lock.json разошлись",
            ),
        ],
    )
    verifier = _verifier(tmp_path, external_checks=True)
    report = _report()

    verifier._check_external(report)

    assert "external:npm_ci" in report.checks_run
    assert len(report.findings) == 1
    finding = report.findings[0]
    assert finding.area == "functional"
    assert finding.severity == "error"
    assert "npm ci" in finding.title
    assert "npm ci --no-audit --no-fund" in finding.detail


def test_external_skip_is_recorded_but_is_not_a_finding(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    monkeypatch.setattr(
        "factory.agents.verifier.run_external_checks",
        lambda workdir: [
            ExternalCheckResult(DOCKER_BUILD, detail="docker не найден в PATH"),
            ExternalCheckResult(IDEMPOTENT_INIT, ok=True, ran=True, detail="ок"),
        ],
    )
    verifier = _verifier(tmp_path, external_checks=True)
    report = _report()

    verifier._check_external(report)

    assert report.checks_run == ["external:docker_build:skipped", "external:idempotent_init"]
    assert report.findings == []


def test_settings_and_graph_deps_carry_the_flag() -> None:
    from factory.graph.nodes import GraphDeps

    assert Settings().external_checks is True
    assert Settings(external_checks=False).external_checks is False
    # В самом GraphDeps по умолчанию выключено: включает граф по настройке,
    # иначе юнит-тесты узлов тянули бы живой докер и браузер.
    assert GraphDeps.__init__.__defaults__ is not None
    assert "external_checks" in GraphDeps.__init__.__code__.co_varnames
