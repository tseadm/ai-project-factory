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
import shlex
import subprocess
import sys
from dataclasses import dataclass, field

from pydantic import BaseModel

from factory.domain.state import ProjectState
from factory.domain.task import Task
from factory.llm import LLMClient, StructuredOutputError
from factory.services.code_validation import format_errors, validate_many
from factory.services.test_spec import harden_test_spec, is_executable_spec, shell_env

logger = logging.getLogger("factory.agents.qa")

# Файлы «бухгалтерии»: их правка не делает задачу выполненной.
_BOOKKEEPING = ("state.json", "readme.md")


def _is_bookkeeping(path: str) -> bool:
    p = (path or "").strip().lstrip("./").lower()
    return p in _BOOKKEEPING or p.startswith(".") or p.endswith(".pyc")


def _touches_code(files: dict[str, str]) -> bool:
    """True — патч меняет хоть один файл кода, а не только state.json/README."""
    return any(not _is_bookkeeping(p) for p in files)


def _task_context(task: Task | None, task_spec: str = "") -> str:
    """Блок промпта «что требуется от задачи» (критерий «сделано»).

    Инцидент real-9: совет получал только лог падения, снапшот и diff — но не
    описание задачи и не её критерии приёмки. Модель знала «что упало», но не
    знала «что должно быть», и вернула патч с одним `state.json`. Требования
    задачи обязаны быть в промпте: патч оценивается прогоном `test_spec`.
    """
    spec = ((task.test_spec if task else "") or task_spec or "").strip()
    if task is None:
        return (
            f"=== ЧТО ТРЕБУЕТСЯ ОТ ЗАДАЧИ ===\n"
            f"Машинная проверка (test_spec, обязана пройти): {spec}\n"
            if spec else ""
        )
    criteria = "\n".join(f"  - {c}" for c in task.acceptance_criteria)
    return (
        "=== ЧТО ТРЕБУЕТСЯ ОТ ЗАДАЧИ (критерий «сделано») ===\n"
        f"Задача {task.task_id}: {task.title}\n"
        f"Описание: {task.description}\n"
        f"Критерии приёмки:\n{criteria}\n"
        f"Машинная проверка (test_spec, обязана пройти): {spec}\n"
        "Патч, который не реализует эти критерии, задачу не закрывает: после него "
        "test_spec всё равно прогонится и упадёт.\n"
    )


class PatchProposal(BaseModel):
    """Строгий контракт QA-совета: диагноз + unified diff."""

    diagnosis: str
    diff: str


class QAFile(BaseModel):
    path: str
    content: str


class QAFilesPatch(BaseModel):
    """Files-режим QA: полное содержимое исправленных файлов."""

    diagnosis: str = ""
    files: list[QAFile]


@dataclass
class QAOutcome:
    passed: bool
    test_log: str = ""
    attempts: int = 0
    patches: list[str] = field(default_factory=list)
    escalated_to_owner: bool = False
    escalation_reason: str = ""
    # Турнир патчей: кто участвовал, кто выиграл и почему
    candidates: list[dict] = field(default_factory=list)
    winner: str = ""


