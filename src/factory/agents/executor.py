"""Исполнитель задачи (раздел 4.3).

Контракт: получает одну задачу + state.json (единый источник правды),
возвращает diff/patch кода + обновление state.json.
"""

from __future__ import annotations

import logging
import re
from dataclasses import dataclass, field

from pydantic import BaseModel

from factory.agents.base import Agent
from factory.domain.design import DesignSpec
from factory.domain.state import ProjectState, TaskRunState
from factory.domain.task import Task
from factory.llm import LLMClient, TruncatedOutputError
from factory.services.budget_router import Assignment, BudgetRouter
from factory.services.code_validation import (
    first_python_error_line,
    format_errors,
    has_python_syntax_error,
    python_error_window,
    validate_many,
)
from factory.services.deps_manifest import autofix_requirements, requirements_block
from factory.services.file_plan import (
    EXISTING_FILE_CHARS,
    MAX_EXISTING_LISTED,
    FilePlan,
    FilePlanItem,
    OneFile,
    normalize_plan,
    one_file_prompt,
    plan_files_prompt,
)
from factory.services.git_service import GitError, GitService
from factory.services.import_audit import import_gaps_block
from factory.services.npm_manifest import package_json_block
from factory.services.project_check import (
    ProjectCheckResult,
    autofix_ruff,
    is_regression,
    log_detail,
    run_project_checks,
    strip_warning_noise,
)
from factory.services.symbol_index import (
    build_index,
    focus_contents_block,
    index_block,
    relevant_paths,
)
from factory.services.task_class import (
    INFRA_PATCH_ATTEMPTS,
    classify_task,
    patch_attempts,
    per_file_attempts,
)
from factory.services.test_spec import (
    harden_test_spec,
    is_executable_spec,
    relax_design_literals,
    shell_env,
    spec_problems,
)

logger = logging.getLogger("factory.agents.executor")

# Предел на проектный CI (синтаксис + линт + pytest) после задачи.
PROJECT_CI_TIMEOUT = 180.0

# Бюджет текста провала test_spec в ошибке задачи (L40).
TEST_SPEC_DETAIL_CHARS = 1200

# Сколько символов прошлой (откаченной) попытки возвращать в промпт ретрая.
# Инцидент real-10: после `git.rollback()` модель видела пустой репозиторий и
# сочиняла те же файлы заново — с той же ошибкой, а иногда возвращала пустой
# `files[]` (T3). Прошлый ответ отдаём ей обратно: она правит, а не сочиняет.
MAX_PREVIOUS_CHARS = 6000
MAX_PREVIOUS_FILE_CHARS = 1500
MAX_SYMBOLS_PER_FILE = 15

# L50: сколько попыток даётся на ОДИН файл в пофайловом режиме. Ошибка в пятом
# файле не переписывает первые четыре: у каждого свой бюджет ответа и свой ретрай.
PER_FILE_ATTEMPTS = 2

# L51: бюджет карты проекта в пофайловом промпте. Каждый файл пишется отдельным
# вызовом, поэтому карта едет в каждый — она должна быть короткой: только
# объявления и связи, без списка файлов. Это то, чего пофайловому режиму не
# хватало: файл B не знал, какие имена уже объявлены в модулях репозитория.
PER_FILE_INDEX_CHARS = 2500

# Объявления верхнего уровня в Python-файле (для подсказки про ImportError).
_SYMBOL_RE = re.compile(r"^(?:async\s+def|def|class)\s+([A-Za-z_]\w*)", re.M)

# Каталоги, которые не являются кодом продукта (для определения «это приложение»).
_NON_CODE_DIRS = frozenset({
    ".git", ".hg", ".svn", "node_modules", "__pycache__", ".venv", "venv",
    ".pytest_cache", ".mypy_cache", ".ruff_cache", "dist", "build", ".next",
})

# Правила пофайловой записи (L50): один вызов — один файл, поэтому в фокусе
# модели ровно этот файл и ничего «см. выше».
PER_FILE_RULES = (
    "ПРАВИЛА ФАЙЛА (L50):\n"
    " - пиши ПРОДУКТ идеи (его экраны/API/модули), а не каркас управления "
    "задачами: модели TaskGraph, Scheduler, Executor, TestRunner, "
    "оркестратор конвейера и CLI фабрики — не продукт;\n"
    " - content — файл целиком: от импортов до последней строки; существующую "
    "логику сохраняй, многоточием не заканчивай;\n"
    " - Python-строки не обрывай: кавычки закрыты до конца строки, многострочный "
    "текст — только в тройных кавычках; незакрытая скобка = файл не принят;\n"
    " - импортируй только то, что объявлено в уже записанных файлах задачи "
    "(список выше): выдуманное имя модуля уронит тесты;\n"
    " - не оставляй TODO и заглушек вместо логики;\n"
    " - остальные файлы задачи пишут отдельные вызовы: не копируй их код сюда."
)

# Правила для задачи в проекте-ПРИЛОЖЕНИИ (L48). У лендинга их нет: там только
# HTML/CSS/JS, и лишние требования к бэкенду давали бы ложные провалы.
APP_RULES = (
    " - ЭТО ПРИЛОЖЕНИЕ (Python): код исполняют тесты проекта через pytest в этом "
    "же интерпретаторе — импортировать можно только то, что установлено в "
    "окружении или объявлено в requirements.txt;\n"
    " - каждый сторонний импорт объявляй в requirements.txt строкой "
    "`name==version` (stdlib и модули самого продукта — нет, pytest/ruff — нет); "
    "если пакета нет в окружении, не используй его, а возьми доступный;\n"
    " - приложение обязано подниматься: `app/main.py` с `app = FastAPI()`, "
    "создание таблиц при старте (`init_db()`), подключённые роутеры, `/health`;\n"
    " - поведение — в роутах и сервисах: валидация входа, коды ответа "
    "(201/400/401/404/409), идемпотентность повторного запроса, изоляция данных "
    "арендатора; без заглушек вместо логики и без выдуманных токенов;\n"
    " - тест проверяет РЕЗУЛЬТАТ (код ответа + поля/записи в БД), а не только что "
    "объект «существует»; своя БД в tmp_path, `with TestClient(app) as client:`, "
    "сеть подменяется monkeypatch;\n"
    " - HTML/JS/CSS — только если задача прямо требует UI: backend-задача не "
    "обязана добавлять страницу.\n"
)


