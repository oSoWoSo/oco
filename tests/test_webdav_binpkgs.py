#!/usr/bin/env python3
"""Exercise the opt-in builder mount without touching a shared repository."""
from contextlib import contextmanager
import fcntl
import os
from pathlib import Path
import shutil
import signal
import socket
import subprocess
import tempfile
import time
import unittest
from urllib.request import urlopen

ROOT = Path(__file__).resolve().parents[1]
WRAPPER = ROOT / "tools/build/with-webdav-binpkgs.sh"


def isolated_env():
    env = {key: value for key, value in os.environ.items() if not key.startswith("RCLONE_")}
    return dict(env, RCLONE_CONFIG=os.devnull,
                NO_PROXY="127.0.0.1", no_proxy="127.0.0.1")


class WebdavBinpkgsTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.hostdir = self.root / "hostdir"
        self.mount = self.hostdir / "binpkgs/webdav"
        self.mount.mkdir(parents=True)

    def run_wrapper(self, *args):
        return subprocess.run(["bash", str(WRAPPER), *map(str, args)],
                              capture_output=True, text=True, timeout=10, env=isolated_env())

    def test_requires_an_explicit_named_remote_and_path(self):
        for remote in ("", "-remote", "canary:", ":webdav:"):
            with self.subTest(remote=remote):
                result = self.run_wrapper(remote, self.hostdir, "--", "true", "pkg")
                self.assertNotEqual(result.returncode, 0)
                self.assertIn("named rclone remote and a directory", result.stderr)

    def test_refuses_to_hide_existing_packages(self):
        package = self.mount / "existing.xbps"
        package.write_text("keep me")
        result = self.run_wrapper("canary:x86_64", self.hostdir, "--", "true", "pkg")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("mount point is not empty", result.stderr)
        self.assertEqual(package.read_text(), "keep me")

    def test_refuses_a_symlink_lock_without_truncating_its_target(self):
        target = self.root / "keep"
        target.write_text("keep me")
        (self.hostdir / ".webdav-binpkgs.lock").symlink_to(target)
        result = self.run_wrapper("canary:x86_64", self.hostdir, "--", "true", "pkg")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("lock file must not be a symbolic link", result.stderr)
        self.assertEqual(target.read_text(), "keep me")

    def test_refuses_repository_and_hostdir_options_before_setup(self):
        new_hostdir = self.root / "not-created"
        for options in (("-H", "other", "pkg"), ("-Hother", "pkg"),
                        ("pkg", "-r", "other"), ("-vrOTHER", "pkg"),
                        ("-sHother", "pkg"), ("-H=other", "pkg")):
            with self.subTest(options=options):
                result = self.run_wrapper("canary:x86_64", new_hostdir, "--", "true", *options)
                self.assertNotEqual(result.returncode, 0)
                self.assertIn("wrapper supplies -H and -r", result.stderr)
                self.assertFalse(new_hostdir.exists())

    def test_refuses_arguments_xbps_src_would_reparse(self):
        for hostdir, options in ((self.hostdir, ("-m", "path -r other", "pkg")),
                                 (self.root / "unsafe;path", ("pkg",))):
            with self.subTest(hostdir=hostdir, options=options):
                result = self.run_wrapper("canary:x86_64", hostdir, "--", "true", *options)
                self.assertNotEqual(result.returncode, 0)
                self.assertIn("unsafe", result.stderr)
                self.assertFalse((hostdir / ".webdav-binpkgs.lock").exists())

    def test_refuses_directory_paths_that_can_select_the_remote_root(self):
        for remote in ("canary:.", "canary:..", "canary:x86_64/..", "canary:x86_64/../.."):
            with self.subTest(remote=remote):
                result = self.run_wrapper(remote, self.hostdir, "--", "true", "pkg")
                self.assertNotEqual(result.returncode, 0)
                self.assertIn("named rclone remote and a directory", result.stderr)

    def test_refuses_symlink_cache_or_log(self):
        for name in (".webdav-cache", ".webdav-rclone.log"):
            with self.subTest(name=name):
                hostdir = self.root / (name + "-host")
                hostdir.mkdir()
                link = hostdir / name
                link.symlink_to(self.root / "outside")
                result = self.run_wrapper("canary:x86_64", hostdir, "--", "true", "pkg")
                self.assertNotEqual(result.returncode, 0)
                self.assertIn("symbolic link", result.stderr)
                self.assertFalse(link.exists())


