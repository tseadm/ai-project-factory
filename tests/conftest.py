"""Общие фикстуры тестов.

Тесты обязаны быть герметичными: рабочий `.env` владельца может включать
живой поиск лидов, реальные ключи 2GIS/Yelp и настоящие ящики. Читать его
в тестах нельзя — иначе прогон зависит от машины, а сеть начинают дёргать
живые API. Поэтому на время сессии `.env` отключается, а значения приходят
только из `os.environ` (их выставляют сами тесты через monkeypatch).
"""

from __future__ import annotations

from collections.abc import Iterator

import pytest


@pytest.fixture(scope="session", autouse=True)
def _isolate_from_dotenv() -> Iterator[None]:
    """Не подхватывать `.env` при создании Settings во время тестов."""
    from factory.config import Settings, clear_settings_cache

    original = Settings.model_config
    isolated = dict(original)
    isolated["env_file"] = None
    Settings.model_config = isolated
    clear_settings_cache()
    try:
        yield
    finally:
        Settings.model_config = original
        clear_settings_cache()
