#!/usr/bin/env python3
"""Exercise a source removal and its generated XBPS replacements in isolation."""

import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]
BINARIES = ("demo", "demo-devel", "demo-tools")
METAPACKAGE = "oco-removed-packages"


class OcomanRemovalTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.scratch = Path(temp.name)
        self.repo = self.scratch / "checkout"
        self.repo.mkdir()
        for name in ("home", "tmp"):
            (self.scratch / name).mkdir()
        self.env = dict(PATH=os.environ["PATH"], HOME=str(self.scratch / "home"),
                        TMPDIR=str(self.scratch / "tmp"), NO_COLOR="1",
                        GIT_CONFIG_NOSYSTEM="1")
        shutil.copy2(ROOT / "ocoman", self.repo)
        shutil.copytree(ROOT / "lib", self.repo / "lib")
        self.template("demo", 'subpackages="demo-devel demo-tools"\n')
        for name in BINARIES[1:]:
            (self.repo / "srcpkgs" / name).symlink_to("demo")
        self.template(METAPACKAGE, 'metapackage=yes\nreplaces="\n keep-old<=1.0_1\n"\n', version="0.1.20200101")
        self.template("keep")
        (self.repo / ".gitignore").write_text("# Start of templates list\n")
        self.command("git", "init", "-qb", "OCO")
        self.command("git", "config", "user.name", "Test")
        self.command("git", "config", "user.email", "test@example.org")
        self.command("git", "add", ".")
        self.command("git", "commit", "-qm", "Initial templates")
        self.before = self.command("git", "rev-parse", "HEAD").stdout.strip()

    def template(self, name, extra="", version="1.0"):
        path = self.repo / "srcpkgs" / name / "template"
        path.parent.mkdir(parents=True)
        path.write_text(f"pkgname={name}\nversion={version}\nrevision=1\n{extra}")

    def command(self, *args, cwd=None, check=True, **env):
        result = subprocess.run(args, cwd=cwd or self.repo, env=dict(self.env, **env),
                                capture_output=True, text=True, timeout=30)
        if check:
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        return result

    def remove_demo(self):
        self.command("sh", "./ocoman", "-r", "demo")
        template = (self.repo / "srcpkgs" / METAPACKAGE / "template").read_text()
        version = re.search(r"^version=(.+)$", template, re.M)[1]
        revision = re.search(r"^revision=(.+)$", template, re.M)[1]
        replaces = re.search(r'^replaces="([^"]*)"$', template, re.M)[1].split()
        return f"{METAPACKAGE}-{version}_{revision}", replaces

    def test_removal_commit_becomes_an_exact_production_purge_request(self):
        _, replaces = self.remove_demo()
        self.assertCountEqual(replaces, ["keep-old<=1.0_1", *(f"{n}<=1.0_1" for n in BINARIES)])
        self.assertEqual(self.command("git", "rev-list", "--count", f"{self.before}..HEAD").stdout.strip(), "1")
        self.assertEqual(self.command("git", "status", "--porcelain").stdout, "")
        after = self.command("git", "rev-parse", "HEAD").stdout.strip()
        output = self.scratch / "output"
        self.command("bash", ROOT / ".github/scripts/build-detect.sh", EVENT_NAME="push", CURRENT_BRANCH="OCO",
                     GITHUB_REF="refs/heads/OCO", GITHUB_REF_NAME="OCO",
                     GITHUB_REPOSITORY="test/oco", GITHUB_SERVER_URL="https://example.invalid",
                     INPUT_ALL="", INPUT_TEMPLATE="", INPUT_TEMPLATES="", INPUT_RUNNER="amd64",
                     PUSH_BEFORE=self.before, PUSH_AFTER=after,
                     GITHUB_OUTPUT=str(output), GITHUB_STEP_SUMMARY=str(self.scratch / "summary"))
        detected = dict(line.split("=", 1) for line in output.read_text().splitlines())
        self.assertEqual(detected["packages"], METAPACKAGE)
        self.assertEqual(detected["publish_target"], "production")
        self.command("bash", ROOT / ".github/scripts/build-publication.sh", cwd=ROOT,
                     RUNNER_TEMP=str(self.scratch), DESTINATION=detected["publish_target"],
                     SOURCE_SHA=after, SOURCE_RUN_ID="1", REMOVED=detected["removed"])
        manifest = json.loads((self.scratch / "surfer-publication/manifest.json").read_text())
        self.assertEqual(manifest["purge_packages"], list(BINARIES))
        self.assertFalse(manifest["update_feed"])

    @unittest.skipUnless(all(shutil.which(f"xbps-{tool}") for tool in ("create", "rindex", "install", "query")),
                         "requires XBPS for the disposable install root")
    def test_upgrading_replacement_package_removes_only_retired_binaries(self):
        updated, replaces = self.remove_demo()
        packages = self.scratch / "packages"
        install_root = self.scratch / "root"
        contents = self.scratch / "contents"
        for path in (packages, install_root, contents):
            path.mkdir()
        arch_env = dict(XBPS_ARCH="x86_64", XBPS_TARGET_ARCH="x86_64")

        def index(pkgver, *args):
            self.command("xbps-create", "-A", "x86_64", "-n", pkgver, "-s", "Disposable fixture",
                         *args, str(contents), cwd=packages, **arch_env)
            self.command("xbps-rindex", "-a", f"{pkgver}.x86_64.xbps", cwd=packages, **arch_env)

        install = ("xbps-install", "-y", "-i", "-r", str(install_root), "-R", str(packages))
        query = ("xbps-query", "-r", str(install_root), "-p", "pkgver")
        for name in (*BINARIES, "keep"):
            index(f"{name}-1.0_1")
        index(f"{METAPACKAGE}-0.1.20200101_1")
        self.command(*install, *BINARIES, "keep", METAPACKAGE, **arch_env)
        for name in BINARIES:
            self.assertEqual(self.command(*query, name, **arch_env).stdout.strip(), f"{name}-1.0_1")

        index(updated, "--replaces", " ".join(replaces))
        self.command(*install, "-u", METAPACKAGE, **arch_env)
        self.assertEqual(self.command(*query, METAPACKAGE, **arch_env).stdout.strip(), updated)
        self.assertEqual(self.command(*query, "keep", **arch_env).stdout.strip(), "keep-1.0_1")
        for name in BINARIES:
            self.assertNotEqual(self.command(*query, name, check=False, **arch_env).returncode, 0)


if __name__ == "__main__":
    unittest.main()
