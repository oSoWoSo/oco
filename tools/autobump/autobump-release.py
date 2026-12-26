#!/usr/bin/env python3
"""Validate autobump build artifacts, merge the tested PR, and stage binaries.

This script MUST run only from the trusted OCO checkout in a workflow_run job.
Never execute code extracted from a PR artifact.
"""
from __future__ import annotations

import argparse
import base64
import fnmatch
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import sys
from urllib.error import HTTPError
from urllib.request import Request, urlopen

ARCHES = {"x86_64", "x86_64-musl", "aarch64", "aarch64-musl"}
HOSTS = {"x86_64", "x86_64-musl", "aarch64", "aarch64-musl"}
HEX_SHA = re.compile(r"^[a-f0-9]{40}$")
PACKAGE_FILENAME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._+~-]*\.xbps$")
PACKAGE_NAME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9+._-]*$")
RESULT_VERSION = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._+~-]*$")


def require(ok: bool, message: str) -> None:
    if not ok:
        raise ValueError(message)


def read_json(path: Path):
    return json.loads(path.read_text(encoding="utf-8"))


def github_api(repo: str, endpoint: str, token: str, *, method: str = "GET", data=None):
    url = f"https://api.github.com/repos/{repo}/{endpoint}"
    raw_data = json.dumps(data).encode("utf-8") if data is not None else None
    request = Request(
        url,
        method=method,
        data=raw_data,
        headers={
            "Accept": "application/vnd.github+json",
            "Authorization": f"Bearer {token}",
            "X-GitHub-Api-Version": "2022-11-28",
            "User-Agent": "OCO-autobump-release",
            "Content-Type": "application/json",
        },
    )
    try:
        with urlopen(request, timeout=50) as response:
            return json.loads(response.read().decode("utf-8"))
    except HTTPError as error:
        detail = error.read().decode("utf-8", errors="replace")[:1000]
        raise ValueError(f"GitHub API HTTP {error.code} ({endpoint}): {detail}") from error


def hash_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as source:
        for block in iter(lambda: source.read(1024 * 1024), b""):
            digest.update(block)
    return digest.hexdigest()


def pack_association(repo_root: Path) -> dict[str, str]:
    """Map each real package to the pack that claims it, first match wins.

    Packs are configured in config/autobump-packs.tsv as `<pack>\t<glob>`.
    The association is read from the trusted checkout, not from the PR.
    """
    listing = repo_root / "config" / "autobump-packs.tsv"
    if not listing.is_file():
        return {}
    rules = []
    for line in listing.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        fields = line.split()
        if len(fields) == 2:
            rules.append((fields[0], fields[1]))
    association: dict[str, str] = {}
    srcpkgs = repo_root / "srcpkgs"
    if srcpkgs.is_dir():
        for entry in sorted(srcpkgs.iterdir()):
            if not entry.is_dir():
                continue
            for pack, pattern in rules:
                if entry.name not in association and fnmatch.fnmatchcase(entry.name, pattern):
                    association[entry.name] = pack
    return association


def branch_target_package(head_ref: str, known_packages: set[str]) -> str | None:
    """Return the package an autobump branch is named after, if any."""
    prefix = "autobump/"
    if not head_ref.startswith(prefix):
        return None
    rest = head_ref[len(prefix):]
    if rest in known_packages:
        return rest
    return None


def modified_patch_lines(item: dict) -> list[str]:
    filename = item["filename"]
    patch = item.get("patch")
    if item["status"] != "modified" or not isinstance(patch, str) or not patch.startswith("@@ "):
        raise ValueError(f"Missing or unsupported {filename} patch")

    # GitHub can omit or truncate patches. Check both change counts before
    # trusting the file-level exception, and inspect deletions as well as additions.
    changed = [line for line in patch.split("\n") if line.startswith(("+", "-"))]
    additions = sum(line.startswith("+") for line in changed)
    require(bool(changed) and additions == item.get("additions") and
            len(changed) - additions == item.get("deletions"),
            f"Incomplete {filename} patch")
    return changed


def check_gitignore_patch(item: dict, packages: set[str]) -> None:
    allowed = {f"+!/srcpkgs/{package}" for package in packages if PACKAGE_NAME.fullmatch(package)}
    refused = [line for line in modified_patch_lines(item) if line not in allowed]
    if refused:
        raise ValueError(".gitignore may only add literal entries for changed packages\n"
                         f"Refused .gitignore changes: {refused}")


