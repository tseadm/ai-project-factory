"""Аккаунты, magic-link и кредиты на забеги (L63).

До L63 ключи задавались только строкой `FACTORY_TENANT_API_KEYS`: чтобы кто-то
получил доступ, владелец вручную придумывал slug, генерировал ключ и правил
`.env` — ни входа из интерфейса, ни ограничения на число забегов не было.
Здесь появляется ровно это:

* **вход по magic-link** — `request_login(email)` создаёт одноразовую ссылку
  `/auth/<токен>` со сроком жизни; письмо фабрика **не отправляет** (наружу
  ничего без гейта), ссылка возвращается владельцу в ответе;
* **аккаунт = тенант** — подтверждение ссылки создаёт аккаунт со slug'ом из
  e-mail (детерминированно) и выданным ключом: он работает в той же проверке,
  что и ключи из `.env`;
* **кредиты на забеги** — новый аккаунт получает `auth_credits` забегов, каждый
  новый поток списывает один (повторный запуск того же потока — нет);
* **ключ можно перевыпустить** (`rotate_key`) — старый сразу перестаёт работать.

Хранилище — один JSON (`data/accounts.json`, `FACTORY_ACCOUNTS_PATH`), запись
атомарная. Битый файл читается как пустой: доступ по ключам из `.env` от этого
не зависит, а аккаунты просто придётся завести заново.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import os
import re
import secrets
from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

ACCOUNTS_FILE = "accounts.json"
DEFAULT_PATH = Path("data/accounts.json")
DEFAULT_CREDITS = 3
TOKEN_TTL_MINUTES = 15
TOKEN_BYTES = 24
KEY_BYTES = 16
MAX_TOKENS = 200
MAX_ACCOUNTS = 1000
EMAIL_RE = re.compile(r"^[^@\s]{1,64}@[A-Za-z0-9][A-Za-z0-9.-]{0,190}\.[A-Za-z]{2,12}$")
SLUG_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,63}$")
# Реферальный код приглашения (L65): ссылка `/login?ref=<код>`.
REF_RE = re.compile(r"^[a-z0-9]{4,24}$")


def _now() -> str:
    return datetime.now(UTC).isoformat(timespec="seconds")


def _int(value: Any, default: int = 0) -> int:
    """Терпимое чтение числа: битая запись в файле не должна ронять чтение."""
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def valid_email(value: Any) -> str:
    """Нормализованный e-mail или пусто, если это не похоже на адрес."""
    mail = str(value or "").strip().lower()
    if not mail or len(mail) > 254 or not EMAIL_RE.match(mail):
        return ""
    return mail


def slug_of(email: str) -> str:
    """Slug тенанта из e-mail: локальная часть + короткий хеш (детерминированно)."""
    mail = valid_email(email)
    if not mail:
        return ""
    local = mail.split("@", 1)[0]
    base = re.sub(r"[^a-z0-9]+", "-", local).strip("-")[:24] or "user"
    digest = hashlib.sha256(mail.encode("utf-8")).hexdigest()[:6]
    slug = f"{base}-{digest}"
    return slug if SLUG_RE.match(slug) else ""


def clean_ref(value: Any) -> str:
    """Код приглашения из ссылки `?ref=…`: пусто, если это не похоже на код."""
    code = str(value or "").strip().lower()
    return code if REF_RE.match(code) else ""


def new_api_key() -> str:
    """Новый tenant-ключ: 32 шестнадцатеричных символа."""
    return secrets.token_hex(KEY_BYTES)


def key_hint(key: str) -> str:
    """Подсказка ключа для интерфейса: хвост из четырёх символов."""
    text = str(key or "")
    return f"…{text[-4:]}" if len(text) >= 8 else ""


@dataclass(frozen=True)
class Account:
    """Аккаунт фабрики: он же тенант, у него свой ключ и кредиты на забеги."""

    slug: str
    email: str
    api_key: str = ""
    credits: int = 0
    created_at: str = ""
    last_login_at: str = ""

    def as_dict(self) -> dict[str, Any]:
        """Полная запись — для файла (внутри ключ)."""
        return {
            "slug": self.slug,
            "email": self.email,
            "api_key": self.api_key,
            "credits": self.credits,
            "created_at": self.created_at,
            "last_login_at": self.last_login_at,
        }

    def as_public_dict(self) -> dict[str, Any]:
        """Для интерфейса и API: ключа нет, только подсказка."""
        return {
            "slug": self.slug,
            "email": self.email,
            "credits": self.credits,
            "key_hint": key_hint(self.api_key),
            "created_at": self.created_at,
            "last_login_at": self.last_login_at,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> Account:
        return cls(
            slug=str(data.get("slug") or ""),
            email=str(data.get("email") or ""),
            api_key=str(data.get("api_key") or ""),
            credits=max(0, _int(data.get("credits"), 0)),
            created_at=str(data.get("created_at") or ""),
            last_login_at=str(data.get("last_login_at") or ""),
        )


@dataclass(frozen=True)
class LoginLink:
    """Одноразовая ссылка входа: путь `/auth/<токен>` и срок жизни."""

    token: str
    expires_at: str

    @property
    def path(self) -> str:
        return f"/auth/{self.token}"

    def as_dict(self) -> dict[str, Any]:
        return {"path": self.path, "expires_at": self.expires_at}


class AccountStore:
    """Файл аккаунтов и ссылок входа: чтение, запись, выдача ключей."""

    def __init__(
        self,
        path: Path | str = DEFAULT_PATH,
        *,
        ttl_minutes: int = TOKEN_TTL_MINUTES,
        auth_credits: int = DEFAULT_CREDITS,
    ) -> None:
        self.path = Path(path)
        self.ttl_minutes = max(1, int(ttl_minutes))
        self.auth_credits = max(0, int(auth_credits))

    # ------------------------------------------------------------ файл
    def _read(self) -> dict[str, Any]:
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
        except Exception:  # noqa: BLE001 — нет файла/битый JSON не повод падать
            return {"accounts": {}, "tokens": {}}
        if not isinstance(data, dict):
            return {"accounts": {}, "tokens": {}}
        accounts = data.get("accounts") if isinstance(data.get("accounts"), dict) else {}
        tokens = data.get("tokens") if isinstance(data.get("tokens"), dict) else {}
        return {"accounts": dict(accounts), "tokens": dict(tokens)}

    def _write(self, data: dict[str, Any]) -> bool:
        payload = {"accounts": data.get("accounts") or {}, "tokens": data.get("tokens") or {}}
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            tmp = self.path.with_name(self.path.name + ".tmp")
            tmp.write_text(
                json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8",
            )
            os.replace(tmp, self.path)
            return True
        except OSError:
            return False

    # ------------------------------------------------------------ чтение
    def list(self) -> list[Account]:
        """Все аккаунты (по slug) — битые записи пропускаются."""
        out: list[Account] = []
        for slug, row in sorted(self._read()["accounts"].items()):
            if not isinstance(row, dict) or not SLUG_RE.match(str(slug)):
                continue
            account = Account.from_dict({**row, "slug": str(slug)})
            if account.api_key:
                out.append(account)
        return out

    def get(self, slug: str) -> Account | None:
        key = str(slug or "").strip().lower()
        for account in self.list():
            if account.slug == key:
                return account
        return None

    def by_email(self, email: str) -> Account | None:
        mail = valid_email(email)
        if not mail:
            return None
        for account in self.list():
            if account.email == mail:
                return account
        return None

    def by_key(self, token: str) -> Account | None:
        """Аккаунт по предъявленному ключу (сравнение постоянного времени)."""
        raw = str(token or "").strip()
        if not raw:
            return None
        presented = raw.encode("utf-8", "replace")
        for account in self.list():
            # bytes, а не str: compare_digest не принимает не-ASCII строки,
            # а прислать в заголовке могут что угодно.
            if hmac.compare_digest(presented, account.api_key.encode("utf-8")):
                return account
        return None

    def balance(self, slug: str) -> int:
        account = self.get(slug)
        return account.credits if account is not None else 0

    # ------------------------------------------------------------ вход
    def _alive(self, row: dict[str, Any]) -> bool:
        expires = str(row.get("expires_at") or "")
        if not expires:
            return False
        try:
            moment = datetime.fromisoformat(expires)
        except ValueError:
            return False
        return moment > datetime.now(UTC)

    def request_login(self, email: str, *, ref: str = "") -> LoginLink | None:
        """Выдать одноразовую ссылку входа. Неверный e-mail -> None.

        `ref` — реферальный код приглашения (L65): он едет вместе со ссылкой,
        чтобы подтверждение входа засчитало приглашение, а не потеряло его.
        """
        mail = valid_email(email)
        if not mail:
            return None
        data = self._read()
        tokens = {
            token: row
            for token, row in data["tokens"].items()
            if isinstance(row, dict) and self._alive(row)
        }
        token = secrets.token_urlsafe(TOKEN_BYTES)
        expires = (datetime.now(UTC) + timedelta(minutes=self.ttl_minutes)).isoformat(
            timespec="seconds",
        )
        row: dict[str, Any] = {"email": mail, "expires_at": expires}
        code = clean_ref(ref)
        if code:
            row["ref"] = code
        tokens[token] = row
        if len(tokens) > MAX_TOKENS:
            ordered = sorted(tokens.items(), key=lambda kv: str(kv[1].get("expires_at") or ""))
            tokens = dict(ordered[-MAX_TOKENS:])
        data["tokens"] = tokens
        self._write(data)
        return LoginLink(token=token, expires_at=expires)

    def token_info(self, token: str) -> dict[str, str]:
        """Что лежит в живой ссылке входа: e-mail и реф-код (L65).

        Читается до `confirm_login`, чтобы отличить регистрацию по приглашению
        от повторного входа уже существующего аккаунта.
        """
        row = self._read()["tokens"].get(str(token or "").strip())
        if not isinstance(row, dict) or not self._alive(row):
            return {}
        return {"email": valid_email(row.get("email")), "ref": clean_ref(row.get("ref"))}

    def confirm_login(self, token: str, *, credits: int | None = None) -> Account | None:
        """Подтвердить ссылку: создать аккаунт с ключом или обновить вход.

        Ссылка одноразовая: после подтверждения токен удаляется. Просроченный
        токен тоже удаляется — «вечных» ключей в файле не остаётся.
        """
        raw = str(token or "").strip()
        if not raw:
            return None
        data = self._read()
        row = data["tokens"].get(raw)
        if not isinstance(row, dict):
            return None
        data["tokens"].pop(raw, None)
        if not self._alive(row):
            self._write(data)
            return None
        mail = valid_email(row.get("email"))
        slug = slug_of(mail)
        if not slug:
            self._write(data)
            return None
        existing = data["accounts"].get(slug)
        now = _now()
        if isinstance(existing, dict):
            account = replace(
                Account.from_dict({**existing, "slug": slug}), email=mail, last_login_at=now,
            )
        else:
            start = self.auth_credits if credits is None else max(0, int(credits))
            account = Account(
                slug=slug,
                email=mail,
                api_key=new_api_key(),
                credits=start,
                created_at=now,
                last_login_at=now,
            )
        if len(data["accounts"]) >= MAX_ACCOUNTS and slug not in data["accounts"]:
            self._write(data)
            return None
        data["accounts"][slug] = account.as_dict()
        self._write(data)
        return account

    # ------------------------------------------------------------ кредиты
    def ensure(self, email: str, *, credits: int = 0) -> Account | None:
        """Аккаунт по e-mail: найти или завести (без входа по ссылке)."""
        mail = valid_email(email)
        slug = slug_of(mail)
        if not slug:
            return None
        existing = self.get(slug)
        if existing is not None:
            return existing
        data = self._read()
        now = _now()
        account = Account(
            slug=slug,
            email=mail,
            api_key=new_api_key(),
            credits=max(0, int(credits)),
            created_at=now,
            last_login_at="",
        )
        data["accounts"][slug] = account.as_dict()
        self._write(data)
        return account

    def grant(self, email: str, credits: int) -> Account | None:
        """Начислить кредиты (аккаунта нет — заводится с нулём и начислением)."""
        account = self.ensure(email)
        if account is None:
            return None
        return self._add_credits(account.slug, max(0, int(credits)))

    def add_credits(self, slug: str, credits: int) -> Account | None:
        """Начислить кредиты по slug тенанта (реферальный забег, L65)."""
        return self._add_credits(str(slug or "").strip().lower(), max(0, int(credits)))

    def spend(self, slug: str, n: int = 1) -> tuple[bool, int]:
        """Списать забеги: `(получилось, остаток)`. Нет кредитов — не списываем."""
        need = max(1, int(n))
        account = self.get(slug)
        if account is None:
            return False, 0
        if account.credits < need:
            return False, account.credits
        updated = self._add_credits(account.slug, -need)
        return (updated is not None), (updated.credits if updated is not None else account.credits)

    def _add_credits(self, slug: str, delta: int) -> Account | None:
        data = self._read()
        row = data["accounts"].get(slug)
        if not isinstance(row, dict):
            return None
        account = Account.from_dict({**row, "slug": slug})
        account = replace(account, credits=max(0, account.credits + int(delta)))
        data["accounts"][slug] = account.as_dict()
        self._write(data)
        return account

    def rotate_key(self, slug: str) -> Account | None:
        """Перевыпустить ключ: старый перестаёт работать сразу."""
        data = self._read()
        row = data["accounts"].get(str(slug or "").strip().lower())
        if not isinstance(row, dict):
            return None
        account = replace(
            Account.from_dict({**row, "slug": str(slug)}), api_key=new_api_key(),
        )
        data["accounts"][account.slug] = account.as_dict()
        self._write(data)
        return account
