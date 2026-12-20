#!/usr/bin/env python3
"""List publication binaries the canonical branch no longer carries.

A build that started on an older commit can finish, and publish, after the
canonical branch moved on: its own checkout has no template for a package that
was added meanwhile, and still carries the template of one that was removed.
Publishing such a binary would resurrect the removed package or republish a
superseded version, so the writer filters its artifacts against the live tip
instead of trusting the build's source tree.

Each published archive records the template that produced it (``sourcepkg``)
and its ``version_revision`` in ``./props.plist``.

Usage:
    check-publish-sources.py --git-dir DIR --rev REV --packages DIR

Prints the absolute path of every archive that must not be published, one per
line. Exit status 0 (possibly empty output), 2 on usage errors, 1 when the
repository or an archive cannot be read.
"""

from __future__ import annotations

import argparse
import plistlib
import re
import subprocess
import sys
from pathlib import Path

PACKAGE = re.compile(r"[A-Za-z0-9][A-Za-z0-9+._-]*\Z")
ARCHIVE = re.compile(r"[A-Za-z0-9][A-Za-z0-9+._~-]*\.xbps\Z")


def fail(message: str) -> int:
    sys.stderr.write(f"error: {message}\n")
    return 1


def read_properties(archive: Path) -> dict:
    result = subprocess.run(
        ["tar", "-xOf", str(archive), "./props.plist"],
        check=False, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
    )
    if result.returncode != 0:
        raise ValueError(
            f"could not extract ./props.plist from {archive.name}: "
            f"{result.stderr.decode(errors='replace').strip()}"
        )
    try:
        properties = plistlib.loads(result.stdout)
    except (plistlib.InvalidFileException, ValueError) as error:
        raise ValueError(f"invalid ./props.plist in {archive.name}") from error
    if not isinstance(properties, dict):
        raise ValueError(f"invalid properties dictionary in {archive.name}")
    return properties


def template_text(git_dir: Path, rev: str, sourcepkg: str) -> str | None:
    """Template at ``rev``, or None only when git confirms it is absent.

    A failed read is never treated as a removal: acting on a git error would
    discard legitimate artifacts.
    """
    path = f"srcpkgs/{sourcepkg}/template"
    listed = subprocess.run(
        ["git", "-C", str(git_dir), "ls-tree", "--name-only", rev, "--", path],
        check=False, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
    )
    if listed.returncode != 0:
        raise ValueError(
            f"git ls-tree failed for {rev}: {listed.stderr.decode(errors='replace').strip()}"
        )
    if not listed.stdout.strip():
        return None
    shown = subprocess.run(
        ["git", "-C", str(git_dir), "show", f"{rev}:{path}"],
        check=False, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
    )
    if shown.returncode != 0:
        raise ValueError(
            f"cannot read {path} at {rev}: {shown.stderr.decode(errors='replace').strip()}"
        )
    return shown.stdout.decode(errors="replace")


def template_version(text: str) -> str:
    """Version_revision the template declares ("" when it is not literal)."""
    fields = {}
    for line in text.splitlines():
        key, sep, value = line.partition("=")
        if sep and key in {"version", "revision"}:
            fields[key] = value.strip().strip('"').strip("'")
    version = fields.get("version")
    if not version:
        return ""
    return f"{version}_{fields.get('revision') or '1'}"


def produces(text: str, pkgname: str, sourcepkg: str) -> bool:
    """True when the template still declares this binary package."""
    if pkgname == sourcepkg:
        return True
    return re.search(rf"(?<![\w+.-]){re.escape(pkgname)}_package\s*\(", text) is not None


def stale_archives(git_dir: Path, rev: str, packages: Path) -> list[Path]:
    stale = []
    for archive in sorted(packages.rglob("*.xbps")):
        if archive.is_symlink() or not archive.is_file():
            raise ValueError(f"unsafe archive path: {archive}")
        if not ARCHIVE.fullmatch(archive.name):
            raise ValueError(f"not an XBPS archive name: {archive.name}")
        properties = read_properties(archive)
        pkgname = properties.get("pkgname")
        built = properties.get("version")
        # xbps-src records the owning template in sourcepkg; hand-built archives
        # (and xbps-create fixtures) omit it, and xbps defaults it to pkgname.
        sourcepkg = properties.get("sourcepkg") or pkgname
        if not isinstance(pkgname, str) or not PACKAGE.fullmatch(pkgname):
            raise ValueError(f"missing or unsafe pkgname in {archive.name}")
        if not isinstance(sourcepkg, str) or not PACKAGE.fullmatch(sourcepkg):
            raise ValueError(f"missing or unsafe sourcepkg in {archive.name}")
        if not isinstance(built, str) or not built:
            raise ValueError(f"missing version in {archive.name}")
        text = template_text(git_dir, rev, sourcepkg)
        if text is None:
            sys.stderr.write(
                f"::notice::Dropping {archive.name}: {sourcepkg} has no template on the "
                "canonical branch\n"
            )
            stale.append(archive)
            continue
        if not produces(text, pkgname, sourcepkg):
            sys.stderr.write(
                f"::notice::Dropping {archive.name}: the canonical template no longer "
                f"builds {pkgname}\n"
            )
            stale.append(archive)
            continue
        expected = template_version(text)
        if expected and expected != built:
            sys.stderr.write(
                f"::notice::Dropping {archive.name}: {sourcepkg} is {expected} on the "
                "canonical branch\n"
            )
            stale.append(archive)
    return stale


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--git-dir", required=True, type=Path)
    parser.add_argument("--rev", required=True)
    parser.add_argument("--packages", required=True, type=Path)
    args = parser.parse_args()
    if not (args.git_dir / ".git").exists():
        return fail(f"{args.git_dir} is not a git checkout")
    if not args.packages.is_dir():
        return 0
    try:
        stale = stale_archives(args.git_dir, args.rev, args.packages)
    except ValueError as error:
        return fail(str(error))
    for archive in stale:
        print(archive.resolve())
    return 0


if __name__ == "__main__":
    sys.exit(main())
