#!/usr/bin/env python3
"""Проверка Mailjet по API-ключу — ручной пробник, не тест.

Зачем: пока бизнес-верификация Mailjet ждёт ответа в тикете #4395019, браузера
у агента нет. Как только владелец создаст API-ключ (Account → REST API → API Key
Management) и положит его в `.env.mailjet.local`, этот скрипт сам скажет:

  * есть ли ключ и пара «key + secret» принята (иначе 401 — ключ не тот);
  * какие адреса отправителя подтверждены (`sender`, статус Active/…);
  * проходит ли живая отправка (`--send`, по умолчанию — только на свой ящик).

    python3 scripts/mailjet_check.py            # только чтение: ключ + отправители
    python3 scripts/mailjet_check.py --send     # плюс тестовое письмо себе
    python3 scripts/mailjet_check.py --send --to someone@example.com

Секреты не печатаются: в вывод идут только коды ответов, адреса и статусы.
Сеть — через `HTTPS_PROXY`, если он задан в окружении (как у остальных проб).
"""

from __future__ import annotations

import argparse
import base64
import json
import os
import sys
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
ENV_FILE = ROOT / ".env.mailjet.local"
API = "https://api.mailjet.com/v3.1/send"
REST = "https://api.mailjet.com/v3/REST"


def load_env(path: Path = ENV_FILE) -> dict[str, str]:
    """KEY=VALUE из файла, без кавычек и комментариев. Файла нет — пустой словарь."""
    out: dict[str, str] = {}
    if not path.is_file():
        return out
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, value = line.partition("=")
        out[key.strip()] = value.strip().strip('"').strip("'")
    return out


def _auth(key: str, secret: str) -> str:
    token = base64.b64encode(f"{key}:{secret}".encode()).decode()
    return f"Basic {token}"


def _request(url: str, *, headers: dict[str, str], payload: dict | None = None,
             timeout: float = 30.0) -> tuple[int, str]:
    """Один HTTP-вызов. Возвращает (код, тело). Сеть/ошибка — код 0 и текст."""
    data = json.dumps(payload).encode("utf-8") if payload is not None else None
    req = urllib.request.Request(url, data=data, headers=headers,
                                method="POST" if data else "GET")
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:  # noqa: S310
            return resp.status, resp.read().decode("utf-8", "replace")
    except urllib.error.HTTPError as exc:
        return exc.code, exc.read().decode("utf-8", "replace")
    except Exception as exc:  # noqa: BLE001 — пробник: печатаем причину, не падаем
        return 0, f"{type(exc).__name__}: {exc}"


def show_senders(key: str, secret: str) -> bool:
    """Подтверждённые адреса отправителя. True — пара ключей вообще принята."""
    url = f"{REST}/sender?limit=20&" + urllib.parse.urlencode({"format": "json"})
    code, body = _request(url, headers={"Authorization": _auth(key, secret),
                                        "Accept": "application/json"})
    if code == 401:
        print("  ✗ 401: пара API key + secret не принята")
        return False
    if code != 200:
        print(f"  ? HTTP {code}: {body[:200]}")
        return False
    try:
        data = json.loads(body).get("Data") or []
    except Exception:  # noqa: BLE001
        print(f"  ? не JSON: {body[:200]}")
        return False
    if not data:
        print("  ✗ ключ принят, но отправителей нет — добавьте адрес в Sender domains")
        return True
    for row in data:
        active = row.get("Status") == "Active"
        print(f"  {'✓' if active else '·'} {row.get('Email')} — {row.get('Status')}"
              f"{' (по умолчанию)' if row.get('IsDefaultSender') else ''}")
    return True


def send_test(key: str, secret: str, sender: str, to: str) -> bool:
    """Живое письмо через /v3.1/send. Одно, на указанный адрес."""
    payload = {
        "Messages": [{
            "From": {"Email": sender, "Name": "AI Project Factory"},
            "To": [{"Email": to}],
            "Subject": "Mailjet API — проверка отправки",
            "TextPart": (
                "Это техническая проверка отправки через Mailjet API.\n\n"
                "Если письмо пришло — ключ и адрес отправителя рабочие.\n"
                "Стенд: https://ai-project-factory-zeta.vercel.app/\n"
            ),
        }],
        "SandboxMode": False,
    }
    code, body = _request(API, headers={
        "Authorization": _auth(key, secret),
        "Content-Type": "application/json",
        "Accept": "application/json",
    }, payload=payload)
    print(f"  HTTP {code}: {body[:300]}")
    if code != 200:
        return False
    try:
        status = (json.loads(body).get("Messages") or [{}])[0].get("Status")
    except Exception:  # noqa: BLE001
        return False
    return status == "success"


def main() -> int:
    ap = argparse.ArgumentParser(description="Проверка Mailjet по API-ключу")
    ap.add_argument("--send", action="store_true", help="отправить тестовое письмо")
    ap.add_argument("--to", default="", help="кому (по умолчанию — свой ящик)")
    args = ap.parse_args()

    env = load_env()
    key = env.get("MAILJET_API_KEY", "")
    secret = env.get("MAILJET_API_SECRET", "")
    sender = env.get("MAILJET_SENDER", "") or env.get("MAILJET_EMAIL", "")
    own = env.get("MAILJET_EMAIL", "")

    print(f"файл: {ENV_FILE.relative_to(ROOT)}")
    print(f"ключ: {'задан (' + str(len(key)) + ' симв.)' if key else 'пусто'}"
          f" | secret: {'задан' if secret else 'пусто'}"
          f" | sender: {sender or 'пусто'}")
    if not key or not secret:
        print("\nКлючей ещё нет. Где взять: Mailjet → Account → REST API → "
              "API Key Management (создать ключ), затем сюда:\n"
              "  MAILJET_API_KEY=...\n  MAILJET_API_SECRET=...\n"
              "  MAILJET_SENDER=<адрес из Sender domains, подтверждённый>")
        return 1

    print("\nотправители:")
    if not show_senders(key, secret):
        return 2

    if not args.send:
        print("\n(отправка не запрашивалась — добавьте --send)")
        return 0

    target = args.to or own
    if not target:
        print("\nнекому отправлять: в файле нет MAILJET_EMAIL, укажите --to")
        return 3
    if not sender:
        print("\nне от кого отправлять: пуст MAILJET_SENDER/MAILJET_EMAIL")
        return 3

    print(f"\nтестовое письмо → {target}:")
    ok = send_test(key, secret, sender, target)
    print("итог:", "письмо принято Mailjet" if ok else "отправка не прошла")
    return 0 if ok else 4


if __name__ == "__main__":
    sys.exit(main())
