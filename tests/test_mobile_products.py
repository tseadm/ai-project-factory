"""L49: третий тип продукта — мобильное приложение (Expo + React Native + jest).

До L49 фабрика знала только два продукта: лендинг и Python-приложение. Идея
«мобильное приложение для записи» уезжала в FastAPI-бэкенд без единого экрана.
Здесь фиксируем новый контур:

  * тип продукта MOBILE определяется по идее детерминированно;
  * npm-манифест честный: импорты JS/TS сверяются с package.json без сети;
  * проектный CI получил шаги js_syntax / npm_deps / npm (jest);
  * планировщик требует Expo-каркас, экраны и jest-тесты;
  * исполнитель знает правила React Native, верификатор — что мобилка без
    тестов не принимается, деплой — что в App Store фабрика не публикует.
"""

from __future__ import annotations

import json
from types import SimpleNamespace

from factory.agents.executor import TaskExecutor
from factory.agents.planner import PlanningCouncil
from factory.agents.verifier import IndependentVerifier
from factory.domain.idea import Idea, RevenueEstimate
from factory.domain.task import Task, TaskGraph
from factory.domain.verification import VerificationReport
from factory.services.deployer import Deployer
from factory.services.npm_manifest import (
    declared_packages,
    external_js_imports,
    js_files,
    missing_packages,
    package_json_block,
)
from factory.services.product_kind import (
    APP,
    LANDING,
    MOBILE,
    classify,
    detect_product_kind,
    is_mobile,
)
from factory.services.project_check import detect_checks, run_project_checks

# ------------------------------------------------------------------ фикстуры

def _idea(title: str, description: str, features: list[str], target: str = "B2C") -> Idea:
    return Idea(
        title=title,
        description=description,
        target_market=target,
        revenue_estimate_monthly_usd=RevenueEstimate(low=100, mid=500, high=2000),
        effort_estimate_days=12,
        competition_score=0.35,
        confidence=0.7,
        core_features=features,
    )


def _mobile_idea() -> Idea:
    return _idea(
        "BarberFlow Mobile: запись в барбершоп с телефона",
        "Мобильное приложение для клиентов барбершопа: расписание мастеров, "
        "запись в один тап, офлайн-режим и push-уведомления. Платформы: iOS и Android.",
        [
            "выбор услуги и мастера",
            "запись на свободное окно",
            "офлайн-режим и локальное хранилище",
            "push-уведомление о записи",
        ],
    )


def _web_app_idea() -> Idea:
    return _idea(
        "BarberFlow AI: автоматизация записи для барбершопов",
        "SaaS-платформа: онлайн-запись клиентов, напоминания в мессенджерах, "
        "расписание мастеров, учёт клиентов и аналитика для сети салонов",
        ["онлайн-запись клиентов", "напоминания в WhatsApp", "дашборд загрузки"],
        target="Малый бизнес",
    )


def _landing_idea() -> Idea:
    return _idea(
        "Лендинг записи в барбершоп",
        "Одностраничный лендинг: секции услуг, отзывы, форма предзаказа на запуск",
        ["секция услуг", "блок отзывов", "форма предзаказа"],
    )


def _task(task_id: str, title: str, description: str, spec: str) -> Task:
    return Task(
        task_id=task_id,
        title=title,
        description=description,
        acceptance_criteria=["работает"],
        estimated_minutes=30,
        test_spec=spec,
    )


def _graph(*tasks: Task) -> TaskGraph:
    return TaskGraph(architecture_summary="Expo + React Native", tasks=list(tasks))


