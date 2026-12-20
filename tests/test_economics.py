"""Юнит-экономика LLM (L27): деньги за токены и расход по потокам.

Дефект: `data/real/llm_usage.json` показывал `est_cost_usd: 0.0`, потому что
цена входа по умолчанию 0, токены выхода не считались вообще, а расход не
привязывался к потоку. «Сколько стоил этот продукт» посчитать было нельзя.

Эти тесты фиксируют:
  * цену модели (конфиг → публичный прайс → free → unknown);
  * деньги = вход x цена входа + выход x цена выхода;
  * привязку расхода к потоку (`bind_project`) и накопитель `llm_spend.json`;
  * строку расхода в отчёте и команду `factory cost`.
"""

from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace

from factory.config import ProviderSettings, Settings
from factory.llm import LLMClient, bind_project, current_project
from factory.llm.pricing import (
    PRICE_SOURCE_BUILTIN,
    PRICE_SOURCE_CONFIG,
    PRICE_SOURCE_FREE,
    PRICE_SOURCE_UNKNOWN,
    Price,
    builtin_price,
    price_line,
    resolve_price,
)
from factory.services.economics import (
    DAILY_USAGE_FILE,
    SPEND_FILE,
    ProjectSpend,
    SpendLedger,
    read_daily_usage,
    spend_line,
)

# --------------------------------------------------------------------- helpers


class _FakeResponse:
    status_code = 200
    text = ""

    def __init__(self, payload: dict):
        self._payload = payload

    def json(self) -> dict:
        return self._payload


class _FakeHTTP:
    """Заглушка httpx.Client: отдаёт один заранее заданный ответ, без сети."""

    def __init__(self, payload: dict):
        self.payload = payload
        self.calls: list[dict] = []

    def post(self, url, json=None, headers=None, timeout=None):  # noqa: A002
        self.calls.append({"url": url, "json": json, "headers": headers, "timeout": timeout})
        return _FakeResponse(self.payload)

    def close(self) -> None:
        return None


def _chat_payload(prompt_tokens: int = 1000, completion_tokens: int = 500) -> dict:
    return {
        "choices": [{"message": {"content": '{"ok": true}'}, "finish_reason": "stop"}],
        "usage": {
            "prompt_tokens": prompt_tokens,
            "completion_tokens": completion_tokens,
            "total_tokens": prompt_tokens + completion_tokens,
        },
    }


def _settings(tmp_path: Path, **kwargs) -> Settings:
    base = dict(
        env="test",
        llm_backend="real",
        gates_dir=str(tmp_path / "gates"),
        # data_root = <workdir_root>/.. — файлы расхода кладутся рядом с data/.
        workdir_root=str(tmp_path / "data" / "projects"),
        checkpoint_db_path=str(tmp_path / "data" / "ckpt.sqlite3"),
        deepseek=ProviderSettings(
            base_url="https://deepseek.local/v1",
            api_key="k",
            model="deepseek-chat",
            tier="paid",
        ),
    )
    base.update(kwargs)
    return Settings(**base)


def _client(tmp_path: Path, payload: dict | None = None, **kwargs) -> tuple[LLMClient, _FakeHTTP]:
    client = LLMClient(_settings(tmp_path, **kwargs))
    fake = _FakeHTTP(payload or _chat_payload())
    client._client = fake
    return client, fake


# ------------------------------------------------------------------ цена модели


def test_config_price_wins_over_builtin_table():
    price = resolve_price("deepseek-chat", tier="paid", input_usd=2.0, output_usd=8.0)
    assert price.source == PRICE_SOURCE_CONFIG
    assert (price.input_per_1m, price.output_per_1m) == (2.0, 8.0)


def test_builtin_price_used_when_operator_silent():
    price = resolve_price("deepseek-chat", tier="paid")
    assert price.source == PRICE_SOURCE_BUILTIN
    assert price.input_per_1m > 0
    assert price.output_per_1m > price.input_per_1m


