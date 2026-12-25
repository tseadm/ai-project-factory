"""Живой прогон витрины как канала (L78) — ручной пробник, не тест.

Показывает то, чего до L78 не было: **витрину видно поиску, с неё одна дорога в
забег, а показы считаются честно**. Шесть фаз, все на настоящем сервере и
реальных файлах:

  * **index** — `showcase.render(card, base_url=…)`: `canonical` ведёт на саму
    витрину `/p/<id>` (а не на домен продукта), `og:url` совпадает, есть
    микроразметка schema.org и `robots` (`index,follow` только у релиза в свете);
  * **showcase** — настоящий `factory web`: `GET /p/<id>` человеком — 200,
    страница с `canonical`, разметкой и входом в галерею, `views` в счётчике
    стал 1; тот же адрес с `Googlebot` — 200, но `views` не вырос;
  * **map** — `sitemap.xml` содержит адрес витрины (ровно её `canonical`) и
    `lastmod`, а `robots.txt` не закрывает `/p/`;
  * **road** — с витрины одна дорога: «Хочу такой же» → `/?remix=<id>` и
    «Галерея релизов» → `/gallery`, а карточка галереи ведёт обратно на витрину;
  * **counter** — `GET /r/<id>?c=x` считает переход (`302`), показы при этом
    не трогает, а `/p/<unreleased>` не считается вовсе;
  * **cli** — `factory gallery --stats --json` в отдельном процессе отдаёт те же
    числа (`views`, `clicks`, сводку) — глазами владельца.

    python scripts/_l78_live_probe.py [каталог_прогона]

Пробник ничего не создаёт во внешних сервисах: живой адрес продукта фейковый,
каталог временный, сети наружу нет.
"""

from __future__ import annotations

import http.client
import json
import os
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "src"))

LIVE = "https://coffee.example"
FACTORY = "https://factory.example.com"
HUMAN = (
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 14_0) AppleWebKit/537.36 "
    "Chrome/120.0.0.0 Safari/537.36"
)
GOOGLEBOT = "Mozilla/5.0 (compatible; Googlebot/2.1; +http://www.google.com/bot.html)"
PROJECT = "ch-live-78"
HIDDEN = "ch-hidden-78"


def _free_port(start: int) -> int:
    import socket

    for port in range(start, start + 40):
        with socket.socket() as sock:
            if sock.connect_ex(("127.0.0.1", port)) != 0:
                return port
    raise RuntimeError("нет свободного порта")


def _request(
    base: str, path: str, *, user_agent: str = HUMAN,
) -> tuple[int, str]:
    req = urllib.request.Request(base + path, method="GET")
    req.add_header("User-Agent", user_agent)
    try:
        with urllib.request.urlopen(req, timeout=30) as resp:  # noqa: S310
            return resp.status, resp.read().decode("utf-8", "replace")
    except urllib.error.HTTPError as err:
        return err.code, err.read().decode("utf-8", "replace")


def _request_status(base: str, path: str, *, user_agent: str = HUMAN) -> int:
    """Статус без перехода по редиректу (иначе `/r/<id>` увёл бы на продукт)."""
    host, _, port_text = base.split("://", 1)[1].partition(":")
    conn = http.client.HTTPConnection(host, int(port_text), timeout=30)  # noqa: S310
    try:
        conn.request("GET", path, headers={"User-Agent": user_agent})
        return conn.getresponse().status
    finally:
        conn.close()


class _Server:
    """Настоящий `factory web` в отдельном каталоге и со своим окружением."""

    def __init__(self, workdir: Path, port: int, env: dict[str, str]) -> None:
        self.base = f"http://127.0.0.1:{port}"
        full = dict(os.environ)
        full.update(env)
        full["PYTHONPATH"] = str(ROOT / "src")
        self.proc = subprocess.Popen(
            [
                sys.executable, "-m", "uvicorn", "factory.web.app:app",
                "--host", "127.0.0.1", "--port", str(port), "--log-level", "warning",
            ],
            cwd=str(workdir),
            env=full,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )

    def wait(self, seconds: float = 60.0) -> None:
        deadline = time.time() + seconds
        while time.time() < deadline:
            if self.proc.poll() is not None:
                raise RuntimeError("сервер упал при старте")
            try:
                code, _ = _request(self.base, "/api/health")
            except Exception:  # noqa: BLE001
                time.sleep(0.3)
                continue
            if code == 200:
                return
            time.sleep(0.3)
        raise RuntimeError("сервер не ответил за отведённое время")

    def stop(self) -> None:
        self.proc.terminate()
        try:
            self.proc.wait(timeout=10)
        except subprocess.TimeoutExpired:
            self.proc.kill()


