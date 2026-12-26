"""Свой домен продукта (L90): привязка к площадке и честные DNS-записи.

Паритет с Lovable: «Use your own domain». Владелец даёт домен, фабрика
привязывает его к проекту на площадке деплоя (Vercel/Netlify) и отдаёт
человеческие DNS-записи — `@` и `www`. Нет токена площадки — dry-run: план
записей есть, вызовов в сеть нет.

Привязанный домен живёт в `data/domains.json` и становится публичным адресом
продукта (`share.address`, L88): «Поделиться» делится уже своим доменом, а не
техническим адресом площадки. Домен нормализуется (`HTTPS://Example.com/www/`
→ `example.com`), `localhost` и IP-адреса доменом не становятся.
"""

from __future__ import annotations

import json
import logging
import re
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import httpx

logger = logging.getLogger("factory.domain")

VERCEL_API = "https://api.vercel.com"
NETLIFY_API = "https://api.netlify.com/api/v1"
#: Адреса площадок для DNS-записей: apex — A/ALIAS, www — CNAME.
VERCEL_APEX_IP = "76.76.21.21"
VERCEL_CNAME = "cname.vercel-dns.com"
NETLIFY_CNAME = "apex-loadbalancer.netlify.com"
RENDER_APEX_IP = "216.24.57.1"
#: Куда складывать привязанные домены, если в настройках путь не задан.
DEFAULT_DOMAINS_PATH = Path("data/domains.json")
DOMAIN_MAX = 253
_LABEL = re.compile(r"^[a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?$")


def normalize_domain(value: Any) -> str:
    """Домен из чего угодно: `HTTPS://Example.com/www/` → `example.com`.

    Пустая строка — не домен: `localhost`, IP-адрес, мусор и всё длиннее 253
    символов доменом не становятся. Punycode (`xn--p1ai`) годен.
    """
    text = str(value or "").strip().lower()
    if not text:
        return ""
    if "://" in text:
        text = text.split("://", 1)[1]
    text = text.split("/", 1)[0].split("?", 1)[0].split("#", 1)[0]
    if "@" in text:
        return ""
    if ":" in text:
        text = text.split(":", 1)[0]
    text = text.strip(".")
    if not text or len(text) > DOMAIN_MAX:
        return ""
    if text == "localhost" or text.endswith(".localhost"):
        return ""
    labels = text.split(".")
    if len(labels) < 2:
        return ""
    if all(label.isdigit() for label in labels):  # IP-адрес — не домен
        return ""
    if not all(_LABEL.match(label) for label in labels):
        return ""
    if len(labels[-1]) < 2:  # TLD: `com`, `dev`, `xn--p1ai`
        return ""
    return text


def dns_records(domain: str, platform: str, target: str = "") -> list[dict[str, str]]:
    """DNS-записи домена: apex `@` и `www` — то, что владелец вставляет в DNS.

    Площадка неизвестна — честный минимум: только `www` CNAME на `target`
    (если он известен). Выдумывать A-записи для площадки, которой мы не знаем,
    нельзя: домен «привязался» бы в пустоту.
    """
    host = normalize_domain(domain)
    if not host:
        return []
    plat = str(platform or "").strip().lower()
    if plat == "vercel":
        return [
            {"name": "@", "type": "A", "value": VERCEL_APEX_IP},
            {"name": "www", "type": "CNAME", "value": VERCEL_CNAME},
        ]
    if plat == "netlify":
        return [
            {"name": "@", "type": "ALIAS", "value": NETLIFY_CNAME},
            {"name": "www", "type": "CNAME", "value": NETLIFY_CNAME},
        ]
    if plat == "render":
        return [
            {"name": "@", "type": "A", "value": RENDER_APEX_IP},
            {"name": "www", "type": "CNAME", "value": target or host},
        ]
    if target:
        return [{"name": "www", "type": "CNAME", "value": target}]
    return []


def platform_for(settings: Any, platform: str = "") -> str:
    """Площадка продукта: явная или по токенам (Vercel раньше Netlify)."""
    plat = str(platform or "").strip().lower()
    if plat in ("vercel", "netlify", "render"):
        return plat
    if str(getattr(settings, "vercel_token", "") or "").strip():
        return "vercel"
    if str(getattr(settings, "netlify_token", "") or "").strip():
        return "netlify"
    return ""


