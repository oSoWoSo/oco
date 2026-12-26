#!/usr/bin/env python3
"""Regression tests for the autobump release validation of batch pull requests."""

import hashlib
import importlib.util
import io
import json
import os
from pathlib import Path
import runpy
import shutil
import sys
import tempfile
import unittest
from unittest.mock import patch


ROOT = Path(__file__).resolve().parents[1]
SCRIPT = str(ROOT / "tools/autobump/autobump-release.py")
SPEC = importlib.util.spec_from_file_location("autobump_release", SCRIPT)
release = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(release)


def sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


class ArchTests(unittest.TestCase):
    """A skipped architecture is only allowed when the template says so."""

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.templates = self.tmp / "srcpkgs"
        self.templates.mkdir(parents=True)

    def write(self, name: str, body: str) -> None:
        directory = self.templates / name
        directory.mkdir(parents=True, exist_ok=True)
        (directory / "template").write_text(body, encoding="utf-8")

    def patterns(self, name: str) -> list[str]:
        return release.package_arch_patterns(self.templates, name)

    def test_no_restriction_means_every_architecture(self):
        self.write("demo", "pkgname=demo\nversion=1.0\nrevision=1\n")
        self.assertEqual(self.patterns("demo"), [])
        self.assertTrue(release.arch_matches([], "x86_64"))

    def test_explicit_architecture(self):
        self.write("demo", 'pkgname=demo\nversion=1.0\nrevision=1\narchs="x86_64"\n')
        self.assertTrue(release.arch_matches(self.patterns("demo"), "x86_64"))
        self.assertFalse(release.arch_matches(self.patterns("demo"), "aarch64"))

    def test_exclusion_only_list(self):
        self.write("demo", "pkgname=demo\nversion=1.0\nrevision=1\narchs=\"~i686\"\n")
        self.assertTrue(release.arch_matches(self.patterns("demo"), "x86_64"))
        self.assertFalse(release.arch_matches(self.patterns("demo"), "i686"))

    def test_glob_pattern(self):
        self.write("demo", 'pkgname=demo\nversion=1.0\nrevision=1\narchs="x86_64*"\n')
        self.assertTrue(release.arch_matches(self.patterns("demo"), "x86_64"))
        self.assertTrue(release.arch_matches(self.patterns("demo"), "x86_64-musl"))
        self.assertFalse(release.arch_matches(self.patterns("demo"), "aarch64"))

    def test_missing_template_has_no_restriction(self):
        self.assertEqual(self.patterns("ghost"), [])


