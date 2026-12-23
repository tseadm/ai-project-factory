"""L54: сложность продукта мерой кода — модули, связи и сквозные сценарии.

Пятая стена разбора «почему фабрика делает простое, но не сложное»: единственной
мерой готовности было «сколько `test_spec` зелёные», а она врёт — лендинг из
одного `index.html` с двадцатью проверками `test -f index.html` выглядит так же
успешно, как продукт из двадцати модулей.
"""

from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace

from factory.config import Settings
from factory.graph.nodes import GraphDeps, reporting_node
from factory.services.complexity import ComplexityReport, measure_complexity
from factory.services.permissions import GateRegistry

# Сквозной сценарий: поднимает приложение целиком (HTTP-клиент).
E2E_TEST = (
    "from fastapi.testclient import TestClient\n"
    "\n"
    "\n"
    "def test_booking():\n"
    "    client = TestClient(None)\n"
    "    assert client.get('/').status_code == 200\n"
)
# Юнит-тест: дёргает одну функцию, приложения не поднимает.
UNIT_TEST = "from app.service import book\n\n\ndef test_book():\n    assert book() == 1\n"


def _write(root: Path, rel: str, text: str) -> None:
    path = root / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


def _app_project(root: Path, *, e2e: bool = True, broken: bool = False) -> Path:
    """Два модуля продукта, связь между ними и тесты."""
    root.mkdir(parents=True, exist_ok=True)
    _write(root, "app/__init__.py", "")
    _write(root, "app/service.py", "def book():\n    return 1\n")
    source = "from app.service import book\n"
    if broken:
        # Имя, которого в app/service.py нет: контракт разорван.
        source += "from app.service import ghost\n"
    _write(root, "app/main.py", f"{source}\n\ndef create_app():\n    return book()\n")
    name = "tests/test_api.py" if e2e else "tests/test_units.py"
    _write(root, name, E2E_TEST if e2e else UNIT_TEST)
    return root


# --------------------------------------------------------------- сам замер


def test_missing_directory_is_not_confirmed(tmp_path: Path):
    report = measure_complexity(tmp_path / "нет-такого")
    assert (report.modules, report.contracts, report.confirmed) == (0, 0, False)
    assert any("каталога проекта нет" in note for note in report.notes)


def test_landing_from_one_file_is_not_confirmed(tmp_path: Path):
    """Лендинг: зелёных проверок много, а сложности нет — модулей продукта ноль."""
    _write(tmp_path, "index.html", "<html><body>лендинг</body></html>")
    _write(tmp_path, "tests/test_landing.py", "def test_file():\n    assert True\n")
    report = measure_complexity(tmp_path)
    assert report.modules == 0
    assert report.confirmed is False
    assert any("сложности не из чего состоять" in note for note in report.notes)


def test_modules_without_imports_are_a_set_of_files(tmp_path: Path):
    _write(tmp_path, "app/__init__.py", "")
    _write(tmp_path, "app/a.py", "def a():\n    return 1\n")
    _write(tmp_path, "app/b.py", "def b():\n    return 2\n")
    report = measure_complexity(tmp_path)
    assert report.modules == 3, "__init__ + a + b"
    assert report.contracts == 0
    assert report.confirmed is False
    assert any("не импортируют друг друга" in note for note in report.notes)


def test_connected_modules_with_e2e_confirm_complexity(tmp_path: Path):
    project = _app_project(tmp_path / "proj")
    report = measure_complexity(project)
    assert report.modules == 3, "app/__init__, app/service, app/main"
    assert report.contracts == 1, "main импортирует service"
    assert report.broken == 0
    assert report.e2e == 1
    assert report.tests == 1
    assert report.confirmed is True
    assert report.notes == ()


def test_broken_contract_denies_complexity(tmp_path: Path):
    project = _app_project(tmp_path / "proj", broken=True)
    report = measure_complexity(project)
    assert report.contracts == 1, "живая связь main -> service остаётся"
    assert report.broken == 1
    assert report.confirmed is False
    assert any("нарушенных контрактов 1" in note for note in report.notes)


