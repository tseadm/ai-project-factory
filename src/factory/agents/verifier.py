"""Independent Verifier (раздел 5.3): второй агент-тестировщик.

Ключевое требование: верификатор — ДРУГАЯ модель, не исполнитель. Он не
доверяет отчётам исполнителя и проверяет результат сам:

1. functional — прогон CI (pytest) + проверка acceptance criteria задач;
2. design     — соответствие макету (design conformance по критериям);
3. spec       — соответствие исходной идее (LLM-аудит, только как finding).

Вердикт вычисляется детерминированно (VerificationReport.compute_verdict):
любой error/critical -> failed. LLM не может «объявить» успех.
"""

from __future__ import annotations

import logging
import re
import shlex
import subprocess
import sys
from pathlib import Path

from pydantic import BaseModel

from factory.agents.base import Agent
from factory.domain.browser import BrowserReport
from factory.domain.design import DesignSpec
from factory.domain.design_contract import DceReport
from factory.domain.idea import Idea
from factory.domain.state import ProjectState
from factory.domain.task import TaskGraph
from factory.domain.verification import Finding, VerificationReport
from factory.llm import LLMClient, StructuredOutputError
from factory.services.dom_wiring import check_wiring
from factory.services.external_checks import (
    DOCKER_BUILD,
    IDEMPOTENT_INIT,
    NPM_CI,
    PLAYWRIGHT_PAGE,
    run_external_checks,
)
from factory.services.plan_contracts import missing_contract_files
from factory.services.plan_coverage import uncovered_features
from factory.services.product_kind import APP, LANDING, MOBILE, detect_product_kind
from factory.services.project_check import (
    detect_checks,
    log_detail,
    run_project_checks,
    strip_warning_noise,
)
from factory.services.test_spec import (
    harden_test_spec,
    relax_design_literals,
    shell_env,
    spec_problems,
)

logger = logging.getLogger("factory.agents.verifier")


def _owned_by_unfinished(
    task_graph: TaskGraph,
    runs: dict,
    path: str,
) -> bool:
    """Файл обещан (test_spec или критерий приёмки) ещё НЕ сделанной задачей.

    Такие файлы отсутствуют закономерно: про задачу уже есть находка «Задача
    Tn не завершена», и вторая находка про тот же файл только дублирует её,
    порождая лишние задачи-фиксы (живой real-11, L34).
    """
    for task in task_graph.tasks:
        status = str(getattr(runs.get(task.task_id), "status", "") or "")
        if not status or status == "done":
            continue
        promised = "\n".join([task.test_spec, *task.acceptance_criteria])
        if path in promised:
            return True
    return False


class SpecAudit(BaseModel):
    """Строгий контракт LLM-аудита соответствия идее."""

    matches_idea: bool
    gaps: list[str] = []


