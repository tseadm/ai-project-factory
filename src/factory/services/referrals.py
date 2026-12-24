"""Реферальная петля: приглашение → релиз приглашённого → бесплатный забег (L65).

L63 дал аккаунты и кредиты забегов, L64 — витрины и каталог ниш, но рост всё ещё
упирался в ручную работу владельца: сколько людей он позовёт, столько забегов и
будет. Здесь появляется петля, которую можно измерить:

* **код владельца** — детерминированный из slug (`code_of`), ссылка
  `/login?ref=<код>`; код не меняется между запусками, поэтому ссылку можно
  поставить в пост, в письмо и в подпись;
* **приглашение** (`register`) — приглашённый вошёл по ссылке и завёл аккаунт;
  пишется один раз, повторный вход кто-то-кого не переписывает, свой собственный
  код и неизвестный код не засчитываются;
* **кредит за релиз** (`claim_release`) — пригласивший получает бесплатный забег
  не за регистрацию, а за то, что приглашённый **дошёл до релиза** (продукт
  в свете). Иначе выгодно было бы звать пустые регистрации; начисление
  идемпотентно — один приглашённый приносит один забег;
* **счётчик K** (`loop_k`) — тот же множитель роста, что в плане:
  `релизов на владельца × показов на релиз × конверсия показа в новый забег`,
  то есть приглашённых забегов на владельца.

Хранилище — один JSON (`data/referrals.json`, `FACTORY_REFERRALS_PATH`): `codes`
(код → владелец) и `invited` (приглашённый → кто позвал, дошёл ли до релиза,
начислено ли). Запись атомарная, битый файл читается как пустой: петля — это
учёт, а не доступ, и падать из-за него фабрика не должна. Наружу ничего не
отправляется: рефералы не рассылают писем.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

REFERRALS_FILE = "referrals.json"
DEFAULT_PATH = Path("data/referrals.json")
# Сколько бесплатных забегов получает пригласивший за приглашённого до релиза.
DEFAULT_REWARD = 1
CODE_LEN = 10
CODE_RE = re.compile(r"^[a-z0-9]{4,24}$")
SLUG_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,63}$")
MAX_INVITED = 500
MAX_OWNERS = 500


def _now() -> str:
    return datetime.now(UTC).isoformat(timespec="seconds")


def _clean_slug(value: Any) -> str:
    """Slug владельца/приглашённого: пусто, если это не похоже на тенанта."""
    text = str(value or "").strip().lower()
    return text if SLUG_RE.match(text) else ""


def code_of(slug: str) -> str:
    """Реферальный код владельца: детерминированный из slug.

    Детерминированность важнее «секретности»: ссылка из поста или письма должна
    работать и после перезапуска фабрики, а код — это не пароль (он только
    называет, кого позвали, и не даёт доступа).
    """
    clean = _clean_slug(slug)
    if not clean:
        return ""
    return hashlib.sha256(f"ref:{clean}".encode()).hexdigest()[:CODE_LEN]


def valid_code(value: Any) -> str:
    """Код приглашения, если он вообще может быть кодом (иначе пусто)."""
    code = str(value or "").strip().lower()
    return code if CODE_RE.match(code) else ""


def invite_path(code: str) -> str:
    """Путь ссылки приглашения: `/login?ref=<код>` (пусто — код негодный)."""
    key = valid_code(code)
    return f"/login?ref={key}" if key else ""


def invite_url(code: str, base_url: str = "") -> str:
    """Полная ссылка приглашения: с адресом фабрики или одним путём."""
    path = invite_path(code)
    if not path:
        return ""
    base = str(base_url or "").rstrip("/")
    return f"{base}{path}" if base else path


@dataclass(frozen=True)
class Invite:
    """Приглашение: кто позвал, кого и чем всё кончилось."""

    slug: str
    by: str
    code: str = ""
    at: str = ""
    released: bool = False
    rewarded: bool = False
    project_id: str = ""

    def as_dict(self) -> dict[str, Any]:
        return {
            "slug": self.slug,
            "by": self.by,
            "code": self.code,
            "at": self.at,
            "released": self.released,
            "rewarded": self.rewarded,
            "project_id": self.project_id,
        }

    def as_line(self) -> str:
        tail = self.project_id or "—"
        state = "начислено" if self.rewarded else ("релиз есть" if self.released else "ждём релиз")
        return f"{self.slug} → {self.by} ({tail}, {state})"

    @classmethod
    def from_dict(cls, slug: str, data: dict[str, Any]) -> Invite:
        return cls(
            slug=_clean_slug(slug),
            by=_clean_slug(data.get("by")),
            code=valid_code(data.get("code")),
            at=str(data.get("at") or ""),
            released=bool(data.get("released")),
            rewarded=bool(data.get("rewarded")),
            project_id=str(data.get("project_id") or ""),
        )


@dataclass(frozen=True)
class ReferralStats:
    """Реферальная сводка одного владельца."""

    slug: str
    code: str = ""
    invites: tuple[Invite, ...] = ()
    reward: int = DEFAULT_REWARD

    @property
    def invited(self) -> int:
        return len(self.invites)

    @property
    def released(self) -> int:
        return sum(1 for invite in self.invites if invite.released)

    @property
    def rewarded(self) -> int:
        return sum(1 for invite in self.invites if invite.rewarded)

    @property
    def credits(self) -> int:
        return self.rewarded * max(0, self.reward)

    def as_dict(self, base_url: str = "") -> dict[str, Any]:
        return {
            "slug": self.slug,
            "code": self.code,
            "path": invite_path(self.code),
            "url": invite_url(self.code, base_url),
            "invited": self.invited,
            "released": self.released,
            "rewarded": self.rewarded,
            "reward": self.reward,
            "credits": self.credits,
            "invites": [invite.as_dict() for invite in self.invites],
        }

    def as_line(self) -> str:
        link = invite_path(self.code) or "—"
        return (
            f"{self.slug}: {link} · приглашено {self.invited} · "
            f"дошли до релиза {self.released} · забегов начислено {self.credits}"
        )


@dataclass(frozen=True)
class LoopK:
    """Множитель петли: три звена и их произведение."""

    owners: int = 0
    releases: int = 0
    views: int = 0
    invites: int = 0
    releases_per_owner: float = 0.0
    views_per_release: float = 0.0
    invite_conversion: float = 0.0
    k: float = 0.0

    def as_dict(self) -> dict[str, Any]:
        return {
            "owners": self.owners,
            "releases": self.releases,
            "views": self.views,
            "invites": self.invites,
            "releases_per_owner": self.releases_per_owner,
            "views_per_release": self.views_per_release,
            "invite_conversion": self.invite_conversion,
            "k": self.k,
        }

    def as_line(self) -> str:
        return (
            f"K = {self.k:.2f} "
            f"(релизов на владельца {self.releases_per_owner:.2f} × "
            f"показов на релиз {self.views_per_release:.2f} × "
            f"конверсия показа в забег {self.invite_conversion:.2f})"
        )


def loop_k(
    *,
    owners: int = 0,
    releases: int = 0,
    views: int = 0,
    invites: int = 0,
) -> LoopK:
    """Посчитать K: `релизов на владельца × показов на релиз × конверсия показа`.

    Пустое звено даёт ноль: без релизов или без показов петля не замкнута, и
    выдумывать «примерный» коэффициент нельзя.
    """
    o = max(0, int(owners))
    r = max(0, int(releases))
    v = max(0, int(views))
    i = max(0, int(invites))
    per_owner = (r / o) if o else 0.0
    per_release = (v / r) if r else 0.0
    conversion = (i / v) if v else 0.0
    return LoopK(
        owners=o,
        releases=r,
        views=v,
        invites=i,
        releases_per_owner=round(per_owner, 3),
        views_per_release=round(per_release, 3),
        invite_conversion=round(conversion, 4),
        k=round(per_owner * per_release * conversion, 3),
    )


class ReferralStore:
    """Файл рефералов: коды владельцев и приглашённые."""

    def __init__(self, path: Path | str = DEFAULT_PATH, *, reward: int = DEFAULT_REWARD) -> None:
        self.path = Path(path)
        self.reward = max(0, int(reward))

    # ------------------------------------------------------------ файл
    def _read(self) -> dict[str, Any]:
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
        except Exception:  # noqa: BLE001 — нет файла/битый JSON не повод падать
            return {"codes": {}, "invited": {}}
        if not isinstance(data, dict):
            return {"codes": {}, "invited": {}}
        codes = data.get("codes") if isinstance(data.get("codes"), dict) else {}
        invited = data.get("invited") if isinstance(data.get("invited"), dict) else {}
        return {"codes": dict(codes), "invited": dict(invited)}

    def _write(self, data: dict[str, Any]) -> bool:
        payload = {"codes": data.get("codes") or {}, "invited": data.get("invited") or {}}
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

    # ------------------------------------------------------------ коды
    def code_for(self, slug: str) -> str:
        """Код владельца; запоминается в файле, чтобы приглашённый мог его назвать."""
        clean = _clean_slug(slug)
        code = code_of(clean)
        if not code:
            return ""
        data = self._read()
        if data["codes"].get(code) != clean:
            if len(data["codes"]) >= MAX_OWNERS and code not in data["codes"]:
                self._write(data)
                return code
            data["codes"][code] = clean
            self._write(data)
        return code

    def owner_of_code(self, code: str) -> str:
        """Чей это код; пусто — код неизвестен."""
        key = valid_code(code)
        if not key:
            return ""
        row = self._read()["codes"].get(key)
        return _clean_slug(row) if isinstance(row, str) else ""

    # ------------------------------------------------------------ приглашения
    def register(self, code: str, slug: str, *, at: str = "") -> Invite | None:
        """Засчитать приглашение: приглашённый вошёл по коду владельца.

        Идемпотентно (повторный вход не переписывает, кто позвал), свой код и
        неизвестный код не засчитываются, мусорные значения — тоже.
        """
        key = valid_code(code)
        invited = _clean_slug(slug)
        if not key or not invited:
            return None
        data = self._read()
        owner = data["codes"].get(key)
        if not isinstance(owner, str):
            return None
        owner = _clean_slug(owner)
        if not owner or owner == invited:
            return None
        existing = data["invited"].get(invited)
        if isinstance(existing, dict):
            return Invite.from_dict(invited, existing)
        if len(data["invited"]) >= MAX_INVITED:
            return None
        invite = Invite(slug=invited, by=owner, code=key, at=str(at or _now()))
        data["invited"][invited] = invite.as_dict()
        self._write(data)
        return invite

    def invite_of(self, slug: str) -> Invite | None:
        """Кто позвал этот аккаунт (None — пришёл сам)."""
        clean = _clean_slug(slug)
        if not clean:
            return None
        row = self._read()["invited"].get(clean)
        return Invite.from_dict(clean, row) if isinstance(row, dict) else None

    def all_invites(self) -> list[Invite]:
        """Все приглашения (по slug приглашённого)."""
        out: list[Invite] = []
        for slug, row in sorted(self._read()["invited"].items()):
            clean = _clean_slug(slug)
            if not clean or not isinstance(row, dict):
                continue
            invite = Invite.from_dict(clean, row)
            if invite.by:
                out.append(invite)
        return out

    def invites_of(self, slug: str) -> list[Invite]:
        """Кого позвал этот владелец."""
        clean = _clean_slug(slug)
        if not clean:
            return []
        return [invite for invite in self.all_invites() if invite.by == clean]

    def claim_release(self, slug: str, project_id: str = "") -> str | None:
        """Приглашённый дошёл до релиза: вернуть пригласившего ровно один раз.

        Возвращает slug владельца, которому положен бесплатный забег, и только
        при первом релизе: повторные релизы одного приглашённого кредитов не
        добавляют, иначе петля накручивалась бы количеством проектов.
        """
        clean = _clean_slug(slug)
        if not clean:
            return None
        data = self._read()
        row = data["invited"].get(clean)
        if not isinstance(row, dict):
            return None
        invite = Invite.from_dict(clean, row)
        if not invite.by or invite.rewarded:
            return None
        updated = replace(
            invite,
            released=True,
            rewarded=True,
            project_id=str(project_id or ""),
        )
        data["invited"][clean] = updated.as_dict()
        self._write(data)
        return invite.by

    # ------------------------------------------------------------ сводки
    def stats(self, slug: str) -> ReferralStats:
        """Сводка владельца: код, ссылка, приглашённые, релизы и кредиты."""
        clean = _clean_slug(slug)
        if not clean:
            return ReferralStats(slug="", reward=self.reward)
        return ReferralStats(
            slug=clean,
            code=code_of(clean),
            invites=tuple(self.invites_of(clean)),
            reward=self.reward,
        )

    def owners(self) -> list[str]:
        """Кто кого приглашал: по убыванию числа приглашённых."""
        counts: dict[str, int] = {}
        for invite in self.all_invites():
            counts[invite.by] = counts.get(invite.by, 0) + 1
        return [slug for slug, _ in sorted(counts.items(), key=lambda kv: (-kv[1], kv[0]))]

    def total(self) -> dict[str, int]:
        """Итог по всем: владельцы, приглашения, релизы, начисленные забеги."""
        invites = self.all_invites()
        rewarded = sum(1 for invite in invites if invite.rewarded)
        return {
            "owners": len({invite.by for invite in invites}),
            "invited": len(invites),
            "released": sum(1 for invite in invites if invite.released),
            "rewarded": rewarded,
            "credits": rewarded * max(0, self.reward),
        }
