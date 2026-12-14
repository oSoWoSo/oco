#!/usr/bin/env python3
"""Focused tests for the non-blocking OSV autobump advisory check."""

import importlib.util
import json
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
from urllib.error import URLError

ROOT = Path(__file__).resolve().parents[1]
SPEC = importlib.util.spec_from_file_location(
    "osv_advisory", ROOT / "tools/autobump/osv-advisory.py"
)
osv = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(osv)


class Response:
    def __init__(self, value):
        self.payload = json.dumps(value).encode()

    def __enter__(self):
        return self

    def __exit__(self, *_args):
        return None

    def read(self):
        return self.payload


def mapping_file(value):
    temp = tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", delete=False)
    json.dump(value, temp)
    temp.close()
    return Path(temp.name)


def test_findings_and_query_identity():
    path = mapping_file({"packages": {"demo": {
        "type": "package", "ecosystem": "PyPI", "name": "demo-project"
    }}})
    captured = []

    def opener(request, timeout):
        captured.append((json.loads(request.data), timeout))
        return Response({"vulns": [{"id": "OSV-2", "aliases": ["CVE-2"], "summary": "bad *thing*"}]})

    report = osv.check(path, "demo", "2.0", opener)
    assert captured == [({"package": {"ecosystem": "PyPI", "name": "demo-project"}, "version": "2.0"}, 15)]
    assert r"OSV\-2" in report and r"CVE\-2" in report
    assert r"bad \*thing\*" in report
    path.unlink()


def test_all_upstream_omits_version_and_marks_scope():
    path = mapping_file({"packages": {"demo": {
        "type": "package", "ecosystem": "PyPI", "name": "demo-project"
    }}})
    captured = []

    def opener(request, timeout):
        captured.append(json.loads(request.data))
        return Response({"vulns": []})

    report = osv.check(path, "demo", "2.0", opener, all_upstream=True)
    assert captured == [{"package": {"ecosystem": "PyPI", "name": "demo-project"}}]
    assert "all upstream advisories" in report
    assert "displayed bumped version is contextual only" in report
    assert "No OSV advisories" in report
    path.unlink()


def test_affected_ranges_and_withdrawn_are_rendered():
    report = osv.make_report("demo", "2.0", "findings", [{
        "id": "OSV-1", "summary": "issue", "withdrawn": "2024-01-02T00:00:00Z",
        "affected": [{
            # The exhaustive version list must not be dumped into the report;
            # only the compact range boundaries survive.
            "versions": ["1.0", "1.1"] + [f"1.0.{i}" for i in range(500)],
            "ranges": [{"type": "SEMVER", "events": [
                {"introduced": "0"}, {"fixed": "1.2.0"}
            ]}],
        }],
    }], all_upstream=True)
    assert r"**WITHDRAWN**" in report
    assert "1.0, 1.1" not in report
    assert "1.0.499" not in report
    assert r"SEMVER: introduced 0; fixed 1\.2\.0" in report
    assert "currently open" not in report


def test_advisory_ids_link_to_osv_records():
    report = osv.make_report("demo", "2.0", "findings", [
        {"id": "GHSA-1234-5678-9abc", "aliases": ["CVE-2024-0001"],
         "summary": "fixed issue",
         "affected": [{"ranges": [{"type": "SEMVER", "events": [
             {"introduced": "0"}, {"fixed": "1.2.0"}]}]}]},
    ], all_upstream=True)
    assert "[GHSA\\-1234\\-5678\\-9abc](https://osv.dev/vulnerability/GHSA-1234-5678-9abc)" in report
    assert "[CVE\\-2024\\-0001](https://osv.dev/vulnerability/CVE-2024-0001)" in report
    assert r"fixed 1\.2\.0" in report


