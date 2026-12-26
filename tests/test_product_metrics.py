"""L73: продуктовые метрики — TTFV, retention 7/30, win rate, себестоимость, оплата.

Три правила, без которых метрика врёт:

* **неизвестность не равна нулю** — где данных ещё нет, там `available=false`
  и `None`, а не 0% и не «$0.00»;
* **знаменатель честный** — retention считается только по аккаунтам, которым
  уже исполнилось 7 (30) дней, win rate — только по записанным стартам, цена
  релиза — только по релизам с известным расходом;
* **журнал не роняет продукт** — битая строка, незнакомый вид события и
  недоступный диск теряют статистику, но не забег и не запрос.
"""

from __future__ import annotations

import json
import time
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from factory.config import Settings
from factory.services import product_metrics as pm
from factory.services.accounts import Account, AccountStore
from factory.services.billing import BillingLedger
from factory.services.economics import SpendLedger

DAY = timedelta(days=1)


def _settings(tmp_path: Path, **extra: object) -> Settings:
    """Настройки с журналом в tmp: рабочий `data/` тесты не трогают."""
    s = Settings(
        env="test",
        gates_dir=str(tmp_path / "gates"),
        workdir_root=str(tmp_path / "projects"),
        checkpoint_db_path=str(tmp_path / "ckpt.sqlite3"),
        product_events_path=str(tmp_path / "events.jsonl"),
        accounts_path=str(tmp_path / "accounts.json"),
        billing_path=str(tmp_path / "billing.json"),
        **extra,
    )
    s.ensure_dirs()
    return s


def _account(slug: str, *, age_days: int, login_days: int | None = None) -> Account:
    born = datetime.now(UTC) - timedelta(days=age_days)
    login = ""
    if login_days is not None:
        login = (datetime.now(UTC) - timedelta(days=login_days)).isoformat(timespec="seconds")
    return Account(
        slug=slug,
        email=f"{slug}@example.com",
        created_at=born.isoformat(timespec="seconds"),
        last_login_at=login,
    )


# ------------------------------------------------------------------ журнал


class TestJournal:
    def test_record_writes_one_json_line(self, tmp_path):
        s = _settings(tmp_path)
        assert pm.record(s, pm.RUN_STARTED, account="Acme", project_id="p1") is True
        lines = pm.path_of(s).read_text(encoding="utf-8").splitlines()
        assert len(lines) == 1
        assert '"kind": "run_started"' in lines[0]

    def test_record_lowercases_account_and_truncates_ids(self, tmp_path):
        s = _settings(tmp_path)
        pm.record(s, pm.RUN_STARTED, account="  ACME  ", project_id="x" * 500)
        event = pm.load(s)[0]
        assert event.account == "acme"
        assert len(event.project_id) == pm.MAX_ID_LENGTH

    def test_unknown_kind_is_rejected_and_not_written(self, tmp_path):
        s = _settings(tmp_path)
        assert pm.record(s, "signup", project_id="p1") is False
        assert pm.load(s) == []

    def test_load_skips_broken_lines_and_alien_kinds(self, tmp_path):
        s = _settings(tmp_path)
        path = pm.path_of(s)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(
            "\n".join([
                "{не json",
                '["не", "объект"]',
                '{"ts": "2026-01-01T10:00:00+00:00", "kind": "signup"}',
                '{"ts": "", "kind": "run_started", "project_id": "no-ts"}',
                '{"ts": "2026-01-01T10:00:00+00:00", "kind": "released", "project_id": "ok"}',
            ]) + "\n",
            encoding="utf-8",
        )
        events = pm.load(s)
        assert [e.project_id for e in events] == ["ok"]

    def test_load_missing_file_is_empty(self, tmp_path):
        assert pm.load(_settings(tmp_path)) == []

    def test_record_never_raises_on_unwritable_path(self, tmp_path):
        s = _settings(tmp_path)
        blocker = tmp_path / "blocked"
        blocker.write_text("файл, а не каталог", encoding="utf-8")
        s.product_events_path = blocker / "events.jsonl"
        assert pm.record_run_started(s, "p1") is False

    def test_limit_returns_the_freshest_events(self, tmp_path):
        s = _settings(tmp_path)
        for i in range(5):
            pm.record_run_started(s, f"p{i}")
        events = pm.load(s, limit=2)
        assert [e.project_id for e in events] == ["p3", "p4"]

    def test_helpers_write_the_three_funnel_kinds(self, tmp_path):
        s = _settings(tmp_path)
        pm.record_run_started(s, "p1", account="acme")
        pm.record_preview_ready(s, "p1", 12.5, account="acme")
        pm.record_released(s, "p1", account="acme")
        kinds = [e.kind for e in pm.load(s)]
        assert kinds == [pm.RUN_STARTED, pm.PREVIEW_READY, pm.RELEASED]

    def test_path_of_falls_back_to_default(self):
        assert pm.path_of(object()) == pm.DEFAULT_PATH