def test_free_endpoint_is_known_zero_not_unknown():
    price = resolve_price("llama3.1:8b", tier="paid")
    assert price.source == PRICE_SOURCE_FREE
    assert price.known
    assert price.cost(1_000_000, 1_000_000) == 0.0


def test_free_tier_of_known_model_does_not_zero_out_price():
    """Tier free у платной модели (DeepSeek free-тир) — не повод считать ноль."""
    price = resolve_price("deepseek-chat", tier="free")
    assert price.source == PRICE_SOURCE_BUILTIN


def test_unknown_model_with_paid_tier_is_unknown():
    price = resolve_price("mystery-model-x", tier="paid")
    assert price.source == PRICE_SOURCE_UNKNOWN
    assert not price.known
    assert price.cost(10_000, 10_000) == 0.0


def test_free_tier_of_unknown_model_is_known_zero():
    price = resolve_price("mystery-model-x", tier="free")
    assert price.source == PRICE_SOURCE_FREE
    assert price.known


def test_cost_counts_prompt_and_completion_separately():
    price = Price(input_per_1m=0.27, output_per_1m=1.10, source=PRICE_SOURCE_BUILTIN)
    # 1000 * 0.27 + 500 * 1.10 = 270 + 550 = 820 -> $0.00082
    assert price.cost(1000, 500) == 0.00082


def test_negative_tokens_are_not_money():
    price = Price(input_per_1m=1.0, output_per_1m=1.0, source=PRICE_SOURCE_CONFIG)
    assert price.cost(-5, -5) == 0.0


def test_builtin_price_matches_by_substring_case_insensitive():
    assert builtin_price("DeepSeek-Chat-v3") is not None
    assert builtin_price("no-such-model") is None


def test_price_line_explains_source():
    assert "не настроена" in price_line(Price(source=PRICE_SOURCE_UNKNOWN))
    assert "бесплатно" in price_line(Price(0.0, 0.0, PRICE_SOURCE_FREE))
    assert "$0.27" in price_line(Price(0.27, 1.10, PRICE_SOURCE_BUILTIN))


# ------------------------------------------------------------- деньги в вызове


def test_real_chat_bills_prompt_and_completion(tmp_path):
    client, _fake = _client(tmp_path)
    try:
        resp = client.chat([{"role": "user", "content": "привет"}], provider="deepseek")
        # deepseek-chat: (0.27 / 1.10) за 1M -> 1000*0.27 + 500*1.10 = 0.00082
        assert resp.cost_usd == 0.00082
        usage = client.usage("deepseek")["deepseek"]
        assert usage.requests_used == 1
        assert usage.prompt_tokens == 1000
        assert usage.completion_tokens == 500
        assert usage.tokens_used == 1500
        assert usage.est_cost_usd == 0.00082
        assert usage.price_source == PRICE_SOURCE_BUILTIN
        assert client.spend_today_usd() == 0.00082
    finally:
        client.close()


def test_llm_usage_json_has_money_and_token_split(tmp_path):
    client, _fake = _client(tmp_path)
    try:
        client.chat([{"role": "user", "content": "привет"}], provider="deepseek")
    finally:
        client.close()
    raw = json.loads((tmp_path / "data" / DAILY_USAGE_FILE).read_text(encoding="utf-8"))
    prov = raw["providers"]["deepseek"]
    assert prov["est_cost_usd"] == 0.00082
    assert prov["prompt_tokens"] == 1000
    assert prov["completion_tokens"] == 500
    assert prov["price_source"] == PRICE_SOURCE_BUILTIN


def test_operator_price_from_settings_is_used_by_client(tmp_path):
    client, _fake = _client(
        tmp_path,
        deepseek=ProviderSettings(
            base_url="https://deepseek.local/v1",
            api_key="k",
            model="my-internal-model",
            tier="paid",
            enabled=True,
            cost_per_1m_input_usd=2.0,
            cost_per_1m_output_usd=6.0,
        ),
    )
    try:
        # 1M входа и 0 выхода -> ровно $2.0
        client._client = _FakeHTTP(_chat_payload(1_000_000, 0))
        resp = client.chat([{"role": "user", "content": "x"}], provider="deepseek")
        assert resp.cost_usd == 2.0
        assert client.price_for("deepseek").source == PRICE_SOURCE_CONFIG
    finally:
        client.close()