def _mobile_project(root):
    """Минимальный мобильный проект: package.json, app.json, экран и тест."""
    (root / "src" / "screens").mkdir(parents=True, exist_ok=True)
    (root / "__tests__").mkdir(parents=True, exist_ok=True)
    (root / "package.json").write_text(json.dumps({
        "name": "barberflow-mobile",
        "version": "1.0.0",
        "scripts": {"test": "jest"},
        "dependencies": {"expo": "52.0.0", "react": "18.3.1", "react-native": "0.76.5"},
        "devDependencies": {
            "jest": "29.7.0", "jest-expo": "52.0.0", "typescript": "5.6.3",
            "@testing-library/react-native": "12.8.1",
        },
        "jest": {"preset": "jest-expo"},
    }), encoding="utf-8")
    (root / "app.json").write_text(json.dumps({
        "expo": {"name": "BarberFlow", "slug": "barberflow", "version": "1.0.0"},
    }), encoding="utf-8")
    (root / "App.tsx").write_text(
        'import { registerRootComponent } from "expo";\n'
        'import RootNavigator from "./src/navigation/RootNavigator";\n'
        "registerRootComponent(RootNavigator);\n",
        encoding="utf-8",
    )
    (root / "babel.config.js").write_text(
        "module.exports = function (api) {\n"
        "  api.cache(true);\n"
        "  return { presets: ['babel-preset-expo'] };\n"
        "};\n",
        encoding="utf-8",
    )
    (root / "src" / "screens" / "BookingScreen.tsx").write_text(
        'import { View, Text, Pressable } from "react-native";\n'
        "export default function BookingScreen() {\n"
        "  return (\n"
        "    <View>\n"
        "      <Text>Запись</Text>\n"
        '      <Pressable testID="booking-submit" />\n'
        "    </View>\n"
        "  );\n"
        "}\n",
        encoding="utf-8",
    )
    (root / "__tests__" / "booking.test.tsx").write_text(
        'import { render, fireEvent } from "@testing-library/react-native";\n'
        'import BookingScreen from "../src/screens/BookingScreen";\n'
        'it("показывает запись", () => {\n'
        "  const { getByText } = render(<BookingScreen />);\n"
        "  expect(getByText(\"Запись\")).toBeTruthy();\n"
        "});\n",
        encoding="utf-8",
    )
    return root


# ------------------------------------------------------------------ тип продукта

def test_mobile_idea_is_mobile():
    kind = classify(_mobile_idea())

    assert kind.kind == MOBILE
    assert kind.is_mobile and kind.needs_code
    assert detect_product_kind(_mobile_idea()) == MOBILE
    assert is_mobile(_mobile_idea())
    assert "мобильное приложение" in kind.reason()


def test_web_app_idea_is_not_mobile():
    """Веб-приложение (SaaS с API и БД) мобильным не становится."""
    kind = classify(_web_app_idea())

    assert kind.kind == APP and not kind.is_mobile
    assert not is_mobile(_web_app_idea())


def test_landing_idea_is_not_mobile():
    assert classify(_landing_idea()).kind == LANDING
    assert not is_mobile(_landing_idea())
    assert not classify(None).is_mobile


def test_mobile_kind_needs_more_signals_than_nothing():
    """Одного слова «приложение» мало: нужны признаки мобильности."""
    filler = _idea(
        "Приложение для учёта заявок",
        "Веб-сервис для учёта заявок с личным кабинетом и биллингом",
        ["личный кабинет", "биллинг"],
    )

    assert classify(filler).kind != MOBILE


# ------------------------------------------------------------------ npm-манифест

def test_external_imports_find_packages(tmp_path):
    (tmp_path / "src").mkdir()
    (tmp_path / "src" / "screen.tsx").write_text(
        'import React from "react";\n'
        'import { View } from "react-native";\n'
        'import { createStore } from "@reduxjs/toolkit";\n'
        'const fs = require("fs");\n'
        'import util from "node:util";\n'
        'import Button from "./Button";\n'
        'import api from "@/api/client";\n',
        encoding="utf-8",
    )

    packages = set(external_js_imports(tmp_path))

    assert packages == {"react", "react-native", "@reduxjs/toolkit"}
    assert packages, "встроенные модули node и локальные импорты не пакеты"


def test_missing_packages_lists_undeclared(tmp_path):
    (tmp_path / "App.tsx").write_text(
        'import { View } from "react-native";\nimport AsyncStorage from '
        '"@react-native-async-storage/async-storage";\n',
        encoding="utf-8",
    )
    (tmp_path / "package.json").write_text(json.dumps({
        "dependencies": {"react-native": "0.76.5"},
    }), encoding="utf-8")

    assert missing_packages(tmp_path) == ["@react-native-async-storage/async-storage"]


def test_declared_packages_cover_imports(tmp_path):
    _mobile_project(tmp_path)

    assert missing_packages(tmp_path) == []
    assert "@testing-library/react-native" in declared_packages(tmp_path)


def test_test_files_count_for_manifest(tmp_path):
    """Тестовые библиотеки импортируются только в тестах, но объявлены обязаны."""
    (tmp_path / "__tests__").mkdir()
    (tmp_path / "__tests__" / "booking.test.tsx").write_text(
        'import { render } from "@testing-library/react-native";\n'
        'import "jest-expo";\n',
        encoding="utf-8",
    )
    (tmp_path / "package.json").write_text(json.dumps({"dependencies": {}}), encoding="utf-8")

    assert missing_packages(tmp_path) == [
        "@testing-library/react-native", "jest-expo",
    ]


