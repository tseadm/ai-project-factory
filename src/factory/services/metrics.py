"""Агрегатор метрик проекта (раздел 7-8).

Заменяет захардкоженные нули в ops_node/reporting_node. Источники — по
приоритету:

1. ``metrics.json`` в каталоге проекта (ручной/внешний ввод, боевой путь);
2. Plausible Stats API (если задан ``plausible_api_key`` + ``plausible_site_id``);
3. ``deploy_result`` из state — если деплой прошёл, фиксируем факт публикации
   (это не трафик, но даёт ненулевой сигнал «проект жив»);
4. нули с явным флагом ``source="none"`` — чтобы отчёт не врал, будто данные
   собраны.

Сетевой вызов изолирован: любая ошибка Plausible -> фолбэк на deploy_only/none,
исключение наружу не выходит (отчёт не должен падать из-за аналитики).
"""

from __future__ import annotations

import json
import logging
import time
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path

import httpx

logger = logging.getLogger("factory.services.metrics")

PLAUSIBLE_BASE = "https://plausible.io/api/v1/stats"
STRIPE_BASE = "https://api.stripe.com/v1"
HTTP_TIMEOUT = 10.0


@dataclass
class ProjectMetrics:
    """Нормализованный снимок метрик проекта."""

    dau: int = 0
    daily_unique_users: int = 0
    conversion: float = 0.0
    mrr: float = 0.0
    retention: float = 0.0
    source: str = "none"
    raw: dict = field(default_factory=dict)

    @property
    def has_data(self) -> bool:
        return self.source != "none"

    def as_dict(self) -> dict:
        return {
            "dau": self.dau,
            "daily_unique_users": self.daily_unique_users,
            "conversion": self.conversion,
            "mrr": self.mrr,
            "retention": self.retention,
            "source": self.source,
        }


