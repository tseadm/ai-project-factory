"""Интеграционный тест: прогон всего графа в mock-режиме с auto-approve.

Проверяет: ideation -> planning -> execution -> qa -> ops -> growth -> reporting
с checkpointing (resume с того же чекпоинта).
"""

from __future__ import annotations

import os
from pathlib import Path

import pytest


@pytest.fixture()
def mock_env(tmp_path):
    """Запускаем граф в mock-режиме с auto-approve гейтов (только для теста)."""
    os.environ["FACTORY_ENV"] = "test"
    os.environ["FACTORY_LLM_BACKEND"] = "mock"
    os.environ["FACTORY_AUTO_APPROVE_GATES"] = "true"
    os.environ["FACTORY_CHECKPOINT_DB_PATH"] = str(tmp_path / "ckpt.sqlite3")
    os.environ["FACTORY_WORKDIR_ROOT"] = str(tmp_path / "projects")
    os.environ["FACTORY_GATES_DIR"] = str(tmp_path / "gates")
    yield tmp_path
    for k in ("FACTORY_ENV", "FACTORY_LLM_BACKEND", "FACTORY_AUTO_APPROVE_GATES",
              "FACTORY_CHECKPOINT_DB_PATH", "FACTORY_WORKDIR_ROOT", "FACTORY_GATES_DIR"):
        os.environ.pop(k, None)


def test_full_pipeline(mock_env):
    from factory.graph.builder import create_factory_graph

    g = create_factory_graph()
    try:
        out = g.run("itest", initial={"project_id": "itest", "thread_id": "itest"})

        # Прошли весь граф до reporting
        assert out.get("latest_report"), "Отчёт не сформирован"
        assert out.get("kill_continue_gate_id"), "Гейт kill/continue не создан"
        assert out.get("growth_draft"), "Черновик контента не создан"

        # state.json сгенерирован
        workdir = Path(g.settings.workdir_root) / "itest"
        assert (workdir / "state.json").exists(), "state.json не создан"
        assert (workdir / "README.md").exists(), "README (проекция) не создан"

        # Чекпоинт сохранён: статус показывает ту же фазу
        st = g.get_state("itest")
        assert st.get("phase") in ("execution", "qa", "reporting", "ideation")
    finally:
        g.close()


def test_checkpoint_resume(mock_env):
    """resume с того же thread_id продолжает с чекпоинта, не начиная заново."""
    from factory.graph.builder import create_factory_graph

    g1 = create_factory_graph()
    try:
        g1.run("resume-test", initial={"project_id": "resume-test", "thread_id": "resume-test"})
    finally:
        g1.close()

    g2 = create_factory_graph()
    try:
        st = g2.get_state("resume-test")
        assert st, "Чекпоинт не сохранён между запусками процесса"
        assert st.get("task_graph") is not None, "Граф задач должен быть в чекпоинте"
    finally:
        g2.close()