def test_unit_tests_only_are_not_e2e(tmp_path: Path):
    project = _app_project(tmp_path / "proj", e2e=False)
    report = measure_complexity(project)
    assert report.tests == 1
    assert report.e2e == 0
    assert report.confirmed is False
    assert any("e2e-сценариев нет" in note for note in report.notes)


def test_e2e_is_recognised_by_file_name(tmp_path: Path):
    """Файл назван сценарием — он сквозной, даже без HTTP-клиента внутри."""
    _write(tmp_path, "app/__init__.py", "")
    _write(tmp_path, "app/service.py", "def book():\n    return 1\n")
    _write(tmp_path, "app/main.py", "from app.service import book\n")
    _write(tmp_path, "tests/test_smoke.py", "def test_smoke():\n    assert True\n")
    report = measure_complexity(tmp_path)
    assert report.e2e == 1
    assert report.tests == 1
    assert report.confirmed is True


def test_playwright_marker_makes_a_scenario(tmp_path: Path):
    _write(tmp_path, "app/__init__.py", "")
    _write(tmp_path, "app/service.py", "def book():\n    return 1\n")
    _write(tmp_path, "app/main.py", "from app.service import book\n")
    _write(
        tmp_path,
        "tests/test_ui.py",
        (
            "def test_page():\n"
            "    with sync_playwright() as p:\n"
            "        page = p.chromium.launch().new_page()\n"
            "        page.goto('/')\n"
        ),
    )
    report = measure_complexity(tmp_path)
    assert report.e2e == 1
    assert report.confirmed is True


def test_js_tests_and_scenarios_are_counted(tmp_path: Path):
    _write(tmp_path, "web/app.js", "export function render() { return 1; }\n")
    _write(tmp_path, "web/__tests__/checkout.test.js", "test('сумма', () => {});\n")
    _write(
        tmp_path,
        "web/__tests__/flow.test.js",
        (
            "it('оформление', async () => {\n"
            "  const page = await browser.newPage();\n"
            "  await page.goto('/');\n"
            "});\n"
        ),
    )
    report = measure_complexity(tmp_path)
    assert report.tests == 2
    assert report.e2e == 1, "сквозной только тот, что ходит в браузер"
    assert report.modules == 1


def test_test_files_are_not_product_modules(tmp_path: Path):
    project = _app_project(tmp_path / "proj")
    report = measure_complexity(project)
    assert report.modules == 3, "tests/test_api.py в модули продукта не входит"
    assert report.tests == 1


# --------------------------------------------------------------- отчёт и CLI


def test_as_dict_carries_every_fact():
    report = ComplexityReport(
        modules=22, contracts=50, broken=0, e2e=87, tests=149,
        confirmed=True, notes=("из 149 тестовых функций сквозных 87",),
    )
    data = report.as_dict()
    assert data == {
        "modules": 22,
        "contracts": 50,
        "broken": 0,
        "e2e": 87,
        "tests": 149,
        "confirmed": True,
        "notes": ["из 149 тестовых функций сквозных 87"],
    }


def test_as_line_of_confirmed_product_names_the_measure():
    line = ComplexityReport(modules=3, contracts=1, e2e=1, tests=1, confirmed=True).as_line()
    assert "модулей 3" in line
    assert "связей между ними 1" in line
    assert "e2e-сценариев 1" in line
    assert "сложность подтверждена" in line


def test_as_line_of_simple_product_names_the_reason():
    line = ComplexityReport(
        modules=1, e2e=0, tests=20, notes=("e2e-сценариев нет: тесты проверяют файлы",),
    ).as_line()
    assert "тестовых функций 20" in line
    assert "сложность НЕ подтверждена" in line
    assert "e2e-сценариев нет" in line


