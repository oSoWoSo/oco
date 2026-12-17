#!/usr/bin/env python3
"""Tests for the package-update issue filing logic (tools/updates/feedsparser.py).

These cover the pieces that regressed when the autobump whitelist
(`src/autobump-pkgs`) was replaced by `config/autobump-blacklist`:
eligibility now follows `autobump-blacklist.sh` (blacklist + symlink
aliases) and stale `<!-- autobump:no -->` markers get repaired.
"""

import importlib.util
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock, patch


ROOT = Path(__file__).resolve().parents[1]
SPEC = importlib.util.spec_from_file_location(
    "feedsparser", ROOT / "tools" / "updates" / "feedsparser.py"
)
fs = None
_IMPORT_ERR = None
try:
    fs = importlib.util.module_from_spec(SPEC)
    SPEC.loader.exec_module(fs)
except ImportError as exc:
    _IMPORT_ERR = exc


def _skip_if_missing():
    if fs is None:
        raise unittest.SkipTest(
            f"feedparser unavailable: {_IMPORT_ERR}"
        )


def make_tree(top: Path, blacklist=(), symlinks=()) -> Path:
    """Build a fake OCO tree: srcpkgs/NAME/template, autobump-blacklist."""
    top = top / "oco"
    (top / "srcpkgs").mkdir(parents=True)
    for name in ("llama.cpp", "brave-browser-bin", "favnyr", "glaze"):
        pkg = top / "srcpkgs" / name
        pkg.mkdir()
        (pkg / "template").write_text(
            f"version=\"{name}\"\"\n", encoding="utf-8"
        )
    for name in symlinks:
        (top / "srcpkgs" / name).symlink_to(
            top / "srcpkgs" / "glaze"
        )
    (top / "config").mkdir()
    (top / "config" / "autobump-blacklist").write_text(
        "\n".join(blacklist) + "\n",
        encoding="utf-8",
    )
    return top


def make_issue(body):
    return {"state": "OPEN", "number": 1, "body": body, "url": "https://x/1"}


def _rmtree(path):
    import shutil
    shutil.rmtree(path, ignore_errors=True)


class BlacklistTests(unittest.TestCase):
    def setUp(self):
        _skip_if_missing()
        self._tmp = Path(tempfile.mkdtemp())
        self.addCleanup(_rmtree, self._tmp)
        self.top = make_tree(
            self._tmp,
            blacklist=("glaze", "notesnook"),
            symlinks=(),
        )
        fs.SRC_PKGS = self.top / "srcpkgs"
        fs.AUTOBUMP_BLACKLIST = self.top / "config" / "autobump-blacklist"

    def test_blacklist_loaded(self):
        self.assertIn(
            "glaze", fs.load_autobump_blacklist()
        )

    def test_eligible_not_blacklisted(self):
        self.assertTrue(
            fs.autobump_eligible("llama.cpp", fs.load_autobump_blacklist())
        )

    def test_ineligible_when_blacklisted(self):
        self.assertFalse(
            fs.autobump_eligible("glaze", fs.load_autobump_blacklist())
        )

    def test_ineligible_when_symlink_alias(self):
        import os
        (self.top / "srcpkgs" / "CRC-hyprland").symlink_to(
            self.top / "srcpkgs" / "glaze",
            target_is_directory=True,
        )
        self.assertTrue(fs.autobump_eligible("llama.cpp", set()))
        self.assertFalse(fs.autobump_eligible("CRC-hyprland", set()))


