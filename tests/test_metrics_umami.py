"""Umami Cloud как бесплатный источник трафика (аналог Plausible)."""

from __future__ import annotations

import httpx

from factory.services.metrics import MetricsAggregator


def test_umami_stats_map_to_metrics(tmp_path, monkeypatch):
    captured: dict = {}

    class _Resp:
        status_code = 200

        @staticmethod
        def json():
            return {"visitors": 300, "pageviews": 900, "visits": 320, "bounces": 40}

        text = ""

    class _Client:
        def __init__(self, *a, **kw):
            captured["headers"] = kw.get("headers") or {}

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        def get(self, url, params=None):
            captured["url"] = url
            captured["params"] = params
            return _Resp()

    monkeypatch.setattr(httpx, "Client", _Client)

    m = MetricsAggregator(
        workdir_root=tmp_path,
        umami_api_key="umami-key",
        umami_website_id="website-1",
    )
    res = m.collect("proj")

    assert res.source == "umami"
    assert res.daily_unique_users == 10  # 300 визитов за 30 дней
    assert res.dau == 10
    assert res.raw["pageviews"] == 900
    assert captured["url"].endswith("/websites/website-1/stats")
    assert captured["headers"]["x-umami-api-key"] == "umami-key"


def test_umami_disabled_without_keys(tmp_path):
    m = MetricsAggregator(workdir_root=tmp_path)
    assert m.umami_enabled is False


def test_goatcounter_total_maps_to_metrics(tmp_path, monkeypatch):
    """GoatCounter: бесплатный API-токен, хиты за 30 дней -> DAU."""
    captured: dict = {}

    class _Resp:
        status_code = 200
        text = ""

        @staticmethod
        def json():
            return {"total": 300}

    class _Client:
        def __init__(self, *a, **kw):
            captured["headers"] = kw.get("headers") or {}

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        def get(self, url, params=None):
            captured["url"] = url
            captured["params"] = params
            return _Resp()

    monkeypatch.setattr(httpx, "Client", _Client)
    m = MetricsAggregator(
        workdir_root=tmp_path,
        goatcounter_site="roompilot",
        goatcounter_token="gc-token",
    )
    res = m.collect("proj")

    assert res.source == "goatcounter"
    assert res.daily_unique_users == 10  # 300 хитов / 30 дней
    assert res.raw["total_hits"] == 300
    assert captured["url"] == "https://roompilot.goatcounter.com/api/v0/stats/total"
    assert captured["headers"]["Authorization"] == "Bearer gc-token"
