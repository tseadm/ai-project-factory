"""Git-сервис: клонирование, коммиты, ветки. Обёртка над CLI git (subprocess).

Используется Executor'ом и QA-циклом. Работает локально в workdir проекта.
"""

from __future__ import annotations

import logging
import re
import shutil
import subprocess
from collections.abc import Iterable
from pathlib import Path

logger = logging.getLogger("factory.git")

_warned_no_git = False

_CREDENTIALS_IN_URL = re.compile(r"(https?://)([^/@\s]+)@")

# Служебные файлы фабрики: продукта они не описывают, а в промпте уже переданы
# отдельными блоками (макет — design_block, статусы — компактной сводкой).
# На real-10 их текст в снапшоте занимал ~20 тыс. символов из 60 тыс.
SNAPSHOT_SKIP = frozenset({
    "state.json",
    "design.json",
    "figma.json",
    "design-preview.html",
    "pitch.json",
    "pitch.md",
    "README.md",
})


def mask_credentials(text: str) -> str:
    """Скрыть логин/токен в URL: `https://x-access-token:ghp_...@github.com` -> `***@`.

    Токен попадает в stdout/stderr git (и оттуда в лог, аудит и чекпоинт).
    Маскировка применяется ко всем сообщениям git-сервиса.
    """
    if not text:
        return text
    return _CREDENTIALS_IN_URL.sub(r"\1***@", text)


def git_available() -> bool:
    """Есть ли в этом окружении бинарник git.

    Serverless-рантайм (Vercel) его не содержит: без этой проверки первый же
    `git init` в узле execution ронял забег FileNotFoundError, поток оставался
    не-терминальным и занимал слот параллельных проектов. Здесь git — удобство,
    а не суть: продукт собирается, версионирование просто отключается.
    """
    return shutil.which("git") is not None


class GitError(Exception):
    pass