def test_report_is_capped_at_max_chars():
    findings = [{"id": f"OSV-2024-{i:04d}", "summary": "x" * 200,
                 "affected": [{"ranges": [{"type": "SEMVER", "events": [
                     {"introduced": "0"}, {"fixed": f"1.{i}.0"}]}]}]}
                for i in range(60)]
    report = osv.make_report("demo", "1.0", "findings", findings, all_upstream=True,
                             max_chars=1000)
    assert len(report) <= 1000 + 400  # only the truncation note may push past the cap
    assert "Report truncated" in report
    assert "via the record links above" in report


def test_fixed_and_open_advisories_are_highlighted():
    report = osv.make_report("demo", "2.0", "findings", [
        {
            "id": "CVE-2024-0001",
            "summary": "fixed issue",
            "affected": [{"ranges": [{"events": [{"introduced": "0"}, {"fixed": "1.2.0"}]}]}],
        },
        {
            "id": "CVE-2024-0002",
            "summary": "unfixed issue",
            "affected": [{"ranges": [{"events": [{"introduced": "0"}]}]}],
        },
    ], all_upstream=True)
    assert "- 🟢 **FIXED** — **[CVE\\-2024\\-0001](https://osv.dev/vulnerability/CVE-2024-0001)**" in report
    assert "- 🔴 **OPEN** — **[CVE\\-2024\\-0002](https://osv.dev/vulnerability/CVE-2024-0002)**" in report

def test_pagination_finds_later_page_and_sends_token():
    path = mapping_file({"packages": {"demo": {
        "type": "package", "ecosystem": "PyPI", "name": "demo"
    }}})
    captured = []
    pages = iter([
        {"vulns": [], "next_page_token": "page-2"},
        {"vulns": [{"id": "OSV-LATER", "summary": "later finding"}]},
    ])

    def opener(request, timeout):
        captured.append(json.loads(request.data))
        return Response(next(pages))

    report = osv.check(path, "demo", "1.0", opener)
    assert len(captured) == 2
    assert "page_token" not in captured[0]
    assert captured[1] == {
        "package": {"ecosystem": "PyPI", "name": "demo"},
        "version": "1.0",
        "page_token": "page-2",
    }
    assert r"OSV\-LATER" in report
    assert "later finding" in report
    path.unlink()


def test_pagination_rejects_malformed_and_repeated_tokens():
    path = mapping_file({"packages": {"demo": {
        "type": "package", "ecosystem": "PyPI", "name": "demo"
    }}})
    malformed = osv.check(
        path, "demo", "1.0",
        lambda *_a, **_k: Response({"vulns": [], "next_page_token": 42}),
    )
    assert "**ERROR:**" in malformed

    pages = iter([
        {"vulns": [], "next_page_token": "repeat"},
        {"vulns": [], "next_page_token": "repeat"},
    ])
    requests = []

    def repeated_token_opener(request, timeout):
        requests.append(request)
        return Response(next(pages))

    repeated = osv.check(path, "demo", "1.0", repeated_token_opener)
    assert len(requests) == 2
    assert "**ERROR:**" in repeated
    assert "No matching" not in repeated
    path.unlink()


def test_no_matches_and_unmapped_are_distinct():
    path = mapping_file({"packages": {"demo": {
        "type": "package", "ecosystem": "PyPI", "name": "demo"
    }}})
    report = osv.check(path, "demo", "1.0", lambda *_a, **_k: Response({"vulns": []}))
    assert "No matching OSV advisories" in report
    assert "not a clean bill" not in report
    unmapped = osv.check(path, "unknown", "1.0")
    assert "No OSV identity is configured" in unmapped
    assert "not** a clean bill of health" in unmapped
    path.unlink()