class MetricsAggregator:
    """Собирает метрики проекта из доступных источников."""

    def __init__(
        self,
        workdir_root: str | Path,
        plausible_api_key: str = "",
        plausible_site_id: str = "",
        timeout_seconds: float = HTTP_TIMEOUT,
        stripe_api_key: str = "",
        cache_ttl_seconds: float = 0.0,
        umami_api_key: str = "",
        umami_website_id: str = "",
        umami_base_url: str = "https://api.umami.is/v1",
        goatcounter_site: str = "",
        goatcounter_token: str = "",
        goatcounter_base_url: str = "",
    ):
        self.workdir_root = Path(workdir_root)
        self.plausible_api_key = plausible_api_key
        self.plausible_site_id = plausible_site_id
        self.timeout_seconds = timeout_seconds
        self.stripe_api_key = stripe_api_key
        # TTL-кэш живых метрик. 0 -> без кэша (cron/CLI). >0 -> для веб-дашборда.
        self.cache_ttl_seconds = cache_ttl_seconds
        self.umami_api_key = umami_api_key
        self.umami_website_id = umami_website_id
        self.umami_base_url = umami_base_url
        self.goatcounter_site = goatcounter_site
        self.goatcounter_token = goatcounter_token
        fallback_base = f"https://{goatcounter_site}.goatcounter.com" if goatcounter_site else ""
        self.goatcounter_base_url = goatcounter_base_url or fallback_base
        self._cache: dict[str, tuple[float, ProjectMetrics]] = {}

    @property
    def plausible_enabled(self) -> bool:
        return bool(self.plausible_api_key and self.plausible_site_id)

    @property
    def stripe_enabled(self) -> bool:
        return bool(self.stripe_api_key)

    @property
    def umami_enabled(self) -> bool:
        return bool(self.umami_api_key and self.umami_website_id)

    @property
    def goatcounter_enabled(self) -> bool:
        return bool(self.goatcounter_site and self.goatcounter_token)

    def collect(self, project_id: str, deploy_result: dict | None = None) -> ProjectMetrics:
        """Снимок метрик. Никогда не бросает: при сбое — нули с source='error'."""
        pid = (project_id or "pipeline")[:32]
        path = self.workdir_root / pid / "metrics.json"

        if path.exists():
            try:
                data = json.loads(path.read_text(encoding="utf-8"))
                return self._from_dict(data, source="metrics.json")
            except (OSError, json.JSONDecodeError) as exc:
                logger.warning("metrics.json не прочитан (%s): %s", path, exc)
                return ProjectMetrics(source="error")

        cached = self._cache_get(pid)
        if cached is not None:
            return cached

        result = self._collect_live(deploy_result)
        self._cache_put(pid, result)
        return result

    def _collect_live(self, deploy_result: dict | None) -> ProjectMetrics:
        """Живой сбор (сеть). Вынесено из collect() ради кэширования."""
        # GoatCounter — бесплатный hosted-аналитик с бесплатным API-токеном.
        if self.goatcounter_enabled:
            live = self._collect_goatcounter()
            if live is not None:
                if self.stripe_enabled:
                    live.mrr, live.retention = self._collect_stripe()
                return live

        # Umami — бесплатная альтернатива Plausible (Cloud, без карты).
        if self.umami_enabled:
            live = self._collect_umami()
            if live is not None:
                if self.stripe_enabled:
                    live.mrr, live.retention = self._collect_stripe()
                return live

        if self.plausible_enabled:
            live = self._collect_plausible()
            if live is not None:
                # Деньги берём из Stripe отдельно: трафик и выручка — разные API.
                if self.stripe_enabled:
                    live.mrr, live.retention = self._collect_stripe()
                return live

        if self.stripe_enabled:
            mrr, retention = self._collect_stripe()
            if mrr or retention:
                return ProjectMetrics(mrr=mrr, retention=retention, source="stripe")

        if deploy_result and deploy_result.get("ok"):
            # Деплой прошёл, но трафика ещё нет: фиксируем источник, не выдумывая цифры.
            return ProjectMetrics(source="deploy_only", raw={"deploy": deploy_result})

        return ProjectMetrics(source="none")

    # ------------------------------------------------------------------ cache

    def _cache_get(self, pid: str) -> ProjectMetrics | None:
        if self.cache_ttl_seconds <= 0:
            return None
        entry = self._cache.get(pid)
        if not entry:
            return None
        cached_at, metrics = entry
        if (time.time() - cached_at) > self.cache_ttl_seconds:
            self._cache.pop(pid, None)
            return None
        return metrics

    def _cache_put(self, pid: str, metrics: ProjectMetrics) -> None:
        if self.cache_ttl_seconds <= 0:
            return
        # Кэшируем только реальные данные: 'none'/'error' должны перепроверяться.
        if metrics.source in ("none", "error"):
            return
        self._cache[pid] = (time.time(), metrics)

    def invalidate_cache(self, project_id: str | None = None) -> None:
        """Сбросить кэш (все проекты или один)."""
        if project_id is None:
            self._cache.clear()
        else:
            self._cache.pop((project_id or "pipeline")[:32], None)

    # ------------------------------------------------------------------

    def _collect_goatcounter(self) -> ProjectMetrics | None:
        """Хиты за 30 дней из GoatCounter API v0.

        GoatCounter бесплатен для некоммерческого использования и отдаёт
        API-токен без платного тарифа (в отличие от Umami Cloud Pro).
        """
        end = datetime.now(UTC).date()
        start = end - timedelta(days=30)
        url = f"{self.goatcounter_base_url.rstrip('/')}/api/v0/stats/total"
        headers = {
            "Authorization": f"Bearer {self.goatcounter_token}",
            "Accept": "application/json",
        }
        params = {"start": start.isoformat(), "end": end.isoformat()}
        try:
            with httpx.Client(timeout=self.timeout_seconds, headers=headers) as client:
                r = client.get(url, params=params)
                if r.status_code >= 400:
                    logger.warning("GoatCounter HTTP %s: %s", r.status_code, r.text[:200])
                    return None
                data = r.json()
        except (httpx.HTTPError, ValueError) as exc:
            logger.warning("GoatCounter недоступен: %s", exc)
            return None

        total = int(data.get("total") or 0)
        per_day = round(total / 30)
        return ProjectMetrics(
            dau=per_day,
            daily_unique_users=per_day,
            conversion=0.0,
            source="goatcounter",
            raw={"total_hits": total, "window_days": 30},
        )

    def _collect_umami(self) -> ProjectMetrics | None:
        """Трафик из Umami Cloud API (бесплатный tier).

        GET /v1/websites/{id}/stats за 30 дней; visitors -> среднее в день.
        Конверсия здесь не считается: Umami не знает о заявках/оплатах,
        деньги берём из Stripe.
        """
        end = datetime.now(UTC)
        start = end - timedelta(days=30)
        headers = {"x-umami-api-key": self.umami_api_key, "Accept": "application/json"}
        url = f"{self.umami_base_url.rstrip('/')}/websites/{self.umami_website_id}/stats"
        params = {
            "startAt": int(start.timestamp() * 1000),
            "endAt": int(end.timestamp() * 1000),
        }
        try:
            with httpx.Client(timeout=self.timeout_seconds, headers=headers) as client:
                r = client.get(url, params=params)
                if r.status_code >= 400:
                    logger.warning("Umami HTTP %s: %s", r.status_code, r.text[:200])
                    return None
                data = r.json()
        except (httpx.HTTPError, ValueError) as exc:
            logger.warning("Umami недоступен: %s", exc)
            return None

        visitors = int(data.get("visitors") or 0)
        pageviews = int(data.get("pageviews") or 0)
        per_day = round(visitors / 30)
        return ProjectMetrics(
            dau=per_day,
            daily_unique_users=per_day,
            conversion=0.0,
            source="umami",
            raw={"visitors": visitors, "pageviews": pageviews, "window_days": 30},
        )

    def _collect_plausible(self) -> ProjectMetrics | None:
        """Реальный трафик из Plausible Stats API. None -> источник недоступен."""
        today = datetime.now(UTC).date()
        start = (today - timedelta(days=1)).isoformat()
        end = today.isoformat()
        headers = {"Authorization": f"Bearer {self.plausible_api_key}"}
        params = {"site_id": self.plausible_site_id, "period": "custom", "date": f"{start},{end}"}

        try:
            with httpx.Client(timeout=self.timeout_seconds) as client:
                visitors = client.get(
                    f"{PLAUSIBLE_BASE}/aggregate",
                    headers=headers,
                    params={**params, "metrics": "visitors,pageviews"},
                )
                if visitors.status_code >= 400:
                    logger.warning("Plausible aggregate: HTTP %s", visitors.status_code)
                    return None
                agg = visitors.json().get("results", {})

                # Уникальные посетители за день = DAU (Plausible отдаёт сумму за период).
                dau = int(agg.get("visitors", {}).get("value", 0) or 0)

                # Конверсия: доля визитов на /signup от всех визитов.
                conv = client.get(
                    f"{PLAUSIBLE_BASE}/aggregate",
                    headers=headers,
                    params={**params, "metrics": "visitors", "filters": "event:page==/signup"},
                )
                signups = 0
                if conv.status_code < 400:
                    signups = int(
                        conv.json().get("results", {}).get("visitors", {}).get("value", 0) or 0,
                    )
        except (httpx.HTTPError, ValueError, KeyError) as exc:
            logger.warning("Plausible недоступен: %s", exc)
            return None

        conversion = round(signups / dau, 4) if dau else 0.0
        return ProjectMetrics(
            dau=dau,
            daily_unique_users=dau,
            conversion=conversion,
            source="plausible",
            raw={"aggregate": agg, "signups": signups, "period": f"{start}..{end}"},
        )

    def _collect_stripe(self) -> tuple[float, float]:
        """MRR и retention из Stripe. Возвращает (mrr_usd, retention). 0.0 при сбое.

        MRR = сумма активных подписок, нормализованная к месяцу:
          - day   -> amount * 30
          - week  -> amount * 4.33
          - month -> amount
          - year  -> amount / 12
        Retention = доля подписок, которые не были отменены за последние 30 дней
        (canceled_at >= now-30d считается оттоком).

        Пагинация: Stripe отдаёт максимум 100 записей за запрос. Без обхода
        `has_more`/`starting_after` MRR занижался бы на проектах с >100 подписками.
        """
        headers = {"Authorization": f"Bearer {self.stripe_api_key}"}
        try:
            with httpx.Client(timeout=self.timeout_seconds, headers=headers) as client:
                active = self._stripe_paginate(client, "active")
                if active is None:
                    return 0.0, 0.0
                canceled = self._stripe_paginate(client, "canceled") or []

                cutoff = datetime.now(UTC) - timedelta(days=30)
                canceled_count = 0
                for sub in canceled:
                    ts = sub.get("canceled_at")
                    if ts and datetime.fromtimestamp(ts, UTC) >= cutoff:
                        canceled_count += 1
        except (httpx.HTTPError, ValueError, KeyError) as exc:
            logger.warning("Stripe недоступен: %s", exc)
            return 0.0, 0.0

        mrr = 0.0
        for sub in active:
            for item in sub.get("items", {}).get("data", []):
                price = item.get("price", {})
                amount = (price.get("unit_amount") or 0) / 100.0
                qty = item.get("quantity") or 1
                interval = price.get("recurring", {}).get("interval", "month")
                factor = {"day": 30.0, "week": 4.33, "month": 1.0, "year": 1 / 12}.get(interval,
                    1.0)
                mrr += amount * qty * factor

        total = len(active) + canceled_count
        retention = round(len(active) / total, 4) if total else 0.0
        return round(mrr, 2), retention

    def _stripe_paginate(self, client: httpx.Client, status: str) -> list[dict] | None:
        """Все подписки с данным статусом, с обходом пагинации Stripe.

        None -> первый запрос упал (источник недоступен).
        Пустой список -> подписок нет.
        """
        out: list[dict] = []
        starting_after: str | None = None
        for _ in range(50):  # предохранитель: 50 * 100 = 5000 подписок
            params: dict = {"status": status, "limit": 100}
            if starting_after:
                params["starting_after"] = starting_after
            resp = client.get(f"{STRIPE_BASE}/subscriptions", params=params)
            if resp.status_code >= 400:
                logger.warning("Stripe subscriptions(%s): HTTP %s", status, resp.status_code)
                return None if not out else out
            payload = resp.json()
            batch = payload.get("data", [])
            out.extend(batch)
            if not payload.get("has_more") or not batch:
                break
            starting_after = batch[-1].get("id")
            if not starting_after:
                break
        return out

    @staticmethod
    def _from_dict(data: dict, source: str) -> ProjectMetrics:
        def _num(key: str, default=0):
            value = data.get(key, default)
            try:
                return float(value)
            except (TypeError, ValueError):
                return default

        dau = int(_num("dau"))
        return ProjectMetrics(
            dau=dau,
            daily_unique_users=int(_num("daily_unique_users", dau)),
            conversion=_num("conversion"),
            mrr=_num("mrr", _num("mrr_usd")),
            retention=_num("retention"),
            source=source,
            raw=data,
        )
