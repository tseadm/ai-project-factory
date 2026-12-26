"""Живой прогон GitHub sync и своего домена (L90) — ручной пробник, не тест.

Что показывает: паритет с Lovable — код продукта уезжает в GitHub одной
командой (репозиторий заводится сам), а свой домен становится публичным
адресом продукта и вытесняет технический адрес площадки.

Фазы:

  * **github** — без токена `sync` честно пропускается и в сеть не ходит;
    с токеном фабрика находит/создаёт репозиторий (двойник GitHub API) и
    делает НАСТОЯЩИЙ `git push` в локальный bare-репозиторий (сеть наружу не
    нужна): коммит в bare совпадает с `sha` из результата; повторный запуск
    видит существующий репозиторий и не падает на «уже есть»;
  * **domain** — нормализация домена, DNS-записи площадок, dry-run без токена,
    привязка к Vercel (двойник API) с записью в `domains.json`, 409 = «уже
    привязан», отказ площадки — честный `ok=False`; токен не попадает в вывод;
  * **address** — свой домен главнее живого деплоя в `share.address` и
    `share.share_data`; `http://` и `javascript:` доменом не становятся;
  * **server** — настоящий uvicorn: `/api/domains/<id>` и `/api/share/<id>`
    отдают свой домен, `POST /api/domains` без токена — dry-run с DNS-планом,
    `/api/github/status` без секретов, `POST /api/github/sync` — `skipped`,
    SPA содержит кнопки `github-sync` и `domain-attach`.

    python scripts/_l90_live_probe.py [каталог_прогона]

Пробник работает в копиях: каталог `data/real` не меняется, токены не нужны
(GitHub и Vercel подменяются двойниками, git push идёт в локальный bare).
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from typing import Any
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "src"))

from factory.config import Settings  # noqa: E402
from factory.services import custom_domain, github_sync, share  # noqa: E402

GH_TOKEN = "ghp_probe_secret_token"
VC_TOKEN = "vc_probe_secret_token"
HOST = "shop.example.com"


# ------------------------------------------------------------------- хелперы


def _free_port(start: int = 8260) -> int:
    """Свободный порт для живого сервера (пробник не должен падать на занятом)."""
    import socket

    for port in range(start, start + 40):
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
            if sock.connect_ex(("127.0.0.1", port)) != 0:
                return port
    return start


def _settings(root: Path, **over: Any) -> Settings:
    """Настройки фабрики в отдельном каталоге: без токенов провайдеров."""
    base: dict[str, Any] = {
        "env": "test",
        "gates_dir": str(root / "gates"),
        "workdir_root": str(root / "projects"),
        "checkpoint_db_path": str(root / "ckpt.sqlite3"),
        "infra_path": str(root / "infra"),
        "domains_path": str(root / "domains.json"),
        "github_token": "",
        "github_owner": "",
        "vercel_token": "",
        "netlify_token": "",
    }
    base.update(over)
    s = Settings(**base)
    s.ensure_dirs()
    return s


def _product(root: Path, project_id: str) -> Path:
    """Каталог продукта с одним файлом — чтобы было что коммитить и показать."""
    path = root / "projects" / project_id
    path.mkdir(parents=True, exist_ok=True)
    (path / "index.html").write_text(
        "<!doctype html><html><body>Кофейная подписка</body></html>", encoding="utf-8",
    )
    return path


class _Resp:
    def __init__(self, status_code: int, payload: object = None):
        self.status_code = status_code
        self._payload = {} if payload is None else payload
        self.text = json.dumps(self._payload, ensure_ascii=False)

    def json(self):
        return self._payload


class _Client:
    """Двойник httpx.Client: отвечает по маршрутам (method, суффикс URL)."""

    def __init__(self, routes: list[tuple[str, str, _Resp]], calls: list[tuple[str, str]]):
        self._routes = routes
        self._calls = calls

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def _pick(self, method: str, url: str) -> _Resp:
        self._calls.append((method, url))
        for m, suffix, resp in self._routes:
            if m == method and url.endswith(suffix):
                return resp
        return _Resp(404, {"message": "Not Found"})

    def get(self, url, params=None, headers=None):  # noqa: ANN001, ANN201
        return self._pick("GET", url)

    def post(self, url, headers=None, json=None):  # noqa: ANN001, ANN201
        return self._pick("POST", url)


def _http(routes: list[tuple[str, str, _Resp]]) -> tuple[Any, list[tuple[str, str]]]:
    """Подменить httpx.Client во ВСЕХ сервисах сразу (у них общий модуль httpx)."""
    calls: list[tuple[str, str]] = []
    return (lambda *a, **kw: _Client(routes, calls)), calls


def _git(*args: str, cwd: Path | None = None) -> tuple[int, str]:
    proc = subprocess.run(
        ["git", *args], cwd=str(cwd) if cwd else None,
        capture_output=True, text=True, timeout=120,
    )
    return proc.returncode, (proc.stdout or proc.stderr).strip()


# --------------------------------------------------------------------- фазы


def _github_phase(root: Path) -> dict[str, Any]:
    """GitHub sync: пропуск без токена, репозиторий и настоящий push с токеном."""
    plain = _settings(root)
    checks: dict[str, Any] = {
        "configured_without_token": github_sync.configured(plain),
        "token_view_without_token": github_sync.status(plain)["token"],
    }
    bare = root / "github" / "octo" / "real-90.git"
    bare.parent.mkdir(parents=True, exist_ok=True)
    _git("init", "--bare", "-q", str(bare))
    product = _product(root, "real-90")

    with mock.patch.object(
        github_sync.httpx, "Client",
        lambda *a, **kw: (_ for _ in ()).throw(AssertionError("без токена сеть не нужна")),
    ):
        skipped = github_sync.sync(plain, product, "real-90")
    checks["skipped_without_token"] = skipped.skipped
    checks["skipped_line"] = skipped.as_line()
    checks["bare_is_empty_after_skip"] = not bare.joinpath("refs", "heads", "main").exists()

    live = _settings(root, github_token=GH_TOKEN)
    routes = [
        ("GET", "/user", _Resp(200, {"login": "octo"})),
        ("GET", "/repos/octo/real-90", _Resp(404, {"message": "Not Found"})),
        ("POST", "/user/repos", _Resp(201, {"html_url": "https://github.com/octo/real-90"})),
    ]
    factory, calls = _http(routes)
    with (
        mock.patch.object(github_sync.httpx, "Client", factory),
        mock.patch.object(github_sync, "repo_push_url", lambda *a, **kw: str(bare)),
    ):
        first = github_sync.sync(live, product, "real-90", private=True)

    checks["first_ok"] = first.ok
    checks["first_created"] = first.created
    checks["first_repo"] = first.repo
    checks["first_branch"] = first.branch
    checks["first_sha"] = first.sha[:12]
    checks["first_line"] = first.as_line()
    checks["api_calls"] = [f"{m} {u.rsplit('/', 1)[-1]}" for m, u in calls]
    code, bare_sha = _git("--git-dir", str(bare), "rev-parse", "main")
    checks["bare_has_commit"] = code == 0 and bare_sha == first.sha
    checks["pushed_files"] = sorted(
        _git("--git-dir", str(bare), "ls-tree", "--name-only", "main")[1].splitlines(),
    )
    checks["token_not_in_result"] = GH_TOKEN not in json.dumps(
        first.as_dict(), ensure_ascii=False,
    )

    # Повторный запуск: репозиторий уже есть — не создаём и не падаем.
    routes2 = [
        ("GET", "/user", _Resp(200, {"login": "octo"})),
        ("GET", "/repos/octo/real-90", _Resp(200, {
            "html_url": "https://github.com/octo/real-90", "full_name": "octo/real-90",
        })),
    ]
    factory2, calls2 = _http(routes2)
    (product / "about.html").write_text("<h1>О подписке</h1>", encoding="utf-8")
    _git("add", "-A", cwd=product)
    _git(
        "-c", "user.email=p@e.local", "-c", "user.name=Probe",
        "commit", "-qm", "about", cwd=product,
    )
    with (
        mock.patch.object(github_sync.httpx, "Client", factory2),
        mock.patch.object(github_sync, "repo_push_url", lambda *a, **kw: str(bare)),
    ):
        second = github_sync.sync(live, product, "real-90")
    checks["second_ok"] = second.ok
    checks["second_created"] = second.created
    checks["second_line"] = second.as_line()
    checks["second_did_not_create"] = not any("/user/repos" in u for _, u in calls2)
    code2, bare_sha2 = _git("--git-dir", str(bare), "rev-parse", "main")
    checks["second_push_moved_head"] = code2 == 0 and bare_sha2 == second.sha
    checks["status_with_token"] = github_sync.status(live)

    checks["ok"] = bool(
        checks["configured_without_token"] is False
        and checks["token_view_without_token"] == "EMPTY"
        and checks["skipped_without_token"] is True
        and checks["bare_is_empty_after_skip"] is True
        and checks["first_ok"] is True
        and checks["first_created"] is True
        and checks["first_repo"] == "octo/real-90"
        and checks["first_branch"] == "main"
        and len(first.sha) == 40
        and checks["bare_has_commit"] is True
        and checks["pushed_files"] == ["index.html"]
        and checks["token_not_in_result"] is True
        and checks["second_ok"] is True
        and checks["second_created"] is False
        and checks["second_did_not_create"] is True
        and checks["second_push_moved_head"] is True
        and checks["status_with_token"]["token"] == "SET"
    )
    return checks


def _domain_phase(root: Path) -> dict[str, Any]:
    """Свой домен: нормализация, DNS-план, dry-run, привязка Vercel и отказ."""
    plain = _settings(root)
    checks: dict[str, Any] = {
        "normalized": custom_domain.normalize_domain("HTTPS://Shop.Example.COM/www/"),
        "normalized_port": custom_domain.normalize_domain("shop.example.com:8443"),
        "localhost_refused": custom_domain.normalize_domain("localhost"),
        "ip_refused": custom_domain.normalize_domain("76.76.21.21"),
        "garbage_refused": custom_domain.normalize_domain("не домен"),
        "vercel_dns": custom_domain.dns_records(HOST, "vercel"),
        "netlify_dns": custom_domain.dns_records(HOST, "netlify"),
        "render_dns": custom_domain.dns_records(HOST, "render", target="p.onrender.com"),
        "unknown_dns": custom_domain.dns_records(HOST, "cloudflare"),
    }

    dry = custom_domain.attach(plain, "dm-90", HOST, platform="vercel")
    checks["dry_ok"] = dry.ok
    checks["dry_run"] = dry.dry_run
    checks["dry_url"] = dry.url
    checks["dry_dns_names"] = [row["name"] for row in dry.dns]
    checks["dry_line"] = dry.as_line()
    checks["dry_saved_nothing"] = custom_domain.records(plain) == {}

    live = _settings(root, vercel_token=VC_TOKEN)
    factory, calls = _http([("POST", "/v10/projects/dm-90/domains", _Resp(201, {"name": HOST}))])
    with mock.patch.object(custom_domain.httpx, "Client", factory):
        made = custom_domain.attach(live, "dm-90", HOST)
    checks["attach_ok"] = made.ok
    checks["attach_url"] = made.url
    checks["attach_platform"] = made.platform
    checks["attach_line"] = made.as_line()
    checks["attach_calls"] = [f"{m} {u}" for m, u in calls]
    checks["stored_url"] = custom_domain.url(live, "dm-90")
    stored = custom_domain.get(live, "dm-90") or {}
    checks["stored_dns"] = stored.get("dns") or []
    checks["token_not_in_status"] = VC_TOKEN not in json.dumps(
        custom_domain.status(live, "dm-90"), ensure_ascii=False,
    )

    factory2, _ = _http([("POST", "/v10/projects/dm-90/domains", _Resp(409, {"error": "in use"}))])
    with mock.patch.object(custom_domain.httpx, "Client", factory2):
        again = custom_domain.attach(live, "dm-90", HOST)
    checks["again_ok"] = again.ok
    checks["again_attached"] = again.attached
    checks["again_line"] = again.as_line()

    factory3, _ = _http([("POST", "/domains", _Resp(500, {"error": "boom"}))])
    refused_settings = _settings(root / "refused", vercel_token=VC_TOKEN)
    with mock.patch.object(custom_domain.httpx, "Client", factory3):
        refused = custom_domain.attach(refused_settings, "dm-bad", HOST)
    checks["refused_ok"] = refused.ok
    checks["refused_line"] = refused.as_line()
    checks["refused_saved_nothing"] = custom_domain.records(refused_settings) == {}
    checks["detached"] = custom_domain.detach(live, "dm-90")

    checks["ok"] = bool(
        checks["normalized"] == HOST
        and checks["normalized_port"] == HOST
        and checks["localhost_refused"] == ""
        and checks["ip_refused"] == ""
        and checks["garbage_refused"] == ""
        and [row["type"] for row in checks["vercel_dns"]] == ["A", "CNAME"]
        and [row["type"] for row in checks["netlify_dns"]] == ["ALIAS", "CNAME"]
        and checks["render_dns"][1]["value"] == "p.onrender.com"
        and checks["unknown_dns"] == []
        and checks["dry_ok"] is False
        and checks["dry_run"] is True
        and checks["dry_url"] == f"https://{HOST}"
        and checks["dry_dns_names"] == ["@", "www"]
        and checks["dry_saved_nothing"] is True
        and checks["attach_ok"] is True
        and checks["attach_url"] == f"https://{HOST}"
        and checks["attach_platform"] == "vercel"
        and checks["attach_calls"] == [
            f"POST {custom_domain.VERCEL_API}/v10/projects/dm-90/domains",
        ]
        and checks["stored_url"] == f"https://{HOST}"
        and len(checks["stored_dns"]) == 2
        and checks["token_not_in_status"] is True
        and checks["again_ok"] is True
        and checks["again_attached"] is False
        and checks["refused_ok"] is False
        and checks["refused_saved_nothing"] is True
        and checks["detached"] is True
    )
    return checks


def _address_phase(root: Path) -> dict[str, Any]:
    """Свой домен — публичный адрес продукта, но только https и без скриптов."""
    workdir = root / "address"
    _product(root, "addr-90")
    base = "https://factory.example.com"
    live_url = "https://addr-90.netlify.app"
    own = share.address(
        workdir, "addr-90", base_url=base, live_url=live_url,
        custom_url=f"https://{HOST}",
    )
    http = share.address(
        workdir, "addr-90", base_url=base, live_url=live_url,
        custom_url=f"http://{HOST}",
    )
    script = share.address(
        workdir, "addr-90", base_url=base, live_url=live_url,
        custom_url="javascript:alert(1)",
    )
    data = share.share_data(
        workdir, "addr-90", base_url=base, title="Кофе",
        custom_url=f"https://{HOST}",
    )
    checks: dict[str, Any] = {
        "own_url": own["url"],
        "own_kind": own["kind"],
        "http_kind": http["kind"],
        "script_kind": script["kind"],
        "share_url": (data or {}).get("public_url"),
        "share_kind": (data or {}).get("kind"),
        "share_links": sorted((data or {}).get("links", {})),
    }
    checks["ok"] = bool(
        checks["own_url"] == f"https://{HOST}"
        and checks["own_kind"] == share.KIND_DOMAIN
        and checks["http_kind"] == share.KIND_LIVE
        and checks["script_kind"] == share.KIND_LIVE
        and checks["share_url"] == f"https://{HOST}"
        and checks["share_kind"] == "domain"
        and checks["share_links"] == ["telegram", "vk", "whatsapp", "x"]
    )
    return checks


def _server_phase(root: Path) -> dict[str, Any]:
    """Настоящий uvicorn: домен в статусе и «Поделиться», dry-run и GitHub без секретов."""
    import httpx

    from factory.services import custom_domain as svc

    s = _settings(root / "srv", vercel_token=VC_TOKEN)
    factory, _ = _http([("POST", "/v10/projects/dm-90/domains", _Resp(201, {"name": HOST}))])
    with mock.patch.object(svc.httpx, "Client", factory):
        svc.attach(s, "dm-90", HOST)
    _product(root / "srv", "dm-90")

    env = dict(os.environ)
    for key in (
        "FACTORY_GITHUB_TOKEN", "FACTORY_GITHUB_OWNER",
        "FACTORY_VERCEL_TOKEN", "FACTORY_NETLIFY_TOKEN",
    ):
        env.pop(key, None)
    env.update({
        "PYTHONPATH": str(ROOT / "src"),
        "FACTORY_ENV": "test",
        "FACTORY_LLM_BACKEND": "mock",
        "FACTORY_AUTO_APPROVE_GATES": "false",
        "FACTORY_WORKDIR_ROOT": str(root / "srv" / "projects"),
        "FACTORY_GATES_DIR": str(root / "srv" / "gates"),
        "FACTORY_CHECKPOINT_DB_PATH": str(root / "srv" / "ckpt.sqlite3"),
        "FACTORY_CLICKS_PATH": str(root / "srv" / "clicks.json"),
        "FACTORY_DOMAINS_PATH": str(root / "srv" / "domains.json"),
    })
    port = _free_port()
    proc = subprocess.Popen(
        [
            sys.executable, "-m", "uvicorn", "factory.web.app:app",
            "--host", "127.0.0.1", "--port", str(port), "--log-level", "warning",
        ],
        cwd=str(ROOT), env=env,
        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
    )
    checks: dict[str, Any] = {"port": port}
    try:
        client = httpx.Client(base_url=f"http://127.0.0.1:{port}", timeout=30.0)
        deadline = time.time() + 60
        healthy = False
        while time.time() < deadline:
            if proc.poll() is not None:
                raise RuntimeError("сервер упал при старте")
            try:
                healthy = client.get("/api/health").status_code == 200
            except Exception:  # noqa: BLE001 — сервер ещё поднимается
                healthy = False
            if healthy:
                break
            time.sleep(0.3)
        checks["health"] = healthy

        view = client.get("/api/domains/dm-90").json()
        checks["status_domains"] = sorted(view.get("domains", {}))
        checks["status_url"] = (view.get("domains", {}).get("dm-90") or {}).get("url")
        checks["status_configured"] = view.get("configured")

        dry = client.post(
            "/api/domains",
            json={"project_id": "dm-90", "domain": "new.example.com", "platform": "vercel"},
        ).json()
        checks["post_dry_run"] = dry.get("dry_run")
        checks["post_dns"] = [row["name"] for row in dry.get("dns", [])]

        shared = client.get("/api/share/dm-90").json()
        checks["share_url"] = shared.get("public_url")
        checks["share_kind"] = shared.get("kind")

        gh = client.get("/api/github/status").json()
        checks["github_configured"] = gh.get("configured")
        checks["github_token_view"] = gh.get("token")
        sync = client.post("/api/github/sync", json={"project_id": "dm-90"}).json()
        checks["sync_skipped"] = sync.get("skipped")
        checks["sync_ok"] = sync.get("ok")

        html = client.get("/").text
        checks["spa_github_button"] = 'data-action="github-sync"' in html
        checks["spa_domain_button"] = 'data-action="domain-attach"' in html
        body = json.dumps(
            {"view": view, "dry": dry, "shared": shared, "gh": gh, "sync": sync},
            ensure_ascii=False,
        )
        checks["secret_free"] = VC_TOKEN not in body and GH_TOKEN not in body
        checks["ok"] = bool(
            checks["health"] is True
            and checks["status_domains"] == ["dm-90"]
            and checks["status_url"] == f"https://{HOST}"
            and checks["status_configured"] is False
            and checks["post_dry_run"] is True
            and checks["post_dns"] == ["@", "www"]
            and checks["share_url"] == f"https://{HOST}"
            and checks["share_kind"] == "domain"
            and checks["github_configured"] is False
            and checks["github_token_view"] == "EMPTY"
            and checks["sync_skipped"] is True
            and checks["sync_ok"] is False
            and checks["spa_github_button"] is True
            and checks["spa_domain_button"] is True
            and checks["secret_free"] is True
        )
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=10)
        except subprocess.TimeoutExpired:
            proc.kill()
    return checks


# ---------------------------------------------------------------------- сборка


def _line(report: dict[str, Any]) -> str:
    """Короткая строка отчёта: что показали GitHub, домен и живой сервер."""
    gh = report["phases"].get("github", {})
    domain = report["phases"].get("domain", {})
    server = report["phases"].get("server", {})
    return (
        f"github: {gh.get('first_repo', '?')} @ {gh.get('first_sha', '?')} "
        f"(повтор: {gh.get('second_line', '?')}), "
        f"домен: {domain.get('attach_url', '?')} ({domain.get('attach_platform', '?')}), "
        f"/api/share: {server.get('share_url', '?')} ({server.get('share_kind', '?')})"
    )


def main() -> int:
    workdir = Path(sys.argv[1]) if len(sys.argv) > 1 else Path(
        tempfile.mkdtemp(prefix="l90-"),
    )
    workdir.mkdir(parents=True, exist_ok=True)
    report: dict[str, Any] = {"workdir": str(workdir), "phases": {}}
    order = [
        ("github", _github_phase),
        ("domain", _domain_phase),
        ("address", _address_phase),
        ("server", _server_phase),
    ]
    failed: list[str] = []
    for name, fn in order:
        try:
            result = fn(workdir)
        except Exception as exc:  # noqa: BLE001 — пробник обязан дойти до отчёта
            result = {"ok": False, "error": f"{type(exc).__name__}: {exc}"[:400]}
        report["phases"][name] = result
        if not result.get("ok"):
            failed.append(name)
    report["ok"] = not failed
    report["failed"] = failed
    report["line"] = _line(report)
    print(json.dumps(report, ensure_ascii=False, indent=2))
    return 0 if report["ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
