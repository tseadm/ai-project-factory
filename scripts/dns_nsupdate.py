#!/usr/bin/env python3
"""Прописать SPF/DKIM/A в зону dynv6 через RFC 2136 (UPDATE + TSIG) — L106.

Зачем: REST API dynv6 v2 записи создаёт (их видно в `GET /zones/{id}/records`),
но авторитативные серверы dynv6 зону из API не берут. Штатный путь из их
документации (https://dynv6.com/docs/apis, раздел «DNS Update») — TSIG-ключ из
панели (зона → Keys) и динамическое обновление зоны. Ключ выглядит так:

    hmac-sha256:tsig-123.dynv6.com  YourSHAREDsecret==

Ключ можно передать аргументом `--key`, а можно положить в `.env.dynv6.local`
строкой `DYNV6_TSIG=...` — тогда он читается сам. Секрет никогда не печатается.

Почему не `/usr/bin/nsupdate`: бинарник из состава macOS (BIND 9.10) на этой
машине не умеет ни UDP-отправку (`Communication … timed out`), ни TCP
(`dns_request_createvia3: not implemented`), хотя `dig +tcp` до тех же серверов
работает. Поэтому обновление собирается `dnspython` и уходит по TCP.

ВНИМАНИЕ, семантика dynv6: один UPDATE заменяет **весь** набор записей зоны —
всё, чего в этом UPDATE нет, из DNS пропадает (проверено: после `--spf` была
только TXT-запись, после `--ipv4` — только A, SPF исчез). Поэтому либо
перечисляйте нужные записи в одной команде, либо берите `--all`: он собирает
SPF + A (`DYNV6_IPV4`) + DKIM (`DYNV6_DKIM`) из `.env.dynv6.local`.

ВНИМАНИЕ, вторая мина: если зону снести (панелью или пустым UPDATE), серверы
начинают отвечать `REFUSED` (в dnspython это всплывает как `BadSignature` —
он проверяет подпись уже у ответа), и дальше ни один UPDATE не проходит: зоны
нет. Поэтому перед отправкой скрипт спрашивает SOA у NS: если зоны нет, он
ничего не шлёт, а говорит, что именно сделать в панели.

Что делает:
    --spf            — перезаписать TXT на апексе (SPF для Mailjet)
    --dkim <value>   — добавить TXT `mailjet._domainkey.<домен>` (значение из Mailjet)
    --ipv4 <addr>    — добавить A на апексе (например, адрес Vercel-стенда)
    --all            — SPF + DKIM + A из `.env.dynv6.local` (что там есть)
    --dry-run        — показать, что уйдёт в UPDATE, ничего не отправляя
    --check          — только проверить, что DNS реально отвечает

Примеры:
    .venv/bin/python scripts/dns_nsupdate.py --all --dry-run
    .venv/bin/python scripts/dns_nsupdate.py --all
    .venv/bin/python scripts/dns_nsupdate.py --spf --dkim 'k=rsa; p=MIGf...' --ipv4 76.76.21.21
    .venv/bin/python scripts/dns_nsupdate.py --check
"""

from __future__ import annotations

import argparse
import pathlib
import subprocess
import sys

ENV_FILE = pathlib.Path(__file__).resolve().parent.parent / ".env.dynv6.local"
SPF_VALUE = '"v=spf1 include:spf.mailjet.com ?all"'
SERVERS = ("2.31.204.27", "159.69.43.243", "95.216.144.82")
TIMEOUT = 20
ATTEMPTS = 2
ALGOS = {"hmac-sha256": "hmac-sha256.", "hmac-sha512": "hmac-sha512.",
         "hmac-md5": "hmac-md5.sig-alg.reg.int."}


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


def _zone_status(domain: str, server: str) -> str:
    """Статус зоны на сервере: `NOERROR` — зона есть, `NXDOMAIN` — её нет.

    Спрашиваем SOA по TCP: живая пустая зона dynv6 отвечает `NOERROR` с SOA
    `ns1.dynv6.net.`, а снесённая — `NXDOMAIN` с пустой AUTHORITY, и тогда
    любой UPDATE гарантированно получит `REFUSED`.
    """
    command = ["dig", "+tcp", "+time=8", "+tries=1", f"@{server}", domain, "SOA"]  # noqa: S603
    try:
        out = subprocess.run(command, capture_output=True, text=True, timeout=25)  # noqa: S603
    except Exception as exc:  # noqa: BLE001
        return f"dig не отработал: {exc}"
    for line in out.stdout.splitlines():
        if "status:" in line:
            return line.split("status:", 1)[1].split(",", 1)[0].strip()
    return "нет ответа"