def test_unpriced_provider_records_unknown_source(tmp_path):
    client, _fake = _client(
        tmp_path,
        custom=ProviderSettings(
            base_url="https://gw.local/v1",
            api_key="k",
            model="mystery-model-x",
            tier="paid",
            enabled=True,
        ),
    )
    try:
        with bind_project("p1"):
            client.chat([{"role": "user", "content": "x"}], provider="custom")
        usage = client.usage("custom")["custom"]
        assert usage.est_cost_usd == 0.0
        assert usage.price_source == PRICE_SOURCE_UNKNOWN
        spend = client.spend_for_project("p1")
        assert spend is not None
        assert spend.unpriced_requests == 1
        assert not spend.cost_known
    finally:
        client.close()


# ------------------------------------------------------- привязка к потоку


def test_bind_project_restores_previous_value():
    assert current_project() == ""
    with bind_project("a"):
        assert current_project() == "a"
        with bind_project("b"):
            assert current_project() == "b"
        assert current_project() == "a"
    assert current_project() == ""


def test_data_root_is_parent_of_workdir(tmp_path):
    client, _fake = _client(tmp_path)
    try:
        assert client.data_root == tmp_path / "data"
    finally:
        client.close()


def test_bind_project_attributes_spend_to_thread(tmp_path):
    client, _fake = _client(tmp_path)
    try:
        with bind_project("real-10"):
            client.chat([{"role": "user", "content": "hi"}], provider="deepseek")
        spend = client.spend_for_project("real-10")
        assert spend is not None
        assert spend.requests == 1
        assert spend.prompt_tokens == 1000
        assert spend.completion_tokens == 500
        assert spend.tokens == 1500
        assert spend.est_cost_usd == 0.00082
        assert spend.cost_known
        assert spend.by_provider["deepseek"]["requests"] == 1
        assert (tmp_path / "data" / SPEND_FILE).exists()
    finally:
        client.close()


def test_spend_is_not_attributed_without_bind(tmp_path):
    client, _fake = _client(tmp_path)
    try:
        client.chat([{"role": "user", "content": "hi"}], provider="deepseek")
        assert client.spend_for_project("real-10") is None
        assert not (tmp_path / "data" / SPEND_FILE).exists()
    finally:
        client.close()


def test_spend_accumulates_per_project_separately(tmp_path):
    client, _fake = _client(tmp_path)
    try:
        with bind_project("real-10"):
            client.chat([{"role": "user", "content": "1"}], provider="deepseek")
            client.chat([{"role": "user", "content": "2"}], provider="deepseek")
        with bind_project("real-7"):
            client.chat([{"role": "user", "content": "3"}], provider="deepseek")
        p10 = client.spend_for_project("real-10")
        p7 = client.spend_for_project("real-7")
        assert p10 is not None and p7 is not None
        assert p10.requests == 2
        assert p7.requests == 1
        assert p10.tokens == 3000
        assert p7.tokens == 1500
        assert round(p10.est_cost_usd, 6) == round(0.00082 * 2, 6)
        assert client.spend_for_project("нет-такого") is None
    finally:
        client.close()


def test_graph_run_binds_project_for_every_llm_call(tmp_path):
    """FactoryGraph.run оборачивает прогон в bind_project (иначе расход ничей)."""
    from factory.graph import builder as builder_mod

    seen: list[str] = []
    original = builder_mod.bind_project

    def spy(project_id: str):
        seen.append(project_id)
        return original(project_id)

    g = builder_mod.FactoryGraph(
        Settings(
            env="test",
            llm_backend="mock",
            gates_dir=str(tmp_path / "gates"),
            workdir_root=str(tmp_path / "data" / "projects"),
            checkpoint_db_path=str(tmp_path / "data" / "ckpt.sqlite3"),
            feedback_enabled=False,
        )
    )
    try:
        g._run = lambda thread_id, initial=None: {  # type: ignore[method-assign]
            "project_id": thread_id,
            "spy": list(seen),
        }
        builder_mod.bind_project = spy  # type: ignore[assignment]
        try:
            g.run("real-10", initial={"project_id": "real-10"})
        finally:
            builder_mod.bind_project = original
        assert seen == ["real-10"]
    finally:
        g.close()


