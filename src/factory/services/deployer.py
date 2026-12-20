"""Деплой на free-tier хостинг (раздел 6.1 / Фаза 3).

Netlify / Vercel позволяют деплоить статику без биллинга. Этот сервис:

  * детектирует тип проекта по содержимому (static / frontend / backendless);
  * генерирует манифест деплоя (netlify.toml / vercel.json);
  * при наличии токена делает реальный deploy через CLI (Netlify) или REST (Vercel);
  * без токена — "dry-run": пишет манифест и план в data/deploy/ и возвращает URL-заглушку.

Деплой НЕ требует гейта владельца — это free-tier. Перевод на платный хостинг
регулируется отдельным гейтом MONEY_APPROVAL (трафик-порог).
"""

from __future__ import annotations

import hashlib
import json
import logging
import re
import shutil
import subprocess
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path

import httpx

logger = logging.getLogger("factory.deploy")

# Статические страницы -> Netlify (простой); frontend с билдом -> Vercel.
STATIC_MARKERS = ["index.html", "css/", "js/", "assets/"]
FRONTEND_MARKERS = ["package.json", "vite.config", "next.config", "src/", "public/"]

# Netlify REST API: нужен, чтобы детерминированно найти/создать сайт по имени
# проекта. `netlify deploy --site-name X` КАЖДЫЙ раз создаёт НОВЫЙ сайт (при
# занятом имени — с случайным суффиксом), а без --site CLI в неинтерактивном
# режиме заводит сайт со случайным именем. Поэтому сайт готовим сами (L19).
NETLIFY_API = "https://api.netlify.com/api/v1"
# Метки URL в выводе netlify-cli (v27 печатает `Draft URL: <https://…>`).
NETLIFY_URL_LABELS = ("Production URL", "Draft URL", "Unique deploy URL")
NETLIFY_URL_RE = re.compile(r"https://[A-Za-z0-9._-]+\.netlify\.app")


@dataclass
class DeployResult:
    ok: bool
    platform: str
    dry_run: bool = False
    url: str = ""
    manifest_path: str = ""
    log: str = ""
    paid: bool = False
    created_at: str = field(default_factory=lambda: datetime.now(UTC).isoformat())

    def as_dict(self) -> dict:
        return {
            "ok": self.ok,
            "platform": self.platform,
            "dry_run": self.dry_run,
            "url": self.url,
            "manifest_path": self.manifest_path,
            "log": self.log,
            "paid": self.paid,
            "created_at": self.created_at,
        }


