"""Список отказов (opt-out): кому письма больше не отправляются (раздел 7.4).

Холодная рассылка регулируется (GDPR / CAN-SPAM / 152-ФЗ): одного
`List-Unsubscribe` в письме мало — нужен журнал, который переживает
перезапуск процесса и применяется ДО отправки. Стор — JSON-файл
(`data/optout.json`), единственный источник правды для правила
«этому адресу больше не пишем».

Fail-closed: если файл существует, но не читается или не разбирается,
отправка запрещается исключением [`SuppressedError`], а не «на всякий
случай отправим».

Два уровня подавления:

* точный адрес — `owner@shop.ru`;
* весь домен   — `*@shop.ru` (владелец попросил не писать всей компании).
"""

from __future__ import annotations

import json
import logging
import os
import re
import threading
from datetime import UTC, datetime
from pathlib import Path

from factory.services import journal

logger = logging.getLogger("factory.services.optout")

_EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")
STORE_VERSION = 1


def normalize_email(value: object) -> str:
    """Адрес к каноническому виду: нижний регистр, без пробелов и `mailto:`."""
    raw = str(value or "").strip().lower()
    if raw.startswith("mailto:"):
        raw = raw[len("mailto:"):]
    return raw


def email_domain(value: object) -> str:
    """Домен адреса (`""`, если адрес без `@`)."""
    return normalize_email(value).partition("@")[2]


def _valid_pattern(pattern: str) -> bool:
    if pattern.startswith("*@"):
        domain = pattern[2:]
        return bool(domain) and "." in domain and " " not in domain
    return bool(_EMAIL_RE.match(pattern))


class OptOutStoreError(ValueError):
    """Файл списка отказов не читается/не разбирается (fail-closed)."""


class SuppressedError(PermissionError):
    """Адресат в списке отказов (или список недоступен) — отправка запрещена."""

    def __init__(self, message: str, email: str = "", reason: str = "unsubscribed"):
        super().__init__(message)
        self.email = email
        self.reason = reason


class OptOutStore:
    """Постоянный список отказов на диске (JSON, атомарная запись)."""

    def __init__(self, path: str | Path = ""):
        self.path = Path(path) if str(path) else Path("data/optout.json")
        self._lock = threading.Lock()
        self._mtime: float | None = None
        self._entries: list[dict] = []

    # ------------------------------------------------------------- публичный API

    def check(self, email: object) -> None:
        """Запретить отправку, если адрес или его домен в списке (fail-closed)."""
        addr = normalize_email(email)
        if not addr:
            return
        with self._lock:
            try:
                match = self._match(addr)
            except OptOutStoreError as exc:
                raise SuppressedError(
                    f"список отказов недоступен ({exc}) — отправка запрещена",
                    email=addr,
                    reason="store_unreadable",
                ) from exc
        if match:
            reason = str(match.get("reason") or "unsubscribed")
            raise SuppressedError(
                f"{addr} в списке отказов (причина: {reason})",
                email=addr,
                reason=reason,
            )

    def is_suppressed(self, email: object) -> bool:
        """Есть ли адрес/домен в списке. Битый стор -> `OptOutStoreError`."""
        addr = normalize_email(email)
        if not addr:
            return False
        with self._lock:
            return self._match(addr) is not None

    def suppress(self, email: object, reason: str = "unsubscribed", source: str = "") -> dict:
        """Добавить адрес или `*@домен` в список. Идемпотентно."""
        pattern = normalize_email(email)
        if not _valid_pattern(pattern):
            raise ValueError(f"некорректный адрес для списка отказов: {email!r}")
        with self._lock:
            entries = self._read_or_reset()
            for entry in entries:
                if normalize_email(entry.get("email")) == pattern:
                    entry["reason"] = reason or str(entry.get("reason") or "unsubscribed")
                    if source:
                        entry["source"] = source
                    self._write(entries)
                    return dict(entry)
            record = {
                "email": pattern,
                "reason": reason or "unsubscribed",
                "source": source,
                "created_at": datetime.now(UTC).isoformat(),
            }
            entries.append(record)
            self._write(entries)
        logger.info("Адрес %s добавлен в список отказов (%s)", pattern, record["reason"])
        return dict(record)

    def remove(self, email: object) -> bool:
        """Убрать адрес из списка. `True` — если запись была."""
        pattern = normalize_email(email)
        with self._lock:
            try:
                entries = list(self._read())
            except OptOutStoreError as exc:
                logger.error("Список отказов не прочитан: %s", exc)
                return False
            kept = [e for e in entries if normalize_email(e.get("email")) != pattern]
            if len(kept) == len(entries):
                return False
            self._write(kept)
        logger.info("Адрес %s удалён из списка отказов", pattern)
        return True

    def records(self) -> list[dict]:
        """Все записи списка (битый файл -> пусто + запись в лог)."""
        with self._lock:
            try:
                return [dict(x) for x in self._read()]
            except OptOutStoreError as exc:
                logger.error("Список отказов не прочитан: %s", exc)
                return []

    # ------------------------------------------------------------------ внутреннее

    def _match(self, addr: str) -> dict | None:
        domain = email_domain(addr)
        for entry in self._read():
            pattern = normalize_email(entry.get("email"))
            if pattern == addr:
                return entry
            if pattern.startswith("*@") and domain == pattern[2:]:
                return entry
        return None

    def _read(self) -> list[dict]:
        """Записи журнала. Битый файл или недоступная база -> `OptOutStoreError`."""
        if journal.configured():
            # L74: в Postgres список общий для всех инстансов, кэша по mtime нет.
            try:
                raw = journal.read(journal.OPTOUT, self.path)
            except journal.JournalUnavailable as exc:
                raise OptOutStoreError(str(exc)) from exc
            raw_entries = raw.get("entries") if isinstance(raw, dict) else raw
            if raw is None:
                raw_entries = []
            if not isinstance(raw_entries, list):
                raise OptOutStoreError(f"{self.path}: ожидался список записей")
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
            raise OptOutStoreError(str(exc)) from exc
        if self._mtime == mtime:
            return self._entries
        try:
            raw = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            raise OptOutStoreError(f"{self.path}: {exc}") from exc
        raw_entries = raw.get("entries") if isinstance(raw, dict) else raw
        if not isinstance(raw_entries, list):
            raise OptOutStoreError(f"{self.path}: ожидался список записей")
        self._entries = [
            entry
            for entry in raw_entries
            if isinstance(entry, dict) and normalize_email(entry.get("email"))
        ]
        self._mtime = mtime
        return self._entries

    def _read_or_reset(self) -> list[dict]:
        """Записи для изменения: повреждённый файл уводим в резервную копию.

        Недоступная база — не «повреждённый файл»: отказ уходит наверх как есть
        (L74), иначе отказ от рассылки записался бы в пустой список, которого
        никто не прочитает.
        """
        try:
            return list(self._read())
        except OptOutStoreError as exc:
            if journal.configured():
                raise
            logger.error(
                "Список отказов повреждён (%s) — файл сохранён как %s.broken",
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
            # Fail-closed: отказ записи означает запрет отправки, а не тихую потерю.
            if not journal.write(journal.OPTOUT, self.path, payload):
                raise OptOutStoreError("список отказов не записан: Postgres недоступен")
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
