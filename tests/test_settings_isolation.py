"""Герметичность настроек между тестами: кэш `get_settings()` не переезжает.

`get_settings()` — `lru_cache` на процесс. Если предыдущий тест прогрел кэш
своими `FACTORY_*`, то следующий тест, выставив свои переменные, получал
ЧУЖИЕ настройки: граф молча останавливался на гейте идеи, а чекпоинты писались
в рабочий `data/checkpoints.sqlite3` вместо `tmp_path`. autouse-фикстура в
`tests/conftest.py` чистит кэш до и после каждого теста.
"""

from __future__ import annotations


def test_first_test_warms_settings_cache(monkeypatch, tmp_path):
    """Тест №1 греет кэш своими путями (и намеренно его не чистит)."""
    from factory.config import get_settings

    monkeypatch.setenv("FACTORY_WORKDIR_ROOT", str(tmp_path / "projects-a"))
    monkeypatch.setenv("FACTORY_ENV", "test")
    monkeypatch.setenv("FACTORY_LLM_BACKEND", "mock")
    assert get_settings().workdir_root.name == "projects-a"


def test_second_test_sees_its_own_env_not_cached_one(monkeypatch, tmp_path):
    """Тест №2 обязан видеть СВОИ настройки, а не кэш теста №1.

    Без чистки кэша между тестами здесь был бы `projects-a` — ровно так
    `test_pipeline.py` после `test_config.py` писал в живой `data/`.
    """
    from factory.config import get_settings

    monkeypatch.setenv("FACTORY_WORKDIR_ROOT", str(tmp_path / "projects-b"))
    monkeypatch.setenv("FACTORY_ENV", "test")
    monkeypatch.setenv("FACTORY_LLM_BACKEND", "mock")
    settings = get_settings()

    assert settings.workdir_root.name == "projects-b"
    assert str(tmp_path) in str(settings.workdir_root)
