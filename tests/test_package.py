"""What a built package may contain. A new internal document must not slip in."""

from __future__ import annotations

import re
import subprocess
import tomllib
from pathlib import Path

ROOT = Path(__file__).parents[1]
ALLOWED = {
    "README.md",
    "CHANGELOG.md",
    "SECURITY.md",
    "constraints.txt",
    "LICENSE",
    "NOTICE",
    "benchmarks",
    "docs/authentication.md",
    "docs/benchmarks.md",
    "docs/offline-modes.md",
    "docs/provider-assumptions.md",
    "docs/threat-model.md",
    "examples",
    "experiments/local_baseline.py",
    "experiments/native",
    "src/blueboxctl",
    "tests",
    "uv.lock",
    "workloads",
}


def packaged() -> list[Path]:
    settings = tomllib.loads((ROOT / "pyproject.toml").read_text())
    listed = settings["tool"]["hatch"]["build"]["targets"]["sdist"]["only-include"]
    assert set(listed) == ALLOWED
    files = []
    for name in listed:
        path = ROOT / name
        assert path.exists(), name
        files += [path] if path.is_file() else [p for p in path.rglob("*") if p.is_file()]
    return [p for p in files if "__pycache__" not in p.parts and p.name != ".DS_Store"]


def test_packaged_files_hold_no_personal_or_account_details() -> None:
    patterns = {
        "a home folder": r"/Users/[a-z]|/home/[a-z]",
        "a billing account": r"\b[0-9A-F]{6}-[0-9A-F]{6}-[0-9A-F]{6}\b",
        "a private key": r"-----BEGIN [A-Z ]*PRIVATE KEY",
        "an API key": r"AIza[0-9A-Za-z_-]{35}",
        "an access token": r"ya29\.[0-9A-Za-z_-]{20}",
    }
    for path in packaged():
        text = path.read_text("utf-8")
        for what, pattern in patterns.items():
            assert not re.search(pattern, text), f"{path.relative_to(ROOT)} holds {what}"


def test_links_in_packaged_documents_stay_inside_the_package() -> None:
    files = {path.resolve() for path in packaged()}
    for path in (p for p in files if p.suffix == ".md"):
        for link in re.findall(r"\]\(([^)#]+)[^)]*\)", path.read_text("utf-8")):
            if not link.startswith("http"):
                target = (path.parent / link).resolve()
                assert target in files, f"{path.name} links to {link}, which is not packaged"


def test_constraints_match_the_lock_file() -> None:
    lock = tomllib.loads((ROOT / "uv.lock").read_text())
    locked = {item["name"]: item["version"] for item in lock["package"]}
    pins = [
        line.split(";")[0].strip().split("==")
        for line in (ROOT / "constraints.txt").read_text().splitlines()
        if line.strip() and not line.startswith("#")
    ]
    assert len(pins) > 20
    assert {name: locked.get(name) for name, _ in pins} == {name: pin for name, pin in pins}


def test_everything_packaged_is_tracked() -> None:
    git = subprocess.run(["git", "ls-files"], cwd=ROOT, capture_output=True, text=True)
    if git.returncode != 0:  # running from an unpacked package
        return
    tracked = set(git.stdout.splitlines())
    for path in packaged():
        assert str(path.relative_to(ROOT)) in tracked, path


def test_the_upload_block_stays_until_a_security_contact_is_set() -> None:
    """PyPI refuses classifiers that start with "Private ::"."""
    settings = tomllib.loads((ROOT / "pyproject.toml").read_text())
    blocked = "Private :: Do Not Upload" in settings["project"]["classifiers"]
    reporting = (ROOT / "SECURITY.md").read_text("utf-8").split("## Reporting a problem")[1]
    contact = re.search(r"[\w.+-]+@[\w-]+\.\w+|https://github\.com/\S+/security", reporting)
    assert blocked or (contact and "PLACEHOLDER" not in reporting)