def check_shlibs_patch(item: dict, packages: set[str], repo_root: Path | None) -> None:
    for line in modified_patch_lines(item):
        row = re.fullmatch(r"[A-Za-z0-9_][A-Za-z0-9._+~-]*[ \t]+"
                           r"([A-Za-z0-9][A-Za-z0-9._+-]*)-[0-9][A-Za-z0-9._+~]*_[0-9]+[ \t]*",
                           line[1:])
        if row is None:
            raise ValueError("Invalid shlibs_append mapping in patch")
        provider = row[1]
        if provider in packages:
            continue
        if repo_root is not None:
            alias = repo_root / "srcpkgs" / provider
            if alias.is_symlink() and str(alias.readlink()) in packages:
                continue
        raise ValueError(f"shlibs_append provider is not a changed package: {provider}")


def check_pr(pr: dict, files: list, *, repo: str, plan: dict, allow_merged: bool,
             repo_root: Path | None = None):
    number = int(plan["pr_number"])
    require(pr["number"] == number, "PR number mismatch")
    require(pr["base"]["ref"] == "OCO", "PR must target OCO")
    require(pr["head"]["repo"]["full_name"] == repo, "PR must come from this repository")
    require(pr["user"]["login"] in {"oSoWoSo-bot", "zen0bit", "zenobit"},
            "Only trusted autobump authors may auto-merge")
    head_ref = pr["head"]["ref"]
    require(head_ref.startswith("autobump/"), "PR head must start with autobump/")
    require(head_ref == plan["head_ref"], "PR source branch has changed")
    require(pr["head"]["sha"] == plan["head_sha"], "PR was updated after tested build")
    require(bool(HEX_SHA.fullmatch(plan["head_sha"])), "Invalid PR head SHA")

    merged = bool(pr["merged"])
    require(pr["state"] == "open" or (allow_merged and merged), "PR is closed without matching merge")
    if not merged:
        require(pr["base"]["sha"] == plan["base_sha"], "OCO advanced since PR build: rebuild required")

    require(pr["changed_files"] == len(files), "PR file list incomplete (pagination) or changed")
    paths = {item["filename"] for item in files}
    template_paths = sorted(path for path in paths if re.fullmatch(r"srcpkgs/[^/]+/template", path))
    if not template_paths:
        raise ValueError("Autobump PR must modify at least one package template\n"
                         f"Changed files: {sorted(paths)}")
    packages = [path.split("/")[1] for path in template_paths]
    require(len(set(packages)) == len(packages), "Duplicate package template in PR file list")
    packs = pack_association(repo_root) if repo_root is not None else {}
    named_pack = branch_target_package(head_ref, set(packs.values()))
    if named_pack is not None:
        # A pack bump may also raise revisions of consumers outside the pack.
        target_matches = any(packs.get(package) == named_pack for package in packages)
    else:
        # Older branches are named after a package, which need not be updated
        # itself if another member of its pack was updated instead.
        target = branch_target_package(head_ref, set(packages) | packs.keys())
        target_pack = packs.get(target) if target is not None else None
        target_matches = target in packages or (
            target_pack is not None and any(packs.get(package) == target_pack for package in packages)
        )
    if not target_matches:
        raise ValueError("Autobump branch target is not among the changed packages\n"
                         f"Branch: {head_ref!r}; changed packages: {packages}")

    metadata = {".gitignore", "README.md", "config/autobump-dependencies.tsv", "shlibs_append"}

    def allowed_change(path: str) -> bool:
        return path in metadata or any(
            path.startswith(f"srcpkgs/{package}/") for package in packages)

    def patch_owner(path: str) -> str | None:
        match = re.fullmatch(r"srcpkgs/([^/]+)/patches/[^/]+\.(?:diff|patch)", path)
        return match[1] if match else None

    def allowed_status(item: dict) -> bool:
        status = item["status"]
        if status in {"added", "modified"}:
            return True
        owner = patch_owner(item["filename"])
        if owner not in packages:
            return False
        # GitHub can report a patch replacement as a rename. Check both paths.
        return status == "removed" or (
            status == "renamed" and patch_owner(item.get("previous_filename") or "") == owner)

    refused_paths = sorted(path for path in paths if not allowed_change(path))
    if refused_paths:
        raise ValueError(f"Unexpected modified files in autobump PR: {refused_paths}")
    refused_statuses = sorted((item["filename"], item["status"]) for item in files
                              if not allowed_status(item))
    if refused_statuses:
        raise ValueError(f"Unexpected deleted/renamed files: {refused_statuses}")
    planned, changed = set(plan["packages"].split()), set(packages)
    if planned != changed:
        raise ValueError("Build plan does not match the changed packages\n"
                         f"Changed but not in the build plan: {sorted(changed - planned)}\n"
                         f"In the build plan but not changed: {sorted(planned - changed)}")
    removed = plan.get("removed", "").split()
    if removed:
        raise ValueError(f"Autobump PR unexpectedly removes packages: {sorted(removed)}")
    for item in files:
        if item["filename"] == ".gitignore":
            check_gitignore_patch(item, changed)
        elif item["filename"] == "shlibs_append":
            check_shlibs_patch(item, changed, repo_root)
    return packages


