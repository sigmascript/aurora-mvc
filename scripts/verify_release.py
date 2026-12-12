"""Verify release distributions against the checkout and public download hashes."""

import argparse
import hashlib
import json
import subprocess
import tarfile
import urllib.request
from email.parser import BytesParser
from pathlib import Path
from zipfile import ZipFile


def digest(data):
    return hashlib.sha256(data).hexdigest()


def verify(version, directory, public=False):
    files = sorted(directory.glob("*"))
    (wheel,) = [p for p in files if p.suffix == ".whl"]
    (sdist,) = [p for p in files if p.name.endswith(".tar.gz")]
    if len(files) != 2:
        raise ValueError("Expected exactly one wheel and one sdist")
    names = (
        subprocess.check_output(["git", "ls-tree", "-r", "--name-only", "-z", "HEAD", "aurora/"])
        .decode("utf-8")
        .split("\0")
    )
    modules = {
        name: subprocess.check_output(["git", "show", f"HEAD:{name}"])
        for name in names
        if name.endswith(".py")
    }
    with ZipFile(wheel) as archive:
        actual = {
            name: archive.read(name)
            for name in archive.namelist()
            if name.startswith("aurora/") and name.endswith(".py")
        }
        if actual != modules:
            raise ValueError("Wheel source mismatch")
        metadata = BytesParser().parsebytes(
            archive.read(next(n for n in archive.namelist() if n.endswith(".dist-info/METADATA")))
        )
        if metadata["Name"] != "aurora-mvc" or metadata["Version"] != version:
            raise ValueError("Wheel metadata mismatch")
    with tarfile.open(sdist) as archive:
        actual = {
            n.name.split("/", 1)[1]: archive.extractfile(n).read()
            for n in archive.getmembers()
            if n.isfile() and "/aurora/" in n.name and n.name.endswith(".py")
        }
        if actual != modules:
            raise ValueError("sdist source mismatch")
        metadata = BytesParser().parsebytes(
            archive.extractfile(
                next(
                    n
                    for n in archive.getmembers()
                    if n.name.count("/") == 1 and n.name.endswith("/PKG-INFO")
                )
            ).read()
        )
        if metadata["Version"] != version or metadata["Name"] != "aurora-mvc":
            raise ValueError("sdist metadata mismatch")
    expected = {p.name: digest(p.read_bytes()) for p in (wheel, sdist)}
    if public:
        with urllib.request.urlopen(
            f"https://pypi.org/pypi/aurora-mvc/{version}/json", timeout=60
        ) as response:
            metadata = json.load(response)
        urls = {item["filename"]: item for item in metadata["urls"]}
        if set(urls) != set(expected):
            raise ValueError("Public artifact inventory mismatch")
        for name, sha in expected.items():
            item = urls[name]
            with urllib.request.urlopen(item["url"], timeout=60) as response:
                if digest(response.read()) != sha or item["digests"]["sha256"] != sha:
                    raise ValueError(f"Public artifact mismatch: {name}")
    print(json.dumps(expected, indent=2))


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("version")
    parser.add_argument("directory", type=Path)
    parser.add_argument("--public", action="store_true")
    args = parser.parse_args()
    verify(args.version, args.directory, args.public)
