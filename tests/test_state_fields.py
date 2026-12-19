"""Схема состояния должна содержать все поля, которые пишут узлы графа."""

from __future__ import annotations

from factory.graph.state import FactoryState


def test_ops_fields_declared():
    """deploy_result/metrics терялись, если их нет в схеме состояния."""
    fields = set(FactoryState.__annotations__)
    assert "deploy_result" in fields
    assert "metrics" in fields
    assert "git_push" in fields
    assert "published" in fields