class MarkersTests(unittest.TestCase):
    def setUp(self):
        _skip_if_missing()
        self._tmp = Path(tempfile.mkdtemp())
        self.addCleanup(_rmtree, self._tmp)
        self.top = make_tree(self._tmp, blacklist=("glaze",))
        fs.SRC_PKGS = self.top / "srcpkgs"
        fs.AUTOBUMP_BLACKLIST = self.top / "config" / "autobump-blacklist"
        fs.DRY_RUN = False

    def test_make_body_head_up_only(self):
        body = fs.make_body(
            "llama.cpp",
            "0.9.0",
            "0.8.0",
            {"link": "https://github.com/ggml-org/llama.cpp/releases/tag/v0.9.0"},
            autobump=False,
        )
        self.assertIn(fs.AUTOBUMP_NO, body)
        self.assertIn("autobump-blacklist", body)

    def test_make_body_autobump_able(self):
        body = fs.make_body(
            "llama.cpp",
            "0.9.0",
            "0.8.0",
            {"link": "https://github.com/ggml-org/llama.cpp/releases/tag/v0.9.0"},
            autobump=True,
        )
        self.assertNotIn(fs.AUTOBUMP_NO, body)

    def test_sync_removes_stale_no(self):
        """A stale feed-only marker on an autobump-able template is dropped."""
        issue = make_issue(
            "**Upstream version:** `0.9.0`\n" + fs.AUTOBUMP_NO + "\n"
        )
        calls = []

        def fake_gh(args):
            calls.append(args)
            return '1\n'

        fs.run_gh = fake_gh
        self.assertTrue(fs.sync_issue_markers(issue, "llama.cpp", set()))
        self.assertNotIn(fs.AUTOBUMP_NO, calls[0][calls[0].index("--body") + 1])
        self.assertIn("issue", calls[0][0])

    def test_sync_adds_missing_no(self):
        """A blacklisted template whose open issue lacks the marker gets it."""
        issue = make_issue("**Upstream version:** `0.3.8`\n")
        calls = []

        def fake_gh(args):
            calls.append(args)
            return '1\n'

        fs.run_gh = fake_gh
        self.assertTrue(fs.sync_issue_markers(issue, "glaze", {"glaze"}))
        new_body = calls[0][calls[0].index("--body") + 1]
        self.assertIn(fs.AUTOBUMP_NO, new_body)

    def test_sync_noop_when_marker_matches(self):
        issue = make_issue(
            "**Upstream version:** `0.9.0`\n" + fs.AUTOBUMP_NO + "\n"
        )

        def fail_gh(_args):
            raise AssertionError("must not touch GitHub")

        fs.run_gh = fail_gh
        self.assertFalse(
            fs.sync_issue_markers(
                issue, "glaze", {"glaze"}
            )
        )


def make_pkg_issue(number, version, state="OPEN"):
    """Issue for the `llama.cpp` template carrying the standard markers."""
    return {
        "state": state,
        "number": number,
        "body": (
            "**Package:** `llama.cpp`\n"
            f"**Upstream version:** `{version}`\n"
            f"<!-- package-update:llama.cpp -->\n"
            f"<!-- upstream-version:{version} -->"
        ),
        "url": f"https://x/{number}",
    }