# ------------------------------------------------------------------ TTFV


class TestTtfv:
    def test_no_previews_means_unknown(self):
        block = pm.ttfv([])
        assert block["available"] is False
        assert block["median_s"] is None and block["p90_s"] is None

    def test_median_p90_and_max(self):
        events = [
            pm.Event(ts="2026-01-01T10:00:00+00:00", kind=pm.PREVIEW_READY, value=v)
            for v in (2.0, 4.0, 6.0)
        ]
        block = pm.ttfv(events)
        assert block == {
            "runs": 3, "median_s": 4.0, "p90_s": 6.0, "max_s": 6.0, "available": True,
        }

    def test_zero_and_negative_samples_are_ignored(self):
        events = [
            pm.Event(ts="2026-01-01T10:00:00+00:00", kind=pm.PREVIEW_READY, value=0.0),
            pm.Event(ts="2026-01-01T10:00:00+00:00", kind=pm.PREVIEW_READY, value=-3.0),
        ]
        assert pm.ttfv(events)["available"] is False


# ------------------------------------------------------------------ win rate


def _event(kind: str, project_id: str, *, account: str = "") -> pm.Event:
    return pm.Event(
        ts="2026-01-01T10:00:00+00:00", kind=kind, account=account, project_id=project_id,
    )


class TestWinRate:
    def test_no_runs_means_unknown(self):
        block = pm.win_rate([])
        assert block["available"] is False and block["rate"] is None

    def test_started_without_release_is_zero_but_available(self):
        block = pm.win_rate([_event(pm.RUN_STARTED, "p1")])
        assert block["runs"] == 1 and block["released"] == 0
        assert block["rate"] == 0.0 and block["available"] is True

    def test_repeated_events_count_once_per_project(self):
        events = [
            _event(pm.RUN_STARTED, "p1"),
            _event(pm.RUN_STARTED, "p1"),
            _event(pm.RELEASED, "p1"),
            _event(pm.RELEASED, "p1"),
        ]
        block = pm.win_rate(events)
        assert block["runs"] == 1 and block["released"] == 1 and block["rate"] == 1.0

    def test_one_of_two_runs_released(self):
        events = [
            _event(pm.RUN_STARTED, "p1"),
            _event(pm.RUN_STARTED, "p2"),
            _event(pm.RELEASED, "p1"),
        ]
        assert pm.win_rate(events)["rate"] == 0.5

    def test_orphan_releases_are_reported_not_counted(self):
        """Релиз из CLI без записанного старта не делает win rate 100%."""
        events = [_event(pm.RUN_STARTED, "p1"), _event(pm.RELEASED, "cli-only")]
        block = pm.win_rate(events)
        assert block["runs"] == 1 and block["released"] == 0
        assert block["orphan_releases"] == 1


# ---------------------------------------------------------------- воронка (L91)


