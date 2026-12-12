"""Release preparation must be reproducible and refuse unsafe changes."""

import shutil
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]


def test_prepare_release_is_guarded(tmp_path):
    files = (
        "pyproject.toml",
        "README.md",
        "README.pypi.md",
        "aurora/__init__.py",
        "aurora/core/__init__.py",
        "scripts/prepare_release.py",
        "scripts/prepare_pypi_readme.py",
        "changelog/UNRELEASED.md",
    )
    for name in files:
        destination = tmp_path / name
        destination.parent.mkdir(exist_ok=True, parents=True)
        shutil.copyfile(ROOT / name, destination)
    shutil.copytree(ROOT / "docs", tmp_path / "docs")

    def git(*args):
        subprocess.run(["git", *args], cwd=tmp_path, check=True, capture_output=True)

    def prepare(version):
        return subprocess.run(
            [sys.executable, "scripts/prepare_release.py", version, "--date", "2026-12-12"],
            cwd=tmp_path,
            capture_output=True,
            text=True,
        )

    (tmp_path / ".gitignore").write_text("__pycache__/\n")
    git("init")
    git("add", ".")
    git("-c", "user.name=Test", "-c", "user.email=test@invalid", "commit", "-m", "Fixture")
    assert prepare("invalid").returncode == 1
    assert prepare("1.0.0a1").returncode == 1
    git("tag", "v99.0.0")
    assert prepare("99.0.0").returncode == 1
    assert prepare("99.0.1").returncode == 0
    assert 'version = "99.0.1"' in (tmp_path / "pyproject.toml").read_text()
    assert (tmp_path / "changelog/99.0.1-2026-12-12.md").is_file()
    assert prepare("99.0.2").returncode == 1
    assert not (tmp_path / "changelog/99.0.2-2026-12-12.md").exists()
