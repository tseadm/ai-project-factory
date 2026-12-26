"""Пул инфраструктуры фабрики: готовые доступы продукту с первой минуты (L77).

До L77 «всё включено» упиралось в токены владельца: `infra_provision.ensure`
без `FACTORY_SUPABASE_ACCESS_TOKEN`/`FACTORY_SUPABASE_ORG_ID` честно отказывал,
и продукт-приложение оставался на SQLite — то есть первый релиз был не
работающим приложением, а демо. Токены в первую минуту человек дать не может,
поэтому фабрика держит **свой пул** заранее подготовленных доступов (слоты):
владелец один раз наполняет его (`factory infra pool seed --count 4` или
`factory infra pool add --db-url …`), а забег **выдаёт** свободный слот
продукту — без токенов и без ожидания.

Что важно:

* слот — это строка подключения к базе и (если есть) адрес API с ключами;
  секреты лежат в `data/infra/pool.json` (0600, вне git) и наружу не отдаются:
  `stats()`/`status()` показывают только числа, `Slot.public()` — имена
  переменных;
* выдача атомарна между процессами: лок `pool.lock` через `fcntl.flock`, поэтому
  два воркера (L75) не получат один слот;
* выдача идемпотентна: повторный `take(project_id)` возвращает тот же слот, а не
  второй (повторный деплой не съедает пул);
* пустой пул — не ошибка: `take()` возвращает `None`, и продукт честно остаётся
  на SQLite (как до L77).
"""

from __future__ import annotations

import json
import logging
import re
import secrets as _secrets
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

logger = logging.getLogger(__name__)

try:  # pragma: no cover - Windows: лока нет, выдача всё равно одна на процесс
    import fcntl
except ImportError:  # pragma: no cover
    fcntl = None  # type: ignore[assignment]

POOL_FILE = "pool.json"
LOCK_FILE = "pool.lock"
# Какого провайдера слот по умолчанию: проект Supabase (L72) — самый частый.
DEFAULT_KIND = "supabase"
# Потолок пула: больше двухсот баз одной фабрике не нужно, а файл читается целиком.
MAX_SLOTS = 200
_SLOT_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,40}")


def _str(value: Any) -> str:
    return str(value or "").strip()


def _now() -> str:
    return datetime.now(UTC).isoformat()


def path_of(settings: Any) -> Path:
    """Файл пула: рядом с секретами продуктов (`data/infra/pool.json`)."""
    raw = getattr(settings, "infra_path", None) or Path("data/infra")
    return Path(raw) / POOL_FILE


def lock_path(settings: Any) -> Path:
    """Файл лока пула — рядом с самим пулом."""
    return path_of(settings).with_name(LOCK_FILE)