def _token_for(settings: Any, platform: str) -> str:
    """Токен площадки, который умеет привязывать домены (пусто -> dry-run)."""
    if platform == "vercel":
        return str(getattr(settings, "vercel_token", "") or "").strip()
    if platform == "netlify":
        return str(getattr(settings, "netlify_token", "") or "").strip()
    return ""


def path_of(settings: Any) -> Path:
    """Где лежит список привязанных доменов (`FACTORY_DOMAINS_PATH`)."""
    raw = getattr(settings, "domains_path", None)
    return Path(raw) if raw else DEFAULT_DOMAINS_PATH


def _read(settings: Any) -> dict[str, dict[str, Any]]:
    """Прочитать привязанные домены. Нет файла или битый JSON -> пусто."""
    path = path_of(settings)
    if not path.is_file():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    if not isinstance(data, dict):
        return {}
    return {str(k): v for k, v in data.items() if isinstance(v, dict)}


def _write(settings: Any, data: dict[str, dict[str, Any]]) -> bool:
    """Записать привязанные домены. Битый диск не роняет ответ, а логируется."""
    path = path_of(settings)
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(
            json.dumps(data, ensure_ascii=False, indent=2, sort_keys=True),
            encoding="utf-8",
        )
    except OSError as exc:
        logger.warning("Домены не записаны в %s: %s", path, exc)
        return False
    return True


def get(settings: Any, project_id: str) -> dict[str, Any] | None:
    """Привязанный домен продукта (или None)."""
    record = _read(settings).get(str(project_id or "").strip())
    if not record:
        return None
    host = normalize_domain(record.get("domain"))
    if not host:
        return None
    return {
        "domain": host,
        "url": f"https://{host}",
        "platform": str(record.get("platform") or ""),
        "dns": record.get("dns") if isinstance(record.get("dns"), list) else [],
        "attached_at": str(record.get("attached_at") or ""),
    }


def url(settings: Any, project_id: str) -> str:
    """`https://<домен>` привязанного домена продукта или пустая строка."""
    record = get(settings, project_id)
    return str(record["url"]) if record else ""


def records(settings: Any) -> dict[str, dict[str, Any]]:
    """Все привязанные домены (для отчёта и CLI)."""
    out: dict[str, dict[str, Any]] = {}
    for pid in sorted(_read(settings)):
        record = get(settings, pid)
        if record:
            out[pid] = record
    return out


@dataclass(frozen=True)
class DomainResult:
    """Итог привязки дома: привязан ли, где, и какие DNS-записи нужны."""

    ok: bool
    domain: str = ""
    url: str = ""
    platform: str = ""
    dns: list[dict[str, str]] = field(default_factory=list)
    attached: bool = False
    dry_run: bool = False
    detail: str = ""

    def as_dict(self) -> dict[str, Any]:
        return {
            "ok": self.ok,
            "domain": self.domain,
            "url": self.url,
            "platform": self.platform,
            "dns": list(self.dns),
            "attached": self.attached,
            "dry_run": self.dry_run,
            "detail": self.detail,
        }

    def as_line(self) -> str:
        if self.dry_run:
            return f"домен {self.domain}: dry-run — {self.detail}"
        if not self.ok:
            return f"домен {self.domain}: не привязан — {self.detail}"
        return f"домен {self.domain} привязан ({self.platform}) — {self.detail}"


def _vercel_attach(settings: Any, project_id: str, host: str, timeout: float) -> dict[str, Any]:
    """Привязать домен к проекту Vercel (`POST /v10/projects/<id>/domains`)."""
    headers = {"Authorization": f"Bearer {_token_for(settings, 'vercel')}"}
    try:
        with httpx.Client(timeout=timeout) as client:
            resp = client.post(
                f"{VERCEL_API}/v10/projects/{project_id}/domains",
                headers=headers,
                json={"name": host},
            )
    except httpx.HTTPError as exc:
        return {"ok": False, "attached": False, "detail": f"Vercel API недоступен: {exc}"}
    if resp.status_code < 300:
        return {"ok": True, "attached": True, "detail": "домен добавлен в проект Vercel"}
    if resp.status_code == 409:
        return {"ok": True, "attached": False, "detail": "домен уже привязан к проекту Vercel"}
    return {
        "ok": False, "attached": False,
        "detail": f"Vercel отказал: HTTP {resp.status_code} {resp.text[:200]}",
    }


