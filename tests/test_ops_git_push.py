"""Регрессия: git push в ops_node не должен падать на строковом workdir_root."""

from __future__ import annotations

import subprocess
from pathlib import Path

from factory.services.git_service import GitService


def test_git_push_workdir_from_string(tmp_path):
    """Проверяем сам путь, который строит ops_node: Path(str) / project_id."""
    root = str(tmp_path / "projects")
    project = tmp_path / "projects" / "demo"
    project.mkdir(parents=True)
    (project / "index.html").write_text("<html></html>", encoding="utf-8")

    git = GitService(Path(root) / "demo")
    assert git.workdir == project
    git.init()
    sha = git.commit_all("init")
    assert sha
    assert subprocess.run(
        ["git", "log", "--oneline", "-1"], cwd=project,
        capture_output=True, text=True,
    ).returncode == 0