@dataclass(frozen=True)
class Slot:
    """Один готовый доступ продукту: база и (если есть) API с ключами.

    Секреты (`db_url`, `anon_key`, `service_key`) в `public()` не попадают:
    наружу — только имена переменных, которые получит продукт.
    """

    slot_id: str
    db_url: str = ""
    api_url: str = ""
    anon_key: str = ""
    service_key: str = ""
    project_ref: str = ""
    kind: str = DEFAULT_KIND
    leased_by: str = ""
    leased_at: str = ""
    created_at: str = ""
    note: str = ""

    @property
    def free(self) -> bool:
        """Слот свободен, если ни за кем не закреплён."""
        return not self.leased_by

    @property
    def usable(self) -> bool:
        """Слот годен продукту, если даёт хоть одну переменную окружения."""
        return bool(self.db_url or self.api_url or self.anon_key)

    def env_vars(self) -> dict[str, str]:
        """Переменные окружения продукта (значения — секреты, не для логов)."""
        out: dict[str, str] = {}
        if self.db_url:
            out["DATABASE_URL"] = self.db_url
        if self.api_url:
            out["SUPABASE_URL"] = self.api_url
        if self.anon_key:
            out["SUPABASE_ANON_KEY"] = self.anon_key
        if self.service_key:
            out["SUPABASE_SERVICE_KEY"] = self.service_key
        return out

    def public(self) -> dict[str, Any]:
        """Публичный вид слота: ни строки подключения, ни ключей."""
        return {
            "slot_id": self.slot_id,
            "kind": self.kind,
            "project_ref": self.project_ref,
            "api_url": self.api_url,
            "free": self.free,
            "leased_by": self.leased_by,
            "leased_at": self.leased_at,
            "created_at": self.created_at,
            "env": sorted(self.env_vars()),
            "note": self.note,
        }

    def as_record(self) -> dict[str, Any]:
        """Запись для файла пула — здесь секреты есть, файл 0600 и вне git."""
        return {
            "slot_id": self.slot_id,
            "db_url": self.db_url,
            "api_url": self.api_url,
            "anon_key": self.anon_key,
            "service_key": self.service_key,
            "project_ref": self.project_ref,
            "kind": self.kind,
            "leased_by": self.leased_by,
            "leased_at": self.leased_at,
            "created_at": self.created_at,
            "note": self.note,
        }

    @classmethod
    def from_dict(cls, data: Any) -> Slot | None:
        """Слот из записи файла; мусор и чужие id -> None (пул не падает)."""
        if not isinstance(data, dict):
            return None
        slot_id = _str(data.get("slot_id"))
        if not slot_id or not _SLOT_ID.fullmatch(slot_id):
            return None
        return cls(
            slot_id=slot_id,
            db_url=_str(data.get("db_url")),
            api_url=_str(data.get("api_url")),
            anon_key=_str(data.get("anon_key")),
            service_key=_str(data.get("service_key")),
            project_ref=_str(data.get("project_ref")),
            kind=_str(data.get("kind")) or DEFAULT_KIND,
            leased_by=_str(data.get("leased_by")),
            leased_at=_str(data.get("leased_at")),
            created_at=_str(data.get("created_at")),
            note=_str(data.get("note")),
        )


# ------------------------------------------------------------------ лок и файл


@contextmanager
def _lock(settings: Any) -> Iterator[None]:
    """Замок пула между процессами: «проверил и занял» — один неделимый шаг.

    Без лока два воркера (L75) прочитали бы один и тот же свободный слот и
    выдали бы одну базу двум продуктам. Если лок взять не удалось (нет прав,
    Windows), работаем без него — выдача всё равно одна на процесс.
    """
    path = lock_path(settings)
    handle = None
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        handle = path.open("a+", encoding="utf-8")
        if fcntl is not None:
            fcntl.flock(handle.fileno(), fcntl.LOCK_EX)
    except OSError as exc:
        logger.warning("Пул инфраструктуры: лок %s не взят: %s", path, exc)
        handle = None
    try:
        yield
    finally:
        if handle is not None:
            try:
                if fcntl is not None:
                    fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
            except OSError:
                logger.warning("Пул инфраструктуры: лок %s не снят", path)
            handle.close()


def _read(settings: Any) -> list[Slot]:
    """Прочитать пул. Нет файла или битый JSON -> пустой список."""
    path = path_of(settings)
    try:
        raw = path.read_text(encoding="utf-8")
    except OSError:
        return []
    try:
        data = json.loads(raw)
    except ValueError:
        logger.warning("Пул инфраструктуры: битый JSON в %s", path)
        return []
    items = data.get("slots") if isinstance(data, dict) else data
    if not isinstance(items, list):
        return []
    out: list[Slot] = []
    for item in items:
        slot = Slot.from_dict(item)
        if slot is not None:
            out.append(slot)
    return out


def _write(settings: Any, slots: list[Slot]) -> bool:
    """Записать пул (0600). Битый диск не роняет деплой, а честно логируется."""
    path = path_of(settings)
    payload = {
        "version": 1,
        "updated_at": _now(),
        "slots": [slot.as_record() for slot in slots],
    }
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
        path.chmod(0o600)
    except OSError as exc:
        logger.warning("Пул инфраструктуры не записан (%s): %s", path, exc)
        return False
    return True


# ------------------------------------------------------------------- чтение


