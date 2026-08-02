"""QA / FIX слой (раздел 5): тесты и диагностика ошибок.

Порядок эскалации:
1. CI (GitHub Actions / локальный runner) прогоняет тесты при каждом коммите.
2. Если тест красный — созывается LLM-совет (DeepSeek + Kimi + Gemini),
   получает: упавший тест, state.json, diff последнего коммита (не весь репо).
3. Совет предлагает патч -> CI снова -> до max_retries попыток.
4. После лимита — эскалация владельцу (гейт HUMAN_ESCALATION).
"""

from __future__ import annotations

import logging
import subprocess
from dataclasses import dataclass, field

from pydantic import BaseModel

from factory.agents.base import Agent
from factory.domain.state import ProjectState
from factory.llm import LLMClient, StructuredOutputError

logger = logging.getLogger("factory.agents.qa")


class PatchProposal(BaseModel):
    """Строгий контракт QA-совета: диагноз + unified diff."""

    diagnosis: str
    diff: str


@dataclass
class QAOutcome:
    passed: bool
    test_log: str = ""
    attempts: int = 0
    patches: list[str] = field(default_factory=list)
    escalated_to_owner: bool = False
    escalation_reason: str = ""


class QACouncil:
    """Совет по исправлению падающих тестов (не весь репозиторий — только контекст)."""

    def __init__(self, llm: LLMClient, workdir: str, max_attempts: int = 3, council_providers: list[str] | None = None):
        self.llm = llm
        self.workdir = workdir
        self.max_attempts = max_attempts
        self.council_providers = council_providers or ["deepseek", "kimi", "gemini"]

    # ------------------------------------------------------------------

    def run_tests(self, command: str = "python -m pytest -q") -> tuple[int, str]:
        """CI: локальный прогон тестов. Возвращает (returncode, лог)."""
        try:
            r = subprocess.run(
                command.split(),
                cwd=self.workdir,
                capture_output=True,
                text=True,
                timeout=600,
            )
            return r.returncode, (r.stdout + r.stderr)[-4000:]
        except subprocess.TimeoutExpired as exc:
            return -1, f"test timeout: {exc}"

    def diagnose_and_fix(self, task_id: str, state: ProjectState, last_diff: str, failed_log: str) -> QAOutcome:
        """Полный цикл QA для одной задачи: до max_attempts попыток, затем эскалация."""
        outcome = QAOutcome(passed=False, test_log=failed_log)
        for attempt in range(1, self.max_attempts + 1):
            outcome.attempts = attempt
            logger.info("QA попытка %d/%d для %s", attempt, self.max_attempts, task_id)
            patch = self._ask_council(task_id, state, last_diff, failed_log)
            if patch is None:
                continue
            outcome.patches.append(patch)
            applied = self._apply_patch(patch)
            if not applied:
                continue
            rc, log = self.run_tests()
            if rc == 0:
                outcome.passed = True
                outcome.test_log = log[-2000:]
                return outcome
            failed_log = log
        outcome.escalated_to_owner = True
        outcome.escalation_reason = (
            f"Задача {task_id} не прошла тесты за {self.max_attempts} попыток LLM-совета — нужен человек"
        )
        return outcome

    # ------------------------------------------------------------------

    def _ask_council(self, task_id: str, state: ProjectState, last_diff: str, failed_log: str) -> str | None:
        """Совет (первые провайдеры из council_providers) предлагает патч."""
        prompt = (
            f"Задача {task_id} упала на тестах.\n"
            f"state.json:\n{state.to_json()}\n"
            f"Последний diff:\n{last_diff[:3000]}\n"
            f"Лог падения:\n{failed_log[:3000]}\n"
            "Верни JSON {diagnosis: str, diff: unified-diff} для git apply."
        )
        for provider in self.council_providers:
            try:
                resp = self.llm.complete_json(prompt, schema=PatchProposal, provider=provider, temperature=0.1)
                return resp.diff
            except (StructuredOutputError, Exception) as exc:  # noqa: BLE001
                logger.warning("Советник %s не дал патч: %s", provider, exc)
        return None

    def _apply_patch(self, patch: str) -> bool:
        import subprocess as sp

        patch_file = f"{self.workdir}/.qa_patch.diff"
        with open(patch_file, "w", encoding="utf-8") as fh:
            fh.write(patch)
        r = sp.run(
            ["git", "apply", patch_file],
            cwd=self.workdir,
            capture_output=True,
            text=True,
        )
        return r.returncode == 0