def _netlify_attach(settings: Any, project_id: str, host: str, timeout: float) -> dict[str, Any]:
    """Привязать домен к сайту Netlify (`POST /sites/<id>/domains`)."""
    from factory.services.deployer import Deployer

    site_id = Deployer.from_settings(settings).netlify_site_id(project_id)
    if not site_id:
        return {
            "ok": False, "attached": False,
            "detail": "сайт Netlify для проекта не найден и не создан",
        }
    headers = {"Authorization": f"Bearer {_token_for(settings, 'netlify')}"}
    try:
        with httpx.Client(timeout=timeout) as client:
            resp = client.post(
                f"{NETLIFY_API}/sites/{site_id}/domains",
                headers=headers,
                json={"name": host},
            )
    except httpx.HTTPError as exc:
        return {"ok": False, "attached": False, "detail": f"Netlify API недоступен: {exc}"}
    if resp.status_code < 300:
        return {"ok": True, "attached": True, "detail": f"домен добавлен в сайт {site_id}"}
    if resp.status_code in (400, 422) and "exists" in resp.text.lower():
        return {"ok": True, "attached": False, "detail": "домен уже привязан к сайту Netlify"}
    return {
        "ok": False, "attached": False,
        "detail": f"Netlify отказал: HTTP {resp.status_code} {resp.text[:200]}",
    }


def attach(
    settings: Any,
    project_id: str,
    domain: str,
    *,
    platform: str = "",
    target: str = "",
    timeout: float = 30.0,
) -> DomainResult:
    """Привязать свой домен к продукту и вернуть DNS-записи для владельца.

    Токена площадки нет — dry-run: записи DNS и адрес `https://домен` есть,
    вызова в сеть нет. Домен привязан (или уже был привязан) — он попадает в
    `data/domains.json` и становится публичным адресом продукта.
    """
    pid = str(project_id or "").strip()
    host = normalize_domain(domain)
    if not pid or not host:
        return DomainResult(
            ok=False, domain=host,
            detail="нужны project_id и домен вида example.com",
        )
    plat = platform_for(settings, platform)
    dns = dns_records(host, plat, target)
    if plat and plat not in ("vercel", "netlify"):
        # Площадка деплоя есть (например, Render), но домен через API она не
        # привязывает: честно говорим это, а не «нет токена» и не «ok».
        return DomainResult(
            ok=False, domain=host, url=f"https://{host}", platform=plat, dns=dns,
            detail="площадка не умеет привязывать домены: укажите platform=vercel|netlify",
        )
    if not _token_for(settings, plat):
        return DomainResult(
            ok=False, domain=host, url=f"https://{host}", platform=plat, dns=dns,
            dry_run=True,
            detail=(
                "нет токена площадки (FACTORY_VERCEL_TOKEN / FACTORY_NETLIFY_TOKEN): "
                "домен не привязан, DNS-записи — ниже"
            ),
        )
    outcome = (
        _vercel_attach(settings, pid, host, timeout)
        if plat == "vercel"
        else _netlify_attach(settings, pid, host, timeout)
    )
    if not outcome["ok"]:
        return DomainResult(
            ok=False, domain=host, url=f"https://{host}", platform=plat, dns=dns,
            detail=str(outcome["detail"]),
        )
    data = _read(settings)
    data[pid] = {
        "domain": host,
        "platform": plat,
        "dns": dns,
        "attached_at": datetime.now(UTC).isoformat(),
    }
    _write(settings, data)
    return DomainResult(
        ok=True, domain=host, url=f"https://{host}", platform=plat, dns=dns,
        attached=bool(outcome["attached"]), detail=str(outcome["detail"]),
    )


def detach(settings: Any, project_id: str) -> bool:
    """Забыть домен продукта в списке фабрики (на площадке он остаётся)."""
    pid = str(project_id or "").strip()
    data = _read(settings)
    if pid not in data:
        return False
    data.pop(pid, None)
    _write(settings, data)
    return True


def status(settings: Any, project_id: str = "") -> dict[str, Any]:
    """Что известно о доменах: площадка, токены (только «SET»/«EMPTY») и записи."""
    plat = platform_for(settings)
    view: dict[str, Any] = {
        "configured": bool(_token_for(settings, plat)),
        "platform": plat,
        "path": str(path_of(settings)),
        "domains": records(settings),
    }
    if project_id:
        view["project_id"] = project_id
        view["domain"] = get(settings, project_id)
    return view
