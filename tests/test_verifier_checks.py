"""Тесты исправлений верификатора и агрегатора метрик.

Покрывают регрессии, найденные на реальных прогонах:
* ложный critical «CI-тесты падают» при пустом логе и rc=5;
* отсутствие pytest как модуля не должно быть провалом кода;
* test_spec задачи должен исполняться, а не игнорироваться;
* критерии макета на русском не должны падать из-за регистра;
* node_modules не должен «подтверждать» критерий;
* метрики не должны быть захардкоженными нулями.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from factory.agents.verifier import IndependentVerifier
from factory.domain.design import DesignNode, DesignSpec, DesignToken
from factory.domain.task import Task, TaskGraph
from factory.domain.verification import VerificationReport
from factory.services.metrics import MetricsAggregator


class _StubLLM:
    """LLM не нужен: проверяем детерминированные проверки."""

    def complete_json(self, *args, **kwargs):  # pragma: no cover - не вызывается
        raise AssertionError("LLM не должен вызываться в этих тестах")


@pytest.fixture()
def workdir(tmp_path) -> Path:
    d = tmp_path / "proj"
    d.mkdir()
    return d


def _verifier(workdir: Path) -> IndependentVerifier:
    return IndependentVerifier(_StubLLM(), workdir=workdir)


def _graph(test_spec: str) -> TaskGraph:
    return TaskGraph(
        project_id="p1",
        architecture_summary="x",
        tech_stack=["python"],
        tasks=[
            Task(
                task_id="T1",
                title="Задача",
                description="d",
                acceptance_criteria=["файл ok.txt существует"],
                test_spec=test_spec,
                estimated_minutes=30,
            )
        ],
    )


# ---------------------------------------------------------------- CI-прогон

def test_no_tests_is_info_not_critical(workdir):
    """rc=5 (pytest: no tests collected) — не провал."""
    report = VerificationReport(project_id="p1")
    v = _verifier(workdir)
    v._run_tests = lambda command="": (5, "")  # type: ignore[assignment]
    v._check_functional(report, None, None)

    severities = {f.severity for f in report.findings}
    assert "critical" not in severities
    assert any(f.title == "Тесты не обнаружены" for f in report.findings)


def test_missing_runner_is_warning_not_critical(workdir):
    """Раннер не запустился — это не вина кода."""
    report = VerificationReport(project_id="p1")
    v = _verifier(workdir)
    v._run_tests = lambda command="": (-1, "runner недоступен")  # type: ignore[assignment]
    v._check_functional(report, None, None)

    assert not any(f.severity == "critical" for f in report.findings)
    assert any(f.title == "CI-раннер недоступен" for f in report.findings)


def test_real_failure_is_critical_with_nonempty_detail(workdir):
    report = VerificationReport(project_id="p1")
    v = _verifier(workdir)
    v._run_tests = lambda command="": (1, "1 failed")  # type: ignore[assignment]
    v._check_functional(report, None, None)

    critical = [f for f in report.findings if f.severity == "critical"]
    assert len(critical) == 1
    assert critical[0].detail.strip() == "1 failed"


def test_missing_pytest_module_treated_as_no_tests(workdir):
    """Интерпретатор есть, пакета нет — «тестов не запускали», а не провал."""
    script = workdir / "fake_pytest.py"
    script.write_text(
        "import sys\nsys.stderr.write('No module named pytest')\nsys.exit(1)\n",
        encoding="utf-8",
    )
    v = _verifier(workdir)
    rc, log = v._run_tests(f"python {script.name}")
    assert rc == 5
    assert "No module named pytest" in log


# ---------------------------------------------------------------- test_spec

def test_task_test_spec_passes(workdir):
    (workdir / "ok.txt").write_text("hello", encoding="utf-8")
    report = VerificationReport(project_id="p1")
    v = _verifier(workdir)
    v._check_functional(report, _graph("test -f ok.txt"), None)

    assert "test_spec:T1" in report.checks_run
    assert not any(f.task_id == "T1" for f in report.findings)


def test_task_test_spec_failure_is_blocking(workdir):
    """test_spec — машинный контракт задачи: провал блокирует релиз."""
    report = VerificationReport(project_id="p1")
    v = _verifier(workdir)
    v._check_functional(report, _graph("test -f missing.txt"), None)

    spec_errors = [f for f in report.findings if "test_spec" in f.title]
    assert len(spec_errors) == 1
    assert spec_errors[0].severity == "error"
    assert spec_errors[0].task_id == "T1"


def test_prose_test_spec_is_blocking_without_execution(workdir):
    """Проза вместо команды — дефект плана, а не «упавший тест»."""
    report = VerificationReport(project_id="p1")
    v = _verifier(workdir)
    v._check_functional(
        report, _graph("Проверить, что файл ok.txt содержит слово hello"), None,
    )

    prose = [f for f in report.findings if "не исполняемый" in f.title]
    assert len(prose) == 1
    assert prose[0].severity == "error"
    assert "test_spec:T1:not-executable" in report.checks_run


def test_placeholder_test_spec_skipped(workdir):
    report = VerificationReport(project_id="p1")
    v = _verifier(workdir)
    v._check_functional(report, _graph("n/a"), None)

    assert "test_spec:T1" not in report.checks_run


def test_project_dod_blocks_unparseable_python(workdir):
    """Сломанный синтаксис в файле проекта — блокирующая ошибка DoD."""
    (workdir / "app.py").write_text("def broken(:\n    pass\n", encoding="utf-8")
    report = VerificationReport(project_id="p1")
    v = _verifier(workdir)
    v._run_tests = lambda command="": (5, "")  # type: ignore[assignment]
    v._check_functional(report, None, None)

    dod = [f for f in report.findings if f.title.startswith("DoD проекта")]
    assert len(dod) == 1
    assert dod[0].severity == "critical"
    assert "app.py" in dod[0].detail


def test_quoted_js_key_grep_is_relaxed(workdir):
    """Планировщик генерирует grep без кавычек вокруг ключа JS-объекта.

    В конфиге ключ с дефисом обязан быть в кавычках ('primary-hover'), поэтому
    буквальный grep падает. Верификатор должен повторить проверку с regex,
    допускающим опциональные кавычки, и не выдавать ложный error.
    """
    (workdir / "tailwind.config.js").write_text(
        "export default { theme: { extend: { colors: {\n"
        "  primary: '#2563EB',\n"
        "  'primary-hover': '#1D4ED8',\n"
        "} } } };\n",
        encoding="utf-8",
    )
    spec = (
        "grep -q \"primary: '#2563EB'\" tailwind.config.js && "
        "grep -q \"primary-hover: '#1D4ED8'\" tailwind.config.js"
    )
    report = VerificationReport(project_id="p1")
    v = _verifier(workdir)
    v._check_task_test_spec(report, _graph(spec).tasks[0])

    assert "test_spec:T1:relaxed" in report.checks_run
    assert not any(f.task_id == "T1" for f in report.findings)


def test_relax_grep_quotes_leaves_other_specs_intact():
    from factory.agents.verifier import IndependentVerifier

    assert IndependentVerifier._relax_grep_quotes("test -f index.html") == "test -f index.html"
    assert IndependentVerifier._relax_grep_quotes("grep -q '<form' index.html") == (
        "grep -q '<form' index.html"
    )


def test_relax_hashed_vite_assets():
    """Vite добавляет хеш к имени ассета — путь надо заменить на поиск по префиксу."""
    from factory.agents.verifier import IndependentVerifier

    spec = "node -e \"fs.readFileSync('dist/assets/index.css','utf8')\""
    relaxed = IndependentVerifier._relax_grep_quotes(spec)
    assert "readdirSync('dist/assets')" in relaxed
    assert "startsWith('index')" in relaxed
    assert "endsWith('.css')" in relaxed
    assert "dist/assets/index.css" not in relaxed


def test_relax_pdf_cyrillic_marker():
    """Кириллица в PDF не кодируется — маркер проверяем транслитом."""
    from factory.agents.verifier import IndependentVerifier

    spec = "pdftotext report.pdf - | grep -q 'Отчет о комплаенсе'"
    relaxed = IndependentVerifier._relax_grep_quotes(spec)
    assert "grep -qi 'komplaense'" in relaxed
    assert "Отчет о комплаенсе" not in relaxed


# ---------------------------------------------------------------- design

def _design(criteria: list[str]) -> DesignSpec:
    return DesignSpec(
        title="T",
        screens=[DesignNode(name="S")],
        tokens=[DesignToken(name="color-primary", value="#2563EB")],
        conformance_criteria=criteria,
    )


def test_design_criterion_is_case_insensitive(workdir):
    """'Сканировать' в критерии и в файле — регистр не должен ломать проверку."""
    (workdir / "Dashboard.tsx").write_text(
        "<button>Сканировать</button>", encoding="utf-8"
    )
    v = _verifier(workdir)
    assert v._check_design_criterion("наличие кнопки с текстом 'Сканировать'", _design([]))


def test_design_criterion_quoted_literal(workdir):
    (workdir / "page.tsx").write_text("const t = 'Индекс безопасности';", encoding="utf-8")
    v = _verifier(workdir)
    assert v._check_design_criterion(
        "наличие карточки 'Индекс безопасности' с числовым значением", _design([])
    )


def test_design_criterion_equals_value(workdir):
    (workdir / "tailwind.config.js").write_text("borderRadius: '12px'", encoding="utf-8")
    v = _verifier(workdir)
    assert v._check_design_criterion("радиус карточек = 12px", _design([]))


def test_design_criterion_ignores_node_modules(workdir):
    """node_modules содержит любую строку — он не должен подтверждать критерий."""
    nm = workdir / "node_modules" / "pkg"
    nm.mkdir(parents=True)
    (nm / "index.js").write_text("Сканировать", encoding="utf-8")
    v = _verifier(workdir)
    assert not v._check_design_criterion("наличие кнопки с текстом 'Сканировать'", _design([]))


def test_design_conformance_full_pass(workdir):
    (workdir / "a.tsx").write_text(
        "<h1>Обзор комплаенса</h1><button>Сканировать</button>", encoding="utf-8"
    )
    report = VerificationReport(project_id="p1")
    v = _verifier(workdir)
    v._check_design(
        report,
        _design([
            "заголовок h1 присутствует и содержит 'Обзор комплаенса'",
            "наличие кнопки с текстом 'Сканировать'",
        ]),
    )
    assert report.design_conformance_pct == 100.0
    assert not report.findings


# ---------------------------------------------------------------- metrics

def test_metrics_from_file(tmp_path):
    proj = tmp_path / "p1"
    proj.mkdir()
    (proj / "metrics.json").write_text(
        json.dumps({"dau": 120, "conversion": 0.05, "mrr": 99.5, "retention": 0.4}),
        encoding="utf-8",
    )
    m = MetricsAggregator(tmp_path).collect("p1")
    assert m.has_data
    assert m.dau == 120
    assert m.daily_unique_users == 120  # fallback на dau
    assert m.mrr == 99.5
    assert m.source == "metrics.json"


def test_metrics_deploy_only_has_no_fake_numbers(tmp_path):
    m = MetricsAggregator(tmp_path).collect("p1", {"ok": True, "url": "https://x"})
    assert m.source == "deploy_only"
    assert m.dau == 0


def test_metrics_none_when_no_sources(tmp_path):
    m = MetricsAggregator(tmp_path).collect("p1")
    assert not m.has_data
    assert m.source == "none"


def test_metrics_broken_json_does_not_raise(tmp_path):
    proj = tmp_path / "p1"
    proj.mkdir()
    (proj / "metrics.json").write_text("{not json", encoding="utf-8")
    m = MetricsAggregator(tmp_path).collect("p1")
    assert m.source == "error"
    assert m.dau == 0