def _env(workdir: Path) -> dict[str, str]:
    """Окружение прогона: свои каталоги работы, статистики и никаких токенов."""
    return {
        "FACTORY_ENV": "test",
        "FACTORY_LLM_BACKEND": "mock",
        "FACTORY_WORKDIR_ROOT": str(workdir / "projects"),
        "FACTORY_CHECKPOINT_DB_PATH": str(workdir / "ckpt.sqlite3"),
        "FACTORY_GATES_DIR": str(workdir / "gates"),
        "FACTORY_CLICKS_PATH": str(workdir / "clicks.json"),
        "FACTORY_PUBLIC_URL": FACTORY,
        "PYTHONPATH": str(ROOT / "src"),
    }


def _publish(workdir: Path) -> None:
    """Положить на диск две витрины: релиз в свете и непубликованный."""
    from factory.services import showcase

    for project_id, released in ((PROJECT, True), (HIDDEN, False)):
        # Продукт в свете без живого адреса (публикация каналом) — витрина
        # публичная: `is_public` требует `released` и хоть один канал/адрес.
        card = showcase.Card(
            project_id=project_id,
            title="Кофейная подписка",
            description="Три тарифа и форма заявки.",
            live_url="",
            channels=("telegram",),
            released=released,
            idea_source="owner",
            built_at="2026-02-03T10:00:00+00:00",
        )
        showcase.write_card(workdir / "projects" / project_id[:32], card)


def _cli(workdir: Path, args: list[str]) -> dict[str, Any]:
    """Запустить настоящий CLI отдельным процессом."""
    proc = subprocess.run(  # noqa: S603 — свои же аргументы
        [sys.executable, "-m", "factory.cli", *args],
        cwd=str(workdir),
        env=dict(os.environ) | _env(workdir),
        capture_output=True,
        text=True,
        timeout=120,
        check=False,
    )
    return {
        "args": " ".join(args),
        "code": proc.returncode,
        "out": (proc.stdout or "").strip()[-800:],
        "err": (proc.stderr or "").strip()[-200:],
    }


def _counters(workdir: Path) -> dict[str, Any]:
    """Счётчик с диска: что видит владелец."""
    from factory.services import clicks

    path = workdir / "clicks.json"
    stats = clicks.read(PROJECT, path)
    return {
        "views": stats.views,
        "clicks": stats.clicks,
        "channels": stats.channels(),
        "summary": clicks.summary(path),
        "file": path.is_file(),
    }


# ------------------------------------------------------------------- фазы


def _index_phase() -> dict[str, Any]:
    """Фаза 1: что витрина отдаёт краулеру."""
    from factory.services import showcase

    card = showcase.Card(
        project_id=PROJECT,
        title="Кофейная подписка",
        description="Три тарифа и форма заявки.",
        live_url=LIVE,
        released=True,
        built_at="2026-02-03T10:00:00+00:00",
    )
    page = showcase.render(card, base_url=FACTORY)
    start = page.index('<script type="application/ld+json">')
    raw = page[start:].split(">", 1)[1].split("</script>", 1)[0]
    ld = json.loads(raw)
    hidden = showcase.render(
        showcase.Card(
            project_id=HIDDEN, title="Секрет", released=False, channels=("telegram",),
        ),
        base_url=FACTORY,
    )
    return {
        "canonical_is_showcase": f'<link rel="canonical" href="{FACTORY}/p/{PROJECT}">' in page,
        "og_url_matches": f'<meta property="og:url" content="{FACTORY}/p/{PROJECT}">' in page,
        "canonical_is_not_live_url": f'content="{LIVE}"' not in page.split('rel="canonical"')[0],
        "live_link_stays_button": f'href="{LIVE}" rel="noopener"' in page,
        "robots_index": '<meta name="robots" content="index,follow">' in page,
        "json_ld_type": ld.get("@type"),
        "json_ld_url": ld.get("url"),
        "json_ld_date": ld.get("datePublished"),
        "hidden_noindex": '<meta name="robots" content="noindex">' in hidden,
        "hidden_has_no_canonical": "canonical" not in hidden,
        "canonical_url_helper": (
            showcase.canonical_url(PROJECT, FACTORY) == f"{FACTORY}/p/{PROJECT}"
        ),
    }