def zone_alive(domain: str, servers: tuple[str, ...] = SERVERS) -> bool:
    """True — хоть один NS знает зону (иначе UPDATE слать некуда)."""
    print(f"зона {domain} на серверах:")
    alive = False
    for server in servers:
        status = _zone_status(domain, server)
        print(f"  {server}: {status}")
        alive = alive or status == "NOERROR"
    return alive


def _quote(value: str) -> str:
    """TXT-значение в кавычках; уже заключённое в кавычки не дублируем."""
    clean = value.strip()
    if clean.startswith('"') and clean.endswith('"'):
        return clean
    return f'"{clean}"'


def parse_key(raw: str) -> tuple[str, str, str]:
    """'hmac-sha256:tsig-N.dynv6.com SECRET==' -> (алгоритм, имя, секрет)."""
    algo_raw, rest = raw.split(":", 1)
    name, secret = rest.split(None, 1)
    algo = ALGOS.get(algo_raw.lower(), algo_raw if algo_raw.endswith(".") else algo_raw + ".")
    return algo, name.rstrip("."), secret.strip()


def build_changes(domain: str, *, spf: bool, dkim: str, ipv4: str) -> list[tuple]:
    """Список изменений: (действие, имя, тип, значение).

    Сначала ВСЕ удаления, потом ВСЕ добавления: удаление в dynv6 снимает запись
    целиком (по имени и типу), поэтому «delete/add» вперемешку съедает ранее
    добавленные значения (проверено: из двух A-адресов оставался последний).
    """
    deletes: list[tuple] = []
    adds: list[tuple] = []
    if spf:
        deletes.append(("delete", domain, "TXT", ""))
        adds.append(("add", domain, "TXT", SPF_VALUE))
    if dkim.strip():
        name = f"mailjet._domainkey.{domain}"
        deletes.append(("delete", name, "TXT", ""))
        adds.append(("add", name, "TXT", _quote(dkim)))
    addrs = [part.strip() for part in ipv4.split(",") if part.strip()]
    if addrs:
        deletes.append(("delete", domain, "A", ""))
        adds += [("add", domain, "A", addr) for addr in addrs]
    return deletes + adds


def show_changes(changes: list[tuple]) -> None:
    for action, name, kind, value in changes:
        shown = value if len(value) <= 80 else value[:60] + f"…[{len(value)} симв.]"
        print(f"  {action} {name} {kind} {shown}")


def _relative(fqdn: str, zone: str) -> str:
    """`mailjet._domainkey.зона` -> `mailjet._domainkey`; апекс -> пустая строка."""
    suffix = "." + zone
    if fqdn == zone:
        return ""
    if fqdn.endswith(suffix):
        return fqdn[: -len(suffix)]
    return fqdn


def run_update(zone: str, changes: list[tuple], key: str,
               servers: tuple[str, ...] = SERVERS) -> bool:
    """Отправить UPDATE с TSIG по TCP; True — хоть один сервер ответил NOERROR.

    Каждому серверу — по `ATTEMPTS` попытки: NS dynv6 отвечает не всегда
    (`95.216.144.82` часто молчит), а первый отказ ещё не значит, что зона
    пропала. `BadSignature` в выводе — это про подпись **ответа**: сервер
    отказал (`REFUSED`) и подписал отказ, поэтому настоящая причина обычно
    «зоны нет» или «ключ не тот».
    """
    import time

    import dns.query
    import dns.rcode
    import dns.tsigkeyring
    import dns.update

    algo, name, secret = parse_key(key)
    keyring = dns.tsigkeyring.from_text({name + ".": secret})
    ok = False
    for server in servers:
        for attempt in range(1, ATTEMPTS + 1):
            upd = dns.update.UpdateMessage(zone, keyring=keyring, keyalgorithm=algo)
            for action, fqdn, kind, value in changes:
                target = _relative(fqdn, zone)
                if action == "delete":
                    upd.delete(target, kind)
                else:
                    upd.add(target, 300, kind, value)
            try:
                resp = dns.query.tcp(upd, server, timeout=TIMEOUT)
            except Exception as exc:  # noqa: BLE001
                print(f"  {server}: {type(exc).__name__}: {exc}")
                if attempt < ATTEMPTS:
                    time.sleep(2)
                continue
            text = dns.rcode.to_text(resp.rcode())
            print(f"  {server}: {text}")
            if text == "NOERROR":
                ok = True
                break
            if attempt < ATTEMPTS:
                time.sleep(2)
    if not ok:
        print("  подсказка: отказ подписи/прав — сверьте TSIG-ключ (панель dynv6 →")
        print("  зона → Keys) и что сама зона ещё существует (см. статус выше).")
    return ok


