#!/usr/bin/env python3
"""Package detection uses Git changes, never a generated package inventory."""

import json
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]
ZERO_SHA = "0" * 40


class BuildDetectTests(unittest.TestCase):
    def git(self, *args, cwd=None):
        return subprocess.check_output(
            ["git", *args], cwd=cwd or self.repo, text=True, stderr=subprocess.STDOUT
        ).strip()

    def commit(self, message):
        self.git("add", "-A")
        self.git("commit", "-qm", message)
        return self.git("rev-parse", "HEAD")

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.repo = self.root / "repo"
        self.repo.mkdir()
        (self.repo / "lib").mkdir()
        shutil.copy(ROOT / "lib/pkg-helpers.sh", self.repo / "lib/pkg-helpers.sh")
        for package in ("luciole", "zalos"):
            template = self.repo / f"srcpkgs/{package}/template"
            template.parent.mkdir(parents=True)
            template.write_text(f"pkgname={package}\nversion=1\nrevision=1\n")
        (self.repo / "srcpkgs/zalos-alias").symlink_to("zalos")
        patch = self.repo / "srcpkgs/zalos/patches/fix.patch"
        patch.parent.mkdir()
        patch.write_text("old patch\n")
        # Reproduce #1608: the tree has luciole, but generated metadata still
        # names luciole-git. Neither the old name nor the alias is a build target.
        (self.repo / ".gitignore").write_text(
            "# Start of templates list\n!/srcpkgs/luciole-git\n"
            "!/srcpkgs/zalos\n!/srcpkgs/zalos-alias\n"
        )
        self.git("init", "-q")
        self.git("config", "user.name", "Test")
        self.git("config", "user.email", "test@example.org")
        self.base = self.commit("initial")
        self.git("update-ref", "refs/remotes/origin/OCO", self.base)

    def bump(self, package, version=2):
        template = self.repo / f"srcpkgs/{package}/template"
        template.write_text(f"pkgname={package}\nversion={version}\nrevision=1\n")
        return self.commit(f"{package} {version}")

    def detect(self, before=ZERO_SHA, **overrides):
        env = dict(
            os.environ, GH_TOKEN="", INPUT_ALL="", INPUT_TEMPLATE="",
            INPUT_TEMPLATES="", INPUT_RUNNER="amd64", INPUT_PUBLISH_TARGET="testing",
            EVENT_NAME="push", CURRENT_BRANCH="zalos", PUSH_BEFORE=before,
            PUSH_AFTER=self.git("rev-parse", "HEAD"), PR_BASE_SHA="", PR_HEAD_SHA="",
            GITHUB_REF="refs/heads/zalos", GITHUB_REF_NAME="zalos",
            GITHUB_REPOSITORY="fork/oco", GITHUB_SERVER_URL="https://github.com",
            GITHUB_OUTPUT=str(self.root / "output"),
            GITHUB_STEP_SUMMARY=str(self.root / "summary"),
        )
        env.update(overrides)
        result = subprocess.run(
            ["bash", str(ROOT / ".github/scripts/build-detect.sh")],
            cwd=self.repo, env=env, text=True, capture_output=True,
        )
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        outputs = dict(line.split("=", 1) for line in (self.root / "output").read_text().splitlines())
        self.assertTrue(json.loads(outputs["matrix"])["config"])
        return outputs

    def assert_changes(self, outputs, packages, removed=""):
        self.assertEqual(outputs["packages"].split(), packages)
        self.assertEqual(outputs["removed"].split(), removed.split())

    def test_new_branch_ignores_stale_inventory(self):
        self.bump("zalos")
        self.assert_changes(self.detect(), ["zalos"])

    def test_existing_branch_uses_push_range_not_other_branch_changes(self):
        before = self.bump("luciole")
        self.bump("zalos")
        self.assert_changes(self.detect(before), ["zalos"])

    def test_multi_commit_push_includes_the_entire_event_range(self):
        self.bump("luciole")
        self.bump("zalos")
        self.assert_changes(self.detect(self.base), ["luciole", "zalos"])

    def test_force_push_compares_exact_before_even_outside_head_history(self):
        self.bump("zalos")
        before = self.bump("luciole")
        self.git("checkout", "-q", "--detach", self.base)
        self.bump("zalos", 3)
        self.assert_changes(self.detect(before), ["luciole", "zalos"])

    def test_missing_before_is_fetched_from_remote(self):
        before = self.bump("luciole")
        self.git("branch", "previous", before)
        self.git("checkout", "-q", "--detach", self.base)
        after = self.bump("zalos")
        checkout = self.root / "shallow"
        self.git("clone", "--depth=1", "--no-local", self.repo.as_uri(), str(checkout))
        self.repo = checkout
        missing = subprocess.run(
            ["git", "cat-file", "-e", before], cwd=self.repo, capture_output=True
        )
        self.assertNotEqual(missing.returncode, 0)
        self.assert_changes(self.detect(before, PUSH_AFTER=after), ["luciole", "zalos"])
        fetched = subprocess.run(
            ["git", "cat-file", "-e", before], cwd=self.repo, capture_output=True
        )
        self.assertEqual(fetched.returncode, 0, "push before SHA was not fetched")

    def test_new_branch_detects_patch_edits_and_deletions(self):
        patch = self.repo / "srcpkgs/zalos/patches/fix.patch"
        patch.write_text("changed patch\n")
        self.commit("edit patch")
        self.assert_changes(self.detect(), ["zalos"])
        patch.unlink()
        self.commit("drop patch")
        self.assert_changes(self.detect(), ["zalos"])

    def test_real_package_removal_is_not_a_phantom_inventory_removal(self):
        shutil.rmtree(self.repo / "srcpkgs/luciole")
        self.bump("zalos")
        self.assert_changes(self.detect(), ["zalos"], "luciole")

    def test_missing_fallback_base_builds_all_without_removals(self):
        self.git("update-ref", "-d", "refs/remotes/origin/OCO")
        self.bump("zalos")
        self.assert_changes(self.detect(), ["luciole", "zalos"])

    def test_oco_unavailable_before_does_not_infer_removals_from_moving_base(self):
        self.bump("zalos")
        self.assert_changes(
            self.detect("f" * 40, CURRENT_BRANCH="OCO", GITHUB_REF="refs/heads/OCO"),
            ["luciole", "zalos"],
        )

    def test_pr_keeps_its_explicit_base_and_head(self):
        self.bump("zalos")
        self.assert_changes(
            self.detect(EVENT_NAME="pull_request", PR_BASE_SHA=self.base,
                        PR_HEAD_SHA=self.git("rev-parse", "HEAD")),
            ["zalos"],
        )


if __name__ == "__main__":
    unittest.main()
