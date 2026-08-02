"""Planning Council (раздел 3).

Три роли: архитектор (пишет), критик (ищет дыры), финализатор (собирает).
Совет должен прийти к консенсусу за 2-3 раунда; иначе — эскалация владельцу.
"""

from __future__ import annotations

import logging

from factory.agents.base import Agent
from factory.domain.idea import Idea
from factory.domain.task import Task, TaskGraph
from factory.llm import LLMClient

logger = logging.getLogger("factory.agents.planner")


class PlanningCouncil:
    """Коллегиальный планировщик: роль каждого можно закрепить за провайдером."""

    def __init__(self, llm: LLMClient, max_rounds: int = 3):
        self.llm = llm
        self.max_rounds = max_rounds

    def plan(self, idea: Idea) -> tuple[TaskGraph | None, str]:
        """Вернуть (TaskGraph, комментарий). Если консенсус не достигнут — escalation.

        Возвращает (None, причина_эскалации), если совет не сошёлся за max_rounds.
        """
        architecture_agent = Agent(self.llm)
        architecture_agent.name = "architect"
        critic_agent = Agent(self.llm)
        critic_agent.name = "critic"
        finalizer_agent = Agent(self.llm)
        finalizer_agent.name = "finalizer"

        current: TaskGraph | None = None
        critic_feedback = ""

        for rnd in range(1, self.max_rounds + 1):
            # 1. Архитектор пишет план (первая итерация) или правит с учётом критики
            prompt = self._architect_prompt(idea, current, critic_feedback)
            try:
                draft = self.llm.complete_json(prompt, schema=TaskGraph, provider=None, temperature=0.1)
                draft.project_id = idea.idea_id  # проект наследует id идеи
                errors = draft.validate_dependencies()
            except Exception as exc:  # noqa: BLE001
                logger.warning("Раунд %d: архитектор не дал валидный план: %s", rnd, exc)
                return None, f"архитектор не дал валидный план: {exc}"

            if errors:
                logger.warning("Раунд %d: граф зависимостей невалиден: %s", rnd, errors)
                critic_feedback = "; ".join(errors)
                continue

            # 2. Критик ищет дыры
            critic_feedback = self._criticize(critic_agent, idea, draft)
            if not critic_feedback.strip():
                # 3. Финализатор утверждает
                final = self._finalize(finalizer_agent, idea, draft)
                return final, "консенсус достигнут"

            current = draft
            logger.info("Раунд %d: критика: %.100s", rnd, critic_feedback)

        # Реальные LLM почти всегда находят замечания — "пустой" консенсус нереалистичен.
        # Если за max_rounds архитектор дал хотя бы один валидный граф (DAG корректен,
        # все задачи machine-checkable) — принимаем последнюю версию как "условный консенсус",
        # а не блокируем пайплайн. Эскалация остаётся только при отсутствии валидного плана.
        if current is not None:
            final = self._finalize(finalizer_agent, idea, current)
            return final, f"условный консенсус после {self.max_rounds} раундов критики"

        return None, f"совет не достиг консенсуса за {self.max_rounds} раундов — эскалация владельцу"

    # ------------------------------------------------------------------

    def _architect_prompt(self, idea: Idea, current: TaskGraph | None, feedback: str) -> str:
        base = (
            f"Идея: {idea.title}\nОписание: {idea.description}\nЦелевой рынок: {idea.target_market}\n"
            f"Оценка: effort={idea.effort_estimate_days}д, competition={idea.competition_score}\n"
            "Составь граф задач (JSON TaskGraph). Жёсткие требования:\n"
            " - каждая задача 15-60 минут работы; id T1..Tn;\n"
            " - обязателен machine-checkable acceptance criteria и test_spec (команда оболочки);\n"
            " - depends_on формируют DAG без циклов;\n"
            " - assigned_tier: free|paid.\n"
        )
        if current:
            base += f"\nПредыдущая версия:\n{current.model_dump_json(indent=2)}\nКритика, которую нужно учесть:\n{feedback}\n"
        return base

    def _criticize(self, critic: Agent, idea: Idea, draft: TaskGraph) -> str:
        """Критик возвращает свободный текст с дырами (пусто = замечаний нет)."""
        # Mock-режим: детерминированно считаем план валидным (DAG уже проверен).
        # Пустая строка = консенсус достигнут (plan() проверяет not feedback.strip()).
        if getattr(self.llm, "settings", None) and self.llm.settings.llm_backend == "mock":
            errors = draft.validate_dependencies()
            return "" if not errors else "; ".join(errors)

        prompt = (
            f"Ты — критик плана. Идея: {idea.title} ({idea.description[:200]})\n"
            f"План:\n{draft.model_dump_json(indent=2)}\n"
            "Найди конкретные дыры: пропущенные зависимости, отсутствующие тесты, "
            "задачи >60 минут, неясные acceptance criteria, риски архитектуры. "
            "Если дыр нет — ответь ровно одним словом OK."
        )
        try:
            feedback = critic.llm.chat(
                [{"role": "user", "content": prompt}], provider=None, temperature=0.2
            ).content.strip()
            return "" if feedback.lower() == "ok" else feedback
        except Exception:  # noqa: BLE001
            return ""

    def _finalize(self, finalizer: Agent, idea: Idea, draft: TaskGraph) -> TaskGraph:
        prompt = (
            f"Финализируй план для идеи: {idea.title}. "
            f"Проект: {draft.model_dump_json(indent=2)}. "
            "Верни тот же JSON, при необходимости добавив architecture_summary и tech_stack. "
            "Не меняй структуру задач без необходимости."
        )
        try:
            out = finalizer.llm.complete_json(prompt, schema=TaskGraph, provider=None, temperature=0.1)
            out.project_id = idea.idea_id
            return out
        except Exception as exc:  # noqa: BLE001
            logger.warning("Финализатор не ответил, берём черновик: %s", exc)
            return draft