class SupersedeIssuesTests(unittest.TestCase):
    def setUp(self):
        _skip_if_missing()
        self._tmp = Path(tempfile.mkdtemp())
        self.addCleanup(_rmtree, self._tmp)
        self.top = make_tree(self._tmp)
        fs.SRC_PKGS = self.top / "srcpkgs"
        fs.AUTOBUMP_BLACKLIST = self.top / "config" / "autobump-blacklist"
        fs.DRY_RUN = False

    def test_keeps_one_and_closes_older_as_not_planned(self):
        """Only the newest open issue survives; older ones are obsolete."""
        keep = make_pkg_issue(2, "0.9.0")
        older = make_pkg_issue(1, "0.8.0")
        calls = []

        def fake_gh(args):
            calls.append(args)
            return ""

        fs.run_gh = fake_gh
        obsolete = fs.supersede_issues(
            [keep, older],
            "llama.cpp",
            keep,
        )

        self.assertEqual([issue["number"] for issue in obsolete], [1])
        self.assertEqual(len(calls), 1)
        close_args = calls[0]
        self.assertEqual(close_args[0], "issue")
        self.assertEqual(close_args[1], "close")
        self.assertIn("1", close_args)
        self.assertIn("--reason", close_args)
        self.assertEqual(
            close_args[close_args.index("--reason") + 1],
            "not planned",
        )

    def test_newest_issue_for_template_is_kept_even_when_not_newest_among_open(self):
        """The caller's keep_issue is preserved regardless of version."""
        keep = make_pkg_issue(1, "0.8.0")
        newer = make_pkg_issue(2, "0.9.0")
        calls = []

        def fake_gh(args):
            calls.append(args)
            return ""

        fs.run_gh = fake_gh
        obsolete = fs.supersede_issues(
            [keep, newer],
            "llama.cpp",
            keep,
        )

        self.assertEqual([issue["number"] for issue in obsolete], [2])
        self.assertEqual(len(calls), 1)

    def test_other_templates_and_closed_issues_are_left_alone(self):
        keep = make_pkg_issue(3, "0.9.0")
        older = make_pkg_issue(2, "0.8.0")
        closed = make_pkg_issue(1, "0.7.0", state="CLOSED")
        other_pkg = {
            "state": "OPEN",
            "number": 4,
            "body": (
                "**Package:** `glaze`\n"
                "**Upstream version:** `0.4.0`\n"
                "<!-- package-update:glaze -->\n"
                "<!-- upstream-version:0.4.0 -->"
            ),
            "url": "https://x/4",
        }
        calls = []

        def fake_gh(args):
            calls.append(args)
            return ""

        fs.run_gh = fake_gh
        obsolete = fs.supersede_issues(
            [keep, older, closed, other_pkg],
            "llama.cpp",
            keep,
        )

        self.assertEqual([issue["number"] for issue in obsolete], [2])
        self.assertEqual(len(calls), 1)
        self.assertIn("2", calls[0])

    def test_dry_run_closes_nothing(self):
        keep = make_pkg_issue(2, "0.9.0")
        older = make_pkg_issue(1, "0.8.0")
        fs.DRY_RUN = True

        def fail_gh(_args):
            raise AssertionError("must not touch GitHub")

        fs.run_gh = fail_gh
        obsolete = fs.supersede_issues(
            [keep, older],
            "llama.cpp",
            keep,
        )

        self.assertEqual([issue["number"] for issue in obsolete], [1])


