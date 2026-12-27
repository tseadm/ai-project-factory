"""Браузерный визуальный цикл: скриншот → дифф → находка → фикс (L94).

Что здесь происходит по шагам:

  1. **Скриншот.** Стартовая страница продукта открывается в настоящем Chromium
     (playwright) на двух экранах — десктоп 1280×800 и телефон 390×844 — и
     снимается кадр «что видит человек», а не «что лежит в файле».
  2. **Дифф.** Кадр сравнивается с замороженным эталоном (`baseline/<экран>.png`)
     попиксельно. Сравнение идёт **в браузере** (canvas): это миллисекунды и
     готовый diff-кадр, а Python-декодер PNG ниже остаётся резервом для
     офлайн-разбора и тестов. Эталон снимается один раз; переснять — только
     явно (`rebaseline=True`).
  3. **Находка.** Каждое расхождение — не «что-то не так», а адрес: доля
     изменившихся пикселей, прямоугольник и словесная полоса («низ слева»).
     Туда же идут ошибки консоли и страницы, битые картинки, горизонтальная
     прокрутка на телефоне и мелкие цели нажатия.
  4. **Фикс.** Находки уходят в отчёт верификатора (`agents/verifier.py`) как
     обычные `Finding` и превращаются в задачи-фиксы `services.autofix` — то
     есть цикл замыкается тем же путём, что и остальные дефекты: execution →
     verification → autofix → execution.

Честные границы: без установленного playwright или без стартовой страницы
прогон честно `skipped` (это НЕ зелёный), а не «проверено». Сравниваются только
кадры (пиксели и измерения DOM), никакого LLM здесь нет.
"""

from __future__ import annotations

import base64
import contextlib
import functools
import http.server
import importlib.util
import json
import logging
import shutil
import struct
import subprocess
import sys
import threading
import time
import zlib
from collections.abc import Iterator, Sequence
from dataclasses import dataclass
from pathlib import Path

from factory.domain.browser import BrowserIssue, BrowserReport, ShotDiff
from factory.services.external_checks import page_entry

logger = logging.getLogger("factory.browser_verify")

# Экраны замера: (имя, ширина, высота). Телефон — 390×844 (L85).
VIEWPORTS: tuple[tuple[str, int, int], ...] = (
    ("desktop", 1280, 800),
    ("mobile", 390, 844),
)

# Порог «пиксель изменился»: дрожание сглаживания шрифтов не дефект.
DIFF_TOLERANCE = 8
# Доля изменившихся пикселей, выше которой это уже регрессия, а не шум.
DIFF_THRESHOLD_PCT = 2.0
# Минимальная цель нажатия на телефоне (L85: 36/30 px в мобильной адаптации).
MIN_TAP_PX = 30
# Ресурсы, которые браузер запрашивает сам и которые не наша вина.
_IGNORED_REQUESTS = ("favicon.ico", "chrome-extension://", "data:", "about:")


# --------------------------------------------------------------------------
# Скрипт-зонд: настоящий браузер, скриншоты, измерения DOM и canvas-дифф
# --------------------------------------------------------------------------

# Измерения страницы и попиксельный дифф — JavaScript, который исполняет браузер.
# Держим их отдельными строками (а не внутри текста зонда), чтобы кавычки JS и
# Python не конфликтовали: зонд получает их через входной JSON.
_MEASURE_JS = r"""() => {
  const imgs = Array.from(document.images || []).map(
    (i) => ({src: (i.currentSrc || i.src || '').slice(0, 200),
             ok: i.complete && i.naturalWidth > 0})
  );
  const targets = Array.from(document.querySelectorAll('button,a,[role=button],input,select'))
    .slice(0, 60)
    .map((el) => {
      const r = el.getBoundingClientRect();
      return {
        tag: el.tagName,
        text: (el.innerText || el.value || '').trim().slice(0, 40),
        w: Math.round(r.width),
        h: Math.round(r.height),
      };
    });
  return {
    innerWidth: window.innerWidth,
    scrollWidth: document.documentElement.scrollWidth,
    textLen: (document.body.innerText || '').trim().length,
    images: imgs,
    targets: targets,
  };
}"""

