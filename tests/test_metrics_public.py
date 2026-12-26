"""L79: «числа фабрики наружу» — публичная страница метрик и её методика.

Три правила страницы:

* **наружу — только доли и средние**: ни пути к журналу на диске, ни выручки, ни
  числа аккаунтов, ни абсолютного расхода — отсекает `public_snapshot`;
* **неизвестность не равна нулю**: где данных нет, там «данных нет», а не «0 %»;
* **числа без методики — реклама**: у каждой строки есть «как считаем», и тот же
  текст с честными границами лежит на странице рядом с числом.
"""

from __future__ import annotations

import copy
import json
from html import escape
from pathlib import Path

import pytest

from factory.config import Settings
from factory.services import metrics_public as mp
from factory.services import product_metrics as pm

BADGE = "Сделано в AI Factory"
FACTORY = "https://factory.example.com"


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


def _snap(**over: object) -> dict:
    """Полный снимок L73 с данными: из него публичный отсекает внутреннее."""
    base: dict = {
        "generated_at": "2026-01-02T03:04:05+00:00",
        "ttfv": {
            "available": True,
            "runs": 3,
            "median_s": 6.0,
            "p90_s": 8.0,
            "max_s": 9.5,
        },
        "first_paint": {
            "available": True,
            "runs": 2,
            "median_s": 1.5,
            "p90_s": 2.0,
            "max_s": 2.5,
        },
        "win_rate": {
            "available": True,
            "runs": 4,
            "released": 1,
            "orphan_releases": 1,
            "rate": 0.25,
        },
        "funnel": {
            "available": True,
            "started": 4,
            "previewed": 2,
            "released": 1,
            "preview_rate": 0.5,
            "publish_rate": 0.25,
            "publish_of_preview": 0.5,
        },
        "retention": {
            "d7": {"days": 7, "eligible": 5, "retained": 2, "rate": 0.4, "available": True},
            "d30": {"days": 30, "eligible": 0, "retained": 0, "rate": None, "available": False},
        },
        "cost": {
            "runs": 2,
            "total_usd": 0.0246,
            "avg_usd": 0.0123,
            "released": 1,
            "releases_total": 2,
            "cost_released_usd": 0.02,
            "avg_per_release_usd": 0.02,
            "unpriced_requests": 0,
            "known": True,
            "available": True,
        },
        "payment": {
            "accounts": 3,
            "payers": 2,
            "paid_accounts": 2,
            "rate": 0.5,
            "payments": 2,
            "credits": 4,
            "revenue_cents": 1990,
            "available": True,
        },
        "events": {
            "total": 7,
            "kinds": {"run_started": 3, "released": 1},
            "last_ts": "2026-01-01T10:00:00+00:00",
            "path": "/var/data/product_events.jsonl",
        },
    }
    base.update(over)
    return base


def _empty_snap() -> dict:
    """Снимок пустой установки: везде неизвестность, а не ноль."""
    return {
        "generated_at": "2026-01-02T03:04:05+00:00",
        "ttfv": {"available": False, "runs": 0, "median_s": None, "p90_s": None, "max_s": None},
        "first_paint": {
            "available": False, "runs": 0, "median_s": None, "p90_s": None, "max_s": None,
        },
        "win_rate": {"available": False, "runs": 0, "released": 0, "rate": None},
        "funnel": {
            "available": False,
            "started": 0,
            "previewed": 0,
            "released": 0,
            "preview_rate": None,
            "publish_rate": None,
            "publish_of_preview": None,
        },
        "retention": {
            "d7": {"days": 7, "eligible": 0, "retained": 0, "rate": None, "available": False},
            "d30": {"days": 30, "eligible": 0, "retained": 0, "rate": None, "available": False},
        },
        "cost": {
            "available": False,
            "runs": 0,
            "avg_usd": None,
            "avg_per_release_usd": None,
            "released": 0,
            "known": True,
        },
        "payment": {"available": False, "rate": None},
        "events": {"total": 0, "last_ts": ""},
    }


