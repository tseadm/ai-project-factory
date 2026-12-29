#!/usr/bin/env python3
"""Публикация почтовых DNS-записей домена в зоне dynv6 (L106, тикет Mailjet #4395019).

Зачем: Mailjet (раунд 2, Compliance) требует SPF и DKIM на домене отправки.
Домен отправки — `ai-factory.dynv6.net`, зона живёт в dynv6.com, у неё есть
HTTP API v2 с Bearer-токеном (`DYNV6_TOKEN` в `.env.dynv6.local`).

Что умеет:
    list            — показать зону и её записи
    spf             — создать/оставить SPF TXT на апексе
    dkim <значение> — создать TXT `mailjet._domainkey.<домен>` со значением из панели
    dedupe          — удалить дубли TXT, оставшиеся от повторных запусков
    verify          — спросить DNS (dig) и показать, что реально видят серверы

Важно: записи, созданные этим REST-путём, авторитативные серверы dynv6 не
отдают — в DNS их публикует `scripts/dns_nsupdate.py` (RFC 2136 + TSIG по TCP).
Здесь же удобно смотреть зону и прибирать мусор в панели.

Токен и значения не печатаются. Сеть до dynv6 рвётся (502/reset/таймаут),
поэтому каждый вызов повторяется несколько раз.

Примеры:
    .venv/bin/python scripts/dns_publish.py list
    .venv/bin/python scripts/dns_publish.py spf
    .venv/bin/python scripts/dns_publish.py dkim 'k=rsa; p=MIGf...'
    .venv/bin/python scripts/dns_publish.py verify
"""

from __future__ import annotations

import json
import pathlib
import subprocess
import sys
import time
import urllib.error
import urllib.request

ENV_FILE = pathlib.Path(__file__).resolve().parent.parent / ".env.dynv6.local"
API = "https://dynv6.com/api/v2"
SPF_VALUE = '"v=spf1 include:spf.mailjet.com ?all"'
ATTEMPTS = 6
TIMEOUT = 20


def load_env(path: pathlib.Path = ENV_FILE) -> dict[str, str]:
    """Прочитать `.env`-файл без внешних зависимостей."""
    data: dict[str, str] = {}
    try:
        for line in path.read_text(encoding="utf-8", errors="ignore").splitlines():
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            key, value = line.split("=", 1)
            data[key.strip()] = value.strip().strip('"').strip("'")
    except OSError as exc:
        print(f"не читается {path.name}: {exc}")
    return data


def _call(
    path: str,
    token: str,
    *,
    method: str = "GET",
    payload: dict | None = None,
) -> tuple[int, str]:
    """Один вызов API с повторами: dynv6 рвёт соединения. Возвращает (код, тело)."""
    url = f"{API}{path}"
    body = json.dumps(payload).encode() if payload is not None else None
    headers = {
        "Authorization": f"Bearer {token}",
        "Accept": "application/json",
    }
    if body is not None:
        headers["Content-Type"] = "application/json"
    last = (0, "")
    for attempt in range(1, ATTEMPTS + 1):
        request = urllib.request.Request(url, data=body, headers=headers, method=method)
        try:
            with urllib.request.urlopen(request, timeout=TIMEOUT) as answer:
                return answer.status, answer.read().decode("utf-8", "replace")
        except urllib.error.HTTPError as exc:
            return exc.code, exc.read().decode("utf-8", "replace")
        except Exception as exc:  # noqa: BLE001 — сеть dynv6 шумит
            last = (0, f"{type(exc).__name__}: {exc}")
            print(f"  попытка {attempt}/{ATTEMPTS}: {last[1][:90]}")
            time.sleep(2)
    return last


def _zone_id(domain: str, token: str) -> int | None:
    """Найти id зоны по имени домена."""
    code, text = _call("/zones", token)
    if code != 200:
        print(f"список зон: код {code} {text[:120]}")
        return None
    try:
        zones = json.loads(text)
    except ValueError:
        print(f"список зон: не JSON: {text[:120]}")
        return None
    for zone in zones:
        if str(zone.get("name", "")).lower() == domain.lower():
            return int(zone["id"])
    print(f"зоны {domain} в аккаунте нет; есть: {[z.get('name') for z in zones]}")
    return None


def _records(zone_id: int, token: str) -> list[dict]:
    code, text = _call(f"/zones/{zone_id}/records", token)
    if code != 200:
        print(f"записи зоны: код {code} {text[:120]}")
        return []
    try:
        rows = json.loads(text)
    except ValueError:
        print(f"записи зоны: не JSON: {text[:120]}")
        return []
    return rows if isinstance(rows, list) else []


def _create(zone_id: int, token: str, name: str, kind: str, data: str) -> bool:
    code, text = _call(
        f"/zones/{zone_id}/records",
        token,
        method="POST",
        payload={"name": name, "type": kind, "data": data, "ttl": 300},
    )
    print(f"  POST {kind} {name}: код {code} {text[:160]}")
    return code in (200, 201)