def template_version(repo: str, package: str, head_sha: str, token: str) -> str:
    path = f"srcpkgs/{package}/template"
    response = github_api(repo, f"contents/{path}?ref={head_sha}", token)
    require(response.get("type") == "file" and response.get("path") == path,
            "Could not verify autobump template at tested PR head")
    require(response.get("encoding") == "base64" and isinstance(response.get("content"), str),
            "GitHub returned an unexpected autobump template representation")
    try:
        encoded = "".join(response["content"].split())
        content = base64.b64decode(encoded, validate=True).decode("utf-8")
    except (ValueError, UnicodeDecodeError) as error:
        raise ValueError("Could not decode autobump template at tested PR head") from error

    # Match build-packages.sh: grep '^version=' | head -n1 | cut -d= -f2- |
    # tr -d '"' | tr -d ' '.
    version_line = next((line for line in content.splitlines() if line.startswith("version=")), None)
    require(version_line is not None, "Autobump template has no literal version= assignment")
    version = version_line.split("=", 1)[1].replace('"', "").replace(" ", "")
    require(bool(RESULT_VERSION.fullmatch(version)), "Autobump template has an unsafe version value")
    return version


def check_run(event: dict, plan: dict, repo: str):
    run = event["workflow_run"]
    require(run["event"] == "pull_request", "Source workflow was not a pull_request run")
    require(run["conclusion"] == "success", "Source workflow was not successful")
    require(run["head_branch"] == plan["head_ref"], "Source workflow branch mismatch")
    require(run["head_repository"]["full_name"] == repo, "Source run from another repository")
    require(int(run["id"]) == int(plan["run_id"]), "Artifact from another workflow run")
    require(repo == event["repository"]["full_name"], "Event repository mismatch")
    prs = run.get("pull_requests") or []
    require(any(int(item["number"]) == int(plan["pr_number"]) for item in prs),
            "Source run not associated with this PR")
    for item in prs:
        if int(item["number"]) == int(plan["pr_number"]):
            sha = (item.get("head") or {}).get("sha")
            if sha:
                require(sha == plan["head_sha"], "Run PR head SHA mismatches build manifest")
    require(bool(HEX_SHA.fullmatch(plan["base_sha"])), "Invalid PR base SHA")


def package_arch_patterns(templates: Path, package: str) -> list[str]:
    """Return the architectures a template is built for.

    A package with an `archs=` restriction is skipped by the build on the
    other architectures, so its build result says "skip" there. The
    patterns are read from the trusted checkout, which holds the same
    `archs=` the build used.
    """
    template = templates / package / "template"
    if not template.is_file():
        return []
    for line in template.read_text(encoding="utf-8", errors="replace").splitlines():
        if line.startswith("archs="):
            value = line.split("=", 1)[1].strip().strip('"').strip("'")
            return value.split()
    return []


def arch_matches(patterns: list[str], target: str) -> bool:
    """Return whether a package is built for an architecture.

    Mirrors pkg_arch_ok() in lib/pkg-helpers.sh: a pattern prefixed with
    "~" excludes the architecture, and a list that only excludes leaves
    every other architecture in.
    """
    if not patterns:
        return True
    last = ""
    for pattern in patterns:
        last = pattern
        excluded = pattern.startswith("~")
        candidate = pattern[1:] if excluded else pattern
        if fnmatch.fnmatchcase(target, candidate):
            return not excluded
    return last.startswith("~")


