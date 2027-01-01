#!/usr/bin/env python3
"""Contract tests for the Surfer publication artifact validator."""

import importlib.util
import json
import os
from pathlib import Path
import plistlib
import subprocess
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location("surfer_publish", ROOT / "tools/repository/surfer-publish.py")
validator = importlib.util.module_from_spec(spec)
spec.loader.exec_module(validator)


class PublicationRequestTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.manifest = {
            "schema_version": 1,
            "destination": "production",
            "source_sha": "a" * 40,
            "source_run_id": "12345",
            "package_arches": ["x86_64"],
            "result_arches": ["x86_64"],
            "purge_packages": ["gone"],
            "update_arch_pages": True,
            "update_feed": True,
            "update_main_index": False,
        }
        (self.root / "packages/x86_64").mkdir(parents=True)
        (self.root / "packages/x86_64/pkg-1.0_1.x86_64.xbps").write_bytes(b"binary")
        (self.root / "results").mkdir()
        (self.root / "results/x86_64.tsv").write_text("pkg\t1.0_1\tok\n")
        (self.root / "purge-packages.txt").write_text("gone\n")
        self.write_manifest()

    def tearDown(self):
        self.temp.cleanup()

    def write_manifest(self):
        (self.root / "manifest.json").write_text(json.dumps(self.manifest))

    def invalid(self, destination="production"):
        with self.assertRaises(validator.RequestError):
            validator.validate(self.root, destination)


    def test_all_supplied_packages_are_accepted(self):
        for name in (
            "hyprland-protocols-0.8.0_2.x86_64.xbps",
            "package-1.0~rc1_2.x86_64.xbps",
        ):
            (self.root / "packages/x86_64" / name).write_bytes(b"binary")

        self.assertEqual(validator.validate(self.root, "production"), self.manifest)

    def test_valid_production_and_testing(self):
        self.assertEqual(validator.validate(self.root, "production"), self.manifest)
        self.manifest["destination"] = "testing"
        self.write_manifest()
        self.assertEqual(validator.validate(self.root, "testing"), self.manifest)

    def test_destination_mismatch(self):
        self.invalid("testing")

    def test_malformed_sha_and_run_id(self):
        for key, value in (("source_sha", "bad"), ("source_run_id", "12x")):
            with self.subTest(key=key):
                self.manifest[key] = value
                self.write_manifest()
                self.invalid()
                self.manifest[key] = "a" * 40 if key == "source_sha" else "12345"

    def test_unknown_manifest_fields_are_rejected(self):
        self.manifest["extra"] = True
        self.write_manifest()
        self.invalid()

    def test_unsafe_purge_names_and_duplicate_or_unsupported_arches(self):
        self.manifest["purge_packages"] = ["../escape"]
        self.write_manifest()
        self.invalid()
        self.manifest["purge_packages"] = ["gone"]
        self.manifest["package_arches"] = ["x86_64", "x86_64"]
        self.write_manifest()
        self.invalid()
        self.manifest["package_arches"] = ["unknown"]
        self.write_manifest()
        self.invalid()

    def test_missing_declared_package_and_results_payloads(self):
        (self.root / "packages/x86_64/pkg-1.0_1.x86_64.xbps").unlink()
        self.invalid()
        (self.root / "packages/x86_64/pkg-1.0_1.x86_64.xbps").write_bytes(b"binary")
        (self.root / "results/x86_64.tsv").unlink()
        self.invalid()

    def test_undeclared_extra_and_traversal_payloads_are_rejected(self):
        (self.root / "stray").write_text("extra")
        self.invalid()
        (self.root / "stray").unlink()
        (self.root / "packages/x86_64/../escape.xbps").write_text("bad")
        self.invalid()

    def test_feed_without_results_is_rejected(self):
        self.manifest["result_arches"] = []
        self.write_manifest()
        self.invalid()

    def test_symlink_payload_is_rejected(self):
        (self.root / "link").symlink_to(self.root / "manifest.json")
        self.invalid()


class PublicationCreationTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name) / "surfer-publication"

    def create(self, **kwargs):
        return validator.create(self.root, "production", "a" * 40, "123", **kwargs)

    def script(self, name, **env):
        result = subprocess.run(["bash", str(ROOT / ".github/scripts" / name)],
                                cwd=ROOT, env=dict(os.environ, RUNNER_TEMP=self.temp.name, **env),
                                capture_output=True, text=True)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        return json.loads((self.root / "manifest.json").read_text())

    def test_metadata_only_and_automatic_cleanup(self):
        manifest = self.create(update_main_index=True)
        self.assertTrue(manifest["update_main_index"])
        self.assertEqual(manifest["package_arches"], [])
        manifest = self.create()
        self.assertFalse(manifest["update_main_index"])

    def test_payloads_are_discovered_and_validated(self):
        packages = self.root / "packages/x86_64"
        packages.mkdir(parents=True)
        (packages / "fixture-1_1.x86_64.xbps").write_bytes(b"binary")
        results = self.root / "results"
        results.mkdir()
        (results / "x86_64.tsv").write_text("fixture\t1\tok\n")
        manifest = self.create(update_feed=True, update_arch_pages=True)
        self.assertEqual(manifest["package_arches"], ["x86_64"])
        self.assertEqual(manifest["result_arches"], ["x86_64"])
        self.assertEqual(validator.validate(self.root, "production"), manifest)

    def test_invalid_requests_fail_at_creation(self):
        for kwargs in ({"purge_packages": ["../escape"]}, {"update_feed": True}):
            with self.subTest(kwargs=kwargs), self.assertRaises(validator.RequestError):
                self.create(**kwargs)

    def test_purge_list_is_updated_and_cleared(self):
        self.create(purge_packages=["one", "two"])
        self.assertEqual((self.root / "purge-packages.txt").read_text(), "one\ntwo\n")
        self.create()
        self.assertFalse((self.root / "purge-packages.txt").exists())

    def test_cleanup_accepts_empty_production_prefix_and_empty_package_list(self):
        manifest = self.script("cleanup-request.sh", PREFIX="", SHA="a" * 40,
                               RUN_ID="123", PACKAGES="")
        self.assertEqual(manifest["destination"], "production")
        self.assertEqual(manifest["purge_packages"], [])

    def test_removal_only_build_does_not_request_a_feed_update(self):
        manifest = self.script("build-publication.sh", DESTINATION="production",
                               SOURCE_SHA="a" * 40, SOURCE_RUN_ID="123", REMOVED="old")
        self.assertFalse(manifest["update_feed"])
        self.assertTrue(manifest["update_arch_pages"])
        self.assertEqual(manifest["purge_packages"], ["old"])

    def test_build_packages_and_results_are_assembled_for_testing(self):
        incoming = Path(self.temp.name) / "incoming"
        packages = incoming / "build-packages-x86_64"
        packages.mkdir(parents=True)
        (packages / "fixture-1_1.x86_64.xbps").write_bytes(b"binary")
        results = incoming / "build-results-x86_64"
        results.mkdir()
        (results / "results.tsv").write_text("fixture\t1\tok\n")
        manifest = self.script("build-publication.sh", DESTINATION="testing",
                               SOURCE_SHA="a" * 40, SOURCE_RUN_ID="123", REMOVED="")
        self.assertEqual(manifest["package_arches"], ["x86_64"])
        self.assertTrue(manifest["update_feed"])
        self.assertTrue(manifest["update_main_index"])
        self.assertEqual(validator.validate(self.root, "testing"), manifest)


class PublicationPruningTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.remote = self.root / "remote"
        self.source = self.root / "extra"
        self.git("init", "-q", "-b", "OCO", str(self.remote), cwd=self.root)
        self.commit_template("zalos")
        self.git("branch", "testing")
        self.git("clone", "-q", "--depth=1", self.remote.as_uri(), str(self.source))
        # Stub signing and capture the policy passed to each ocoman invocation.
        (self.source / "lib").mkdir()
        (self.source / "lib/oco-key.sh").write_text("oco_key_write() { :; }\nxbps-rindex() { :; }\n")
        writer = self.source / "ocoman"
        writer.write_text('#!/usr/bin/env bash\necho "$ARCH:${SURF_SKIP_PRUNE:-}:$SURF_PURGE_PACKAGES" >> ../calls\n')
        writer.chmod(0o755)
        # The writer runs from the CI-scripts checkout, like $GITHUB_WORKSPACE.
        tool = self.root / "tools/build/check-publish-sources.py"
        tool.parent.mkdir(parents=True)
        tool.write_bytes((ROOT / "tools/build/check-publish-sources.py").read_bytes())

    def git(self, *args, cwd=None):
        return subprocess.check_output(["git", *args], cwd=cwd or self.remote, text=True).strip()

    def commit_template(self, name):
        template = self.remote / "srcpkgs" / name / "template"
        template.parent.mkdir(parents=True)
        template.touch()
        self.git("add", "srcpkgs")
        self.git("-c", "user.name=Test", "-c", "user.email=test@example.org", "commit", "-qm", name)

    def publish(self, **overrides):
        env = dict(PATH=os.environ["PATH"], GITHUB_WORKSPACE=str(self.root), RUNNER_TEMP=str(self.root),
                   DESTINATION="production", ARCHES="aarch64", SKIP_PRUNE="false")
        env.update(overrides)
        return subprocess.run(["bash", str(ROOT / ".github/scripts/write-surfer-publish.sh")],
                              cwd=self.root, env=env, text=True, capture_output=True)

    def test_slow_build_still_publishes_without_pruning_newer_packages(self):
        self.commit_template("xdg-desktop-portal-noctalia")
        result = self.publish(ARCHES="aarch64 x86_64")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual((self.root / "calls").read_text().splitlines(), ["aarch64:1:", "x86_64:1:"])
        self.assertFalse((self.source / "srcpkgs/xdg-desktop-portal-noctalia").exists())

    def test_current_production_cleanup_still_prunes_all_arches(self):
        result = self.publish(ARCHES="", AUTO_DETECT_PURGE="true")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual((self.root / "calls").read_text().splitlines(), [
            "x86_64::", "x86_64-musl::", "aarch64::", "aarch64-musl::",
        ])

    def test_sparse_testing_publication_never_prunes_or_requires_a_fetch(self):
        self.git("branch", "-D", "testing")
        result = self.publish(DESTINATION="testing", SKIP_PRUNE="true")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual((self.root / "calls").read_text(), "aarch64:1:\n")

    def test_sparse_automatic_purge_protects_the_destination_templates(self):
        self.git("checkout", "-q", "testing")
        self.commit_template("still-on-testing")
        result = self.publish(DESTINATION="testing", SKIP_PRUNE="true", ARCHES="",
                              PURGES="gone still-on-testing", VALIDATE_PURGES="true")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual((self.root / "calls").read_text().splitlines(), [
            "x86_64:1:gone", "x86_64-musl:1:gone", "aarch64:1:gone", "aarch64-musl:1:gone",
        ])

    def test_sparse_automatic_purge_fails_closed_when_destination_is_unavailable(self):
        self.git("branch", "-D", "testing")
        result = self.publish(DESTINATION="testing", SKIP_PRUNE="true", ARCHES="",
                              PURGES="gone", VALIDATE_PURGES="true")
        self.assertNotEqual(result.returncode, 0)
        self.assertFalse((self.root / "calls").exists())

    def test_sparse_manual_purge_keeps_the_explicit_package_list(self):
        self.git("branch", "-D", "testing")
        result = self.publish(DESTINATION="testing", SKIP_PRUNE="true", ARCHES="", PURGES="zalos")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual((self.root / "calls").read_text().splitlines(), [
            "x86_64:1:zalos", "x86_64-musl:1:zalos", "aarch64:1:zalos", "aarch64-musl:1:zalos",
        ])

    def test_current_testing_source_prunes_independently_of_production(self):
        self.commit_template("new-production-package")
        result = self.publish(DESTINATION="testing")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual((self.root / "calls").read_text(), "aarch64::\n")

    def test_stale_removal_only_purges_names_still_missing_at_tip(self):
        self.commit_template("restored")
        result = self.publish(ARCHES="", PURGES="gone restored")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual((self.root / "calls").read_text().splitlines(), [
            "x86_64:1:gone", "x86_64-musl:1:gone", "aarch64:1:gone", "aarch64-musl:1:gone",
        ])

    def test_missing_canonical_ref_stops_before_writing(self):
        self.git("branch", "-D", "testing")
        result = self.publish(DESTINATION="testing")
        self.assertNotEqual(result.returncode, 0)
        self.assertFalse((self.root / "calls").exists())

    def test_stale_automatic_cleanup_requires_a_fresh_request(self):
        self.commit_template("new-package")
        result = self.publish(ARCHES="", AUTO_DETECT_PURGE="true")
        self.assertNotEqual(result.returncode, 0)
        self.assertFalse((self.root / "calls").exists())

    def make_archive(self, pkgname, version, sourcepkg, arch="aarch64"):
        """Write a real XBPS archive whose props.plist names its template."""
        folder = self.root / "publication/packages" / arch
        folder.mkdir(parents=True, exist_ok=True)
        archive = folder / f"{pkgname}-{version}.{arch}.xbps"
        properties = {
            "pkgname": pkgname, "sourcepkg": sourcepkg,
            "pkgver": f"{pkgname}-{version}", "version": version,
            "architecture": arch,
        }
        with tempfile.TemporaryDirectory() as tmp:
            Path(tmp, "props.plist").write_bytes(plistlib.dumps(properties, fmt=plistlib.FMT_XML))
            subprocess.run(["tar", "--zstd", "-cf", str(archive), "-C", tmp, "./props.plist"],
                           check=True, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)
        return archive

    def published(self):
        return sorted(p.name for p in (self.root / "publication/packages/aarch64").glob("*.xbps"))

    def test_stale_binary_of_a_removed_package_is_not_published(self):
        # Built while the template existed; the canonical branch then dropped it.
        self.commit_template("removed-package")
        self.make_archive("removed-package", "1.0_1", "removed-package")
        self.git("rm", "-q", "-r", "srcpkgs/removed-package")
        self.git("-c", "user.name=Test", "-c", "user.email=test@example.org", "commit", "-qm", "drop")
        result = self.publish()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.published(), [])
        self.assertIn("no template", result.stdout + result.stderr)

    def test_stale_binary_of_a_superseded_version_is_not_published(self):
        self.make_archive("zalos", "1.5.2_1", "zalos")
        (self.remote / "srcpkgs/zalos/template").write_text("pkgname=zalos\nversion=1.5.3\nrevision=1\n")
        self.git("add", "srcpkgs")
        self.git("-c", "user.name=Test", "-c", "user.email=test@example.org", "commit", "-qm", "zalos 1.5.3")
        result = self.publish()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.published(), [])

    def test_subpackage_missing_from_the_canonical_template_is_not_published(self):
        # The source stays at the same version; only the subpackage disappears.
        (self.remote / "srcpkgs/zalos/template").write_text("pkgname=zalos\nversion=1.5.3\nrevision=1\n")
        self.git("add", "srcpkgs")
        self.git("-c", "user.name=Test", "-c", "user.email=test@example.org", "commit", "-qm", "zalos 1.5.3")
        self.make_archive("zalos-devel", "1.5.3_1", "zalos")
        result = self.publish()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.published(), [])
        self.assertIn("no longer builds zalos-devel", result.stdout + result.stderr)

    def test_subpackage_still_declared_by_the_template_is_published(self):
        (self.remote / "srcpkgs/zalos/template").write_text(
            "pkgname=zalos\nversion=1.5.3\nrevision=1\n\n"
            "zalos-devel_package() {\n\tdepends=\"${sourcepkg}>=${version}_${revision}\"\n}\n"
        )
        self.git("add", "srcpkgs")
        self.git("-c", "user.name=Test", "-c", "user.email=test@example.org", "commit", "-qm", "track devel")
        self.make_archive("zalos-devel", "1.5.3_1", "zalos")
        result = self.publish()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.published(), ["zalos-devel-1.5.3_1.aarch64.xbps"])

    def test_binary_matching_the_canonical_template_is_published(self):
        self.make_archive("zalos", "1.5.3_1", "zalos")
        (self.remote / "srcpkgs/zalos/template").write_text("pkgname=zalos\nversion=1.5.3\nrevision=1\n")
        self.git("add", "srcpkgs")
        self.git("-c", "user.name=Test", "-c", "user.email=test@example.org", "commit", "-qm", "zalos 1.5.3")
        result = self.publish()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.published(), ["zalos-1.5.3_1.aarch64.xbps"])