# Правила для задачи в МОБИЛЬНОМ приложении (L49). Отдельно от APP_RULES:
# там Python-бэкенд, здесь React Native — общий текст путал бы модель.
MOBILE_RULES = (
    " - ЭТО МОБИЛЬНОЕ ПРИЛОЖЕНИЕ (Expo + React Native + TypeScript): файлы "
    ".tsx/.ts, CSS нет — стили только через StyleSheet.create;\n"
    " - HTML-тегов (div/span/button) в React Native НЕТ: интерфейс собирается из "
    "View, Text, Pressable, TextInput, FlatList, ScrollView;\n"
    " - точка входа `App.tsx`, конфиг Expo `app.json` (name, slug, version, "
    "orientation, ios.bundleIdentifier, android.package), `tsconfig.json`, "
    "`babel.config.js`; навигация — @react-navigation/native (native-stack/tabs);\n"
    " - каждый сторонний импорт объявляй в package.json с ТОЧНОЙ версией "
    "(`\"react-native\": \"0.76.5\"`): библиотеки в dependencies, а jest, "
    "jest-expo, typescript, @testing-library/react-native, @types/react — в "
    "devDependencies; версию не выдумывай: неизвестный пакет не используй;\n"
    " - интерактивным элементам давай testID и текстовую подпись — по ним "
    "пишутся тесты (`testID=\"booking-submit\"`);\n"
    " - данные держи на устройстве: `src/storage/*.ts` поверх AsyncStorage "
    "(JSON-сериализация, функции-репозитории); никаких выдуманных URL и сети;\n"
    " - тесты — `__tests__/<тема>.test.tsx` на @testing-library/react-native: "
    "render(<Screen />) -> fireEvent.press(getByTestId(...)) -> "
    "expect(getByText(...)); пресет jest объявляется в package.json "
    "(`\"jest\": {\"preset\": \"jest-expo\"}`);\n"
    " - НЕ используй нативные модули вне managed Expo и не пытайся собрать "
    "APK/IPA: Xcode/Android SDK в фабрике нет, сборка не проверяется.\n"
)


class DiffSchema(BaseModel):
    """Fallback-контракт: unified diff (используется для правок)."""

    diff: str


class FileContent(BaseModel):
    path: str
    content: str


class FilesPatch(BaseModel):
    """Основной контракт: полное содержимое изменённых файлов.

    Слабая модель гораздо реже ломает полный файл, чем unified-diff:
    нет счётчиков @@, нет контекста, нет 'corrupt patch'.
    """

    diagnosis: str = ""
    files: list[FileContent]


@dataclass
class ExecutorResult:
    task: Task
    ok: bool
    run_state: TaskRunState
    message: str
    files_changed: list[str] = field(default_factory=list)