def test_js_files_skips_node_modules_and_native_dirs(tmp_path):
    for folder in ("node_modules/react", "android", "ios", "dist"):
        (tmp_path / folder).mkdir(parents=True, exist_ok=True)
        (tmp_path / folder / "x.js").write_text("import a from 'a';\n", encoding="utf-8")
    (tmp_path / "src").mkdir()
    (tmp_path / "src" / "app.tsx").write_text("export const a = 1;\n", encoding="utf-8")

    names = {p.name for p in js_files(tmp_path)}

    assert names == {"app.tsx"}


def test_package_json_block_names_missing_package(tmp_path):
    (tmp_path / "App.tsx").write_text(
        'import MapView from "react-native-maps";\n', encoding="utf-8",
    )
    (tmp_path / "package.json").write_text(
        json.dumps({"dependencies": {}}), encoding="utf-8",
    )

    block = package_json_block(tmp_path)

    assert "react-native-maps" in block
    assert "devDependencies" in block


def test_broken_package_json_is_not_a_crash(tmp_path):
    (tmp_path / "package.json").write_text("{не json", encoding="utf-8")
    (tmp_path / "App.tsx").write_text('import { View } from "react-native";\n', encoding="utf-8")

    assert missing_packages(tmp_path) == ["react-native"]
    assert declared_packages(tmp_path) == set()


# ------------------------------------------------------------------ проектный CI

def test_detect_checks_adds_js_steps_for_mobile(tmp_path):
    _mobile_project(tmp_path)

    kinds = detect_checks(tmp_path)

    assert "js_syntax" in kinds
    assert "npm_deps" in kinds
    assert "npm" in kinds, "скрипт test в package.json включает прогон jest"
    assert "pytest" not in kinds, "python-тестов в мобильном проекте нет"


def test_broken_js_fails_ci(tmp_path):
    _mobile_project(tmp_path)
    (tmp_path / "utils.js").write_text("const a = ;\n", encoding="utf-8")

    res = run_project_checks(tmp_path, kinds=["js_syntax"])

    assert not res.ok
    assert res.kind == "js_syntax"
    assert "utils.js" in res.detail


def test_esm_import_in_js_is_not_a_syntax_error(tmp_path):
    """`import` в .js — это ESM, а не поломка: файл перепроверяется как модуль."""
    (tmp_path / "utils.js").write_text(
        'import { View } from "react-native";\nexport default View;\n', encoding="utf-8",
    )

    res = run_project_checks(tmp_path, kinds=["js_syntax"])

    assert res.ok, res.detail


def test_ci_npm_deps_fails_on_undeclared_package(tmp_path):
    _mobile_project(tmp_path)
    (tmp_path / "src" / "screens" / "MapScreen.tsx").write_text(
        'import MapView from "react-native-maps";\nexport default MapView;\n',
        encoding="utf-8",
    )

    res = run_project_checks(tmp_path, kinds=["npm_deps"])

    assert not res.ok
    assert "react-native-maps" in res.detail


def test_npm_step_without_node_modules_is_env_issue(tmp_path):
    """Без node_modules jest не запускался — это состояние окружения, не регрессия."""
    _mobile_project(tmp_path)

    res = run_project_checks(tmp_path, kinds=["npm"])

    assert res.ok and res.env_issue
    assert "не запускались" in res.detail


def test_js_checks_are_not_added_for_python_project(tmp_path):
    (tmp_path / "app").mkdir()
    (tmp_path / "app" / "main.py").write_text("def value():\n    return 1\n", encoding="utf-8")
    (tmp_path / "requirements.txt").write_text("fastapi==0.115.0\n", encoding="utf-8")

    kinds = detect_checks(tmp_path)

    assert "js_syntax" not in kinds and "npm_deps" not in kinds and "npm" not in kinds


# ------------------------------------------------------------------ планировщик

def _architect_prompt(idea: Idea) -> str:
    council = PlanningCouncil(llm=SimpleNamespace())  # type: ignore[arg-type]
    return council._architect_prompt(idea, None, "", None)


def test_mobile_prompt_requires_expo_stack_and_tests():
    prompt = _architect_prompt(_mobile_idea())

    assert "ТИП ПРОДУКТА: МОБИЛЬНОЕ ПРИЛОЖЕНИЕ" in prompt
    assert "Expo" in prompt and "React Native" in prompt
    assert "App.tsx" in prompt and "app.json" in prompt
    assert "src/screens/" in prompt
    assert "__tests__" in prompt and "jest-expo" in prompt
    assert "6-12 задач" in prompt
    # мобильному не навязываются правила FastAPI-приложения и лендинга
    assert "ТИП ПРОДУКТА: ПРИЛОЖЕНИЕ" not in prompt
    assert "не более 6 задач" not in prompt
    assert "app/main.py" not in prompt