def stage(artifacts: Path, staging: Path, plan: dict, expected_versions: dict[str, str],
          templates: Path):
    require(bool(expected_versions), "No changed package versions supplied")
    for package, version in expected_versions.items():
        require(bool(PACKAGE_NAME.fullmatch(package)), "Invalid changed package")
        require(bool(RESULT_VERSION.fullmatch(version)), f"Invalid expected version for {package}")
    matrix = plan["matrix"]
    configs = matrix["config"]
    require(isinstance(configs, list) and bool(configs), "Empty build matrix")
    require(len(configs) <= 16, "Unexpected matrix size")
    expected = set()
    for cfg in configs:
        arch, host = cfg["arch"], cfg["host"]
        require(arch in ARCHES and host in HOSTS, "Unexpected build architecture or host")
        expected.add(f"autobump-bin-{arch}-{host}")
    require(len(expected) == len(configs), "Duplicate matrix arch/host combinations")
    require((artifacts / "autobump-release-plan").is_dir(), "Missing trusted build plan artifact")
    actual = {p.name for p in artifacts.iterdir() if p.is_dir()}
    require(actual == expected | {"autobump-release-plan"},
            f"Unexpected/missing artifacts: expected {sorted(expected)}, found {sorted(actual)}")

    staging.mkdir(parents=True, exist_ok=True)
    paths_by_arch = {}
    results_by_arch = {}
    package_versions: dict[str, dict[str, str]] = {package: {} for package in expected_versions}
    package_skipped: dict[str, set[str]] = {package: set() for package in expected_versions}
    count = 0
    for artifact_name in sorted(expected):
        folder = artifacts / artifact_name
        require(not folder.is_symlink(), "Artifact directory is a symlink")
        manifest_path = folder / "manifest.json"
        require(manifest_path.is_file() and not manifest_path.is_symlink(), "Missing binary manifest")
        entry = read_json(manifest_path)
        arch, host = entry["arch"], entry["host"]
        require(artifact_name == f"autobump-bin-{arch}-{host}", "Binary manifest architecture mismatch")
        require(isinstance(entry["files"], list) and bool(entry["files"]), "Empty binary artifact")
        binaries = folder / "packages"
        require(binaries.is_dir() and not binaries.is_symlink(), "Missing packages subdirectory")
        expected_files = set()
        for spec in entry["files"]:
            name, digest = spec["name"], spec["sha256"]
            require(bool(PACKAGE_FILENAME.fullmatch(name)), f"Unexpected package filename: {name}")
            require(name.endswith(f".{arch}.xbps"), f"Wrong package arch for {name}")
            require(bool(re.fullmatch(r"[a-f0-9]{64}", digest)), "Invalid package checksum")
            require(name not in expected_files, "Duplicate filename in manifest")
            expected_files.add(name)
            source = binaries / name
            require(source.is_file() and not source.is_symlink(), f"Missing/unsafe XBPS file: {name}")
            require(hash_file(source) == digest, f"SHA256 mismatch: {name}")
            target_dir = staging / arch
            target_dir.mkdir(parents=True, exist_ok=True)
            destination = target_dir / name
            if destination.exists():
                require(paths_by_arch[(arch, name)] == digest,
                        f"Different builds produced conflicting {arch}/{name}")
            else:
                shutil.copyfile(source, destination)
                require(hash_file(destination) == digest, "Staging checksum mismatch")
                paths_by_arch[(arch, name)] = digest
                count += 1
        actual_files = {p.name for p in binaries.iterdir() if p.is_file() and not p.is_symlink()}
        require(actual_files == expected_files, "Extra/unexpected files inside artifact")
        results = folder / "results.tsv"
        require(results.is_file() and not results.is_symlink(), "Missing build result file")
        expected_digest = entry.get("results_sha256", "")
        require(bool(re.fullmatch(r"[a-f0-9]{64}", expected_digest)), "Invalid result checksum")
        require(hash_file(results) == expected_digest, "Result checksum mismatch")
        source_rows: dict[str, str] = {}
        skipped_here: set[str] = set()
        validated_rows = []
        source_ok_rows = set()
        for line in results.read_text(encoding="utf-8").splitlines():
            fields = line.split("\t")
            require(len(fields) in (3, 4) and fields[2] in ("ok", "fail", "skip"),
                    "Malformed build result row")
            require(all("\n" not in field and "\r" not in field for field in fields),
                    "Invalid build result characters")
            package_name, version, status = fields[:3]
            require(bool(PACKAGE_NAME.fullmatch(package_name)), "Invalid package in build result row")
            require(bool(RESULT_VERSION.fullmatch(version)), "Invalid version in build result row")
            if len(fields) == 3:
                validated_rows.append(line)
                if status == "ok":
                    source_ok_rows.add((package_name, version))
            else:
                sourcepkg = fields[3]
                require(bool(PACKAGE_NAME.fullmatch(sourcepkg)),
                        "Invalid source template in binary result row")
                validated_rows.append(line)
                continue
            if package_name not in expected_versions:
                continue
            require(package_name not in source_rows,
                    f"Duplicate autobump source result for {package_name}")
            if status == "skip":
                # The package is not built for this architecture. That is
                # only allowed when the template itself says so.
                patterns = package_arch_patterns(templates, package_name)
                require(bool(patterns) and not arch_matches(patterns, arch),
                        f"Autobump package {package_name} was skipped on {arch} but is built for it")
                package_skipped[package_name].add(artifact_name)
                skipped_here.add(package_name)
                continue
            require(status == "ok", f"Autobump package {package_name} build status is {status}")
            require(version == expected_versions[package_name],
                    f"Autobump package {package_name} reported {version}, "
                    f"expected {expected_versions[package_name]}")
            source_rows[package_name] = version
        for line in validated_rows:
            fields = line.split("\t")
            if len(fields) == 4:
                require((fields[3], fields[1]) in source_ok_rows,
                        f"Binary result {fields[0]} lacks a matching successful source result")
        missing = set(expected_versions) - set(source_rows) - skipped_here
        require(not missing,
                f"Missing autobump source results for {artifact_name}: {sorted(missing)}")
        for package, version in source_rows.items():
            package_versions[package][artifact_name] = version
        results_by_arch.setdefault(arch, []).extend(validated_rows)
        require({p.name for p in folder.iterdir()} == {"packages", "manifest.json", "results.tsv"},
                "Unexpected content inside binary artifact")
    require(count > 0, "No new binaries were staged")
    for package, versions in package_versions.items():
        covered = set(versions) | package_skipped[package]
        missing = expected - covered
        require(not missing,
                f"Missing {package} source result for matrix builds: {sorted(missing)}")
        require(bool(versions), f"{package} was not built for any architecture")
        distinct = set(versions.values())
        require(distinct == {expected_versions[package]},
                f"Conflicting {package} versions across matrix builds: {sorted(distinct)}")
    for arch, rows in results_by_arch.items():
        target = staging / "results" / f"build-results-{arch}"
        target.mkdir(parents=True, exist_ok=True)
        (target / "results.tsv").write_text("\n".join(sorted(rows)) + "\n", encoding="utf-8")
    return count