class PackIssuesTests(unittest.TestCase):
    def setUp(self):
        _skip_if_missing()
        self.gh = Mock(return_value="https://github.com/test/repo/issues/42\n")

    def publish(self, updates, issues=()):
        fs.publish_pack_issues("test/repo", "package-update", {"cosmic": updates}, issues, self.gh)

    def test_two_feed_members_open_one_pack_issue(self):
        packages = ("cosmic-first", "cosmic-second")
        packs = {"cosmic": ["cosmic-*"]}
        current = {pkg: {"version": fs.XbpsVersion("1.0")} for pkg in packages}
        updates = {}
        for pkg, version in zip(packages, ("2.0", "2.1")):
            result = {"name": pkg, "version": fs.XbpsVersion(version), "version_text": version}
            with patch.object(fs, "find_packages_for_feed", return_value=([pkg], False)):
                fs.process_feed(result, current, {}, [], {}, set(), packs, updates)
        fs.publish_pack_issues("test/repo", "package-update", updates, [], self.gh)
        self.assertEqual(self.gh.call_count, 2)  # One create, then one label.
        create, label = [call.args[0] for call in self.gh.call_args_list]
        self.assertEqual(create[:6], ["issue", "create", "--repo", "test/repo", "--title", "cosmic"])
        self.assertIn("<!-- pack-update:cosmic -->", create[-1])
        self.assertIn("<!-- pack-member:cosmic-first 2.0 -->", create[-1])
        self.assertIn("<!-- pack-member:cosmic-second 2.1 -->", create[-1])
        self.assertEqual(label[-2:], ["--add-label", "package-update"])

    def test_open_pack_issue_is_reused_for_new_members_or_versions(self):
        issue = make_issue("<!-- pack-update:cosmic -->\n<!-- pack-member:cosmic-first 2.0 -->")
        self.publish({"cosmic-second": "2.1", "cosmic-first": "1.9"}, [issue])
        self.gh.assert_called_once()
        args = self.gh.call_args.args[0]
        self.assertEqual(args[:4], ["api", "repos/test/repo/issues/1", "--method", "PATCH"])
        self.assertIn("<!-- pack-member:cosmic-first 2.0 -->", args[-1])
        self.assertIn("<!-- pack-member:cosmic-second 2.1 -->", args[-1])

    def test_same_or_older_versions_do_not_edit_or_reopen_a_pack_issue(self):
        for state in ("OPEN", "CLOSED"):
            issue = make_issue("<!-- pack-update:cosmic -->\n<!-- pack-member:cosmic-first 2.0 -->")
            issue["state"] = state
            self.publish({"cosmic-first": "2.0"}, [issue])
            self.publish({"cosmic-first": "1.0"}, [issue])
            self.gh.assert_not_called()
        self.publish({"cosmic-first": "2.1"}, [issue])
        self.assertEqual(self.gh.call_args_list[0].args[0][:2], ["issue", "create"])

    def test_closer_requires_all_members_and_at_least_one_relevant_build(self):
        spec = importlib.util.spec_from_file_location(
            "close_issues", ROOT / "tools/updates/close-update-issues.py")
        closer = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(closer)
        requests = {"cosmic-first": "2.0", "cosmic-second": "2.1"}
        built = {"cosmic-first": {"2.1"}}
        self.assertIsNone(closer.pack_close_reason(requests, {"cosmic-second": "2.0"}, built, {}))
        self.assertIsNone(closer.pack_close_reason(requests, {"cosmic-second": "2.1"}, built,
                                                  {"cosmic-second": {"2.1"}}))
        self.assertIsNone(closer.pack_close_reason(requests, requests, {}, {}))
        self.assertEqual(closer.pack_close_reason(requests, {"cosmic-second": "2.1"}, built, {}),
                         "built all requested updates")