class TaskExecutor(Agent):
    """Выполняет одну задачу: маршрутизация через Budget Router + LLM + git."""

    def __init__(
        self,
        llm: LLMClient,
        git: GitService,
        router: BudgetRouter,
        state: ProjectState,
        design: DesignSpec | None = None,
        max_patch_attempts: int = 3,
        spend_approved: bool = False,
        product_kind: str = "",
        infra_attempts: int = INFRA_PATCH_ATTEMPTS,
    ):
        super().__init__(llm)
        self.git = git
        self.router = router
        self.state = state
        self.design = design
        # Тип продукта из идеи (L49): нужен, пока в репозитории ещё нет файлов —
        # по одному дереву первый шаг мобильного проекта не отличить от лендинга.
        self.product_kind = product_kind
        self.max_patch_attempts = max(1, max_patch_attempts)
        # L52: бюджет инфраструктурной задачи (миграции, доступ, идемпотентность).
        self.infra_attempts = max(1, infra_attempts)
        # Одобренный гейт SPEND_APPROVAL снимает блокировку денежного шага.
        self.spend_approved = spend_approved

    @staticmethod
    def _provider_order(primary: str, settings: object | None) -> list[str]:
        """Порядок моделей для кодинга: роль-фикс -> выбор роутера -> fallback.

        `FACTORY_EXECUTOR_PROVIDER` позволяет закрепить сильного кодера
        (например, openrouter), не меняя маршрутизацию остальных этапов.
        Дубликаты убираются: повторный вызов той же модели бессмыслен.
        """
        preferred = getattr(settings, "executor_provider", "") or ""
        fallback = getattr(settings, "executor_fallback_provider", "") or ""
        return list(dict.fromkeys(p for p in (preferred, primary, fallback) if p))

    def _healthy(self, providers: list[str]) -> list[str]:
        """Оставить только живых провайдеров (карантин после биллинг-ошибки/таймаута).

        Инцидент real-9: `custom` (Aliyun) отвечал HTTP 400 "Arrearage" и висел
        по 90 с, но исполнитель снова и снова тратил на него попытки — каждая
        упавшая задача стоила ~3 минут. Если живых нет — оставляем хотя бы
        одного: совсем без попытки задача не должна падать.
        """
        is_healthy = getattr(self.llm, "is_healthy", None)
        if not callable(is_healthy):
            return providers
        alive = [p for p in providers if is_healthy(p)]
        return alive or providers[:1]

    def revalidate(self, tasks: list[Task]) -> list[str]:
        """Перепроверить незавершённые задачи: зелёный test_spec = задача сделана.

        Инцидент real-10 (resume9): дерево продукта стало полностью зелёным
        (64 теста), но в state.json восемь задач остались `failed` с прошлых
        раундов. Верификатор читает state.json, а не дерево, поэтому объявлял
        «Задача T3 не завершена» и фабрика эскалировала владельцу. Перепроверка
        снимает расхождение детерминированно, без единого вызова LLM.
        """
        revived: list[str] = []
        for task in tasks:
            run = self.state.tasks.get(task.task_id)
            if run is None or run.status == "done":
                continue
            spec = (task.test_spec or "").strip()
            if not spec or spec_problems(spec):
                continue
            rc, _out = self._run_test_spec(spec)
            if rc != 0:
                continue
            run.status = "done"
            run.test_result = "pass"
            run.error_log = ""
            run.notes = "test_spec пройден при перепроверке дерева"
            revived.append(task.task_id)
            self.log(f"{task.task_id}: test_spec уже зелёный — задача закрыта без LLM")
        return revived

    def execute(self, task: Task) -> ExecutorResult:
        assignment: Assignment = self.router.assign(task.assigned_tier, task_id=task.task_id)
        run = TaskRunState(status="assigned")
        settings = getattr(self.llm, "settings", None)
        providers = self._healthy(self._provider_order(assignment.provider, settings))
        task.assigned_model = providers[0]
        self.log(f"Начинаю {task.task_id} -> {providers[0]} ({assignment.tier})")
        if assignment.needs_approval and not self.spend_approved:
            # Денежный шаг: требует гейта SPEND_APPROVAL (раздел 0/6).
            # Узел графа создаёт гейт и останавливает поток; после APPROVED
            # повторный запуск приходит сюда с spend_approved=True.
            run.status = "blocked"
            run.notes = f"нужен гейт SPEND_APPROVAL: {assignment.reason}"
            return ExecutorResult(task, ok=False, run_state=run, message=run.notes)

        write_mode = getattr(settings, "executor_write_mode", "files")
        if write_mode == "diff" and not getattr(self.git, "available", True):
            # Serverless-рантайм без git: применить патч нечем (git apply),
            # поэтому просим полные файлы — их пишем сами через write_files.
            write_mode = "files"
            self.log(f"{task.task_id}: git недоступен — режим files вместо diff")

        # L50: в пофайловом режиме общий промпт задачи не нужен — каждый файл
        # получает свой короткий промпт (см. `_write_per_file`).
        prompt = (
            "" if write_mode == "per_file"
            else self._build_prompt(task, write_mode=write_mode)
        )
        # Состояние CI до задачи: красная проверка, которая была красной и раньше
        # (например, тесты ещё не написанной задачи), не считается регрессией.
        baseline = self._project_checks()
        if write_mode == "per_file":
            return self._write_per_file(task, providers, baseline, run)
        # Патч/файл от LLM часто битый. Ретраим с точной ошибкой (git apply
        # или синтаксис), чтобы модель видела, что именно сломано.
        last_err = ""
        # Файлы последней откаченной попытки: их текст уходит в промпт ретрая.
        previous: dict[str, str] = {}
        attempt = 0
        # L52: инфраструктурной задаче попыток больше — она меняет сквозные
        # контракты (схему БД, доступ, идемпотентность) и в три захода не влезает.
        attempts = patch_attempts(task, self.max_patch_attempts, self.infra_attempts)
        # Синтаксис Python лечится отдельным коротким запросом (только битые
        # файлы), поэтому на такой дефект даётся одна дополнительная попытка.
        extra_attempts = 0
        while attempt < attempts + extra_attempts:
            provider = providers[min(attempt, len(providers) - 1)]
            attempt += 1
            try:
                if write_mode == "files":
                    files_prompt = (
                        prompt if attempt == 1
                        else self._retry_files_prompt(prompt, last_err, previous)
                    )
                    response = self.llm.complete_json(
                        files_prompt, schema=FilesPatch, provider=provider,
                    )
                    files = {f.path: f.content for f in response.files}
                    if not files:
                        last_err = "модель вернула пустой список файлов"
                        continue
                    required = self._required_paths(task.test_spec)
                    missing = sorted(p for p in required if p not in files)
                    # Для существующего файла допустимо не возвращать контент,
                    # если он не менялся; но для отсутствующего — обязателен.
                    missing = [p for p in missing if not (self.git.workdir / p).exists()]
                    if missing:
                        last_err = (
                            "Обязательные файлы из test_spec не возвращены: "
                            f"{', '.join(missing)}. Верни их полным содержимым "
                            "в files[]. Не инлайни CSS/JS в index.html."
                        )
                        self.log(f"{task.task_id}: {last_err}")
                        run.error_log = last_err
                        continue
                    # Валидируем ДО записи, чтобы не портить workspace.
                    bad = validate_many(files)
                    if bad:
                        last_err = format_errors(bad)
                        self.log(f"{task.task_id}: код не прошёл валидацию: {last_err[:200]}")
                        if has_python_syntax_error(bad):
                            # Вместо повторной генерации всего набора — точечный
                            # ремонт: в промпт уходят только битые файлы и окно
                            # строк вокруг ошибки (в живом прогоне deepseek рвал
                            # строку-литерал, и общий ретрай ломал набор снова).
                            extra_attempts = max(extra_attempts, 1)
                            fixed = self._repair_syntax(files, bad, provider)
                            if fixed is not files:
                                files, bad = fixed, validate_many(fixed)
                                self.log(
                                    f"{task.task_id}: ремонт синтаксиса: "
                                    + ("ок" if not bad else format_errors(bad)[:200])
                                )
                        if bad:
                            run.error_log = f"validation: {format_errors(bad)}"
                            continue
                    written = self.git.write_files(files)
                    failure, notes = self._verify_written(task, baseline)
                    if failure:
                        last_err = failure
                        self.log(f"{task.task_id}: {last_err[:250]}")
                        run.error_log = failure
                        # Битый код не остаётся в рабочей копии: следующая задача
                        # и деплой видят только то, что прошло проверки.
                        # Но текст попытки запоминаем — иначе ретрай начинается
                        # с нуля и повторяет ту же ошибку (real-10: T3, T14).
                        previous = dict(files)
                        self.git.rollback()
                        if attempt < attempts:
                            continue
                        break
                    # `paths=written` не покрывает файлы, которые поправил
                    # `ruff --fix` (порядок импортов в чужих модулях) — добавляем
                    # всё, что реально изменено в рабочей копии.
                    commit_paths = list(dict.fromkeys([*written, *self.git.changed_paths()]))
                    commit = self.git.commit_all(
                        f"{task.task_id}: {task.title}", paths=commit_paths,
                    )
                    run.status = "done"
                    run.commit = commit
                    parts = [
                        f"записаны файлы {', '.join(written[:5])}, коммит {commit[:8]}"
                        + (f" (попытка {attempt})" if attempt > 1 else "")
                    ]
                    note = self._class_note(task)
                    run.notes = "; ".join(parts + ([note] if note else []) + notes)
                    return ExecutorResult(
                        task, ok=True, run_state=run, message="готово",
                        files_changed=written,
                    )

                response = self.llm.complete_json(
                    prompt if attempt == 1 else self._retry_prompt(prompt, last_err),
                    schema=DiffSchema,
                    provider=provider,
                )
                self.git.apply_patch(response.diff)
                # Манифест зависимостей синхронизируем и в diff-режиме: без него
                # проверка deps объявит регрессией появление нового импорта (L48).
                autofix_requirements(self.git.workdir)
                ci = self._project_checks()
                failure, ci_notes = self._ci_gate(task, ci, baseline)
                if failure:
                    self.git.rollback()
                    raise ValueError(failure)
                commit = self.git.commit_all(f"{task.task_id}: {task.title}")
                run.status = "done"
                run.commit = commit
                run.notes = (
                    f"применён diff, коммит {commit[:8]}"
                    + (f" (попытка {attempt})" if attempt > 1 else "")
                    + (f"; {'; '.join(ci_notes)}" if ci_notes else "")
                )
                return ExecutorResult(task, ok=True, run_state=run, message="готово")

            except TruncatedOutputError as exc:
                # real-10: deepseek (max_tokens=8192) не укладывает ПОЛНОЕ
                # содержимое нескольких файлов — ответ обрезан, JSON рвётся, и
                # все попытки просят то же самое. Компактный unified diff в
                # разы короче полного файла и влезает в лимит.
                last_err = str(exc)
                run.error_log = f"llm: {last_err}"
                self.log(
                    f"{task.task_id}: ответ обрезан лимитом ({provider}) — "
                    f"перехожу на unified diff"
                )
                if write_mode != "diff":
                    write_mode = "diff"
                    prompt = self._build_prompt(task, write_mode="diff")
                else:
                    providers = self._healthy(providers)
                continue
            except (GitError, ValueError) as exc:
                last_err = str(exc)
                self.log(
                    f"{task.task_id}: попытка {attempt}/{attempts} "
                    f"({provider}): {last_err[:200]}"
                )
                run.error_log = f"git/validation: {last_err}"
                continue
            except Exception as exc:  # noqa: BLE001 — LLM/JSON ошибки
                last_err = str(exc)
                run.error_log = f"llm: {last_err}"
                self.log(f"{task.task_id}: LLM/JSON ошибка ({provider}): {last_err[:200]}")
                # Провайдер мог уйти в карантин (таймаут/биллинг) — следующий
                # заход должен идти к живому, а не к тому же молчащему.
                providers = self._healthy(providers)
                continue

        run.status = "failed"
        run.error_log = run.error_log or f"git/patch: {last_err}"
        return ExecutorResult(task, ok=False, run_state=run, message=last_err)

    # ------------------------------------------------------------------
    # Пофайловая запись задачи (L50)
    # ------------------------------------------------------------------

    def _task_text(self, task: Task) -> str:
        """Шапка задачи для пофайловых промптов — то же, что видит files-режим."""
        return (
            f"Задача {task.task_id}: {task.title}\n{task.description}\n"
            f"Критерии приёмки: {'; '.join(task.acceptance_criteria)}\n"
            f"Тест-спека: {task.test_spec}\n"
            f"Состояние проекта: {self._state_summary()}"
        )

    def _design_hint(self) -> str:
        """Утверждённый макет одной выжимкой (пусто, если макета нет)."""
        if self.design is None:
            return ""
        tokens = ", ".join(f"{t.name}={t.value}" for t in self.design.tokens[:12])
        criteria = "; ".join(self.design.conformance_criteria)
        return (
            "=== УТВЕРЖДЁННЫЙ МАКЕТ (сверяйся с ним при реализации) ===\n"
            f"Стиль: {self.design.style_guide}\n"
            f"Токены: {tokens}\n"
            f"Экраны: {', '.join(s.name for s in self.design.screens)}\n"
            f"Критерии соответствия: {criteria}\n"
        )

    def _existing_files(self) -> list[str]:
        """Файлы репозитория для промпта плана: правим их, а не плодим копии."""
        try:
            return sorted(self.git.ls_files())[:MAX_EXISTING_LISTED]
        except Exception as exc:  # noqa: BLE001 — подсказка вторична
            logger.warning("Не удалось перечислить файлы репозитория: %s", exc)
            return []

    def _current_file_head(self, path: str) -> str:
        """Текущее содержимое файла задачи (его правим, а не пишем с нуля)."""
        try:
            full = self.git.workdir / path
            if full.is_file():
                text = full.read_text(encoding="utf-8", errors="replace")
                return text[:EXISTING_FILE_CHARS]
        except OSError as exc:
            logger.warning("Не удалось прочитать %s: %s", path, exc)
        return ""

    def _project_index(self) -> str:
        """Карта модулей проекта для пофайлового промпта (только объявления)."""
        try:
            modules = build_index(self.git.workdir)
        except Exception as exc:  # noqa: BLE001 — подсказка вторична
            logger.warning("Карта проекта не построена: %s", exc)
            return ""
        if not modules:
            return ""
        return index_block(modules, max_chars=PER_FILE_INDEX_CHARS, include_map=False)

    def _per_file_rules(self) -> str:
        """Правила одного файла: макет + приложение + мобильные + карта + сам файл."""
        blocks = (
            self._design_hint(),
            self._app_rules_block(),
            self._mobile_rules_block(),
            self._project_index(),
            PER_FILE_RULES,
        )
        return "\n".join(b for b in blocks if b)

    def _write_per_file(
        self,
        task: Task,
        providers: list[str],
        baseline: ProjectCheckResult,
        run: TaskRunState,
    ) -> ExecutorResult:
        """Задача в пофайловом режиме: план → по вызову на файл → гейт → коммит.

        Один ответ модели ограничен `max_tokens`, поэтому объём задачи больше не
        упирается в один вызов: план файлов стоит десяток строк, а каждый файл
        получает собственный бюджет ответа и собственные попытки (L50).
        """
        task_text = self._task_text(task)
        rules = self._per_file_rules()
        required = self._required_paths(task.test_spec)
        existing = self._existing_files()
        last_err = ""
        # Файлы последней откаченной попытки: модель правит свой текст, а не
        # сочиняет заново (real-10: после отката она повторяла ту же ошибку).
        previous: dict[str, str] = {}
        attempt = 0
        # L52: инфраструктурная задача получает больше заходов и больше попыток
        # на файл (миграция/схема/модель чаще требуют ремонта).
        attempts = patch_attempts(task, self.max_patch_attempts, self.infra_attempts)
        while attempt < attempts:
            provider = providers[min(attempt, len(providers) - 1)]
            attempt += 1
            try:
                plan_prompt = plan_files_prompt(
                    task_text, required=required, existing=existing,
                )
                if last_err:
                    plan_prompt += (
                        "\n\n=== ПРОШЛАЯ ПОПЫТКА ЗАДАЧИ ПРОВАЛИЛАСЬ ===\n"
                        f"{last_err[:1200]}"
                    )
                plan = self.llm.complete_json(
                    plan_prompt, schema=FilePlan, provider=provider,
                )
                items = normalize_plan(plan, required=required)
                if not items:
                    raise ValueError("модель вернула пустой план файлов")
                self.log(
                    f"{task.task_id}: план файлов ({len(items)}): "
                    + ", ".join(i.path for i in items[:6])
                )
                files = self._write_each_file(
                    task, task_text, items, rules, provider, previous=previous,
                    attempts=per_file_attempts(task, PER_FILE_ATTEMPTS),
                )
                failure, notes = self._verify_written(task, baseline)
                if failure:
                    last_err = failure
                    run.error_log = failure
                    self.log(f"{task.task_id}: {last_err[:250]}")
                    # Битый код не остаётся в рабочей копии, но текст попытки
                    # запоминаем — следующий заход правит его, а не начинает с нуля.
                    previous = dict(files)
                    self.git.rollback()
                    continue
                written = list(files)
                commit_paths = list(
                    dict.fromkeys([*written, *self.git.changed_paths()])
                )
                commit = self.git.commit_all(
                    f"{task.task_id}: {task.title}", paths=commit_paths,
                )
                run.status = "done"
                run.commit = commit
                note = self._class_note(task)
                run.notes = "; ".join(
                    [
                        f"записаны файлы {', '.join(written[:5])}, "
                        f"коммит {commit[:8]}"
                        + (f" (попытка {attempt})" if attempt > 1 else "")
                    ]
                    + ([note] if note else [])
                    + notes
                )
                return ExecutorResult(
                    task, ok=True, run_state=run, message="готово",
                    files_changed=written,
                )
            except TruncatedOutputError as exc:
                last_err = str(exc)
                run.error_log = f"llm: {last_err}"
                self.log(
                    f"{task.task_id}: ответ обрезан лимитом ({provider}) — "
                    "файл не влез в один вызов"
                )
                self.git.rollback()
                continue
            except (GitError, ValueError) as exc:
                last_err = str(exc)
                run.error_log = f"git/validation: {last_err}"
                self.log(
                    f"{task.task_id}: попытка {attempt}/{attempts} "
                    f"({provider}): {last_err[:200]}"
                )
                self.git.rollback()
                continue
            except Exception as exc:  # noqa: BLE001 — LLM/JSON ошибки
                last_err = str(exc)
                run.error_log = f"llm: {last_err}"
                self.log(
                    f"{task.task_id}: LLM/JSON ошибка ({provider}): {last_err[:200]}"
                )
                providers = self._healthy(providers)
                self.git.rollback()
                continue

        run.status = "failed"
        run.error_log = run.error_log or f"per_file: {last_err}"
        return ExecutorResult(task, ok=False, run_state=run, message=last_err)

    def _write_each_file(
        self,
        task: Task,
        task_text: str,
        items: list[FilePlanItem],
        rules: str,
        provider: str,
        *,
        previous: dict[str, str],
        attempts: int = PER_FILE_ATTEMPTS,
    ) -> dict[str, str]:
        """Пишет файлы по одному: свой вызов и своя запись на каждый файл."""
        files: dict[str, str] = {}
        total = len(items)
        for index, item in enumerate(items, start=1):
            content = self._generate_one_file(
                task, task_text, item, items, files, rules, provider,
                previous=previous, index=index, total=total, attempts=attempts,
            )
            self.git.write_files({item.path: content})
            files[item.path] = content
            self.log(
                f"{task.task_id}: файл {index}/{total} {item.path} "
                f"({len(content.splitlines())} строк)"
            )
        return files

    @staticmethod
    def _class_note(task: Task) -> str:
        """L52: пометка о классе задачи — инфраструктурная она или обычная фича."""
        verdict = classify_task(task)
        return verdict.reason() if verdict.is_infrastructure else ""

    def _generate_one_file(  # noqa: PLR0913 — контекст файла собирается из готовых блоков
        self,
        task: Task,
        task_text: str,
        item: FilePlanItem,
        plan: list[FilePlanItem],
        written: dict[str, str],
        rules: str,
        provider: str,
        *,
        previous: dict[str, str],
        index: int,
        total: int,
        attempts: int = PER_FILE_ATTEMPTS,
    ) -> str:
        """Содержимое ОДНОГО файла: свой бюджет ответа, попытки, ремонт синтаксиса."""
        current = previous.get(item.path) or self._current_file_head(item.path)
        siblings = self._symbols_block(
            {p: c for p, c in written.items() if p != item.path},
        )
        base = one_file_prompt(
            task_text, item, plan=plan, written=written, current=current,
            rules=rules, siblings=siblings, index=index, total=total,
        )
        err = ""
        for _ in range(max(1, attempts)):
            prompt = base if not err else (
                f"{base}\n\n=== ПРОШЛАЯ ПОПЫТКА ЭТОГО ФАЙЛА ПРОВАЛИЛАСЬ ===\n"
                f"{err[:600]}"
            )
            response = self.llm.complete_json(
                prompt, schema=OneFile, provider=provider,
            )
            content = response.content or ""
            if not content.strip():
                err = "пустое содержимое файла"
                continue
            single = {item.path: content}
            errors = validate_many(single)
            if errors:
                err = format_errors(errors)
                if has_python_syntax_error(errors):
                    # Точечный ремонт вместо перегенерации файла целиком.
                    fixed = self._repair_syntax(single, errors, provider)
                    if fixed is not single:
                        content = fixed.get(item.path, content)
                        errors = validate_many({item.path: content})
                        err = format_errors(errors) if errors else ""
                if errors:
                    continue
            return content
        raise ValueError(
            f"файл {item.path} не сгенерирован за {attempts} попытки: "
            f"{err[:300]}"
        )

    # ------------------------------------------------------------------
    # Проверки после записи файлов (до коммита)
    # ------------------------------------------------------------------

    def _project_checks(self) -> ProjectCheckResult:
        """Проектный CI в workdir: синтаксис, линт, тесты."""
        try:
            return run_project_checks(self.git.workdir, timeout=PROJECT_CI_TIMEOUT)
        except Exception as exc:  # noqa: BLE001 — CI вторичен, не должен ронять задачу
            logger.warning("Проектный CI не запустился: %s", exc)
            return ProjectCheckResult(
                True, "ci", "", 0, f"CI недоступен: {exc}", env_issue=True,
            )

    def _verify_written(
        self, task: Task, baseline: ProjectCheckResult,
    ) -> tuple[str, list[str]]:
        """Проверить записанный результат: test_spec задачи + CI проекта.

        Возвращает `(ошибка, заметки)`. Пустая ошибка = можно коммитить.
        Никаких «принято с предупреждением» на последней попытке: если CI
        проекта красный из-за этой задачи, задача честно падает и уходит в QA
        с точным текстом ошибки.
        """
        notes: list[str] = []
        spec = (task.test_spec or "").strip()
        if spec and spec.lower() not in ("n/a", "none", "-", "—"):
            if is_executable_spec(spec):
                rc, test_out = self._run_test_spec(spec)
                if rc != 0:
                    return f"test_spec не проходит: {spec}\n{test_out}", notes
                notes.append("test_spec: ok")
            else:
                # Проза вместо команды: исполнять нечего, задачу закрывает CI.
                notes.append(
                    "test_spec не исполняемый (" + "; ".join(spec_problems(spec))[:120] + ")"
                )
        # Авто-фикс гигиены (I001/F401/F541/F811/F841) до проектного CI:
        # линт стал частью приёмки (L24), но рутинные замечания — работа для
        # ruff, а не для LLM и не для человека (real-10: 111 замечаний).
        fix = autofix_ruff(self.git.workdir)
        if fix.fixed:
            notes.append(f"ruff --fix: починено {fix.fixed} замечаний")
            self.log(f"{task.task_id}: ruff --fix починил {fix.fixed} замечаний")
        # Манифест зависимостей — тоже детерминированно и до CI (L48): импорты
        # берём из AST, версии — из установленных дистрибутивов. Приложение без
        # requirements.txt деплой не соберёт.
        deps = autofix_requirements(self.git.workdir)
        if deps.added or deps.unresolved:
            notes.append(deps.note())
            self.log(f"{task.task_id}: {deps.note()}")
        ci = self._project_checks()
        failure, ci_notes = self._ci_gate(task, ci, baseline)
        notes.extend(ci_notes)
        if failure:
            return failure, notes
        if ci.ok:
            notes.append(f"CI проекта: ок ({ci.kind})")
        return "", notes

    def _ci_gate(
        self,
        task: Task,
        ci: ProjectCheckResult,
        baseline: ProjectCheckResult | None,
    ) -> tuple[str, list[str]]:
        """Принять или отклонить результат задачи по вердикту проектного CI (L37).

        Обычная задача за чужие падения не отвечает: «как было» — не регрессия.
        Задача-фикс (`task.fixes`) отвечает иначе, иначе смысл фикса теряется:

          * падений стало строго меньше — правка принимается (частичный
            прогресс), даже если часть падений переехала на другие тесты: число
            падений — потенциальная функция, каждая принятая правка приближает
            зелёный CI (живой прогон real-11: 6 -> 2 -> 1, и все правки
            откатывались как «регрессия»);
          * падений столько же или больше — фикс ничего не сдвинул, это провал
            задачи (в real-11 шесть задач-фиксов закрылись «успешно», а CI
            остался красным).

        Возвращает `(ошибка, заметки)`. Пустая ошибка = можно коммитить.
        """
        if ci.ok:
            return "", []
        # L36: в текст ошибки идут сигнальные строки лога, а не его хвост —
        # иначе модель чинит придуманную причину.
        detail = (
            f"CI проекта красный ({ci.kind}): {ci.command}\n{log_detail(ci.detail, 1200)}"
        )
        fixed = bool((task.fixes or "").strip())
        if not fixed:
            if is_regression(ci, baseline):
                return detail, []
            return "", [f"CI проекта был красным до задачи ({ci.kind}) — не регрессия"]
        if baseline is None or baseline.ok or baseline.kind != ci.kind:
            # До задачи CI был зелёным (или проверялся иначе) — фикс его сломал.
            return detail, []
        was, now = len(baseline.failed), len(ci.failed)
        if now < was:
            broken = sorted(set(ci.failed) - set(baseline.failed))
            note = f"частичный прогресс: падений {was} -> {now}"
            if broken:
                note += f" (задето зелёное: {', '.join(broken[:3])})"
            return "", [note]
        if baseline.signature() == ci.signature():
            return (
                f"фикс не сдвинул CI: те же {now} падений "
                f"({', '.join(list(ci.failed)[:3])})\n{log_detail(ci.detail, 800)}",
                [],
            )
        return f"падений не меньше, чем было ({was} -> {now})\n{detail}", []

    def _repair_syntax(
        self,
        files: dict[str, str],
        bad: dict[str, list[str]],
        provider: str,
    ) -> dict[str, str]:
        """Починить Python-файлы с SyntaxError, не переписывая остальные.

        Слабая модель ломает длинный Python (оборванный строковый литерал),
        а в общем ретрае переписывает ВЕСЬ набор файлов и ломает его снова.
        Здесь в промпт уходят только битые файлы + окно строк вокруг ошибки:
        ответ короче, шанс починки выше, стоимость вызова меньше.

        Возвращает тот же объект `files`, если починить не удалось.
        """
        parts: list[str] = []
        for path, errs in list(bad.items())[:3]:
            content = files.get(path, "")
            if not path.lower().endswith(".py"):
                continue
            line = first_python_error_line(errs)
            parts.append(
                f"### {path}\nОшибки: {'; '.join(errs)}\n"
                + python_error_window(content, line)
            )
        if not parts:
            return files
        prompt = (
            "Почини синтаксис Python-файлов. Ниже — сами файлы (окно строк "
            "вокруг ошибки компиляции).\n\n" + "\n\n".join(parts) + "\n\n"
            "Верни JSON FilesPatch: {\"diagnosis\": str, \"files\": [{\"path\": str, "
            "\"content\": str}]} — ПОЛНОЕ содержимое ТОЛЬКО этих файлов, "
            "исправленное. Не сокращай файл, не меняй логику и имена, не добавляй "
            "новых файлов. Строковые литералы закрывай до переноса строки; "
            "многострочный текст — в тройных кавычках \"\"\"...\"\"\"."
        )
        try:
            resp = self.llm.complete_json(prompt, schema=FilesPatch, provider=provider)
        except Exception as exc:  # noqa: BLE001 — ремонт не должен ронять задачу
            logger.warning("Ремонт синтаксиса не удался (%s): %s", provider, exc)
            return files
        repaired = {
            f.path: f.content for f in resp.files
            if f.path in files and f.content.strip()
        }
        if not repaired:
            return files
        out = dict(files)
        out.update(repaired)
        return out

    @staticmethod
    def _retry_prompt(base_prompt: str, error: str) -> str:
        """Промпт повторной попытки: исходный контекст + точная ошибка git apply."""
        return (
            f"{base_prompt}\n\n"
            "=== ПРЕДЫДУЩИЙ ПАТЧ НЕ ПРИМЕНИЛСЯ ===\n"
            f"git apply сообщил: {error[:1500]}\n"
            "Исправь патч с учётом этой ошибки. Частые причины:\n"
            "  * 'already exists' — файл уже есть, используй modify "
            "(--- a/... +++ b/...), а не new file mode;\n"
            "  * 'corrupt patch' — неверные счётчики в @@ или строка без префикса '+'/'-'/' ';\n"
            "  * 'patch with only garbage' — нет заголовков ---/+++ или diff --git;\n"
            "  * 'does not apply' — контекст не совпадает с текущим содержимым файла.\n"
            "Верни ТОЛЬКО JSON с полем diff."
        )

    @staticmethod
    def _task_query(task: Task) -> str:
        """Текст задачи для подбора связанных файлов (без сводки статусов)."""
        return " ".join(
            [task.title, task.description, *task.acceptance_criteria, task.test_spec]
        )

    def _project_context(self, task: Task) -> str:
        """Карта проекта и полное содержимое файлов задачи (L51).

        Раньше контекст был снапшотом 40×80: 3200 строк обрывков чужих файлов, а
        файл САМОЙ задачи — только первые 80 строк. Модель, переписывая длинный
        файл, не видела его продолжения и теряла существующую логику. Теперь она
        видит карту всего проекта (объявления и связи по импортам) и полное
        содержимое именно тех файлов, которые задача правит.

        Сбой индекса не роняет задачу: контекст вторичен, откат — к снапшоту.
        """
        focus = self._task_paths(task)
        try:
            modules = build_index(self.git.workdir)
            related = relevant_paths(modules, self._task_query(task))
            target = list(dict.fromkeys([*focus, *related]))
            blocks = [
                index_block(modules, focus=target),
                focus_contents_block(self.git.workdir, target),
            ]
            return "\n".join(b for b in blocks if b)
        except Exception as exc:  # noqa: BLE001 — контекст вторичен, не роняем задачу
            logger.warning("Индекс проекта не построен, откат к снапшоту: %s", exc)
        try:
            return self.git.snapshot(max_files=40, per_file=80, focus=focus)
        except Exception as exc:  # noqa: BLE001 — и снапшот может не собраться
            logger.warning("Снапшот репозитория недоступен: %s", exc)
            return "<контекст проекта недоступен>"

    def _build_prompt(self, task: Task, write_mode: str = "files") -> str:
        context = self._project_context(task)
        required_block = self._required_files_block(task)
        gaps_block = ""
        try:
            gaps_block = import_gaps_block(self.git.workdir)
        except Exception as exc:  # noqa: BLE001 — подсказка вторична, не роняем задачу
            logger.warning("Аудит импортов не выполнен: %s", exc)
        design_block = ""
        if self.design is not None:
            tokens = ", ".join(f"{t.name}={t.value}" for t in self.design.tokens[:12])
            design_block = (
                "=== УТВЕРЖДЁННЫЙ МАКЕТ (сверяйся с ним при реализации) ===\n"
                f"Стиль: {self.design.style_guide}\n"
                f"Токены: {tokens}\n"
                f"Экраны: {', '.join(s.name for s in self.design.screens)}\n"
                f"Критерии соответствия: {'; '.join(self.design.conformance_criteria)}\n"
                "Реализация ОБЯЗАНА соответствовать макету: используй цвета/шрифты из токенов "
                "и все элементы экранов.\n"
            )
        if write_mode == "files":
            instruction = (
                "Верни JSON FilesPatch: {\"diagnosis\": str, \"files\": [{\"path\": str, "
                "\"content\": str}]}. content — ПОЛНОЕ содержимое файла (не diff!), "
                "для каждого изменяемого/создаваемого файла. Проект небольшой: "
                "перепиши затронутые файлы целиком, аккуратно сохрани существующую "
                "логику и стиль. Файлы задачи даны полным содержимым выше; про "
                "остальные известны только объявления — их целиком не переписывай. "
                "Пути — относительные, без '..'. "
                "HTML обязан быть валидным: все теги закрыты, контент внутри <body>. "
                "Не оставляй TODO/заглушек. "
                "СОБЛЮДАЙ ФАЙЛОВУЮ СТРУКТУРУ ИЗ test_spec: если тест проверяет "
                "css/style.css, js/app.js, js/config.js, app/main.py или "
                "tests/test_*.py — создай именно эти файлы и НЕ инлайни CSS/JS в "
                "index.html. Не удаляй существующие файлы."
            )
        else:
            instruction = (
                "Верни JSON-диф (unified diff) для файлов репозитория. "
                "Изменяй ТОЛЬКО существующие файлы из списка выше либо создавай новые "
                "с 'new file mode'. Только patch для git apply."
            )
        app_block = self._app_rules_block() + self._mobile_rules_block()
        return (
            f"Задача {task.task_id}: {task.title}\n{task.description}\n"
            f"Критерии приёмки: {'; '.join(task.acceptance_criteria)}\n"
            f"Тест-спека: {task.test_spec}\n"
            f"Состояние проекта: {self._state_summary()}\n"
            f"{design_block}"
            f"{required_block}"
            f"{gaps_block}"
            f"{app_block}"
            f"{context}\n"
            "ПРАВИЛА КОДА:\n"
            " - пиши ПРОДУКТ идеи (его экраны/API/модули), а не каркас управления "
            "задачами: модели TaskGraph, Scheduler, Executor, TestRunner, "
            "оркестратор конвейера и CLI фабрики — не продукт;\n"
            " - Python-строки не обрывай: каждая кавычка закрыта до конца строки, "
            "многострочный текст — только в тройных кавычках \"\"\"...\"\"\";\n"
            " - файл дописывай до конца: незакрытая скобка/строка = задача провалена;\n"
            " - тесты пиши ИЗОЛИРОВАННЫМИ: не надейся на файл БД в рабочем "
            "каталоге и на порядок запуска. FastAPI поднимай контекстным "
            "менеджером `with TestClient(app) as client:` (без него lifespan и "
            "создание таблиц не выполнятся, тест упадёт на «no such table»), "
            "данные готовь в `tmp_path`, а `drop_all` на общем файле БД не "
            "делай — иначе соседние тест-файлы упадут после тебя.\n"
            f"{instruction}"
        )

    def _app_rules_block(self) -> str:
        """Правила приложения + состояние зависимостей (пусто для лендинга).

        Признак приложения берётся из рабочей копии (есть Python-код или
        requirements.txt), а не из идеи: промпт задачи не знает идеи, а состав
        файлов знает точно.
        """
        if not self._app_code_present():
            return ""
        block = ""
        try:
            block = requirements_block(self.git.workdir)
        except Exception as exc:  # noqa: BLE001 — подсказка вторична
            logger.warning("Аудит зависимостей не выполнен: %s", exc)
        return f"=== ПРИЛОЖЕНИЕ: ПРАВИЛА И ЗАВИСИМОСТИ ===\n{APP_RULES}{block}\n"

    def _mobile_code_present(self) -> bool:
        """Есть ли в рабочей копии мобильное приложение (Expo/React Native).

        Признаки: `app.json` Expo, объявленные `expo`/`react-native` в
        package.json или файлы `.tsx/.ts` (веб-лендинги фабрики — HTML/CSS/JS,
        TypeScript в них не появляется).
        """
        if self.product_kind == "mobile":
            return True
        workdir = self.git.workdir
        if (workdir / "app.json").is_file():
            return True
        try:
            for path in workdir.rglob("*"):
                if path.suffix.lower() not in (".tsx", ".ts"):
                    continue
                if any(part in _NON_CODE_DIRS for part in path.relative_to(workdir).parts):
                    continue
                return True
        except OSError:
            return False
        return False

    def _mobile_rules_block(self) -> str:
        """Правила мобильного приложения + состояние package.json (L49)."""
        if not self._mobile_code_present():
            return ""
        block = ""
        try:
            block = package_json_block(self.git.workdir)
        except Exception as exc:  # noqa: BLE001 — подсказка вторична
            logger.warning("Аудит npm-зависимостей не выполнен: %s", exc)
        return (
            "=== МОБИЛЬНОЕ ПРИЛОЖЕНИЕ: ПРАВИЛА И ЗАВИСИМОСТИ ===\n"
            f"{MOBILE_RULES}{block}\n"
        )

    def _app_code_present(self) -> bool:
        """Есть ли в рабочей копии код приложения (Python или манифест)."""
        workdir = self.git.workdir
        if (workdir / "requirements.txt").is_file():
            return True
        try:
            for path in workdir.rglob("*.py"):
                if any(part in _NON_CODE_DIRS for part in path.relative_to(workdir).parts):
                    continue
                return True
        except OSError:
            return False
        return False

    def _required_files_block(self, task: Task) -> str:
        """Файлы, которых test_spec требует, а в репозитории их ещё нет (L39).

        Живой прогон real-11 (T8): test_spec проверял `tests/test_integrations.py`,
        которого не было, и модель узнавала об этом только из текста провала на
        последней попытке. Список в первом же промпте снимает этот круг.
        """
        required = self._required_paths(task.test_spec)
        if not required:
            return ""
        missing = sorted(
            p for p in required if not (self.git.workdir / p).exists()
        )
        if not missing:
            return ""
        body = "\n".join(f"  * {p}" for p in missing)
        return (
            "=== ОБЯЗАТЕЛЬНЫЕ ФАЙЛЫ ИЗ test_spec (их ещё нет в репозитории) ===\n"
            "test_spec проверяет эти файлы — верни каждый полным содержимым в files[] "
            "вместе с остальными, иначе задача провалится:\n"
            f"{body}\n"
        )

    @staticmethod
    def _task_paths(task: Task) -> list[str]:
        """Пути, упомянутые в задаче: их содержимое показываем в промпте первым."""
        text = " ".join([task.description, *task.acceptance_criteria, task.test_spec])
        return sorted(TaskExecutor._required_paths(text))

    def _state_summary(self) -> str:
        """Компактная сводка state.json вместо 10 тыс. символов полного JSON.

        Модели нужны статусы задач, а не commit/updated_at/test_result каждой
        строки: полный state.json занимал 10 тыс. символов промпта (на real-10
        весь промпт разросся до 74 тыс. при лимите ответа 8192 токена).
        """
        rows: list[str] = []
        for tid in sorted(self.state.tasks):
            run = self.state.tasks[tid]
            line = f"{tid}={run.status}"
            if run.status in ("failed", "blocked") and run.error_log:
                line += f" ({' '.join(run.error_log.split())[:120]})"
            rows.append(line)
        return f"прогресс {self.state.overall_progress_pct:.0f}%; " + ", ".join(rows)

    # Расширения файлов, которые test_spec может назвать явно. До L48 здесь были
    # только html/css/js/json/py — `requirements.txt` и `pyproject.toml`
    # (обязательные для приложения) в промпт не попадали.
    # L49: добавлены `.tsx/.ts/.jsx` — иначе файлы экранов мобильного
    # приложения из test_spec не попадали в промпт как обязательные. Длинные
    # суффиксы идут первыми, а справа стоит граница слова: иначе `App.tsx`
    # обрезался до `App.ts`, а `config.json` — до `config.js`.
    _REQUIRED_PATH_SUFFIXES = (
        r"(?:tsx|jsx|mjs|cjs|json|html|toml|yaml|css|yml|cfg|ini|sql|txt|ts|js|py|md)"
    )

    @staticmethod
    def _required_paths(spec: str) -> set[str]:
        """Пути, которые test_spec явно проверяет (test -f / grep по файлу)."""
        paths: set[str] = set()
        for m in re.finditer(r"test\s+-f\s+([^\s;&|]+)", spec):
            paths.add(m.group(1))
        pattern = (
            r"([A-Za-z0-9_./-]+\.(?:"
            + TaskExecutor._REQUIRED_PATH_SUFFIXES[3:-1]
            + r"))(?![A-Za-z0-9])"
        )
        for m in re.finditer(pattern, spec):
            paths.add(m.group(1))
        return {p for p in paths if not p.startswith("-")}

    @staticmethod
    def _spec_detail(output: str, limit: int = TEST_SPEC_DETAIL_CHARS) -> str:
        """Деталь провала test_spec для модели: без шума предупреждений (L40).

        Инцидент real-11 (T8, живой замер L39): `python -m pytest -q
        tests/test_integrations.py` печатал сотни строк `DeprecationWarning`
        (`on_event is deprecated`, `datetime.utcnow()`), и в текст ошибки задачи
        — последние 1200 символов вывода — попадал только этот шум. Настоящие
        `E   assert ...` / `E   TypeError: ...` оставались выше и до модели не
        доходили: она «чинила» предупреждение вместо причины.

        Порядок как в проектном CI (L34): сначала снять шум с ПОЛНОГО вывода,
        потом уже выжимка сигнальных строк (`FAILED ...`, `E ...Error`), а если
        сигналов нет — хвост очищенного текста (shell-проверки без pytest).
        """
        return log_detail(strip_warning_noise(output), limit)

    def _run_test_spec(self, spec: str) -> tuple[int, str]:
        """Объективная проверка задачи: test_spec — shell-команда в workdir."""
        import subprocess

        # Песочница: в shell уходит только команда из allowlist. Проза и
        # редиректы в файлы отсекаются до запуска (rc=-2, а не «упал тест»).
        problems = spec_problems(spec)
        if problems:
            return -2, "test_spec не исполняемый: " + "; ".join(problems)
        # BSD grep на macOS падает на паттерне, начинающемся с «--» (T3 real-1).
        spec = harden_test_spec(spec)
        try:
            r = subprocess.run(
                spec, shell=True, cwd=self.git.workdir, env=shell_env(),
                capture_output=True, text=True, timeout=180,
            )
            if r.returncode != 0:
                # Дизайн-токены: h1{font-size:var(--x)} вместо литерала 48px.
                relaxed = relax_design_literals(spec)
                if relaxed != spec:
                    r2 = subprocess.run(
                        relaxed, shell=True, cwd=self.git.workdir, env=shell_env(),
                        capture_output=True, text=True, timeout=180,
                    )
                    if r2.returncode == 0:
                        return 0, "relaxed(design tokens): " + self._spec_detail(
                            r2.stdout + r2.stderr, 1500,
                        )
            return r.returncode, self._spec_detail(r.stdout + r.stderr)
        except (OSError, subprocess.TimeoutExpired) as exc:
            return -1, f"test_spec не запустился: {exc}"

    @staticmethod
    def _top_level_symbols(content: str) -> list[str]:
        """Имена, объявленные в файле на верхнем уровне (def/class)."""
        return list(dict.fromkeys(_SYMBOL_RE.findall(content)))

    @staticmethod
    def _symbols_block(previous: dict[str, str]) -> str:
        """Что реально объявлено в присланных модулях — против ImportError.

        Инцидент real-10 (T14): сгенерированный тест импортировал имя, которого
        в сгенерированном модуле нет (`ImportError while importing test module`),
        и задача падала три попытки подряд. Список объявленных имён — дешёвая
        детерминированная подсказка, которая ломает этот круг.
        """
        lines: list[str] = []
        for path, content in sorted(previous.items()):
            if not path.endswith(".py"):
                continue
            names = TaskExecutor._top_level_symbols(content)
            if names:
                lines.append(f"{path}: {', '.join(names[:MAX_SYMBOLS_PER_FILE])}")
        if not lines:
            return ""
        return (
            "=== ЧТО ОБЪЯВЛЕНО В ТВОИХ ФАЙЛАХ ===\n"
            + "\n".join(lines)
            + "\nЕсли твой тест импортирует имя, которого здесь нет "
            "(ImportError/ModuleNotFoundError) — модуль и тест разошлись: приведи "
            "их к одному виду так, чтобы тест ПРОХОДИЛ на твоём коде."
        )

    @staticmethod
    def _previous_attempt_block(previous: dict[str, str]) -> str:
        """Текст прошлой (откаченной) попытки, урезанный по бюджету символов."""
        if not previous:
            return ""
        parts = [
            "=== ТВОЯ ПРЕДЫДУЩАЯ ПОПЫТКА (откачена, на диске этих файлов нет) ===",
            "Ниже — что ты вернул в прошлый раз. Возьми эти файлы за основу и "
            "исправь причину ошибки; верни ПОЛНОЕ содержимое файлов, нужных "
            "задаче (откат стёр их с диска).",
        ]
        budget = MAX_PREVIOUS_CHARS
        for path, content in sorted(previous.items()):
            if budget <= 0:
                parts.append("(остальные файлы прошлой попытки опущены — лимит)")
                break
            body = content[: min(MAX_PREVIOUS_FILE_CHARS, budget)]
            parts.append(f"\n--- {path} ---\n{body}")
            budget -= len(body)
        return "\n".join(parts)

    @staticmethod
    def _retry_files_prompt(
        base_prompt: str, error: str, previous: dict[str, str] | None = None,
    ) -> str:
        prev = previous or {}
        blocks = [
            f"{base_prompt}\n\n=== ПРЕДЫДУЩИЙ ОТВЕТ НЕ ПРИНЯТ ===\n{error[:2000]}",
        ]
        symbols = TaskExecutor._symbols_block(prev)
        if symbols:
            blocks.append(symbols)
        attempt_block = TaskExecutor._previous_attempt_block(prev)
        if attempt_block:
            blocks.append(attempt_block)
        blocks.append(
            "Исправь и верни JSON FilesPatch заново: полное содержимое файлов, "
            "валидный HTML/Python/JS, без обрезанных строк и без TODO."
        )
        return "\n\n".join(blocks)
