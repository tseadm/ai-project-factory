"""Промо-ролик продукта через aicon: канал, рендер, очередь (L55).

Фабрика умела делать продукт и не умела делать потребителя: каналов было два —
телеграм владельца и письма по лидам. Рядом (`~/Downloads/aicon`) работает
конвейер безликих вертикальных видео под TikTok / Instagram Reels / LinkedIn:
радар трендов, сценарист по механикам, edge-tts, FFmpeg, очередь публикаций с
лимитами и отсечением дублей.

Здесь — тонкий мост, а не второй конвейер:

  * спецификация канала из идеи и маркет-кита (`PromoProfile`);
  * `plan_promo` (L56) — заказ ролика из потока: только спецификация на диске;
  * `ops.new_profile` — заводит/правит канал в `config.json` aicon;
  * `ops.run_slot --stage build --profile <id>` — рендер ролика;
  * `publish.queue --enqueue --manifest <compose.json>` — очередь публикаций;
  * `metrics_summary` (L57) — обратный ход: что aicon намерил по каналу
    (`state/profiles/<id>/metrics.json`), и `write_links` — ручная карта
    ссылок `links.json`, без которой aicon не снимает окна.

**Ничего не публикуется.** Кнопку «Опубликовать» жмёт человек: в aicon
`publish.auto_publish` по умолчанию false, и гейт фабрики (L56) станет
единственным «да» — не этот модуль. Метрики — только чтение: сеть и снимки
остаются за aicon, мост лишь читает его файлы.

Замер — `promo/video_promo.json` в каталоге проекта: что заказали, чем
запускали, что вышло. Без `aicon_dir` в настройках мост молчит: ни один
подпроцесс не запускается (как внешние проверки L53).
"""

from __future__ import annotations

import hashlib
import json
import logging
import re
import subprocess
import sys
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

logger = logging.getLogger("factory.services.video_promo")

#: Платформы, которые умеет aicon (YouTube там нет — не обещаем).
PLATFORMS: tuple[str, ...] = ("tiktok", "instagram", "linkedin")
#: Один unlock на ролик, а не по платформе: `publish.queue --enqueue` в aicon
#: зачисляет ролик сразу на все платформы профиля (флага платформы у команды
#: нет), а поштучное «да» живёт в очереди aicon, где «Опубликовать» жмёт
#: человек. Unlock с платформой обещал бы то, чего мост не умеет исполнить.
UNLOCK = "publish:video"
PROFILE_PREFIX = "factory-"
PROMO_DIR = "promo"
PROMO_FILE = "video_promo.json"

MAX_FIELD_CHARS = 180
MAX_KEYWORDS = 5
MAX_ID_CHARS = 40
DEFAULT_LANGUAGE = "ru"

NEW_PROFILE_TIMEOUT = 120.0
RENDER_TIMEOUT = 3600.0
ENQUEUE_TIMEOUT = 300.0

#: Регион трендов TikTok — aicon ждёт код страны, а не фразу. Угадываем по
#: самому рынку идеи; не узнали — поле остаётся пустым (это не ошибка).
_REGION_HINTS: tuple[tuple[str, str], ...] = (
    ("росс", "RU"),
    ("russia", "RU"),
    ("сша", "US"),
    ("usa", "US"),
    ("бразил", "BR"),
    ("китай", "CN"),
    ("china", "CN"),
    ("инди", "IN"),
    ("европ", "GB"),
)

_CYRILLIC = re.compile("[А-Яа-яЁё]")
_CJK = re.compile("[\u4e00-\u9fff]")


def _now() -> str:
    return datetime.now(UTC).isoformat()


def _clean(value: Any) -> str:
    return " ".join(str(value or "").split())


def _one_line(value: Any, limit: int = MAX_FIELD_CHARS) -> str:
    """Плоская фраза не длиннее `limit` — обрезка по границе слова."""
    flat = _clean(value)
    if len(flat) <= limit:
        return flat
    cut = flat[:limit]
    space = cut.rfind(" ")
    head = cut[:space] if space > limit // 2 else cut
    return head.rstrip(" ,;:—–-") + "…"


def _first(*values: Any) -> str:
    """Первое непустое значение: источники идут от самого точного к общему."""
    for value in values:
        text = _clean(value)
        if text:
            return text
    return ""


