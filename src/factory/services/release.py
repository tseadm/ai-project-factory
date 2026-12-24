"""Появление продукта в свет — обязательный шаг конвейера (L58).

Раунд L28 сделал публикацию «последней милей», но она осталась опцией:
`_route_after_growth` при неодобренном гейте отправлял поток прямо в reporting,
и фабрика отчитывалась о продукте, которого никто не видел, — с рекомендацией
continue/kill по нулевым метрикам.

Здесь — детерминированный вердикт «продукт в свете или нет». Факты берутся
только из состояния (результат деплоя, записи публикаций, журнал писем): ни
LLM, ни сети. Dry-run не считается выходом в свет: манифест на диске — не
публичный адрес, а «отправлено» без токена — не отправка.
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

RELEASE_FILE = "release.json"

# Каналы, которые считаются настоящим появлением продукта на людях.
# Пакет Product Hunt (лежит на диске) и очередь ролика в aicon сюда НЕ входят:
# кнопку «Опубликовать» жмёт человек, сам по себе файл никого не увидел.
PUBLIC_PLATFORMS: tuple[str, ...] = ("telegram", "email", "web", "landing")

CHANNEL_NAMES: dict[str, str] = {
    "telegram": "Telegram",
    "email": "письма",
    "web": "веб",
    "landing": "лендинг",
}

# Причины, по которым деплой не даёт публичного адреса (для человека).
DEPLOY_REASONS: dict[str, str] = {
    "verification_failed": "деплой пропущен: независимая верификация не пройдена",
    "backend_not_hosted": (
        "продукту нужен бэкенд, а хостинг не настроен "
        "(FACTORY_RENDER_API_KEY / FACTORY_HF_TOKEN / FACTORY_VERCEL_TOKEN)"
    ),
    "mobile_store_not_configured": (
        "мобильное приложение не выкладывается веб-хостингом: нужны аккаунты "
        "App Store / Google Play (шаги — в MOBILE_RELEASE.md)"
    ),
    "no_git_remote": "нет публичного git remote — хостингу нечего собирать",
}


def _now() -> str:
    return datetime.now(UTC).isoformat()


def _name(channel: str) -> str:
    return CHANNEL_NAMES.get(channel, channel or "канал")


def project_dir(workdir_root: Path | str, project_id: str) -> Path:
    """Каталог проекта — тот же, что у деплоера (`project_id[:32]`)."""
    return Path(workdir_root) / str(project_id or "")[:32]


@dataclass(frozen=True)
class ReleaseReport:
    """Вердикт: продукт в свете или нет, где именно и что мешает."""

    released: bool
    live_url: str = ""
    channels: tuple[str, ...] = ()
    reason: str = ""
    gate_id: str = ""
    checked_at: str = ""

    def as_dict(self) -> dict[str, Any]:
        return {
            "released": self.released,
            "live_url": self.live_url,
            "channels": list(self.channels),
            "reason": self.reason,
            "gate_id": self.gate_id,
            "checked_at": self.checked_at or _now(),
        }

    def as_line(self) -> str:
        if self.released:
            parts: list[str] = []
            if self.live_url:
                parts.append(f"живой адрес {self.live_url}")
            if self.channels:
                parts.append("каналы: " + ", ".join(_name(c) for c in self.channels))
            return "продукт в свете — " + (", ".join(parts) or "публикация выполнена")
        return f"продукт НЕ в свете — {self.reason or 'причина не установлена'}"


def deploy_url(deploy: Any) -> tuple[str, str]:
    """Публичный адрес деплоя: (url, причина). Пустой url = адреса нет."""
    if not isinstance(deploy, dict) or not deploy:
        return "", "деплой не выполнялся"
    if deploy.get("skipped"):
        reason = str(deploy.get("reason") or "verification_failed")
        return "", DEPLOY_REASONS.get(reason, "деплой пропущен")
    if not deploy.get("ok"):
        reason = str(deploy.get("reason") or "")
        return "", DEPLOY_REASONS.get(reason, "деплой не удался")
    if deploy.get("dry_run"):
        return "", (
            "деплой в dry-run: токена хостинга нет и публичного адреса не появилось "
            "(FACTORY_NETLIFY_TOKEN / FACTORY_VERCEL_TOKEN / FACTORY_RENDER_API_KEY / "
            "FACTORY_HF_TOKEN)"
        )
    url = str(deploy.get("url") or "").strip()
    if not url:
        return "", "хостинг не вернул публичный адрес"
    return url, ""


def public_channels(published: list[Any] | None, outreach_log: list[Any] | None) -> list[str]:
    """Каналы, где публикация ДЕЙСТВИТЕЛЬНО состоялась (не dry-run, без ошибки)."""
    channels: list[str] = []
    for record in published or []:
        if not isinstance(record, dict):
            continue
        if record.get("dry_run") or record.get("error"):
            continue
        if str(record.get("status") or "").lower() in ("error", "pending_render", "enqueue_failed"):
            continue
        platform = str(record.get("platform") or "")
        if platform not in PUBLIC_PLATFORMS:
            continue
        if platform not in channels:
            channels.append(platform)
    sent = any(
        isinstance(record, dict)
        and not record.get("dry_run")
        and str(record.get("status") or "").lower() == "sent"
        for record in (outreach_log or [])
    )
    if sent and "email" not in channels:
        channels.append("email")
    return channels


def evaluate(
    deploy: Any = None,
    published: list[Any] | None = None,
    outreach_log: list[Any] | None = None,
    *,
    gate_id: str = "",
    gate_approved: bool = False,
) -> ReleaseReport:
    """Вердикт «появление в свет» по фактам состояния (без сети и без LLM)."""
    url, deploy_why = deploy_url(deploy)
    channels = public_channels(published, outreach_log)
    if url or channels:
        return ReleaseReport(True, url, tuple(channels), "", gate_id, _now())
    problems: list[str] = []
    if gate_id and not gate_approved:
        problems.append(
            f"публикация ждёт решения владельца: гейт {gate_id} (`factory gate decide`)"
        )
    if deploy_why:
        problems.append(deploy_why)
    if not problems:
        problems.append("ни деплоя, ни публикаций: публичной точки входа нет")
    return ReleaseReport(False, "", (), "; ".join(problems), gate_id, _now())


def release_path(project_dir: Path | str) -> Path:
    return Path(project_dir) / RELEASE_FILE


def read_release(project_dir: Path | str) -> dict[str, Any]:
    """Вердикт с диска (пусто, если файла нет или он битый)."""
    try:
        data = json.loads(release_path(project_dir).read_text(encoding="utf-8"))
    except Exception:  # noqa: BLE001 — нет файла/битый JSON не повод падать
        return {}
    return data if isinstance(data, dict) else {}


def write_release(project_dir: Path | str, data: dict[str, Any]) -> Path:
    """Записать вердикт в `release.json` проекта."""
    path = release_path(project_dir)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    return path


def release_line(data: dict[str, Any] | None) -> str:
    """Строка для отчёта владельцу."""
    if not isinstance(data, dict) or not data:
        return "появление в свет не проверялось"
    report = ReleaseReport(
        released=bool(data.get("released")),
        live_url=str(data.get("live_url") or ""),
        channels=tuple(str(c) for c in (data.get("channels") or [])),
        reason=str(data.get("reason") or ""),
        gate_id=str(data.get("gate_id") or ""),
        checked_at=str(data.get("checked_at") or ""),
    )
    return report.as_line()