def main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(add_help=True)
    parser.add_argument("--spf", action="store_true", help="перезаписать SPF TXT на апексе")
    parser.add_argument("--dkim", default="", help="значение DKIM из панели Mailjet")
    parser.add_argument("--ipv4", default="",
                        help="A-запись(и) апекса через запятую ('216.198.79.1,64.29.17.1')")
    parser.add_argument("--all", action="store_true",
                        help="SPF + DKIM (DYNV6_DKIM) + A (DYNV6_IPV4) из .env.dynv6.local")
    parser.add_argument("--key", default="", help="TSIG: 'hmac-sha256:tsig-N.dynv6.com SECRET=='")
    parser.add_argument("--dry-run", action="store_true", help="только показать изменения")
    parser.add_argument("--check", action="store_true", help="спросить DNS и показать ответ")
    args = parser.parse_args(argv[1:])

    env = load_env()
    domain = env.get("DYNV6_DOMAIN", "") or "ai-factory.dynv6.net"
    key = args.key.strip() or env.get("DYNV6_TSIG", "").strip()
    dkim_name = f"mailjet._domainkey.{domain}"
    if args.all:
        args.spf = True
        args.dkim = args.dkim.strip() or env.get("DYNV6_DKIM", "")
        args.ipv4 = args.ipv4.strip() or env.get("DYNV6_IPV4", "")

    if args.check:
        print("=== зона ===")
        zone_alive(domain)
        print("=== SPF ===")
        for server in ("", "2.31.204.27", "159.69.43.243"):
            print(f"  @{server or 'системный'}: {_dig(domain, 'TXT', server)[:110]}")
        print("=== DKIM ===")
        for server in ("", "2.31.204.27", "159.69.43.243"):
            print(f"  @{server or 'системный'}: {_dig(dkim_name, 'TXT', server)[:110]}")
        print("=== A ===")
        print(f"  @2.31.204.27: {_dig(domain, 'A', '2.31.204.27')[:60]}")
        return 0

    changes = build_changes(domain, spf=args.spf, dkim=args.dkim, ipv4=args.ipv4)
    if not changes:
        print("нечего делать: укажите --spf, --dkim и/или --ipv4 (или --check)")
        return 2

    print(f"зона {domain}, серверы {', '.join(SERVERS)}:")
    show_changes(changes)

    if args.dry_run:
        if not key:
            print("(TSIG-ключа нет — это только предпросмотр)")
        return 0

    if not key:
        print("нет TSIG-ключа: панель dynv6 → зона → Keys → сгенерировать;")
        print("положить в .env.dynv6.local строкой DYNV6_TSIG=... или передать --key")
        return 2

    if not zone_alive(domain):
        print("  зоны на серверах dynv6 НЕТ — UPDATE отклонят (REFUSED), не отправляю.")
        print("  панель dynv6.com → Add zone → то же имя, затем Keys → новый TSIG-ключ,")
        print("  и API token (Settings) → в .env.dynv6.local как DYNV6_TSIG / DYNV6_TOKEN.")
        return 3

    print("UPDATE:")
    ok = run_update(domain, changes, key)
    print("=== что теперь отвечает DNS ===")
    print(f"  SPF  @2.31.204.27: {_dig(domain, 'TXT', '2.31.204.27')[:110]}")
    print(f"  DKIM @2.31.204.27: {_dig(dkim_name, 'TXT', '2.31.204.27')[:110]}")
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))