class MetadataPublicationTests(unittest.TestCase):
    def git(self, *args, cwd=None):
        return subprocess.check_output(
            ["git", *args], cwd=cwd or self.repo, text=True, stderr=subprocess.STDOUT
        ).strip()

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.repo = self.root / "request"
        self.repo.mkdir()
        tool = self.repo / "tools/repository/surfer-publish.py"
        tool.parent.mkdir(parents=True)
        tool.write_bytes((ROOT / "tools/repository/surfer-publish.py").read_bytes())
        (self.repo / ".gitignore").write_text("# Start of templates list\n!/srcpkgs/old\n")
        self.git("init", "-q")
        self.git("config", "user.name", "Test")
        self.git("config", "user.email", "test@example.org")
        self.git("add", ".")
        self.git("commit", "-qm", "source")
        self.source_sha = self.git("rev-parse", "HEAD")
        self.remote = self.root / "remote.git"
        self.git("clone", "--bare", str(self.repo), str(self.remote))

    def request(self, *, dirty, output_file=True):
        if dirty:
            (self.repo / ".gitignore").write_text("# Start of templates list\n")
        env = dict(os.environ, RUNNER_TEMP=str(self.root), RUN_ID="123")
        env.pop("GITHUB_OUTPUT", None)
        if output_file:
            env["GITHUB_OUTPUT"] = str(self.root / "outputs")
        result = subprocess.run(
            ["bash", str(ROOT / ".github/scripts/update-metadata.sh")],
            cwd=self.repo, env=env, text=True, capture_output=True,
        )
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        manifest = json.loads((self.root / "surfer-publication/manifest.json").read_text())
        # The independent publication job must be able to fetch the manifest's
        # source from the remote, not just find it in the request job's objects.
        checkout = self.root / "publish"
        checkout.mkdir()
        self.git("init", "-q", cwd=checkout)
        fetched = subprocess.run(
            ["git", "fetch", "--depth=1", str(self.remote), manifest["source_sha"]],
            cwd=checkout, text=True, capture_output=True,
        )
        self.assertEqual(fetched.returncode, 0, fetched.stdout + fetched.stderr)
        self.assertEqual(manifest["source_sha"], self.source_sha)
        self.assertEqual(self.git("rev-parse", "HEAD"), self.source_sha)
        self.assertEqual(manifest["source_run_id"], "123")
        self.assertTrue(manifest["update_main_index"])
        self.assertEqual(manifest["package_arches"], [])
        self.assertEqual(self.git("diff", "--cached", "--name-only"), "")
        if output_file:
            self.assertEqual((self.root / "outputs").read_text(), f"source_sha={self.source_sha}\n")
        else:
            self.assertIn(f"source_sha={self.source_sha}\n", result.stdout)

    def test_dirty_generated_metadata_keeps_a_fetchable_source(self):
        self.request(dirty=True)
        self.assertEqual(
            (self.repo / ".gitignore").read_text(), "# Start of templates list\n"
        )

    def test_clean_metadata_keeps_a_fetchable_source_without_output_file(self):
        self.request(dirty=False, output_file=False)


