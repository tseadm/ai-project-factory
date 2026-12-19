#!/usr/bin/env python3
"""Проверка живых KPI: Stripe (MRR/retention) и Plausible (трафик/конверсия).

Читает ключи из окружения (`.env.real` через `set -a; . ./.env.real; set +a`):
  FACTORY_STRIPE_API_KEY, FACTORY_PLAUSIBLE_API_KEY, FACTORY_PLAUSIBLE_SITE_ID.
Печатает источник и значения; ничего не пишет на диск.

Использование:
    set -a; . ./.env.real; set +a
    .venv/bin/python scripts/metrics_probe.py real-6
"""

from __future__ import annotations

import sys

from factory.config import get_settings
from factory.services.metrics import MetricsAggregator


def main() -> int:
    project = sys.argv[1] if len(sys.argv) > 1 else ""
    s = get_settings()
    m = MetricsAggregator(
        workdir_root=s.workdir_root,
        plausible_api_key=s.plausible_api_key,
        plausible_site_id=s.plausible_site_id,
        stripe_api_key=s.stripe_api_key,
        timeout_seconds=s.metrics_timeout_seconds,
        umami_api_key=getattr(s, "umami_api_key", ""),
        umami_website_id=getattr(s, "umami_website_id", ""),
        umami_base_url=getattr(s, "umami_base_url", "https://api.umami.is/v1"),
        goatcounter_site=getattr(s, "goatcounter_site", ""),
        goatcounter_token=getattr(s, "goatcounter_token", ""),
        goatcounter_base_url=getattr(s, "goatcounter_base_url", ""),
    )
    print("stripe_enabled    :", m.stripe_enabled)
    print("plausible_enabled :", m.plausible_enabled)
    print("umami_enabled     :", m.umami_enabled)
    print("goatcounter_enabled:", m.goatcounter_enabled)
    if not (m.stripe_enabled or m.plausible_enabled or m.umami_enabled or m.goatcounter_enabled):
        print("\nнет ключей: задайте FACTORY_STRIPE_API_KEY и/или "
              "FACTORY_UMAMI_API_KEY + FACTORY_UMAMI_WEBSITE_ID "
              "(или FACTORY_PLAUSIBLE_API_KEY + FACTORY_PLAUSIBLE_SITE_ID)")
        return 1

    data = m.collect(project or "manual", None).as_dict()
    print("\nproject:", project or "(manual)")
    for key in ("source", "dau", "daily_unique_users", "conversion", "mrr", "retention"):
        print(f"{key:<18}:", data.get(key))
    return 0


if __name__ == "__main__":
    sys.exit(main())
