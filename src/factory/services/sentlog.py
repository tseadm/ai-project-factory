"""Общий журнал отправок: кому фабрика уже писала (раздел 7.4).

`state["outreach_log"]` живёт внутри одного потока, поэтому два разных проекта
могли написать одному предприятию дважды. Здесь — общий на процесс и на
проекты журнал `data/outreach_sent.json` (по образцу [`OptOutStore`]):
кто, что, когда и с каким результатом ушло наружу.

Он же — источник правды для троттлинга:

* `already_sent(email, days)` — писали ли адресату за последние N дней
  (cooldown: «повторно не пишем»);
* `count_today()` — сколько писем ушло за сутки (лимит на ящик);
* `count_today_domain(domain)` — сколько ушло на один домен за сутки.

Fail-closed: если файл существует, но не читается или не разбирается,
отправка запрещается исключением [`LedgerError`] — «не смогли проверить»
трактуется как «нельзя писать», а не «на всякий случай отправим».

Dry-run записи (SMTP не настроен, письмо никуда не ушло) журналируются с
`dry_run=True` и **не считаются** отправкой: ни в cooldown, ни в суточные
лимиты.
"""

from __future__ import annotations

import json
import logging
import os
import threading
from datetime import UTC, datetime, timedelta
from pathlib import Path

from factory.services import journal
from factory.services.optout import email_domain, normalize_email

logger = logging.getLogger("factory.services.sentlog")

STORE_VERSION = 1


class LedgerError(ValueError):
    """Журнал отправок не читается/не разбирается (fail-closed)."""


class DuplicateContactError(RuntimeError):
    """Этому адресату уже писали — повтор запрещён (cooldown)."""


class ThrottledError(RuntimeError):
    """Сработал лимит троттлинга: суточный или на домен."""


def _now() -> datetime:
    return datetime.now(UTC)


def _parse_time(value: object) -> datetime | None:
    """ISO-строка -> aware datetime (черёз UTC). Нечитаемое -> `None`."""
    raw = str(value or "").strip()
    if not raw:
        return None
    try:
        parsed = datetime.fromisoformat(raw.replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=UTC)
    return parsed.astimezone(UTC)