def _strip_yaml_comment(line):
    quote = None
    i = 0
    while i < len(line):
        ch = line[i]
        if quote:
            if quote == '"' and ch == "\\":
                i += 2
                continue
            if ch == quote:
                if quote == "'" and i + 1 < len(line) and line[i + 1] == "'":
                    i += 2
                    continue
                quote = None
        elif ch in "'\"":
            quote = ch
        elif ch == "#" and (i == 0 or line[i - 1].isspace()):
            return line[:i].rstrip()
        i += 1
    return line.rstrip()


def _split_yaml_entry(content):
    quote = None
    i = 0
    while i < len(content):
        if content.startswith("${{", i):
            end = content.find("}}", i + 3)
            if end == -1:
                raise ValueError(f"unterminated expression: {content}")
            i = end + 2
            continue
        ch = content[i]
        if quote:
            if quote == '"' and ch == "\\":
                i += 2
                continue
            if ch == quote:
                if quote == "'" and i + 1 < len(content) and content[i + 1] == "'":
                    i += 2
                    continue
                quote = None
        elif ch in "'\"":
            quote = ch
        elif ch == ":" and (i + 1 == len(content) or content[i + 1].isspace()):
            return content[:i].strip(), content[i + 1:].strip()
        i += 1
    return None


def _yaml_scalar(text):
    if text == "true":
        return True
    if text == "false":
        return False
    if text in ("null", "~"):
        return None
    if text.isdigit() or (text.startswith("-") and text[1:].isdigit()):
        return int(text)
    if len(text) >= 2 and text[0] == text[-1] == "'":
        return text[1:-1].replace("''", "'")
    if len(text) >= 2 and text[0] == text[-1] == '"':
        try:
            return json.loads(text)
        except json.JSONDecodeError:
            return text[1:-1]
    return text


