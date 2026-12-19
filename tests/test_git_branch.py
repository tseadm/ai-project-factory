"""Ветка git на проект: общий remote не должен перетирать историю."""

from __future__ import annotations

from types import SimpleNamespace

from factory.graph.nodes import git_branch_for


def test_project_branch_by_default():
    s = SimpleNamespace(git_branch_per_project=True, git_branch="main")
    assert git_branch_for(s, "real-6") == "project/real-6"


def test_shared_branch_when_disabled():
    s = SimpleNamespace(git_branch_per_project=False, git_branch="main")
    assert git_branch_for(s, "real-6") == "main"


def test_empty_project_falls_back():
    s = SimpleNamespace(git_branch_per_project=True, git_branch="develop")
    assert git_branch_for(s, "") == "develop"
