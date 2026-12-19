"""Регрессионные тесты применения git-патчей с относительным workdir.

Покрывает баг: git apply запускался с cwd=workdir, а патч-файл писался по
относительному пути -> путь задваивался (can't open patch 'data/projects/<pid>/...').
Теперь патч-файлы пишутся по абсолютному пути.
"""

from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

from factory.agents.qa import QACouncil
from factory.services.git_service import GitService


def _git(cwd: Path, *args: str) -> subprocess.CompletedProcess:
    return subprocess.run(["git", *args], cwd=cwd, capture_output=True, text=True)


@pytest.fixture()
def rel_workdir(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """workdir как ОТНОСИТЕЛЬНЫЙ путь от cwd (как в узлах графа)."""
    # создаём data/projects/<pid> относительно tmp_path и переходим в tmp_path
    pid = "rel-project"
    workdir = tmp_path / "data" / "projects" / pid
    workdir.mkdir(parents=True, exist_ok=True)
    monkeypatch.chdir(tmp_path)
    # git init + файл-мишень
    _git(workdir, "init", "-q")
    _git(workdir, "config", "user.email", "t@t.local")
    _git(workdir, "config", "user.name", "T")
    (workdir / "app.py").write_text("value = 1\n", encoding="utf-8")
    _git(workdir, "add", "-A")
    _git(workdir, "commit", "-q", "-m", "init")
    # относительный путь от cwd (tmp_path)
    return Path("data/projects") / pid


def test_git_apply_patch_with_relative_workdir(rel_workdir: Path) -> None:
    """GitService.apply_patch не должен падать на 'can't open patch' при относительном workdir."""
    svc = GitService(rel_workdir)
    patch = "--- a/app.py\n+++ b/app.py\n@@ -1 +1 @@\n-value = 1\n+value = 2\n"
    svc.apply_patch(patch)
    content = (rel_workdir / "app.py").read_text(encoding="utf-8")
    assert content == "value = 2\n"


def test_qa_apply_patch_with_relative_workdir(rel_workdir: Path) -> None:
    """QACouncil._apply_patch применяет diff при относительном workdir."""
    council = QACouncil.__new__(QACouncil)  # type: ignore[misc] # без полной инициализации
    council.workdir = str(rel_workdir)
    patch = "--- a/app.py\n+++ b/app.py\n@@ -1 +1 @@\n-value = 1\n+value = 3\n"
    assert council._apply_patch(patch) is True
    content = (rel_workdir / "app.py").read_text(encoding="utf-8")
    assert content == "value = 3\n"


def test_sanitize_patch_unfolds_backslash_continuation() -> None:
    """Санитайзер разворачивает backslash line-continuation, который LLM вставляет в патч."""
    raw = (
        "--- a/app.py\n"
        "+++ b/app.py\n"
        "@@ -1 +1 @@\n"
        "-value = 1\n"
        "+value = 2  # --sho\\\n"
        "w-source line\n"
    )
    clean = GitService._sanitize_patch(raw)
    assert "--show-source line" in clean
    assert not any(ln.rstrip().endswith("\\") for ln in clean.splitlines())


def test_apply_patch_with_wrong_hunk_counter(rel_workdir: Path) -> None:
    """git apply --recount: LLM пишет неверный счётчик строк в @@, git сам пересчитывает.

    В патче объявлено +1,1 (1 новая строка), а реально добавлено 2 строки.
    Без --recount git бы сказал 'corrupt patch'; с --recount патч применяется.
    """
    svc = GitService(rel_workdir)
    patch = (
        "--- a/app.py\n"
        "+++ b/app.py\n"
        "@@ -1,1 +1,1 @@\n"  # заведомо неверный счётчик
        "-value = 1\n"
        "+value = 2\n"
        "+# extra line\n"
    )
    svc.apply_patch(patch)
    content = (rel_workdir / "app.py").read_text(encoding="utf-8")
    assert content == "value = 2\n# extra line\n"


def test_apply_patch_new_file_for_existing_file(rel_workdir: Path) -> None:
    """LLM шлёт 'new file mode' для файла, который уже в git -> конвертируем в modify.

    Воспроизводит E2E-баг: T4 создал пустой app/api/routes.py, T8 снова прислал
    'new file mode 100644' для существующего файла -> git apply падал
    'already exists in working directory'.
    """
    svc = GitService(rel_workdir)
    # создаём целевой файл (в git), затем патч как 'new file' для него
    (rel_workdir / "routes.py").write_text("", encoding="utf-8")
    _git(rel_workdir, "add", "routes.py")
    _git(rel_workdir, "commit", "-q", "-m", "add routes.py")
    patch = (
        "diff --git a/routes.py b/routes.py\n"
        "new file mode 100644\n"
        "index 0000000..e69de29\n"
        "--- /dev/null\n"
        "+++ b/routes.py\n"
        "@@ -0,0 +1,3 @@\n"
        "+def handler():\n"
        "+    return 42\n"
        "+\n"
    )
    svc.apply_patch(patch)
    content = (rel_workdir / "routes.py").read_text(encoding="utf-8")
    assert "def handler():" in content
    assert "return 42" in content


def test_apply_patch_missing_plus_for_top_level_defs(rel_workdir: Path) -> None:
    """LLM забыл префикс '+' у top-level 'def'-строк внутри new-file hunk.

    Воспроизводит E2E-баг (T8): внутри hunk'а строки
    'def _heuristic_score(...)', 'def _openai_score(...)' шли БЕЗ '+',
    git apply падал: 'unexpected line: def _heuristic_score' / 'corrupt patch at line N'.
    Санитайзер должен добавить '+' только к hunk-строкам, не трогая метаданные.
    """
    svc = GitService(rel_workdir)
    patch = (
        "diff --git a/text_detection.py b/text_detection.py\n"
        "new file mode 100644\n"
        "index 0000000..e69de29\n"
        "--- /dev/null\n"
        "+++ b/text_detection.py\n"
        "@@ -0,0 +1,14 @@\n"
        "+import os\n"
        "+\n"
        "+\n"
        "def _heuristic_score(text: str) -> float:\n"
        "+    return 0.5\n"
        "+\n"
        "\n"
        "def _openai_score(text: str) -> float:\n"
        "+    return 0.0\n"
    )
    svc.apply_patch(patch)
    content = (rel_workdir / "text_detection.py").read_text(encoding="utf-8")
    assert "def _heuristic_score(text: str) -> float:" in content
    assert "def _openai_score(text: str) -> float:" in content
    assert "return 0.5" in content


def test_apply_patch_new_file_hunk_for_existing_file_with_content(rel_workdir: Path) -> None:
    """LLM шлёт new-file hunk '@@ -0,0 +N @@' (БЕЗ 'new file mode')
    для файла, который уже существует в git и содержит строки.

    Воспроизводит E2E-баг (T11): app/jobs.py в HEAD содержал одну пустую
    строку ('\\n'), а LLM прислал секцию '--- a/app/jobs.py' + '@@ -0,0 +1,20 @@'.
    git apply падал: 'patch does not apply'. Теперь _fix_existing_new_files
    пересобирает секцию в корректный modify-патч (difflib) по HEAD-содержимому.
    """
    svc = GitService(rel_workdir)
    # файл существует в HEAD и содержит одну пустую строку
    (rel_workdir / "jobs.py").write_text("\n", encoding="utf-8")
    _git(rel_workdir, "add", "jobs.py")
    _git(rel_workdir, "commit", "-q", "-m", "add jobs.py")
    patch = (
        "diff --git a/jobs.py b/jobs.py\n"
        "index 8b13789..3a2b1c4 100644\n"
        "--- a/jobs.py\n"
        "+++ b/jobs.py\n"
        "@@ -0,0 +1,8 @@\n"
        "+from app.models import db, ScanTask, Post\n"
        "+import logging\n"
        "+\n"
        "+logger = logging.getLogger(__name__)\n"
        "+\n"
        "+def enqueue_scan(task_id):\n"
        "+    pass\n"
    )
    svc.apply_patch(patch)
    content = (rel_workdir / "jobs.py").read_text(encoding="utf-8")
    assert "from app.models import db, ScanTask, Post" in content
    assert "def enqueue_scan(task_id):" in content
    assert "pass" in content


def test_snapshot_lists_files_and_content(rel_workdir: Path) -> None:
    """Снапшот репозитория для LLM: дерево файлов + содержимое непустых файлов.

    E2E-баг: executor давал LLM только state.json -> модель галлюцинировала
    структуру (Flask, celery, config.py) и патчила несуществующие файлы.
    Снапшот должен показывать реальные имена файлов и их содержимое.
    """
    (rel_workdir / "app.py").write_text("value = 1\n", encoding="utf-8")
    (rel_workdir / "app").mkdir(exist_ok=True)
    (rel_workdir / "app" / "api.py").write_text("def handler():\n    return 42\n", encoding="utf-8")
    (rel_workdir / "empty.txt").write_text("", encoding="utf-8")
    _git(rel_workdir, "add", "-A")
    _git(rel_workdir, "commit", "-q", "-m", "snapshot test files")

    svc = GitService(rel_workdir)
    snap = svc.snapshot(max_files=10, per_file=20)
    assert "app.py" in snap
    assert "app/api.py" in snap
    assert "empty.txt" in snap
    assert "value = 1" in snap
    assert "def handler():" in snap
    assert "пустой файл: empty.txt" in snap


class TestGitPush:
    """Публикация кода в remote: настройка, push, изоляция ошибок."""

    @staticmethod
    def _repo(tmp_path):
        from factory.services.git_service import GitService

        work = tmp_path / "proj"
        work.mkdir()
        (work / "index.html").write_text("<h1>hi</h1>", encoding="utf-8")
        git = GitService(work)
        git.init()
        return git

    def test_has_remote_false_initially(self, tmp_path):
        git = self._repo(tmp_path)
        assert git.has_remote() is False

    def test_set_remote_is_idempotent(self, tmp_path):
        git = self._repo(tmp_path)
        git.set_remote("https://example.com/a.git")
        assert git.has_remote() is True
        git.set_remote("https://example.com/b.git")  # set-url, не add
        assert git.has_remote() is True

    def test_push_to_local_bare_remote(self, tmp_path):
        """Реальный push в локальный bare-репозиторий (без сети)."""
        bare = tmp_path / "remote.git"
        subprocess.run(["git", "init", "--bare", str(bare)], check=True, capture_output=True)

        git = self._repo(tmp_path)
        git.set_remote(str(bare))
        git.push(branch="main")

        sha = git.head_sha()
        assert sha
        # Коммит реально доехал до remote
        out = subprocess.run(
            ["git", "--git-dir", str(bare), "rev-parse", "main"],
            capture_output=True, text=True,
        )
        assert out.returncode == 0
        assert out.stdout.strip() == sha

    def test_push_without_remote_raises(self, tmp_path):
        from factory.services.git_service import GitError

        git = self._repo(tmp_path)
        with pytest.raises(GitError, match="remote"):
            git.push()

    def test_push_non_repo_raises(self, tmp_path):
        from factory.services.git_service import GitError, GitService

        plain = tmp_path / "plain"
        plain.mkdir()
        with pytest.raises(GitError, match="git-репозиторий"):
            GitService(plain).push()