# --------------------------------------------------------------- накопитель


def test_ledger_add_and_read(tmp_path):
    ledger = SpendLedger(tmp_path)
    spend = ledger.add(
        "p1",
        provider="deepseek",
        prompt_tokens=1000,
        completion_tokens=500,
        cost_usd=0.00082,
        day="2026-12-20",
    )
    assert spend.requests == 1
    assert spend.tokens == 1500
    assert spend.first_date == "2026-12-20"
    assert spend.last_date == "2026-12-20"

    again = ledger.for_project("p1")
    assert again is not None
    assert again.est_cost_usd == 0.00082
    assert again.by_provider["deepseek"]["tokens"] == 1500


def test_ledger_sorts_by_cost_desc(tmp_path):
    ledger = SpendLedger(tmp_path)
    ledger.add("дешёвый", provider="deepseek", prompt_tokens=10, cost_usd=0.0001)
    ledger.add("дорогой", provider="deepseek", prompt_tokens=10_000, cost_usd=0.01)
    assert [s.project_id for s in ledger.all()] == ["дорогой", "дешёвый"]


def test_ledger_survives_broken_file(tmp_path):
    path = tmp_path / SPEND_FILE
    path.write_text("{это не json", encoding="utf-8")
    ledger = SpendLedger(tmp_path)
    assert ledger.for_project("p1") is None
    ledger.add("p1", provider="deepseek", prompt_tokens=10, cost_usd=0.001)
    payload = json.loads(path.read_text(encoding="utf-8"))
    assert payload["projects"]["p1"]["requests"] == 1
    assert payload["updated_at"]


def test_ledger_write_is_atomic_and_leaves_no_tmp(tmp_path):
    ledger = SpendLedger(tmp_path)
    ledger.add("p1", provider="deepseek", prompt_tokens=1, cost_usd=0.0)
    assert list(tmp_path.glob("*.tmp")) == []
    assert ledger.path.exists()


def test_ledger_marks_unpriced_requests(tmp_path):
    ledger = SpendLedger(tmp_path)
    ledger.add("p1", provider="custom", prompt_tokens=100, cost_usd=0.0, priced=False)
    spend = ledger.for_project("p1")
    assert spend is not None
    assert spend.unpriced_requests == 1
    assert not spend.cost_known
    assert spend.as_dict()["cost_known"] is False


def test_project_spend_roundtrip():
    spend = ProjectSpend(project_id="p1", requests=2, tokens=1500, est_cost_usd=0.001)
    restored = ProjectSpend.from_dict("p1", spend.as_dict())
    assert restored.requests == 2
    assert restored.tokens == 1500
    assert restored.est_cost_usd == 0.001


def test_read_daily_usage_tolerates_missing_and_broken(tmp_path):
    assert read_daily_usage(tmp_path) == {}
    (tmp_path / DAILY_USAGE_FILE).write_text("не json", encoding="utf-8")
    assert read_daily_usage(tmp_path) == {}
    (tmp_path / DAILY_USAGE_FILE).write_text(
        json.dumps({"date": "2026-12-20", "providers": {"deepseek": {"requests_used": 1}}}),
        encoding="utf-8",
    )
    data = read_daily_usage(tmp_path)
    assert data["date"] == "2026-12-20"


# ------------------------------------------------------------ строка отчёта


