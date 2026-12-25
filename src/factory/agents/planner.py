"""Planning Council (раздел 3).

Три роли: архитектор (пишет), критик (ищет дыры), финализатор (собирает).
Совет должен прийти к консенсусу за 2-3 раунда; иначе — эскалация владельцу.
"""

from __future__ import annotations

import logging
import re

from factory.agents.base import Agent
from factory.domain.design import DesignSpec
from factory.domain.idea import Idea
from factory.domain.task import TaskGraph
from factory.llm import LLMClient
from factory.services import (
    app_scaffold,
    infra_provision,
    mobile_layout,
    product_payments,
)
from factory.services.plan_contracts import contract_feedback, repair_dependencies
from factory.services.plan_coverage import coverage_feedback, uncovered_features
from factory.services.product_kind import ProductKind, classify, is_app, is_mobile
from factory.services.test_spec import ALLOWED_COMMANDS, spec_problems

logger = logging.getLogger("factory.agents.planner")


class PlanningCouncil:
    """Коллегиальный планировщик: роль каждого можно закрепить за провайдером."""

    def __init__(self, llm: LLMClient, max_rounds: int = 3, provider: str | None = None):
        self.llm = llm
        self.max_rounds = max_rounds
        # Роль-специфичный провайдер (например, reasoning-модель для плана).
        self.provider = provider or None

    def plan(self, idea: Idea, design: DesignSpec | None = None) -> tuple[TaskGraph | None, str]:
        """Вернуть (TaskGraph, комментарий). Если консенсус не достигнут — escalation.

        Возвращает (None, причина_эскалации), если совет не сошёлся за max_rounds.
        Если передан макет (design), план обязан ссылаться на его токены и
        включать задачи реализации дизайна (раздел 3.2).
        """
        architecture_agent = Agent(self.llm)
        architecture_agent.name = "architect"
        critic_agent = Agent(self.llm)
        critic_agent.name = "critic"
        finalizer_agent = Agent(self.llm)
        finalizer_agent.name = "finalizer"

        current: TaskGraph | None = None
        critic_feedback = ""
        # Лучший черновик за раунды: правка критики иногда «улучшает» план до
        # состояния, где половина функций идеи потеряна (real-10: раунд 1 покрывал
        # 4 из 5 функций, раунд 3 — ни одной). Худший раунд не должен затирать лучший.
        best: TaskGraph | None = None
        best_rank: tuple[int, ...] | None = None

        for rnd in range(1, self.max_rounds + 1):
            # 1. Архитектор пишет план (первая итерация) или правит с учётом критики
            prompt = self._architect_prompt(idea, current, critic_feedback, design)
            try:
                draft = self.llm.complete_json(
                    prompt, schema=TaskGraph, provider=self.provider, temperature=0.1,
                )
                draft.project_id = idea.idea_id  # проект наследует id идеи
                # Забытые depends_on достраиваем сами: файл создаёт та задача,
                # что упомянула его первой, — это факт плана, а не мнение LLM.
                draft, repaired = repair_dependencies(draft)
                if repaired:
                    logger.info(
                        "Раунд %d: достроены зависимости по контрактам: %.200s",
                        rnd, "; ".join(repaired),
                    )
                errors = draft.validate_dependencies()
            except Exception as exc:  # noqa: BLE001
                logger.warning("Раунд %d: архитектор не дал валидный план: %s", rnd, exc)
                if best is not None:
                    break  # уже есть черновик лучше — не теряем его из-за сбоя раунда
                return None, f"архитектор не дал валидный план: {exc}"

            if errors:
                logger.warning("Раунд %d: граф зависимостей невалиден: %s", rnd, errors)
                critic_feedback = "; ".join(errors)
                continue

            # Детерминированная оценка черновика: непокрытые функции идеи и
            # порванные контракты. Меньше — лучше; при равенстве берём свежий.
            rank = self._blocker_rank(idea, draft)
            if best_rank is None or rank <= best_rank:
                best, best_rank = draft, rank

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
        # НО только когда детерминированные гейты чисты: план закрывает все функции
        # идеи и не рвёт контракты между задачами.
        # В живом прогоне real-8 эти замечания тонули в тексте критика: план из 13
        # задач не покрывал НИ ОДНОЙ из 6 функций идеи (архитектор расписал каркас
        # самой фабрики — TaskGraph/Scheduler/Executor/TestRunner/CLI), и пайплайн
        # всё равно ушёл в исполнение. Теперь такой план — эскалация.
        draft = best if best is not None else current
        if draft is not None:
            blockers = self._hard_blockers(idea, draft)
            if blockers:
                logger.warning(
                    "Раунд %d: план не прошёл детерминированные гейты: %.300s",
                    self.max_rounds, blockers,
                )
                return None, (
                    f"совет не выдал план, покрывающий продукт, за {self.max_rounds} раунда. "
                    "Нужно ПЕРЕПИСАТЬ план под продукт идеи: задачи про сам продукт "
                    "(его экраны/API/модули), а не про каркас фабрики "
                    "(TaskGraph, Scheduler, Executor, TestRunner, оркестратор, CLI — "
                    "это инфраструктура фабрики). Замечания:\n" + blockers
                )
            final = self._finalize(finalizer_agent, idea, draft)
            return final, f"условный консенсус после {self.max_rounds} раундов критики"

        return None, (
            f"совет не достиг консенсуса за {self.max_rounds} раундов"
            " — эскалация владельцу"
        )

    # ------------------------------------------------------------------

    def _architect_prompt(
        self,
        idea: Idea,
        current: TaskGraph | None,
        feedback: str,
        design: DesignSpec | None = None,
    ) -> str:
        # Тип продукта определяется детерминированно (L48): от него зависят и
        # требования к задачам (витрина или приложение), и правила test_spec.
        kind = classify(idea)
        base = (
            f"Идея: {idea.title}\nОписание: {idea.description}\n"
            f"Целевой рынок: {idea.target_market}\n"
            f"Оценка: effort={idea.effort_estimate_days}д, competition={idea.competition_score}\n"
            "Составь граф задач (JSON TaskGraph). Жёсткие требования:\n"
            " - ЗАДАЧИ РЕАЛИЗУЮТ ПРОДУКТ (веб-приложение/страницы/API продукта), "
            "а НЕ инфраструктуру фабрики. Запрещены задачи про Pydantic-модели Task/"
            "TaskGraph, оркестратор, LLM-клиент, Budget Router и HTTP API самой фабрики;\n"
            " - ЗАПРЕЩЁН каркас управления задачами (модели TaskGraph, планировщик-"
            "Scheduler, исполнитель-Executor, TestRunner, оркестратор конвейера, "
            "CLI-раннер): это внутренности фабрики, а не продукт идеи. Пример: если "
            "идея про голосового ассистента для сервисных команд — задачи про приём "
            "звонков, распознавание речи, сценарии, интеграцию с CRM и биллинг, "
            "а не про запуск задач по графу;\n"
            " - каждая задача 15-60 минут работы; id T1..Tn;\n"
            " - обязателен machine-checkable acceptance criteria и test_spec; test_spec — "
            "РОВНО одна исполняемая shell-команда без описаний и без префикса 'pytest:'. "
            "Примеры: `test -f index.html`, `grep -q '<form' index.html`, "
            "`python -m pytest -q tests/test_app.py`. Если тестов нет — используй "
            "`test -f <файл>` или `grep -q <маркер> <файл>`, но не прозу;\n"
            " - test_spec исполняется в shell: первое слово каждой команды обязано быть "
            f"из списка {', '.join(sorted(ALLOWED_COMMANDS))}. ЗАПРЕЩЕНЫ редиректы "
            "(>, >>), backticks, $(...), установка пакетов (pip/npm install), "
            "rm/mv и любые многострочные команды. Команда только читает и возвращает "
            "код выхода: 0 — проверка прошла;\n"
            " - depends_on формируют DAG без циклов;\n"
            " - assigned_tier: free|paid.\n"
        )
        base += PlanningCouncil.product_kind_block(kind)
        # L72: инфраструктура продукта — часть плана, а не шаг владельца:
        # приложению фабрика сама заводит БД и ключи и отдаёт их переменными
        # окружения, поэтому план обязан опираться на них (с откатом на SQLite).
        base += infra_provision.plan_line(idea)
        # L83: вход и БД — часть продукта, а не запись в браузере. План обязан
        # опираться на таблицы users/sessions и роуты /api/auth/*.
        base += app_scaffold.plan_line(idea)
        # L84: если продукт продаёт — продаёт по-настоящему: Stripe Checkout,
        # подписанный вебхук, таблицы orders/subscriptions.
        base += product_payments.plan_line(idea)
        # L85: продукт открывают с телефона: meta viewport, медиа-запросы, один
        # столбец, цели касания 44 px и поля ввода со шрифтом 16 px.
        base += mobile_layout.plan_line(idea)
        features = list(getattr(idea, "core_features", None) or [])
        if features:
            listed = "\n".join(f"   * {item}" for item in features)
            base += (
                "ФУНКЦИИ ИДЕИ (обязательны к покрытию — каждая должна быть закрыта "
                "хотя бы одной задачей и явно названа в её title/description/"
                "acceptance_criteria):\n" + listed + "\n"
                "Если функция не закрыта задачей — план неполный, продукт выйдет "
                "без неё. Не заменяй функцию общими словами «и прочее».\n"
            )
        base += (
            "КОНТРАКТЫ МЕЖДУ ЗАДАЧАМИ (обязательны, если задач больше одной):\n"
            " - в TaskGraph.contracts перечисли общие вещи ОДИН раз: путь к файлу и "
            "точное имя функции/класса/роута (`app/db.py: get_session() -> Session`, "
            "`POST /api/plans -> 201 {plan_id}`), имена таблиц и полей;\n"
            " - одна и та же сущность называется одинаково во ВСЕХ задачах "
            "(не `tasks` в одной задаче и `task_items` в другой);\n"
            " - если задача проверяет или использует файл, который создаёт другая "
            "задача, то она обязана быть в depends_on у задачи-создателя;\n"
            " - в test_spec путь к файлу пишется ровно так же, как в contracts.\n"
        )
        base += PlanningCouncil.test_spec_rules_block(kind)
        if design is not None:
            tokens = ", ".join(f"{t.name}={t.value}" for t in design.tokens[:12])
            base += (
                "\nУТВЕРЖДЁННЫЙ МАКЕТ (реализация обязана ему соответствовать):\n"
                f" - стиль: {design.style_guide}\n"
                f" - токены: {tokens}\n"
                f" - экраны: {', '.join(s.name for s in design.screens)}\n"
                f" - компоненты: {', '.join(design.components)}\n"
                f" - критерии соответствия: {'; '.join(design.conformance_criteria)}\n"
                "Включи задачи реализации дизайна (у приложения это его UI-экраны: "
                "дашборд, форма записи, страницы) и укажи в acceptance_criteria "
                "проверки соответствия макету (наличие элементов, цвета токенов). "
                "Для backend-задач (API, БД, фоновые задачи) критерии макета не нужны.\n"
            )
        if current:
            base += (
                f"\nПредыдущая версия:\n{current.model_dump_json(indent=2)}\n"
                f"Критика, которую нужно учесть:\n{feedback}\n"
                "ПРАВИЛО ПРАВКИ (обязательно): верни предыдущую версию КАК ЕСТЬ, "
                "исправив ТОЛЬКО перечисленное в критике. Не переписывай план с нуля "
                "и не удаляй задачи, о которых в критике ничего не сказано: удалённая "
                "задача = потерянная функция продукта (за это план заворачивают). "
                "Новые задачи добавляй только под непокрытые функции из критики и "
                "называй функцию в title/description/acceptance_criteria дословно.\n"
            )
        return base

    # ------------------------------------------------------------------
    # Тип продукта: витрина или приложение (L48)
    # ------------------------------------------------------------------

    @staticmethod
    def product_kind_block(kind: ProductKind) -> str:
        """Жёсткие требования к плану по типу продукта (L48).

        До L48 единственным продуктом фабрики был лендинг: промпт требовал
        `index.html`/`style.css`/`app.js`, ограничивал план шестью задачами и не
        знал ни бэкенда, ни тестов поведения, ни манифеста зависимостей. Для
        приложения нужны другие задачи — и они перечислены явно, а не выводятся
        моделью из слова «SaaS».
        """
        if kind.is_mobile:
            return (
                "ТИП ПРОДУКТА: МОБИЛЬНОЕ ПРИЛОЖЕНИЕ (Expo + React Native + "
                "TypeScript + jest). Задачи обязаны создать работающее мобильное "
                "приложение, а не лендинг и не веб-SPA. Определено "
                f"детерминированно: {kind.reason()}.\n"
                " - СТЕК: Expo (managed) + React Native + TypeScript. Не Flutter, "
                "не Kotlin/Swift, не Ionic/Capacitor;\n"
                " - КАРКАС обязателен: `package.json` (скрипты `test`: `jest`, "
                "`start`: `expo start`), `app.json` (Expo: name, slug, version, "
                "orientation, ios.bundleIdentifier, android.package), `App.tsx` "
                "(регистрация навигации), `tsconfig.json` (extends "
                "`expo/tsconfig.base`), `babel.config.js` (`babel-preset-expo`);\n"
                " - ЭКРАНЫ: по файлу на экран в `src/screens/<Name>Screen.tsx`; "
                "навигация — `@react-navigation/native` + `native-stack` (или "
                "bottom-tabs) в `src/navigation/RootNavigator.tsx`;\n"
                " - ДАННЫЕ НА УСТРОЙСТВЕ: слой хранения `src/storage/*.ts` поверх "
                "`@react-native-async-storage/async-storage` (сериализация JSON, "
                "функции-репозитории). Никаких выдуманных серверных URL: продукт "
                "работает офлайн, внешний сервис — только за честным флагом "
                "«нет ключа -> честный отказ»;\n"
                " - КАЖДАЯ ФУНКЦИЯ ИДЕИ — это экран или действие на экране ПЛЮС "
                "тест в `__tests__/<тема>.test.tsx`; интерактивные элементы "
                "обязаны иметь `testID` и текстовые подписи (по ним идут проверки);\n"
                " - МАНИФЕСТ ЗАВИСИМОСТЕЙ: отдельная задача создаёт `package.json` "
                "с ТОЧНЫМИ версиями (`\"react-native\": \"0.76.5\"`): библиотеки в "
                "`dependencies` (expo, react, react-native, @react-navigation/*, "
                "async-storage), инструменты в `devDependencies` (jest, jest-expo, "
                "typescript, @testing-library/react-native, @types/react, "
                "@types/jest). Версии не выдумывай: не знаешь точную версию "
                "пакета — не используй этот пакет;\n"
                " - ТЕСТЫ ОБЯЗАТЕЛЬНЫ: минимум один `__tests__/*.test.tsx` на "
                "`@testing-library/react-native` (рендер экрана, нажатие, "
                "проверка появившегося текста/testID) и jest-конфиг в "
                "`package.json` (`\"jest\": {\"preset\": \"jest-expo\"}`);\n"
                " - объём плана 6-12 задач; каждая — вертикальный срез (экран + "
                "хранение + тест) либо каркас. Не разбивай на «все экраны» и «все "
                "репозитории» отдельными задачами;\n"
                " - СБОРКА НЕ ЗАПУСКАЕТСЯ: Xcode/Android SDK и эмулятора в фабрике "
                "нет — не планируй задачи про сборку APK/IPA, публикацию в App "
                "Store/Google Play и реальные push через FCM/APNs.\n"
            )
        if not kind.is_app:
            return (
                "ТИП ПРОДУКТА: ОДНОСТРАНИЧНАЯ ВИТРИНА (лендинг).\n"
                " - задачи создают UI-файлы продукта (index.html, style.css, "
                "app.js, страницы записи/напоминаний и т.п.);\n"
                " - не более 6 задач (объединяй секции), иначе модель теряет "
                "структуру файлов;\n"
                " - серверная часть не нужна: форму принимает внешний сервис либо "
                "она демонстрационная (честно скажи это в acceptance_criteria).\n"
            )
        return (
            "ТИП ПРОДУКТА: ПРИЛОЖЕНИЕ (backend + API + база данных + тесты "
            "поведения). Задачи обязаны создать работающее приложение, а не "
            f"витрину. Определено детерминированно: {kind.reason()}.\n"
            " - КАРКАС ПРИЛОЖЕНИЯ обязателен: точка входа `app/main.py` с "
            "`app = FastAPI()` (или flask/django — что выбрано в tech_stack), "
            "инициализация БД и создание таблиц при старте (`init_db()`), "
            "подключение роутеров, `GET /health` -> 200;\n"
            " - СЛОЙ ДАННЫХ: модели ORM в `app/models.py`, сессии в `app/db.py`, "
            "схемы запросов/ответов в `app/schemas.py`; хранилище — SQLite-файл "
            "(в тестах `tmp_path`), без внешних сервисов;\n"
            " - КАЖДАЯ ФУНКЦИЯ ИДЕИ — это роут (HTTP-эндпоинт) или фоновая "
            "операция ПЛЮС тест на её поведение в `tests/test_<тема>.py`;\n"
            " - ГРАНИЦЫ ПОВЕДЕНИЯ обязательны в acceptance_criteria: коды ответа "
            "(201 создано, 400 невалидные данные, 401 без токена, 404 чужой или "
            "несуществующий объект, 409 конфликт), идемпотентность повторного "
            "запроса, изоляция данных арендатора (если в идее несколько "
            "салонов/аккаунтов);\n"
            " - ВНЕШНИЕ СЕРВИСЫ (платежи, мессенджеры, календарь) — только за "
            "честным флагом «нет ключа -> честный отказ», без выдуманных токенов "
            "и без реальной сети в тестах (сеть подменяется monkeypatch);\n"
            " - МАНИФЕСТ ЗАВИСИМОСТЕЙ обязателен: отдельная задача создаёт "
            "`requirements.txt` с ТОЧНЫМИ версиями всего, что импортирует код "
            "(`fastapi==0.115.0`), без диапазонов; stdlib и модули самого продукта "
            "в манифест не идут, pytest/ruff в манифест продукта не входят;\n"
            " - ТЕСТЫ ОБЯЗАТЕЛЬНЫ: минимум один `tests/test_*.py` с реальными "
            "проверками поведения через `TestClient`; тест проверяет результат "
            "(код ответа + поля/записи в БД), а не только «файл существует»;\n"
            " - объём плана 6-12 задач; каждая — вертикальный срез (модель + роут "
            "+ тест) либо каркас. Не разбивай на «все модели» и «все роуты» "
            "отдельными задачами;\n"
            " - test_spec задачи-функции — `python3 -m pytest -q tests/test_<тема>.py`; "
            "`test -f` допустим только для задач-файлов (каркас, манифест), но не "
            "как единственная проверка поведения.\n"
        )

    @staticmethod
    def test_spec_rules_block(kind: ProductKind) -> str:
        """Правила test_spec: свои для витрины, приложения и мобильного (L49)."""
        if kind.is_mobile:
            return (
                "ПРАВИЛА test_spec для МОБИЛЬНОГО ПРИЛОЖЕНИЯ (иначе проверка ложно "
                "падает):\n"
                " - ЗАПРЕЩЕНЫ `npm test`, `npx jest`, `npx tsc`: node_modules в "
                "окружении фабрики не установлены (установка пакетов запрещена), "
                "такая команда падает ВСЕГДА и валит задачу. Jest-тесты всё равно "
                "обязательны в плане — их прогонит проектный CI там, где "
                "зависимости стоят;\n"
                " - проверяй по файлам: `test -f src/screens/BookingScreen.tsx`, "
                "`test -f __tests__/booking.test.tsx`, "
                "`grep -q 'testID=\"booking-submit\"' src/screens/BookingScreen.tsx`;\n"
                " - `grep -q` по TS/TSX — только дословная подстрока (имя "
                "компонента, testID, ключ AsyncStorage), без требований к "
                "форматированию и стилям;\n"
                " - указывай в test_spec РОВНО те имена и testID, которые "
                "объявлены в contracts: проверка идёт по буквам;\n"
                " - ЗАПРЕЩЕНЫ интерпретаторы с inline-кодом (`python -c`, "
                "`node -e`) и установка пакетов (`npm install`, `npm ci`);\n"
                " - test_spec идемпотентен: только чтение файлов и код выхода.\n"
            )
        if kind.is_app:
            return (
                "ПРАВИЛА test_spec для ПРИЛОЖЕНИЯ (иначе проверка ложно падает):\n"
                " - поведение проверяется только тестом: `python3 -m pytest -q "
                "tests/test_<тема>.py`; НЕ подменяй проверку поведения командой "
                "`test -f`;\n"
                " - `test -f <файл>` допустим для задач, которые создают только "
                "файл (каркас, requirements.txt, README);\n"
                " - `grep -q` по Python-файлу допустим как быстрая проверка "
                "контракта (имя класса/роута), но не вместо теста поведения;\n"
                " - ЗАПРЕЩЕНЫ интерпретаторы с inline-кодом (`python -c`, `node -e`): "
                "test_spec только читает файлы, запускает тесты и возвращает код "
                "выхода;\n"
                " - тесты обязаны быть изолированными: своя БД в `tmp_path`, "
                "`with TestClient(app) as client:`, никаких обращений в сеть;\n"
                " - test_spec идемпотентен: повторный запуск на том же коде даёт "
                "тот же вердикт (никаких `rm`, подчисток и записей в файлы).\n"
            )
        return (
            "ПРАВИЛА test_spec (иначе проверка ложно падает):\n"
            " - проверяй то, что не зависит от CSS-фреймворка: наличие файлов, id/секций, "
            "семантических тегов, ключевых CSS-токенов (--color-primary: #2563EB);\n"
            " - ЗАПРЕЩЕНО требовать классы Tailwind (bg-*, text-*, rounded-*, shadow, "
            "grid-cols-*) или имена фреймворков, если макет их не утверждает: лендинг "
            "может быть на чистом CSS, и такая проверка ложно падает;\n"
            " - JSON-конфиги проверяй по ключу, а не по всему файлу: "
            "`grep -q '\"port\": 8080' config.json` (ключи в JSON всегда в кавычках);\n"
            " - ЗАПРЕЩЕНЫ интерпретаторы с inline-кодом (`python -c`, `node -e`): "
            "test_spec только читает файлы и возвращает код выхода;\n"
            " - ключи JS-объектов с дефисом всегда в кавычках ('primary-hover'), "
            "не требуй подстроку без кавычки;\n"
            " - test_spec должен быть идемпотентным и не зависеть от node_modules/dist.\n"
        )

    @staticmethod
    def structure_feedback(idea: Idea, draft: TaskGraph) -> str:
        """Детерминированный гейт структуры плана приложения (L48).

        План без тестов, без манифеста зависимостей или без точки входа — это не
        приложение, а набор файлов: продукт нельзя ни запустить, ни задеплоить,
        ни проверить. Проверка идёт по тексту задач (title + description +
        acceptance_criteria + test_spec), а не по мнению критика.
        """
        mobile = is_mobile(idea)
        if not mobile and not is_app(idea):
            return ""
        haystack = "\n".join(PlanningCouncil._plan_haystack(draft))
        if mobile:
            return PlanningCouncil._mobile_structure_feedback(haystack)
        missing: list[str] = []
        if not re.search(r"tests?/test_\w+\.py|pytest", haystack):
            missing.append(
                "нет ни одной задачи с тестом поведения (`tests/test_*.py`, "
                "`python3 -m pytest -q ...`)"
            )
        if not re.search(r"requirements\.txt|pyproject\.toml", haystack):
            missing.append(
                "нет задачи, создающей манифест зависимостей (`requirements.txt` "
                "с точными версиями импортируемых пакетов)"
            )
        if not re.search(
            r"(?:app/)?(?:main|asgi|wsgi|server|application)\.py|FastAPI\(|Flask\(|Django",
            haystack,
        ):
            missing.append(
                "нет задачи с точкой входа приложения (`app/main.py` с "
                "`app = FastAPI()`, создание таблиц, подключение роутеров)"
            )
        if not missing:
            return ""
        lines = "\n".join(f" - {item}" for item in missing)
        return (
            "ПЛАН НЕ СОБИРАЕТ ПРИЛОЖЕНИЕ (детерминированная проверка структуры):\n"
            + lines
        )

    @staticmethod
    def _plan_haystack(draft: TaskGraph) -> list[str]:
        """Текст плана, по которому работает гейт структуры (без мнения критика)."""
        parts: list[str] = []
        for task in draft.tasks:
            parts.append(task.title)
            parts.append(task.description)
            parts.extend(task.acceptance_criteria or [])
            parts.append(task.test_spec)
        return parts

    @staticmethod
    def _mobile_structure_feedback(haystack: str) -> str:
        """Гейт структуры плана мобильного приложения (L49).

        У мобильного продукта другой обязательный минимум: npm-манифест,
        точка входа Expo и jest-тесты. Плана без них фабрика не примет: это
        набор файлов, а не приложение.
        """
        missing: list[str] = []
        if not re.search(r"package\.json", haystack):
            missing.append(
                "нет задачи, создающей манифест зависимостей (`package.json` с "
                "точными версиями react-native/expo/jest и скриптом `test`)"
            )
        if not re.search(r"App\.(?:tsx|jsx|ts|js)\b|app\.json|expo-router", haystack):
            missing.append(
                "нет задачи с точкой входа мобильного приложения (`App.tsx` + "
                "`app.json` Expo с name/slug/ios/android)"
            )
        if not re.search(r"__tests__/|\.test\.(?:tsx?|jsx?)|jest\b", haystack):
            missing.append(
                "нет ни одной задачи с тестом поведения (`__tests__/<тема>.test.tsx` "
                "на @testing-library/react-native, jest-expo)"
            )
        if not re.search(r"экра[нн]|screen", haystack, re.I):
            missing.append(
                "нет задачи с экранами приложения (`src/screens/<Name>Screen.tsx`)"
            )
        if not missing:
            return ""
        lines = "\n".join(f" - {item}" for item in missing)
        return (
            "ПЛАН НЕ СОБИРАЕТ МОБИЛЬНОЕ ПРИЛОЖЕНИЕ (детерминированная проверка "
            "структуры):\n" + lines
        )

    @staticmethod
    def _spec_feedback(draft: TaskGraph) -> str:
        """Детерминированные замечания к test_spec: проза, редиректы, чужие утилиты.

        LLM-критик такие дефекты пропускает: «Проверить, что файл содержит...»
        выглядит как годная проверка, а в shell это не запускается.
        """
        bad: list[str] = []
        for task in draft.tasks:
            problems = spec_problems(task.test_spec)
            if problems:
                bad.append(
                    f" - {task.task_id}: test_spec {task.test_spec[:80]!r} — "
                    + "; ".join(problems)
                )
        if not bad:
            return ""
        return (
            "НЕИСПОЛНЯЕМЫЕ test_spec (нужна одна команда из allowlist):\n"
            + "\n".join(bad)
        )

    @staticmethod
    def _coverage_feedback(idea: Idea, draft: TaskGraph) -> str:
        """Функции идеи, под которые в плане нет ни одной задачи (детерминированно)."""
        return coverage_feedback(idea, draft)

    @staticmethod
    def _contract_feedback(draft: TaskGraph) -> str:
        """Задачи используют файлы друг друга без зависимости (детерминированно)."""
        return contract_feedback(draft)

    def _blocker_rank(self, idea: Idea, draft: TaskGraph) -> tuple[int, ...]:
        """(непокрытые функции, порванные контракты, дыры структуры) — меньше лучше."""
        contracts = contract_feedback(draft)
        gaps = sum(1 for line in contracts.splitlines() if line.strip().startswith("- "))
        structure = sum(
            1
            for line in PlanningCouncil.structure_feedback(idea, draft).splitlines()
            if line.strip().startswith("- ")
        )
        return len(uncovered_features(idea, draft)), gaps, structure

    def _hard_blockers(self, idea: Idea, draft: TaskGraph) -> str:
        """Детерминированные блокеры плана: функции идеи и контракты задач.

        Это не мнение критика, а проверяемый факт: незакрытая функция идеи
        означает, что продукт выйдет без неё, а задача, использующая файл соседа
        без зависимости, рвёт контракт. Такой план нельзя принять даже как
        "условный консенсус" — его нужно переписывать.
        """
        return "\n".join(
            part for part in (
                self._coverage_feedback(idea, draft),
                self._contract_feedback(draft),
                PlanningCouncil.structure_feedback(idea, draft),
            ) if part
        )

    def _criticize(self, critic: Agent, idea: Idea, draft: TaskGraph) -> str:
        """Критик возвращает свободный текст с дырами (пусто = замечаний нет)."""
        spec_notes = self._spec_feedback(draft)
        cov_notes = self._coverage_feedback(idea, draft)
        contract_notes = self._contract_feedback(draft)
        structure_notes = PlanningCouncil.structure_feedback(idea, draft)
        # Mock-режим: детерминированно считаем план валидным (DAG уже проверен).
        # Пустая строка = консенсус достигнут (plan() проверяет not feedback.strip()).
        if getattr(self.llm, "settings", None) and self.llm.settings.llm_backend == "mock":
            errors = draft.validate_dependencies()
            return "\n".join(
                p for p in (
                    "; ".join(errors), spec_notes, cov_notes, contract_notes,
                    structure_notes,
                ) if p
            )

        prompt = (
            f"Ты — критик плана. Идея: {idea.title} ({idea.description[:200]})\n"
            f"План:\n{draft.model_dump_json(indent=2)}\n"
            "Найди конкретные дыры: пропущенные зависимости, отсутствующие тесты, "
            "задачи >60 минут, неясные acceptance criteria, риски архитектуры. "
            "Если дыр нет — ответь ровно одним словом OK."
        )
        try:
            feedback = critic.llm.chat(
                [{"role": "user", "content": prompt}],
                provider=self.provider, temperature=0.2,
            ).content.strip()
            text = "" if feedback.lower() == "ok" else feedback
        except Exception:  # noqa: BLE001
            text = ""
        return "\n".join(
            p for p in (text, spec_notes, cov_notes, contract_notes, structure_notes) if p
        )

    def _finalize(self, finalizer: Agent, idea: Idea, draft: TaskGraph) -> TaskGraph:
        prompt = (
            f"Финализируй план для идеи: {idea.title}. "
            f"Проект: {draft.model_dump_json(indent=2)}. "
            "Верни тот же JSON, при необходимости добавив architecture_summary и tech_stack. "
            "Не меняй структуру задач без необходимости."
        )
        try:
            out = finalizer.llm.complete_json(
                prompt, schema=TaskGraph, provider=self.provider, temperature=0.1,
            )
            out.project_id = idea.idea_id
            # Финализатор — тот же LLM: он тоже забывает depends_on и умеет
            # «улучшить» план до потери функций. Починка контрактов и сверка
            # покрытия обязательны и здесь, иначе consensus-путь отдаёт испорченный граф.
            out, _ = repair_dependencies(out)
            if self._blocker_rank(idea, out) > self._blocker_rank(idea, draft):
                logger.warning(
                    "Финализатор ухудшил план (функции идеи/контракты) — берём черновик"
                )
                return draft
            return out
        except Exception as exc:  # noqa: BLE001
            logger.warning("Финализатор не ответил, берём черновик: %s", exc)
            return draft