def _showcase_phase(server: _Server, workdir: Path) -> dict[str, Any]:
    """Фаза 2: настоящие запросы к витрине — человек, краулер, 404."""
    human_code, human_page = _request(server.base, f"/p/{PROJECT}")
    after_human = _counters(workdir)
    bot_code, _ = _request(server.base, f"/p/{PROJECT}", user_agent=GOOGLEBOT)
    after_bot = _counters(workdir)
    missing_code, missing_page = _request(server.base, "/p/nope-78")
    hidden_code, _ = _request(server.base, f"/p/{HIDDEN}")
    after_missing = _counters(workdir)
    return {
        "human_code": human_code,
        "human_has_canonical": f'rel="canonical" href="{FACTORY}/p/{PROJECT}"' in human_page,
        "human_has_json_ld": "application/ld+json" in human_page,
        "human_is_indexable": "index,follow" in human_page,
        "views_after_human": after_human["views"],
        "crawler_code": bot_code,
        "views_after_crawler": after_bot["views"],
        "crawler_not_counted": after_bot["views"] == after_human["views"],
        "missing_code": missing_code,
        "missing_is_noindex": "noindex" in missing_page,
        "missing_has_no_canonical": "canonical" not in missing_page,
        "hidden_code": hidden_code,
        "views_after_missing": after_missing["views"],
    }


def _map_phase(server: _Server, workdir: Path) -> dict[str, Any]:
    """Фаза 3: карта сайта и robots.txt."""
    from factory.services import showcase

    _, xml = _request(server.base, "/sitemap.xml")
    _, robots = _request(server.base, "/robots.txt")
    loc = showcase.canonical_url(PROJECT, FACTORY)
    return {
        "sitemap_has_showcase": f"<loc>{loc}</loc>" in xml,
        "sitemap_loc_is_canonical": loc in xml,
        "sitemap_has_lastmod": "<lastmod>2026-02-03</lastmod>" in xml,
        "sitemap_hides_unreleased": HIDDEN not in xml,
        "robots_allows_showcase": "Disallow: /p/" not in robots,
        "robots_blocks_short_link": "Disallow: /r/" in robots,
        "robots_points_to_sitemap": f"Sitemap: {FACTORY}/sitemap.xml" in robots,
    }


def _road_phase(server: _Server) -> dict[str, Any]:
    """Фаза 4: связка «витрина → галерея → ремикс» одной дорогой.

    Идём как краулер: обход ссылок — его работа, и показ витрины он не добавляет
    (иначе `views` вырос бы вторым «человеческим» заходом в этой же фазе).
    """
    _, page = _request(server.base, f"/p/{PROJECT}", user_agent=GOOGLEBOT)
    _, gallery_page = _request(server.base, "/gallery", user_agent=GOOGLEBOT)
    return {
        "showcase_to_gallery": 'href="/gallery"' in page,
        "showcase_to_remix": f'href="/?remix={PROJECT}"' in page,
        "showcase_to_root": 'href="/"' in page,
        "gallery_to_showcase": f'href="/p/{PROJECT}"' in gallery_page,
        "gallery_to_remix": f'href="/?remix={PROJECT}"' in gallery_page,
        "gallery_remix_is_cta": (
            f'<a class="cta" href="/?remix={PROJECT}">Хочу такой же</a>' in gallery_page
        ),
        "gallery_is_indexable": "index,follow" in gallery_page,
    }


def _counter_phase(server: _Server, workdir: Path) -> dict[str, Any]:
    """Фаза 5: переход по короткой ссылке рядом с показами."""
    before = _counters(workdir)
    code = _request_status(server.base, f"/r/{PROJECT}?c=x")
    after = _counters(workdir)
    return {
        "redirect_code": code,
        "views_before": before["views"],
        "views_after": after["views"],
        "click_kept_views": after["views"] == before["views"],
        "clicks": after["clicks"],
        "channels": after["channels"],
        "summary": after["summary"],
        "counter_file": after["file"],
    }


