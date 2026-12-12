"""Prepare the next version locally; never commit, tag or publish."""

import argparse
import re
import subprocess
import sys
from datetime import date
from pathlib import Path

from packaging.version import Version
from prepare_pypi_readme import generate

ROOT = Path(__file__).resolve().parents[1]


def replace_once(text, old, new):
    if text.count(old) != 1:
        raise ValueError(f"Expected exactly one occurrence of {old!r}")
    return text.replace(old, new)


def prepare(version, release_date):
    if not re.fullmatch(r"[0-9]+\.[0-9]+\.[0-9]+(?:[ab][0-9]+|rc[0-9]+)?", version):
        raise ValueError("Use a canonical release version, e.g. 1.0.0b1")
    if str(Version(version)) != version:
        raise ValueError("Use a canonical release version")
    day = date.fromisoformat(release_date)
    project = ROOT / "pyproject.toml"
    content = project.read_text(encoding="utf-8")
    old = re.search(r'^version = "([^"]+)"$', content, re.M).group(1)
    if Version(version) <= Version(old):
        raise ValueError("New version must be greater than the current version")
    if subprocess.check_output(["git", "status", "--porcelain"], cwd=ROOT, text=True).strip():
        raise ValueError("Release preparation requires a clean working tree")
    if subprocess.check_output(
        ["git", "tag", "--list", f"v{version}"], cwd=ROOT, text=True
    ).strip():
        raise ValueError("Release tag already exists")
    notes = ROOT / "changelog" / f"{version}-{day.isoformat()}.md"
    if notes.exists() or list(notes.parent.glob(f"{version}-*.md")):
        raise ValueError("Release notes already exist")
    changelog = (notes.parent / "UNRELEASED.md").read_text(encoding="utf-8")
    if "## Added" not in changelog or not any(
        line.startswith("- ") for line in changelog.splitlines()
    ):
        raise ValueError("Unreleased changelog has no approved entries")
    sections = re.split(r"(?m)^## ", changelog)[1:]
    body = "\n\n".join("## " + section.strip() for section in sections if "\n- " in section)
    updates = {project: replace_once(content, f'version = "{old}"', f'version = "{version}"')}
    for relative in ("aurora/__init__.py", "aurora/core/__init__.py"):
        path = ROOT / relative
        updates[path] = replace_once(
            path.read_text(encoding="utf-8"), f'__version__ = "{old}"', f'__version__ = "{version}"'
        )
    readme = ROOT / "README.md"
    content = readme.read_text(encoding="utf-8")
    content = re.sub(
        r"(?m)^\*\*(?:Latest alpha|Release version):\*\*.*$",
        (
            f"**Release version:** `{version}` — [PyPI](https://pypi.org/project/aurora-mvc/{version}/) "
            f"· [GitHub release](https://github.com/sigmascript/aurora-mvc/releases/tag/v{version})."
        ),
        content,
        count=1,
    )
    content = replace_once(content, f"aurora-mvc=={old}", f"aurora-mvc=={version}")
    content = re.sub(
        r"Python 3\.10 or newer is required\. Install .*?:",
        "Python 3.10 or newer is required. Install this version after publication:",
        content,
    )
    phase = Version(version)
    label = {"a": "alpha", "b": "beta", "rc": "prerelease"}[phase.pre[0]] if phase.pre else "stable"
    content = re.sub(
        r"Aurora MVC is (alpha|beta|prerelease|stable) software\.",
        f"Aurora MVC is {label} software.",
        content,
        count=1,
    )
    updates[readme] = content
    updates[notes] = (
        f"# Aurora MVC {version} — {day.isoformat()}\n\n{body}\n\n## Scope\n\nRestore execution remains disabled. Reviewed migrations and backend-specific safety boundaries remain in effect.\n"
    )
    originals = {path: path.read_bytes() if path.exists() else None for path in updates}
    generated = ROOT / "README.pypi.md"
    originals[generated] = generated.read_bytes()
    try:
        for path, text in updates.items():
            path.write_text(text, encoding="utf-8", newline="")
        generated.write_text(generate(), encoding="utf-8", newline="")
    except BaseException:
        for path, original in originals.items():
            if original is None:
                path.unlink(missing_ok=True)
            else:
                path.write_bytes(original)
        raise
    print(f"Prepared {version}; review git diff before committing. No publication performed.")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("version")
    parser.add_argument("--date", required=True, help="Release date in YYYY-MM-DD format")
    args = parser.parse_args()
    try:
        prepare(args.version, args.date)
    except (OSError, ValueError, subprocess.CalledProcessError) as error:
        print(f"Refused: {error}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
