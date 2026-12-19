"""Принудительный выбор хостинга: статический проект не должен уходить в Netlify."""

from __future__ import annotations

from pathlib import Path

from factory.services.deployer import Deployer


def test_static_project_defaults_to_netlify(tmp_path):
    (tmp_path / "index.html").write_text("<html></html>", encoding="utf-8")
    d = Deployer(workdir_root=tmp_path)
    assert d.detect_platform(tmp_path) == "netlify"


def test_platform_override_to_vercel(tmp_path):
    (tmp_path / "index.html").write_text("<html></html>", encoding="utf-8")
    d = Deployer(workdir_root=tmp_path, platform="vercel")
    assert d.detect_platform(Path(tmp_path)) == "vercel"


def test_package_json_still_detects_vercel(tmp_path):
    (tmp_path / "package.json").write_text("{}", encoding="utf-8")
    d = Deployer(workdir_root=tmp_path)
    assert d.detect_platform(tmp_path) == "vercel"


def test_vercel_manifest_has_no_build_command(tmp_path):
    """Статика: vercel.json без buildCommand, иначе Vercel запускает npm run build."""
    import json

    d = Deployer(workdir_root=tmp_path)
    manifest = d._write_manifest(tmp_path, "vercel")
    data = json.loads(manifest.read_text(encoding="utf-8"))
    assert "buildCommand" not in data
    assert "outputDirectory" not in data