class StageTests(unittest.TestCase):
    """Every changed package needs its own successful source result."""

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.artifacts = self.tmp / "artifacts"
        self.staging = self.tmp / "staging"
        self.templates = self.tmp / "srcpkgs"
        self.templates.mkdir(parents=True)
        (self.templates / "alpha").mkdir()
        (self.templates / "alpha" / "template").write_text(
            "pkgname=alpha\nversion=1.1\nrevision=1\n", encoding="utf-8")
        (self.templates / "beta").mkdir()
        (self.templates / "beta" / "template").write_text(
            "pkgname=beta\nversion=2.0\nrevision=3\n", encoding="utf-8")

        self.plan = {
            "matrix": {"config": [
                {"arch": "x86_64", "host": "x86_64"},
                {"arch": "aarch64", "host": "aarch64"},
            ]},
        }
        self.versions = {"alpha": "1.1", "beta": "2.0"}

    def make_artifact(self, arch: str, host: str, rows: list[str],
                      files: list[str] | None = None) -> None:
        folder = self.artifacts / f"autobump-bin-{arch}-{host}"
        packages = folder / "packages"
        packages.mkdir(parents=True)
        entries = []
        for name in files if files is not None else [f"{arch}-demo-1.0_1.{arch}.xbps"]:
            payload = b"binary"
            (packages / name).write_bytes(payload)
            entries.append({"name": name, "sha256": hashlib.sha256(payload).hexdigest()})
        results = folder / "results.tsv"
        results.write_text("\n".join(rows) + "\n", encoding="utf-8")
        manifest = {"arch": arch, "host": host, "files": entries,
                    "results_sha256": sha256(results)}
        (folder / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")

    def plan_artifact(self) -> None:
        folder = self.artifacts / "autobump-release-plan"
        folder.mkdir(parents=True, exist_ok=True)
        (folder / "release.json").write_text("{}", encoding="utf-8")

    def stage(self) -> int:
        return release.stage(self.artifacts, self.staging, self.plan,
                             self.versions, self.templates)

    def test_batch_with_every_package_built_is_accepted(self):
        self.plan_artifact()
        rows = ["alpha\t1.1\tok", "beta\t2.0\tok"]
        self.make_artifact("x86_64", "x86_64", rows)
        self.make_artifact("aarch64", "aarch64", rows)
        self.assertEqual(self.stage(), 2)

    def test_four_arch_matrix_with_native_aarch64_musl_is_accepted(self):
        # The build matrix runs aarch64-musl natively on arm runners
        # (host == aarch64-musl), not as a cross from x86_64.
        self.plan["matrix"]["config"] = [
            {"arch": "x86_64", "host": "x86_64"},
            {"arch": "x86_64-musl", "host": "x86_64"},
            {"arch": "aarch64", "host": "aarch64"},
            {"arch": "aarch64-musl", "host": "aarch64-musl"},
        ]
        self.plan_artifact()
        rows = ["alpha\t1.1\tok", "beta\t2.0\tok"]
        for arch, host in (("x86_64", "x86_64"), ("x86_64-musl", "x86_64"),
                           ("aarch64", "aarch64"), ("aarch64-musl", "aarch64-musl")):
            self.make_artifact(arch, host, rows)
        self.assertEqual(self.stage(), 4)

    def test_a_package_without_a_result_is_rejected(self):
        self.plan_artifact()
        rows = ["alpha\t1.1\tok"]
        self.make_artifact("x86_64", "x86_64", rows)
        self.make_artifact("aarch64", "aarch64", rows)
        with self.assertRaises(ValueError) as error:
            self.stage()
        self.assertIn("beta", str(error.exception))

    def test_a_failing_package_is_rejected(self):
        self.plan_artifact()
        rows = ["alpha\t1.1\tok", "beta\t2.0\tfail"]
        self.make_artifact("x86_64", "x86_64", rows)
        self.make_artifact("aarch64", "aarch64", rows)
        with self.assertRaises(ValueError):
            self.stage()

    def test_a_wrong_version_is_rejected(self):
        self.plan_artifact()
        rows = ["alpha\t1.1\tok", "beta\t1.9\tok"]
        self.make_artifact("x86_64", "x86_64", rows)
        self.make_artifact("aarch64", "aarch64", rows)
        with self.assertRaises(ValueError):
            self.stage()

    def test_a_duplicate_result_is_rejected(self):
        self.plan_artifact()
        rows = ["alpha\t1.1\tok", "alpha\t1.1\tok", "beta\t2.0\tok"]
        self.make_artifact("x86_64", "x86_64", rows)
        self.make_artifact("aarch64", "aarch64", rows)
        with self.assertRaises(ValueError):
            self.stage()

    def test_a_skip_is_only_allowed_for_an_excluded_architecture(self):
        (self.templates / "alpha" / "template").write_text(
            "pkgname=alpha\nversion=1.1\nrevision=1\narchs=\"x86_64\"\n", encoding="utf-8")
        self.plan_artifact()
        self.make_artifact("x86_64", "x86_64",
                           ["alpha\t1.1\tok", "beta\t2.0\tok"])
        self.make_artifact("aarch64", "aarch64",
                           ["alpha\t1.1\tskip", "beta\t2.0\tok"])
        self.assertEqual(self.stage(), 2)

    def test_a_skip_on_a_supported_architecture_is_rejected(self):
        self.plan_artifact()
        self.make_artifact("x86_64", "x86_64",
                           ["alpha\t1.1\tskip", "beta\t2.0\tok"])
        self.make_artifact("aarch64", "aarch64",
                           ["alpha\t1.1\tskip", "beta\t2.0\tok"])
        with self.assertRaises(ValueError):
            self.stage()


class CheckPrTests(unittest.TestCase):
    """A batch pull request carries every changed template."""

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.plan = {
            "pr_number": 7,
            "head_ref": "autobump/alpha",
            "head_sha": "a" * 40,
            "base_sha": "b" * 40,
            "packages": "alpha beta",
            "removed": "",
        }
        self.pr = {
            "number": 7,
            "base": {"ref": "OCO", "sha": "b" * 40},
            "head": {"repo": {"full_name": "oSoWoSo/oco"}, "sha": "a" * 40,
                     "ref": "autobump/alpha"},
            "user": {"login": "oSoWoSo-bot"},
            "changed_files": 3,
            "state": "open",
            "merged": False,
        }

    def files(self, paths: list[str]) -> list[dict]:
        return [{"filename": path, "status": "modified"} for path in paths]

    def test_a_batch_of_templates_is_accepted(self):
        packages = release.check_pr(
            self.pr,
            self.files(["README.md", "srcpkgs/alpha/template", "srcpkgs/beta/template"]),
            repo="oSoWoSo/oco", plan=self.plan, allow_merged=True)
        self.assertEqual(packages, ["alpha", "beta"])

    def test_branch_target_is_an_exact_package_match(self):
        # Stable branches carry only the template name; the version suffix
        # no longer exists, so neither does the old "package-" prefix scan.
        self.assertEqual(release.branch_target_package("autobump/alpha", {"alpha"}), "alpha")
        self.assertIsNone(release.branch_target_package("autobump/alpha-1.1", {"alpha"}))
        self.assertIsNone(release.branch_target_package("autobump/nope", {"alpha"}))
        self.assertIsNone(release.branch_target_package("ci/alpha", {"alpha"}))

    def test_branch_target_handles_prefix_package_names(self):
        # A package whose name is a prefix of a sibling must still resolve
        # to itself, not to the longer sibling.
        known = {"hyprland", "hyprland-share-picker"}
        self.assertEqual(release.branch_target_package("autobump/hyprland", known),
                         "hyprland")
        self.assertEqual(
            release.branch_target_package("autobump/hyprland-share-picker", known),
            "hyprland-share-picker")

    def make_repo_root(self, pack: str, *members: str) -> Path:
        root = self.tmp / "repo"
        (root / "srcpkgs").mkdir(parents=True)
        for member in members:
            (root / "srcpkgs" / member).mkdir()
            (root / "srcpkgs" / member / "template").write_text(
                f"pkgname={member}\nversion=1.0\nrevision=1\n", encoding="utf-8")
        (root / "config").mkdir(parents=True)
        (root / "config" / "autobump-packs.tsv").write_text(
            "\n".join(f"{pack}\t{member}" for member in members) + "\n",
            encoding="utf-8")
        return root

    def pr_for_branch(self, head_ref: str, changed_files: int) -> dict:
        return dict(self.pr, changed_files=changed_files,
                    head={"repo": {"full_name": "oSoWoSo/oco"},
                          "sha": "a" * 40, "ref": head_ref})

    def test_a_batch_named_after_the_configured_pack_is_accepted(self):
        root = self.make_repo_root("hypr", "hyprgraphics", "hyprland")
        (root / "config" / "autobump-packs.tsv").write_text(
            "hypr\thypr*\n", encoding="utf-8")
        head_ref = "autobump/hypr"
        pr = self.pr_for_branch(head_ref, 2)
        plan = dict(self.plan, head_ref=head_ref, packages="hyprgraphics hyprland")
        files = self.files(["srcpkgs/hyprgraphics/template", "srcpkgs/hyprland/template"])
        self.assertEqual(release.check_pr(pr, files, repo="oSoWoSo/oco", plan=plan,
                                         allow_merged=True, repo_root=root),
                         ["hyprgraphics", "hyprland"])

    def test_a_pack_branch_accepts_an_outside_consumer_alongside_a_member(self):
        root = self.make_repo_root("hypr", "hyprgraphics")
        head_ref = "autobump/hypr"
        pr = self.pr_for_branch(head_ref, 2)
        plan = dict(self.plan, head_ref=head_ref, packages="beta hyprgraphics")
        files = self.files(["srcpkgs/beta/template", "srcpkgs/hyprgraphics/template"])
        self.assertEqual(release.check_pr(pr, files, repo="oSoWoSo/oco", plan=plan,
                                         allow_merged=True, repo_root=root),
                         ["beta", "hyprgraphics"])

    def test_a_pack_branch_without_any_changed_member_is_rejected(self):
        root = self.make_repo_root("hypr", "hyprgraphics")
        head_ref = "autobump/hypr"
        pr = self.pr_for_branch(head_ref, 1)
        plan = dict(self.plan, head_ref=head_ref, packages="beta")
        files = self.files(["srcpkgs/beta/template"])
        with self.assertRaisesRegex(ValueError, "Autobump branch target"):
            release.check_pr(pr, files, repo="oSoWoSo/oco", plan=plan,
                             allow_merged=True, repo_root=root)

    def test_a_pack_batch_named_after_the_unmodified_requested_package_is_accepted(self):
        # Issue #1053 asked to bump sonic-namespace, but only its pack
        # members had an upstream update. The branch is named after the
        # requested package while the changed packages are the pack members.
        root = self.make_repo_root("sonic", "sonic-namespace", "sf-io",
                                   "sf-keyring", "sf-settings-ui")
        plan = dict(self.plan, head_ref="autobump/sonic-namespace",
                    packages="sf-io sf-keyring sf-settings-ui")
        packages = ["sf-io", "sf-keyring", "sf-settings-ui"]
        pr = dict(self.pr, head_ref="autobump/sonic-namespace")
        pr["head"] = {"repo": {"full_name": "oSoWoSo/oco"}, "sha": "a" * 40,
                      "ref": "autobump/sonic-namespace"}
        self.assertEqual(
            release.check_pr(pr, self.files([f"srcpkgs/{p}/template" for p in packages]),
                             repo="oSoWoSo/oco", plan=plan,
                             allow_merged=True, repo_root=root),
            packages)

    def test_a_pack_batch_without_the_packs_file_is_still_rejected(self):
        # Without a packs file (no trusted repo root) the branch target
        # must literally be among the changed packages.
        plan = dict(self.plan, head_ref="autobump/sonic-namespace",
                    packages="sf-io")
        with self.assertRaises(ValueError):
            release.check_pr(
                self.pr,
                self.files(["srcpkgs/sf-io/template"]),
                repo="oSoWoSo/oco", plan=plan, allow_merged=True)

    def test_a_batch_target_unrelated_to_any_changed_pack_is_rejected(self):
        # The changed package sf-io is not a member of the sonic pack that
        # claims the branch target, so the branch name is not explained.
        root = self.make_repo_root("sonic", "sonic-namespace")
        (root / "srcpkgs" / "sf-io").mkdir()
        (root / "srcpkgs" / "sf-io" / "template").write_text(
            "pkgname=sf-io\nversion=1.0\nrevision=1\n", encoding="utf-8")
        plan = dict(self.plan, head_ref="autobump/sonic-namespace",
                    packages="sf-io")
        with self.assertRaises(ValueError):
            release.check_pr(
                self.pr,
                self.files(["srcpkgs/sf-io/template"]),
                repo="oSoWoSo/oco", plan=plan, allow_merged=True, repo_root=root)

    def test_a_patch_file_under_a_changed_package_is_accepted(self):
        plan = dict(self.plan, packages="alpha", head_ref="autobump/alpha")
        pr = dict(self.pr, changed_files=3, head_ref="autobump/alpha")
        pr["head"] = {"repo": {"full_name": "oSoWoSo/oco"}, "sha": "a" * 40,
                      "ref": "autobump/alpha"}
        packages = release.check_pr(
            pr,
            self.files(["README.md", "srcpkgs/alpha/template",
                        "srcpkgs/alpha/patches/0001-fix.patch"]),
            repo="oSoWoSo/oco", plan=plan, allow_merged=True)
        self.assertEqual(packages, ["alpha"])

    def test_patch_replacement_under_a_changed_package_is_accepted(self):
        changes = (
            [{"filename": "srcpkgs/alpha/patches/obsolete.patch", "status": "removed"},
             {"filename": "srcpkgs/alpha/patches/replacement.diff", "status": "added"}],
            [{"filename": "srcpkgs/alpha/patches/replacement.diff", "status": "renamed",
              "previous_filename": "srcpkgs/alpha/patches/obsolete.patch"}],
        )
        for patches in changes:
            with self.subTest(patches=patches):
                files = self.files(["srcpkgs/alpha/template"]) + patches
                pr = self.pr_for_branch("autobump/alpha", len(files))
                self.assertEqual(release.check_pr(
                    pr, files, repo="oSoWoSo/oco", plan=dict(self.plan, packages="alpha"),
                    allow_merged=True), ["alpha"])

    def test_other_file_deletions_are_still_rejected(self):
        for path in ("srcpkgs/beta/template", "srcpkgs/alpha/patches/series",
                     "srcpkgs/alpha/files/helper.patch", "README.md"):
            with self.subTest(path=path):
                templates = ["srcpkgs/alpha/template", "srcpkgs/beta/template"]
                files = self.files([template for template in templates if template != path])
                files.append({"filename": path, "status": "removed"})
                pr = self.pr_for_branch("autobump/alpha", len(files))
                with self.assertRaisesRegex(ValueError, "Unexpected deleted/renamed files"):
                    release.check_pr(pr, files, repo="oSoWoSo/oco", plan=self.plan,
                                     allow_merged=True)

    def test_a_patch_of_an_unchanged_package_cannot_be_removed(self):
        files = self.files(["srcpkgs/alpha/template", "srcpkgs/beta/template"])
        files.append({"filename": "srcpkgs/gamma/patches/obsolete.patch", "status": "removed"})
        with self.assertRaisesRegex(ValueError, "Unexpected modified files"):
            release.check_pr(self.pr, files, repo="oSoWoSo/oco", plan=self.plan,
                             allow_merged=True)

    def test_a_patch_rename_cannot_move_a_non_patch_or_cross_package_boundaries(self):
        for previous in ("srcpkgs/alpha/files/helper.patch", "srcpkgs/beta/patches/old.patch",
                         ".github/workflows/build.yml", None):
            with self.subTest(previous=previous):
                files = self.files(["srcpkgs/alpha/template", "srcpkgs/beta/template"])
                files.append({"filename": "srcpkgs/alpha/patches/new.patch", "status": "renamed"})
                if previous is not None:
                    files[-1]["previous_filename"] = previous
                with self.assertRaisesRegex(ValueError, "Unexpected deleted/renamed files"):
                    release.check_pr(self.pr, files, repo="oSoWoSo/oco", plan=self.plan,
                                     allow_merged=True)

    def test_a_new_package_with_a_patch_is_accepted(self):
        plan = dict(self.plan, packages="alpha newpkg", head_ref="autobump/newpkg")
        pr = dict(self.pr, changed_files=3, head_ref="autobump/newpkg")
        pr["head"] = {"repo": {"full_name": "oSoWoSo/oco"}, "sha": "a" * 40,
                      "ref": "autobump/newpkg"}
        files = [
            {"filename": "srcpkgs/alpha/template", "status": "modified"},
            {"filename": "srcpkgs/newpkg/template", "status": "added"},
            {"filename": "srcpkgs/newpkg/patches/0001-build.patch", "status": "added"},
        ]
        packages = release.check_pr(pr, files, repo="oSoWoSo/oco", plan=plan,
                                    allow_merged=True)
        self.assertEqual(packages, ["alpha", "newpkg"])

    def test_a_pr_that_touches_an_unexpected_file_is_rejected(self):
        with self.assertRaises(ValueError):
            release.check_pr(
                self.pr,
                self.files(["README.md", "srcpkgs/alpha/template", "srcpkgs/beta/template",
                            "src/other.txt"]),
                repo="oSoWoSo/oco", plan=self.plan, allow_merged=True)

    def check_gitignore(self, metadata: dict):
        files = self.files(["srcpkgs/alpha/template", "srcpkgs/beta/template", ".gitignore"])
        files[1]["status"] = "added"
        files[2].update(metadata)
        return release.check_pr(self.pr, files, repo="oSoWoSo/oco", plan=self.plan,
                                allow_merged=True)

    def test_gitignore_can_register_a_changed_package(self):
        self.assertEqual(self.check_gitignore({
            "additions": 1, "deletions": 0,
            "patch": "@@ -1 +1,2 @@\n !/srcpkgs/alpha\n+!/srcpkgs/beta",
        }), ["alpha", "beta"])

    def test_gitignore_refuses_other_patterns_and_registrations(self):
        for rule in ("!/srcpkgs/gamma", "!/srcpkgs/beta*", "/config"):
            with self.subTest(rule=rule):
                with self.assertRaises(ValueError) as refusal:
                    self.check_gitignore({
                        "additions": 2, "deletions": 0,
                        "patch": f"@@ -1 +1,3 @@\n !/srcpkgs/alpha\n+!/srcpkgs/beta\n+{rule}",
                    })
                self.assertIn(f"+{rule}", str(refusal.exception))

    def test_gitignore_refuses_removing_a_registration(self):
        with self.assertRaisesRegex(ValueError, "-!/srcpkgs/alpha"):
            self.check_gitignore({
                "additions": 1, "deletions": 1,
                "patch": "@@ -1 +1 @@\n-!/srcpkgs/alpha\n+!/srcpkgs/beta",
            })

    def test_gitignore_refuses_missing_or_incomplete_patches(self):
        for patch_text, reason in ((None, "Missing or unsupported"),
                                   ("@@ -0,0 +1 @@\n+!/srcpkgs/beta", "Incomplete")):
            with self.subTest(patch=patch_text):
                with self.assertRaisesRegex(ValueError, reason + r" \.gitignore patch"):
                    self.check_gitignore({"additions": 2, "deletions": 0, "patch": patch_text})

    def check_shlibs(self, metadata: dict, repo_root: Path | None = None):
        files = self.files(["srcpkgs/alpha/template", "shlibs_append"])
        files[1].update(metadata)
        return release.check_pr(self.pr_for_branch("autobump/alpha", len(files)),
                                files, repo="oSoWoSo/oco", plan=dict(self.plan, packages="alpha"),
                                allow_merged=True, repo_root=repo_root)

    def test_a_soname_update_for_a_changed_package_is_accepted(self):
        self.assertEqual(self.check_shlibs({
            "additions": 1, "deletions": 1,
            "patch": "@@ -1,2 +1,2 @@\n-libalpha.so.7 alpha-1.0_1\n"
                     "+libalpha.so.8 alpha-2.0_1\n libbeta.so.1 beta-1.0_1",
        }), ["alpha"])

    def test_a_soname_for_a_trusted_subpackage_alias_is_accepted(self):
        root = self.make_repo_root("alpha-pack", "alpha")
        (root / "srcpkgs" / "alpha-libs").symlink_to("alpha")
        self.assertEqual(self.check_shlibs({
            "additions": 1, "deletions": 0,
            "patch": "@@ -0,0 +1 @@\n+libalpha.so.8 alpha-libs-2.0_1",
        }, root), ["alpha"])

    def test_a_soname_change_to_an_unrelated_provider_is_rejected(self):
        for removed, added in (("alpha", "alpha-extra"), ("beta", "alpha")):
            with self.subTest(removed=removed, added=added):
                with self.assertRaisesRegex(ValueError, "shlibs_append"):
                    self.check_shlibs({
                        "additions": 1, "deletions": 1,
                        "patch": f"@@ -1 +1 @@\n-libalpha.so.7 {removed}-1.0_1\n"
                                 f"+libalpha.so.8 {added}-2.0_1",
                    })

    def test_missing_or_incomplete_soname_patch_is_rejected(self):
        for patch in (None, "@@ -1 +1 @@\n-libalpha.so.7 alpha-1.0_1"):
            with self.subTest(patch=patch):
                with self.assertRaisesRegex(ValueError, "shlibs_append"):
                    self.check_shlibs({"additions": 1, "deletions": 1, "patch": patch})

    def test_a_malformed_soname_row_is_rejected(self):
        with self.assertRaisesRegex(ValueError, "shlibs_append"):
            self.check_shlibs({
                "additions": 1, "deletions": 0,
                "patch": "@@ -0,0 +1 @@\n+libalpha.so.8 alpha-2.0_1 extra",
            })

    def test_an_added_template_outside_the_plan_is_rejected(self):
        files = self.files(["srcpkgs/alpha/template", "srcpkgs/beta/template"])
        files[0] = {"filename": "srcpkgs/alpha/template", "status": "added"}
        plan = dict(self.plan, packages="beta")
        pr = dict(self.pr, head_ref="autobump/beta")
        pr["head"] = {"repo": {"full_name": "oSoWoSo/oco"}, "sha": "a" * 40,
                      "ref": "autobump/beta"}
        with self.assertRaises(ValueError):
            release.check_pr(pr, files, repo="oSoWoSo/oco", plan=plan,
                             allow_merged=True)

    def test_workflow_files_are_rejected(self):
        with self.assertRaises(ValueError):
            release.check_pr(
                self.pr,
                self.files(["srcpkgs/alpha/template",
                            ".github/workflows/bump.yml"]),
                repo="oSoWoSo/oco", plan=self.plan, allow_merged=True)

    def test_a_plan_that_does_not_match_the_templates_is_rejected(self):
        with self.assertRaises(ValueError):
            release.check_pr(
                self.pr,
                self.files(["srcpkgs/alpha/template"]),
                repo="oSoWoSo/oco", plan=self.plan, allow_merged=True)


    def run_refused_release(self, operation, files, reason):
        plan = dict(self.plan, run_id=123)
        artifacts = self.tmp / "artifacts"
        staging = self.tmp / "staging"
        event = self.tmp / "event.json"
        summary = self.tmp / "summary.md"
        plan_path = artifacts / "autobump-release-plan" / "release.json"
        if operation == "merge":
            plan_path = staging / "release-info.json"
        plan_path.parent.mkdir(parents=True, exist_ok=True)
        plan_path.write_text(json.dumps(plan), encoding="utf-8")
        event.write_text(json.dumps({
            "repository": {"full_name": "oSoWoSo/oco"},
            "workflow_run": {"event": "pull_request", "conclusion": "success",
                             "head_branch": plan["head_ref"], "id": plan["run_id"],
                             "head_repository": {"full_name": "oSoWoSo/oco"},
                             "pull_requests": [{"number": plan["pr_number"],
                                                "head": {"sha": plan["head_sha"]}}]},
        }), encoding="utf-8")
        summary.write_text("Existing summary\n", encoding="utf-8")
        responses = {
            "/repos/oSoWoSo/oco/pulls/7": dict(self.pr, changed_files=len(files)),
            "/repos/oSoWoSo/oco/pulls/7/files?per_page=100": files,
        }

        def urlopen(request, timeout):
            return io.BytesIO(json.dumps(responses[request.selector]).encode("utf-8"))

        argv = [SCRIPT, operation, "--repo", "oSoWoSo/oco", "--event", str(event),
                "--artifacts", str(artifacts), "--staging", str(staging),
                "--templates", str(self.tmp / "srcpkgs")]
        with patch.object(sys, "argv", argv), patch("urllib.request.urlopen", side_effect=urlopen), \
                patch.dict(os.environ, {"GH_TOKEN": "unused", "GITHUB_STEP_SUMMARY": str(summary)}):
            with self.assertRaisesRegex(SystemExit, reason):
                runpy.run_path(SCRIPT, run_name="__main__")
        return summary.read_text(encoding="utf-8")

    def test_prepare_summary_lists_all_refused_paths_and_planned_packages(self):
        files = self.files(["srcpkgs/alpha/template", "srcpkgs/beta/template", "README.md",
                            "srcpkgs/gamma/patches/fix.patch", ".github/workflows/bump.yml"])
        summary = self.run_refused_release("prepare", files, "Unexpected modified files")
        self.assertTrue(summary.startswith("Existing summary\n"))
        self.assertIn("Unexpected modified files", summary)
        self.assertIn(".github/workflows/bump.yml", summary)
        self.assertIn("srcpkgs/gamma/patches/fix.patch", summary)
        self.assertNotIn("README.md", summary)
        self.assertIn("alpha, beta", summary)

    def test_merge_summary_distinguishes_unplanned_and_missing_packages(self):
        files = self.files(["srcpkgs/alpha/template", "srcpkgs/gamma/template"])
        summary = self.run_refused_release("merge", files, "Build plan does not match")
        self.assertIn("Changed but not in the build plan: ['gamma']", summary)
        self.assertIn("In the build plan but not changed: ['beta']", summary)


if __name__ == "__main__":
    unittest.main()