class TestFunnel:
    def test_no_runs_means_unknown(self):
        block = pm.funnel([])
        assert block["available"] is False
        assert block["publish_rate"] is None and block["preview_rate"] is None

    def test_a_started_run_without_any_preview_is_zero_not_unknown(self):
        block = pm.funnel([_event(pm.RUN_STARTED, "p1")])
        assert block["started"] == 1 and block["previewed"] == 0
        assert block["preview_rate"] == 0.0 and block["publish_rate"] == 0.0
        assert block["publish_of_preview"] is None

    def test_first_paint_counts_as_a_preview(self):
        events = [_event(pm.RUN_STARTED, "p1"), _event(pm.FIRST_PAINT, "p1")]
        block = pm.funnel(events)
        assert block["previewed"] == 1
        assert block["preview_rate"] == 1.0
        assert block["publish_rate"] == 0.0

    def test_preview_and_release_are_counted_per_project(self):
        events = [
            _event(pm.RUN_STARTED, "p1"),
            _event(pm.RUN_STARTED, "p2"),
            _event(pm.PREVIEW_READY, "p1"),
            _event(pm.PREVIEW_READY, "p1"),
            _event(pm.PREVIEW_READY, "p2"),
            _event(pm.RELEASED, "p1"),
        ]
        block = pm.funnel(events)
        assert block["started"] == 2 and block["previewed"] == 2
        assert block["released"] == 1
        assert block["preview_rate"] == 1.0
        assert block["publish_rate"] == 0.5
        assert block["publish_of_preview"] == 0.5

    def test_a_release_without_a_start_is_not_in_the_funnel(self):
        events = [_event(pm.RUN_STARTED, "p1"), _event(pm.RELEASED, "cli-only")]
        block = pm.funnel(events)
        assert block["started"] == 1 and block["released"] == 0


# ------------------------------------------------------------------ retention


class TestRetention:
    def test_no_cohort_means_unknown(self):
        block = pm.retention([], [_account("fresh", age_days=1)])
        assert block["d7"]["available"] is False and block["d7"]["rate"] is None
        assert block["d30"]["available"] is False

    def test_account_must_be_older_than_the_window(self, tmp_path):
        """Аккаунт младше 7 дней — не «провал», а неизвестность."""
        accounts = [_account("young", age_days=3), _account("old", age_days=40)]
        block = pm.retention([], accounts)
        assert block["d7"]["eligible"] == 1
        assert block["d30"]["eligible"] == 1

    def test_activity_after_the_edge_keeps_the_account(self):
        now = datetime.now(UTC)
        events = [
            pm.Event(
                ts=(now - 2 * DAY).isoformat(timespec="seconds"),
                kind=pm.RUN_STARTED,
                account="old",
                project_id="p1",
            ),
        ]
        block = pm.retention(events, [_account("old", age_days=40)], now=now)
        assert block["d7"]["retained"] == 1 and block["d7"]["rate"] == 1.0

    def test_activity_before_the_edge_does_not_count(self):
        now = datetime.now(UTC)
        # Аккаунту 40 дней, активность была 39 дней назад — это первый день,
        # а не возврат на 7-й.
        events = [
            pm.Event(
                ts=(now - 39 * DAY).isoformat(timespec="seconds"),
                kind=pm.RUN_STARTED,
                account="old",
                project_id="p1",
            ),
        ]
        block = pm.retention(events, [_account("old", age_days=40)], now=now)
        assert block["d7"]["retained"] == 0 and block["d7"]["rate"] == 0.0

    def test_retention_counts_d7_and_d30_separately(self):
        now = datetime.now(UTC)
        # Возврат на 15-й день: для окна 7 он есть, для окна 30 — ещё рано.
        events = [
            pm.Event(
                ts=(now - 25 * DAY).isoformat(timespec="seconds"),
                kind=pm.RUN_STARTED,
                account="old",
                project_id="p1",
            ),
        ]
        block = pm.retention(events, [_account("old", age_days=40)], now=now)
        assert block["d7"]["retained"] == 1
        assert block["d30"]["retained"] == 0
        assert block["d30"]["eligible"] == 1

    def test_fresh_account_is_not_a_cohort_even_when_it_paid(self, tmp_path):
        """Аккаунт завёлся сегодня и оплатил сегодня — это не возврат."""
        s = _settings(tmp_path)
        store = AccountStore(Path(s.accounts_path))
        account = store.ensure("new@example.com")
        assert account is not None
        BillingLedger(Path(s.billing_path)).record(
            "cs_1", slug=account.slug, credits=5, amount_total=999,
        )
        snap = pm.snapshot(s)
        assert snap["retention"]["d7"]["eligible"] == 0
        assert snap["retention"]["d7"]["available"] is False

    def test_last_login_counts_as_activity_in_the_snapshot(self, tmp_path):
        """Вход в кабинет — тоже возврат: `last_login_at` идёт в активность."""
        s = _settings(tmp_path)
        now = datetime.now(UTC)
        Path(s.accounts_path).write_text(
            json.dumps({
                "accounts": {
                    "old": {
                        "slug": "old",
                        "email": "old@example.com",
                        "api_key": "k",
                        "credits": 0,
                        "created_at": (now - 40 * DAY).isoformat(timespec="seconds"),
                        "last_login_at": (now - 3 * DAY).isoformat(timespec="seconds"),
                    },
                },
                "tokens": {},
            }),
            encoding="utf-8",
        )
        snap = pm.snapshot(s)
        assert snap["retention"]["d7"]["retained"] == 1
        assert snap["payment"]["accounts"] == 1

    def test_paid_account_is_also_retained_without_a_login(self, tmp_path):
        s = _settings(tmp_path)
        accounts = [_account("old", age_days=40)]
        BillingLedger(Path(s.billing_path)).record("cs_1", slug="old", credits=1)
        extra = pm._payment_activity(s)
        block = pm.retention([], accounts, extra_activity=extra)
        assert block["d7"]["retained"] == 1

    def test_blank_slugs_and_broken_dates_are_skipped(self):
        accounts = [
            Account(slug="", email="x@example.com", created_at="2020-01-01T00:00:00+00:00"),
            Account(slug="broken", email="y@example.com", created_at="вчера"),
        ]
        block = pm.retention([], accounts)
        assert block["d7"]["eligible"] == 0