# Дифф считается в браузере: canvas рисует оба кадра, попиксельно сравнивает и
# отдаёт долю расхождений, адрес (bbox) и готовый diff-кадр (красным — где).
_COMPARE_JS = r"""async (args) => {
  const load = (src) => new Promise((resolve, reject) => {
    const img = new Image();
    img.onload = () => resolve(img);
    img.onerror = () => reject(new Error('image load failed'));
    img.src = src;
  });
  const [cur, base] = await Promise.all([load(args.shot), load(args.base)]);
  const w = Math.max(cur.width, base.width);
  const h = Math.max(cur.height, base.height);
  const c1 = document.createElement('canvas');
  const c2 = document.createElement('canvas');
  c1.width = w; c1.height = h; c2.width = w; c2.height = h;
  const x1 = c1.getContext('2d');
  const x2 = c2.getContext('2d');
  x1.drawImage(cur, 0, 0);
  x2.drawImage(base, 0, 0);
  const d1 = x1.getImageData(0, 0, w, h).data;
  const d2 = x2.getImageData(0, 0, w, h).data;
  const out = x1.createImageData(w, h);
  const od = out.data;
  let changed = 0;
  let x0 = w, y0 = h, x1m = -1, y1m = -1;
  const tol = args.tolerance || 8;
  for (let i = 0, px = 0; i < d1.length; i += 4, px++) {
    const dr = Math.abs(d1[i] - d2[i]);
    const dg = Math.abs(d1[i + 1] - d2[i + 1]);
    const db = Math.abs(d1[i + 2] - d2[i + 2]);
    const moved = Math.max(dr, dg, db) > tol;
    const gray = (d2[i] * 0.3 + d2[i + 1] * 0.6 + d2[i + 2] * 0.1) * 0.55;
    od[i + 3] = 255;
    if (moved) {
      changed += 1;
      const x = px % w;
      const y = (px / w) | 0;
      if (x < x0) x0 = x;
      if (x > x1m) x1m = x;
      if (y < y0) y0 = y;
      if (y > y1m) y1m = y;
      od[i] = 255; od[i + 1] = 0; od[i + 2] = 0;
    } else {
      od[i] = gray; od[i + 1] = gray; od[i + 2] = gray;
    }
  }
  x1.putImageData(out, 0, 0);
  return {
    width: w,
    height: h,
    changed: changed,
    total: w * h,
    bbox: changed ? [x0, y0, x1m, y1m] : null,
    resized: cur.width !== base.width || cur.height !== base.height,
    diff_png: changed ? c1.toDataURL('image/png') : '',
  };
}"""

# Зонд исполняется отдельным процессом тем же интерпретатором, что и фабрика:
# playwright — внешний пакет, и его падение не должно ронять граф.
_PROBE = r"""
import base64
import json
import sys

from playwright.sync_api import sync_playwright

url, outdir, in_path = sys.argv[1], sys.argv[2], sys.argv[3]
spec = json.load(open(in_path, encoding="utf-8"))
specs = spec["viewports"]          # [[name, width, height], ...]
baselines = spec["baselines"]      # {name: base64 эталона или ""}
tolerance = int(spec.get("tolerance", 8))
measure_js = spec["measure_js"]
compare_js = spec["compare_js"]

payload = {"viewports": {}, "console": [], "errors": [], "failed": [], "diffs": {}}


def on_console(msg):
    if msg.type == "error":
        payload["console"].append(msg.text)


with sync_playwright() as p:
    browser = p.chromium.launch()
    for name, width, height in specs:
        page = browser.new_page(viewport={"width": int(width), "height": int(height)})
        page.on("console", on_console)
        page.on("pageerror", lambda e: payload["errors"].append(str(e)))
        page.on("requestfailed", lambda r: payload["failed"].append(r.url))
        page.goto(url, wait_until="load", timeout=30000)
        page.wait_for_timeout(400)
        metrics = page.evaluate(measure_js)
        shot = page.screenshot()  # кадр «первого экрана», как его видит человек
        out = "%s/%s.png" % (outdir, name)
        with open(out, "wb") as fh:
            fh.write(shot)
        entry = {"width": int(width), "height": int(height), "shot": out}
        entry.update(metrics or {})
        payload["viewports"][name] = entry
        base_b64 = baselines.get(name) or ""
        if base_b64:
            shot_b64 = base64.b64encode(shot).decode("ascii")
            try:
                payload["diffs"][name] = page.evaluate(
                    compare_js,
                    {"shot": "data:image/png;base64," + shot_b64,
                     "base": "data:image/png;base64," + base_b64,
                     "tolerance": tolerance},
                )
            except Exception as exc:  # дифф не состоялся — это не «нет отличий»
                payload["diffs"][name] = {"error": str(exc)[:300]}
        page.close()
    browser.close()
print("__PROBE__" + json.dumps(payload))
"""