def test_mobile_test_spec_forbids_jest_run():
    """Без node_modules `npx jest` падает всегда — test_spec должен проверять файлы."""
    council = PlanningCouncil(llm=SimpleNamespace())  # type: ignore[arg-type]
    rules = council.test_spec_rules_block(classify(_mobile_idea()))

    assert "ПРАВИЛА test_spec для МОБИЛЬНОГО ПРИЛОЖЕНИЯ" in rules
    assert "npx jest" in rules and "ЗАПРЕЩЕНЫ" in rules
    assert "test -f src/screens" in rules


def test_mobile_structure_gate_requires_manifest_screens_and_tests():
    draft = _graph(
        _task(
            "T1", "Приём записи", "Принимает запись клиента",
            "test -f src/screens/BookingScreen.tsx",
        )
    )

    feedback = PlanningCouncil.structure_feedback(_mobile_idea(), draft)

    assert "ПЛАН НЕ СОБИРАЕТ МОБИЛЬНОЕ ПРИЛОЖЕНИЕ" in feedback
    assert "package.json" in feedback
    assert "App.tsx" in feedback
    assert "__tests__" in feedback


def test_mobile_structure_gate_accepts_complete_plan():
    draft = _graph(
        _task(
            "T1", "Каркас Expo",
            "package.json с точными версиями, app.json, App.tsx, tsconfig.json",
            "test -f package.json",
        ),
        _task(
            "T2", "Экран записи",
            "src/screens/BookingScreen.tsx и тест __tests__/booking.test.tsx",
            "grep -q 'testID=\"booking-submit\"' src/screens/BookingScreen.tsx",
        ),
    )

    assert PlanningCouncil.structure_feedback(_mobile_idea(), draft) == ""


def test_web_app_structure_gate_unchanged():
    """Python-приложение по-прежнему требует FastAPI-каркас, а не Expo."""
    draft = _graph(_task("T1", "Экран", "UI продукта", "test -f index.html"))

    feedback = PlanningCouncil.structure_feedback(_web_app_idea(), draft)

    assert "ПЛАН НЕ СОБИРАЕТ ПРИЛОЖЕНИЕ" in feedback
    assert "ТИП ПРОДУКТА: МОБИЛЬНОЕ ПРИЛОЖЕНИЕ" not in _architect_prompt(_web_app_idea())


# ------------------------------------------------------------------ исполнитель

def _executor_for(workdir, kind: str = "") -> TaskExecutor:
    executor = TaskExecutor.__new__(TaskExecutor)
    executor.git = SimpleNamespace(workdir=workdir)
    executor.product_kind = kind
    return executor


def test_mobile_rules_block_only_for_mobile_project(tmp_path):
    executor = _executor_for(tmp_path)
    (tmp_path / "index.html").write_text("<h1>Лендинг</h1>", encoding="utf-8")

    assert executor._mobile_rules_block() == "", "лендинг: правил React Native нет"

    (tmp_path / "App.tsx").write_text("export default function App() {}\n", encoding="utf-8")
    block = executor._mobile_rules_block()

    assert "МОБИЛЬНОЕ ПРИЛОЖЕНИЕ: ПРАВИЛА И ЗАВИСИМОСТИ" in block
    assert "React Native" in block and "testID" in block


def test_mobile_rules_block_uses_idea_kind_before_first_commit(tmp_path):
    """Первый шаг мобильного проекта: файлов ещё нет, тип известен из идеи."""
    executor = _executor_for(tmp_path, kind=MOBILE)

    assert "МОБИЛЬНОЕ ПРИЛОЖЕНИЕ" in executor._mobile_rules_block()


def test_mobile_rules_block_names_missing_npm_package(tmp_path):
    executor = _executor_for(tmp_path)
    (tmp_path / "App.tsx").write_text(
        'import MapView from "react-native-maps";\n', encoding="utf-8",
    )
    (tmp_path / "package.json").write_text(
        json.dumps({"dependencies": {}}), encoding="utf-8",
    )

    assert "react-native-maps" in executor._mobile_rules_block()


def test_required_paths_knows_tsx_files():
    spec = (
        "test -f App.tsx && grep -q 'testID' src/screens/BookingScreen.tsx "
        "&& test -f __tests__/booking.test.tsx"
    )

    assert TaskExecutor._required_paths(spec) == {
        "App.tsx", "src/screens/BookingScreen.tsx", "__tests__/booking.test.tsx",
    }


# ------------------------------------------------------------------ верификатор

