#!/usr/bin/env python3
"""Прописать SPF/DKIM в зону dynv6 через RFC 2136 (`nsupdate` + TSIG) — L106.

Зачем: REST API dynv6 v2 записи создаёт (их видно в `GET /zones/{id}/records`),
но авторитативные серверы dynv6 зону не отдают (SOA serial 0). В их документации
(https://dynv6.com/docs/apis, раздел «DNS Update») штатный путь для DNS — как раз
TSIG-ключ + `nsupdate`. Ключ генерируется в панели dynv6 (зона → Keys) и
выглядит так:

    hmac-sha256:tsig-123.dynv6.com  YourSHAREDsecret==

Ключ можно передать аргументом `--key`, а можно положить в `.env.dynv6.local`
строкой `DYNV6_TSIG=...` — тогда он читается сам. Секрет никогда не печатается.

Что делает:
    --spf            — перезаписать TXT на апексе (SPF для Mailjet)
    --dkim <value>   — добавить TXT `mailjet._domainkey.<домен>` (значение из Mailjet)
    --ipv4 <addr>    — добавить A на апексе (например, адрес Vercel-стенда)
    --dry-run        — показать, что уйдёт в nsupdate, ничего не отправляя
    --check          — только проверить, что DNS реально отвечает

Примеры:
    .venv/bin/python scripts/dns_nsupdate.py --spf --dry-run
    .venv/bin/python scripts/dns_nsupdate.py --spf --dkim 'k=rsa; p=MIGf...'
    .venv/bin/python scripts/dns_nsupdate.py --check
"""

from __future__ import annotations

import argparse
import pathlib
import shutil
import subprocess
import sys

ENV_FILE = pathlib.Path(__file__).resolve().parent.parent / ".env.dynv6.local"
SPF_VALUE = '"v=spf1 include:spf.mailjet.com ?all"'
SERVER = "ns1.dynv6.com"


def load_env(path: pathlib.Path = ENV_FILE) -> dict[str, str]:
    """Прочитать `.env`-файл без внешних зависимостей."""
    data: dict[str, str] = {}
    try:
        for line in path.read_text(encoding="utf-8", errors="ignore").splitlines():
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            key, value = line.split("=", 1)
            data[key.strip()] = value.strip()
    except OSError as exc:
        print(f"не читается {path.name}: {exc}")
    return data


def _dig(name: str, kind: str, server: str = "") -> str:
    command = ["dig", "+time=8", "+tries=1", "+short"]
    if server:
        command.append(f"@{server}")
    command += [name, kind]
    try:
        out = subprocess.run(command, capture_output=True, text=True, timeout=25)  # noqa: S603
    except Exception as exc:  # noqa: BLE001
        return f"dig не отработал: {exc}"
    return out.stdout.strip() or "(пусто)"


def _quote(value: str) -> str:
    """TXT-значение в кавычках для nsupdate; кавычки не дублируем."""
    clean = value.strip()
    if clean.startswith('"') and clean.endswith('"'):
        return clean
    return f'"{clean}"'


def build_script(domain: str, *, spf: bool, dkim: str, ipv4: str, key: str) -> list[str]:
    """Собрать сценарий для nsupdate (docs: key — последней строкой перед send)."""
    lines = [f"server {SERVER}", f"zone {domain}"]
    if spf:
        lines.append(f"update delete {domain} TXT")
        lines.append(f"update add {domain} 300 TXT {SPF_VALUE}")
    if dkim.strip():
        lines.append(f"update delete mailjet._domainkey.{domain} TXT")
        lines.append(f"update add mailjet._domainkey.{domain} 300 TXT {_quote(dkim)}")
    if ipv4.strip():
        lines.append(f"update delete {domain} A")
        lines.append(f"update add {domain} 300 A {ipv4.strip()}")
    lines.append(f"key {key.strip()}")
    lines.append("send")
    return lines


def _mask(lines: list[str]) -> list[str]:
    """Спрятать секрет TSIG при печати."""
    out = []
    for line in lines:
        if line.startswith("key "):
            parts = line.split()
            secret = parts[-1] if len(parts) > 2 else ""
            out.append(" ".join(parts[:-1]) + f" {secret[:4]}…[{len(secret)} симв.]")
        else:
            out.append(line)
    return out


def main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(add_help=True)
    parser.add_argument("--spf", action="store_true", help="перезаписать SPF TXT на апексе")
    parser.add_argument("--dkim", default="", help="значение DKIM из панели Mailjet")
    parser.add_argument("--ipv4", default="", help="A-запись апекса (например, 76.76.21.21)")
    parser.add_argument("--key", default="", help="TSIG: 'hmac-sha256:tsig-N.dynv6.com SECRET=='")
    parser.add_argument("--dry-run", action="store_true", help="только показать сценарий")
    parser.add_argument("--check", action="store_true", help="спросить DNS и показать ответ")
    args = parser.parse_args(argv[1:])

    env = load_env()
    domain = env.get("DYNV6_DOMAIN", "") or "ai-factory.dynv6.net"
    key = args.key.strip() or env.get("DYNV6_TSIG", "").strip()

    if args.check:
        print("=== SPF ===")
        for server in ("", SERVER):
            print(f"  @{server or 'системный'}: {_dig(domain, 'TXT', server)}")
        print("=== DKIM ===")
        dkim_name = f"mailjet._domainkey.{domain}"
        for server in ("", SERVER):
            answer = _dig(dkim_name, "TXT", server)[:100]
            print(f"  @{server or 'системный'}: {answer}")
        return 0

    if not (args.spf or args.dkim.strip() or args.ipv4.strip()):
        print("нечего делать: укажите --spf, --dkim и/или --ipv4 (или --check)")
        return 2

    if args.dry_run:
        script = build_script(
            domain,
            spf=args.spf,
            dkim=args.dkim,
            ipv4=args.ipv4,
            key=key or "hmac-sha256:tsig-N.dynv6.com SECRET==",
        )
        print("\n".join(_mask(script)))
        if not key:
            print("(TSIG-ключа нет — это только предпросмотр)")
        return 0

    if not key:
        print("нет TSIG-ключа: панель dynv6 → зона → Keys → сгенерировать;")
        print("положить в .env.dynv6.local строкой DYNV6_TSIG=... или передать --key")
        return 2

    nsupdate = shutil.which("nsupdate")
    if not nsupdate:
        print("в системе нет nsupdate (пакет bind9-dnsutils)")
        return 2

    script = build_script(domain, spf=args.spf, dkim=args.dkim, ipv4=args.ipv4, key=key)
    print("сценарий:")
    print("\n".join("  " + line for line in _mask(script)))
    try:
        proc = subprocess.run(  # noqa: S603
            [nsupdate],
            input="\n".join(script) + "\n",
            capture_output=True,
            text=True,
            timeout=90,
        )
    except Exception as exc:  # noqa: BLE001
        print(f"nsupdate не отработал: {type(exc).__name__}: {exc}")
        return 1
    print(f"nsupdate rc={proc.returncode}")
    if proc.stdout.strip():
        print(proc.stdout.strip()[:600])
    if proc.stderr.strip():
        print("stderr:", proc.stderr.strip()[:600])
    print("=== что теперь отвечает DNS ===")
    print(f"  SPF  @{SERVER}: {_dig(domain, 'TXT', SERVER)}")
    print(f"  DKIM @{SERVER}: {_dig(f'mailjet._domainkey.{domain}', 'TXT', SERVER)[:100]}")
    return 0 if proc.returncode == 0 else 1


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))