# --------------------------------------------------------------------------
# PNG-кодек без внешних зависимостей (резерв и тесты)
# --------------------------------------------------------------------------

_PNG_MAGIC = b"\x89PNG\r\n\x1a\n"


class PngError(Exception):
    """PNG не прочитан (не тот формат) — это `error`, а не «отличий нет»."""


@dataclass(frozen=True)
class RgbImage:
    """Кадр без альфы: `rgb` — по три байта на пиксель, построчно."""

    width: int
    height: int
    rgb: bytes


@dataclass(frozen=True)
class PixelDiff:
    """Попиксельное сравнение двух кадров."""

    width: int
    height: int
    changed: int
    total: int
    ratio: float
    bbox: tuple[int, int, int, int] | None
    resized: bool


def _chunks(data: bytes) -> Iterator[tuple[bytes, bytes]]:
    if not data.startswith(_PNG_MAGIC):
        raise PngError("это не PNG (нет сигнатуры)")
    pos = len(_PNG_MAGIC)
    while pos + 8 <= len(data):
        (length,) = struct.unpack(">I", data[pos:pos + 4])
        kind = data[pos + 4:pos + 8]
        body = data[pos + 8:pos + 8 + length]
        if len(body) != length:
            raise PngError("PNG обрезан")
        yield kind, body
        pos += 12 + length


def _unfilter(raw: bytes, width: int, height: int, bpp: int) -> bytes:
    """Снять построчные фильтры PNG (типы 0–4) — иначе пиксели не читаются."""
    stride = width * bpp
    out = bytearray(stride * height)
    prev = bytearray(stride)
    pos = 0
    for row in range(height):
        if pos >= len(raw):
            raise PngError("PNG короче, чем обещает заголовок")
        filt = raw[pos]
        pos += 1
        line = bytearray(raw[pos:pos + stride])
        if len(line) != stride:
            raise PngError("строка PNG обрезана")
        pos += stride
        if filt == 1:
            for i in range(bpp, stride):
                line[i] = (line[i] + line[i - bpp]) & 0xFF
        elif filt == 2:
            for i in range(stride):
                line[i] = (line[i] + prev[i]) & 0xFF
        elif filt == 3:
            for i in range(stride):
                left = line[i - bpp] if i >= bpp else 0
                line[i] = (line[i] + ((left + prev[i]) >> 1)) & 0xFF
        elif filt == 4:
            for i in range(stride):
                a = line[i - bpp] if i >= bpp else 0
                b = prev[i]
                c = prev[i - bpp] if i >= bpp else 0
                p = a + b - c
                pa, pb, pc = abs(p - a), abs(p - b), abs(p - c)
                pr = a if pa <= pb and pa <= pc else (b if pb <= pc else c)
                line[i] = (line[i] + pr) & 0xFF
        elif filt != 0:
            raise PngError(f"фильтр PNG {filt} не поддерживается")
        out[row * stride:(row + 1) * stride] = line
        prev = line
    return bytes(out)


def decode_png(data: bytes) -> RgbImage:
    """Прочитать PNG (8 бит, без interlacing) в RGB. Не тот формат — `PngError`."""
    width = height = 0
    channels = 0
    idat = bytearray()
    for kind, body in _chunks(data):
        if kind == b"IHDR":
            if len(body) != 13:
                raise PngError("битый IHDR")
            width, height, depth, color, _, _, interlace = struct.unpack(">IIBBBBB", body)
            if depth != 8 or interlace != 0:
                raise PngError(f"поддерживается только 8 бит без interlacing (depth={depth})")
            channels = {0: 1, 2: 3, 4: 2, 6: 4}.get(color, 0)
            if not channels:
                raise PngError(f"тип цвета {color} не поддерживается")
        elif kind == b"IDAT":
            idat.extend(body)
        elif kind == b"IEND":
            break
    if not width or not height or not idat:
        raise PngError("PNG без IHDR/IDAT")
    try:
        raw = zlib.decompress(bytes(idat))
    except zlib.error as exc:
        raise PngError(f"IDAT не распаковался: {exc}") from exc
    flat = _unfilter(raw, width, height, channels)
    if channels == 3:
        return RgbImage(width, height, flat)
    if channels == 4:
        rgb = bytearray(width * height * 3)
        rgb[0::3] = flat[0::4]
        rgb[1::3] = flat[1::4]
        rgb[2::3] = flat[2::4]
        return RgbImage(width, height, bytes(rgb))
    if channels == 1:
        rgb = bytearray(width * height * 3)
        rgb[0::3] = flat
        rgb[1::3] = flat
        rgb[2::3] = flat
        return RgbImage(width, height, bytes(rgb))
    # серый + альфа
    gray = flat[0::2]
    rgb = bytearray(width * height * 3)
    rgb[0::3] = gray
    rgb[1::3] = gray
    rgb[2::3] = gray
    return RgbImage(width, height, bytes(rgb))