def test_git_identity_uses_only_reviewed_tag_template():
    path = mapping_file({"packages": {"demo": {
        "type": "git", "repo": "https://example.invalid/demo.git",
        "version_tag": "release-{version}-stable"
    }}})
    query = osv.load_identity(path, "demo", "3.4")
    assert query == {
        "package": {"ecosystem": "GIT", "name": "https://example.invalid/demo.git"},
        "version": "release-3.4-stable",
    }
    path.unlink()

    invalid = mapping_file({"packages": {"demo": {
        "type": "git", "repo": "https://example.invalid/demo.git", "version_tag": "v{version}-{guess}"
    }}})
    try:
        osv.load_identity(invalid, "demo", "3.4")
    except ValueError as exc:
        assert "no other braces" in str(exc)
    else:
        raise AssertionError("unreviewed tag template accepted")
    invalid.unlink()


def test_api_error_is_reported_not_clean():
    path = mapping_file({"packages": {"demo": {
        "type": "package", "ecosystem": "PyPI", "name": "demo"
    }}})

    def failed(*_args, **_kwargs):
        raise URLError("service unavailable")

    report = osv.check(path, "demo", "1.0", failed)
    assert "**ERROR:**" in report
    assert "service unavailable" in report
    assert "No matching" not in report
    path.unlink()


def test_report_escapes_untrusted_fields():
    report = osv.make_report("pkg<script>", "1.0", "findings", [{
        "id": "<OSV-1>", "summary": "x](/evil) & `code`"
    }])
    assert "&lt;script&gt;" in report
    assert r"&lt;OSV\-1&gt;" in report
    assert r"\]\(/evil\)" in report
    assert r"\`code\`" in report


def test_repository_mappings_have_template_evidence_and_valid_identity_schema():
    mapping_path = ROOT / "config/osv-identities.json"
    data = json.loads(mapping_path.read_text(encoding="utf-8"))
    packages = data["packages"]
    counts = {kind: sum(entry.get("type") == kind for entry in packages.values())
              for kind in ("git", "package")}
    # Minimum inventory floors are not a claim that every package maps safely.
    # Resolve package dirs explicitly: globbing */template follows symlinked dirs.
    srcpkgs = ROOT / "srcpkgs"
    real_template_count = sum(
        1 for path in srcpkgs.iterdir()
        if path.is_dir() and not path.is_symlink()
        and (path / "template").is_file() and not (path / "template").is_symlink()
    )
    real_mappings = 0
    for package, entry in packages.items():
        package_dir = srcpkgs / package
        assert not package_dir.is_symlink(), (package, "mapping targets symlink alias")
        template = ROOT / entry["source_template"]
        assert not template.parent.is_symlink(), (package, "template parent is symlink")
        assert not template.is_symlink(), (package, "template is symlink")
        real_mappings += 1

    assert counts["git"] >= 100
    assert counts["package"] >= 4
    assert real_template_count >= 227
    assert real_mappings == len(packages) == 162
    assert real_mappings >= 150
    assert real_template_count >= real_mappings

    for package, entry in packages.items():
        template = ROOT / entry["source_template"]
        assert template.is_file(), (package, entry["source_template"])
        text = template.read_text(encoding="utf-8")
        distfiles = []
        lines = text.splitlines()
        for index, line in enumerate(lines):
            if not line.startswith("distfiles="):
                continue
            expression = line[len("distfiles="):]
            while expression.rstrip().endswith("\\") and index + 1 < len(lines):
                index += 1
                expression += lines[index].rstrip().removesuffix("\\")
            distfiles.append(expression)
        assert distfiles, (package, "template has no distfiles assignment")
        assert entry["source_url"] in " ".join(distfiles), (package, entry["source_url"])

        # The same loader used by the advisory helper is the mapping schema
        # validator; provenance keys must not alter the identity it produces.
        query = osv.load_identity(mapping_path, package, "1.2.3")
        assert query["package"]["ecosystem"] == ("GIT" if entry["type"] == "git"
                                                   else entry["ecosystem"])
        assert query["package"]["name"] == (entry["repo"] if entry["type"] == "git"
                                               else entry["name"])
        assert query["version"] == (entry["version_tag"].replace("{version}", "1.2.3")
                                    if entry["type"] == "git" else "1.2.3")