# ------------------------------------------------------------------ себестоимость


class TestCost:
    def test_no_spend_means_unknown(self, tmp_path):
        block = pm.cost(_settings(tmp_path), [])
        assert block["available"] is False
        assert block["avg_usd"] is None and block["avg_per_release_usd"] is None

    def test_total_and_average_per_run(self, tmp_path):
        s = _settings(tmp_path)
        ledger = SpendLedger(Path(s.workdir_root).parent)
        ledger.add("p1", provider="mock", cost_usd=0.5)
        ledger.add("p2", provider="mock", cost_usd=0.25)
        block = pm.cost(s, [])
        assert block["runs"] == 2
        assert block["total_usd"] == 0.75
        assert block["avg_usd"] == 0.375
        assert block["known"] is True

    def test_average_per_release_uses_releases_with_known_spend(self, tmp_path):
        s = _settings(tmp_path)
        ledger = SpendLedger(Path(s.workdir_root).parent)
        ledger.add("p1", provider="mock", cost_usd=0.5)
        ledger.add("p2", provider="mock", cost_usd=0.25)
        events = [
            _event(pm.RELEASED, "p1"),
            _event(pm.RELEASED, "ghost"),  # релиз без записи о расходе
        ]
        block = pm.cost(s, events)
        assert block["releases_total"] == 2
        assert block["released"] == 1
        assert block["cost_released_usd"] == 0.5
        assert block["avg_per_release_usd"] == 0.5

    def test_unpriced_calls_are_flagged(self, tmp_path):
        s = _settings(tmp_path)
        SpendLedger(Path(s.workdir_root).parent).add(
            "p1", provider="custom", cost_usd=0.1, priced=False,
        )
        block = pm.cost(s, [])
        assert block["unpriced_requests"] == 1
        assert block["known"] is False


# ------------------------------------------------------------------ оплата


class TestPayment:
    def test_no_payments_means_unknown(self, tmp_path):
        block = pm.payment(_settings(tmp_path), [_account("a1", age_days=1)])
        assert block["available"] is False
        assert block["rate"] is None and block["payments"] == 0

    def test_paid_accounts_over_all_accounts(self, tmp_path):
        s = _settings(tmp_path)
        accounts = [_account("a1", age_days=1), _account("a2", age_days=1)]
        ledger = BillingLedger(Path(s.billing_path))
        ledger.record("cs_1", slug="a1", credits=10, amount_total=1900)
        ledger.record("cs_2", slug="a1", credits=10, amount_total=1900)
        block = pm.payment(s, accounts)
        assert block["accounts"] == 2
        assert block["payers"] == 1
        assert block["paid_accounts"] == 1
        assert block["rate"] == 0.5
        assert block["payments"] == 2
        assert block["credits"] == 20
        assert block["revenue_cents"] == 3800

    def test_payer_outside_the_accounts_is_not_the_conversion(self, tmp_path):
        s = _settings(tmp_path)
        BillingLedger(Path(s.billing_path)).record("cs_1", slug="stranger", credits=1)
        block = pm.payment(s, [_account("a1", age_days=1)])
        assert block["payers"] == 1
        assert block["paid_accounts"] == 0
        assert block["rate"] == 0.0