def _slug(text: str) -> str:
    out = re.sub(r"[^a-z0-9]+", "-", text.lower()).strip("-")
    return out[:MAX_ID_CHARS].strip("-")


def profile_id(project_id: str) -> str:
    """id канала aicon для проекта: `factory-<слаг>` (латиница, без пробелов).

    aicon требует латинский id без пробелов, а `project_id` фабрики им не
    обязан быть (кириллица, tenant-префикс): нелатинское уходит в короткий
    хэш — id остаётся стабильным между запусками.
    """
    raw = _clean(project_id)
    slug = _slug(raw) or hashlib.sha1(raw.encode("utf-8")).hexdigest()[:8]
    return f"{PROFILE_PREFIX}{slug}"


def detect_language(text: Any) -> str:
    """Язык канала по тексту идеи: от него у aicon зависят голос и CTA."""
    flat = _clean(text)
    if _CYRILLIC.search(flat):
        return "ru"
    if _CJK.search(flat):
        return "zh"
    return "en" if flat else DEFAULT_LANGUAGE


def _keywords(value: Any, limit: int = MAX_KEYWORDS) -> tuple[str, ...]:
    """Ключевые слова/хэштеги: список строк или строка через запятую."""
    raw: list[Any]
    if isinstance(value, str):
        raw = [part for part in value.replace(";", ",").split(",")]
    elif isinstance(value, (list, tuple, set)):
        raw = list(value)
    else:
        raw = []
    out: list[str] = []
    for item in raw:
        text = _clean(item).lstrip("#").strip()
        if text and text not in out:
            out.append(text)
        if len(out) >= limit:
            break
    return tuple(out)


def _region_of(text: Any) -> str:
    flat = _clean(text).lower()
    if not flat:
        return ""
    for needle, code in _REGION_HINTS:
        if needle in flat:
            return code
    return ""


def parse_handles(value: Any) -> dict[str, str]:
    """Аккаунты канала: `tiktok=@x,instagram=@x` или список таких строк."""
    raw: list[str]
    if isinstance(value, str):
        raw = value.replace(";", ",").split(",")
    elif isinstance(value, (list, tuple)):
        raw = [str(item) for item in value]
    else:
        raw = []
    out: dict[str, str] = {}
    for item in raw:
        text = _clean(item)
        if "=" not in text:
            continue
        platform, handle = text.split("=", 1)
        platform = platform.strip().lower()
        handle = handle.strip()
        if platform in PLATFORMS and handle:
            out[platform] = handle
    return out


@dataclass(frozen=True)
class PromoProfile:
    """Спецификация канала aicon для одного продукта фабрики."""

    profile_id: str
    project_id: str
    title: str
    topic: str
    audience: str
    value: str
    language: str = DEFAULT_LANGUAGE
    keywords: tuple[str, ...] = ()
    region: str = ""
    forbidden: tuple[str, ...] = ()
    handles: tuple[tuple[str, str], ...] = ()

    def missing(self) -> list[str]:
        """Чего не хватает: с пробелами aicon оставит канал выключенным."""
        gaps: list[str] = []
        fields = (
            ("title", self.title),
            ("topic", self.topic),
            ("audience", self.audience),
            ("value", self.value),
            ("language", self.language),
        )
        for name, value in fields:
            if not _clean(value):
                gaps.append(name)
        return gaps

    @property
    def ready(self) -> bool:
        return not self.missing()

    def handles_dict(self) -> dict[str, str]:
        return {platform: handle for platform, handle in self.handles}

    def new_profile_args(self, *, exists: bool = False) -> list[str]:
        """Аргументы `ops.new_profile` для этого канала.

        aicon без `--update` отказывается править существующий канал, а с
        `--update` — отказывается заводить новый; выбор делает мост по
        фактическому `config.json` (`profile_exists`).
        """
        args = [
            "-m", "ops.new_profile",
            "--id", self.profile_id,
            "--title", self.title,
            "--topic", self.topic,
            "--audience", self.audience,
            "--value", self.value,
            "--language", self.language,
        ]
        if self.keywords:
            args += ["--keywords", ",".join(self.keywords)]
        if self.region:
            args += ["--region", self.region]
        if self.forbidden:
            args += ["--forbidden", ",".join(self.forbidden)]
        for platform, handle in self.handles:
            args += ["--handle", f"{platform}={handle}"]
        if exists:
            args.append("--update")
        return args

    def as_dict(self) -> dict[str, Any]:
        return {
            "profile_id": self.profile_id,
            "project_id": self.project_id,
            "title": self.title,
            "topic": self.topic,
            "audience": self.audience,
            "value": self.value,
            "language": self.language,
            "keywords": list(self.keywords),
            "region": self.region,
            "forbidden": list(self.forbidden),
            "handles": self.handles_dict(),
        }


