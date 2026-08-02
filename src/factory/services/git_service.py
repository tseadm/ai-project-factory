"""Git-сервис: клонирование, коммиты, ветки. Обёртка над CLI git (subprocess).

Используется Executor'ом и QA-циклом. Работает локально в workdir проекта.
"""

from __future__ import annotations

import logging
import subprocess
from pathlib import Path

logger = logging.getLogger("factory.git")


class GitError(Exception):
    pass


class GitService:
    def __init__(self, workdir: Path):
        self.workdir = workdir

    def _run(self, *args: str, check: bool = True) -> str:
        try:
            r = subprocess.run(
                ["git", *args],
                cwd=self.workdir,
                capture_output=True,
                text=True,
                timeout=120,
            )
        except subprocess.TimeoutExpired as exc:
            raise GitError(f"git timeout: {args}") from exc
        if check and r.returncode != 0:
            raise GitError(f"git {' '.join(args)} failed: {r.stderr[:400]}")
        return r.stdout.strip()

    def init(self) -> None:
        if not (self.workdir / ".git").exists():
            self._run("init")
            # Локальная идентичность (не зависит от глобального git config)
            self._run("config", "user.email", "factory@ai-project-factory.local", check=False)
            self._run("config", "user.name", "AI Project Factory", check=False)
            self._run("add", "-A")
            self._commit_if_changes("chore: initial scaffold")

    def _commit_if_changes(self, message: str) -> str:
        """Коммит только если есть staged-изменения (иначе git commit упадёт)."""
        r = subprocess.run(
            ["git", "diff", "--cached", "--quiet"],
            cwd=self.workdir,
            capture_output=True,
            text=True,
        )
        if r.returncode == 0:
            # нет staged-изменений: возвращаем текущий HEAD (или "" если коммитов ещё нет)
            head = subprocess.run(
                ["git", "rev-parse", "HEAD"],
                cwd=self.workdir,
                capture_output=True,
                text=True,
            )
            return head.stdout.strip() if head.returncode == 0 else ""
        return self.commit_all(message)

    def is_repo(self) -> bool:
        return (self.workdir / ".git").exists()

    def commit_all(self, message: str) -> str:
        self._run("add", "-A")
        self._run("commit", "-m", message, check=False)
        return self._run("rev-parse", "HEAD")

    def apply_patch(self, patch_text: str) -> None:
        """Применить unified diff через git apply."""
        patch_file = self.workdir / ".factory_patch.diff"
        patch_file.write_text(patch_text, encoding="utf-8")
        r = subprocess.run(
            ["git", "apply", "--check", str(patch_file)],
            cwd=self.workdir,
            capture_output=True,
            text=True,
        )
        if r.returncode != 0:
            raise GitError(f"patch check failed: {r.stderr[:400]}")
        self._run("apply", str(patch_file))

    def current_commit(self) -> str:
        return self._run("rev-parse", "HEAD")

    def log(self, n: int = 5) -> str:
        return self._run("log", f"-{n}", "--oneline")