def api_token():
    token = os.environ.get("GH_TOKEN", "")
    require(bool(token), "GH_TOKEN missing")
    return token


def prepare(args, event, plan):
    repo = args.repo
    check_run(event, plan, repo)
    pr_number = int(plan["pr_number"])
    token = api_token()
    pr = github_api(repo, f"pulls/{pr_number}", token)
    files = github_api(repo, f"pulls/{pr_number}/files?per_page=100", token)
    packages = check_pr(pr, files, repo=repo, plan=plan, allow_merged=True,
                        repo_root=args.templates.parent)
    expected_versions = {
        package: template_version(repo, package, plan["head_sha"], token)
        for package in packages
    }
    count = stage(args.artifacts, args.staging, plan, expected_versions, args.templates)
    info = dict(plan)
    info["changed_packages"] = packages
    info["versions"] = expected_versions
    (args.staging / "release-info.json").write_text(
        json.dumps(info, sort_keys=True, indent=2) + "\n", encoding="utf-8"
    )
    print(f"Validated PR #{pr_number}, head {plan['head_sha']}, {count} XBPS binaries")


def merge_commit_message(info: dict) -> tuple[str, str]:
    packages = info["changed_packages"]
    versions = info["versions"]
    title = f"{packages[0]} {versions[packages[0]]}"
    if len(packages) > 1:
        title += f" + {len(packages) - 1} more"
    body = (
        f"Packages: {', '.join(packages)}\n"
        f"OCO-Autobump-Run: {info['run_id']}\n"
        f"OCO-Autobump-Head: {info['head_sha']}"
    )
    return title, body