# ------------------------------------------------------------- канонический адрес


class TestCanonical:
    def test_public_path_is_metrics(self):
        assert mp.PUBLIC_PATH == "/metrics"

    def test_canonical_is_base_plus_path(self):
        assert mp.canonical_url(FACTORY) == f"{FACTORY}/metrics"

    def test_trailing_slash_of_base_is_trimmed(self):
        assert mp.canonical_url(f"{FACTORY}/") == f"{FACTORY}/metrics"

    def test_no_base_means_no_canonical(self):
        assert mp.canonical_url() == ""
        assert mp.canonical_url("") == ""
        assert mp.canonical_url(None) == ""


# --------------------------------------------------------------- публичный снимок


class TestPublicSnapshot:
    def test_keeps_dates_and_shares(self):
        pub = mp.public_snapshot(_snap())
        assert pub["generated_at"] == "2026-01-02T03:04:05+00:00"
        assert pub["ttfv"]["median_s"] == 6.0
        assert pub["win_rate"]["rate"] == 0.25
        assert pub["retention"]["d7"]["rate"] == 0.4
        assert pub["cost"]["avg_usd"] == 0.0123
        assert pub["payment"]["rate"] == 0.5
        assert pub["events"]["total"] == 7

    def test_snapshot_is_json_serialisable(self):
        pub = mp.public_snapshot(_snap())
        assert json.loads(json.dumps(pub))["events"]["total"] == 7

    def test_journal_path_never_leaves_the_factory(self):
        pub = mp.public_snapshot(_snap())
        assert "path" not in pub["events"]
        assert "/var/data" not in json.dumps(pub)

    def test_event_kinds_are_internal(self):
        pub = mp.public_snapshot(_snap())
        assert set(pub["events"]) == {"total", "last_ts"}

    def test_payment_is_only_a_share(self):
        pub = mp.public_snapshot(_snap())
        assert set(pub["payment"]) == {"available", "rate"}
        for key in ("revenue_cents", "payments", "credits", "accounts", "payers"):
            assert key not in pub["payment"]

    def test_cost_drops_the_absolute_and_the_service_counters(self):
        pub = mp.public_snapshot(_snap())
        assert "total_usd" not in pub["cost"]
        assert "unpriced_requests" not in pub["cost"]
        assert set(pub["cost"]) == {
            "available", "runs", "avg_usd", "avg_per_release_usd", "released", "known",
        }

    def test_win_rate_drops_the_orphan_counter(self):
        pub = mp.public_snapshot(_snap())
        assert "orphan_releases" not in pub["win_rate"]
        assert set(pub["win_rate"]) == {"available", "runs", "released", "rate"}

    def test_ttfv_keeps_median_p90_and_max(self):
        pub = mp.public_snapshot(_snap())
        assert set(pub["ttfv"]) == {"available", "runs", "median_s", "p90_s", "max_s"}

    def test_first_paint_is_published_with_the_same_shape_as_ttfv(self):
        # L91: первый пиксель измерялся с L86, но наружу не уходил.
        pub = mp.public_snapshot(_snap())
        assert set(pub["first_paint"]) == {
            "available", "runs", "median_s", "p90_s", "max_s",
        }
        assert pub["first_paint"]["median_s"] == 1.5

    def test_funnel_publishes_shares_not_project_counters(self):
        pub = mp.public_snapshot(_snap())
        assert set(pub["funnel"]) == {
            "available", "started", "preview_rate", "publish_rate", "publish_of_preview",
        }
        assert "previewed" not in pub["funnel"]
        assert "released" not in pub["funnel"]
        assert pub["funnel"]["publish_rate"] == 0.25

    def test_summary_is_part_of_the_snapshot(self):
        pub = mp.public_snapshot(_snap())
        assert pub["summary"] == "TTFV 6 с · первый пиксель 1.5 с · до публикации 25%"

    def test_a_snapshot_without_a_funnel_takes_the_publish_share_from_win_rate(self):
        snap = _snap()
        snap.pop("funnel")
        pub = mp.public_snapshot(snap)
        assert pub["funnel"]["available"] is False
        assert pub["summary"].endswith("до публикации 25%")

    def test_retention_has_only_the_two_windows(self):
        pub = mp.public_snapshot(_snap())
        assert set(pub["retention"]) == {"d7", "d30"}

    def test_source_snapshot_is_not_mutated(self):
        snap = _snap()
        before = copy.deepcopy(snap)
        mp.public_snapshot(snap)
        assert snap == before

    def test_unknown_model_price_is_flagged_publicly(self):
        snap = _snap()
        snap["cost"] = dict(snap["cost"], known=False)
        assert mp.public_snapshot(snap)["cost"]["known"] is False

    def test_empty_install_is_all_unknown(self):
        pub = mp.public_snapshot(_empty_snap())
        assert pub["ttfv"]["available"] is False
        assert pub["win_rate"]["rate"] is None
        assert pub["retention"]["d7"]["eligible"] == 0
        assert pub["cost"]["available"] is False
        assert pub["payment"]["available"] is False
        assert pub["events"]["total"] == 0

    def test_garbage_snapshot_does_not_crash(self):
        for broken in ({}, None):
            pub = mp.public_snapshot(broken)
            assert pub["events"]["total"] == 0
            assert pub["ttfv"]["available"] is False

    def test_real_snapshot_becomes_public_without_the_path(self, tmp_path):
        s = _settings(tmp_path)
        pm.record(s, pm.RUN_STARTED, account="acme", project_id="mp-1")
        full = pm.snapshot(s)
        pub = mp.public_snapshot(full)
        assert pub["events"]["total"] == 1
        assert "path" not in pub["events"]
        assert str(tmp_path) not in json.dumps(pub)


