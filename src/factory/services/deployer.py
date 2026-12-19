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

import json
import logging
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
            manifest.write_text(
                "[build]\n  publish = \".\"\n  command = \"\"\n",
                encoding="utf-8",
            )
        return manifest

    def _deploy_netlify(self, project_dir: Path, project_id: str, manifest: Path,
                        paid: bool = False) -> DeployResult:
        if not shutil.which("netlify"):
            return DeployResult(
                ok=False, platform="netlify", paid=paid,
                log="CLI netlify не установлен (npm i -g netlify-cli)",
            )
        try:
            r = subprocess.run(
                [
                    "netlify",
                    "deploy",
                    "--dir",
                    str(project_dir),
                    "--site",
                    project_id,
                    "--auth",
                    self.netlify_token,
                ],
                capture_output=True, text=True, timeout=120,
            )
            if r.returncode != 0:
                return DeployResult(ok=False, platform="netlify", log=r.stderr[-2000:], paid=paid)
            url = self._extract_url(r.stdout, "Live Draft URL")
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
        for line in text.splitlines():
            if marker in line and "http" in line:
                return line.split()[-1].strip()
        return ""