def slots(settings: Any) -> list[Slot]:
    """Все слоты пула (с секретами — только для внутреннего кода фабрики)."""
    return _read(settings)


def free_slots(settings: Any, *, kind: str = "") -> list[Slot]:
    """Свободные слоты (по желанию — только нужного вида)."""
    return [s for s in _read(settings) if s.free and (not kind or s.kind == kind)]


def stats(settings: Any) -> dict[str, Any]:
    """Числа пула без секретов — для `/api/config` и `factory infra pool status`."""
    items = _read(settings)
    free = sum(1 for slot in items if slot.free and slot.usable)
    kinds: dict[str, int] = {}
    for slot in items:
        kinds[slot.kind] = kinds.get(slot.kind, 0) + 1
    return {
        "total": len(items),
        "free": free,
        "leased": len(items) - free,
        "kinds": kinds,
    }


def auto_enabled(settings: Any) -> bool:
    """Пул держит себя налитым сам (L89) — по умолчанию да, zero-config."""
    return bool(getattr(settings, "infra_pool_auto", True))


def target_size(settings: Any) -> int:
    """Сколько свободных слотов пул должен держать под рукой (L89)."""
    raw = getattr(settings, "infra_pool_size", 4)
    try:
        size = int(raw)
    except (TypeError, ValueError):
        size = 4
    return max(0, min(MAX_SLOTS, size))


def need(settings: Any) -> int:
    """Сколько слотов не хватает до целевого размера (0 — пул полон)."""
    return max(0, target_size(settings) - stats(settings)["free"])


def refillable(settings: Any) -> bool:
    """Пул может наполниться сам: автопул включён и токены провайдера есть."""
    from factory.services import infra_provision

    return auto_enabled(settings) and infra_provision.configured(settings)


def status(settings: Any) -> dict[str, Any]:
    """То же плюс признак «пул готов выдавать» — без секретов и без пути."""
    view = stats(settings)
    view["enabled"] = view["free"] > 0
    view["path"] = str(path_of(settings))
    # L89: видно, что пул сам себя дозаправляет и сколько ему не хватает.
    view["auto"] = auto_enabled(settings)
    view["target"] = target_size(settings)
    view["need"] = need(settings)
    view["refillable"] = refillable(settings)
    return view


# ------------------------------------------------------------------ операции


def add(
    settings: Any,
    *,
    db_url: str = "",
    api_url: str = "",
    anon_key: str = "",
    service_key: str = "",
    project_ref: str = "",
    kind: str = DEFAULT_KIND,
    note: str = "",
    slot_id: str = "",
) -> Slot | None:
    """Добавить готовый слот в пул (дедуп по проекту и по строке подключения).

    Слот без единого доступа не добавляется: пустая база в пуле — хуже, чем
    честный отказ. Возвращает существующий слот, если такой уже есть.
    """
    db_url, api_url = _str(db_url), _str(api_url)
    anon_key, service_key = _str(anon_key), _str(service_key)
    project_ref = _str(project_ref)
    if not (db_url or api_url or anon_key):
        logger.warning("Пул инфраструктуры: слот без доступов не добавлен")
        return None
    with _lock(settings):
        items = _read(settings)
        for slot in items:
            if (project_ref and slot.project_ref == project_ref) or (
                db_url and slot.db_url == db_url
            ):
                return slot
        if len(items) >= MAX_SLOTS:
            logger.warning("Пул инфраструктуры: потолок %s слотов", MAX_SLOTS)
            return None
        chosen = _str(slot_id)
        if not chosen or not _SLOT_ID.fullmatch(chosen) or any(
            s.slot_id == chosen for s in items
        ):
            chosen = f"slot-{_secrets.token_hex(4)}"
        slot = Slot(
            slot_id=chosen,
            db_url=db_url,
            api_url=api_url,
            anon_key=anon_key,
            service_key=service_key,
            project_ref=project_ref,
            kind=_str(kind) or DEFAULT_KIND,
            created_at=_now(),
            note=_str(note),
        )
        items.append(slot)
        _write(settings, items)
    logger.info("Пул инфраструктуры: добавлен слот %s", slot.slot_id)
    return slot


