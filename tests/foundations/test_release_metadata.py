"""Repository release checks; not shipped as runtime dependencies."""

import subprocess
import sys
from pathlib import Path

try:
    import tomllib
except ModuleNotFoundError:
    import tomli as tomllib

import aurora
import aurora.core

ROOT = Path(__file__).resolve().parents[2]


def _version():
    return tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))["project"][
        "version"
    ]


def test_package_versions_match():
    assert aurora.__version__ == aurora.core.__version__ == _version()


def test_release_version_notice_matches_metadata():
    version = _version()
    readme = (ROOT / "README.md").read_text(encoding="utf-8")
    pypi_readme = (ROOT / "README.pypi.md").read_text(encoding="utf-8")
    for content in (readme, pypi_readme):
        assert (
            f"**Latest alpha:** [`{version}`]" in content
            or f"**Release version:** `{version}`" in content
        )
        assert f'python -m pip install "aurora-mvc=={version}"' in content
        assert "Release candidate in preparation:" not in content
        assert "Latest published alpha:" not in content
    for relative in (
        "docs/index.md",
        "docs/getting-started.md",
        "docs/cli.md",
        "docs/database.md",
    ):
        content = (ROOT / relative).read_text(encoding="utf-8")
        assert "Latest alpha:" not in content, relative
        assert version not in content, relative


def test_generated_pypi_readme_matches_source():
    result = subprocess.run(
        [sys.executable, str(ROOT / "scripts" / "prepare_pypi_readme.py"), "--check"],
        cwd=ROOT,
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0, result.stdout + result.stderr


def test_pypi_readme_links_are_version_pinned():
    repo = (ROOT / "README.md").read_text(encoding="utf-8")
    pypi = (ROOT / "README.pypi.md").read_text(encoding="utf-8")
    assert "](docs/index.md)" in repo
    assert "](docs/getting-started.md)" in repo
    assert f"https://github.com/sigmascript/aurora-mvc/blob/v{_version()}/docs/index.md" in pypi
    assert "](docs/index.md)" not in pypi
    prefix = f"https://github.com/sigmascript/aurora-mvc/blob/v{_version()}/"
    assert pypi.replace(prefix + "docs/", "docs/") == repo


def test_distribution_contains_only_aurora_python_packages():
    """Keep tests, private records, and development helpers out of the wheel."""
    package_roots = {
        ".".join(path.parent.relative_to(ROOT).parts)
        for path in (ROOT / "aurora").rglob("__init__.py")
    }
    assert package_roots == {
        "aurora",
        "aurora.core",
        "aurora.database",
        "aurora.security",
    }

    metadata = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    assert metadata["tool"]["setuptools"]["packages"]["find"]["include"] == ["aurora*"]
    assert metadata["project"]["readme"]["file"] == "README.pypi.md"


def test_pytest_fixture_scope_is_explicit():
    metadata = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    assert (
        metadata["tool"]["pytest"]["ini_options"]["asyncio_default_fixture_loop_scope"]
        == "function"
    )


def test_dependency_security_floors():
    """Exclude dependency versions affected by the reviewed security advisories."""
    project = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))["project"]
    assert project["dependencies"] == ["Jinja2>=3.1.6"]
    assert project["optional-dependencies"]["mysql"] == ["PyMySQL>=1.1.1,<2"]
    assert "h11>=0.16.0" in project["optional-dependencies"]["dev"]