# ------------------------------------------------------------------- значения строк


class TestValues:
    def test_ttfv_value_quotes_median_and_p90(self):
        assert mp._ttfv_value(_snap()["ttfv"]) == "медиана 6 с, p90 8 с (замеров 3)"

    def test_ttfv_value_says_unknown(self):
        assert "данных нет" in mp._ttfv_value(_snap()["ttfv"] | {"available": False})

    def test_paint_value_quotes_median_and_p90(self):
        assert mp._paint_value(_snap()["first_paint"]) == "медиана 1.5 с, p90 2 с (замеров 2)"

    def test_paint_value_says_unknown(self):
        assert "данных нет" in mp._paint_value(_snap()["first_paint"] | {"available": False})

    def test_funnel_value_quotes_both_steps_and_the_share_of_preview(self):
        assert mp._funnel_value(_snap()["funnel"]) == (
            "превью увидели 50% забегов, до публикации дошли 25%; "
            "среди дошедших до превью — 50%"
        )

    def test_funnel_value_skips_the_preview_share_when_it_is_unknown(self):
        block = dict(_snap()["funnel"], publish_of_preview=None)
        text = mp._funnel_value(block)
        assert "среди дошедших до превью" not in text
        assert "до публикации дошли 25%" in text

    def test_funnel_value_says_unknown(self):
        block = _snap()["funnel"] | {"available": False}
        assert "данных нет" in mp._funnel_value(block)

    def test_summary_line_joins_the_three_marketing_numbers(self):
        pub = mp.public_snapshot(_snap())
        assert mp.summary_line(pub) == "TTFV 6 с · первый пиксель 1.5 с · до публикации 25%"

    def test_summary_line_says_unknown_everywhere_on_an_empty_install(self):
        pub = mp.public_snapshot(_empty_snap())
        assert mp.summary_line(pub).count("данных нет") == 3

    def test_win_value_quotes_released_and_rate(self):
        assert mp._win_value(_snap()["win_rate"]) == "1 из 4 забегов (25%)"

    def test_win_value_dashes_an_unknown_rate(self):
        block = {"available": True, "runs": 2, "released": 1, "rate": None}
        assert mp._win_value(block) == "1 из 2 забегов (—)"

    def test_win_value_says_unknown(self):
        block = {"available": False, "runs": 0, "released": 0, "rate": None}
        assert "данных нет" in mp._win_value(block)

    def test_retention_value_quotes_retained_and_eligible(self):
        assert mp._ret_value(_snap()["retention"]["d7"], 7) == "2 из 5 (40%)"

    def test_retention_value_names_the_window(self):
        block = {"available": False, "eligible": 0, "retained": 0, "rate": None}
        assert "старше 30 дней" in mp._ret_value(block, 30)

    def test_cost_value_quotes_average_per_run_and_release(self):
        text = mp._cost_value(_snap()["cost"])
        assert text == (
            "средний $0.0123 на забег (2 забегов); "
            "$0.02 на релиз (1 релизов с расходом)"
        )

    def test_cost_value_skips_release_average_when_unknown(self):
        snap = _snap()
        snap["cost"] = dict(snap["cost"], avg_per_release_usd=None)
        text = mp._cost_value(snap["cost"])
        assert "на релиз" not in text
        assert text.startswith("средний $0.0123 на забег")

    def test_cost_value_says_the_sum_is_a_floor(self):
        snap = _snap()
        snap["cost"] = dict(snap["cost"], known=False)
        assert "сумма снизу" in mp._cost_value(snap["cost"])

    def test_cost_value_says_unknown(self):
        assert "данных нет" in mp._cost_value(_snap()["cost"] | {"available": False})

    def test_payment_value_quotes_the_share(self):
        assert mp._pay_value({"available": True, "rate": 0.5}) == "50% аккаунтов заплатили"

    def test_payment_value_says_unknown(self):
        assert "данных нет" in mp._pay_value({"available": False, "rate": None})

    def test_rows_cover_the_marketing_answers(self):
        rows = mp.rows(mp.public_snapshot(_snap()))
        assert len(rows) == 8
        names = [name for name, _, _ in rows]
        assert any(name.startswith("TTFV") for name in names)
        assert "Первый пиксель — черновик превью" in names
        win = [name for name in names if name.startswith("Win rate")]
        assert win and "доля дошедших до публикации" in win[0]
        assert "Воронка: забег → превью → публикация" in names
        assert "Retention D7" in names
        assert "Retention D30" in names
        assert "Себестоимость забега" in names
        assert "Оплата" in names

    def test_rows_on_empty_install_say_unknown_everywhere(self):
        rows = mp.rows(mp.public_snapshot(_empty_snap()))
        assert all("данных нет" in value for _, value, _ in rows)

    def test_every_row_explains_how_it_is_counted(self):
        rows = mp.rows(mp.public_snapshot(_snap()))
        assert all(how.strip() for _, _, how in rows)


