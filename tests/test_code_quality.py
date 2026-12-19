"""Фаза 9: валидация сгенерированного кода и безопасная запись файлов."""

from __future__ import annotations

import pytest


def test_html_validation_catches_unclosed_tags():
    from factory.services.code_validation import validate_text

    ok = "<!DOCTYPE html><html><body><h1>x</h1></body></html>"
    assert validate_text("index.html", ok) == []

    bad = "<html><body><div><h1>x</h1></body></html>"
    errors = validate_text("index.html", bad)
    assert any("не закрыт" in e for e in errors)

    stray = "<html><body></body></html></div>"
    assert any("лишний" in e for e in validate_text("index.html", stray))


def test_python_json_css_validation():
    from factory.services.code_validation import validate_text

    assert validate_text("app.py", "def x():\n    return 1\n") == []
    assert validate_text("app.py", "def x(:\n") != []
    assert validate_text("data.json", '{"a": 1}') == []
    assert validate_text("data.json", "{broken") != []
    assert validate_text("style.css", "body { color: red; }") == []
    assert validate_text("style.css", "body { color: red;") != []


def test_write_files_blocks_escape_and_writes(tmp_path):
    from factory.services.git_service import GitError, GitService

    git = GitService(tmp_path)
    written = git.write_files({"index.html": "<html></html>", "js/app.js": "console.log(1)"})
    assert written == ["index.html", "js/app.js"]
    assert (tmp_path / "index.html").read_text() == "<html></html>"
    assert (tmp_path / "js" / "app.js").exists()

    with pytest.raises(GitError):
        git.write_files({"../escape.txt": "x"})
    with pytest.raises(GitError):
        git.write_files({"/etc/passwd": "x"})


def test_planner_uses_role_provider():
    from types import SimpleNamespace

    from factory.agents.planner import PlanningCouncil
    from factory.domain.idea import Idea, RevenueEstimate
    from factory.domain.task import TaskGraph

    calls: list[str | None] = []

    class _LLM:
        settings = None

        def complete_json(self, prompt, schema, provider=None, temperature=0.0):
            calls.append(provider)
            return TaskGraph(architecture_summary="ok", tasks=[])

        def chat(self, messages, provider=None, temperature=0.0):
            calls.append(provider)
            return SimpleNamespace(content="OK")

    idea = Idea(
        title="Лендинг",
        description="Одностраничник",
        target_market="МСБ",
        revenue_estimate_monthly_usd=RevenueEstimate(low=1, mid=2, high=3),
        effort_estimate_days=3,
        competition_score=0.5,
        confidence=0.5,
    )
    graph, _note = PlanningCouncil(_LLM(), provider="deepseek_reasoner").plan(idea)
    assert graph is not None
    assert set(calls) == {"deepseek_reasoner"}


def test_qa_files_mode_fixes_and_commits(tmp_path):
    from factory.agents.qa import QACouncil, QAFile, QAFilesPatch
    from factory.domain.state import ProjectState
    from factory.services.git_service import GitService

    GitService(tmp_path).init()

    class _LLM:
        def complete_json(self, prompt, schema, provider=None, temperature=0.0):
            return QAFilesPatch(
                diagnosis="починили",
                files=[QAFile(path="index.html", content="<html><body><h1>ok</h1></body></html>")],
            )

    council = QACouncil(
        llm=_LLM(), workdir=str(tmp_path), tournament=True,
        candidates=1, call_budget=1, write_mode="files",
    )
    council.run_tests = lambda command="python -m pytest -q": (0, "ok")

    outcome = council.diagnose_and_fix("T1", ProjectState.from_tasks("p", {}), "", "red")
    assert outcome.passed is True
    assert (tmp_path / "index.html").exists()
    assert (tmp_path / "index.html").read_text().startswith("<html>")


def test_qa_files_mode_rejects_invalid_html(tmp_path):
    from factory.agents.qa import QACouncil, QAFile, QAFilesPatch
    from factory.domain.state import ProjectState

    class _LLM:
        def complete_json(self, prompt, schema, provider=None, temperature=0.0):
            return QAFilesPatch(
                diagnosis="плохо",
                files=[QAFile(path="index.html", content="<html><body><div></body></html>")],
            )

    council = QACouncil(
        llm=_LLM(), workdir=str(tmp_path), tournament=True,
        candidates=1, call_budget=1, write_mode="files",
    )
    council.run_tests = lambda command="python -m pytest -q": (0, "ok")
    outcome = council.diagnose_and_fix("T1", ProjectState.from_tasks("p", {}), "", "red")
    assert outcome.passed is False
    assert not (tmp_path / "index.html").exists()
    assert outcome.candidates[0]["fitness"] == -1


def test_verifier_reports_invalid_artifacts(tmp_path):
    from factory.agents.verifier import IndependentVerifier
    from factory.domain.verification import VerificationReport

    (tmp_path / "index.html").write_text("<html><body><div></body></html>", encoding="utf-8")
    verifier = IndependentVerifier(llm=None, workdir=tmp_path)
    report = VerificationReport(project_id="p")
    verifier._check_artifacts(report)
    assert any("Невалидный" in f.title for f in report.findings)
    assert report.verdict != "passed" or report.findings


def test_validate_many_returns_only_broken():
    from factory.services.code_validation import format_errors, validate_many

    bad = validate_many({
        "ok.html": "<html><body></body></html>",
        "bad.html": "<html><body><div></body></html>",
    })
    assert set(bad) == {"bad.html"}
    assert "bad.html" in format_errors(bad)
