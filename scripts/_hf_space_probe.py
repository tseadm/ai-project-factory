"""Живой замер L45: доступен ли Hugging Face API с этой машины.

Зонд ничего не создаёт и не меняет: он только читает `GET /api/whoami-v2` и
`GET /api/spaces/<owner>/<name>` и печатает, чем именно закончился запрос
(DNS-адрес, таймаут, обрыв TLS). Нужен, чтобы «живой замер невозможен» было
числом, а не предположением: в сети, где `huggingface.co` подменён DNS и
рвётся TLS по SNI, зонд обязан честно сказать `unreachable`, а не упасть.
"""

from __future__ import annotations

import os
import socket
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

import httpx  # noqa: E402

from factory.services.deployer import HF_API, hf_space_url  # noqa: E402

HOST = "huggingface.co"
PROBES = (
    ("whoami", f"{HF_API}/whoami-v2"),
    ("space", f"{HF_API}/spaces/owner/proj"),
)


def load_env(path: Path = ROOT / ".env.real") -> None:
    """Подхватить `.env.real`: токен HF нужен только как заголовок и не печатается."""
    if not path.is_file():
        return
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, value = line.partition("=")
        os.environ.setdefault(key.strip(), value.strip())


def dns() -> list[str]:
    """Что отдаёт системный DNS для `huggingface.co`."""
    try:
        infos = socket.getaddrinfo(HOST, 443, proto=socket.IPPROTO_TCP)
    except OSError as exc:  # pragma: no cover — сеть решает
        return [f"DNS error: {exc}"]
    return sorted({info[4][0] for info in infos})


def probe(url: str, token: str) -> tuple[str, float, str]:
    """Один запрос: `(исход, секунды, текст)` — без падений наружу."""
    headers = {"Authorization": f"Bearer {token}"} if token else {}
    started = time.perf_counter()
    try:
        with httpx.Client(timeout=15.0) as client:
            resp = client.get(url, headers=headers)
    except Exception as exc:  # noqa: BLE001 — зонд обязан пережить любую сеть
        spent = time.perf_counter() - started
        return type(exc).__name__, spent, str(exc)[:200] or repr(exc)
    spent = time.perf_counter() - started
    return f"HTTP {resp.status_code}", spent, resp.text[:200]


def main() -> None:
    load_env()
    token = os.environ.get("FACTORY_HF_TOKEN", "")
    print(f"L45 probe: {HOST}, token={'yes' if token else 'no'}")
    print(f"DNS: {', '.join(dns()) or '(пусто)'}")
    print(f"Ожидаемый URL Space: {hf_space_url('owner', 'proj')}")
    outcomes: list[str] = []
    for name, url in PROBES:
        outcome, spent, detail = probe(url, token)
        outcomes.append(outcome)
        print(f"[{name}] {url}")
        print(f"  -> {outcome} за {spent:.2f} с")
        print(f"  -> {detail}")
    if all(outcome == "HTTP 200" for outcome in outcomes):
        print("Итог: HF API отвечает — живой замер L45 можно снимать.")
    else:
        print("Итог: HF API недоступен — живой деплой L45 с этой машины не снять.")


if __name__ == "__main__":
    main()
