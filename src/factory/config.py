"""Конфигурация фабрики (pydantic-settings, префикс FACTORY_)."""

from __future__ import annotations

import os
from functools import lru_cache
from pathlib import Path

from pydantic import Field, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


class ProviderSettings(BaseSettings):
    """Настройки одного LLM-провайдера (секция env FACTORY_<NAME>__*)."""

    base_url: str = ""
    api_key: str = ""
    model: str = ""
    enabled: bool = False
    tier: str = "free"  # free | paid
    cost_per_1m_input_usd: float = 0.0
    free_daily_requests_limit: int = 0
    free_daily_tokens_limit: int = 0


class Settings(BaseSettings):
    """Глобальные настройки фабрики."""

    model_config = SettingsConfigDict(
        env_prefix="FACTORY_",
        env_file=".env",
        env_nested_delimiter="__",
        extra="ignore",
    )

    # --- Режим ---
    env: str = Field(default="dev", pattern=r"^(dev|test|prod)$")
    llm_backend: str = Field(default="mock", pattern=r"^(mock|real)$")
    auto_approve_gates: bool = False  # ТОЛЬКО для демо/тестов!

    # --- Хранилище ---
    checkpoint_db_path: Path = Path("data/checkpoints.sqlite3")
    workdir_root: Path = Path("data/projects")
    gates_dir: Path = Field(default=Path("data/gates"))

    # --- Платформа ---
    max_parallel_projects: int = Field(default=2, ge=1)
    max_task_retries: int = Field(default=3, ge=1)
    default_gate_timeout_hours: int = Field(default=72, ge=1)
    daily_llm_spend_limit_usd: float = Field(default=5.0, ge=0.0)
    traffic_upgrade_threshold_daily_users: int = Field(default=50, ge=0)
    dup_threshold: int = Field(default=20, ge=0)
    # Токен Product Hunt для реального источника сигналов скаутов (опционально)
    producthunt_token: str = ""
    # Токены хостинга для реального деплоя (Фаза 3). Пусто -> dry-run деплой.
    netlify_token: str = ""
    vercel_token: str = ""

    # --- Провайдеры ---
    ollama: ProviderSettings = ProviderSettings()
    openrouter: ProviderSettings = ProviderSettings()
    gemini: ProviderSettings = ProviderSettings()
    claude: ProviderSettings = ProviderSettings()
    gpt: ProviderSettings = ProviderSettings()
    grok: ProviderSettings = ProviderSettings()
    deepseek: ProviderSettings = ProviderSettings()
    kimi: ProviderSettings = ProviderSettings()

    # --- Notion / Telegram ---
    notion: dict = Field(default_factory=dict)
    telegram: dict = Field(default_factory=dict)

    @field_validator("workdir_root", "gates_dir", "checkpoint_db_path", mode="before")
    @classmethod
    def _expand(cls, v: object) -> object:
        if isinstance(v, Path):
            return v
        return os.path.expanduser(str(v)) if v else v

    def provider_names(self) -> list[str]:
        """Имена включённых провайдеров."""
        return [
            name
            for name, p in self._providers().items()
            if p.enabled and p.model
        ]

    def _providers(self) -> dict[str, ProviderSettings]:
        return {
            "ollama": self.ollama,
            "openrouter": self.openrouter,
            "gemini": self.gemini,
            "claude": self.claude,
            "gpt": self.gpt,
            "grok": self.grok,
            "deepseek": self.deepseek,
            "kimi": self.kimi,
        }

    def get_provider(self, name: str) -> ProviderSettings | None:
        return self._providers().get(name)

    def ensure_dirs(self) -> None:
        self.workdir_root.mkdir(parents=True, exist_ok=True)
        self.gates_dir.mkdir(parents=True, exist_ok=True)
        self.checkpoint_db_path.parent.mkdir(parents=True, exist_ok=True)


@lru_cache
def get_settings() -> Settings:
    s = Settings()  # type: ignore[call-arg]
    s.ensure_dirs()
    return s