def encode_png(width: int, height: int, rgb: bytes) -> bytes:
    """Собрать PNG (фильтр 0) — для diff-кадра и тестов."""
    stride = width * 3
    if len(rgb) != stride * height:
        raise PngError("размер буфера не совпадает с кадром")

    def chunk(kind: bytes, body: bytes) -> bytes:
        return (
            struct.pack(">I", len(body)) + kind + body
            + struct.pack(">I", zlib.crc32(kind + body) & 0xFFFFFFFF)
        )

    raw = bytearray()
    for row in range(height):
        raw.append(0)
        raw.extend(rgb[row * stride:(row + 1) * stride])
    head = struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0)
    return _PNG_MAGIC + chunk(b"IHDR", head) + chunk(b"IDAT", zlib.compress(bytes(raw), 6)) \
        + chunk(b"IEND", b"")


def diff_images(before: RgbImage, after: RgbImage, tolerance: int = DIFF_TOLERANCE) -> PixelDiff:
    """Попиксельное сравнение: доля расхождений и прямоугольник изменений."""
    resized = (before.width, before.height) != (after.width, after.height)
    width = max(before.width, after.width)
    height = max(before.height, after.height)
    total = width * height
    if resized:
        # Кадры разного размера: сравнение бессмысленно — это «весь экран».
        return PixelDiff(width, height, total, total, 100.0, (0, 0, width, height), True)
    a, b = before.rgb, after.rgb
    changed = 0
    x0, y0, x1, y1 = width, height, -1, -1
    stride = width * 3
    for row in range(height):
        base = row * stride
        for col in range(width):
            i = base + col * 3
            if (
                abs(a[i] - b[i]) > tolerance
                or abs(a[i + 1] - b[i + 1]) > tolerance
                or abs(a[i + 2] - b[i + 2]) > tolerance
            ):
                changed += 1
                if col < x0:
                    x0 = col
                if col > x1:
                    x1 = col
                if row < y0:
                    y0 = row
                if row > y1:
                    y1 = row
    ratio = round(changed / total * 100.0, 2) if total else 0.0
    bbox = (x0, y0, x1, y1) if changed else None
    return PixelDiff(width, height, changed, total, ratio, bbox, False)


def diff_png_bytes(
    before: bytes, after: bytes, tolerance: int = DIFF_TOLERANCE,
) -> tuple[PixelDiff, bytes | None]:
    """Сравнить два PNG-кадра и вернуть `(дифф, png-карта отличий)`."""
    one, two = decode_png(before), decode_png(after)
    diff = diff_images(one, two, tolerance=tolerance)
    if not diff.changed:
        return diff, None
    return diff, _diff_map(one, two, diff, tolerance)


def _diff_map(before: RgbImage, after: RgbImage, diff: PixelDiff, tolerance: int) -> bytes:
    """Карта отличий: фон приглушён, разошедшиеся пиксели — красные."""
    width, height = diff.width, diff.height
    out = bytearray(width * height * 3)
    a, b = before.rgb, after.rgb
    for px in range(width * height):
        i = px * 3
        gray = int((b[i] * 0.3 + b[i + 1] * 0.6 + b[i + 2] * 0.1) * 0.55)
        if (
            abs(a[i] - b[i]) > tolerance
            or abs(a[i + 1] - b[i + 1]) > tolerance
            or abs(a[i + 2] - b[i + 2]) > tolerance
        ):
            out[i], out[i + 1], out[i + 2] = 255, 0, 0
        else:
            out[i] = out[i + 1] = out[i + 2] = gray
    return encode_png(width, height, bytes(out))


# --------------------------------------------------------------------------
# Адрес дефекта: где именно на кадре разошлось
# --------------------------------------------------------------------------