@unittest.skipUnless(os.environ.get("OCO_TEST_WEBDAV_MOUNT") == "1",
                     "requires local FUSE, rclone and XBPS tools")
class WebdavLoopbackTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.hostdir = self.root / "hostdir"
        self.mount = self.hostdir / "binpkgs/webdav"
        self.export = self.root / "export"
        self.repo = self.export / "x86_64"
        self.repo.mkdir(parents=True)
        (self.repo / "ready").write_text("ready\n")
        with socket.socket() as sock:
            sock.bind(("127.0.0.1", 0))
            self.port = sock.getsockname()[1]
        self.url = f"http://127.0.0.1:{self.port}"
        self.run_dir = self.root / "tmp"
        self.run_dir.mkdir()
        self.env = isolated_env()
        self.env.update(XBPS_TARGET_ARCH="x86_64", TMPDIR=str(self.run_dir),
                        RCLONE_CONFIG_CANARY_TYPE="webdav", RCLONE_CONFIG_CANARY_URL=self.url,
                        OCO_WEBDAV_UPLOAD_TIMEOUT="8")
        self.addCleanup(self.unmount_leftover)

    def unmount_leftover(self):
        if self.is_mounted():
            subprocess.run(["fusermount3", "-uz", str(self.mount)], timeout=5, check=True)

    def is_mounted(self):
        return subprocess.run(["mountpoint", "-q", str(self.mount)], timeout=3).returncode == 0

    def assert_clean(self):
        self.assertFalse(self.is_mounted())
        self.assertEqual(list(self.run_dir.iterdir()), [])
        with (self.hostdir / ".webdav-binpkgs.lock").open("a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)

    def read_remote(self, name, timeout=5):
        with urlopen(f"{self.url}/x86_64/{name}", timeout=timeout) as response:
            return response.read()

    @contextmanager
    def serve(self, *options):
        server = subprocess.Popen(["rclone", "serve", "webdav", *options, str(self.export),
                                   "--addr", f"127.0.0.1:{self.port}"], env=self.env,
                                  stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        try:
            deadline = time.monotonic() + 5
            while time.monotonic() < deadline:
                try:
                    self.read_remote("ready", timeout=0.5)
                    break
                except OSError:
                    if server.poll() is not None:
                        self.fail(f"WebDAV fixture server exited: {server.returncode}")
                    time.sleep(0.1)
            else:
                self.fail("WebDAV fixture server did not start")
            yield
        finally:
            server.terminate()
            try:
                server.wait(timeout=5)
            except subprocess.TimeoutExpired:
                server.kill()
                server.wait(timeout=5)

    def build_script(self, body):
        command = self.root / "build-fixture"
        command.write_text("#!/usr/bin/env bash\nset -euo pipefail\n" + body)
        command.chmod(0o700)
        return command

    @contextmanager
    def wrapper(self, *args):
        with subprocess.Popen(["bash", str(WRAPPER), "canary:x86_64", str(self.hostdir),
                               "--", *map(str, args)], env=self.env, stdout=subprocess.PIPE,
                              stderr=subprocess.PIPE, text=True, start_new_session=True) as proc:
            try:
                yield proc
            finally:
                if proc.poll() is None:
                    os.killpg(proc.pid, signal.SIGTERM)
                    try:
                        proc.communicate(timeout=6)
                    except subprocess.TimeoutExpired:
                        os.killpg(proc.pid, signal.SIGKILL)
                        proc.communicate(timeout=5)

    def run_wrapper(self, *args, timeout=20):
        with self.wrapper(*args) as proc:
            try:
                stdout, stderr = proc.communicate(timeout=timeout)
            except subprocess.TimeoutExpired:
                self.fail(f"wrapper did not finish in {timeout}s: {self.rclone_log()}")
            return subprocess.CompletedProcess(proc.args, proc.returncode, stdout, stderr)

    def rclone_log(self):
        log = self.hostdir / ".webdav-rclone.log"
        return log.read_text() if log.exists() else ""

    def test_reads_dependency_and_writes_xbps_index_through_webdav(self):
        contents = self.root / "contents"
        contents.mkdir()
        (contents / "test-file").write_text("disposable\n")
        subprocess.run(["xbps-create", "-A", "x86_64", "-n", "fixture-dep-1.0_1",
                        "-s", "fixture dependency", str(contents)], cwd=self.repo,
                       env=self.env, timeout=10, check=True)
        subprocess.run(["xbps-rindex", "-a", "fixture-dep-1.0_1.x86_64.xbps"],
                       cwd=self.repo, env=self.env, timeout=10, check=True)
        command = self.build_script('''
[[ $1 == -H && $3 == -r && $4 == webdav && $5 == pkg && $7 == -vA && $8 == x86_64 ]]
cd "$2/binpkgs/$4"
xbps-query --ignore-conf-repos -i -M -R --repository="$PWD" -p pkgver fixture-dep
xbps-create -A x86_64 -n fixture-child-1.0_1 -D 'fixture-dep>=1.0_1' -s 'fixture child' "$6"
xbps-rindex -a fixture-child-1.0_1.x86_64.xbps
''')
        with self.serve():
            result = self.run_wrapper(command, "pkg", contents, "-vA", "x86_64")
            diagnostics = result.stdout + result.stderr + self.rclone_log()
            self.assertEqual(result.returncode, 0, diagnostics)
            self.assertIn("fixture-dep-1.0_1", result.stdout)
            self.assertEqual(sorted(p.name for p in self.repo.iterdir()), [
                "fixture-child-1.0_1.x86_64.xbps", "fixture-dep-1.0_1.x86_64.xbps", "ready",
                "x86_64-repodata",
            ], diagnostics)
            verify = self.root / "readback"
            verify.mkdir()
            for name in ("fixture-child-1.0_1.x86_64.xbps", "x86_64-repodata"):
                (verify / name).write_bytes(self.read_remote(name))
            query = subprocess.run([
                "xbps-query", "--ignore-conf-repos", "-i", "-M", "-R",
                f"--repository={verify}", "-p", "pkgver,run_depends", "fixture-child",
            ], env=self.env, text=True, capture_output=True, timeout=10)
            self.assertEqual(query.returncode, 0, diagnostics + query.stderr)
            self.assertIn("fixture-child-1.0_1", query.stdout)
            self.assertIn("fixture-dep>=1.0_1", query.stdout)
            payload = subprocess.run([
                "xbps-query", "--ignore-conf-repos", "-i", "-M", "-R",
                f"--repository={verify}", "--cat=/test-file", "fixture-child",
            ], env=self.env, capture_output=True, timeout=10)
            self.assertEqual(payload.returncode, 0, payload.stderr)
            self.assertEqual(payload.stdout, b"disposable\n")
        self.assert_clean()

    def test_failed_upload_is_bounded_and_cache_replays_before_next_build(self):
        command = self.build_script('printf pending > "$2/binpkgs/$4/pending"\nexit 42\n')
        with self.serve("--read-only"):
            result = self.run_wrapper(command, "pkg", timeout=16)
            self.assertEqual(result.returncode, 1, result.stderr + self.rclone_log())
            self.assertIn("42", result.stderr)
            self.assertIn("cache retained", result.stderr)
            self.assertFalse((self.repo / "pending").exists())
            self.assertIn(b"pending", [p.read_bytes() for p in
                                       (self.hostdir / ".webdav-cache").rglob("pending")])
            self.assert_clean()
            result = self.run_wrapper("false", "pkg", timeout=16)
            self.assertIn("previous WebDAV uploads", result.stderr)
            self.assert_clean()
        with self.serve():
            # Inspect the real server, not the contents rclone serves from its cache.
            command = self.build_script('''
[[ $(cat "$6") == pending ]]
printf finished > "$2/binpkgs/$4/finished"
exit 42
''')
            result = self.run_wrapper(command, "pkg", self.repo / "pending")
            self.assertEqual(result.returncode, 42, result.stderr + self.rclone_log())
            self.assertEqual(self.read_remote("pending"), b"pending")
            self.assertEqual(self.read_remote("finished"), b"finished")
            self.assert_clean()

    def test_term_stops_the_build_and_releases_the_mount(self):
        command = self.build_script('''
trap 'echo stopped > "$6"; exit 0' TERM
printf interrupted > "$2/binpkgs/$4/interrupted"
echo ready > "$6"
sleep 60 &
wait
''')
        marker = self.root / "status"
        with self.serve(), self.wrapper(command, "pkg", marker) as proc:
            deadline = time.monotonic() + 8
            while not marker.exists() and proc.poll() is None and time.monotonic() < deadline:
                time.sleep(0.05)
            self.assertTrue(marker.exists(), self.rclone_log())
            competing = self.run_wrapper("true", "pkg", timeout=5)
            self.assertNotEqual(competing.returncode, 0)
            self.assertIn("another WebDAV build", competing.stderr)
            proc.terminate()  # Signal only the wrapper, not its process group.
            try:
                _, stderr = proc.communicate(timeout=8)
            except subprocess.TimeoutExpired:
                self.fail("wrapper did not stop its build and unmount after SIGTERM")
            self.assertEqual(proc.returncode, 143, stderr)
            self.assertEqual(marker.read_text(), "stopped\n")
            self.assert_clean()
            recovered = self.run_wrapper("true", "pkg")
            self.assertEqual(recovered.returncode, 0, recovered.stderr + self.rclone_log())
            self.assertEqual(self.read_remote("interrupted"), b"interrupted")
            self.assert_clean()

    def test_unmount_failure_is_reported_and_mount_is_detached(self):
        # Stall the explicit graceful unmount, while allowing real FUSE setup
        # and a lazy detach if needed. No remote or mount is mocked here.
        fusermount = shutil.which("fusermount3")
        stubs = self.root / "stubs"
        stubs.mkdir()
        stub = stubs / "fusermount3"
        stub.write_text(f'#!/bin/sh\n[ "$1" != -u ] || exec sleep 60\nexec "{fusermount}" "$@"\n')
        stub.chmod(0o700)
        self.env["PATH"] = str(stubs) + os.pathsep + self.env["PATH"]
        with self.serve():
            result = self.run_wrapper("true", "pkg", timeout=15)
            self.assertEqual(result.returncode, 1, result.stderr + self.rclone_log())
            self.assertIn("could not unmount", result.stderr)
            self.assert_clean()

    def test_mount_failure_does_not_run_build(self):
        command = self.build_script('touch "$6"\n')
        marker = self.root / "ran"
        result = self.run_wrapper(command, "pkg", marker)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("could not mount", result.stderr)
        self.assertFalse(marker.exists())
        self.assert_clean()

    def test_term_during_mount_startup_leaves_no_mount_or_run_directory(self):
        # Accept the backend request but do not answer; this puts the real
        # rclone child in startup with no ready mount to unmount yet.
        with socket.socket() as listener:
            listener.bind(("127.0.0.1", self.port))
            listener.listen()
            listener.settimeout(8)
            with self.wrapper("true", "pkg") as proc:
                connection, _ = listener.accept()
                with connection:
                    proc.terminate()
                    try:
                        _, stderr = proc.communicate(timeout=8)
                    except subprocess.TimeoutExpired:
                        self.fail("wrapper did not stop pending mount startup after SIGTERM")
                self.assertEqual(proc.returncode, 143, stderr)
                self.assert_clean()


if __name__ == "__main__":
    unittest.main()