# ------------------------------------------------------------------------- HTML


class TestRender:
    def _html(self, **kwargs: object) -> str:
        return mp.render(mp.public_snapshot(_snap()), **kwargs)

    def test_heading_and_badge(self):
        html = self._html()
        assert "<h1>Числа фабрики</h1>" in html
        assert BADGE in html

    def test_title_carries_the_badge(self):
        assert f"<title>Числа фабрики — {BADGE}</title>" in self._html()

    def test_page_is_indexable(self):
        assert 'content="index,follow"' in self._html()

    def test_open_graph_title(self):
        assert 'property="og:title"' in self._html()

    def test_canonical_appears_only_with_a_base(self):
        assert 'rel="canonical"' not in self._html()
        assert (
            f'rel="canonical" href="{FACTORY}/metrics"' in self._html(base_url=FACTORY)
        )

    def test_methodology_is_on_the_page(self):
        html = self._html()
        assert "<h2>Как считаем</h2>" in html
        for line in mp.METHOD:
            assert escape(line, quote=True) in html

    def test_first_paint_and_funnel_are_explained_on_the_page(self):
        html = self._html()
        assert "первый пиксель" in html.lower()
        assert "Воронка до публикации" in html

    def test_summary_is_printed_above_the_table(self):
        html = self._html()
        line = "TTFV 6 с · первый пиксель 1.5 с · до публикации 25%"
        assert line in html
        assert html.index(line) < html.index("<table>")

    def test_share_block_is_absent_without_a_public_base(self):
        html = self._html()
        assert "Рассказать числами" not in html
        assert "t.me/share" not in html

    def test_share_block_leads_to_the_metrics_page(self):
        html = self._html(base_url=FACTORY)
        assert "<h2>Рассказать числами</h2>" in html
        assert "url=https%3A%2F%2Ffactory.example.com%2Fmetrics" in html
        assert ">Telegram</a>" in html
        assert ">X</a>" in html

    def test_share_block_is_escaped(self):
        pub = mp.public_snapshot(_snap())
        pub["events"] = {"total": 1, "last_ts": ""}
        html = mp.render(pub, base_url=f"{FACTORY}/?x=<script>")
        assert "<script>" not in html

    def test_honest_limits_are_on_the_page(self):
        html = self._html()
        assert "<h2>Честные границы</h2>" in html
        stamp = "2026-01-02T03:04:05+00:00"
        for line in mp.LIMITS:
            assert escape(line.format(generated_at=stamp), quote=True) in html

    def test_no_scripts_on_the_page(self):
        assert "<script" not in self._html()

    def test_footer_leads_to_the_gallery_niches_and_login(self):
        html = self._html()
        for href in ('href="/gallery"', 'href="/templates"', 'href="/"', 'href="/login"'):
            assert href in html, href

    def test_footer_has_no_self_link(self):
        assert 'href="/metrics"' not in self._html()

    def test_events_counter_is_shown(self):
        html = self._html()
        assert "Событий в журнале: 7, последнее — 2026-01-01T10:00:00+00:00" in html

    def test_events_counter_without_a_timestamp(self):
        pub = mp.public_snapshot(_snap())
        pub["events"] = {"total": 0, "last_ts": ""}
        html = mp.render(pub)
        assert "Событий в журнале: 0." in html

    def test_external_text_is_escaped(self):
        raw = "<script>alert(1)</script>"
        pub = mp.public_snapshot(_snap())
        pub["generated_at"] = raw
        html = mp.render(pub)
        assert raw not in html
        assert escape(raw, quote=True) in html

    def test_journal_path_never_reaches_the_page(self):
        html = self._html()
        assert "/var/data/product_events.jsonl" not in html

    def test_owner_money_never_reaches_the_page(self):
        assert "1990" not in self._html()

    def test_empty_install_page_says_unknown(self):
        html = mp.render(mp.public_snapshot(_empty_snap()))
        assert html.count("данных нет") >= 6

    def test_page_matches_the_two_steps(self, tmp_path):
        s = _settings(tmp_path)
        pm.record(s, pm.RUN_STARTED, account="acme", project_id="mp-page")
        expected = mp.render(mp.public_snapshot(pm.snapshot(s)))
        assert mp.page(s) == expected

    def test_page_with_base_url_carries_canonical(self, tmp_path):
        s = _settings(tmp_path, public_url=FACTORY)
        assert f'rel="canonical" href="{FACTORY}/metrics"' in mp.page(s, base_url=FACTORY)