def band_of(
    bbox: tuple[int, int, int, int] | None, width: int, height: int,
) -> str:
    """Словесный адрес: «верх слева», «низ по центру» — его читает исполнитель."""
    if not bbox or width <= 0 or height <= 0:
        return ""
    x0, y0, x1, y1 = bbox
    cx, cy = (x0 + x1) / 2.0, (y0 + y1) / 2.0
    vertical = "верх" if cy < height / 3 else ("низ" if cy > height * 2 / 3 else "середина")
    horizontal = "слева" if cx < width / 3 else ("справа" if cx > width * 2 / 3 else "по центру")
    return f"{vertical} {horizontal}"


# --------------------------------------------------------------------------
# Находки из измерений (чистая функция: тестируется без браузера)
# --------------------------------------------------------------------------


def issues_from_payload(
    payload: dict,
    diffs: Sequence[ShotDiff],
    *,
    diff_threshold: float = DIFF_THRESHOLD_PCT,
    page: str = "",
) -> list[BrowserIssue]:
    """Превратить измерения браузера в находки с адресом.

    Ничего не придумывает: если измерения нет — находки нет. Каждая находка
    несёт экран (`desktop`/`mobile`) и файл страницы, чтобы задача-фикс знала,
    что именно и на какой ширине чинить.
    """
    issues: list[BrowserIssue] = []
    views = payload.get("viewports") or {}

    errors = [str(e) for e in (payload.get("errors") or []) if str(e).strip()]
    if errors:
        issues.append(BrowserIssue(
            area="functional", severity="error",
            title=f"Страница падает в браузере: {errors[0][:120]}",
            detail="\n".join(errors[:5])[:2000],
            file=page,
        ))

    console = [str(c) for c in (payload.get("console") or []) if str(c).strip()]
    if console:
        issues.append(BrowserIssue(
            area="functional", severity="error",
            title=f"Ошибки в консоли ({len(console)}): {console[0][:100]}",
            detail="\n".join(console[:5])[:2000],
            file=page,
        ))

    failed = [
        str(u) for u in (payload.get("failed") or [])
        if not any(marker in str(u) for marker in _IGNORED_REQUESTS)
    ]
    if failed:
        issues.append(BrowserIssue(
            area="functional", severity="warning",
            title=f"Не загрузилось ресурсов: {len(failed)}",
            detail="\n".join(failed[:5])[:2000],
            file=page,
        ))

    empty = [
        name for name, m in views.items()
        if int((m or {}).get("textLen") or 0) == 0
    ]
    if empty:
        issues.append(BrowserIssue(
            area="design", severity="critical",
            title="Белый экран: на странице нет видимого текста",
            detail=f"экраны: {', '.join(sorted(empty))}",
            viewport=sorted(empty)[0],
            file=page,
        ))

    for name in sorted(views):
        metrics = views[name] or {}
        inner = int(metrics.get("innerWidth") or 0)
        scroll = int(metrics.get("scrollWidth") or 0)
        if inner and scroll > inner + 1:
            issues.append(BrowserIssue(
                area="design", severity="error",
                title=(
                    f"Горизонтальная прокрутка на {name}: страница шире окна "
                    f"на {scroll - inner} px"
                ),
                detail=(
                    f"ширина окна {inner} px, ширина документа {scroll} px — "
                    f"на {name} часть контента уезжает за край"
                ),
                viewport=name,
                file=page,
            ))

    broken: dict[str, list[str]] = {}
    for name in sorted(views):
        metrics = views[name] or {}
        bad = [
            str((img or {}).get("src") or "")
            for img in (metrics.get("images") or [])
            if isinstance(img, dict) and img.get("ok") is False
        ]
        if bad:
            broken[name] = bad
    if broken:
        first = sorted(broken)[0]
        lines = [
            f"{vp}: {src}" for vp, srcs in sorted(broken.items()) for src in srcs[:3]
        ]
        issues.append(BrowserIssue(
            area="design", severity="error",
            title=f"Битые изображения: {sum(len(v) for v in broken.values())}",
            detail="\n".join(lines)[:2000],
            viewport=first,
            file=page,
        ))

    small: list[str] = []
    for name in sorted(views):
        metrics = views[name] or {}
        if not name.startswith("mobile"):
            continue
        for t in metrics.get("targets") or []:
            if not isinstance(t, dict):
                continue
            h, w = int(t.get("h") or 0), int(t.get("w") or 0)
            if 0 < h < MIN_TAP_PX or 0 < w < MIN_TAP_PX:
                small.append(
                    f"{t.get('tag', '?')} «{t.get('text', '')[:30]}» {w}×{h} px"
                )
    if small:
        issues.append(BrowserIssue(
            area="design", severity="warning",
            title=f"Мелкие цели нажатия на телефоне: {len(small)} (меньше {MIN_TAP_PX} px)",
            detail="\n".join(small[:5]),
            viewport="mobile",
            file=page,
        ))

    for diff in diffs:
        if diff.baseline_created:
            continue
        if diff.ratio > diff_threshold:
            where = f" ({diff.band})" if diff.band else ""
            issues.append(BrowserIssue(
                area="design", severity="error",
                title=(
                    f"Визуальная регрессия на {diff.viewport}: "
                    f"{diff.ratio:.1f}% пикселей изменилось{where}"
                ),
                detail=(
                    f"изменилось {diff.changed_pixels} из {diff.total_pixels} пикселей, "
                    f"порог {diff_threshold:.1f}%; область {list(diff.bbox or [])}\n"
                    f"кадр: {diff.shot}\nэталон: {diff.baseline}\nдифф: {diff.diff_image}"
                )[:2000],
                viewport=diff.viewport,
                file=page,
            ))
        elif diff.ratio > 0:
            issues.append(BrowserIssue(
                area="design", severity="info",
                title=(
                    f"Небольшие отличия от эталона на {diff.viewport}: "
                    f"{diff.ratio:.1f}% пикселей"
                ),
                detail=f"порог {diff_threshold:.1f}% не превышен; дифф: {diff.diff_image}"[:2000],
                viewport=diff.viewport,
                file=page,
            ))
    return issues