def test_spend_line_shows_money_and_tokens():
    spend = ProjectSpend(project_id="p1", requests=2, tokens=1500, est_cost_usd=0.0012)
    line = spend_line(spend)
    assert "Расход на LLM" in line
    assert "$0.0012" in line
    assert "1 500" in line
    assert "за 2 запроса" in line
    assert "оценка снизу" not in line


def test_requests_word_pluralizes_russian():
    from factory.services.economics import requests_word

    assert requests_word(1) == "запрос"
    assert requests_word(2) == "запроса"
    assert requests_word(5) == "запросов"
    assert requests_word(11) == "запросов"
    assert requests_word(21) == "запрос"
    assert requests_word(112) == "запросов"


def test_spend_line_warns_about_lower_bound_estimate():
    spend = ProjectSpend(project_id="p1", requests=2, tokens=1500, unpriced_requests=2)
    line = spend_line(spend)
    assert "оценка снизу" in line
    assert "COST_PER_1M" in line


def test_spend_line_compares_with_mrr():
    spend = ProjectSpend(project_id="p1", requests=1, tokens=10, est_cost_usd=0.01)
    assert "окупился" in spend_line(spend, mrr_usd=0.02)
    assert "пока нет" in spend_line(spend, mrr_usd=0.001)


# ----------------------------------------------------------------- отчёт узла


def _deps(tmp_path: Path, llm) -> object:
    from factory.graph.nodes import GraphDeps
    from factory.services.metrics import MetricsAggregator
    from factory.services.permissions import GateRegistry

    settings = Settings(
        env="test",
        llm_backend="mock",
        gates_dir=str(tmp_path / "gates"),
        workdir_root=str(tmp_path / "data" / "projects"),
        checkpoint_db_path=str(tmp_path / "data" / "ckpt.sqlite3"),
        feedback_enabled=False,
    )
    settings.ensure_dirs()
    return GraphDeps(
        gates=GateRegistry(settings),
        llm=llm,
        router=None,
        reality=None,
        notion=None,
        notify=SimpleNamespace(notify_gate=lambda *a, **k: None),
        workdir_root=str(settings.workdir_root),
        metrics=MetricsAggregator(settings.workdir_root),
    )


def test_reporting_node_adds_llm_cost_line(tmp_path):
    from factory.graph.nodes import reporting_node

    settings = Settings(
        env="test",
        llm_backend="mock",
        gates_dir=str(tmp_path / "gates"),
        workdir_root=str(tmp_path / "data" / "projects"),
        checkpoint_db_path=str(tmp_path / "data" / "ckpt.sqlite3"),
        feedback_enabled=False,
    )
    settings.ensure_dirs()
    llm = LLMClient(settings)
    spend = ProjectSpend(
        project_id="p1",
        requests=3,
        prompt_tokens=1000,
        completion_tokens=500,
        tokens=1500,
        est_cost_usd=0.0012,
        first_date="2026-12-20",
        last_date="2026-12-20",
    )
    llm.spend_for_project = lambda pid: spend  # type: ignore[method-assign]
    deps = _deps(tmp_path, llm)
    try:
        out = reporting_node({"project_id": "p1"}, deps)
    finally:
        llm.close()

    assert out["llm_spend"]["est_cost_usd"] == 0.0012
    assert "Расход на LLM" in out["latest_report"]
    gates = deps.gates.list_gates(project_id="p1")
    assert any((g.context or {}).get("economics", {}).get("est_cost_usd") == 0.0012 for g in gates)


def test_state_declares_llm_spend_field():
    """LangGraph выбрасывает ключи, которых нет в схеме состояния."""
    from factory.graph.state import FactoryState

    assert "llm_spend" in FactoryState.__annotations__


def test_phases_from_state_survives_state_without_idea():
    """reporting_node вызывается и на состоянии без идеи — падать нельзя."""
    from factory.graph.nodes import _phases_from_state

    assert _phases_from_state({"project_id": "p1"}) == []
    assert _phases_from_state({"shortlisted": []}) == []