class Deployer:
    """Управление деплоем проекта на бесплатный хостинг."""

    def __init__(
        self,
        workdir_root: str | Path,
        netlify_token: str = "",
        vercel_token: str = "",
        deploy_dir: str | Path | None = None,
        platform: str = "auto",
    ):
        self.workdir_root = Path(workdir_root)
        self.netlify_token = netlify_token
        self.vercel_token = vercel_token
        # auto -> по содержимому; vercel/netlify -> принудительно.
        # Ручной выбор нужен, когда есть только токен Vercel, а проект
        # статический (index.html иначе уводит в Netlify и dry-run).
        self.platform = platform
        self.deploy_dir = Path(deploy_dir) if deploy_dir else Path("data/deploy")
        self.deploy_dir.mkdir(parents=True, exist_ok=True)

    # ------------------------------------------------------------------

    def detect_platform(self, project_dir: Path) -> str:
        """Определить хостинг по содержимому проекта (детерминированно)."""
        if self.platform in ("vercel", "netlify"):
            return self.platform
        if (project_dir / "package.json").exists() or (project_dir / "vite.config.*").exists():
            return "vercel"
        if (project_dir / "index.html").exists():
            return "netlify"
        # Фолбэк: нет файлов вообще
        return "netlify"

    def deploy(self, project_id: str, paid: bool = False) -> DeployResult:
        """Развернуть проект project_id (папка workdir_root/<project_id>).

        Порядок:
          1. проверяем наличие папки проекта;
          2. детектируем платформу;
          3. генерируем манифест;
          4. если есть токен — реальный деплой; иначе dry-run.

        paid=True выставляется ТОЛЬКО после APPROVED гейта HOSTING_UPGRADE
        (require_spend("deploy_paid_hosting")); флаг попадает в отчёт деплоя.
        """
        project_dir = self.workdir_root / project_id
        if not project_dir.exists():
            return DeployResult(
                ok=False,
                platform="?",
                log=f"папка проекта не найдена: {project_dir}",
            )

        platform = self.detect_platform(project_dir)
        manifest = self._write_manifest(project_dir, platform)

        if platform == "netlify" and self.netlify_token:
            return self._deploy_netlify(project_dir, project_id, manifest, paid=paid)
        if platform == "vercel" and self.vercel_token:
            return self._deploy_vercel(project_dir, project_id, manifest, paid=paid)

        # URL в dry-run НЕ выдумываем: `https://<project_id>.vercel.app` может
        # принадлежать чужому проекту (в real-7 он отдавал 503 DEPLOYMENT_PAUSED
        # от чужого деплоя). Настоящий адрес даёт только API после деплоя.
        return DeployResult(
            ok=True,
            platform=platform,
            dry_run=True,
            url="",
            manifest_path=str(manifest),
            log="dry-run: манифест деплоя записан (нет токена хостинга); "
                "URL не выдумываем — он появится после реального деплоя"
                + (" [paid tier approved]" if paid else ""),
            paid=paid,
        )

    # ------------------------------------------------------------------

    def _netlify_publish_dir(self, project_dir: Path) -> Path:
        """Каталог, который реально отдаётся как сайт.

        У продуктов фабрики точка входа часто не в корне (`static/index.html`,
        `public/index.html`): деплой корня дал бы сайт-404. Порядок фиксирован.
        """
        for name in ("", "static", "public", "dist", "build"):
            candidate = project_dir / name if name else project_dir
            if (candidate / "index.html").is_file():
                return candidate
        return project_dir

    def _write_manifest(self, project_dir: Path, platform: str) -> Path:
        if platform == "vercel":
            manifest = project_dir / "vercel.json"
            # Статический лендинг: НЕ задаём buildCommand/outputDirectory.
            # Иначе Vercel читает vercel.json и запускает `npm run build`,
            # которого нет (ENOENT / exit 254) — деплой падает.
            manifest.write_text(
                json.dumps({"version": 2, "cleanUrls": True}, indent=2),
                encoding="utf-8",
            )
        else:
            manifest = project_dir / "netlify.toml"
            publish_dir = self._netlify_publish_dir(project_dir)
            publish = (
                "." if publish_dir == project_dir
                else publish_dir.relative_to(project_dir).as_posix()
            )
            manifest.write_text(
                f"[build]\n  publish = \"{publish}\"\n  command = \"\"\n",
                encoding="utf-8",
            )
        return manifest

    @staticmethod
    def _netlify_name_candidates(project_id: str) -> list[str]:
        """Имена-кандидаты сайта: имя проекта, затем имя с детерминированным хешем.

        Поддомен `*.netlify.app` уникален по ВСЕМУ Netlify: `real-10` занят
        чужим аккаунтом (POST /sites -> 422 «subdomain must be unique»), хотя
        в своём списке сайтов его нет. Хеш от project_id стабилен, поэтому
        один проект всегда находит свой сайт, а не плодит новый.
        """
        base = re.sub(r"[^a-z0-9-]+", "-", project_id.lower()).strip("-") or "project"
        digest = hashlib.sha1(project_id.encode("utf-8")).hexdigest()
        return list(dict.fromkeys([base, f"{base}-{digest[:6]}", f"{base}-{digest[:10]}"]))

    def _ensure_netlify_site(self, project_id: str) -> str:
        """Найти сайт Netlify по имени проекта или создать его. Возвращает site_id.

        Имя сайта выводится из project_id, поэтому один проект = один сайт на
        все перезапуски (иначе каждый resume плодил бы новый сайт с суффиксом).
        Пустая строка — API недоступен/отказал (деплой тогда честно падает).
        """
        headers = {"Authorization": f"Bearer {self.netlify_token}"}
        names = self._netlify_name_candidates(project_id)
        try:
            with httpx.Client(timeout=30.0) as client:
                # Сначала поиск по всем кандидатам: повторный деплой не должен
                # упираться в 422 на занятом имени проекта.
                for name in names:
                    found = client.get(
                        f"{NETLIFY_API}/sites", params={"name": name}, headers=headers
                    )
                    if found.status_code == 200:
                        for site in found.json() or []:
                            if site.get("name") == name:
                                return str(site.get("id") or site.get("site_id") or "")
                    else:
                        logger.warning(
                            "Netlify: поиск сайта %s -> HTTP %s %s",
                            name, found.status_code, found.text[:200],
                        )
                for name in names:
                    created = client.post(
                        f"{NETLIFY_API}/sites", headers=headers, json={"name": name}
                    )
                    if created.status_code < 300:
                        data = created.json()
                        site_id = str(data.get("id") or data.get("site_id") or "")
                        logger.info("Netlify: создан сайт %s (%s)", name, site_id)
                        return site_id
                    logger.warning(
                        "Netlify: создать сайт %s -> HTTP %s %s",
                        name, created.status_code, created.text[:200],
                    )
                    if created.status_code not in (400, 422):
                        break  # не «имя занято» — другие имена смысла не имеют
        except (httpx.HTTPError, ValueError) as exc:
            logger.warning("Netlify API недоступен: %s", exc)
        return ""

    def _deploy_netlify(self, project_dir: Path, project_id: str, manifest: Path,
                        paid: bool = False) -> DeployResult:
        """Деплой статики через CLI Netlify (v27).

        `netlify deploy --site-name X` всегда создаёт НОВЫЙ сайт (при занятом
        имени — с случайным суффиксом), поэтому сайт резолвим через API и
        передаём `--site <id>`. `--prod` публикует на постоянный домен
        `https://<имя>.netlify.app` (draft-URL живёт недолго).
        """
        if not shutil.which("netlify"):
            return DeployResult(
                ok=False, platform="netlify", paid=paid,
                log="CLI netlify не установлен (npm i -g netlify-cli)",
            )
        site_id = self._ensure_netlify_site(project_id)
        if not site_id:
            return DeployResult(
                ok=False, platform="netlify", paid=paid,
                log=(f"Netlify: не удалось найти/создать сайт {project_id} "
                     f"(api.netlify.com недоступен или токен без прав)"),
            )
        publish_dir = self._netlify_publish_dir(project_dir)
        # `--dir` CLI склеивает с рабочим каталогом (cwd), поэтому только
        # относительный путь: абсолютный превращался в <project>/<abs>.
        rel_dir = (
            "." if publish_dir == project_dir
            else publish_dir.relative_to(project_dir).as_posix()
        )
        try:
            r = subprocess.run(
                [
                    "netlify",
                    "deploy",
                    "--dir",
                    rel_dir,
                    "--site",
                    site_id,
                    "--prod",
                    "--no-build",
                    "--auth",
                    self.netlify_token,
                ],
                capture_output=True, text=True, timeout=180,
                cwd=str(project_dir),
            )
            if r.returncode != 0:
                detail = (r.stderr or r.stdout or "")[-2000:]
                return DeployResult(ok=False, platform="netlify", log=detail, paid=paid)
            url = self._extract_netlify_url(f"{r.stdout}\n{r.stderr}")
            return DeployResult(ok=True, platform="netlify", url=url, manifest_path=str(manifest),
                                log=r.stdout[-2000:], paid=paid)
        except (subprocess.TimeoutExpired, FileNotFoundError) as exc:
            return DeployResult(ok=False, platform="netlify", log=f"deploy error: {exc}", paid=paid)

    def _deploy_vercel(self, project_dir: Path, project_id: str, manifest: Path,
                       paid: bool = False) -> DeployResult:
        """Vercel REST API: создаём deployment и получаем URL.

        Файлы собираются с учётом .gitignore и лимитов Vercel (100 файлов,
        5 МБ на файл). Бинарные файлы пропускаются — Vercel REST принимает
        только текстовый `data`; для бинарников нужен Git Integration.
        """
        files, skipped = self._collect_files(project_dir)
        if not files:
            return DeployResult(
                ok=False, platform="vercel", paid=paid,
                log=f"нет файлов для деплоя (пропущено: {len(skipped)})",
            )
        # Один ретрай на сетевой сбой. Инцидент real-10 (resume10): Vercel
        # ответил «timed out», GitHub — «Empty reply from server»; деплой
        # падал и продукт оставался без URL, хотя сеть поднималась через
        # секунды. Повторяем только транспортные ошибки, не HTTP-статусы.
        resp = None
        last_exc: Exception | None = None
        for attempt in range(2):
            try:
                with httpx.Client(timeout=60.0) as client:
                    resp = client.post(
                        # Новый проект без projectSettings: Vercel требует
                        # подтвердить авто-детект фреймворка этим query-параметром.
                        "https://api.vercel.com/v13/deployments?skipAutoDetectionConfirmation=1",
                        headers={"Authorization": f"Bearer {self.vercel_token}"},
                        json={
                            "name": project_id,
                            "project": project_id,
                            "files": files,
                            "target": "production",
                            # framework=null -> «Other/static»: без него Vercel
                            # запускает `npm run build` и падает ENOENT.
                            "projectSettings": {"framework": None},
                        },
                    )
                break
            except httpx.HTTPError as exc:
                last_exc = exc
                if attempt == 0:
                    logger.warning("Vercel: сетевой сбой (%s) — повторяю деплой", exc)
        if resp is None:
            return DeployResult(
                ok=False, platform="vercel", paid=paid,
                log=f"deploy error: {last_exc}",
            )
        try:
            if resp.status_code >= 400:
                return DeployResult(ok=False, platform="vercel", log=resp.text[:500], paid=paid)
            data = resp.json()
            # Прод-алиас проекта (`alias`) полезнее случайного deployment-URL:
            # именно он стабильно указывает на этот проект.
            aliases = [a for a in (data.get("alias") or []) if isinstance(a, str) and a]
            url = (aliases[0] if aliases else data.get("url", "") or "")
            if url and not url.startswith("http"):
                url = "https://" + url
            return DeployResult(
                ok=True,
                platform="vercel",
                url=url,
                manifest_path=str(manifest),
                log=f"deployment {data.get('id', '?')}, files={len(files)}, skipped={len(skipped)}",
                paid=paid,
            )
        except httpx.HTTPError as exc:
            return DeployResult(ok=False, platform="vercel", log=f"deploy error: {exc}", paid=paid)

    # ------------------------------------------------------------------

    # Лимиты Vercel REST API для inline-файлов
    MAX_FILES = 100
    MAX_FILE_BYTES = 5 * 1024 * 1024
    # Каталоги, которые никогда не деплоим (даже если нет .gitignore)
    ALWAYS_SKIP = {".git", "node_modules", "dist", "build", ".venv", "venv",
                   "__pycache__", ".pytest_cache", ".mypy_cache", "coverage"}

    def _collect_files(self, project_dir: Path) -> tuple[list[dict], list[str]]:
        """Собрать текстовые файлы проекта для Vercel REST.

        Возвращает (files, skipped). skipped — причины пропуска (для лога).
        Учитывает .gitignore проекта (если есть) + ALWAYS_SKIP.
        """
        ignore = self._load_gitignore(project_dir)
        files: list[dict] = []
        skipped: list[str] = []

        for path in sorted(project_dir.rglob("*")):
            if not path.is_file():
                continue
            rel = path.relative_to(project_dir)
            rel_str = rel.as_posix()

            if any(part in self.ALWAYS_SKIP for part in rel.parts):
                continue
            if ignore and any(rel.match(pat) for pat in ignore):
                continue
            if len(files) >= self.MAX_FILES:
                skipped.append(f"{rel_str}: лимит {self.MAX_FILES} файлов")
                continue
            try:
                size = path.stat().st_size
            except OSError:
                skipped.append(f"{rel_str}: stat failed")
                continue
            if size > self.MAX_FILE_BYTES:
                skipped.append(f"{rel_str}: {size} > {self.MAX_FILE_BYTES} байт")
                continue
            try:
                data = path.read_text(encoding="utf-8")
            except (UnicodeDecodeError, OSError):
                skipped.append(f"{rel_str}: бинарный/нечитаемый")
                continue
            files.append({"file": rel_str, "data": data})

        return files, skipped

    @staticmethod
    def _load_gitignore(project_dir: Path) -> list[str]:
        """Простые паттерны из .gitignore (без negation и вложенных .gitignore)."""
        gi = project_dir / ".gitignore"
        if not gi.exists():
            return []
        patterns: list[str] = []
        try:
            for line in gi.read_text(encoding="utf-8").splitlines():
                line = line.strip()
                if not line or line.startswith("#") or line.startswith("!"):
                    continue
                patterns.append(line.rstrip("/"))
        except OSError:
            return []
        return patterns

    @staticmethod
    def _extract_url(text: str, marker: str) -> str:
        """URL из строки с меткой. netlify-cli печатает его в угловых скобках
        (`Draft URL: <https://x.netlify.app>`), поэтому чистим пунктуацию."""
        for line in text.splitlines():
            if marker in line and "http" in line:
                return line.split()[-1].strip().strip("<>()[]{}\"'.,;")
        return ""

    @classmethod
    def _extract_netlify_url(cls, text: str) -> str:
        """Постоянный URL деплоя Netlify: по меткам, иначе — по домену *.netlify.app."""
        for label in NETLIFY_URL_LABELS:
            url = cls._extract_url(text, label)
            if url.startswith("http"):
                return url
        match = NETLIFY_URL_RE.search(text)
        return match.group(0) if match else ""