# ------------------------------------------------------------------ снимок и отчёт


class TestSnapshot:
    def test_snapshot_has_all_five_answers_and_counters(self, tmp_path):
        s = _settings(tmp_path)
        pm.record_run_started(s, "p1", account="acme")
        pm.record_preview_ready(s, "p1", 8.0, account="acme")
        snap = pm.snapshot(s)
        for key in (
            "ttfv", "first_paint", "win_rate", "funnel", "retention", "cost", "payment",
            "events",
        ):
            assert key in snap
        assert snap["events"]["total"] == 2
        assert snap["events"]["kinds"] == {pm.RUN_STARTED: 1, pm.PREVIEW_READY: 1}
        assert snap["events"]["last_ts"].startswith("20")

    def test_as_lines_says_unknown_without_data(self, tmp_path):
        text = "\n".join(pm.as_lines(pm.snapshot(_settings(tmp_path))))
        assert "TTFV: замеров нет" in text
        assert "Win rate: забегов нет" in text
        assert "Воронка: забегов нет" in text
        assert "Retention D7: когорты нет" in text
        assert "Себестоимость: расхода LLM ещё нет" in text
        assert "Оплата: платежей нет" in text

    def test_as_lines_quotes_real_numbers(self, tmp_path):
        s = _settings(tmp_path)
        pm.record_run_started(s, "p1", account="acme")
        pm.record_preview_ready(s, "p1", 6.0, account="acme")
        pm.record_released(s, "p1", account="acme")
        text = "\n".join(pm.as_lines(pm.snapshot(s)))
        assert "медиана 6.0 c" in text
        assert "1 из 1 забегов" in text
        assert "Воронка: превью у 1 из 1 забегов (100.0%)" in text
        assert "в свет — 1 (100.0%)" in text
        assert "Событий в журнале: 3" in text


# ------------------------------------------------------------------ API и узлы


@pytest.fixture()
def client(tmp_path, monkeypatch):
    monkeypatch.setenv("FACTORY_ENV", "test")
    monkeypatch.setenv("FACTORY_LLM_BACKEND", "mock")
    monkeypatch.setenv("FACTORY_AUTO_APPROVE_GATES", "false")
    monkeypatch.setenv("FACTORY_CHECKPOINT_DB_PATH", str(tmp_path / "ckpt.sqlite3"))
    monkeypatch.setenv("FACTORY_WORKDIR_ROOT", str(tmp_path / "projects"))
    monkeypatch.setenv("FACTORY_GATES_DIR", str(tmp_path / "gates"))
    monkeypatch.setenv("FACTORY_PRODUCT_EVENTS_PATH", str(tmp_path / "events.jsonl"))
    monkeypatch.setenv("FACTORY_ACCOUNTS_PATH", str(tmp_path / "accounts.json"))
    monkeypatch.setenv("FACTORY_BILLING_PATH", str(tmp_path / "billing.json"))
    monkeypatch.chdir(tmp_path)

    from factory.config import clear_settings_cache

    clear_settings_cache()
    from fastapi.testclient import TestClient

    from factory.web.app import app

    with TestClient(app) as tc:
        yield tc
    clear_settings_cache()


def _events(tmp_path: Path) -> list[pm.Event]:
    return pm.load(_settings(tmp_path))