def _settings(tmp_path: Path) -> Settings:
    settings = Settings(
        env="test",
        llm_backend="mock",
        gates_dir=str(tmp_path / "gates"),
        workdir_root=str(tmp_path / "projects"),
        checkpoint_db_path=str(tmp_path / "ckpt.sqlite3"),
        feedback_enabled=False,
    )
    settings.ensure_dirs()
    return settings


def _deps(settings: Settings) -> GraphDeps:
    from factory.llm import LLMClient
    from factory.services.metrics import MetricsAggregator

    return GraphDeps(
        gates=GateRegistry(settings),
        llm=LLMClient(settings),
        router=None,
        reality=None,
        notion=None,
        notify=SimpleNamespace(notify_gate=lambda *a, **k: None),
        workdir_root=str(settings.workdir_root),
        metrics=MetricsAggregator(settings.workdir_root),
    )


def test_reporting_node_puts_complexity_into_state_and_report(tmp_path: Path):
    settings = _settings(tmp_path)
    deps = _deps(settings)
    _app_project(Path(settings.workdir_root) / "p1")

    out = reporting_node({"project_id": "p1"}, deps)

    assert out["complexity"]["modules"] == 3
    assert out["complexity"]["contracts"] == 1
    assert out["complexity"]["confirmed"] is True
    assert "**Сложность продукта:**" in out["latest_report"]
    assert "сложность подтверждена" in out["latest_report"]
    gate = deps.gates.load(out["kill_continue_gate_id"])
    assert gate.context["complexity"]["e2e"] == 1, "замер виден владельцу в гейте"


def test_reporting_node_says_when_complexity_is_not_confirmed(tmp_path: Path):
    """Лендинг из одного файла: отчёт обязан сказать, что сложность не доказана."""
    settings = _settings(tmp_path)
    deps = _deps(settings)
    project = Path(settings.workdir_root) / "p2"
    _write(project, "index.html", "<html><body>лендинг</body></html>")

    out = reporting_node({"project_id": "p2"}, deps)

    assert out["complexity"]["confirmed"] is False
    assert out["complexity"]["modules"] == 0
    assert "сложность НЕ подтверждена" in out["latest_report"]


def _cli(monkeypatch, tmp_path: Path, project_id: str, *args: str):
    """Вызов `factory complexity` с рабочим каталогом во временной папке.

    Переменная окружения ставится через monkeypatch: иначе `workdir_root`
    утекает в следующие тесты (settings кэшируются, а env — общий на процесс).
    """
    from typer.testing import CliRunner

    from factory.cli import app as cli_app
    from factory.config import clear_settings_cache

    monkeypatch.setenv("FACTORY_WORKDIR_ROOT", str(tmp_path / "projects"))
    clear_settings_cache()
    try:
        return CliRunner().invoke(cli_app, ["complexity", project_id, *args])
    finally:
        clear_settings_cache()


def test_cli_complexity_confirms_a_real_app(monkeypatch, tmp_path: Path):
    _app_project(tmp_path / "projects" / "p1")
    res = _cli(monkeypatch, tmp_path, "p1")
    assert res.exit_code == 0, res.output
    assert "сложность подтверждена" in res.output


def test_cli_complexity_json_has_the_numbers(monkeypatch, tmp_path: Path):
    _app_project(tmp_path / "projects" / "p1")
    res = _cli(monkeypatch, tmp_path, "p1", "--json")
    payload = json.loads(res.output[res.output.index("{") :])
    assert payload["modules"] == 3
    assert payload["contracts"] == 1
    assert payload["confirmed"] is True


def test_cli_complexity_exits_nonzero_for_a_landing(monkeypatch, tmp_path: Path):
    _write(tmp_path / "projects" / "p2", "index.html", "<html></html>")
    res = _cli(monkeypatch, tmp_path, "p2")
    assert res.exit_code == 1, "простой продукт не должен выходить нулём"
    assert "НЕ подтверждена" in res.output


def test_cli_complexity_without_project_dir(monkeypatch, tmp_path: Path):
    res = _cli(monkeypatch, tmp_path, "нет-такого")
    assert res.exit_code == 2
    assert "Нет каталога проекта" in res.output