def parse_yaml_subset(text):
    """Parse the block-style YAML subset used by the publication workflow."""
    tokens = []
    for lineno, raw in enumerate(text.splitlines(), 1):
        leading = raw[:len(raw) - len(raw.lstrip(" \t"))]
        if "\t" in leading:
            raise ValueError(f"tab indentation at line {lineno}")
        stripped = raw.lstrip(" ")
        if not stripped or stripped.startswith("#"):
            continue
        content = _strip_yaml_comment(stripped)
        if not content:
            continue
        tokens.append((len(leading), content))

    def parse_block(index, indent):
        line = tokens[index][1]
        if line == "-" or line.startswith("- "):
            return parse_sequence(index, indent)
        return parse_mapping(index, indent)

    def parse_mapping(index, indent):
        mapping = {}
        while index < len(tokens):
            line_indent, content = tokens[index]
            if line_indent < indent:
                break
            if line_indent > indent:
                raise ValueError(f"unexpected indentation before {content!r}")
            if content == "-" or content.startswith("- "):
                break
            entry = _split_yaml_entry(content)
            if entry is None:
                raise ValueError(f"expected mapping entry: {content!r}")
            key, value_text = entry
            if key in mapping:
                raise ValueError(f"duplicate key: {key}")
            index += 1
            if value_text == "":
                if index < len(tokens) and tokens[index][0] > indent:
                    value, index = parse_block(index, tokens[index][0])
                else:
                    value = None
            elif value_text in ("|", "|-", "|+", ">", ">-", ">+"):
                raise ValueError("block scalars are not supported")
            else:
                value = _yaml_scalar(value_text)
            mapping[key] = value
        return mapping, index

    def parse_sequence(index, indent):
        items = []
        while index < len(tokens):
            line_indent, content = tokens[index]
            if line_indent < indent:
                break
            if line_indent > indent:
                raise ValueError(f"unexpected indentation before {content!r}")
            if content != "-" and not content.startswith("- "):
                break
            rest = content[1:].strip()
            index += 1
            if not rest:
                if index < len(tokens) and tokens[index][0] > indent:
                    item, index = parse_block(index, tokens[index][0])
                else:
                    item = None
                items.append(item)
                continue
            entry = _split_yaml_entry(rest)
            if entry is None:
                items.append(_yaml_scalar(rest))
                continue
            key, value_text = entry
            item = {}
            if value_text == "":
                if index < len(tokens) and tokens[index][0] > indent + 2:
                    item[key], index = parse_block(index, tokens[index][0])
                else:
                    item[key] = None
            elif value_text in ("|", "|-", "|+", ">", ">-", ">+"):
                raise ValueError("block scalars are not supported")
            else:
                item[key] = _yaml_scalar(value_text)
            continuation_indent = indent + 2
            if (index < len(tokens) and tokens[index][0] == continuation_indent
                    and tokens[index][1] != "-"
                    and not tokens[index][1].startswith("- ")):
                continuation, index = parse_mapping(index, continuation_indent)
                for extra_key, extra_value in continuation.items():
                    if extra_key in item:
                        raise ValueError(f"duplicate key: {extra_key}")
                    item[extra_key] = extra_value
            items.append(item)
        return items, index

    if not tokens:
        return {}
    result, end = parse_block(0, tokens[0][0])
    if end != len(tokens):
        raise ValueError(f"unparsed YAML starting at {tokens[end][1]!r}")
    return result


