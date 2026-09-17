"""Тесты Budget Router (детерминированный компонент, раздел 4.1)."""

from __future__ import annotations

import pytest

from factory.config import Settings
from factory.domain.llm import ProviderUsage, today_str
from factory.llm import LLMClient
from factory.services.budget_router import BudgetExhausted, BudgetRouter


def _settings(tmp_path) -> Settings:
    s = Settings(env="test", llm_backend="mock",
                 gates_dir=str(tmp_path / "gates"),
                 workdir_root=str(tmp_path / "projects"),
                 checkpoint_db_path=str(tmp_path / "ckpt.sqlite3"),
                 daily_llm_spend_limit_usd=5.0)
    s.ensure_dirs()
    # Включим пару провайдеров для тестов
    s.ollama.base_url = "http://localhost:11434/v1"
    s.ollama.model = "qwen"
    s.ollama.enabled = True
    s.ollama.tier = "free"
    s.ollama.free_daily_requests_limit = 100
    s.openrouter.base_url = "https://openrouter.ai/api/v1"
    s.openrouter.api_key = "sk-test"
    s.openrouter.model = "deepseek-free"
    s.openrouter.enabled = True
    s.openrouter.tier = "free"
    s.openrouter.free_daily_requests_limit = 5
    s.gpt.base_url = "https://api.openai.com/v1"
    s.gpt.api_key = "sk-test"
    s.gpt.model = "gpt-4o-mini"
    s.gpt.enabled = True
    s.gpt.tier = "paid"
    s.gpt.cost_per_1m_input_usd = 0.15
    return s


class TestBudgetRouter:
    def test_prefers_free_with_capacity(self, tmp_path):
        s = _settings(tmp_path)
        llm = LLMClient(s)
        router = BudgetRouter(llm, daily_spend_limit_usd=5.0)
        a = router.assign("free", "T1")
        assert a.tier == "free"
        assert not a.needs_approval
        llm.close()

    def test_never_uses_paid_for_free_task_until_exhausted(self, tmp_path):
        s = _settings(tmp_path)
        llm = LLMClient(s)
        router = BudgetRouter(llm, daily_spend_limit_usd=5.0)
        # free-квоты большие — paid не нужен
        for i in range(3):
            a = router.assign("free", f"T{i}")
            assert a.tier == "free"
        llm.close()

    def test_paid_task_within_limit_no_approval(self, tmp_path):
        s = _settings(tmp_path)
        llm = LLMClient(s)
        router = BudgetRouter(llm, daily_spend_limit_usd=5.0)
        a = router.assign("paid", "T1")
        assert a.tier == "paid"
        assert not a.needs_approval  # расход не превышен
        llm.close()

    def test_paid_task_over_limit_needs_approval(self, tmp_path):
        s = _settings(tmp_path)
        llm = LLMClient(s)
        router = BudgetRouter(llm, daily_spend_limit_usd=0.0)  # лимит 0
        a = router.assign("paid", "T1")
        assert a.tier == "paid"
        assert a.needs_approval  # превышен лимит -> гейт владельца
        llm.close()

    def test_paid_task_falls_back_to_free_when_no_paid_providers(self, tmp_path):
        # Сценарий E2E: единственный провайдер — free (напр. DeepSeek), а планировщик
        # пометил задачу paid. Paid-провайдеров нет -> фолбэк на лучший free.
        # В mock-режиме _load_providers игнорирует enabled=False и включает всех с
        # url+model, поэтому "выключаем" gpt через пустой base_url.
        s = _settings(tmp_path)
        s.gpt.base_url = ""
        s.gpt.model = ""
        llm = LLMClient(s)
        router = BudgetRouter(llm, daily_spend_limit_usd=5.0)
        a = router.assign("paid", "T3")
        assert a.tier == "free"
        assert not a.needs_approval
        # deepseek может быть включён из .env тестового окружения — любой free ок
        assert a.provider in ("ollama", "openrouter", "deepseek")
        llm.close()

    def test_paid_task_raises_when_no_providers_at_all(self, tmp_path):
        s = _settings(tmp_path)
        for p in (s.ollama, s.openrouter, s.gpt, s.deepseek, s.kimi, s.gemini,
                  s.claude, s.grok, s.openrouter):
            p.base_url = ""
            p.model = ""
        llm = LLMClient(s)
        router = BudgetRouter(llm, daily_spend_limit_usd=5.0)
        with pytest.raises(BudgetExhausted):
            router.assign("paid", "T3")
        llm.close()

    def test_summary_reports_spend(self, tmp_path):
        s = _settings(tmp_path)
        llm = LLMClient(s)
        router = BudgetRouter(llm, daily_spend_limit_usd=5.0)
        summ = router.summary()
        assert "free_capacity" in summ
        assert summ["limit_usd"] == 5.0
        llm.close()
