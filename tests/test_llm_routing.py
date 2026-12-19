"""Выбор провайдера по умолчанию: роль-фикс кодера не перетягивает все этапы."""

from __future__ import annotations

import pytest

from factory.config import ProviderSettings, Settings
from factory.llm import LLMClient, LLMError


def _settings(**kwargs) -> Settings:
    base = dict(
        env="test",
        llm_backend="real",
        deepseek=ProviderSettings(base_url="https://deepseek.local/v1", api_key="k", model="chat"),
        openrouter=ProviderSettings(
            base_url="https://openrouter.local/v1",
            api_key="k",
            model="claude",
        ),
    )
    base.update(kwargs)
    return Settings(**base)


def test_default_provider_wins_over_registration_order():
    client = LLMClient(_settings(default_provider="deepseek"))
    try:
        assert client._pick_provider(None).name == "deepseek"
        assert client._pick_provider("openrouter").name == "openrouter"
    finally:
        client.close()


def test_without_default_first_enabled_is_used():
    client = LLMClient(_settings())
    try:
        assert client._pick_provider(None).name == "openrouter"
    finally:
        client.close()


def test_missing_provider_raises():
    client = LLMClient(_settings(default_provider="deepseek"))
    try:
        with pytest.raises(LLMError):
            client._pick_provider("no-such-provider")
    finally:
        client.close()


def test_llm_timeout_setting_applied():
    """Qwen3.8-max генерирует файл >120 с: таймаут должен быть настраиваемым."""
    client = LLMClient(_settings(llm_timeout_seconds=300.0))
    try:
        assert client._client.timeout.read == 300.0
    finally:
        client.close()


def test_custom_openai_compatible_provider():
    """SiliconFlow/Moonshot/DashScope подключаются одним custom-профилем."""
    client = LLMClient(_settings(
        custom=ProviderSettings(
            base_url="https://api.siliconflow.cn/v1",
            api_key="k",
            model="moonshotai/Kimi-K2-Instruct-0905",
            enabled=True,
        ),
    ))
    try:
        assert "custom" in client.settings.provider_names()
        assert client._pick_provider("custom").model == "moonshotai/Kimi-K2-Instruct-0905"
    finally:
        client.close()


def test_extract_json_rejects_empty_content():
    """Kimi/Qwen иногда возвращают content=null — это ошибка парсинга, не AttributeError."""
    with pytest.raises(ValueError):
        LLMClient._extract_json(None)
    with pytest.raises(ValueError):
        LLMClient._extract_json("")