def test_reporting_node_without_spend_has_no_cost_line(tmp_path):
    from factory.graph.nodes import reporting_node

    settings = Settings(
        env="test",
        llm_backend="mock",
        gates_dir=str(tmp_path / "gates"),
        workdir_root=str(tmp_path / "data" / "projects"),
        checkpoint_db_path=str(tmp_path / "data" / "ckpt.sqlite3"),
        feedback_enabled=False,
    )
    settings.ensure_dirs()
    llm = LLMClient(settings)
    deps = _deps(tmp_path, llm)
    try:
        out = reporting_node({"project_id": "p1"}, deps)
    finally:
        llm.close()

    assert out["llm_spend"] is None
    assert "Расход на LLM" not in out["latest_report"]


# ---------------------------------------------------------------------- CLI


def test_cli_cost_json_shows_daily_and_projects(tmp_path, monkeypatch):
    from typer.testing import CliRunner

    from factory.cli import app as cli_app
    from factory.config import clear_settings_cache

    data = tmp_path / "data"
    data.mkdir(parents=True)
    (data / DAILY_USAGE_FILE).write_text(
        json.dumps(
            {
                "date": "2026-12-20",
                "providers": {
                    "deepseek": {
                        "requests_used": 13,
                        "tokens_used": 13970,
                        "prompt_tokens": 10000,
                        "completion_tokens": 3970,
                        "est_cost_usd": 0.007,
                        "price_source": "builtin",
                    }
                },
            }
        ),
        encoding="utf-8",
    )
    SpendLedger(data).add(
        "real-10",
        provider="deepseek",
        prompt_tokens=1000,
        completion_tokens=500,
        cost_usd=0.00082,
        day="2026-12-20",
    )
    monkeypatch.setenv("FACTORY_WORKDIR_ROOT", str(data / "projects"))
    clear_settings_cache()
    try:
        result = CliRunner().invoke(cli_app, ["cost", "--json"])
        assert result.exit_code == 0, result.output
        payload = json.loads(result.output[result.output.index("{"):])
        assert payload["daily"]["date"] == "2026-12-20"
        assert payload["daily"]["providers"]["deepseek"]["est_cost_usd"] == 0.007
        assert payload["projects"][0]["project_id"] == "real-10"
        assert payload["projects"][0]["est_cost_usd"] == 0.00082

        by_project = CliRunner().invoke(cli_app, ["cost", "--project", "real-10", "--json"])
        assert by_project.exit_code == 0, by_project.output
        one = json.loads(by_project.output[by_project.output.index("{"):])
        assert one["project_id"] == "real-10"
        assert one["tokens"] == 1500

        missing = CliRunner().invoke(cli_app, ["cost", "--project", "нет-такого"])
        assert missing.exit_code == 1
    finally:
        clear_settings_cache()


def test_cli_cost_human_output_mentions_price_source(tmp_path, monkeypatch):
    from typer.testing import CliRunner

    from factory.cli import app as cli_app
    from factory.config import clear_settings_cache

    data = tmp_path / "data"
    data.mkdir(parents=True)
    (data / DAILY_USAGE_FILE).write_text(
        json.dumps(
            {
                "date": "2026-12-20",
                "providers": {
                    "deepseek": {
                        "requests_used": 2,
                        "tokens_used": 1500,
                        "prompt_tokens": 1000,
                        "completion_tokens": 500,
                        "est_cost_usd": 0.00082,
                        "price_source": "builtin",
                    }
                },
            }
        ),
        encoding="utf-8",
    )
    SpendLedger(data).add(
        "real-10", provider="deepseek", prompt_tokens=1000, completion_tokens=500,
        cost_usd=0.00082, day="2026-12-20",
    )
    monkeypatch.setenv("FACTORY_WORKDIR_ROOT", str(data / "projects"))
    clear_settings_cache()
    try:
        result = CliRunner().invoke(cli_app, ["cost"])
        assert result.exit_code == 0, result.output
        assert "deepseek" in result.output
        assert "real-10" in result.output
        assert "builtin" in result.output
    finally:
        clear_settings_cache()