class GitService:
    def __init__(self, workdir: Path):
        self.workdir = workdir
        self.available = git_available()
        if not self.available:
            global _warned_no_git
            if not _warned_no_git:
                _warned_no_git = True
                logger.warning(
                    "git не найден в PATH — версионирование продукта отключено "
                    "(забег идёт без коммитов)"
                )

    def _run(self, *args: str, check: bool = True) -> str:
        if not self.available:
            return ""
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
            # Маскируем ВСЁ сообщение: URL с токеном попадает и в аргументы
            # (remote add/set-url), и в stderr («unable to access 'https://…'»).
            raise GitError(
                mask_credentials(
                    f"git {' '.join(args)} failed: {r.stderr[:400]}"
                )
            )
        return mask_credentials(r.stdout).strip()

    def init(self) -> None:
        if not self.available:
            return
        if not (self.workdir / ".git").exists():
            self._run("init")
            # Локальная идентичность (не зависит от глобального git config)
            self._run("config", "user.email", "factory@ai-project-factory.local", check=False)
            self._run("config", "user.name", "AI Project Factory", check=False)
            self._run("add", "-A")
            self._commit_if_changes("chore: initial scaffold")

    def _commit_if_changes(self, message: str) -> str:
        """Коммит только если есть staged-изменения (иначе git commit упадёт)."""
        if not self.available:
            return ""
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

    def changed_paths(self) -> list[str]:
        """Отслеживаемые файлы с незакоммиченными правками (`git diff --name-only HEAD`).

        Нужно исполнителю: `ruff --fix` правит импорты и в тех файлах, которые
        задача не переписывала. Их тоже надо закоммитить — иначе рабочая копия
        остаётся грязной, а правка теряется при следующем откате.
        """
        if not self.is_repo():
            return []
        out = self._run("diff", "--name-only", "HEAD", check=False)
        return [ln.strip() for ln in out.splitlines() if ln.strip()]

    def commit_all(self, message: str, paths: list[str] | None = None) -> str:
        """Закоммитить изменения; `paths` ограничивает коммит конкретными файлами.

        Без `paths` используется `git add -A`, который затягивает в коммит любой
        мусор в каталоге (случайные файлы, кэши, вывод чужих команд). Вызывающий
        код, который знает свои файлы (исполнитель, QA), обязан передать `paths`.

        Без git (serverless) коммита нет и возвращается пустой sha: файлы уже
        записаны на диск, продукт собран, терять из-за этого забег нельзя.
        """
        if not self.available:
            return ""
        if paths:
            existing = [p for p in dict.fromkeys(paths) if (self.workdir / p).exists()]
            if existing:
                self._run("add", "--", *existing)
                self._run("commit", "-m", message, "--", *existing, check=False)
        else:
            self._run("add", "-A")
            self._run("commit", "-m", message, check=False)
        return self._run("rev-parse", "HEAD")

    # ------------------------------------------------------------------
    # Публикация в удалённый репозиторий (Фаза 3)
    # ------------------------------------------------------------------

    def has_remote(self, name: str = "origin") -> bool:
        """Есть ли настроенный remote (без сетевого вызова)."""
        if not self.available or not self.is_repo():
            return False
        r = subprocess.run(
            ["git", "remote", "get-url", name],
            cwd=self.workdir, capture_output=True, text=True,
        )
        return r.returncode == 0 and bool(r.stdout.strip())

    def set_remote(self, url: str, name: str = "origin") -> None:
        """Настроить remote (идемпотентно: add или set-url)."""
        if self.has_remote(name):
            self._run("remote", "set-url", name, url)
        else:
            self._run("remote", "add", name, url)

    def push(self, branch: str = "main", remote: str = "origin", set_upstream: bool = True) -> str:
        """Запушить ветку. Возвращает stdout git (для аудита).

        Требует настроенного remote и прав на запись. Ошибки -> GitError.
        """
        if not self.is_repo():
            raise GitError("не git-репозиторий: push невозможен")
        if not self.has_remote(remote):
            raise GitError(f"remote '{remote}' не настроен")
        # Убедиться, что ветка существует (иначе push упадёт с 'src refspec does not match')
        current = self._run("rev-parse", "--abbrev-ref", "HEAD", check=False)
        if current != branch:
            self._run("branch", "-M", branch, check=False)
        args = ["push", "-u", remote, branch] if set_upstream else ["push", remote, branch]
        return self._run(*args)

    def head_sha(self) -> str:
        """Текущий HEAD (для аудит-записи о публикации)."""
        if not self.is_repo():
            return ""
        return self._run("rev-parse", "HEAD", check=False)

    @staticmethod
    def _sanitize_patch(patch_text: str) -> str:
        """Починить типичные повреждения unified diff от LLM.

        LLM-модели часто вставляют:
          * backslash line-continuation внутри строки (напр. '--sho\\' + перенос) —
            git apply считает такой патч битым ('corrupt patch');
          * символы CR (\\r) в концах строк;
          * top-level строки внутри hunk'а (напр. 'def foo():') без префикса '+' —
            git apply падает 'unexpected line: def foo()' / 'corrupt patch'.
        Разворачиваем "\\" + "\\n" в одну строку, убираем CR и чиним hunk-строки.
        """
        lines = patch_text.split("\n")
        out: list[str] = []
        i = 0
        while i < len(lines):
            line = lines[i].rstrip("\r")
            if line.endswith("\\"):
                # перенос строки модели: склеиваем со следующей
                nxt = lines[i + 1].rstrip("\r") if i + 1 < len(lines) else ""
                out.append(line[:-1] + nxt)
                i += 2
                continue
            out.append(line)
            i += 1
        fixed = "\n".join(out)
        fixed = GitService._fix_missing_plus_in_hunks(fixed)
        return fixed.rstrip() + "\n"

    @staticmethod
    def _fix_missing_plus_in_hunks(patch_text: str) -> str:
        """Восстановить забытый префикс '+' у строк внутри hunk'а unified diff.

        LLM иногда пишет содержимое нового/изменённого файла БЕЗ diff-префикса,
        начиная с top-level конструкции (например 'def foo():'). git apply тогда
        падает 'unexpected line: def foo()' / 'corrupt patch at line N'.

        Чиним только строки ВНУТРИ hunk (между '@@' и следующей строкой, которая
        не является hunk-строкой: конец файла, 'diff --git', '--- ', '+++ ', '@@'):
          - пустая строка ('') -> '+' (добавление; контекст ' ' в new-file патче
            недопустим: 'error: new file X depends on old contents');
          - всё остальное без префикса -> '+' (добавление).
        Служебные строки ('---', '+++', '@@', 'diff --git', 'new file mode',
        'index ') не трогаем.
        """
        lines = patch_text.split("\n")
        out: list[str] = []
        in_hunk = False
        n = len(lines)
        for i, line in enumerate(lines):
            if line.startswith("@@"):
                in_hunk = True
                out.append(line)
                continue
            if in_hunk:
                if (
                    line.startswith("---")
                    or line.startswith("+++")
                    or line.startswith("diff --git")
                    or line.startswith("new file mode")
                    or line.startswith("index ")
                ):
                    in_hunk = False
                    out.append(line)
                    continue
                if not line:
                    # Пустая строка внутри hunk: это либо РАЗДЕЛИТЕЛЬ между
                    # секциями (перед 'diff --git'), либо ЗАБЫТЫЙ '+' для пустой
                    # строки контента (LLM пишет пустую строку файла как '').
                    # Различаем по следующей непустой строке: если это служебная
                    # строка или конец файла — завершаем hunk; иначе контент.
                    nxt_idx = i + 1
                    while nxt_idx < n and not lines[nxt_idx]:
                        nxt_idx += 1
                    nxt = lines[nxt_idx] if nxt_idx < n else ""
                    if (
                        nxt.startswith("diff --git")
                        or nxt.startswith("---")
                        or nxt.startswith("+++")
                        or nxt.startswith("@@")
                        or nxt.startswith("new file mode")
                        or nxt.startswith("index ")
                        or not nxt
                    ):
                        in_hunk = False
                        out.append(line)
                        continue
                    out.append("+" + line)
                    continue
                if line[0] not in ("+", "-", " ", "\\"):
                    out.append("+" + line)
                    continue
                out.append(line)
                continue
            out.append(line)
        return "\n".join(out)

    def _path_in_git(self, path: str) -> bool:
        """Есть ли файл в HEAD (закоммичен ранее)."""
        if not self.available:
            return False
        r = subprocess.run(
            ["git", "cat-file", "-e", f"HEAD:{path}"],
            cwd=self.workdir,
            capture_output=True,
            text=True,
        )
        return r.returncode == 0

    def _read_head(self, path: str) -> str | None:
        """Содержимое файла из HEAD (raw-строка) или None, если файла нет."""
        if not self.available:
            return None
        r = subprocess.run(
            ["git", "show", f"HEAD:{path}"],
            cwd=self.workdir,
            capture_output=True,
            text=True,
        )
        if r.returncode != 0:
            return None
        return r.stdout

    def _fix_existing_new_files(self, patch_text: str) -> str:
        """LLM иногда шлёт new-file hunk ('@@ -0,0 +N @@' и/или 'new file mode')
        для файла, который УЖЕ существует в git. git apply тогда падает:

          * с 'new file mode':   'error: <path>: already exists in working directory'
          * без 'new file mode': 'error: <path>: patch does not apply'

        (например, файл создан предыдущей задачей и содержит хотя бы одну строку).
        Конвертируем такие секции в обычный modify-патч: убираем 'new file mode'
        и 'index ...' строки, а '--- /dev/null' меняем на '--- a/<path>'.
        """
        if not patch_text.strip():
            return patch_text
        sections = patch_text.split("\ndiff --git ")
        fixed: list[str] = []
        for idx, sec in enumerate(sections):
            path = None
            for ln in sec.split("\n"):
                if ln.startswith("+++ b/"):
                    # ln[6:], т.к. "+++ b/" — 6 символов (иначе путь с "/" в начале)
                    path = ln[6:].strip()
                    break
            new_file_hunk = "@@ -0,0 " in sec
            if path and new_file_hunk and self._path_in_git(path):
                head_content = self._read_head(path)
                if head_content is not None:
                    new_lines = self._extract_added_lines(sec)
                    sec = self._rebuild_as_modify(path, head_content, new_lines)
                    logger.info("new file -> modify (git diff) для существующего файла %s", path)
            elif path and "new file mode" in sec and self._path_in_git(path):
                new_lines: list[str] = []
                for ln in sec.split("\n"):
                    if ln.startswith("new file mode") or ln.startswith("index "):
                        continue
                    if ln.startswith("--- /dev/null"):
                        ln = f"--- a/{path}"
                    new_lines.append(ln)
                sec = "\n".join(new_lines)
                logger.info(
                    "new file -> modify (strip new file mode) для существующего файла %s",
                    path,
                )
            # split('\ndiff --git ') вырезал 'diff --git ' из начала всех секций,
            # кроме первой (idx=0). Префикс добавляем ТОЛЬКО секциям, которые
            # после всех преобразований всё ещё не начинаются с 'diff --git'
            # (иначе получится 'diff --git diff --git a/<path> ...' и git падает).
            if idx == 0 or sec.lstrip().startswith("diff --git"):
                prefix = ""
            else:
                prefix = "diff --git "
            fixed.append(prefix + sec)
        return "\n".join(fixed)

    @staticmethod
    def _extract_added_lines(section: str) -> list[str]:
        """Извлечь '+'-строки hunk'а new-file секции (без префикса '+' и '\\')."""
        out: list[str] = []
        in_hunk = False
        for ln in section.split("\n"):
            if ln.startswith("@@"):
                in_hunk = True
                continue
            if not in_hunk:
                continue
            if ln.startswith(("---", "+++", "diff --git", "index ", "new file mode")):
                break
            if ln.startswith("+"):
                out.append(ln[1:])
            elif ln.startswith("\\ No newline"):
                continue
        return out

    def _rebuild_as_modify(self, path: str, old_content: str, new_lines: list[str]) -> str:
        """Собрать корректный modify-патч для существующего файла через git diff --no-index.

        difflib не справляется с файлами из одной пустой строки ('\\n'):
        генерирует hunk '\\n@@ -1 +1,N @@\\n-\\n...', который git apply не принимает.
        Поэтому генерируем патч САМИМ git (diff --no-index) между содержимым HEAD
        и желаемым содержимым — git сам выставит корректный hunk-заголовок.
        """
        if not self.available:
            raise GitError("git недоступен в этом окружении: патч собрать нечем")
        new_content = "\n".join(new_lines) + "\n" if new_lines else ""
        # абсолютные пути: git diff --no-index резолвит относительно cwd (= workdir),
        # относительные пути .factory_old.tmp задваивались бы относительно workdir
        old_tmp = self.workdir.resolve() / ".factory_old.tmp"
        new_tmp = self.workdir.resolve() / ".factory_new.tmp"
        old_tmp.write_text(old_content, encoding="utf-8")
        new_tmp.write_text(new_content, encoding="utf-8")
        r = subprocess.run(
            ["git", "diff", "--no-index", str(old_tmp), str(new_tmp)],
            cwd=self.workdir,
            capture_output=True,
            text=True,
        )
        old_tmp.unlink(missing_ok=True)
        new_tmp.unlink(missing_ok=True)
        if r.returncode not in (0, 1):
            raise GitError(f"git diff --no-index failed: {r.stderr[:400]}")
        diff = r.stdout
        # заменить пути временных файлов на пути репозитория (a/<path> / b/<path>)
        diff = diff.replace(f"a{old_tmp}", f"a/{path}")
        diff = diff.replace(f"b{new_tmp}", f"b/{path}")
        return diff

    @staticmethod
    def _split_sections(patch_text: str) -> list[str]:
        """Разбить патч на секции по 'diff --git ' в начале строки.

        Каждая секция — это diff одного файла (может содержать несколько hunk'ов).
        Секции применяются ПОСЛЕДОВАТЕЛЬНО, поэтому сбой одной не откатывает уже
        применённые (в отличие от применения всего патча разом).
        """
        if not patch_text.strip():
            return []
        sections: list[str] = []
        current: list[str] = []
        for line in patch_text.split("\n"):
            if line.startswith("diff --git ") and current:
                sections.append("\n".join(current))
                current = []
            current.append(line)
        if current:
            sections.append("\n".join(current))
        return sections

    def apply_patch(self, patch_text: str) -> None:
        """Применить unified diff через git apply.

        Патч-файл пишется по АБСОЛЮТНОМУ пути: git apply запускается с cwd=workdir,
        поэтому относительный путь был бы резолвнут относительно workdir и
        задваивался (can't open patch 'data/projects/<pid>/data/projects/...').
        Перед применением патч проходит _sanitize_patch (backslash-переносы LLM)
        и _fix_existing_new_files (new file для существующего файла).

        Применение ПОСЕКЦИОННОЕ: LLM-патч может содержать секции разных типов,
        для которых нужны разные флаги git apply:
          * --recount: чинит завышенные LLM-счётчики в @@ (иначе git молча
            применяет меньше строк — 'corrupt patch'/'wrong number of lines');
          * без --recount: пересобранные _rebuild_as_modify секции для пустых/
            однострочных файлов ('@@ -0,0'/'@@ -1') НЕЛЬЗЯ прогонять через
            --recount ('patch does not apply') — их счётчики уже верные от git.
        Поэтому каждая секция пробует сначала --recount, а при неудаче — plain.
        """
        if not self.available:
            raise GitError(
                "git недоступен в этом окружении: применить патч нечем "
                "(используйте полную запись файлов)"
            )
        clean = self._sanitize_patch(patch_text)
        clean = self._fix_existing_new_files(clean)
        sections = self._split_sections(clean)
        if not sections:
            return
        patch_file = self.workdir.resolve() / ".factory_patch.diff"
        errors: list[str] = []
        for idx, sec in enumerate(sections):
            patch_file.write_text(sec, encoding="utf-8")
            recount = subprocess.run(
                ["git", "apply", "--recount", "--check", str(patch_file)],
                cwd=self.workdir,
                capture_output=True,
                text=True,
            )
            if recount.returncode == 0:
                self._run("apply", "--recount", str(patch_file))
                continue
            plain = subprocess.run(
                ["git", "apply", "--check", str(patch_file)],
                cwd=self.workdir,
                capture_output=True,
                text=True,
            )
            if plain.returncode == 0:
                self._run("apply", str(patch_file))
                continue
            errors.append(f"секция {idx}: {plain.stderr[:150]}")
        if errors:
            # Каскад восстановления: 3-way против HEAD, затем patch с fuzz.
            patch_file.write_text(clean, encoding="utf-8")
            three = subprocess.run(
                ["git", "apply", "--3way", str(patch_file)],
                cwd=self.workdir, capture_output=True, text=True,
            )
            if three.returncode == 0:
                return
            try:
                fuzz = subprocess.run(
                    ["patch", "-p1", "-F3", "-i", str(patch_file)],
                    cwd=self.workdir, capture_output=True, text=True,
                )
                if fuzz.returncode == 0:
                    return
                errors.append(f"3way/fuzz: {three.stderr[:120]} | {fuzz.stderr[:120]}")
            except OSError:
                errors.append(f"3way: {three.stderr[:200]}")
            raise GitError(f"patch check failed: {' | '.join(errors)}")

    def write_files(self, files: dict[str, str]) -> list[str]:
        """Записать файлы целиком (полный контент), безопасно по путям."""
        written: list[str] = []
        root = self.workdir.resolve()
        for rel, content in files.items():
            target = (root / rel).resolve()
            if root not in target.parents and target != root:
                raise GitError(f"путь вне workdir запрещён: {rel}")
            if Path(rel).is_absolute() or ".." in Path(rel).parts:
                raise GitError(f"недопустимый путь: {rel}")
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(content, encoding="utf-8")
            written.append(rel)
        return written

    def rollback(self) -> None:
        """Вернуть рабочую копию к HEAD (для турнира патчей).

        Вызывается только на сгенерированном workdir проекта между
        кандидатами; коммиты исполнителя к этому моменту уже сделаны.
        """
        self._run("reset", "--hard", "HEAD", check=False)
        self._run("clean", "-fd", check=False)

    def current_commit(self) -> str:
        return self._run("rev-parse", "HEAD")

    def log(self, n: int = 5) -> str:
        return self._run("log", f"-{n}", "--oneline")

    def history(self, n: int = 20) -> list[dict[str, str]]:
        """Коммиты с метаданными: `[{sha, short, message, when}]`, новый первым.

        Нужно таймлайну живого окружения (L95): из этих точек владелец
        возвращается кнопкой. Пусто — если репозитория или коммитов ещё нет.
        """
        if not self.is_repo():
            return []
        out = self._run(
            "log", f"-{max(1, int(n))}", "--pretty=format:%H%x1f%h%x1f%s%x1f%aI", check=False,
        )
        entries: list[dict[str, str]] = []
        for line in out.splitlines():
            parts = line.split("\x1f")
            if len(parts) != 4:
                continue
            sha, short, message, when = parts
            entries.append({
                "sha": sha, "short": short, "message": message, "when": when,
            })
        return entries

    def tree_files(self, ref: str) -> list[str]:
        """Файлы дерева коммита (`git ls-tree -r --name-only <ref>`) — для откатов (L95)."""
        if not self.is_repo() or not ref:
            return []
        out = self._run("ls-tree", "-r", "--name-only", ref, check=False)
        return [ln.strip() for ln in out.splitlines() if ln.strip()]

    def checkout_tree(self, ref: str) -> str:
        """Вернуть файлы рабочей копии к состоянию коммита (L95)."""
        if not self.is_repo() or not ref:
            return ""
        return self._run("checkout", ref, "--", ".", check=False)

    def object_kind(self, ref: str) -> str:
        """Тип объекта git: `commit` / `tree` / `blob` / `tag`, пусто — нет такого."""
        if not self.is_repo() or not ref:
            return ""
        return self._run("cat-file", "-t", ref, check=False).strip()

    def remove_files(self, paths: Iterable[str]) -> list[str]:
        """Убрать файлы из рабочей копии и индекса (`git rm`) — для откатов (L95)."""
        existing = [p for p in dict.fromkeys(paths) if (self.workdir / p).exists()]
        if not existing or not self.is_repo():
            return []
        self._run("rm", "-q", "--", *existing, check=False)
        return existing

    def ls_files(self) -> list[str]:
        """Список отслеживаемых файлов репозитория (git ls-files)."""
        out = self._run("ls-files")
        return [p for p in out.splitlines() if p and not p.startswith(".git/")]

    def show_file(self, path: str, limit: int = 60) -> str:
        """Содержимое файла из рабочей копии (не более limit строк)."""
        f = self.workdir / path
        if not f.exists() or not f.is_file():
            return f"<нет файла: {path}>"
        try:
            lines = f.read_text(encoding="utf-8", errors="replace").splitlines()
        except OSError as exc:
            return f"<ошибка чтения {path}: {exc}>"
        if not lines:
            return f"<пустой файл: {path}>"
        shown = lines[:limit]
        tail = f"\n... ({len(lines) - limit} строк опущено)" if len(lines) > limit else ""
        return "\n".join(shown) + tail

    def snapshot(
        self,
        max_files: int = 30,
        per_file: int = 60,
        max_chars: int = 12000,
        focus: Iterable[str] = (),
    ) -> str:
        """Снапшот репозитория для контекста LLM: дерево файлов + содержимое.

        LLM-исполнитель иначе галлюцинирует структуру проекта (путает имена
        файлов, пишет патчи в несуществующие пути). Снапшот даёт фактическое
        состояние кода, по которому можно генерировать корректный diff.

        Бюджет символов и фокус на файлы задачи обязательны: на real-10 промпт
        разросся до 74 тыс. символов (22 тыс. токенов), из которых 60 тыс. —
        снапшот, и deepseek с лимитом ответа 8192 токена отвечал обрезанным
        JSON или пустотой. Служебные файлы фабрики (state.json, макет, питч)
        продукта не описывают и в промпте дублируются отдельными блоками.
        """
        files = self.ls_files()
        if not files:
            return "<репозиторий пуст>"
        parts = [f"=== Файлы репозитория ({len(files)}) ==="]
        parts.append("\n".join(files))
        product = [f for f in files if Path(f).name not in SNAPSHOT_SKIP]
        wanted = [p.lower() for p in focus if p]
        # Файлы, упомянутые в задаче (test_spec/описание), идут первыми:
        # именно их модель обязана править, остальные — только контекст.
        product.sort(key=lambda p: 0 if any(w in p.lower() for w in wanted) else 1)
        budget = max_chars
        hidden: list[str] = []
        for path in product[:max_files]:
            block = f"\n--- {path} ---\n{self.show_file(path, per_file)}"
            if len(block) > budget:
                hidden.append(path)
                continue
            budget -= len(block)
            parts.append(block)
        if hidden:
            parts.append(
                f"\n<без содержимого ({len(hidden)}): {', '.join(hidden[:10])}"
                + (" …" if len(hidden) > 10 else "")
                + " — бюджет контекста исчерпан; при необходимости проси файл целиком>"
            )
        return "\n".join(parts)