class _StubLLM:
    def complete_json(self, *args, **kwargs):  # pragma: no cover - не вызывается
        raise AssertionError("LLM не должен вызываться в этих тестах")


def test_verifier_blocks_mobile_app_without_jest_tests(tmp_path):
    workdir = _mobile_project(tmp_path / "proj")
    (workdir / "__tests__" / "booking.test.tsx").unlink()
    verifier = IndependentVerifier(_StubLLM(), workdir=workdir)
    verifier._run_tests = lambda command="": (5, "")  # type: ignore[assignment]
    report = VerificationReport(project_id="p1")

    verifier._check_functional(report, None, None, MOBILE)

    titles = {f.title: f.severity for f in report.findings}
    assert titles.get("У мобильного приложения нет автотестов") == "error"
    assert "У приложения нет автотестов" not in titles


def test_verifier_accepts_mobile_tests_that_cannot_run_without_node_modules(tmp_path):
    workdir = _mobile_project(tmp_path / "proj")
    verifier = IndependentVerifier(_StubLLM(), workdir=workdir)
    verifier._run_tests = lambda command="": (5, "")  # type: ignore[assignment]
    report = VerificationReport(project_id="p1")

    verifier._check_functional(report, None, None, MOBILE)

    titles = {f.title: f.severity for f in report.findings}
    assert titles.get("JS-тесты не прогонялись") == "info"
    assert "У мобильного приложения нет автотестов" not in titles


def test_verify_derives_mobile_kind_from_idea(tmp_path):
    workdir = tmp_path / "proj"
    workdir.mkdir()
    (workdir / "app.json").write_text("{}", encoding="utf-8")
    verifier = IndependentVerifier(_StubLLM(), workdir=workdir)
    verifier._run_tests = lambda command="": (5, "")  # type: ignore[assignment]

    report = verifier.verify(
        idea=_mobile_idea(), task_graph=None, project_state=None, design=None,
    )

    assert any(
        f.title == "У мобильного приложения нет автотестов" for f in report.findings
    ), [f.title for f in report.findings]


def test_dod_reports_undeclared_npm_dependency(tmp_path):
    workdir = _mobile_project(tmp_path / "proj")
    (workdir / "src" / "screens" / "MapScreen.tsx").write_text(
        'import MapView from "react-native-maps";\nexport default MapView;\n',
        encoding="utf-8",
    )
    verifier = IndependentVerifier(_StubLLM(), workdir=workdir)
    verifier._run_tests = lambda command="": (0, "ok")  # type: ignore[assignment]
    report = VerificationReport(project_id="p1")

    verifier._check_project_dod(report)

    dod = [f for f in report.findings if f.title.startswith("DoD проекта нарушен")]
    assert any("npm_deps" in f.title for f in dod), [f.title for f in report.findings]
    assert all("npm" not in f.title.replace("npm_deps", "") for f in dod)


# ------------------------------------------------------------------ деплой

def test_deployer_refuses_mobile_honestly(tmp_path):
    project = _mobile_project(tmp_path / "barberflow-mobile")
    deployer = Deployer(
        workdir_root=tmp_path, deploy_dir=tmp_path / "deploy",
        vercel_token="", netlify_token="",
    )

    result = deployer.deploy("barberflow-mobile")

    assert not result.ok
    assert result.platform == "mobile"
    assert result.reason == "mobile_store_not_configured"
    assert (project / "MOBILE_RELEASE.md").is_file()
    assert "App Store" not in result.log or "магазин" in result.log.lower()


def test_mobile_release_manifest_has_store_steps(tmp_path):
    project = _mobile_project(tmp_path / "p")
    deployer = Deployer(workdir_root=tmp_path, deploy_dir=tmp_path / "deploy")

    manifest = deployer._write_mobile_manifest(project).read_text(encoding="utf-8")

    assert "npx expo start" in manifest
    assert "npx eas build --platform android" in manifest
    assert "npx eas build --platform ios" in manifest


def test_deployer_still_detects_landing_and_web(tmp_path):
    landing = tmp_path / "landing"
    landing.mkdir()
    (landing / "index.html").write_text("<h1>Запись</h1>", encoding="utf-8")
    web = tmp_path / "web"
    web.mkdir()
    (web / "package.json").write_text(json.dumps({"dependencies": {"react": "18.3.1"}}),
                                     encoding="utf-8")
    deployer = Deployer(workdir_root=tmp_path, deploy_dir=tmp_path / "deploy")

    assert deployer.detect_platform(landing) == "netlify"
    assert deployer.detect_platform(web) == "vercel"
    assert not deployer.is_mobile_project(landing)
    assert not deployer.is_mobile_project(web)