# --------------------------------------------------------------------------
# Вспомогательное: есть ли playwright, локальный сервер, зонд
# --------------------------------------------------------------------------


def playwright_available() -> bool:
    """Есть ли пакет playwright (сам браузер может быть и не скачан)."""
    try:
        return importlib.util.find_spec("playwright") is not None
    except (ImportError, ValueError):
        return False


class _QuietHandler(http.server.SimpleHTTPRequestHandler):
    """Статика проекта для браузера: без логов в stdout и без листинга папок."""

    def log_message(self, *args: object) -> None:  # noqa: D102 — тишина в логах
        return

    def list_directory(self, path: str):  # noqa: D102 — листинг не отдаём
        self.send_error(404, "not found")
        return None


@contextlib.contextmanager
def _static_server(workdir: Path) -> Iterator[str]:
    """Поднять локальный HTTP-сервер над каталогом продукта на свободном порту."""
    handler = functools.partial(_QuietHandler, directory=str(workdir))
    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), handler)
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{port}"
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)


def _probe_payload(output: str) -> dict | None:
    for line in (output or "").splitlines():
        if line.startswith("__PROBE__"):
            try:
                return json.loads(line[len("__PROBE__"):])
            except json.JSONDecodeError:
                return None
    return None


def _tail(text: str, limit: int = 800) -> str:
    return " ".join((text or "").split())[-limit:]


def _ms(started: float) -> int:
    return max(0, int((time.monotonic() - started) * 1000))


# --------------------------------------------------------------------------
# Прогон
# --------------------------------------------------------------------------