class IndependentVerifier(Agent):
    """Независимый тестировщик: другая модель, собственные проверки."""

    name = "verifier"

    def __init__(
        self,
        llm: LLMClient,
        workdir: str | Path,
        verifier_provider: str | None = None,
        executor_provider: str = "",
        external_checks: bool = False,
    ):
        super().__init__(llm)
        self.workdir = Path(workdir)
        self.verifier_provider = verifier_provider
        self.executor_provider = executor_provider
        # L53: внешние прогоны (npm ci, docker build, схема дважды, браузер).
        # По умолчанию выключены в самом классе — их включает граф по настройке;
        # иначе юнит-тесты верификатора тянули бы живой браузер и докер.
        self.external_checks = external_checks

    # ------------------------------------------------------------------

    def verify(
        self,
        idea: Idea | None,
        task_graph: TaskGraph | None,
        project_state: ProjectState | None,
        design: DesignSpec | None,
        attempt: int = 1,
        design_contract: DceReport | None = None,
        browser_report: BrowserReport | None = None,
    ) -> VerificationReport:
        """Полная независимая проверка проекта."""
        report = VerificationReport(
            project_id=(task_graph.project_id if task_graph else ""),
            verifier_model=self.verifier_provider or "auto",
            executor_model=self.executor_provider,
            attempts=attempt,
        )

        # Тип продукта (L48): лендингу тесты не обязательны, приложению — да.
        kind = detect_product_kind(idea)
        self._check_functional(report, task_graph, project_state, kind)
        self._check_design(report, design, design_contract)
        self._check_artifacts(report)
        self._check_wiring(report)
        # L83: у приложения с входом должны быть настоящие пользователи и БД,
        # а не запись в localStorage.
        self._check_auth(report, idea)
        # L84: если продукт продаёт — у него должны быть провайдер, подписанный
        # вебхук и записанные заказы, а не кнопка «Оплатить».
        self._check_payments(report, idea)
        # L85: продукт открывают с телефона — вёрстка обязана читаться на 390 px.
        self._check_mobile(report)
        self._check_spec(report, idea, task_graph)
        self._check_contracts(report, task_graph, project_state)
        self._check_external(report)
        # L94: свой браузерный судья — скриншот, дифф с эталоном и находки с
        # адресом «где именно разошлось».
        self._check_browser(report, browser_report)

        report.compute_verdict()
        self.log(
            "вердикт=%s findings=%d (blocking=%d)",
            report.verdict, len(report.findings), len(report.blocking_findings()),
        )
        return report

    # ------------------------------------------------------------------ artifacts

    def _check_artifacts(self, report: VerificationReport) -> None:
        """Независимая проверка синтаксиса/структуры сгенерированных файлов.

        test_spec проверяет наличие маркеров, но пропускает невалидный HTML
        (форма после </html>) и битый JS. Здесь — объективная валидация.
        """
        from factory.services.code_validation import validate_text

        suffixes = {".html", ".htm", ".js", ".mjs", ".cjs", ".css", ".json", ".py"}
        skip_dirs = {".git", "node_modules", "dist", "build", ".venv", "venv", "__pycache__"}
        for path in self.workdir.rglob("*"):
            if not path.is_file() or path.suffix.lower() not in suffixes:
                continue
            if any(part in skip_dirs for part in path.parts):
                continue
            try:
                if path.stat().st_size > 300_000:
                    continue
                content = path.read_text(encoding="utf-8")
            except (OSError, UnicodeDecodeError):
                continue
            rel = str(path.relative_to(self.workdir))
            errors = validate_text(rel, content)
            report.checks_run.append(f"artifact:{rel}")
            for err in errors[:5]:
                report.findings.append(Finding(
                    area="functional" if path.suffix.lower() != ".css" else "design",
                    severity="error",
                    title="Невалидный сгенерированный файл",
                    detail=f"{rel}: {err}",
                    file=rel,
                ))

    # --------------------------------------------------------------------- wiring

    def _check_wiring(self, report: VerificationReport) -> None:
        """L80: связность JS и HTML — без браузера и без сети.

        Живой прогон real-12: 29 проверок зелёные, качество 100/A, деплой ок,
        а кнопка «+ Добавить позицию» в опубликованном продукте мертва —
        `app.js` искал `#add-item-btn`, в разметке был `#add-item-button`.
        Файлы по отдельности валидны, ломается связь; здесь она и проверяется.
        """
        wiring = check_wiring(self.workdir)
        if not wiring.applicable and not wiring.broken:
            # Ни одной страницы со скриптом и ни одной битой ссылки — сверять
            # нечего (бэкенд, CLI, библиотека). Битая ссылка — уже дефект,
            # даже если подключить не удалось ни один скрипт.
            return
        report.checks_run.append("wiring:dom")

        for ident in sorted(wiring.missing)[:10]:
            pages = wiring.missing[ident]
            report.findings.append(Finding(
                area="functional", severity="error",
                title="JS ищет id, которого нет в разметке",
                detail=(
                    f"getElementById('{ident}') не находит элемент ни на одной "
                    f"странице ({', '.join(pages)}): обработчик не навешивается, "
                    "кнопка или поле молчит. Нужно либо то же имя в разметке, "
                    "либо вызов по существующему id."
                ),
                file=pages[0] if pages else "",
            ))

        for selector in sorted(wiring.selectors_missing)[:10]:
            pages = wiring.selectors_missing[selector]
            missing_tokens = ", ".join(wiring.selector_tokens.get(selector, ()))
            report.findings.append(Finding(
                area="functional", severity="error",
                title="JS ищет элемент по селектору, которого нет в разметке",
                detail=(
                    f"querySelector('{selector}') не находит ничего ни на одной странице "
                    f"({', '.join(pages)}): в разметке нет {missing_tokens or 'этого элемента'}. "
                    "Доска, список или форма остаются пустыми, а ошибок в консоли нет. "
                    "Нужен тот же класс или атрибут в разметке либо поиск по существующему."
                ),
                file=pages[0] if pages else "",
            ))

        for item in wiring.broken[:5]:
            page = item.split(" -> ")[0]
            report.findings.append(Finding(
                area="functional", severity="error",
                title="Страница ссылается на файл, которого нет",
                detail=f"{item}: на проде это 404 — страница едет без стилей или скрипта",
                file=page,
            ))

        if wiring.unused:
            names = sorted(wiring.unused)
            extra = f" (и ещё {len(names) - 10})" if len(names) > 10 else ""
            report.findings.append(Finding(
                area="functional", severity="warning",
                title="В разметке есть id, которые никто не использует",
                detail=(
                    "на них не ссылаются ни скрипты, ни CSS, ни подписи/aria: "
                    + ", ".join(names[:10]) + extra
                ),
            ))

        if wiring.orphans:
            report.findings.append(Finding(
                area="functional", severity="info",
                title="Файлы лежат в проекте, но их не грузит ни одна страница",
                detail=", ".join(wiring.orphans[:10]),
            ))

    # ---------------------------------------------------------------------- вход

    def _check_auth(self, report: VerificationReport, idea: Idea | None) -> None:
        """L83: настоящие ли в продукте вход и БД.

        До L83 «аккаунт» продукта-приложения жил в `localStorage`: пароль лежал
        в браузере, данные пропадали вместе с вкладкой, а сервер не знал
        пользователя. Проверка смотрит смысл, а не имена файлов, поэтому годится
        и для каркаса фабрики, и для своего кода продукта.
        """
        from factory.services import app_scaffold

        info = app_scaffold.check_scaffold(self.workdir, idea)
        if not info.applicable:
            return
        report.checks_run.append("auth:scaffold")

        for path in info.plaintext:
            report.findings.append(Finding(
                area="functional", severity="error",
                title="Пароль пользователя хранится открытым текстом",
                detail=(
                    f"{path}: пароль пишется в БД как есть — при первой же утечке "
                    "он окажется в открытом виде у всех. Нужен хеш "
                    "(pbkdf2/bcrypt/argon2) с солью, а не колонка password."
                ),
                file=path,
            ))

        for gap in info.gaps:
            report.findings.append(Finding(
                area="functional", severity="error",
                title="У приложения нет настоящего входа и БД",
                detail=(
                    f"{gap}. Каркас фабрики (L83) кладёт app/db.py, app/auth.py, "
                    "app/auth_routes.py и тест входа — их достаточно подключить."
                ),
                file="",
            ))

    # -------------------------------------------------------------------- оплата

    def _check_payments(self, report: VerificationReport, idea: Idea | None) -> None:
        """L84: настоящая ли в продукте оплата.

        Продукт, который обещает «тарифы» или «подписку», а денег не принимает,
        — это демо. Проверка смотрит смысл (провайдер, создание чекаута, вебхук
        с проверкой подписи, таблицы заказов, тест), а не имена файлов.
        """
        from factory.services import product_payments

        info = product_payments.check_payments(self.workdir, idea)
        if not info.applicable:
            return
        report.checks_run.append("payments:scaffold")

        for path in info.card_data:
            report.findings.append(Finding(
                area="functional", severity="error",
                title="Карта плательщика проходит через продукт",
                detail=(
                    f"{path}: в продукте есть поля PAN/CVC — это PCI DSS, а не "
                    "оплата. Карту должен принимать провайдер (Stripe Checkout), "
                    "а продукт — получать только подписанный вебхук."
                ),
                file=path,
            ))

        for gap in info.gaps:
            report.findings.append(Finding(
                area="functional", severity="error",
                title="У продукта нет настоящей оплаты",
                detail=(
                    f"{gap}. Каркас фабрики (L84) кладёт app/payments.py, "
                    "app/payment_routes.py и тест оплаты — их достаточно подключить."
                ),
                file="",
            ))

    # ------------------------------------------------------------------ мобильный

    def _check_mobile(self, report: VerificationReport) -> None:
        """L85: читается ли продукт на телефоне.

        Страница без `meta viewport`, вёрстка без медиа-правил и фиксированная
        ширина шире телефона — это продукт, который открывают «лупой»: ссылку
        кинули в мессенджер, человек увидел уменьшенный десктоп и закрыл. Поле
        ввода со шрифтом меньше 16 px — предупреждение: iOS зумит на нём
        страницу, но продукт при этом работает.
        """
        from factory.services import mobile_layout

        info = mobile_layout.check_mobile(self.workdir)
        if not info.applicable:
            return
        report.checks_run.append("mobile:layout")

        for page in info.no_viewport:
            report.findings.append(Finding(
                area="functional", severity="error",
                title="Страница открывается на телефоне как десктоп",
                detail=(
                    f"{page}: нет `<meta name=\"viewport\" "
                    "content=\"width=device-width, initial-scale=1\">` — браузер "
                    "показывает уменьшенный десктоп вместо страницы под палец. "
                    "Каркас фабрики (L85) вставляет мета-тег и подключает mobile.css."
                ),
                file=page,
            ))

        if not info.has_media:
            report.findings.append(Finding(
                area="functional", severity="error",
                title="В вёрстке нет мобильных правил",
                detail=(
                    "ни одного `@media (max-width: …)` в стилях продукта: на узком "
                    "экране остаётся десктопная раскладка. Нужны хотя бы правила "
                    "на 768 и 480 px (один столбец, переносы, цели касания 44 px)."
                ),
                file=info.styles[0] if info.styles else "",
            ))

        for item in info.fixed_widths:
            report.findings.append(Finding(
                area="functional", severity="error",
                title="Фиксированная ширина ломает узкий экран",
                detail=(
                    f"{item}: на 390 px это горизонтальная прокрутка. Нужен "
                    "`max-width: 100%` или переопределение в `@media`."
                ),
                file=item.split(":", 1)[0],
            ))

        for item in info.input_zoom:
            report.findings.append(Finding(
                area="functional", severity="warning",
                title="Поле ввода зумит страницу на iOS",
                detail=(
                    f"{item}: шрифт меньше 16 px — iOS Safari зумит страницу при "
                    "фокусе на поле. Нужен `font-size: 16px` (или больше)."
                ),
                file=item.split(":", 1)[0],
            ))

    # ------------------------------------------------------------------ functional

    def _check_functional(
        self,
        report: VerificationReport,
        task_graph: TaskGraph | None,
        project_state: ProjectState | None,
        kind: str = LANDING,
    ) -> None:
        # 1. CI-прогон. Различаем три исхода, иначе пустой лог превращается в
        # ложный critical (наблюдалось: detail="\n" при rc=5):
        #   * rc=0            -> тесты прошли;
        #   * rc=5 / no tests -> тестов нет, это НЕ провал (info);
        #   * rc=-1           -> раннер недоступен/таймаут (warning, не critical:
        #                        отсутствие pytest в проекте не вина кода);
        #   * иное            -> реальные падения (critical).
        rc, log = self._run_tests()
        report.checks_run.append("pytest")
        # Предупреждения (SQLAlchemy `utcnow` deprecated и т.п.) — шум: в
        # real-11 они занимали весь хвост лога, и в находке «CI-тесты падают»
        # не было видно ни одной строки FAILED.
        log = strip_warning_noise(log)
        report.test_log = log[-2000:]
        no_tests = rc == 5 or "no tests ran" in log.lower() or "no tests collected" in log.lower()
        runner_missing = rc == -1
        if runner_missing:
            report.findings.append(Finding(
                area="functional", severity="warning",
                title="CI-раннер недоступен",
                detail=(log or "pytest не запустился")[-500:],
            ))
        elif rc != 0 and not no_tests:
            if self._confirm_flaky_ci(rc) is not None:
                # L35: тот же код, другой вердикт -> плавающие тесты.
                report.checks_run.append("pytest:flaky")
                report.findings.append(Finding(
                    area="functional", severity="warning",
                    title="CI нестабилен (плавающие тесты)",
                    detail=(
                        "первый прогон красный, повторный зелёный на том же коде: "
                        "тесты зависят от порядка запуска или от остаточного "
                        "состояния в рабочем каталоге — это не регрессия задачи\n"
                        + (log_detail(log, 800) or "<пустой лог>")
                    ),
                ))
            else:
                # L36: в находку идут строки исключений и FAILED — по хвосту
                # лога причина падения не восстанавливалась.
                report.findings.append(Finding(
                    area="functional", severity="critical",
                    title="CI-тесты падают",
                    detail=(log_detail(log, 1500) or "<пустой лог>"),
                ))
        elif no_tests:
            if kind == MOBILE:
                # L49: у мобильного приложения тесты — jest-файлы. Прогнать их
                # без node_modules нельзя (установка пакетов в CI запрещена),
                # поэтому «тестов нет» и «тесты не запускались» — разные вещи.
                if self._mobile_tests_present():
                    report.findings.append(Finding(
                        area="functional", severity="info",
                        title="JS-тесты не прогонялись",
                        detail=(
                            "jest-тесты в проекте есть, но node_modules не "
                            "установлены — прогон возможен только там, где "
                            "зависимости стоят (`npm ci && npm test`)"
                        ),
                    ))
                else:
                    report.findings.append(Finding(
                        area="functional", severity="error",
                        title="У мобильного приложения нет автотестов",
                        detail=(
                            "идея определена как мобильное приложение, но в "
                            "репозитории нет ни одного jest-теста. Нужны "
                            "`__tests__/*.test.tsx` на @testing-library/"
                            "react-native: рендер экрана, нажатие по testID, "
                            "проверка результата."
                        ),
                    ))
            elif kind == APP:
                # L48: «приложение без тестов» — не придирка, а непроверяемый
                # продукт: 149 тестов real-11 и есть та планка качества, ниже
                # которой приложение фабрики не выпускается.
                report.findings.append(Finding(
                    area="functional", severity="error",
                    title="У приложения нет автотестов",
                    detail=(
                        "идея определена как приложение (backend/API/БД/интеграции), "
                        "но CI не нашёл ни одного теста: поведение ничем не "
                        "подтверждено. Нужны tests/test_*.py на роуты и границы "
                        "(201/400/401/404/409), данные в tmp_path и честный отказ "
                        "внешних сервисов без ключей."
                    ),
                ))
            else:
                report.findings.append(Finding(
                    area="functional", severity="info",
                    title="Тесты не обнаружены",
                    detail="CI не нашёл тестов — проверка по acceptance criteria",
                ))

        # 1b. Definition of Done проекта: код обязан компилироваться и не иметь
        # неопределённых имён. Это объективные проверки, не зависящие от LLM-спеки.
        self._check_project_dod(report)

        # 2. Статусы задач и acceptance criteria
        if project_state:
            for tid, run in project_state.tasks.items():
                if run.status != "done":
                    report.findings.append(Finding(
                        area="functional", severity="error", task_id=tid,
                        title=f"Задача {tid} не завершена", detail=f"status={run.status}",
                    ))
        if task_graph:
            runs = project_state.tasks if project_state else {}
            for task in task_graph.tasks:
                report.checks_run.append(f"acceptance:{task.task_id}")
                missing = self._missing_acceptance(task.acceptance_criteria)
                for crit in missing:
                    report.findings.append(Finding(
                        area="functional", severity="error", task_id=task.task_id,
                        title="Критерий приёмки не выполнен", detail=crit,
                    ))
                # machine-checkable test_spec задачи — единственная проверка,
                # которая реально подтверждает, что задача сделана (npm run build,
                # grep по файлу и т.п.). Без неё верификатор судит React-проект
                # по pytest и выдаёт ложные error.
                self._check_task_test_spec(report, task, runs.get(task.task_id))

    def _confirm_flaky_ci(self, rc: int) -> tuple[int, str] | None:
        """Перепроверить красный CI один раз (L35).

        Живой прогон real-11: `salon.db` в рабочем каталоге переживал прогоны, и
        один и тот же код давал то «49 passed», то шесть падений `test_analytics`
        (`no such table: appointments`). Фабрика считала это регрессией задачи и
        жгла задачи-фиксы CI впустую. Повторный зелёный прогон на том же коде —
        плавающие тесты: находка остаётся, но помечается предупреждением.
        """
        if rc in (0, 5, -1):
            return None
        rc2, log2 = self._run_tests()
        if rc2 == 0:
            logger.warning("CI верификатора плавает: красный -> зелёный (%s)", log2[-200:])
            return rc2, log2
        return None

    def _mobile_tests_present(self) -> bool:
        """Есть ли в репозитории jest-тесты (без запуска, только файлы)."""
        skip = {".git", "node_modules", "dist", "build", ".expo", "coverage"}
        try:
            for path in self.workdir.rglob("*"):
                if not path.is_file():
                    continue
                name = path.name.lower()
                if path.suffix.lower() not in (".tsx", ".ts", ".jsx", ".js"):
                    continue
                if not (".test." in name or ".spec." in name or name.startswith("test_")):
                    continue
                if any(part in skip for part in path.parts):
                    continue
                return True
        except OSError:
            return False
        return False

    def _check_project_dod(self, report: VerificationReport) -> None:
        """DoD проекта: синтаксис .py/.js, «жёсткий» линт (ruff), манифесты.

        Пропуск, а не провал, если проверка неприменима (нет .py/JS) или упала по
        причинам окружения (нет ruff, нет node_modules, нет зависимости).
        """
        failed: set[str] = set()
        for kind in ("syntax", "ruff", "deps", "js_syntax", "npm_deps", "npm"):
            if kind == "ruff" and "syntax" in failed:
                # Синтаксическая поломка уже названа: ruff сообщает о ней же
                # (`invalid-syntax`), второго критического вывода не нужно.
                continue
            if kind == "npm" and ("js_syntax" in failed or "npm_deps" in failed):
                # Сломанный синтаксис или необъявленные пакеты: прогон jest дал бы
                # тот же провал второй раз (и без node_modules не запустился бы).
                continue
            if kind not in detect_checks(self.workdir):
                continue
            res = run_project_checks(self.workdir, kinds=[kind])
            report.checks_run.append(f"dod:{kind}")
            if res.ok or res.env_issue:
                continue
            failed.add(kind)
            report.findings.append(Finding(
                area="functional", severity="critical",
                title=f"DoD проекта нарушен: {kind}",
                detail=f"{res.command}\n{res.detail[-1200:]}",
            ))

    # Заголовки находок внешних проверок: провал должен читаться без контекста.
    _EXTERNAL_TITLES = {
        NPM_CI: "Зависимости не ставятся с нуля (`npm ci`)",
        DOCKER_BUILD: "`Dockerfile` не собирается (`docker build`)",
        IDEMPOTENT_INIT: "Инициализация схемы не идемпотентна: второй запуск падает",
        PLAYWRIGHT_PAGE: "Стартовая страница падает в браузере",
    }

    def _check_external(self, report: VerificationReport) -> None:
        """L53: живые внешние прогоны — то, чего не видит статический проектный CI.

        `npm ci` (зависимости ставятся с нуля), `docker build` (образ едет на
        хостинг), двойной запуск инициализации схемы (рестарт не ломает продукт)
        и открытие стартовой страницы в браузере (белый экран и `TypeError` в
        консоли). Проверка, у которой нет инструмента или повода, честно
        помечается `не запускалась` и находки не даёт: отсутствие докера или
        оффлайн — это окружение, а не дефект сгенерированного кода.
        """
        if not self.external_checks:
            return
        for res in run_external_checks(self.workdir):
            if res.name == PLAYWRIGHT_PAGE and res.required and not res.ran:
                # L80: у веб-продукта стартовая страница есть, а браузер не
                # поднялся. Раньше это тихо помечалось `:skipped` — и продукт
                # с мёртвой кнопкой уезжал в свет с вердиктом passed.
                report.checks_run.append(f"external:{res.name}:not-run")
                report.findings.append(Finding(
                    area="functional", severity="warning",
                    title="Браузерная проверка не выполнялась",
                    detail=(
                        "стартовая страница продукта есть, но браузер не "
                        "запустился: белый экран, `TypeError` в консоли и "
                        "мёртвые кнопки остались непроверенными\n"
                        + log_detail(res.detail or "", 600)
                    ),
                ))
                continue
            report.checks_run.append(f"external:{res.name}" + ("" if res.ran else ":skipped"))
            if not res.ran or res.ok:
                continue
            title = self._EXTERNAL_TITLES.get(
                res.name, f"Внешняя проверка не прошла: {res.name}",
            )
            report.findings.append(Finding(
                area="functional", severity="error",
                title=title,
                detail=f"{res.command}\n{log_detail(res.detail, 1200)}",
            ))

    # ------------------------------------------------------------------ browser

    def _check_browser(
        self,
        report: VerificationReport,
        browser_report: BrowserReport | None = None,
    ) -> None:
        """L94: находки браузерного цикла — с адресом, а не «что-то не так».

        `external:playwright_page` (L53) говорит только «белый экран и
        `TypeError`». Здесь приходит измерение: какая доля пикселей разошлась
        с эталоном, на каком экране и в какой полосе. Находки уже
        сформулированы сервисом (`services.browser_verify`), поэтому
        `autofix` превращает их в задачи-фиксы без переписывания.

        `skipped` и `error` — не зелёный: о них честно пишем находкой. Но
        блокировать деплой из-за отсутствия браузера в окружении нельзя —
        это окружение, а не дефект сгенерированного кода.
        """
        if browser_report is None:
            return
        report.browser_report = browser_report.model_dump()
        if not browser_report.has_verdict():
            report.checks_run.append(f"browser:screenshot:{browser_report.verdict}")
            report.findings.append(Finding(
                area="design",
                severity="warning",
                title=(
                    "Браузерная приёмка не состоялась"
                    if browser_report.verdict == "error"
                    else "Браузерная приёмка пропущена"
                ),
                detail=(browser_report.reason or f"verdict={browser_report.verdict}")[:1000],
            ))
            return
        report.checks_run.append("browser:screenshot")
        for diff in browser_report.diffs:
            report.checks_run.append(f"browser:diff:{diff.viewport}")
        for issue in browser_report.issues:
            detail = issue.detail
            if issue.viewport and issue.viewport not in issue.title:
                detail = f"экран {issue.viewport}: {detail}"
            report.findings.append(Finding(
                area=issue.area,
                severity=issue.severity,
                title=issue.title,
                detail=detail[:4000],
                file=issue.file,
            ))

    def _check_task_test_spec(
        self, report: VerificationReport, task, run: object | None = None,
    ) -> None:
        """Прогнать test_spec задачи как shell-команду в workdir проекта.

        test_spec — контракт планировщика (раздел 3.1): команда, которая должна
        завершиться с кодом 0. Пустая/заглушечная спека пропускается.
        Проза вместо команды — блокирующий дефект плана: задача не имеет
        машинной проверки, то есть «сделана» ничем не подтверждена.

        Для НЕЗАВЕРШЁННОЙ задачи (pending/failed) спека не запускается: она
        проверяет результат, которого ещё нет, поэтому заведомо красная. Находка
        «Задача T… не завершена» в этом же отчёте уже есть, вторая error —
        дубль (real-11: T9..T12 pending → 8 лишних ошибок и 8 прогонов pytest).
        """
        spec = (task.test_spec or "").strip()
        if not spec or spec.lower() in ("n/a", "none", "-"):
            return
        status = str(getattr(run, "status", "") or "")
        if status and status != "done":
            report.checks_run.append(f"test_spec:{task.task_id}:skipped-not-done")
            return
        problems = spec_problems(spec)
        if problems:
            report.checks_run.append(f"test_spec:{task.task_id}:not-executable")
            report.findings.append(Finding(
                area="functional", severity="error", task_id=task.task_id,
                title="test_spec задачи не исполняемый",
                detail=f"{spec[:300]} :: " + "; ".join(problems),
            ))
            return
        report.checks_run.append(f"test_spec:{task.task_id}")
        rc, log = self._run_shell(spec)
        if rc != 0:
            # Планировщик иногда генерирует grep по ключу JS-объекта без кавычек
            # (primary-hover: '#1D4ED8'), хотя в конфиге ключ в кавычках
            # ('primary-hover': '#1D4ED8'). Это дефект спеки, а не кода —
            # повторяем с regex, допускающим опциональные кавычки.
            relaxed = self._relax_grep_quotes(spec)
            if relaxed != spec:
                rc2, log2 = self._run_shell(relaxed)
                if rc2 == 0:
                    report.checks_run.append(f"test_spec:{task.task_id}:relaxed")
                    return
                log = f"{log}\n[relaxed] {log2}"
            design = relax_design_literals(spec)
            if design != spec:
                rc3, log3 = self._run_shell(design)
                if rc3 == 0:
                    report.checks_run.append(f"test_spec:{task.task_id}:design-tokens")
                    return
                log = f"{log}\n[design] {log3}"
        if rc == 0:
            return
        if rc == -1:
            report.findings.append(Finding(
                area="functional", severity="warning", task_id=task.task_id,
                title="test_spec не запустился", detail=f"{spec[:200]} :: {log[-300:]}",
            ))
            return
        # test_spec — машинный контракт задачи (раздел 3.1). Исполнитель теперь
        # тоже валит задачу на красной спеке, поэтому провал здесь означает
        # регрессию или подменённую спеку: это блокирующая ошибка, а не заметка.
        report.findings.append(Finding(
            area="functional", severity="error", task_id=task.task_id,
            title="test_spec задачи не проходит", detail=f"{spec[:200]} :: {log[-500:]}",
        ))

    @staticmethod
    def _relax_grep_quotes(spec: str) -> str:
        """Смягчить типовые дефекты сгенерированных test_spec.

        1. `grep -q "key: 'value'"` -> regex с опциональными кавычками вокруг
           ключа JS-объекта (`'primary-hover': '#1D4ED8'`).
        2. `dist/assets/index.css` -> glob `dist/assets/index*.css`, т.к. Vite
           добавляет хеш к имени файла. Внутри `node -e` glob не раскрывается,
           поэтому подставляем `fs.readdirSync(...).find(...)`.
        3. `psql $DATABASE_URL` без переменной в окружении -> подставляем URL
           из `.env`/`.env.example` проекта.
        Меняем только простые паттерны, чтобы не сломать осмысленные спеки.
        """
        import re as _re

        def _fix(m: _re.Match[str]) -> str:
            key, val = m.group(1), m.group(2)
            if not _re.fullmatch(r"[A-Za-z0-9_-]+", key):
                return m.group(0)
            return f"grep -Eq \"['\\\"]?{key}['\\\"]?: *'{val}'\""

        relaxed = _re.sub(r"grep -q \"([A-Za-z0-9_-]+): '([^']*)'\"", _fix, spec)

        # Хешированные имена ассетов Vite: index.css -> index*.css
        def _fix_asset(m: _re.Match[str]) -> str:
            stem, ext = m.group(1), m.group(2)
            return (
                f"fs.readdirSync('dist/assets').find(n=>n.startsWith('{stem}')"
                f"&&n.endsWith('.{ext}'))"
            )

        relaxed = _re.sub(
            r"fs\.readFileSync\('dist/assets/([A-Za-z0-9_-]+)\.(css|js)'",
            lambda m: f"fs.readFileSync('dist/assets/'+{_fix_asset(m)}",
            relaxed,
        )
        relaxed = _re.sub(
            r"dist/assets/([A-Za-z0-9_-]+)\.(css|js)",
            r"dist/assets/\1*.\2",
            relaxed,
        )

        # psql $DATABASE_URL без переменной — подставляем URL из .env.
        if "psql $DATABASE_URL" in relaxed:
            relaxed = relaxed.replace(
                "psql $DATABASE_URL",
                "psql \"$(grep -m1 '^DATABASE_URL=' .env .env.example 2>/dev/null "
                "| head -1 | cut -d= -f2-)\"",
            )

        # Кириллица в PDF (Type1/Helvetica) не кодируется — pdftotext вернёт
        # мусор. Проверяем транслит-маркер вместо русского текста.
        relaxed = relaxed.replace(
            "grep -q 'Отчет о комплаенсе'",
            "grep -qi 'komplaense'",
        )
        return relaxed

    def _run_shell(self, command: str) -> tuple[int, str]:
        """Выполнить shell-команду в workdir (test_spec может содержать &&, |)."""
        command = harden_test_spec(command)
        try:
            r = subprocess.run(
                command, cwd=self.workdir, shell=True, env=shell_env(),
                capture_output=True, text=True, timeout=600,
            )
            return r.returncode, (r.stdout + r.stderr)[-4000:]
        except subprocess.TimeoutExpired as exc:
            return -1, f"test_spec timeout: {exc}"
        except OSError as exc:
            return -1, f"test_spec недоступен: {exc}"

    def _run_tests(self, command: str = "") -> tuple[int, str]:
        """CI-прогон. -1 означает «раннер не запустился», а не «тесты упали».

        Отдельно ловим отсутствие pytest как модуля: интерпретатор есть, но
        пакета нет — это тоже «тестов не запускали», а не провал кода.
        """
        args = shlex.split(command) if command else [sys.executable, "-m", "pytest", "-q"]
        if args and args[0] in ("python", "python3"):
            args[0] = sys.executable  # на macOS/venv `python` может отсутствовать
        try:
            r = subprocess.run(
                args, cwd=self.workdir, env=shell_env(),
                capture_output=True, text=True, timeout=600,
            )
        except subprocess.TimeoutExpired as exc:
            return -1, f"test timeout: {exc}"
        except (FileNotFoundError, OSError) as exc:
            return -1, f"runner недоступен: {exc}"
        out = r.stdout + r.stderr
        if r.returncode != 0 and "No module named pytest" in out:
            return 5, strip_warning_noise(out)[-4000:]  # трактуем как «тестов нет»
        # Шум предупреждений режем ДО обрезки: иначе заголовок секции
        # `warnings summary` срезается и фильтр перестаёт её опознавать
        # (живой прогон real-11, L34).
        return r.returncode, strip_warning_noise(out)[-4000:]

    def _missing_acceptance(self, criteria: list[str]) -> list[str]:
        """Эвристическая проверка критериев: файл существует / строка в файле."""
        missing: list[str] = []
        for crit in criteria:
            m = re.search(r"файл\s+([\w./-]+)\s+существует", crit, re.IGNORECASE)
            if m and not (self.workdir / m.group(1)).exists():
                missing.append(crit)
                continue
            m = re.search(r"содержит\s+['\"](.+?)['\"]", crit, re.IGNORECASE)
            if m:
                needle = m.group(1)
                if not self._grep(needle):
                    missing.append(crit)
        return missing

    # Каталоги, которые не являются реализацией проекта: их содержимое не
    # должно «подтверждать» критерий (node_modules содержит любую строку).
    _SKIP_DIRS = {"node_modules", ".git", "dist", "build", ".venv", "venv", "__pycache__"}

    def _grep(self, needle: str) -> bool:
        """Регистронезависимый поиск подстроки в файлах реализации.

        Критерии макета на русском ('Сканировать'), а в коде регистр может
        отличаться — сравнение через casefold. Служебные каталоги пропускаются.
        """
        if not needle:
            return False
        target = needle.casefold()
        for p in self.workdir.rglob("*"):
            if not p.is_file() or p.suffix not in (
                ".html", ".css", ".js", ".jsx", ".ts", ".tsx", ".py", ".md", ".json",
            ):
                continue
            if self._SKIP_DIRS & set(p.parts):
                continue
            try:
                if target in p.read_text(encoding="utf-8", errors="ignore").casefold():
                    return True
            except OSError:
                continue
        return False

    # ------------------------------------------------------------------ design

    def _check_design(
        self,
        report: VerificationReport,
        design: DesignSpec | None,
        design_contract: DceReport | None = None,
    ) -> None:
        """Соответствие макету.

        Приоритет у детерминированных гейтов DCE (contrast/spacing/a11y/
        overflow/states/visual-diff): если приёмка состоялась, вердикт и
        `design_conformance_pct` берутся из неё, а grep-критерии макета
        остаются справочными (`info`) — они не блокируют и не подменяют судью.
        Без приёмки работает прежняя эвристика (`error`), чтобы проект без
        установленного dce не оставался вовсе без проверки дизайна.
        """
        if design is None:
            report.findings.append(Finding(
                area="design", severity="warning",
                title="Макет отсутствует", detail="Проект разработан без дизайн-этапа",
            ))
            return
        if design_contract is not None and design_contract.has_verdict():
            self._check_design_contract(report, design_contract)
            self._check_design_criteria(report, design, severity="info")
            return
        if design_contract is not None:
            # skipped/error: вердикта об интерфейсе нет. Это не зелёный, но и не
            # вина кода — предупреждаем и судим по критериям макета.
            report.findings.append(Finding(
                area="design", severity="warning",
                title="Приёмка макета не состоялась",
                detail=(design_contract.reason or f"verdict={design_contract.verdict}")[:1000],
            ))
        self._check_design_criteria(report, design, severity="error")

    def _check_design_contract(self, report: VerificationReport, contract: DceReport) -> None:
        """Вердикт гейтов DCE: `fail`/`error` блокируют, дефекты — с pointer'ами."""
        report.checks_run.append("design:contract")
        report.design_contract = contract.model_dump()
        report.design_conformance_pct = contract.conformance_pct()
        if contract.verdict == "pass" and not contract.blocking_gates():
            return
        for gate in contract.blocking_gates():
            where = f" [{gate.screen}]" if gate.screen else ""
            if not gate.defects:
                report.findings.append(Finding(
                    area="design", severity="error",
                    title=f"Гейт {gate.gate}: {gate.status}{where}",
                    detail=(
                        "проверка не состоялась (нет измерения, эталона или правила)"
                        if gate.status == "error" else "нарушение контракта"
                    ),
                ))
                continue
            for defect in gate.defects[:5]:
                pointer = f"{gate.screen}{defect.pointer}" if gate.screen else defect.pointer
                report.findings.append(Finding(
                    area="design", severity="error",
                    title=f"Гейт {gate.gate}: {(defect.message or gate.status)[:120]}",
                    detail=f"{pointer} — {defect.message}"[:1000],
                ))

    def _check_design_criteria(
        self, report: VerificationReport, design: DesignSpec, severity: str = "error"
    ) -> None:
        """Критерии соответствия макету, объявленные Design-агентом.

        Эвристика по файлам (grep тегов/цветов/литералов). Когда есть вердикт
        гейтов DCE, это только справка: `design_conformance_pct` не меняется.
        """
        report.checks_run.append("design:conformance")
        criteria = design.conformance_criteria or []
        if not criteria:
            if severity == "error":
                report.design_conformance_pct = 100.0
            return
        passed = 0
        for crit in criteria:
            ok = self._check_design_criterion(crit, design)
            if ok:
                passed += 1
            else:
                report.findings.append(Finding(
                    area="design", severity=severity,
                    title="Несоответствие макету", detail=crit,
                ))
        if severity == "error":
            report.design_conformance_pct = round(passed / len(criteria) * 100.0, 1)

    def _check_design_criterion(self, crit: str, design: DesignSpec) -> bool:
        """Проверка критерия соответствия макету по файлам реализации.

        ВАЖНО: критерии на русском, и приведение к lower() ломало поиск
        ('Сканировать' в файле vs 'сканировать' в needle) — отсюда были ложные
        design-error. Поэтому регистронезависимый поиск делает сам _grep,
        а здесь мы работаем с исходной строкой.
        """
        # «наличие <form>» / «присутствует <h1>» -> ищем тег в HTML
        m = re.search(r"<([a-z0-9]+)", crit, re.IGNORECASE)
        if m:
            return self._grep(f"<{m.group(1)}")
        # «заголовок h1 присутствует» / «есть h2» -> ищем тег без угловых скобок
        m = re.search(r"\b(h[1-6])\b", crit, re.IGNORECASE)
        if m:
            return self._grep(f"<{m.group(1)}")
        # «цвет primary = #2563EB» -> токен должен быть в CSS/HTML
        m = re.search(r"([#][0-9a-f]{3,8})", crit, re.IGNORECASE)
        if m:
            return self._grep(m.group(1))
        # «токен primary» -> значение токена присутствует
        for token in design.tokens:
            if token.name.lower() in crit.lower():
                return self._grep(token.value)
        # «наличие кнопки с текстом 'Сканировать'» -> ищем литерал в кавычках
        for quoted in re.findall(r"['\"«]([^'\"»]{3,})['\"»]", crit):
            if self._grep(quoted):
                return True
        # «радиус карточек = 12px» / «шрифт base = Inter» -> значение после '='
        m = re.search(r"=\s*([^\s,;]+)", crit)
        if m and self._grep(m.group(1)):
            return True
        # иначе — ищем ключевые слова критерия в файлах
        words = [w for w in re.findall(r"[A-Za-zА-Яа-я0-9]{4,}", crit)][:3]
        return all(self._grep(w) for w in words) if words else True

    # ------------------------------------------------------------------ spec

    def _check_spec(
        self,
        report: VerificationReport,
        idea: Idea | None,
        task_graph: TaskGraph | None,
    ) -> None:
        if idea is None or task_graph is None:
            return
        self._check_coverage(report, idea, task_graph)
        report.checks_run.append("spec:audit")
        prompt = (
            f"Ты — независимый аудитор. Идея: {idea.title} — {idea.description}\n"
            f"План: {task_graph.architecture_summary}\n"
            f"Задачи: {', '.join(t.title for t in task_graph.tasks)}\n"
            "Соответствует ли реализация исходной идее? Верни JSON "
            "{matches_idea: bool, gaps: [str]}."
        )
        try:
            audit = self.llm.complete_json(
                prompt, schema=SpecAudit, provider=self.verifier_provider, temperature=0.1
            )
        except StructuredOutputError as exc:
            logger.warning("Аудит соответствия идее не выполнен: %s", exc)
            return
        if not audit.matches_idea:
            for gap in audit.gaps[:5]:
                report.findings.append(Finding(
                    area="spec", severity="error", title="Пробел относительно идеи", detail=gap,
                ))

    def _check_contracts(
        self,
        report: VerificationReport,
        task_graph: TaskGraph | None,
        project_state: ProjectState | None = None,
    ) -> None:
        """Файлы из TaskGraph.contracts обязаны существовать в проекте (fail-closed).

        Контракт — обещание плана: «app/db.py: get_session()». Если к приёмке
        файла нет, задачи не договорились и продукт собран не по плану.

        Исключение (L34): файл, который объявлен в spec незавершённой задачи
        (`pending`/`failed`), не считается ОТДЕЛЬНОЙ находкой — про эту задачу
        уже есть находка «Задача Tn не завершена». Иначе одно и то же
        состояние отчитывается дважды и порождает лишние задачи-фиксы
        (живой real-11: 5 контрактных находок = 5 test_spec незавершённых задач).
        """
        if task_graph is None:
            return
        report.checks_run.append("spec:contracts")
        runs = project_state.tasks if project_state else {}
        for path in missing_contract_files(task_graph, self.workdir)[:5]:
            if _owned_by_unfinished(task_graph, runs, path):
                report.checks_run.append(f"spec:contracts:{path}:skipped-not-done")
                continue
            report.findings.append(Finding(
                area="spec",
                severity="error",
                title="Контракт плана не реализован",
                detail=f"файл {path} объявлен в TaskGraph.contracts, но его нет в проекте",
                file=path,
            ))

    def _check_coverage(
        self,
        report: VerificationReport,
        idea: Idea,
        task_graph: TaskGraph,
    ) -> None:
        """Детерминированно: каждая функция идеи закрыта задачей плана (fail-closed).

        Мнение LLM-аудитора субъективно; здесь простая сверка текста задач с
        `Idea.core_features`. Непокрытая функция — блокирующая находка: продукт
        без заявленной функции нельзя считать готовым.
        """
        report.checks_run.append("spec:coverage")
        for feature in uncovered_features(idea, task_graph)[:5]:
            report.findings.append(Finding(
                area="spec",
                severity="error",
                title="Функция идеи не покрыта планом",
                detail=f"ни одна задача плана не реализует: {feature}",
            ))