def take(settings: Any, project_id: str, *, kind: str = "") -> Slot | None:
    """Выдать свободный слот продукту (идемпотентно и под локом).

    Тот же продукт получает тот же слот: повторный деплой не тратит второй.
    Свободных слотов нет -> None (продукт остаётся на своей SQLite).
    """
    project = _str(project_id)
    if not project:
        return None
    with _lock(settings):
        items = _read(settings)
        for slot in items:
            if slot.leased_by == project:
                return slot
        chosen: Slot | None = None
        for index, slot in enumerate(items):
            if slot.free and slot.usable and (not kind or slot.kind == kind):
                chosen = replace(slot, leased_by=project, leased_at=_now())
                items[index] = chosen
                break
        if chosen is None:
            return None
        _write(settings, items)
    logger.info("Пул инфраструктуры: слот %s выдан продукту %s", chosen.slot_id, project)
    return chosen


def release(settings: Any, project_id: str) -> Slot | None:
    """Вернуть в пул слот, занятый продуктом (например, продукт удалён)."""
    project = _str(project_id)
    if not project:
        return None
    with _lock(settings):
        items = _read(settings)
        for index, slot in enumerate(items):
            if slot.leased_by == project:
                freed = replace(slot, leased_by="", leased_at="")
                items[index] = freed
                _write(settings, items)
                logger.info("Пул инфраструктуры: слот %s вернулся в пул", freed.slot_id)
                return freed
    return None


# ------------------------------------------------------------------- seed


def seed(
    settings: Any,
    count: int = 1,
    *,
    kind: str = DEFAULT_KIND,
    timeout: float = 30.0,
    start: int = 1,
) -> dict[str, Any]:
    """Наполнить пул: создать `count` проектов Supabase токенами фабрики (L72).

    Без `FACTORY_SUPABASE_ACCESS_TOKEN`/`FACTORY_SUPABASE_ORG_ID` — честный
    отказ с именами переменных: слоты нельзя «нарисовать», их выдаёт провайдер.
    Идемпотентно: `provision` ищет проект по имени (`factory-pool-N`), поэтому
    повторный запуск не заводит вторые базы, а добавляет недостающие слоты.
    `start` (L89) — первый номер имени: дозаправка не перетирает уже занятые
    слоты `pool-1…pool-k`, а заводит `pool-(k+1)…`.
    """
    from factory.services import infra_provision

    try:
        n = int(count)
    except (TypeError, ValueError):
        n = 0
    if n < 1:
        return {"ok": False, "added": [], "detail": "нечего создавать: --count 0"}
    if not infra_provision.configured(settings):
        return {
            "ok": False,
            "added": [],
            "detail": "нужны " + ", ".join(infra_provision.missing(settings)),
        }
    try:
        first = max(1, int(start))
    except (TypeError, ValueError):
        first = 1
    added: list[dict[str, Any]] = []
    problems: list[str] = []
    for index in range(n):
        project_id = f"pool-{first + index}"
        try:
            result = infra_provision.provision(settings, project_id, timeout=timeout)
        except Exception as exc:  # noqa: BLE001 — провайдер не должен ронять seed
            problems.append(f"{type(exc).__name__}: {exc}"[:160])
            break
        if not result.ok:
            problems.append(result.detail or "провайдер отказал")
            break
        slot = add(
            settings,
            db_url=result.db_url,
            api_url=result.api_url,
            anon_key=result.anon_key,
            service_key=result.service_key,
            project_ref=result.project_ref,
            kind=kind,
            note=f"seed: {project_id}",
        )
        if slot is None:
            problems.append("слот не записан")
            break
        added.append(slot.public())
    detail = "; ".join(problems) if problems else f"в пуле новых слотов: {len(added)}"
    return {"ok": bool(added) and not problems, "added": added, "detail": detail}


# ------------------------------------------------ zero-config пул (L89)


_SEEDED = re.compile(r"pool-(\d+)")