def test_ocoman_update_refreshes_reviewed_git_tags():
    with tempfile.TemporaryDirectory() as workdir:
        repo = Path(workdir)
        shutil.copy2(ROOT / "ocoman", repo / "ocoman")
        (repo / "lib").symlink_to(ROOT / "lib", target_is_directory=True)
        (repo / "tools").symlink_to(ROOT / "tools", target_is_directory=True)
        (repo / ".gitignore").write_text("# Start of templates list\n")
        subprocess.run(["git", "init", "-q"], cwd=repo, check=True)

        def template(name, text):
            path = repo / "srcpkgs" / name / "template"
            path.parent.mkdir(parents=True)
            path.write_text(text)
            return f"srcpkgs/{name}/template"

        mapping = repo / "config/osv-identities.json"
        mapping.parent.mkdir()
        upstream = "https://github.com/15r10nk/inline-snapshot"
        old_url = upstream + "/archive/refs/tags/${version}.tar.gz"
        new_url = upstream + "/archive/refs/tags/v${version}.tar.gz"
        name = "python3-inline-snapshot"
        paths = {
            name: template(name, 'version=0.38.0\nconfigure_args="--flag \\\n --other-flag $(vopt_bool qt ENABLE_QT)"\n'
                           'depends="$(vopt_if qt qt6-base)"\n'
                           f'distfiles="{new_url}" # formerly distfiles="{old_url}"\n'),
            "mirror": template("mirror", f'distfiles="{new_url.replace("15r10nk/", "other/")}"\n'),
            "ambiguous": template("ambiguous", f'distfiles="{new_url} {old_url}"\n'),
            "mixed-case": template("mixed-case", f'distfiles="{new_url} '
                                   'https://github.com/15R10NK/Inline-Snapshot/archive/refs/tags/1.0.tar.gz"\n'),
            "moving-asset": template("moving-asset", f'distfiles="{new_url} '
                                     'https://github.com/other/assets/archive/refs/heads/main.tar.gz"\n'),
            "dynamic": template("dynamic", f'distfiles="{new_url}"\n  distfiles+=" $extra"\n'),
            "quoted-comment": template("quoted-comment", f'distfiles="{new_url}\n'
                                      '# https://other.example/extra.tar.gz\n"\n'),
            "dynamic-rename": template("dynamic-rename", f'_extra=" {old_url}"\n'
                                       f'distfiles="{new_url}>src.tar.gz${{_extra}}"\n'),
            "conditional": template("conditional", f'if false; then\ndistfiles="{new_url}"\nfi\n'),
            "late-homepage": template("late-homepage", 'distfiles="${homepage}/archive/refs/tags/v${version}.tar.gz"\n'
                                      f'homepage="{upstream}"\n'),
            "dynamic-mirror": template("dynamic-mirror", f'distfiles="{new_url} https://other.example/$version.tar.gz"\n'),
            "dynamic-normalization": template("dynamic-normalization", f'distfiles="{new_url} https://other.example/'
                                               '${version//./-}.tar.gz"\n'),
            "manual": template("manual", f'distfiles="{new_url}"\n'),
            "changed-homepage": template("changed-homepage", 'homepage="https://project.example"\n'
                                        f'distfiles="{new_url}"\n'),
            "homepage": template("homepage", f'homepage="{upstream}"\n'
                                 '_assetver=1\n'
                                 'distfiles="${homepage}/archive/refs/tags/v${version}.tar.gz>name.tar.gz\n'
                                 ' https://github.com/other/assets/archive/refs/tags/${_assetver}.tar.gz"\n'),
        }
        template("unmapped", f'distfiles="{new_url}"\n')
        pypi_url = "${PYPI_SITE}/l/l/linkify_it_py/linkify_it_py-${version}.tar.gz"
        pypi_moved = template("pypi-moved", f'distfiles="{new_url}"\n')
        pypi_renamed = template("pypi-renamed", f'distfiles="{new_url}>src.tar.gz"\n')
        pypi_ambiguous = template("pypi-ambiguous", f'distfiles="{new_url} {old_url}"\n')
        pypi_dynamic = template("pypi-dynamic", f'distfiles="{new_url}"\n  distfiles+=" $extra"\n')
        entries = {
            package: {"type": "git", "repo": upstream + ".git", "version_tag": "{version}",
                      "source_template": path, "source_url": old_url}
            for package, path in paths.items()
        }
        entries["manual"]["version_tag"] = "release-{version}"
        entries["changed-homepage"]["source_url"] = "${homepage}/archive/refs/tags/${version}.tar.gz"
        entries["pypi"] = {"type": "package", "ecosystem": "PyPI", "name": "reviewed-only"}
        entries["pypi-moved"] = {"type": "package", "ecosystem": "PyPI",
                                 "name": "linkify-it-py", "source_template": pypi_moved,
                                 "source_url": pypi_url}
        entries["pypi-renamed"] = {"type": "package", "ecosystem": "PyPI",
                                   "name": "demo-renamed", "source_template": pypi_renamed,
                                   "source_url": pypi_url}
        entries["pypi-ambiguous"] = {"type": "package", "ecosystem": "PyPI",
                                     "name": "demo-ambiguous", "source_template": pypi_ambiguous,
                                     "source_url": pypi_url}
        entries["pypi-dynamic"] = {"type": "package", "ecosystem": "npm",
                                   "name": "demo-dynamic", "source_template": pypi_dynamic,
                                   "source_url": pypi_url}
        mapping.write_text(json.dumps({"packages": entries}, indent=2) + "\n")

        def update():
            return subprocess.run(["./ocoman", "-u"], cwd=repo, text=True,
                                  capture_output=True, check=True,
                                  env={**os.environ, "TMPDIR": workdir})

        result = update()
        assert osv.load_identity(mapping, name, "0.38.0")["version"] == "v0.38.0"
        for package in (name, "changed-homepage"):
            entries[package].update(source_url=new_url, version_tag="v{version}")
        for package in ("pypi-moved", "pypi-renamed"):
            entries[package]["source_url"] = new_url
        entries["homepage"].update(source_url="${homepage}/archive/refs/tags/v${version}.tar.gz",
                                   version_tag="v{version}")
        assert json.loads(mapping.read_text())["packages"] == entries
        for skipped in ("mirror", "ambiguous", "dynamic", "manual", "conditional", "mixed-case",
                        "moving-asset", "late-homepage", "dynamic-mirror", "dynamic-normalization",
                        "quoted-comment", "dynamic-rename", "pypi-ambiguous", "pypi-dynamic"):
            assert skipped in result.stderr, result.stderr
        content = mapping.read_bytes()
        timestamp = mapping.stat().st_mtime_ns
        update()
        assert mapping.read_bytes() == content
        assert mapping.stat().st_mtime_ns == timestamp


if __name__ == "__main__":
    for test in [test_findings_and_query_identity,
                 test_all_upstream_omits_version_and_marks_scope,
                 test_affected_ranges_and_withdrawn_are_rendered,
                 test_advisory_ids_link_to_osv_records,
                 test_report_is_capped_at_max_chars,
                 test_fixed_and_open_advisories_are_highlighted,
                 test_pagination_finds_later_page_and_sends_token,
                 test_pagination_rejects_malformed_and_repeated_tokens,
                 test_no_matches_and_unmapped_are_distinct,
                 test_git_identity_uses_only_reviewed_tag_template,
                 test_api_error_is_reported_not_clean, test_report_escapes_untrusted_fields,
                 test_repository_mappings_have_template_evidence_and_valid_identity_schema,
                 test_ocoman_update_refreshes_reviewed_git_tags]:
        test()
    print("OSV advisory tests passed")
