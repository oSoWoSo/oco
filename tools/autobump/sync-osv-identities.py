#!/usr/bin/env python3
"""Refresh reviewed GitHub tag identities from local package templates."""

import argparse
import json
from pathlib import Path
import re
import stat
import sys
import tempfile


GITHUB_REPO = re.compile(r"https://github\.com/[\w.-]+/[\w.-]+", re.ASCII | re.I)
ARCHIVE_PATH = "/archive/refs/tags/"
TAG = re.compile(r"[A-Za-z0-9_.+-]*\$\{version\}[A-Za-z0-9_.+-]*\.tar\.gz")
FIXED_TAG = re.compile(r"v?[0-9][A-Za-z0-9_.+-]*\.tar\.gz")
ASSIGNMENT = re.compile(
    r"(?:[ \t]*(?:#[^\n]*)?\n)*"
    r'[ \t]*([A-Za-z_][A-Za-z0-9_]*)(\+)?=(?:"((?:[^"`\\]|\\\n)*)"|\'([^\']*)\'|'
    r'([^\s"\'`\\#;&|()<>]*))(?:[ \t]+#[^\n]*)?[ \t]*(?:\n|$)'
)
LATER_DISTFILES = re.compile(r"(?<![\w$])distfiles\+?=")
RENAME = re.compile(r"[A-Za-z0-9_.+-]+")
ASSET_VAR = re.compile(r"\$\{(_[A-Za-z0-9_]+)\}")
OPTION_HELPER = re.compile(r"\$\(vopt_(?:if|bool)(?:[ \t]+[A-Za-z0-9_.+-]+){2,3}\)")
OPTION_FIELDS = {"configure_args", "hostmakedepends", "makedepends", "depends", "checkdepends"}


def source_preamble(text):
    """Read plain assignments only, stopping at the first shell statement."""
    values = {}
    offset = 0
    while match := ASSIGNMENT.match(text, offset):
        name, append, quoted, single, bare = match.groups()
        offset = match.end()
        if append:
            break
        value = (quoted.replace("\\\n", "") if quoted is not None
                 else single if single is not None else bare)
        if quoted is not None and "$(" in value:
            if name in OPTION_FIELDS and "$(" not in OPTION_HELPER.sub("", value):
                continue
            break
        if name == "distfiles":
            if single is None and not LATER_DISTFILES.search(text, offset):
                return values, value.split()
            break
        values[name] = value if name not in values else None
    return {}, []


def archive_tag(url, upstream, homepage):
    if url.startswith("${homepage}/") and homepage == upstream:
        url = upstream + url.removeprefix("${homepage}")
    owner_repo, _, tag = url.partition(ARCHIVE_PATH)
    if owner_repo.casefold() == upstream.casefold() and TAG.fullmatch(tag):
        return tag.removesuffix(".tar.gz").replace("${version}", "{version}")
    return None


def template_distfiles(root, package, entry):
    relative = f"srcpkgs/{package}/template"
    path = root / relative
    if entry.get("source_template") != relative or path.resolve() != path or not path.is_file():
        return None
    return source_preamble(path.read_text(encoding="utf-8"))[1]


def refreshed_package_source(root, package, entry):
    current = entry.get("source_url")
    if not isinstance(current, str):
        return None
    distfiles = template_distfiles(root, package, entry)
    if not distfiles:
        return None
    if current in " ".join(distfiles):
        return current
    if len(distfiles) != 1:
        return None
    url = distfiles[0].partition(">")[0]
    return url or None


def refreshed_source(root, package, entry):
    upstream = entry.get("repo", "").removesuffix(".git")
    if not GITHUB_REPO.fullmatch(upstream):
        return None
    relative = f"srcpkgs/{package}/template"
    path = root / relative
    if entry.get("source_template") != relative or path.resolve() != path or not path.is_file():
        return None
    values, distfiles = source_preamble(path.read_text(encoding="utf-8"))
    homepage = values.get("homepage")
    # The historical ${homepage} URL was reviewed against the stored repo.
    # Keep manual overrides whose tag differs from the old URL's tag pattern.
    old_tag = archive_tag(entry.get("source_url", ""), upstream, upstream)
    if old_tag is None or old_tag != entry.get("version_tag"):
        return None

    def asset_value(match):
        return values.get(match[1]) or match[0]

    candidates = []
    for word in distfiles:
        url, separator, rename = word.partition(">")
        if separator and not RENAME.fullmatch(ASSET_VAR.sub(asset_value, rename.replace("${version}", "0"))):
            return None
        if tag := archive_tag(url, upstream, homepage):
            candidates.append((url, tag))
        else:
            # Ignore a fixed-version GitHub archive only if it's another repo.
            asset = ASSET_VAR.sub(asset_value, url)
            asset_repo, _, asset_tag = asset.partition(ARCHIVE_PATH)
            if (not GITHUB_REPO.fullmatch(asset_repo) or not FIXED_TAG.fullmatch(asset_tag)
                    or asset_repo.casefold() == upstream.casefold()):
                return None
    return candidates[0] if len(candidates) == 1 else None


def refresh(root):
    mapping = root / "config/osv-identities.json"
    data = json.loads(mapping.read_text(encoding="utf-8"))
    updated = []
    for package, entry in data["packages"].items():
        if entry["type"] == "git":
            candidate = refreshed_source(root, package, entry)
            if candidate is None:
                print(f"OSV: {package}: cannot safely refresh reviewed Git identity", file=sys.stderr)
            elif candidate != (entry["source_url"], entry["version_tag"]):
                entry["source_url"], entry["version_tag"] = candidate
                updated.append(package)
        elif entry["type"] == "package":
            if "source_template" not in entry and "source_url" not in entry:
                continue
            candidate = refreshed_package_source(root, package, entry)
            if candidate is None:
                print(f"OSV: {package}: cannot safely refresh reviewed package evidence",
                      file=sys.stderr)
            elif candidate != entry["source_url"]:
                entry["source_url"] = candidate
                updated.append(package)

    if not updated:
        return
    with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=mapping.parent,
                                     delete=False) as output:
        temporary = Path(output.name)
        try:
            output.write(json.dumps(data, indent=2, ensure_ascii=False) + "\n")
            output.close()
            temporary.chmod(stat.S_IMODE(mapping.stat().st_mode))
            temporary.replace(mapping)
        finally:
            temporary.unlink(missing_ok=True)
    for package in updated:
        print(f"OSV: refreshed {package}")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("root", type=Path, help="OCO repository root")
    args = parser.parse_args()
    try:
        refresh(args.root.resolve())
    except (OSError, ValueError, KeyError, TypeError, AttributeError) as error:
        print(f"OSV: could not refresh identities: {error}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
