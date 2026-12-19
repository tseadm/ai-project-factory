"""Живой прогон поиска лидов (OSM Overpass + Nominatim) — ручной пробник, не тест.

Проверяет то, что в юнит-тестах подменено фейковым `httpx.Client`: настоящий
ответ Overpass разбирается в карточки предприятий, геокодинг города работает,
лимит и фильтр «нет канала связи» соблюдаются, повторный запрос берётся из
кэша (счётчик обращений к сети остаётся прежним).

    python scripts/_outreach_live_probe.py [город] [--category shop=florist]
        [--limit 5] [--radius-m 3000] [--timeout 25] [--center 55.79,49.12]
        [--mirrors https://a/interpreter,https://b/interpreter]

Overpass перебирает зеркала из `OVERPASS_MIRRORS`, поэтому недоступность
основного инстанса (502/таймаут) не превращается в пустой ответ.

Коды возврата: 0 — лиды найдены, 1 — пусто (сеть/геокодинг/нет объектов),
2 — запрос отвергнут валидатором тега OSM.
"""

from __future__ import annotations

import argparse
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "src"))

from factory.services.places import LeadQuery, PlacesSource  # noqa: E402


def _mirrors(raw: str) -> tuple[str, ...]:
    return tuple(part.strip() for part in raw.split(",") if part.strip())


def _center(raw: str) -> tuple[float, float] | None:
    parts = [p.strip() for p in raw.split(",")]
    if len(parts) != 2:
        return None
    return float(parts[0]), float(parts[1])


def main() -> int:
    parser = argparse.ArgumentParser(description="Живой прогон поиска лидов в OSM")
    parser.add_argument("area", nargs="?", default="Казань")
    parser.add_argument("--category", default="shop=florist")
    parser.add_argument("--limit", type=int, default=5)
    parser.add_argument("--radius-m", type=int, default=3000)
    parser.add_argument("--center", default="", help="lat,lon вместо геокодинга города")
    parser.add_argument("--timeout", type=float, default=25.0)
    parser.add_argument(
        "--mirrors",
        default="",
        help="список зеркал Overpass через запятую (по умолчанию OVERPASS_MIRRORS)",
    )
    args = parser.parse_args()

    center = _center(args.center) if args.center else None
    query = LeadQuery(
        osm_tag=args.category,
        center=center,
        area="" if center else args.area,
        radius_m=args.radius_m,
        limit=args.limit,
    )
    if not query.tag_pair:
        print(f"тег OSM отвергнут валидатором: {args.category!r}")
        return 2

    source = PlacesSource(
        live=True,
        timeout_seconds=args.timeout,
        overpass_urls=_mirrors(args.mirrors) or None,
    )
    started = time.monotonic()
    leads = source.search(query)
    first = time.monotonic() - started
    if not leads:
        print("пусто: нет сети, город не геокодирован или объектов не нашлось")
        return 1

    print(f"найдено {len(leads)} лидов за {first:.2f} с (запрос: {query.overpass_ql()[:120]}…)")
    for lead in leads:
        print(
            f"  {lead.score:.2f}  {lead.contact_channel:<12}  {lead.name[:40]:<40} "
            f"{lead.city or '—'} {lead.address or ''}".rstrip()
        )
        contact = lead.email or lead.phone or lead.website or "—"
        print(f"        контакт: {contact}")
        print(f"        источник: {lead.source_url or '—'} ({lead.license or '—'})")

    started = time.monotonic()
    cached = source.search(query)
    second = time.monotonic() - started
    print(f"повторный запрос: {len(cached)} лидов за {second:.4f} с (кэш по QL)")
    if second > first:
        print("внимание: повторный запрос не ускорился — кэш не сработал")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
