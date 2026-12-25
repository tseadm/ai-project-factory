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


@pytest.fixture(autouse=True)
def _fresh_settings_cache() -> Iterator[None]:
    """`get_settings()` кэшируется на процесс — между тестами кэш обязан быть пуст.

    Тесты выставляют `FACTORY_*` через `os.environ` уже ПОСЛЕ того, как
    какой-нибудь предыдущий тест прогрел кэш (`test_config.py` его чистит,
    остальные — нет). Тёплый кэш возвращал настройки чужого теста: граф в
    `test_pipeline.py` останавливался на гейте идеи, а его чекпоинты уезжали
    в рабочий `data/checkpoints.sqlite3` владельца вместо `tmp_path`.
    """
    from factory.config import clear_settings_cache

    clear_settings_cache()
    try:
        yield
    finally:
        clear_settings_cache()


@pytest.fixture(autouse=True)
def _isolate_product_journal(tmp_path, monkeypatch):
    """Журнал продуктовых метрик (L73) в тестах — в `tmp_path`, не в рабочий `data/`.

    Путь по умолчанию относительный (`data/product_events.jsonl`), а тесты,
    которые не уводят cwd в `tmp_path`, писали бы события релизов в журнал
    владельца: метрика фабрики считалась бы по чужим прогонам. Тест, которому
    нужен свой путь, просто выставляет `FACTORY_PRODUCT_EVENTS_PATH` сам.
    """
    monkeypatch.setenv("FACTORY_PRODUCT_EVENTS_PATH", str(tmp_path / "product_events.jsonl"))


@pytest.fixture()
def live_deploy(monkeypatch):
    """Живой деплой для тестов, которым нужен поток ПОСЛЕ отчёта (L58).

    Появление в свет стало обязательным шагом: без живого URL деплоя и без
    реальной публикации граф останавливается на фазе `awaiting_release`, и
    reporting/strategy/kill-continue просто не выполняются. В mock-среде
    хостинга нет, поэтому тест, которому нужен конец конвейера, подменяет
    ровно `Deployer.deploy` — остальные шаги остаются настоящими.
    """
    from factory.services.deployer import DeployResult

    def _live(self, project_id: str, paid: bool = False) -> DeployResult:
        return DeployResult(
            ok=True,
            platform="vercel",
            dry_run=False,
            url=f"https://{project_id}.vercel.app",
            manifest_path="vercel.json",
            log="live deploy (test fixture)",
        )

    monkeypatch.setattr("factory.services.deployer.Deployer.deploy", _live)
    return _live