def build_profile(
    project_id: str,
    *,
    idea: dict[str, Any] | None = None,
    kit: dict[str, Any] | None = None,
    pitch: dict[str, Any] | None = None,
    handles: dict[str, str] | None = None,
    language: str = "",
    forbidden: tuple[str, ...] | list[str] = (),
) -> PromoProfile:
    """Собрать канал из того, что фабрика уже знает о продукте.

    Порядок источников — от самого точного к общему: маркет-кит → идея →
    `pitch.json`. Поля не выдумываются: чего нет, то и останется пустым, а
    `missing()` честно скажет, почему канал не готов.
    """
    idea = idea if isinstance(idea, dict) else {}
    kit = kit if isinstance(kit, dict) else {}
    pitch = pitch if isinstance(pitch, dict) else {}

    title = _one_line(_first(kit.get("product_name"), idea.get("title"), pitch.get("product_name")))
    topic = _one_line(
        _first(kit.get("tagline"), pitch.get("one_liner"), idea.get("description")),
    )
    audience = _one_line(
        _first(kit.get("target_audience"), pitch.get("target_audience"), idea.get("target_market")),
    )
    value = _one_line(
        _first(
            kit.get("landing_subheadline"),
            kit.get("tagline"),
            pitch.get("solution"),
            idea.get("description"),
        ),
    )
    keywords = _keywords(kit.get("suggested_hashtags")) or _keywords(idea.get("core_features"))
    region = _region_of(idea.get("target_market")) or _region_of(pitch.get("target_audience"))
    lang = _clean(language) or detect_language(topic or title or audience)
    banned = tuple(_clean(item) for item in forbidden if _clean(item))
    accounts = tuple(
        (platform, handle)
        for platform, handle in (handles or {}).items()
        if platform in PLATFORMS and _clean(handle)
    )
    return PromoProfile(
        profile_id=profile_id(project_id),
        project_id=project_id,
        title=title,
        topic=topic,
        audience=audience,
        value=value,
        language=lang,
        keywords=keywords,
        region=region,
        forbidden=banned,
        handles=accounts,
    )


def profile_from_dict(data: dict[str, Any]) -> PromoProfile:
    """Обратно из `promo/video_promo.json` (спецификация, сохранённая ранее)."""
    handles = data.get("handles") if isinstance(data.get("handles"), dict) else {}
    return PromoProfile(
        profile_id=str(data.get("profile_id") or ""),
        project_id=str(data.get("project_id") or ""),
        title=str(data.get("title") or ""),
        topic=str(data.get("topic") or ""),
        audience=str(data.get("audience") or ""),
        value=str(data.get("value") or ""),
        language=str(data.get("language") or DEFAULT_LANGUAGE),
        keywords=tuple(str(k) for k in (data.get("keywords") or [])),
        region=str(data.get("region") or ""),
        forbidden=tuple(str(k) for k in (data.get("forbidden") or [])),
        handles=tuple(
            (str(platform), str(handle))
            for platform, handle in handles.items()
            if str(platform) in PLATFORMS and _clean(handle)
        ),
    )


# --------------------------------------------------------------------------- #
# запуск aicon
# --------------------------------------------------------------------------- #
@dataclass(frozen=True)
class PromoRun:
    """Итог одного шага моста: код возврата и хвост вывода."""

    ok: bool
    code: int
    command: tuple[str, ...]
    output: str = ""

    def as_dict(self) -> dict[str, Any]:
        return {
            "ok": self.ok,
            "code": self.code,
            "command": list(self.command),
            "output": self.output[-2000:],
        }


