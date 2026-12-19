"""Доступ к публичному API (Фаза 8): scopes, rate limit, суточная квота.

Ключи задаются в `FACTORY_TENANT_API_KEYS`:
  * legacy: `slug:key` — полный доступ (обратная совместимость);
  * scoped: `slug:key:read|write|gates:decide` — только перечисленные права.

Rate limit — на ключ (token bucket в пределах секунды) + суточный счётчик.
Состояние in-memory: при нескольких воркерах лимит считается на процесс,
поэтому для продакшена нужен внешний store (Redis) или sticky-routing.
"""

from __future__ import annotations

import hmac
import threading
import time
from dataclasses import dataclass
from datetime import UTC, datetime


@dataclass(frozen=True)
class ApiKey:
    slug: str
    key: str
    scopes: frozenset[str] = frozenset()  # пусто -> legacy full access

    def allows(self, scope: str) -> bool:
        return not self.scopes or scope in self.scopes

    def matches(self, token: str) -> bool:
        return bool(token) and hmac.compare_digest(token, self.key)


def parse_api_keys(raw: str) -> dict[str, ApiKey]:
    """`slug:key[:scope|scope]` CSV -> {slug: ApiKey}. Битые пары пропускаются."""
    out: dict[str, ApiKey] = {}
    for pair in (raw or "").split(","):
        pair = pair.strip()
        if not pair:
            continue
        # maxsplit=2: scope-имена содержат двоеточие (gates:decide)
        parts = pair.split(":", 2)
        if len(parts) < 2:
            continue
        slug, key = parts[0].strip().lower(), parts[1].strip()
        if not slug or not key:
            continue
        scopes: frozenset[str] = frozenset()
        if len(parts) > 2:
            raw_scopes = parts[2].replace("|", ",")
            scopes = frozenset(s.strip() for s in raw_scopes.split(",") if s.strip())
        out[slug] = ApiKey(slug=slug, key=key, scopes=scopes)
    return out


def required_scope(method: str, path: str) -> str:
    """Минимальный scope для операции."""
    if path.startswith("/api/admin/"):
        return "admin"
    if path.endswith("/decide"):
        return "gates:decide"
    if method.upper() in ("GET", "HEAD", "OPTIONS"):
        return "read"
    return "write"


class RateLimiter:
    """RPS (фиксированное окно 1 c) + суточная квота, на ключ."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._window: dict[str, tuple[int, int]] = {}   # slug -> (second, count)
        self._daily: dict[str, tuple[str, int]] = {}     # slug -> (date, count)

    def check(
        self, slug: str, *, rps: float, daily_quota: int,
    ) -> tuple[bool, str, dict[str, str]]:
        """Вернуть (allowed, reason, headers)."""
        now = time.time()
        today = datetime.now(UTC).date().isoformat()
        with self._lock:
            headers = {"X-RateLimit-Limit": str(int(rps)) if rps else "0"}

            if daily_quota:
                day, count = self._daily.get(slug, (today, 0))
                if day != today:
                    count = 0
                if count >= daily_quota:
                    headers["X-RateLimit-Remaining"] = "0"
                    return False, "daily quota exceeded", headers
                self._daily[slug] = (today, count + 1)
                headers["X-RateLimit-Remaining-Day"] = str(max(0, daily_quota - count - 1))

            if rps:
                second = int(now)
                win, used = self._window.get(slug, (second, 0))
                if win != second:
                    used = 0
                if used >= max(1, int(rps)):
                    headers["Retry-After"] = "1"
                    headers["X-RateLimit-Remaining"] = "0"
                    return False, "rate limit exceeded", headers
                self._window[slug] = (second, used + 1)
                headers["X-RateLimit-Remaining"] = str(max(0, max(1, int(rps)) - used - 1))

            return True, "", headers

    def reset(self) -> None:
        with self._lock:
            self._window.clear()
            self._daily.clear()