def _have(rows: list[dict], name: str, kind: str) -> dict | None:
    for row in rows:
        if str(row.get("name", "")).lower() == name.lower() and row.get("type") == kind:
            return row
    return None


def cmd_list(domain: str, token: str) -> int:
    zone_id = _zone_id(domain, token)
    if zone_id is None:
        return 1
    print(f"зона {domain}: id {zone_id}")
    rows = _records(zone_id, token)
    print(f"записей в API: {len(rows)}")
    for row in rows:
        data = str(row.get("data"))[:70]
        print(f"  {row.get('id')}  {row.get('type')}  {row.get('name')}  {data}")
    return 0


def cmd_spf(domain: str, token: str) -> int:
    zone_id = _zone_id(domain, token)
    if zone_id is None:
        return 1
    rows = _records(zone_id, token)
    if _have(rows, domain, "TXT"):
        print(f"SPF уже есть: {_have(rows, domain, 'TXT')}")
        return 0
    return 0 if _create(zone_id, token, domain, "TXT", SPF_VALUE) else 1


def cmd_dkim(domain: str, token: str, value: str) -> int:
    """TXT для DKIM: имя `mailjet._domainkey.<домен>`, значение — строка из панели."""
    if not value.strip():
        print("нужно значение DKIM из панели Mailjet (k=rsa; p=...)")
        return 2
    zone_id = _zone_id(domain, token)
    if zone_id is None:
        return 1
    name = f"mailjet._domainkey.{domain}"
    quote = "" if value.strip().startswith('"') else '"'
    data = f"{quote}{value.strip()}{quote}"
    rows = _records(zone_id, token)
    exists = _have(rows, name, "TXT")
    if exists is not None:
        print(f"DKIM уже есть: {exists.get('id')} {str(exists.get('data'))[:60]}")
        return 0
    return 0 if _create(zone_id, token, name, "TXT", data) else 1


def _dig(domain: str, kind: str, server: str = "") -> str:
    command = ["dig", "+time=8", "+tries=1", "+short"]
    if server:
        command.append(f"@{server}")
    command += [domain, kind]
    try:
        out = subprocess.run(command, capture_output=True, text=True, timeout=20)  # noqa: S603
    except Exception as exc:  # noqa: BLE001
        return f"dig не отработал: {exc}"
    return out.stdout.strip() or "(пусто)"


def cmd_dedupe(domain: str, token: str) -> int:
    """Убрать дубли TXT, оставшиеся от повторных запусков `spf`/`dkim`.

    Имя в API-зоне dynv6 может быть и полным (`ai-factory.dynv6.net`), и пустым
    (апекс) — для сравнения оба считаем одним и тем же.
    """
    zone_id = _zone_id(domain, token)
    if zone_id is None:
        return 1
    rows = _records(zone_id, token)
    seen: set[tuple[str, str, str]] = set()
    removed = 0
    for row in rows:
        name = str(row.get("name", "")).lower().strip(".")
        if name == domain.lower():
            name = ""
        kind = str(row.get("type", ""))
        data = str(row.get("data", ""))
        if kind != "TXT":
            continue
        key = (name, kind, data)
        if key in seen:
            code, text = _call(f"/zones/{zone_id}/records/{row.get('id')}", token,
                               method="DELETE")
            print(f"  удаляю дубль {row.get('id')} ({kind} {name}): код {code} {text[:60]}")
            removed += code in (200, 204, 404)
            continue
        seen.add(key)
    print(f"дублей TXT удалено: {removed}")
    return 0


def cmd_verify(domain: str, _token: str) -> int:
    dkim_name = f"mailjet._domainkey.{domain}"
    print("=== SPF ===")
    for server in ("1.1.1.1", "ns1.dynv6.com"):
        print(f"  @{server}: {_dig(domain, 'TXT', server)}")
    print("=== DKIM ===")
    for server in ("1.1.1.1", "ns1.dynv6.com"):
        print(f"  @{server}: {_dig(dkim_name, 'TXT', server)[:90]}")
    return 0


def main(argv: list[str]) -> int:
    env = load_env()
    token = env.get("DYNV6_TOKEN", "")
    domain = env.get("DYNV6_DOMAIN", "") or "ai-factory.dynv6.net"
    if not token:
        print("нет DYNV6_TOKEN в .env.dynv6.local")
        return 2
    action = argv[1] if len(argv) > 1 else "list"
    if action == "list":
        return cmd_list(domain, token)
    if action == "spf":
        return cmd_spf(domain, token)
    if action == "dkim":
        return cmd_dkim(domain, token, " ".join(argv[2:]))
    if action == "verify":
        return cmd_verify(domain, token)
    if action == "dedupe":
        return cmd_dedupe(domain, token)
    print(__doc__)
    return 2


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))