def run_aicon(
    aicon_dir: Path | str,
    args: list[str],
    *,
    python: str = "",
    timeout: float = NEW_PROFILE_TIMEOUT,
) -> PromoRun:
    """Запустить команду aicon. `-1` значит «не запустилось» (как в L53)."""
    root = Path(aicon_dir).expanduser()
    argv = [python or sys.executable, *args]
    if not root.is_dir():
        return PromoRun(False, -1, tuple(argv), f"нет каталога aicon: {root}")
    try:
        proc = subprocess.run(  # noqa: S603 — команда собрана из проверенных полей
            argv,
            cwd=str(root),
            capture_output=True,
            text=True,
            timeout=timeout,
            check=False,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        return PromoRun(False, -1, tuple(argv), f"{type(exc).__name__}: {exc}")
    output = ((proc.stdout or "") + (proc.stderr or "")).strip()
    return PromoRun(proc.returncode == 0, proc.returncode, tuple(argv), output)


def profile_exists(aicon_dir: Path | str, profile: str) -> bool:
    """Есть ли канал в `config.json` aicon — от этого зависит `--update`."""
    path = Path(aicon_dir).expanduser() / "config.json"
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return False
    profiles = data.get("profiles") if isinstance(data, dict) else None
    return any(
        isinstance(item, dict) and str(item.get("id") or "") == profile
        for item in (profiles or [])
    )


def create_channel(
    spec: PromoProfile,
    *,
    aicon_dir: Path | str,
    python: str = "",
    timeout: float = NEW_PROFILE_TIMEOUT,
    dry_run: bool = False,
) -> PromoRun:
    """Завести (или дописать) канал продукта в aicon."""
    args = spec.new_profile_args(exists=profile_exists(aicon_dir, spec.profile_id))
    if dry_run:
        args.append("--dry-run")
    logger.info("канал %s: %s", spec.profile_id, " ".join(args))
    return run_aicon(aicon_dir, args, python=python, timeout=timeout)


def render_video(
    profile: str,
    *,
    aicon_dir: Path | str,
    python: str = "",
    timeout: float = RENDER_TIMEOUT,
    dry_run: bool = False,
) -> PromoRun:
    """Собрать ролик: `ops.run_slot --stage build` (TTS, ассеты, FFmpeg)."""
    args = ["-m", "ops.run_slot", "--stage", "build", "--profile", profile]
    if dry_run:
        args.append("--dry-run")
    return run_aicon(aicon_dir, args, python=python, timeout=timeout)


def latest_manifest(aicon_dir: Path | str, profile: str) -> Path | None:
    """Свежий `compose.json` канала: `outbox/<id>/video/<серия>/final/compose.json`."""
    root = Path(aicon_dir).expanduser() / "outbox" / profile / "video"
    try:
        found = sorted(root.glob("*/final/compose.json"))
    except OSError:
        return None
    return found[-1] if found else None


def enqueue(
    profile: str,
    manifest: Path | str,
    *,
    aicon_dir: Path | str,
    python: str = "",
    timeout: float = ENQUEUE_TIMEOUT,
    dry_run: bool = False,
) -> PromoRun:
    """Поставить готовый ролик в очередь публикаций (без публикации)."""
    args = [
        "-m", "publish.queue",
        "--profile", profile,
        "--enqueue",
        "--manifest", str(manifest),
    ]
    if dry_run:
        args.append("--dry-run")
    return run_aicon(aicon_dir, args, python=python, timeout=timeout)


def compose_summary(manifest: dict[str, Any]) -> dict[str, Any]:
    """Что собрано: серия, длительность, файлы по форматам и гейт качества."""
    targets = manifest.get("targets") or []
    files = {
        str(target.get("file")): bool(target.get("ok"))
        for target in targets
        if isinstance(target, dict) and str(target.get("file") or "")
    }
    return {
        "series_id": str(manifest.get("series_id") or ""),
        "index": manifest.get("index"),
        "ok": bool(manifest.get("ok")),
        "duration_sec": manifest.get("duration_sec"),
        "beats": manifest.get("beats"),
        "files": files,
    }


def read_manifest(path: Path | str) -> dict[str, Any]:
    try:
        data = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


# --------------------------------------------------------------------------- #
# состояние заказа: promo/video_promo.json
# --------------------------------------------------------------------------- #
def promo_path(project_dir: Path | str) -> Path:
    return Path(project_dir) / PROMO_DIR / PROMO_FILE


def read_promo(project_dir: Path | str) -> dict[str, Any]:
    try:
        data = json.loads(promo_path(project_dir).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def write_promo(project_dir: Path | str, data: dict[str, Any]) -> Path:
    path = promo_path(project_dir)
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = {**data, "updated_at": _now()}
    path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    return path


def request_promo(project_dir: Path | str, spec: PromoProfile, *, gate_id: str = "") -> Path:
    """Заказать ролик: записать спецификацию статусом `requested` (без рендера).

    Рендер живёт отдельным шагом: `run_slot --stage build` — это минуты TTS,
    ассетов и FFmpeg, и в узле графа ему не место.
    """
    data = read_promo(project_dir)
    data.update(
        {
            "project_id": spec.project_id,
            "profile": spec.profile_id,
            "status": "requested",
            "spec": spec.as_dict(),
            "gaps": spec.missing(),
            "handles": sorted(spec.handles_dict()),
        },
    )
    if gate_id:
        data["gate_id"] = gate_id
    data.setdefault("created_at", _now())
    return write_promo(project_dir, data)


def promo_line(data: dict[str, Any]) -> str:
    """Строка для отчёта: где ролик и что с ним."""
    if not data:
        return "промо-ролик не заказан"
    status = str(data.get("status") or "unknown")
    profile = str(data.get("profile") or "") or "—"
    parts = [f"канал {profile}", f"статус {status}"]
    gaps = data.get("gaps") or []
    if gaps:
        parts.append("не хватает: " + ", ".join(str(g) for g in gaps))
    compose = data.get("compose") if isinstance(data.get("compose"), dict) else {}
    if compose:
        duration = compose.get("duration_sec")
        if isinstance(duration, (int, float)):
            parts.append(f"{duration:.0f} с")
        files = compose.get("files") if isinstance(compose.get("files"), dict) else {}
        if files:
            parts.append(f"файлов: {len(files)}")
        if not compose.get("ok", True):
            parts.append("гейт качества ролика НЕ пройден")
    if data.get("enqueued"):
        parts.append(f"в очереди: {data['enqueued']}")
    return ", ".join(parts)


# --------------------------------------------------------------------------- #
# заказ ролика из потока (L56)
# --------------------------------------------------------------------------- #
def project_dir(workdir_root: Path | str, project_id: str) -> Path:
    """Каталог проекта: как в остальных узлах — id обрезается до 32 знаков."""
    return Path(workdir_root) / (str(project_id)[:32] or "pipeline")


def plan_promo(
    workdir_root: Path | str,
    project_id: str,
    *,
    idea: dict[str, Any] | None = None,
    kit: dict[str, Any] | None = None,
    pitch: dict[str, Any] | None = None,
    handles: dict[str, str] | None = None,
) -> dict[str, Any]:
    """Заказать промо-ролик по артефактам потока (L56).

    Спецификация канала собирается из маркет-кита, идеи и pitch — и только
    пишется в `promo/video_promo.json`: ни один подпроцесс aicon отсюда не
    запускается (рендер — это минуты TTS и FFmpeg, ему не место в узле графа).
    Возвращает сводку для state и контекста гейта: канал, платформы, дыры,
    статус заказа и готовность.
    """
    spec = build_profile(project_id, idea=idea, kit=kit, pitch=pitch, handles=handles)
    directory = project_dir(workdir_root, project_id)
    if not read_promo(directory).get("spec"):
        request_promo(directory, spec)
    saved = read_promo(directory)
    return {
        "profile": spec.profile_id,
        "title": spec.title,
        "platforms": list(PLATFORMS),
        "language": spec.language,
        "gaps": spec.missing(),
        "status": str(saved.get("status") or "requested"),
        "ready": spec.ready,
        "path": str(promo_path(directory)),
    }


def attach_gate(workdir_root: Path | str, project_id: str, gate_id: str) -> bool:
    """Привязать заказ ролика к гейту PUBLIC_COMMUNICATION (если заказ уже есть)."""
    if not gate_id:
        return False
    directory = project_dir(workdir_root, project_id)
    data = read_promo(directory)
    if not data.get("spec") or data.get("gate_id"):
        return False
    data["gate_id"] = gate_id
    write_promo(directory, data)
    return True


def record_enqueue(
    directory: Path | str, *, status: str, run: PromoRun, gate_id: str = "",
) -> Path:
    """Записать итог зачисления в очередь в `promo/video_promo.json`."""
    data = read_promo(directory)
    data.update({"status": status, "enqueue": run.as_dict()})
    if gate_id:
        data["gate_id"] = gate_id
    return write_promo(directory, data)


# --------------------------------------------------------------------------- #
# метрики обратно из aicon (L57)
# --------------------------------------------------------------------------- #
#: Куда aicon кладёт снимки окон и откуда берёт ссылку на пост. Читаем ровно
#: эти файлы: сеть, снимки и разбор остаются за aicon по его расписанию.
METRICS_FILE = "metrics.json"
PUBLISHED_FILE = "published.json"
LINKS_FILE = "links.json"
#: Только этот статус значит «ролик в самом деле вышел»: `form_ready` — это
#: подготовленная форма без нажатия «Опубликовать», для метрик он не считается.
PUBLISHED_STATUS = "published"
#: Какую метрику aicon считает результатом ролика на платформе (как в его
#: `analysis/metrics.py`): у TikTok/Instagram — просмотры, у LinkedIn — вовлечённость.
VALUE_FIELD: dict[str, str] = {
    "tiktok": "views",
    "instagram": "views",
    "linkedin": "engagement",
}


def state_dir(aicon_dir: Path | str, profile: str) -> Path:
    """Каталог профиля aicon: `state/profiles/<id>`."""
    return Path(aicon_dir).expanduser() / "state" / "profiles" / str(profile)


def _read_json(path: Path) -> dict[str, Any]:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def item_key(record: dict[str, Any]) -> str:
    """Ключ пункта очереди: id записи, иначе `platform:series_index` (как в aicon)."""
    key = str(record.get("id") or "").strip()
    if key:
        return key
    return ":".join(
        [
            str(record.get("platform") or "?"),
            str(record.get("series_id") or "?"),
            str(record.get("index") or "?"),
        ],
    )


def published_records(aicon_dir: Path | str, profile: str) -> list[dict[str, Any]]:
    """Ролики, которые aicon считает вышедшими (`status: published`)."""
    items = _read_json(state_dir(aicon_dir, profile) / PUBLISHED_FILE).get("items") or []
    return [
        record
        for record in items
        if isinstance(record, dict) and str(record.get("status") or "") == PUBLISHED_STATUS
    ]


def read_links(aicon_dir: Path | str, profile: str) -> dict[str, str]:
    """Ручная карта ссылок aicon: `{"<id пункта>": "https://..."}`."""
    raw = _read_json(state_dir(aicon_dir, profile) / LINKS_FILE)
    return {str(k): str(v).strip() for k, v in raw.items() if str(v).strip()}


def write_links(
    aicon_dir: Path | str, profile: str, links: dict[str, str],
) -> Path:
    """Вписать ссылки на посты в `links.json` aicon, не теряя уже записанные.

    Это штатный путь aicon (`ops/RUNBOOK.md`): `publish.queue` вызывает
    `mark_published` без `url`, поэтому permalink в `published.json` пустой, и
    `analysis/metrics.py` без `links.json` не находит окна съёма. Мост не
    переписывает чужой код — он заполняет ту карту, которую aicon просит
    заполнить руками.
    """
    merged = {key: url for key, url in read_links(aicon_dir, profile).items()}
    for key, url in links.items():
        clean_key, clean_url = str(key).strip(), str(url).strip()
        if clean_key and clean_url:
            merged[clean_key] = clean_url
    path = state_dir(aicon_dir, profile) / LINKS_FILE
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(merged, ensure_ascii=False, indent=2), encoding="utf-8")
    return path


def link_of(record: dict[str, Any], links: dict[str, str]) -> str:
    """Ссылка на пост: `published.json -> url`, иначе `links.json` (порядок aicon)."""
    return str(record.get("url") or "").strip() or str(links.get(item_key(record)) or "").strip()


def live_window(windows: dict[str, Any]) -> tuple[int, dict[str, Any]] | None:
    """Самый старший живой снимок ролика: `missed` и `failed` окнами не считаются."""
    best: tuple[int, dict[str, Any]] | None = None
    for name, entry in (windows or {}).items():
        if not isinstance(entry, dict) or entry.get("missed") or entry.get("failed"):
            continue
        try:
            hours = int(name)
        except (TypeError, ValueError):
            continue
        if best is None or hours > best[0]:
            best = (hours, entry)
    return best


def _counts(entry: dict[str, Any]) -> dict[str, int]:
    def number(name: str) -> int:
        try:
            return int(entry.get(name) or 0)
        except (TypeError, ValueError):
            return 0

    return {
        "views": number("views"),
        "likes": number("likes"),
        "comments": number("comments"),
        "shares": number("shares"),
        "engagement": number("engagement"),
        "score": number("score"),
    }


def metrics_summary(aicon_dir: Path | str, profile: str) -> dict[str, Any]:
    """Что aicon уже намерил по каналу: платформы, счётчики, дыры со ссылками.

    Только чтение файлов состояния (`metrics.json`, `published.json`,
    `links.json`) — ни одного подпроцесса и ни одного запроса в сеть. Сводка
    честно говорит «измерений 0», если окна ещё не снимались, и перечисляет
    ключи, которым не хватает ссылки (их вписывает человек через `--link`).
    """
    root = state_dir(aicon_dir, profile)
    metrics = _read_json(root / METRICS_FILE)
    links = read_links(aicon_dir, profile)
    records = published_records(aicon_dir, profile)
    items = metrics.get("items") if isinstance(metrics.get("items"), dict) else {}
    platforms: dict[str, dict[str, Any]] = {}
    missing: list[str] = []
    measured = 0
    for record in records:
        key = item_key(record)
        platform = str(record.get("platform") or "?")
        url = link_of(record, links)
        if not url:
            missing.append(key)
        item = items.get(key) if isinstance(items.get(key), dict) else {}
        best = live_window(item.get("windows") or {})
        if best is None:
            continue
        measured += 1
        hours, entry = best
        row = {
            "window_hours": hours,
            "url": url or str(entry.get("url") or ""),
            "at": str(entry.get("at") or ""),
            **_counts(entry),
        }
        previous = platforms.get(platform)
        if previous is None or row["score"] > previous["score"]:
            platforms[platform] = row
    totals = {
        name: sum(row[name] for row in platforms.values())
        for name in ("views", "likes", "comments", "shares", "engagement")
    }
    weekly = metrics.get("weekly") if isinstance(metrics.get("weekly"), dict) else {}
    return {
        "profile": profile,
        "published": len(records),
        "with_link": len(records) - len(missing),
        "measured": measured,
        "missing_links": missing,
        "platforms": platforms,
        "totals": totals,
        "weekly": {
            "at": str(weekly.get("at") or ""),
            "summary": str(weekly.get("summary") or ""),
            "samples": int(weekly.get("samples") or 0),
        },
        "updated_at": str(metrics.get("updated_at") or ""),
    }


def metrics_line(summary: dict[str, Any]) -> str:
    """Строка для отчёта: что намерено и чего не хватает для съёма окон."""
    if not summary:
        return "метрик промо-ролика нет"
    published = int(summary.get("published") or 0)
    measured = int(summary.get("measured") or 0)
    parts = [f"опубликовано роликов {published}", f"измерено {measured}"]
    platforms = summary.get("platforms") or {}
    rows: list[str] = []
    for name in sorted(platforms):
        row = platforms[name]
        field_name = VALUE_FIELD.get(name, "views")
        label = "просмотров" if field_name == "views" else "вовлечённость"
        rows.append(
            f"{name}: {row.get(field_name, 0)} {label} "
            f"(лайков {row.get('likes', 0)}, комментариев {row.get('comments', 0)}, "
            f"окно {row.get('window_hours', 0)} ч)",
        )
    if rows:
        parts.append("; ".join(rows))
    missing = summary.get("missing_links") or []
    if missing and not measured:
        parts.append(
            "окон съёма нет: у " + ", ".join(str(k) for k in missing[:5])
            + " нет ссылки на пост (aicon берёт `published.json → url` или "
            "`links.json`), впиши: factory promo <проект> --link <id>=<url>",
        )
    elif missing:
        parts.append("без ссылки: " + ", ".join(str(k) for k in missing[:5]))
    weekly = summary.get("weekly") or {}
    if weekly.get("summary"):
        parts.append(f"недельный разбор: {str(weekly['summary'])[:200]}")
    elif weekly.get("at"):
        parts.append(f"недельный разбор: {weekly['at']} ({weekly.get('samples', 0)} роликов)")
    return ", ".join(parts)
