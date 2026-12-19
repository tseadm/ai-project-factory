"""Промпт планировщика: test_spec не должен зависеть от CSS-фреймворка."""

from __future__ import annotations

from factory.agents.planner import PlanningCouncil
from factory.domain.idea import Idea, RevenueEstimate


def test_prompt_forbids_tailwind_specific_checks():
    idea = Idea(
        title="Лендинг записи",
        description="Онлайн-запись клиентов",
        target_market="SMB",
        revenue_estimate_monthly_usd=RevenueEstimate(low=100, mid=500, high=1000),
        effort_estimate_days=5,
        competition_score=0.4,
        confidence=0.6,
    )
    prompt = PlanningCouncil._architect_prompt(None, idea, None, "", None)  # type: ignore[arg-type]
    assert "ЗАПРЕЩЕНО требовать классы Tailwind" in prompt
    assert "bg-*" in prompt
    assert "tailwind.config.js" not in prompt


def test_prompt_requires_cross_task_contracts():
    """Задачи обязаны договориться об именах: contracts + depends_on на владельца файла."""
    idea = Idea(
        title="VoiceOps",
        description="Голосовые заметки в план задач",
        target_market="SMB",
        revenue_estimate_monthly_usd=RevenueEstimate(low=100, mid=500, high=1000),
        effort_estimate_days=5,
        competition_score=0.4,
        confidence=0.6,
        core_features=["Голосовые заметки"],
    )
    prompt = PlanningCouncil._architect_prompt(None, idea, None, "", None)  # type: ignore[arg-type]
    assert "TaskGraph.contracts" in prompt
    assert "depends_on у задачи-создателя" in prompt
    # Функции идеи перечислены в промпте — иначе модель про них не знает.
    assert "Голосовые заметки" in prompt
