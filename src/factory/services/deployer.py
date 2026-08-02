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
    created_at: str = field(default_factory=lambda: datetime.now(UTC).isoformat())

    def as_dict(self) -> dict:
        return {
            "ok": self.ok,
            "platform": self.platform,
            "dry_run": self.dry_run,
            "url": self.url,
            "manifest_path": self.manifest_path,
            "log": self.log,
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
    ):
        self.workdir_root = Path(workdir_root)
        self.netlify_token = netlify_token
        self.vercel_token = vercel_token
        self.deploy_dir = Path(deploy_dir) if deploy_dir else Path("data/deploy")
        self.deploy_dir.mkdir(parents=True, exist_ok=True)

    # ------------------------------------------------------------------

    def detect_platform(self, project_dir: Path) -> str:
        """Определить хостинг по содержимому проекта (детерминированно)."""
        if (project_dir / "package.json").exists() or (project_dir / "vite.config.*").exists():
            return "vercel"
        if (project_dir / "index.html").exists():
            return "netlify"
        # Фолбэк: нет файлов вообще
        return "netlify"

    def deploy(self, project_id: str) -> DeployResult:
        """Развернуть проект project_id (папка workdir_root/<project_id>).

        Порядок:
          1. проверяем наличие папки проекта;
          2. детектируем платформу;
          3. генерируем манифест;
          4. если есть токен — реальный деплой; иначе dry-run.
        """
        project_dir = self.workdir_root / project_id
        if not project_dir.exists():
            return DeployResult(ok=False, platform="?", log=f"папка проекта не найдена: {project_dir}")

        platform = self.detect_platform(project_dir)
        manifest = self._write_manifest(project_dir, platform)

        if platform == "netlify" and self.netlify_token:
            return self._deploy_netlify(project_dir, project_id, manifest)
        if platform == "vercel" and self.vercel_token:
            return self._deploy_vercel(project_dir, project_id, manifest)

        return DeployResult(
            ok=True,
            platform=platform,
            dry_run=True,
            url=f"https://{project_id}.netlify.app" if platform == "netlify" else f"https://{project_id}.vercel.app",
            manifest_path=str(manifest),
            log="dry-run: манифест деплоя записан (нет токена хостинга)",
        )

    # ------------------------------------------------------------------

    def _write_manifest(self, project_dir: Path, platform: str) -> Path:
        if platform == "vercel":
            manifest = project_dir / "vercel.json"
            manifest.write_text(
                json.dumps({"version": 2, "buildCommand": "npm run build", "outputDirectory": "dist"}, indent=2),
                encoding="utf-8",
            )
        else:
            manifest = project_dir / "netlify.toml"
            manifest.write_text(
                "[build]\n  publish = \".\"\n  command = \"\"\n",
                encoding="utf-8",
            )
        return manifest

    def _deploy_netlify(self, project_dir: Path, project_id: str, manifest: Path) -> DeployResult:
        if not shutil.which("netlify"):
            return DeployResult(
                ok=False, platform="netlify",
                log="CLI netlify не установлен (npm i -g netlify-cli)",
            )
        try:
            r = subprocess.run(
                ["netlify", "deploy", "--dir", str(project_dir), "--site", project_id, "--auth", self.netlify_token],
                capture_output=True, text=True, timeout=120,
            )
            if r.returncode != 0:
                return DeployResult(ok=False, platform="netlify", log=r.stderr[-2000:])
            url = self._extract_url(r.stdout, "Live Draft URL")
            return DeployResult(ok=True, platform="netlify", url=url, manifest_path=str(manifest), log=r.stdout[-2000:])
        except (subprocess.TimeoutExpired, FileNotFoundError) as exc:
            return DeployResult(ok=False, platform="netlify", log=f"deploy error: {exc}")

    def _deploy_vercel(self, project_dir: Path, project_id: str, manifest: Path) -> DeployResult:
        """Vercel REST API: создаём deployment и получаем URL."""
        try:
            with httpx.Client(timeout=60.0) as client:
                resp = client.post(
                    f"https://api.vercel.com/v13/deployments?teamId={project_id}",
                    headers={"Authorization": f"Bearer {self.vercel_token}"},
                    json={
                        "name": project_id,
                        "project": project_id,
                        "files": self._collect_files(project_dir),
                        "target": "production",
                    },
                )
            if resp.status_code >= 400:
                return DeployResult(ok=False, platform="vercel", log=resp.text[:500])
            data = resp.json()
            return DeployResult(
                ok=True,
                platform="vercel",
                url=data.get("url", ""),
                manifest_path=str(manifest),
                log=f"deployment {data.get('id', '?')}",
            )
        except httpx.HTTPError as exc:
            return DeployResult(ok=False, platform="vercel", log=f"deploy error: {exc}")

    # ------------------------------------------------------------------

    @staticmethod
    def _collect_files(project_dir: Path, max_files: int = 50) -> list[dict]:
        files: list[dict] = []
        for path in project_dir.rglob("*"):
            if path.is_file() and len(files) < max_files:
                files.append({
                    "file": str(path.relative_to(project_dir)),
                    "data": path.read_text(encoding="utf-8", errors="replace"),
                })
        return files

    @staticmethod
    def _extract_url(text: str, marker: str) -> str:
        for line in text.splitlines():
            if marker in line and "http" in line:
                return line.split()[-1].strip()
        return ""