class FeedMatchingTests(unittest.TestCase):
    def setUp(self):
        _skip_if_missing()
        self._tmp = Path(tempfile.mkdtemp())
        self.addCleanup(_rmtree, self._tmp)

    def _write_opml(self, outlines):
        path = self._tmp / "feed.opml"
        path.write_text(
            '<?xml version="1.0" encoding="UTF-8"?>'
            '<opml version="2.0" xmlns:miniflux="https://miniflux.app/opml">'
            "<body><outline text=\"package-update\">"
            + "".join(outlines)
            + "</outline></body></opml>",
            encoding="utf-8",
        )
        return path

    def _add_templates(self, top, names, upstream):
        for name in names:
            pkg = top / "srcpkgs" / name
            pkg.mkdir(exist_ok=True)
            (pkg / "template").write_text(
                "version=1.0\n"
                f'distfiles="{upstream}/archive/v1.0.tar.gz"\n',
                encoding="utf-8",
            )

    def _feeds_for(self, outlines):
        old = fs.OPML_PATH
        fs.OPML_PATH = self._write_opml(outlines)
        self.addCleanup(setattr, fs, "OPML_PATH", old)
        return fs.load_feeds()

    def test_shared_url_outlines_only_match_their_own_package(self):
        top = make_tree(self._tmp)
        self._add_templates(
            top, ("opencode", "opencode2"),
            "https://github.com/anomalyco/opencode",
        )
        fs.SRC_PKGS = top / "srcpkgs"
        feeds = self._feeds_for([
            '<outline title="opencode" text="opencode" '
            'xmlUrl="https://github.com/anomalyco/opencode/tags.atom" '
            'htmlUrl="https://github.com/anomalyco/opencode/releases" '
            'miniflux:blocklistRules="EntryTitle=(?i)v2"/>',
            '<outline title="opencode2" text="opencode2" '
            'xmlUrl="https://github.com/anomalyco/opencode/tags.atom" '
            'htmlUrl="https://github.com/anomalyco/opencode/releases" '
            'miniflux:blocklistRules="EntryTitle=(?i)v1"/>',
        ])
        package_map = fs.build_package_map()
        by_name = {feed["name"]: feed for feed in feeds}
        self.assertEqual(
            fs.find_packages_for_feed(by_name["opencode"], package_map)[0],
            ["opencode"],
        )
        self.assertEqual(
            fs.find_packages_for_feed(by_name["opencode2"], package_map)[0],
            ["opencode2"],
        )

    def test_single_outline_still_matches_every_package_at_url(self):
        top = make_tree(self._tmp)
        self._add_templates(
            top, ("cosmic-desktop-full", "cosmic-desktop-minimal"),
            "https://github.com/pop-os/cosmic-epoch",
        )
        fs.SRC_PKGS = top / "srcpkgs"
        feeds = self._feeds_for([
            '<outline title="cosmic-desktop-full" text="cosmic-desktop-full" '
            'xmlUrl="https://github.com/pop-os/cosmic-epoch/tags.atom" '
            'htmlUrl="https://github.com/pop-os/cosmic-epoch/releases"/>',
        ])
        package_map = fs.build_package_map()
        self.assertEqual(
            fs.find_packages_for_feed(feeds[0], package_map)[0],
            ["cosmic-desktop-full", "cosmic-desktop-minimal"],
        )


    def test_alias_outline_still_matches_url_package(self):
        top = make_tree(self._tmp)
        self._add_templates(
            top, ("brave-browser-bin",),
            "https://github.com/brave/brave-browser",
        )
        (top / "srcpkgs" / "brave-origin-bin").symlink_to(
            top / "srcpkgs" / "brave-browser-bin"
        )
        fs.SRC_PKGS = top / "srcpkgs"
        feeds = self._feeds_for([
            '<outline title="brave-browser-bin" text="brave-browser-bin" '
            'xmlUrl="https://github.com/brave/brave-browser/tags.atom" '
            'htmlUrl="https://github.com/brave/brave-browser/releases"/>',
            '<outline title="brave-origin-bin" text="brave-origin-bin" '
            'xmlUrl="https://github.com/brave/brave-browser/tags.atom" '
            'htmlUrl="https://github.com/brave/brave-browser/releases"/>',
        ])
        package_map = fs.build_package_map()
        by_name = {feed["name"]: feed for feed in feeds}
        self.assertEqual(
            fs.find_packages_for_feed(by_name["brave-origin-bin"], package_map)[0],
            ["brave-browser-bin"],
        )


class CloseIssueStatsTests(unittest.TestCase):
    def setUp(self):
        _skip_if_missing()
        self._tmp = Path(tempfile.mkdtemp())
        self.addCleanup(_rmtree, self._tmp)
        self.top = make_tree(self._tmp)
        fs.SRC_PKGS = self.top / "srcpkgs"
        fs.AUTOBUMP_BLACKLIST = self.top / "config" / "autobump-blacklist"
        fs.DRY_RUN = False

    def test_closing_issue_bumps_close_counter(self):
        issue = make_pkg_issue(5, "1.0")
        calls = []

        def fake_gh(args):
            calls.append(args)
            return ""

        fs.run_gh = fake_gh
        stats = {
            "ok": 0, "update": 0, "create": 0, "sync": 0,
            "close": 0, "obsolete": 0, "skip": 0, "miss": 0, "error": 0,
        }
        result = {
            "name": "llama.cpp",
            "version": fs.XbpsVersion("1.0"),
            "version_text": "1.0",
        }
        repo = {
            "llama.cpp": {
                "name": "llama.cpp",
                "version": fs.XbpsVersion("1.0"),
                "version_text": "1.0",
            }
        }
        with patch.object(fs, "find_packages_for_feed", return_value=(["llama.cpp"], False)):
            fs.process_feed(result, repo, {}, [issue], stats, set(), {}, {})
        self.assertEqual(stats["close"], 1)
        self.assertEqual(stats["ok"], 1)
        self.assertEqual(calls[0][:2], ["issue", "close"])


if __name__ == "__main__":
    unittest.main(verbosity=2)