class QACouncil:
    """Совет по исправлению падающих тестов (не весь репозиторий — только контекст)."""

    def __init__(
        self,
        llm: LLMClient,
        workdir: str,
        max_attempts: int = 3,
        council_providers: list[str] | None = None,
        tournament: bool = False,
        candidates: int = 3,
        call_budget: int = 6,
        write_mode: str = "files",
    ):
        self.llm = llm
        self.workdir = workdir
        self.max_attempts = max_attempts
        self.council_providers = council_providers or ["deepseek", "kimi", "gemini"]
        # Турнир: кандидаты оцениваются объективно — прогоном тестов.
        self.tournament = tournament
        self.candidates = max(1, candidates)
        self.call_budget = max(1, call_budget)
        self.write_mode = write_mode

    # ------------------------------------------------------------------

    def spec_passes(self, task_spec: str) -> tuple[bool, str]:
        """Выполнить `test_spec` задачи: это и есть критерий «задача сделана».

        Инцидент real-9: T3 упал, QA-турнир принял патч, где единственным файлом
        был `state.json` — потому что `run_tests()` (pytest по репозиторию) был
        зелёным из-за чужого теста `tests/test_db.py`. Задача стала `done`,
        а `app/notifier.py` не существовал: 11 блокирующих находок верификатора
        и ложные 56% «выполненных задач» в quality_score.
        """
        spec = (task_spec or "").strip()
        if not spec or spec.lower() in ("n/a", "none", "-", "—"):
            return True, ""
        if not is_executable_spec(spec):
            return True, ""  # проза: исполнять нечего, решает CI проекта
        try:
            r = subprocess.run(
                harden_test_spec(spec),
                shell=True,
                cwd=self.workdir,
                env=shell_env(),
                capture_output=True,
                text=True,
                timeout=120,
            )
        except Exception as exc:  # noqa: BLE001 — проверка не должна ронять QA
            return False, f"test_spec не запустился: {exc}"
        return r.returncode == 0, (r.stdout + r.stderr)[-600:]

    def run_tests(self, command: str = "") -> tuple[int, str]:
        """CI: локальный прогон тестов. Возвращает (returncode, лог).

        Используем sys.executable, а не `python`: на macOS/venv команды `python`
        может не быть в PATH, и subprocess падал FileNotFoundError.
        """
        args = shlex.split(command) if command else [sys.executable, "-m", "pytest", "-q"]
        if args and args[0] in ("python", "python3"):
            args[0] = sys.executable  # на macOS/venv `python` может отсутствовать
        try:
            r = subprocess.run(
                args,
                cwd=self.workdir,
                env=shell_env(),
                capture_output=True,
                text=True,
                timeout=600,
            )
            return r.returncode, (r.stdout + r.stderr)[-4000:]
        except subprocess.TimeoutExpired as exc:
            return -1, f"test timeout: {exc}"
        except OSError as exc:
            return -1, f"test runner недоступен: {exc}"

    def diagnose_and_fix(
        self,
        task_id: str,
        state: ProjectState,
        last_diff: str,
        failed_log: str,
        task_spec: str = "",
        task: Task | None = None,
    ) -> QAOutcome:
        """Полный цикл QA для одной задачи: до max_attempts попыток, затем эскалация.

        `passed=True` ставится только когда зелёный CI **и** зелёный `test_spec`
        самой задачи: иначе задача объявляется выполненной без своего артефакта.
        `task` (описание + критерии приёмки) уходит в промпт совета: без него
        модель чинит вслепую и возвращает патч «на всякий случай» (real-9).
        """
        spec = (task_spec or (task.test_spec if task else "") or "").strip()
        if self.write_mode == "files" or (self.tournament and self.candidates > 1):
            return self._run_tournament(
                task_id, state, last_diff, failed_log, spec, task=task,
            )
        outcome = QAOutcome(passed=False, test_log=failed_log)
        for attempt in range(1, self.max_attempts + 1):
            outcome.attempts = attempt
            logger.info("QA попытка %d/%d для %s", attempt, self.max_attempts, task_id)
            patch = self._ask_council(
                task_id, state, last_diff, failed_log, task=task, task_spec=spec,
            )
            if patch is None:
                continue
            outcome.patches.append(patch)
            applied = self._apply_patch(patch)
            if not applied:
                continue
            rc, log = self.run_tests()
            if rc == 0:
                spec_ok, spec_log = self.spec_passes(spec)
                if spec_ok:
                    outcome.passed = True
                    outcome.test_log = log[-2000:]
                    return outcome
                log = (
                    f"{log}\ntest_spec задачи не проходит ({spec}):\n{spec_log}"
                )
                logger.warning("QA %s: CI зелёный, но test_spec не проходит", task_id)
            failed_log = log
        outcome.escalated_to_owner = True
        outcome.escalation_reason = (
            f"Задача {task_id} не прошла тесты за {self.max_attempts} попыток LLM-совета"
            " — нужен человек"
        )
        return outcome

    # ------------------------------------------------------------------

    def _build_prompt(
        self, task_id: str, state: ProjectState, last_diff: str, failed_log: str,
        mode: str = "diff", task: Task | None = None, task_spec: str = "",
    ) -> str:
        snapshot = ""
        try:
            from pathlib import Path

            from factory.services.git_service import GitService
            snapshot = GitService(Path(self.workdir)).snapshot(max_files=30, per_file=50)
        except Exception as exc:  # noqa: BLE001
            logger.warning("Не удалось построить снапшот для QA-совета: %s", exc)
        base = (
            f"Задача {task_id} упала на тестах.\n"
            f"{_task_context(task, task_spec)}"
            f"state.json:\n{state.to_json()}\n"
            f"=== ТЕКУЩЕЕ СОДЕРЖИМОЕ РЕПОЗИТОРИЯ ===\n{snapshot}\n"
            f"Последний diff:\n{last_diff[:3000]}\n"
            f"Лог падения:\n{failed_log[:3000]}\n"
        )
        if mode == "files":
            return base + (
                "Верни JSON QAFilesPatch: {diagnosis: str, files: [{path, content}]}. "
                "content — ПОЛНОЕ содержимое исправленного файла (не diff). "
                "Файлы обязаны реализовывать критерии приёмки задачи (см. «ЧТО ТРЕБУЕТСЯ "
                "ОТ ЗАДАЧИ»), а не только править state.json: правка state.json задачу не "
                "закрывает — после неё test_spec всё равно прогонится и упадёт. "
                "Исправь именно причину падения теста, не трогай несвязанные файлы. "
                "HTML/JS/CSS должны быть валидными, без TODO."
            )
        return base + (
            "Верни JSON {diagnosis: str, diff: unified-diff} для git apply. "
            "Патч должен бить в реальные файлы из снапшота и реализовывать критерии "
            "приёмки задачи."
        )

    def _collect_proposals(
        self, task_id: str, state: ProjectState, last_diff: str, failed_log: str,
        task: Task | None = None, task_spec: str = "",
    ) -> list[dict]:
        """Собрать кандидатов от совета в пределах квоты вызовов."""
        prompt = self._build_prompt(
            task_id, state, last_diff, failed_log, mode=self.write_mode,
            task=task, task_spec=task_spec,
        )
        enabled = []
        for provider in self.council_providers:
            try:
                cfg = self.llm.settings.get_provider(provider)
            except Exception:  # noqa: BLE001
                cfg = None
            if cfg is not None and cfg.enabled:
                enabled.append(provider)
        # Если провайдеры не сконфигурированы, берём первый — LLMClient сам
        # выберет доступный (mock/маршрут), а не пишет ошибку на каждый.
        if not enabled:
            enabled = self.council_providers[:1]
        limit = min(self.candidates, self.call_budget, len(enabled))
        proposals: list[dict] = []
        for provider in enabled[:limit]:
            try:
                if self.write_mode == "files":
                    resp_files = self.llm.complete_json(
                        prompt, schema=QAFilesPatch, provider=provider, temperature=0.1,
                    )
                    files = {f.path: f.content for f in resp_files.files}
                    if files:
                        proposals.append({
                            "provider": provider,
                            "diagnosis": resp_files.diagnosis[:300],
                            "files": files,
                        })
                    continue
                resp = self.llm.complete_json(
                    prompt, schema=PatchProposal, provider=provider, temperature=0.1,
                )
            except Exception as exc:  # noqa: BLE001
                logger.warning("Турнир: %s не дал исправление: %s", provider, exc)
                continue
            if resp.diff.strip():
                proposals.append({
                    "provider": provider,
                    "diagnosis": resp.diagnosis[:300],
                    "diff": resp.diff,
                })
        return proposals

    def _run_tournament(
        self,
        task_id: str,
        state: ProjectState,
        last_diff: str,
        failed_log: str,
        task_spec: str = "",
        task: Task | None = None,
    ) -> QAOutcome:
        """Турнир патчей: победитель определяется прогоном тестов + test_spec задачи."""
        from pathlib import Path

        from factory.services.git_service import GitService

        outcome = QAOutcome(passed=False, test_log=failed_log)
        proposals = self._collect_proposals(
            task_id, state, last_diff, failed_log, task=task, task_spec=task_spec,
        )
        if not proposals:
            outcome.escalated_to_owner = True
            outcome.escalation_reason = f"Турнир: совет не дал ни одного патча для {task_id}"
            return outcome

        git = GitService(Path(self.workdir))
        seen: set[int] = set()
        for proposal in proposals:
            signature = proposal.get("diff") or repr(sorted(proposal.get("files", {})))
            key = hash(signature)
            if key in seen:
                continue
            seen.add(key)
            outcome.attempts += 1
            meta = {"provider": proposal["provider"], "diagnosis": proposal["diagnosis"]}
            applied = False
            if "files" in proposal:
                if not _touches_code(proposal["files"]):
                    outcome.candidates.append({
                        **meta, "applied": False, "fitness": -1,
                        "validation": "патч не меняет код (только state.json/README)",
                    })
                    logger.warning(
                        "QA %s: кандидат %s меняет только бухгалтерию — отклонён",
                        task_id, proposal["provider"],
                    )
                    continue
                bad = validate_many(proposal["files"])
                if bad:
                    outcome.candidates.append({
                        **meta, "applied": False, "fitness": -1,
                        "validation": format_errors(bad)[:300],
                    })
                    continue
                try:
                    git.write_files(proposal["files"])
                    applied = True
                except Exception as exc:  # noqa: BLE001
                    logger.warning("QA files: запись не удалась: %s", exc)
            else:
                applied = self._apply_patch(proposal["diff"])
            if not applied:
                outcome.candidates.append({**meta, "applied": False, "fitness": -1})
                git.rollback()
                continue
            rc, log = self.run_tests()
            fitness = 1 if rc == 0 else 0
            spec_ok, spec_log = (False, "")
            if rc == 0:
                # CI зелёный — ещё не значит «задача сделана»: проверяем её test_spec.
                spec_ok, spec_log = self.spec_passes(task_spec)
                if not spec_ok:
                    fitness = 0
                    log = f"{log}\ntest_spec задачи не проходит ({task_spec}):\n{spec_log}"
            outcome.candidates.append({
                **meta, "applied": True, "fitness": fitness, "rc": rc,
                "spec_ok": spec_ok, "log_tail": log[-300:],
            })
            if rc == 0 and spec_ok:
                outcome.passed = True
                outcome.winner = proposal["provider"]
                outcome.patches = [proposal.get("diff") or "files"]
                outcome.test_log = log[-2000:]
                if "files" in proposal:
                    git.commit_all(
                        f"qa: fix {task_id} via {proposal['provider']}",
                        paths=sorted(proposal["files"]),
                    )
                logger.info("Турнир QA: победил %s (тесты зелёные)", proposal["provider"])
                return outcome
            # Неудачный кандидат откатываем, чтобы следующий стартовал с HEAD.
            git.rollback()

        outcome.escalated_to_owner = True
        outcome.escalation_reason = (
            f"Турнир: ни один из {len(seen)} патчей не прошёл тесты для {task_id} — нужен человек"
        )
        return outcome

    # ------------------------------------------------------------------

    def _ask_council(
        self,
        task_id: str,
        state: ProjectState,
        last_diff: str,
        failed_log: str,
        task: Task | None = None,
        task_spec: str = "",
    ) -> str | None:
        """Совет (первые провайдеры из council_providers) предлагает патч."""
        prompt = self._build_prompt(
            task_id, state, last_diff, failed_log, task=task, task_spec=task_spec,
        )
        for provider in self.council_providers:
            try:
                resp = self.llm.complete_json(
                    prompt,
                    schema=PatchProposal,
                    provider=provider,
                    temperature=0.1,
                )
                return resp.diff
            except (StructuredOutputError, Exception) as exc:  # noqa: BLE001
                logger.warning("Советник %s не дал патч: %s", provider, exc)
        return None

    def _apply_patch(self, patch: str) -> bool:
        """Применить патч от LLM-совета через единый путь GitService.apply_patch.

        Тот же санитайзер (backslash-переносы/CR), тот же фикс 'new file' для
        существующего файла и ПОСЕКЦИОННОЕ применение (--recount сначала, plain
        как фолбэк для пересобранных секций пустых файлов).
        """
        from pathlib import Path

        from factory.services.git_service import GitError, GitService

        try:
            GitService(Path(self.workdir)).apply_patch(patch)
            return True
        except GitError as exc:
            logger.warning("QA-патч не применился: %s", exc)
            return False