def evaluate_github_expression(expression, destination, variables):
    """Evaluate the small boolean/selection expression used by the workflow."""
    text = expression.strip()
    if not (text.startswith("${{") and text.endswith("}}")):
        raise ValueError(f"not a GitHub expression: {expression!r}")
    body = text[3:-2].strip()
    position = 0

    def skip_space():
        nonlocal position
        while position < len(body) and body[position].isspace():
            position += 1

    def consume(token):
        nonlocal position
        skip_space()
        if body.startswith(token, position):
            position += len(token)
            return True
        return False

    def truthy(value):
        return value not in (False, None, 0, "")

    def parse_or():
        nonlocal position
        left = parse_and()
        while consume("||"):
            right = parse_and()
            left = left if truthy(left) else right
        return left

    def parse_and():
        nonlocal position
        left = parse_equality()
        while consume("&&"):
            right = parse_equality()
            left = right if truthy(left) else left
        return left

    def parse_equality():
        nonlocal position
        left = parse_primary()
        if consume("=="):
            right = parse_primary()
            return left == right
        return left

    def parse_primary():
        nonlocal position
        skip_space()
        if position >= len(body):
            raise ValueError("unexpected end of expression")
        ch = body[position]
        if ch == "(":
            position += 1
            value = parse_or()
            if not consume(")"):
                raise ValueError("missing closing parenthesis")
            return value
        if ch in "'\"":
            quote = ch
            position += 1
            value = []
            while position < len(body):
                ch = body[position]
                if ch == quote:
                    if quote == "'" and position + 1 < len(body) and body[position + 1] == "'":
                        value.append("'")
                        position += 2
                        continue
                    position += 1
                    return "".join(value)
                if quote == '"' and ch == "\\" and position + 1 < len(body):
                    value.append(body[position + 1])
                    position += 2
                    continue
                value.append(ch)
                position += 1
            raise ValueError("unterminated string literal")
        start = position
        while position < len(body) and (body[position].isalnum() or body[position] in "._"):
            position += 1
        if start == position:
            raise ValueError(f"unexpected character in expression: {body[position]!r}")
        name = body[start:position]
        if name == "true":
            return True
        if name == "false":
            return False
        if name == "null":
            return None
        if name == "inputs.destination":
            return destination
        if name.startswith("vars."):
            return variables.get(name[len("vars."):], "")
        raise ValueError(f"unsupported expression reference: {name}")

    result = parse_or()
    skip_space()
    if position != len(body):
        raise ValueError(f"trailing expression content: {body[position:]!r}")
    return result