# --------------------------------------------------------------------------- веб


@pytest.fixture()
def client(tmp_path, monkeypatch):
    monkeypatch.setenv("FACTORY_ENV", "test")
    monkeypatch.setenv("FACTORY_LLM_BACKEND", "mock")
    monkeypatch.setenv("FACTORY_AUTO_APPROVE_GATES", "false")
    monkeypatch.setenv("FACTORY_WORKDIR_ROOT", str(tmp_path / "projects"))
    monkeypatch.setenv("FACTORY_CHECKPOINT_DB_PATH", str(tmp_path / "ckpt.sqlite3"))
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


class TestWeb:
    def test_metrics_page_is_public(self, client):
        resp = client.get("/metrics")
        assert resp.status_code == 200
        assert "Числа фабрики" in resp.text
        assert "Как считаем" in resp.text
        assert "Честные границы" in resp.text

    def test_metrics_page_is_indexable(self, client):
        assert 'content="index,follow"' in client.get("/metrics").text

    def test_canonical_falls_back_to_the_request_host(self, client):
        assert (
            'rel="canonical" href="http://testserver/metrics"'
            in client.get("/metrics").text
        )

    def test_canonical_uses_the_public_url(self, client, monkeypatch):
        from factory.config import clear_settings_cache

        monkeypatch.setenv("FACTORY_PUBLIC_URL", FACTORY)
        clear_settings_cache()
        resp = client.get("/metrics")
        assert f'rel="canonical" href="{FACTORY}/metrics"' in resp.text

    def test_public_api_returns_the_same_public_snapshot(self, client):
        resp = client.get("/api/metrics/public")
        assert resp.status_code == 200
        body = resp.json()
        assert set(body["payment"]) == {"available", "rate"}
        assert set(body["events"]) == {"total", "last_ts"}
        assert "path" not in body["events"]
        assert "total_usd" not in body["cost"]

    def test_public_api_carries_the_pixel_and_the_funnel(self, client):
        body = client.get("/api/metrics/public").json()
        assert set(body["first_paint"]) == {
            "available", "runs", "median_s", "p90_s", "max_s",
        }
        assert set(body["funnel"]) == {
            "available", "started", "preview_rate", "publish_rate", "publish_of_preview",
        }
        assert body["summary"] == (
            "TTFV данных нет · первый пиксель данных нет · до публикации данных нет"
        )

    def test_a_started_run_makes_the_publish_share_a_number_not_a_dash(self, client):
        assert client.post(
            "/api/threads/run", json={"thread_id": "mp-sum", "brief": "тест"},
        ).status_code == 200
        body = client.get("/api/metrics/public").json()
        assert body["funnel"]["started"] >= 1
        assert "до публикации 0%" in body["summary"]

    def test_metrics_page_shows_the_pixel_the_funnel_and_the_share_block(self, client):
        html = client.get("/metrics").text
        assert "Первый пиксель — черновик превью" in html
        assert "Воронка: забег → превью → публикация" in html
        assert "<h2>Рассказать числами</h2>" in html
        assert "url=http%3A%2F%2Ftestserver%2Fmetrics" in html

    def test_public_endpoints_need_no_api_key(self, client, monkeypatch):
        from factory.config import clear_settings_cache

        monkeypatch.setenv("FACTORY_REQUIRE_API_KEY", "true")
        clear_settings_cache()
        assert client.get("/metrics").status_code == 200
        assert client.get("/api/metrics/public").status_code == 200
        assert client.get("/api/product/metrics").status_code in (401, 403, 503)

    def test_page_counts_the_events_a_run_writes(self, client):
        r = client.post("/api/threads/run", json={"thread_id": "mp-web", "brief": "тест"})
        assert r.status_code == 200
        body = client.get("/api/metrics/public").json()
        assert body["events"]["total"] >= 1
        assert "Событий в журнале: 0" not in client.get("/metrics").text

    def test_page_never_leaks_the_journal_path(self, client, tmp_path):
        client.post("/api/threads/run", json={"thread_id": "mp-web2", "brief": "тест"})
        assert str(tmp_path / "events.jsonl") not in client.get("/metrics").text

    def test_sitemap_lists_the_metrics_page(self, client):
        assert "<loc>http://testserver/metrics</loc>" in client.get("/sitemap.xml").text

    def test_robots_allows_the_metrics_page(self, client):
        assert "Disallow: /metrics" not in client.get("/robots.txt").text

    def test_gallery_footer_leads_to_the_numbers(self, client):
        assert '<a href="/metrics">Числа фабрики</a>' in client.get("/gallery").text

    def test_metrics_page_has_no_self_link_in_the_footer(self, client):
        assert 'href="/metrics"' not in client.get("/metrics").text