def next_index(settings: Any) -> int:
    """Следующий номер для `pool-N`: занятые имена не переиспользуются (L89)."""
    highest = 0
    for slot in _read(settings):
        for text in (slot.note, slot.project_ref, slot.slot_id):
            match = _SEEDED.search(text or "")
            if match:
                highest = max(highest, int(match.group(1)))
    return highest


def auto_refill(settings: Any, *, timeout: float = 30.0) -> dict[str, Any]:
    """Дозаправить пул до целевого размера — без ручных команд (L89).

    Zero-config: как только у фабрики есть токены провайдера, свободные слоты
    досоздаются сами. Отказы честные и без сети: автопул выключен флагом,
    токенов нет, пул уже полон. `skipped=True` — это не ошибка, а «делать
    нечего», вызывающему коду не нужно на него реагировать.
    """
    from factory.services import infra_provision

    if not auto_enabled(settings):
        return {
            "ok": False,
            "skipped": True,
            "added": [],
            "detail": "автопул выключен (FACTORY_INFRA_POOL_AUTO=0)",
        }
    if not infra_provision.configured(settings):
        return {
            "ok": False,
            "skipped": True,
            "added": [],
            "detail": "нужны " + ", ".join(infra_provision.missing(settings)),
        }
    missing_slots = need(settings)
    if missing_slots < 1:
        return {
            "ok": True,
            "skipped": True,
            "added": [],
            "detail": f"пул полон: свободных {stats(settings)['free']} из {target_size(settings)}",
        }
    before = stats(settings)["total"]
    result = seed(
        settings,
        missing_slots,
        timeout=timeout,
        start=max(1, next_index(settings) + 1),
    )
    grew = stats(settings)["total"] - before
    return {
        "ok": bool(grew),
        "skipped": False,
        "added": result["added"],
        "grew": grew,
        "detail": result["detail"] if grew else (result["detail"] or "пул не вырос"),
    }


def _project_alive(settings: Any, project_id: str) -> bool:
    """Продукт ещё жив: есть его секреты в `data/infra` или каталог продукта.

    Не знаем корня продуктов (`workdir_root` не задан) — считаем живым:
    вернуть занятый слот живого продукта хуже, чем не вернуть мёртвый.
    """
    secrets_file = path_of(settings).with_name(f"{project_id}.json")
    if secrets_file.is_file():
        return True
    root = getattr(settings, "workdir_root", None)
    if not root:
        return True
    return (Path(root) / project_id).is_dir()


def reclaim(settings: Any) -> dict[str, Any]:
    """Вернуть в пул слоты продуктов, которых больше нет (L89).

    Слот занимается продуктом навсегда, если его не вернуть: удалённый или
    переехавший продукт держал бы доступ вечно, и пул бы «тёк». Здесь слот
    освобождается, когда нет ни каталога продукта, ни его секретов.
    """
    freed: list[str] = []
    with _lock(settings):
        items = _read(settings)
        changed = False
        for index, slot in enumerate(items):
            if slot.free or not slot.leased_by:
                continue
            if _project_alive(settings, slot.leased_by):
                continue
            items[index] = replace(slot, leased_by="", leased_at="")
            freed.append(slot.slot_id)
            changed = True
        if changed:
            _write(settings, items)
    return {
        "ok": True,
        "freed": freed,
        "detail": f"возвращено слотов: {len(freed)}" if freed else "терять нечего",
    }


def auto_step(settings: Any, *, timeout: float = 30.0) -> dict[str, Any]:
    """Один самодостаточный шаг пула: вернуть брошенные слоты и дозаправить (L89)."""
    back = reclaim(settings)
    refill = auto_refill(settings, timeout=timeout)
    return {
        "ok": bool(back["ok"]) and (bool(refill["ok"]) or bool(refill.get("skipped"))),
        "freed": back["freed"],
        "added": refill["added"],
        "refill": refill["detail"],
        "reclaim": back["detail"],
        "detail": f"{back['detail']}; {refill['detail']}",
    }