class SentLedger:
    """Журнал отправок на диске (JSON, атомарная запись, кэш по mtime)."""

    def __init__(self, path: str | Path = ""):
        self.path = Path(path) if str(path) else Path("data/outreach_sent.json")
        self._lock = threading.Lock()
        self._mtime: float | None = None
        self._entries: list[dict] = []

    # ------------------------------------------------------------- чтение

    def entries(self) -> list[dict]:
        """Все записи журнала (битый файл -> `LedgerError`)."""
        with self._lock:
            return [dict(item) for item in self._read()]

    def already_sent(self, email: object, days: int = 30) -> dict | None:
        """Последняя реальная отправка на адрес в пределах `days`. `None` — не писали."""
        addr = normalize_email(email)
        if not addr or int(days) <= 0:
            return None
        border = _now() - timedelta(days=int(days))
        with self._lock:
            entries = self._read()
        matches = [
            entry
            for entry in entries
            if self._is_real(entry)
            and normalize_email(entry.get("email")) == addr
            and (stamp := _parse_time(entry.get("sent_at"))) is not None
            and stamp >= border
        ]
        if not matches:
            return None
        return max(matches, key=lambda e: str(e.get("sent_at") or ""))

    def count_today(self, email: str = "*") -> int:
        """Сколько реальных писем ушло за текущие сутки (UTC)."""
        return len(self._today(self._read(), email))

    def count_today_sender(self, sender: object) -> int:
        """Сколько реальных писем ушло с этот ящик за сутки (ротация отправителей).

        Один ящик на холодную рассылку — прямой путь в спам-листы и под лимиты
        провайдера (Gmail ~500 писем в сутки, Яндекс — меньше). Ротация
        смотрит на этот счётчик и выбирает наименее загруженный ящик.
        """
        target = normalize_email(sender)
        if not target:
            return 0
        return sum(
            1
            for entry in self._today(self._read(), "*")
            if normalize_email(entry.get("sender")) == target
        )

    def count_today_domain(self, domain: object) -> int:
        """Сколько реальных писем ушло на домен за текущие сутки."""
        target = str(domain or "").strip().lower()
        if not target:
            return 0
        return sum(
            1
            for entry in self._today(self._read(), "*")
            if email_domain(entry.get("email")) == target
        )

    # ------------------------------------------------------------ запись

    def record(
        self,
        email: object,
        *,
        lead_id: str = "",
        project_id: str = "",
        subject: str = "",
        dry_run: bool = False,
        status: str = "sent",
        message_id: str = "",
        sender: str = "",
    ) -> dict:
        """Записать попытку отправки. Идемпотентно по (email, message_id, status)."""
        addr = normalize_email(email)
        if not addr:
            raise ValueError("некорректный адрес для журнала отправок")
        entry = {
            "email": addr,
            "domain": email_domain(addr),
            "lead_id": str(lead_id or ""),
            "project_id": str(project_id or ""),
            "subject": str(subject or "")[:200],
            "dry_run": bool(dry_run),
            "status": str(status or "sent"),
            "message_id": str(message_id or ""),
            # Ящик-отправитель: по нему видно, кто именно из пула отправил
            # письмо, и он же — счётчик ротации (`count_today_sender`).
            "sender": normalize_email(sender),
            "sent_at": _now().isoformat(),
        }
        with self._lock:
            entries = self._read_or_reset()
            entries.append(entry)
            self._write(entries)
        logger.info(
            "Журнал отправок: %s (%s, dry_run=%s)", addr, entry["status"], entry["dry_run"],
        )
        return dict(entry)

    # ------------------------------------------------------- внутреннее

    @staticmethod
    def _is_real(entry: dict) -> bool:
        """Запись означает реально ушедшее письмо, а не dry-run и не ошибку."""
        return not entry.get("dry_run") and str(entry.get("status") or "sent") == "sent"

    def _today(self, entries: list[dict], email: str) -> list[dict]:
        today = _now().date()
        addr = normalize_email(email)
        result: list[dict] = []
        for entry in entries:
            if not self._is_real(entry):
                continue
            stamp = _parse_time(entry.get("sent_at"))
            if stamp is None or stamp.date() != today:
                continue
            if addr != "*" and normalize_email(entry.get("email")) != addr:
                continue
            result.append(entry)
        return result

    def _read(self) -> list[dict]:
        """Записи журнала. Битый файл или недоступная база -> `LedgerError`."""
        if journal.configured():
            # L74: в Postgres журнал общий для всех инстансов, кэша по mtime нет.
            try:
                raw = journal.read(journal.SENTLOG, self.path)
            except journal.JournalUnavailable as exc:
                raise LedgerError(str(exc)) from exc
            raw_entries = raw.get("entries") if isinstance(raw, dict) else raw
            if raw is None:
                raw_entries = []
            if not isinstance(raw_entries, list):
                raise LedgerError(f"{self.path}: ожидался список записей")
            self._entries = [
                entry
                for entry in raw_entries
                if isinstance(entry, dict) and normalize_email(entry.get("email"))
            ]
            return self._entries
        if not self.path.exists():
            self._entries, self._mtime = [], None
            return []
        try:
            mtime = self.path.stat().st_mtime
        except OSError as exc:
            raise LedgerError(str(exc)) from exc
        if self._mtime == mtime:
            return self._entries
        try:
            raw = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            raise LedgerError(f"{self.path}: {exc}") from exc
        raw_entries = raw.get("entries") if isinstance(raw, dict) else raw
        if not isinstance(raw_entries, list):
            raise LedgerError(f"{self.path}: ожидался список записей")
        self._entries = [
            entry
            for entry in raw_entries
            if isinstance(entry, dict) and normalize_email(entry.get("email"))
        ]
        self._mtime = mtime
        return self._entries

    def _read_or_reset(self) -> list[dict]:
        """Записи для изменения: повреждённый файл уводим в резервную копию.

        Недоступная база — не «повреждённый файл»: спасать в `.broken` нечего,
        поэтому отказ уходит наверх как есть (L74) — иначе письмо записалось бы
        в пустой журнал, которого никто не увидит.
        """
        try:
            return list(self._read())
        except LedgerError as exc:
            if journal.configured():
                raise
            logger.error(
                "Журнал отправок повреждён (%s) — файл сохранён как %s.broken",
                exc, self.path.name,
            )
            self._backup_broken()
            return []

    def _backup_broken(self) -> None:
        try:
            self.path.replace(self.path.with_name(f"{self.path.name}.broken"))
        except OSError:
            pass
        self._entries, self._mtime = [], None

    def _write(self, entries: list[dict]) -> None:
        payload = {"version": STORE_VERSION, "entries": entries}
        if journal.configured():
            # Fail-closed: не записалось — письмо не считается отправленным.
            if not journal.write(journal.SENTLOG, self.path, payload):
                raise LedgerError("журнал отправок не записан: Postgres недоступен")
            self._entries = list(entries)
            return
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_name(self.path.name + ".tmp")
        tmp.write_text(
            json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8",
        )
        os.replace(tmp, self.path)
        self._entries = list(entries)
        try:
            self._mtime = self.path.stat().st_mtime
        except OSError:
            self._mtime = None