# -------------------------------------------------------------------------- CLI


def _cli_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("FACTORY_ENV", "test")
    monkeypatch.setenv("FACTORY_WORKDIR_ROOT", str(tmp_path / "projects"))
    monkeypatch.setenv("FACTORY_GATES_DIR", str(tmp_path / "gates"))
    monkeypatch.setenv("FACTORY_CHECKPOINT_DB_PATH", str(tmp_path / "ckpt.sqlite3"))
    monkeypatch.setenv("FACTORY_PRODUCT_EVENTS_PATH", str(tmp_path / "events.jsonl"))
    monkeypatch.setenv("FACTORY_ACCOUNTS_PATH", str(tmp_path / "accounts.json"))
    monkeypatch.setenv("FACTORY_BILLING_PATH", str(tmp_path / "billing.json"))
    monkeypatch.chdir(tmp_path)


class TestCli:
    def _run(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, args: list[str]):
        from typer.testing import CliRunner

        from factory.cli import app as cli_app
        from factory.config import clear_settings_cache

        _cli_env(tmp_path, monkeypatch)
        clear_settings_cache()
        try:
            return CliRunner().invoke(cli_app, args)
        finally:
            clear_settings_cache()

    def test_public_json_is_without_the_path(self, tmp_path, monkeypatch):
        res = self._run(tmp_path, monkeypatch, ["product-metrics", "--public"])
        assert res.exit_code == 0, res.output
        body = json.loads(res.output)
        assert set(body["payment"]) == {"available", "rate"}
        assert "path" not in body["events"]
        assert "total_usd" not in body["cost"]

    def test_public_json_carries_the_pixel_funnel_and_summary(self, tmp_path, monkeypatch):
        res = self._run(tmp_path, monkeypatch, ["product-metrics", "--public"])
        assert res.exit_code == 0, res.output
        body = json.loads(res.output)
        assert body["first_paint"]["available"] is False
        assert "publish_rate" in body["funnel"]
        assert body["summary"].startswith("TTFV данных нет")

    def test_owner_json_carries_the_funnel_counters(self, tmp_path, monkeypatch):
        res = self._run(tmp_path, monkeypatch, ["product-metrics", "--json"])
        assert res.exit_code == 0, res.output
        body = json.loads(res.output)
        assert set(body["funnel"]) == {
            "available", "started", "previewed", "released",
            "preview_rate", "publish_rate", "publish_of_preview",
        }

    def test_owner_json_still_has_the_full_snapshot(self, tmp_path, monkeypatch):
        res = self._run(tmp_path, monkeypatch, ["product-metrics", "--json"])
        assert res.exit_code == 0, res.output
        body = json.loads(res.output)
        assert "path" in body["events"]
        assert "revenue_cents" in body["payment"]

    def test_out_writes_the_public_page(self, tmp_path, monkeypatch):
        target = tmp_path / "out" / "metrics.html"
        res = self._run(
            tmp_path, monkeypatch, ["product-metrics", "--out", str(target)],
        )
        assert res.exit_code == 0, res.output
        assert "Публичная страница метрик:" in res.output
        page = target.read_text(encoding="utf-8")
        assert "Числа фабрики" in page
        assert "Как считаем" in page

    def test_out_uses_the_public_url_for_canonical(self, tmp_path, monkeypatch):
        target = tmp_path / "metrics.html"
        monkeypatch.setenv("FACTORY_PUBLIC_URL", FACTORY)
        res = self._run(
            tmp_path, monkeypatch, ["product-metrics", "--out", str(target)],
        )
        assert res.exit_code == 0, res.output
        assert f'rel="canonical" href="{FACTORY}/metrics"' in target.read_text(
            encoding="utf-8",
        )

    def test_plain_output_still_prints_the_blocks(self, tmp_path, monkeypatch):
        res = self._run(tmp_path, monkeypatch, ["product-metrics"])
        assert res.exit_code == 0, res.output
        assert "Продуктовые метрики" in res.output