class BrowserVerifier:
    """Свой браузерный судья: скриншот → дифф → находка.

    Эталон (`browser-verify/baseline/<экран>.png`) снимается один раз: пока он
    лежит, каждый следующий прогон сравнивает актуальный кадр с ним. Переснять
    — только явно (`rebaseline=True`), иначе визуальная регрессия не проверялась
    бы вовсе (эталон сравнивался бы сам с собой).
    """

    ARTIFACT_DIR = "browser-verify"
    SHOTS_DIR = "shots"
    BASELINE_DIR = "baseline"
    DIFF_DIR = "diff"
    REPORT_NAME = "report.json"
    INPUT_NAME = "probe-input.json"

    def __init__(
        self,
        enabled: bool = True,
        timeout_seconds: float = 180.0,
        diff_threshold_pct: float = DIFF_THRESHOLD_PCT,
        rebaseline: bool = False,
        viewports: Sequence[tuple[str, int, int]] = VIEWPORTS,
    ):
        self.enabled = bool(enabled)
        self.timeout_seconds = float(timeout_seconds or 180.0)
        self.diff_threshold_pct = float(diff_threshold_pct)
        self.rebaseline = bool(rebaseline)
        self.viewports = tuple(viewports) or VIEWPORTS

    # ------------------------------------------------------------------ avail

    def available(self) -> bool:
        return playwright_available()

    # ------------------------------------------------------------------ run

    def run(self, workdir: str | Path, project_id: str = "") -> BrowserReport:
        """Полный проход: сервер → скриншоты → дифф с эталоном → находки."""
        # Абсолютный путь: probe запускается отдельным процессом с `cwd=root`,
        # и относительный `workdir` (`data/projects/x`) он бы не нашёл — ни
        # входной спек, ни каталог кадров (живой прогон CLI: FileNotFoundError).
        root = Path(workdir).expanduser().resolve()
        if not self.enabled:
            return BrowserReport(
                project_id=project_id, verdict="skipped",
                reason="браузерный прогон выключен (FACTORY_BROWSER_VERIFY_ENABLED=false)",
            )
        page = page_entry(root)
        if page is None:
            return BrowserReport(
                project_id=project_id, verdict="skipped",
                reason="стартовой страницы нет — браузерный прогон не применим",
            )
        if not self.available():
            return BrowserReport(
                project_id=project_id, verdict="skipped", page=str(page.relative_to(root)),
                reason=(
                    "playwright не установлен — браузерный прогон не выполнялся "
                    "(pip install playwright && playwright install chromium)"
                ),
            )

        started = time.monotonic()
        rel = str(page.relative_to(root))
        try:
            payload, log = self._shoot(root, rel)
        except Exception as exc:  # noqa: BLE001 — прогон не должен ронять граф
            logger.warning("Браузерный прогон %s упал: %s", project_id or rel, exc)
            return BrowserReport(
                project_id=project_id, verdict="error", page=rel,
                reason=f"браузерный прогон не выполнен: {exc}"[:2000],
                duration_ms=_ms(started),
            )
        if payload is None:
            reason = f"браузер не дал измерений: {_tail(log)}"
            logger.warning("Браузерный прогон не состоялся: %s", reason)
            return BrowserReport(
                project_id=project_id, verdict="error", page=rel,
                reason=reason[:2000], duration_ms=_ms(started),
            )

        diffs = self._diffs(root, payload, rel)
        issues = issues_from_payload(
            payload, diffs, diff_threshold=self.diff_threshold_pct, page=rel,
        )
        notes = [
            f"эталон {d.viewport} снят в этом прогоне — сравнивать было не с чем"
            for d in diffs if d.baseline_created
        ]
        notes.extend(
            f"дифф {name} не посчитан: {str(info.get('error'))[:200]}"
            for name, info in sorted((payload.get("diffs") or {}).items())
            if isinstance(info, dict) and info.get("error")
        )
        verdict = "fail" if any(i.severity in ("error", "critical") for i in issues) else "pass"
        views = payload.get("viewports") or {}
        report = BrowserReport(
            project_id=project_id,
            verdict=verdict,
            page=rel,
            url=str(payload.get("url") or ""),
            viewports=[name for name, _, _ in self.viewports if name in views],
            diffs=diffs,
            issues=issues,
            console_errors=[str(c) for c in (payload.get("console") or [])][:20],
            page_errors=[str(e) for e in (payload.get("errors") or [])][:20],
            failed_requests=[str(u) for u in (payload.get("failed") or [])][:20],
            text_len=max(
                (int((m or {}).get("textLen") or 0) for m in views.values()),
                default=0,
            ),
            notes=notes,
            duration_ms=_ms(started),
        )
        self._write_report(root, report)
        logger.info("Браузерный прогон %s: %s", project_id or rel, report.summary_line())
        return report

    # ------------------------------------------------------------------ steps

    def _shoot(self, root: Path, rel: str) -> tuple[dict | None, str]:
        """Поднять сервер, снять кадры двух экранов и сравнить с эталоном."""
        artifacts = root / self.ARTIFACT_DIR
        shots_dir = artifacts / self.SHOTS_DIR
        shots_dir.mkdir(parents=True, exist_ok=True)
        baselines: dict[str, str] = {}
        for name, _, _ in self.viewports:
            path = artifacts / self.BASELINE_DIR / f"{name}.png"
            if self.rebaseline or not path.is_file():
                continue
            try:
                baselines[name] = base64.b64encode(path.read_bytes()).decode("ascii")
            except OSError as exc:  # эталон не прочитан — сниму заново
                logger.warning("Эталон %s не прочитан: %s", path, exc)
        spec = {
            "viewports": [[name, w, h] for name, w, h in self.viewports],
            "baselines": baselines,
            "tolerance": DIFF_TOLERANCE,
            "measure_js": _MEASURE_JS,
            "compare_js": _COMPARE_JS,
        }
        in_path = artifacts / self.INPUT_NAME
        in_path.write_text(json.dumps(spec, ensure_ascii=False), encoding="utf-8")
        with _static_server(root) as base:
            url = f"{base}/{rel}"
            proc = subprocess.run(
                [sys.executable, "-c", _PROBE, url, str(shots_dir), str(in_path)],
                cwd=str(root), capture_output=True, text=True,
                timeout=self.timeout_seconds,
            )
        log = (proc.stdout or "") + (proc.stderr or "")
        payload = _probe_payload(log)
        if payload is not None:
            payload["url"] = url
        return payload, log

    def _diffs(self, root: Path, payload: dict, rel: str) -> list[ShotDiff]:
        """Собрать `ShotDiff` по экранам: снять эталон или сравнить с ним."""
        artifacts = root / self.ARTIFACT_DIR
        base_dir = artifacts / self.BASELINE_DIR
        diff_dir = artifacts / self.DIFF_DIR
        base_dir.mkdir(parents=True, exist_ok=True)
        diff_dir.mkdir(parents=True, exist_ok=True)
        out: list[ShotDiff] = []
        for name, width, height in self.viewports:
            metrics = (payload.get("viewports") or {}).get(name) or {}
            shot_path = Path(str(metrics.get("shot") or ""))
            baseline_path = base_dir / f"{name}.png"
            if not shot_path.is_file():
                continue
            created = self.rebaseline or not baseline_path.is_file()
            if created:
                shutil.copyfile(shot_path, baseline_path)
                out.append(ShotDiff(
                    viewport=name, width=width, height=height,
                    shot=str(shot_path), baseline=str(baseline_path),
                    baseline_created=True,
                    note="эталон снят в этом прогоне: сравнивать было не с чем",
                ))
                continue
            info = (payload.get("diffs") or {}).get(name) or {}
            if not isinstance(info, dict) or info.get("error"):
                out.append(ShotDiff(
                    viewport=name, width=width, height=height,
                    shot=str(shot_path), baseline=str(baseline_path),
                    note=f"дифф не посчитан: {str(info.get('error') or 'нет данных')[:300]}",
                ))
                continue
            diff_png = str(info.get("diff_png") or "")
            diff_file = ""
            if diff_png.startswith("data:image/png;base64,"):
                raw = base64.b64decode(diff_png.split(",", 1)[1])
                path = diff_dir / f"{name}.png"
                path.write_bytes(raw)
                diff_file = str(path)
            bbox = info.get("bbox") or None
            bbox_tuple = (
                tuple(int(v) for v in bbox)
                if isinstance(bbox, list) and len(bbox) == 4 else None
            )
            diff_width = int(info.get("width") or width)
            diff_height = int(info.get("height") or height)
            changed = int(info.get("changed") or 0)
            total = int(info.get("total") or (diff_width * diff_height)) or 1
            out.append(ShotDiff(
                viewport=name,
                width=diff_width,
                height=diff_height,
                changed_pixels=changed,
                total_pixels=int(info.get("total") or (diff_width * diff_height)),
                ratio=float(info.get("ratio") or round(changed / total * 100.0, 2)),
                bbox=bbox_tuple,
                band=band_of(bbox_tuple, diff_width, diff_height),
                shot=str(shot_path),
                baseline=str(baseline_path),
                diff_image=diff_file,
                resized=bool(info.get("resized")),
            ))
        return out

    def _write_report(self, root: Path, report: BrowserReport) -> None:
        path = root / self.ARTIFACT_DIR / self.REPORT_NAME
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(
                json.dumps(report.model_dump(mode="json"), ensure_ascii=False, indent=2),
                encoding="utf-8",
            )
        except OSError as exc:  # отчёт — побочный продукт, граф он не роняет
            logger.warning("Отчёт браузерного прогона не записан: %s", exc)


# --------------------------------------------------------------------------


def issues_as_lines(report: BrowserReport, limit: int = 8) -> list[str]:
    """Строки для CLI/дашборда: что именно нашёл браузер."""
    lines = []
    for issue in report.issues[:limit]:
        where = f" [{issue.viewport}]" if issue.viewport else ""
        lines.append(f"{issue.severity}: {issue.title}{where}")
    return lines