def _cli_phase(workdir: Path) -> dict[str, Any]:
    """Фаза 6: `factory gallery --stats` глазами владельца."""
    result = _cli(workdir, ["gallery", "--stats", "--json"])
    data = json.loads(result["out"]) if result["code"] == 0 and result["out"] else {}
    row = (data.get("stats") or {}).get(PROJECT) or {}
    return {
        "code": result["code"],
        "err": result["err"],
        "views": row.get("views"),
        "clicks": row.get("clicks"),
        "by_channel": row.get("by_channel"),
        "summary": data.get("summary"),
        "count": data.get("count"),
    }


def main() -> int:
    workdir = Path(sys.argv[1]) if len(sys.argv) > 1 else Path(tempfile.mkdtemp(prefix="l78-"))
    workdir.mkdir(parents=True, exist_ok=True)
    _publish(workdir)
    port = _free_port(8790)
    server = _Server(workdir, port, _env(workdir))
    try:
        server.wait()
        report = {
            "index": _index_phase(),
            "showcase": _showcase_phase(server, workdir),
            "map": _map_phase(server, workdir),
            "road": _road_phase(server),
            "counter": _counter_phase(server, workdir),
            "cli": _cli_phase(workdir),
        }
    finally:
        server.stop()

    checks = [
        report["index"]["canonical_is_showcase"],
        report["index"]["og_url_matches"],
        report["index"]["canonical_is_not_live_url"],
        report["index"]["live_link_stays_button"],
        report["index"]["robots_index"],
        report["index"]["json_ld_type"] == "SoftwareApplication",
        report["index"]["json_ld_url"] == f"{FACTORY}/p/{PROJECT}",
        report["index"]["json_ld_date"] == "2026-02-03",
        report["index"]["hidden_noindex"],
        report["index"]["hidden_has_no_canonical"],
        report["index"]["canonical_url_helper"],
        report["showcase"]["human_code"] == 200,
        report["showcase"]["human_has_canonical"],
        report["showcase"]["human_has_json_ld"],
        report["showcase"]["human_is_indexable"],
        report["showcase"]["views_after_human"] == 1,
        report["showcase"]["crawler_code"] == 200,
        report["showcase"]["crawler_not_counted"],
        report["showcase"]["missing_code"] == 404,
        report["showcase"]["missing_is_noindex"],
        report["showcase"]["missing_has_no_canonical"],
        report["showcase"]["hidden_code"] == 404,
        report["showcase"]["views_after_missing"] == 1,
        report["map"]["sitemap_has_showcase"],
        report["map"]["sitemap_loc_is_canonical"],
        report["map"]["sitemap_has_lastmod"],
        report["map"]["sitemap_hides_unreleased"],
        report["map"]["robots_allows_showcase"],
        report["map"]["robots_blocks_short_link"],
        report["map"]["robots_points_to_sitemap"],
        report["road"]["showcase_to_gallery"],
        report["road"]["showcase_to_remix"],
        report["road"]["showcase_to_root"],
        report["road"]["gallery_to_showcase"],
        report["road"]["gallery_to_remix"],
        report["road"]["gallery_remix_is_cta"],
        report["road"]["gallery_is_indexable"],
        report["counter"]["redirect_code"] == 302,
        report["counter"]["click_kept_views"],
        report["counter"]["clicks"] == 1,
        report["counter"]["channels"] == {"x": 1},
        report["counter"]["summary"]["views"] == 1,
        report["counter"]["counter_file"],
        report["cli"]["code"] == 0,
        report["cli"]["views"] == 1,
        report["cli"]["clicks"] == 1,
        report["cli"]["by_channel"] == {"x": 1},
        report["cli"]["summary"]["views"] == 1,
        report["cli"]["summary"]["clicks"] == 1,
    ]
    report["ok"] = all(checks)
    report["failed"] = [index for index, ok in enumerate(checks) if not ok]
    print(json.dumps(report, ensure_ascii=False, indent=2))
    return 0 if report["ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