def merge(args, info):
    repo = args.repo
    token = api_token()
    number = int(info["pr_number"])
    pr = github_api(repo, f"pulls/{number}", token)
    files = github_api(repo, f"pulls/{number}/files?per_page=100", token)
    check_pr(pr, files, repo=repo, plan=info, allow_merged=True,
             repo_root=args.templates.parent)

    if pr["merged"]:
        sha = pr["merge_commit_sha"]
        require(bool(HEX_SHA.fullmatch(sha or "")), "Merged PR missing commit SHA")
        commit = github_api(repo, f"commits/{sha}", token)
        msg = commit["commit"]["message"]
        require(f"OCO-Autobump-Run: {info['run_id']}" in msg and
                f"OCO-Autobump-Head: {info['head_sha']}" in msg,
                "Merged PR is not associated with this build run")
        print(f"PR #{number} already merged as {sha}; retrying publication")
    else:
        title, body = merge_commit_message(info)
        result = github_api(repo, f"pulls/{number}/merge", token, method="PUT", data={
            "sha": info["head_sha"],
            "merge_method": "squash",
            "commit_title": title,
            "commit_message": body,
        })
        require(result.get("merged") is True, "GitHub did not merge the PR")
        sha = result["sha"]
        print(f"Merged PR #{number} as {sha}")

    require(bool(HEX_SHA.fullmatch(sha)), "Invalid resulting merge commit SHA")
    output = os.environ.get("GITHUB_OUTPUT")
    require(bool(output), "GITHUB_OUTPUT missing")
    with open(output, "a", encoding="utf-8") as stream:
        stream.write(f"merge_sha={sha}\n")


def write_refusal_summary(error: Exception, plan) -> None:
    summary = os.environ.get("GITHUB_STEP_SUMMARY")
    if not summary:
        return
    packages = plan.get("packages") if isinstance(plan, dict) else None
    with open(summary, "a", encoding="utf-8", errors="backslashreplace") as stream:
        stream.write("\n### Autobump release refused\n\n")
        if isinstance(packages, str) and packages.strip():
            stream.write("Packages in the release plan:\n\n")
            stream.write(f"    {', '.join(sorted(set(packages.split())))}\n\n")
        stream.write("Reason:\n\n")
        # Render untrusted file names and API messages as literal Markdown text.
        stream.writelines(f"    {line}\n" for line in str(error).splitlines())


def main():
    p = argparse.ArgumentParser()
    p.add_argument("operation", choices=["prepare", "merge"])
    p.add_argument("--event", required=True, type=Path)
    p.add_argument("--artifacts", type=Path)
    p.add_argument("--staging", required=True, type=Path)
    p.add_argument("--repo", required=True)
    p.add_argument(
        "--templates",
        type=Path,
        default=Path(__file__).resolve().parents[2] / "srcpkgs",
        help="trusted srcpkgs directory; used to read the per-package archs= restriction",
    )
    args = p.parse_args()
    plan = None
    try:
        require(bool(re.fullmatch(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+", args.repo)), "Invalid repo")
        if args.operation == "prepare":
            require(args.artifacts is not None, "--artifacts is required for prepare")
            event = read_json(args.event)
            plan_path = args.artifacts / "autobump-release-plan" / "release.json"
            require(plan_path.is_file(), "Missing release.json in plan artifact")
            plan = read_json(plan_path)
            prepare(args, event, plan)
        else:
            plan = read_json(args.staging / "release-info.json")
            merge(args, plan)
    except (KeyError, ValueError, TypeError, OSError) as error:
        try:
            write_refusal_summary(error, plan)
        except OSError as summary_error:
            print(f"warning: could not write step summary: {summary_error}", file=sys.stderr)
        sys.exit(f"error: {error}")


if __name__ == "__main__":
    main()