class TestApi:
    def test_endpoint_is_honest_on_an_empty_install(self, client):
        r = client.get("/api/product/metrics")
        assert r.status_code == 200
        body = r.json()
        assert body["ttfv"]["available"] is False
        assert body["win_rate"]["rate"] is None
        assert body["retention"]["d30"]["eligible"] == 0
        assert body["payment"]["available"] is False
        assert body["events"]["total"] == 0

    def test_run_thread_records_the_start(self, client, tmp_path):
        r = client.post("/api/threads/run", json={"thread_id": "pm-run", "brief": "тест"})
        assert r.status_code == 200
        kinds = [e.kind for e in _events(tmp_path)]
        assert pm.RUN_STARTED in kinds

    def test_quickstart_records_the_start_and_the_preview(self, client, tmp_path, monkeypatch):
        from factory.services import quickstart as qs

        monkeypatch.setattr(qs, "preview_entry", lambda root, pid: "index.html")
        r = client.post("/api/quickstart", json={"idea": "Страница записи", "thread_id": "pm-qs"})
        assert r.status_code == 202
        job_id = r.json()["job_id"]
        for _ in range(240):
            if client.get(f"/api/jobs/{job_id}").json()["status"] in ("done", "error"):
                break
            time.sleep(0.1)

        events = _events(tmp_path)
        kinds = [e.kind for e in events]
        assert pm.RUN_STARTED in kinds
        assert pm.PREVIEW_READY in kinds
        preview = next(e for e in events if e.kind == pm.PREVIEW_READY)
        assert preview.project_id == "pm-qs"
        assert preview.value >= 0

    def test_endpoint_counts_what_the_run_wrote(self, client, tmp_path):
        client.post("/api/threads/run", json={"thread_id": "pm-run2", "brief": "тест"})
        body = client.get("/api/product/metrics").json()
        assert body["events"]["total"] >= 1
        assert body["win_rate"]["runs"] >= 1

    def test_spa_shows_the_product_metrics(self, client):
        html = client.get("/").text
        assert "Product metrics (L73)" in html
        assert "/api/product/metrics" in html
        assert "product-kv" in html


def test_release_node_records_the_release(tmp_path):
    """Релиз в свет — числитель win rate: пишет сам узел `release_node`."""
    from types import SimpleNamespace

    from factory.graph.nodes import release_node

    settings = _settings(tmp_path)
    deps = SimpleNamespace(
        gates=SimpleNamespace(load=lambda gate_id: None),
        llm=SimpleNamespace(settings=settings),
        workdir_root=str(tmp_path / "projects"),
        notify=None,
    )
    out = release_node(
        {
            "project_id": "pm-rel",
            "deploy_result": {"ok": True, "dry_run": False, "url": "https://pm.dev"},
        },
        deps,
    )
    assert out["phase"] == "release"
    kinds = [e.kind for e in pm.load(settings)]
    assert pm.RELEASED in kinds


def test_release_node_does_not_record_without_a_release(tmp_path):
    """Сухой прогон деплоя — не выход в свет и не релиз в метрике."""
    from types import SimpleNamespace

    from factory.graph.nodes import release_node

    settings = _settings(tmp_path)
    deps = SimpleNamespace(
        gates=SimpleNamespace(load=lambda gate_id: None),
        llm=SimpleNamespace(settings=settings),
        workdir_root=str(tmp_path / "projects"),
        notify=None,
    )
    out = release_node(
        {"project_id": "pm-dry", "deploy_result": {"ok": True, "dry_run": True}},
        deps,
    )
    assert out["phase"] == "awaiting_release"
    assert pm.load(settings) == []


# ------------------------------------------------------------------ CLI


def test_cli_product_metrics_prints_the_blocks(tmp_path, monkeypatch):
    from typer.testing import CliRunner

    from factory.cli import app as cli_app

    monkeypatch.setenv("FACTORY_ENV", "test")
    monkeypatch.setenv("FACTORY_WORKDIR_ROOT", str(tmp_path / "projects"))
    monkeypatch.setenv("FACTORY_GATES_DIR", str(tmp_path / "gates"))
    monkeypatch.setenv("FACTORY_CHECKPOINT_DB_PATH", str(tmp_path / "ckpt.sqlite3"))
    monkeypatch.setenv("FACTORY_PRODUCT_EVENTS_PATH", str(tmp_path / "events.jsonl"))
    monkeypatch.setenv("FACTORY_ACCOUNTS_PATH", str(tmp_path / "accounts.json"))
    monkeypatch.setenv("FACTORY_BILLING_PATH", str(tmp_path / "billing.json"))
    monkeypatch.chdir(tmp_path)

    from factory.config import clear_settings_cache

    clear_settings_cache()
    res = CliRunner().invoke(cli_app, ["product-metrics"])
    clear_settings_cache()
    assert res.exit_code == 0, res.output
    assert "Продуктовые метрики" in res.output
    assert "TTFV: замеров нет" in res.output
