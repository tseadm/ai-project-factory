"""Порядок моделей в TaskExecutor: роль-фикс кодера важнее выбора роутера."""

from __future__ import annotations

from types import SimpleNamespace

from factory.agents.executor import TaskExecutor


def test_preferred_provider_goes_first():
    settings = SimpleNamespace(
        executor_provider="openrouter",
        executor_fallback_provider="deepseek",
    )
    assert TaskExecutor._provider_order("deepseek", settings) == ["openrouter", "deepseek"]


def test_fallback_used_when_no_preferred():
    settings = SimpleNamespace(executor_provider="", executor_fallback_provider="openrouter")
    assert TaskExecutor._provider_order("deepseek", settings) == ["deepseek", "openrouter"]


def test_duplicates_removed():
    settings = SimpleNamespace(executor_provider="deepseek", executor_fallback_provider="deepseek")
    assert TaskExecutor._provider_order("deepseek", settings) == ["deepseek"]


def test_without_settings():
    assert TaskExecutor._provider_order("deepseek", None) == ["deepseek"]