class WorkflowTransportContractTests(unittest.TestCase):
    """The writer workflow scopes transport overrides to package publication."""

    @classmethod
    def setUpClass(cls):
        cls.path = ROOT / ".github/workflows/write-surfer.yml"
        cls.text = cls.path.read_text()
        cls.workflow = parse_yaml_subset(cls.text)
        cls.job = cls.workflow["jobs"]["publish"]
        cls.steps = cls.job["steps"]

    def step_running(self, script):
        matches = [step for step in self.steps
                   if step.get("run") == f"bash .github/scripts/{script}"]
        self.assertEqual(len(matches), 1, f"expected one step running {script}")
        return matches[0]

    def package_env(self):
        step = self.step_running("write-surfer-publish.sh")
        env = step.get("env", {})
        self.assertIn("SURF_PACKAGE_TRANSPORT", env,
                      "package/purge step must carry the destination-scoped override")
        return env

    def resolve(self, destination, **variables):
        expression = self.package_env()["SURF_PACKAGE_TRANSPORT"]
        return evaluate_github_expression(expression, destination, variables)

    def test_package_step_maps_each_destination_to_its_own_variable(self):
        self.assertEqual(self.resolve("testing", OCO_TESTING_PACKAGE_TRANSPORT="surfer"), "surfer")
        self.assertEqual(self.resolve("production", OCO_PRODUCTION_PACKAGE_TRANSPORT="surfer"), "surfer")
        self.assertEqual(
            self.resolve("testing", OCO_TESTING_PACKAGE_TRANSPORT="surfer",
                         OCO_PRODUCTION_PACKAGE_TRANSPORT="webdav"), "surfer")
        self.assertEqual(
            self.resolve("production", OCO_TESTING_PACKAGE_TRANSPORT="webdav",
                         OCO_PRODUCTION_PACKAGE_TRANSPORT="surfer"), "surfer")

    def test_empty_or_unset_variables_fall_through_to_ocoman_webdav_default(self):
        self.assertEqual(self.resolve("testing"), "")
        self.assertEqual(self.resolve("production"), "")
        self.assertEqual(self.resolve("testing", OCO_TESTING_PACKAGE_TRANSPORT=""), "")
        self.assertEqual(self.resolve("production", OCO_PRODUCTION_PACKAGE_TRANSPORT=""), "")
        self.assertEqual(self.resolve("testing", OCO_PRODUCTION_PACKAGE_TRANSPORT="surfer"), "")
        self.assertEqual(self.resolve("production", OCO_TESTING_PACKAGE_TRANSPORT="surfer"), "")
        self.assertIn('SURF_PACKAGE_TRANSPORT="${SURF_PACKAGE_TRANSPORT:-webdav}"',
                      (ROOT / "ocoman").read_text())

    def test_transport_override_is_only_on_the_package_and_purge_step(self):
        package_step = self.step_running("write-surfer-publish.sh")
        package_env = self.package_env()
        self.assertEqual(package_step["name"], "Publish package and purge operations")
        self.assertEqual(package_env["DESTINATION"], "${{ inputs.destination }}")
        for step in self.steps:
            if step is package_step:
                continue
            self.assertNotIn("SURF_PACKAGE_TRANSPORT", step.get("env", {}),
                             f"unexpected transport override on step {step.get('name')!r}")
        for script in ("write-surfer-main-index.sh", "write-surfer-arch-pages.sh",
                       "write-surfer-feed.sh"):
            self.assertNotIn("SURF_PACKAGE_TRANSPORT",
                             self.step_running(script).get("env", {}))
        self.assertNotIn("SURF_PACKAGE_TRANSPORT", self.workflow.get("env", {}))
        self.assertNotIn("SURF_PACKAGE_TRANSPORT", self.job.get("env", {}))
        self.assertEqual(self.text.count("SURF_PACKAGE_TRANSPORT"), 1)
        self.assertEqual(self.text.count("OCO_TESTING_PACKAGE_TRANSPORT"), 1)
        self.assertEqual(self.text.count("OCO_PRODUCTION_PACKAGE_TRANSPORT"), 1)

    def test_transport_override_contains_no_credentials(self):
        expression = self.package_env()["SURF_PACKAGE_TRANSPORT"]
        self.assertIn("vars.OCO_TESTING_PACKAGE_TRANSPORT", expression)
        self.assertIn("vars.OCO_PRODUCTION_PACKAGE_TRANSPORT", expression)
        self.assertNotIn("secrets.", expression)
        self.assertNotIn("SURFER_TOKEN", expression)
        self.assertNotIn("SURFER_USER", expression)
        self.assertNotIn("PRIV_KEY", expression)

    def test_per_destination_concurrency_queue_never_cancels(self):
        concurrency = self.job["concurrency"]
        self.assertEqual(concurrency["group"], "surfer-write-${{ inputs.destination }}")
        self.assertIs(concurrency["cancel-in-progress"], False)
        self.assertEqual(concurrency["queue"], "max")

    def test_testing_rebase_configures_a_committer_identity(self):
        sync = (ROOT / ".github/workflows/sync-testing.yml").read_text()
        name = 'git -C oco config user.name "github-actions[bot]"'
        email = 'git -C oco config user.email "41898282+github-actions[bot]@users.noreply.github.com"'
        rebase = 'git -C oco rebase origin/OCO'
        self.assertIn(name, sync)
        self.assertIn(email, sync)
        self.assertLess(sync.index(name), sync.index(rebase))
        self.assertLess(sync.index(email), sync.index(rebase))


if __name__ == "__main__":
    unittest.main()
