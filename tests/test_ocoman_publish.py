#!/usr/bin/env python3
"""Exercise `ocoman -p` with real XBPS data and local-only transports."""

import http.client
import http.server
import os
from pathlib import Path
from shlex import quote
import shutil
import subprocess
import sys
import tempfile
import threading
import unittest
from urllib.parse import quote as urlquote
from urllib.parse import unquote
from xml.sax.saxutils import escape

ROOT = Path(__file__).resolve().parents[1]
ARCH = "aarch64-musl"
CHANNEL = f"/testing/{ARCH}"
DAV_ROOT = f"/_webdav/testing/{ARCH}"
INDEX = f"{ARCH}-repodata"
GONE = f"gone-1.0_1.{ARCH}.xbps"
KEEP = f"keep-1.0_1.{ARCH}.xbps"
MISSING = [
    tool for tool in ("xbps-create", "xbps-rindex", "xbps-query", "xbps-uhelper", "openssl", "zstd")
    if not shutil.which(tool)
]


def surfer(args):
    """Store GET/PUT/DELETE effects in the fixture; never contact a host."""
    root = Path(os.environ["FIXTURE_ROOT"])
    with (root / "surfer-calls").open("a") as log:
        print(" ".join(args), file=log)
    remote = root / "remote"
    offered = root / "offered-index"
    mode = os.environ["FIXTURE_MODE"]
    verb, *params = args
    rel = params[-1].rstrip("/")
    if rel == CHANNEL:
        name = ""
    elif rel.startswith(CHANNEL + "/"):
        name = rel.removeprefix(CHANNEL + "/")
        if Path(name).name != name or name in (".", ".."):
            sys.exit(f"Not a fixture filename: {rel}")
    else:
        sys.exit(f"Not a fixture path: {rel}")
    path = remote / name

    def record(action):
        with (root / "calls").open("a") as log:
            print(action, file=log)

    if verb == "get" and params == [rel]:
        if not name:
            print("Entries:")
            for entry in sorted(remote.iterdir()):
                print(f"\t{CHANNEL}/{entry.name}")
        elif not path.is_file():
            print("No such file or directory")
            sys.exit(1)
        elif mode == "surfer-rc0-error-sig" and name.endswith(".sig2"):
            record(f"get {name}")
            print("<html>502 Bad Gateway</html>")
        elif mode == "wrong-signature" and name.endswith(".sig2"):
            record(f"get {name}")
            other = f"{KEEP}.sig2" if name != f"{KEEP}.sig2" else f"{GONE}.sig2"
            sys.stdout.buffer.write((remote / other).read_bytes())
        elif name == INDEX and offered.exists() and mode in ("failed-read", "invalid-read"):
            record("read-back failed")
            print("Failed to connect" if mode == "failed-read" else "<html>Gateway error</html>")
            sys.exit(int(mode == "failed-read"))
        else:
            record(f"get {name}")
            sys.stdout.buffer.write(path.read_bytes())
    elif verb == "put" and len(params) == 2 and params[1] == CHANNEL + "/":
        source = Path(params[0]).resolve(strict=True)
        source.relative_to(root / "tmp")
        record(f"put {source.name}")
        if source.name == INDEX:
            shutil.copyfile(source, offered)
            if mode == "stale-read":  # A successful CLI call that skipped overwriting the index.
                return
        shutil.copyfile(source, remote / source.name)
    elif verb == "del" and name and params == ["-y", rel]:
        record(f"del {name}")
        if name == os.environ.get("FIXTURE_FAILED_DELETE"):
            print("Failed to connect")
            sys.exit(1)
        path.unlink(missing_ok=True)  # Surfer's del treats 404 as success.
    else:
        sys.exit(f"Unexpected Surfer arguments: {args}")


def multistatus(*entries):
    return ('<?xml version="1.0" encoding="utf-8"?>'
            '<d:multistatus xmlns:d="DAV:">'
            + ''.join(entries) + '</d:multistatus>').encode()


def dav_entry(href, *, collection=False):
    kind = '<d:collection/>' if collection else ''
    return (f'<d:response><d:href>{escape(href)}</d:href><d:propstat>'
            f'<d:prop><d:resourcetype>{kind}</d:resourcetype></d:prop>'
            '<d:status>HTTP/1.1 200 OK</d:status></d:propstat></d:response>')


class DavHandler(http.server.BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def reply(self, status, body=b"", content_type="application/octet-stream"):
        self.send_response(status)
        self.send_header("Connection", "close")
        self.send_header("Content-Length", str(len(body)))
        if body or status not in (204, 404):
            self.send_header("Content-Type", content_type)
        self.end_headers()
        if body:
            self.wfile.write(body)

    def dispatch(self):
        self.server.owner.dav_request(self)

    do_PROPFIND = do_GET = do_PUT = do_MKCOL = do_DELETE = dispatch

    def log_message(self, *_):
        pass


@unittest.skipIf(MISSING, "real publisher fixture needs " + ", ".join(MISSING))
class PublishTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.checkout = self.root / "checkout"
        self.remote = self.root / "remote"
        self.prod_remote = self.root / "prod-remote"
        self.build = self.root / "build"
        self.index = self.remote / INDEX
        self.offered = self.root / "offered-index"
        self.calls = self.root / "calls"
        self.key = self.root / "fixture.pem"
        self.lock = threading.Lock()
        self.requests = []
        self.mode = "normal"
        self.failed_delete = ""
        self.uploaded_index = None
        for directory in (
            self.checkout / "tools/repository", self.checkout / "lib",
            self.checkout / "srcpkgs/keep", self.checkout / "srcpkgs/gone", self.remote,
            self.prod_remote, self.build, self.root / "bin", self.root / "home", self.root / "tmp",
            self.root / "payload", self.root / "query-root",
        ):
            directory.mkdir(parents=True, exist_ok=True)
        for relative in (
            "ocoman", "lib/oco-key.sh", "lib/pkg-helpers.sh", "lib/website.sh",
            "tools/repository/repodata-list.py", "tools/repository/repodata-strip.py",
            "tools/repository/repodata-dump.py", "tools/repository/repodata-clean-stage.py",
            "tools/repository/verify-xbps-signature.py",
        ):
            shutil.copyfile(ROOT / relative, self.checkout / relative)
        tools_dir = self.checkout / "tools/repository"
        shutil.copyfile(ROOT / "tools/repository/webdav-transport.py",
                        tools_dir / "webdav-transport-real.py")
        (tools_dir / "webdav-transport.py").write_text(
            "#!/usr/bin/env python3\n"
            "import http.client\n"
            "import importlib.util\n"
            "import os\n"
            "import pathlib\n"
            "import sys\n"
            "spec = importlib.util.spec_from_file_location(\n"
            "    'webdav_transport_real', pathlib.Path(__file__).with_name('webdav-transport-real.py'))\n"
            "helper = importlib.util.module_from_spec(spec)\n"
            "spec.loader.exec_module(helper)\n"
            "port = int(os.environ['FIXTURE_DAV_PORT'])\n"
            "token = os.environ.get('SURFER_TOKEN', '')\n"
            "if token and any(token in arg for arg in sys.argv[1:]):\n"
            "    raise SystemExit('credentials must not appear on the helper command line')\n"
            "def connect(host, *, timeout):\n"
            "    if host != helper.PRODUCTION_HOST:\n"
            "        raise RuntimeError('unexpected WebDAV origin')\n"
            "    return http.client.HTTPConnection('127.0.0.1', port, timeout=timeout)\n"
            "sys.exit(helper.main(_connection_factory=connect))\n"
        )
        executable = self.root / "bin/surfer"
        driver = quote(str(Path(__file__).resolve()))
        executable.write_text(
            f"#!/usr/bin/env bash\nexec {quote(sys.executable)} {driver} --surfer \"$@\"\n"
        )
        executable.chmod(0o700)
        (self.root / "surfer-calls").write_text("")
        self.server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), DavHandler)
        self.server.owner = self
        self.thread = threading.Thread(
            target=self.server.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True,
        )
        self.thread.start()
        self.addCleanup(self.stop_server)
        self.env = {
            "PATH": f"{executable.parent}:{os.environ['PATH']}", "HOME": str(self.root / "home"),
            "LC_ALL": "C", "NO_COLOR": "1", "TMPDIR": str(self.root / "tmp"),
            "FIXTURE_ROOT": str(self.root), "FIXTURE_DAV_PORT": str(self.server.server_address[1]),
            "ARCH": ARCH, "BUILDDIR": str(self.build),
            "SURF_PATH_PREFIX": "testing", "SURF_SKIP_PRUNE": "1", "SURF_PURGE_PACKAGES": "gone",
            "SURFER_USER": "fixture", "SURFER_TOKEN": "fixture-token", "SURF_DEADLINE": "0",
        }
        self.xbps_env = dict(self.env, XBPS_ARCH=ARCH, XBPS_TARGET_ARCH=ARCH)
        self.command("openssl", "genrsa", "-out", self.key, "2048")
        self.command("openssl", "rsa", "-in", self.key, "-pubout",
                     "-out", self.checkout / "oco-public.pem")
        for pkgver in ("gone-1.0_1", "keep-1.0_1"):
            self.create_package(pkgver, self.remote)
        self.index_packages(GONE, KEEP)

    def stop_server(self):
        self.server.shutdown()
        self.thread.join(timeout=5)
        self.server.server_close()

    def record(self, action):
        with self.lock:
            with self.calls.open("a") as log:
                print(action, file=log)

    def dav_path(self, kind, name=None):
        base = DAV_ROOT if kind == "testing" else f"/_webdav/{ARCH}"
        if name is None:
            return base + "/"
        return base + "/" + urlquote(name, safe="")

    def resolve_dav(self, raw):
        path = raw.split("?", 1)[0]
        if not path.startswith("/_webdav/"):
            return None
        rest = unquote(path[len("/_webdav/"):]).rstrip("/")
        parts = rest.split("/")
        if parts[:2] == ["testing", ARCH]:
            root, kind, names = self.remote, "testing", parts[2:]
        elif parts[:1] == [ARCH]:
            root, kind, names = self.prod_remote, "production", parts[1:]
        else:
            return None
        if len(names) > 1:
            return None
        return root, kind, (names[0] if names else None)

    def dav_request(self, handler):
        with self.lock:
            self.requests.append((handler.command, handler.path))
        resolved = self.resolve_dav(handler.path)
        if resolved is None:
            handler.reply(404)
            return
        root, kind, name = resolved
        if handler.command == "PROPFIND":
            if name is not None or not root.is_dir():
                handler.reply(404)
                return
            entries = [dav_entry(self.dav_path(kind), collection=True)]
            if root.is_dir():
                for entry in sorted(root.iterdir(), key=lambda path: path.name):
                    if entry.is_file():
                        entries.append(dav_entry(self.dav_path(kind, entry.name)))
            handler.reply(207, multistatus(*entries), "application/xml; charset=utf-8")
        elif handler.command == "GET":
            if name is None:
                handler.reply(404)
                return
            path = root / name
            if not path.is_file():
                handler.reply(404)
                return
            mode = self.mode if kind == "testing" else "normal"
            if name == INDEX and self.offered.exists() and mode in ("failed-read", "invalid-read"):
                self.record("read-back failed")
                if mode == "failed-read":
                    handler.reply(500)
                else:
                    handler.reply(200, b"<html>Gateway error</html>", "text/html")
                return
            if mode == "dav-html-signature" and name.endswith(".sig2"):
                self.record(f"get {name}")
                handler.reply(200, b"<html>502 Bad Gateway</html>", "text/html")
                return
            if mode == "wrong-signature" and name.endswith(".sig2"):
                self.record(f"get {name}")
                other = f"{KEEP}.sig2" if name != f"{KEEP}.sig2" else f"{GONE}.sig2"
                handler.reply(200, (self.remote / other).read_bytes())
                return
            if mode == "repair-fail-archive" and name.endswith(".xbps"):
                self.record(f"get {name}")
                handler.reply(500)
                return
            if mode == "repair-empty-archive" and name.endswith(".xbps"):
                self.record(f"get {name}")
                handler.reply(200)
                return
            if mode == "repair-fail-signature" and name.endswith(".sig2"):
                self.record(f"get {name}")
                handler.reply(500)
                return
            if mode == "repair-auth-signature" and name.endswith(".sig2"):
                self.record(f"get {name}")
                handler.reply(401)
                return
            if mode == "repair-empty-signature" and name.endswith(".sig2"):
                self.record(f"get {name}")
                handler.reply(200)
                return
            if mode == "repair-missing-signature" and name.endswith(".sig2"):
                self.record(f"get {name}")
                handler.reply(404)
                return
            self.record(f"get {name}")
            handler.reply(200, path.read_bytes())
        elif handler.command == "PUT":
            if name is None or not root.is_dir():
                handler.reply(409)
                return
            length = int(handler.headers.get("Content-Length", "0"))
            body = handler.rfile.read(length)
            self.record(f"put {name}")
            if kind == "testing" and name == INDEX:
                self.uploaded_index = body
                self.offered.write_bytes(body)
                if self.mode == "stale-read":  # A successful PUT that skipped overwriting the index.
                    handler.reply(204)
                    return
            (root / name).write_bytes(body)
            handler.reply(204)
        elif handler.command == "DELETE":
            if name is None:
                handler.reply(405)
                return
            self.record(f"del {name}")
            path = root / name
            if not path.is_file():
                handler.reply(404)
                return
            if kind == "testing" and name == self.failed_delete:
                handler.reply(500)
                return
            path.unlink()
            handler.reply(204)
        elif handler.command == "MKCOL":
            if name is not None:
                handler.reply(405)
                return
            if root.is_dir():
                handler.reply(405)
                return
            root.mkdir(parents=True, exist_ok=True)
            handler.reply(201)
        else:
            handler.reply(405)

    def command(self, *args, cwd=None):
        result = subprocess.run(
            args, cwd=cwd or self.root, env=self.xbps_env, text=True, capture_output=True,
            timeout=30,
        )
        self.assertEqual(result.returncode, 0, f"{args[0]}:\n{result.stdout}{result.stderr}")
        return result.stdout

    def create_package(self, pkgver, directory):
        payload = self.root / "payload"
        (payload / "example").write_text(pkgver + "\n")
        self.command("xbps-create", "-A", ARCH, "-n", pkgver, "-s", "fixture package", payload,
                     cwd=directory)
        self.command("xbps-rindex", "-S", "--privkey", self.key, f"{pkgver}.{ARCH}.xbps",
                     cwd=directory)

    def index_packages(self, *names, directory=None):
        target = directory or self.remote
        self.command("xbps-rindex", "-a", *names, cwd=target)
        self.command("xbps-rindex", "-s", "--privkey", self.key, "--signedby", "Fixture",
                     target)

    def publish(self, mode="normal", failed_delete="", transport=None, **env_overrides):
        self.offered.unlink(missing_ok=True)
        self.uploaded_index = None
        with self.lock:
            self.calls.write_text("")
            self.requests.clear()
        self.mode = mode
        self.failed_delete = failed_delete
        env = dict(self.env, PRIV_KEY=self.key.read_text(), FIXTURE_MODE=mode,
                   FIXTURE_FAILED_DELETE=failed_delete)
        if transport is not None:
            env["SURF_PACKAGE_TRANSPORT"] = transport
        env.update(env_overrides)
        result = subprocess.run(
            ["sh", "./ocoman", "-p"], cwd=self.checkout, env=env,
            capture_output=True, text=True, timeout=30,
        )
        self.assertNotIn("fixture-token", result.stdout + result.stderr,
                         "credentials leaked into publication output")
        return result, self.calls.read_text().splitlines()

    def request_summary(self):
        with self.lock:
            return list(self.requests)

    def assert_no_surfer(self):
        self.assertEqual((self.root / "surfer-calls").read_text(), "",
                         "surfer CLI must not be executed by the WebDAV package path")
        self.assertFalse((self.root / "home/.surfer.json").exists(),
                         "WebDAV package path must not write ~/.surfer.json")

    def advertised(self, repository=None):
        output = self.command(
            "xbps-query", "-i", "-r", self.root / "query-root",
            "--repository", repository or self.remote, "-R", "-s", "",
        )
        return {line.split()[1] for line in output.splitlines()}

    def assert_package_files(self, *names):
        self.assertEqual(
            {p.name for p in self.remote.iterdir()},
            {INDEX, *names, *(name + ".sig2" for name in names)},
        )

    def assert_purged(self):
        self.assert_package_files(KEEP)
        self.assertEqual(self.advertised(), {"keep-1.0_1"})

    def make_depleted_index(self):
        for pkgver in ("extra1-1.0_1", "extra2-1.0_1"):
            self.create_package(pkgver, self.remote)
        self.index.unlink()
        Path(str(self.index) + ".sig2").unlink(missing_ok=True)
        self.index_packages(GONE)

    def test_default_webdav_publish_and_purge(self):
        fresh = f"fresh-1.0_1.{ARCH}.xbps"
        self.assertNotIn("SURF_PACKAGE_TRANSPORT", self.env)
        self.create_package("fresh-1.0_1", self.build)
        result, calls = self.publish(SURF_PURGE_PACKAGES="")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assert_no_surfer()
        self.assertNotIn("fixture-token", result.stdout + result.stderr)
        self.assertEqual(calls[0], f"get {INDEX}")
        self.assertEqual(calls[-1], f"get {INDEX}")
        index_put = calls.index(f"put {INDEX}")
        package_puts = [i for i, call in enumerate(calls)
                        if call.startswith("put ") and call != f"put {INDEX}"]
        self.assertTrue(package_puts, calls)
        self.assertLess(max(package_puts), index_put)
        self.assertIn(f"put {fresh}", calls)
        self.assertIn(f"put {fresh}.sig2", calls)
        self.assertEqual(calls[index_put + 1], f"get {INDEX}")
        self.assertFalse([call for call in calls if call.startswith("del ")], calls)
        self.assertEqual(self.advertised(), {"gone-1.0_1", "keep-1.0_1", "fresh-1.0_1"})
        self.assertEqual(self.index.read_bytes(), self.uploaded_index)
        self.assertEqual(self.index.read_bytes(), self.offered.read_bytes())
        self.assert_package_files(GONE, KEEP, fresh)

        for path in self.build.glob(f"fresh-*.{ARCH}.xbps*"):
            path.unlink()
        result, calls = self.publish()
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assert_no_surfer()
        self.assertNotIn("fixture-token", result.stdout + result.stderr)
        self.assertEqual(calls[:3], [f"get {INDEX}", f"put {INDEX}", f"get {INDEX}"])
        self.assertCountEqual(calls[3:], [f"del {GONE}.sig2", f"del {GONE}"])
        self.assertEqual(self.index.read_bytes(), self.uploaded_index)
        self.assertEqual(self.index.read_bytes(), self.offered.read_bytes())
        self.assertEqual(self.advertised(), {"keep-1.0_1", "fresh-1.0_1"})
        self.assert_package_files(KEEP, fresh)

    def test_unknown_package_transport_is_rejected_before_signing_or_network(self):
        result, calls = self.publish(transport="bogus")
        self.assertNotEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("SURF_PACKAGE_TRANSPORT", result.stdout + result.stderr)
        self.assertEqual(calls, [])
        self.assertEqual(self.request_summary(), [])
        self.assert_no_surfer()

    def test_stale_readback_leaves_archive_and_signature(self):
        before = self.index.read_bytes()
        result, calls = self.publish("stale-read")
        self.assertNotEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assert_no_surfer()
        self.assertEqual(calls[:3], [f"get {INDEX}", f"put {INDEX}", f"get {INDEX}"])
        self.assertEqual(self.index.read_bytes(), before)
        self.assertNotEqual(self.offered.read_bytes(), before)
        self.assertEqual(self.advertised(), {"gone-1.0_1", "keep-1.0_1"})
        self.assertEqual(calls[3:], [], result.stdout + result.stderr)
        self.assert_package_files(GONE, KEEP)

        result, _ = self.publish()
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assert_no_surfer()
        self.assert_purged()

    def test_read_failure_in_index_repair_stops_publication(self):
        self.make_depleted_index()
        old_index = self.index.read_bytes()
        before = {path.name for path in self.remote.iterdir()}
        for mode in (
            "repair-fail-archive", "repair-empty-archive",
            "repair-fail-signature", "repair-auth-signature", "repair-empty-signature",
        ):
            with self.subTest(mode=mode):
                result, calls = self.publish(mode)
                self.assertNotEqual(result.returncode, 0, result.stdout + result.stderr)
                self.assert_no_surfer()
                self.assertIn(f"get {INDEX}", calls)
                self.assertFalse([call for call in calls
                                  if call.startswith(("put ", "del "))], calls)
                self.assertEqual(self.index.read_bytes(), old_index)
                self.assertEqual({path.name for path in self.remote.iterdir()}, before)

        result, calls = self.publish("repair-missing-signature", SURF_PURGE_PACKAGES="")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assert_no_surfer()
        self.assertEqual(self.advertised(),
                         {"gone-1.0_1", "keep-1.0_1", "extra1-1.0_1", "extra2-1.0_1"})
        self.assert_package_files(GONE, KEEP, f"extra1-1.0_1.{ARCH}.xbps",
                                  f"extra2-1.0_1.{ARCH}.xbps")
        self.assertIn(f"put {INDEX}", calls)

    def assert_repair_rejects_bad_signature(self, mode, transport=None):
        self.make_depleted_index()
        old_index = self.index.read_bytes()
        before = {path.name: path.read_bytes() for path in self.remote.iterdir()}
        before_signatures = {name: data for name, data in before.items()
                             if name.endswith(".sig2")}
        result, calls = self.publish(mode, transport=transport)
        self.assertNotEqual(result.returncode, 0, result.stdout + result.stderr)
        if transport == "surfer":
            self.assertNotEqual((self.root / "surfer-calls").read_text(), "",
                                "surfer fallback must have been exercised")
        else:
            self.assert_no_surfer()
        self.assertIn(f"get {INDEX}", calls)
        self.assertIn("invalid signature", result.stdout + result.stderr)
        self.assertFalse([call for call in calls
                          if call.startswith(("put ", "del "))], calls)
        self.assertEqual(self.index.read_bytes(), old_index)
        self.assertEqual({path.name: path.read_bytes() for path in self.remote.iterdir()},
                         before)
        self.assertEqual(
            {path.name: path.read_bytes() for path in self.remote.glob("*.sig2")},
            before_signatures,
        )

    def assert_valid_signature_passes_repair(self, transport=None):
        self.make_depleted_index()
        result, calls = self.publish(SURF_PURGE_PACKAGES="", transport=transport)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        if transport == "surfer":
            self.assertNotEqual((self.root / "surfer-calls").read_text(), "",
                                "surfer fallback must have been exercised")
        else:
            self.assert_no_surfer()
        self.assertEqual(self.advertised(),
                         {"gone-1.0_1", "keep-1.0_1", "extra1-1.0_1", "extra2-1.0_1"})
        self.assert_package_files(GONE, KEEP, f"extra1-1.0_1.{ARCH}.xbps",
                                  f"extra2-1.0_1.{ARCH}.xbps")
        self.assertIn(f"put {INDEX}", calls)

    def test_repair_rejects_surfer_error_page_signature_before_upload(self):
        self.assert_repair_rejects_bad_signature("surfer-rc0-error-sig", "surfer")

    def test_repair_rejects_webdav_html_signature_before_upload(self):
        self.assert_repair_rejects_bad_signature("dav-html-signature")

    def test_repair_rejects_wrong_signature_webdav(self):
        self.assert_repair_rejects_bad_signature("wrong-signature")

    def test_repair_rejects_wrong_signature_surfer(self):
        self.assert_repair_rejects_bad_signature("wrong-signature", "surfer")

    def test_valid_fixture_signature_passes_repair_webdav(self):
        self.assert_valid_signature_passes_repair()

    def test_valid_fixture_signature_passes_repair_surfer(self):
        self.assert_valid_signature_passes_repair("surfer")

    def test_failed_archive_delete_can_retry(self):
        result, calls = self.publish(failed_delete=GONE)
        self.assertNotEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assert_no_surfer()
        self.assertEqual(calls[:3], [f"get {INDEX}", f"put {INDEX}", f"get {INDEX}"])
        self.assertIn(f"del {GONE}.sig2", calls)
        self.assertIn(f"del {GONE}", calls)
        self.assertEqual(self.advertised(), {"keep-1.0_1"})
        self.assertTrue((self.remote / GONE).is_file())
        self.assertFalse((self.remote / f"{GONE}.sig2").exists())
        self.assertEqual(self.index.read_bytes(), self.uploaded_index)

        result, calls = self.publish()
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assert_no_surfer()
        self.assert_purged()
        self.assertIn(f"del {GONE}.sig2", calls)
        self.assertIn(f"del {GONE}", calls)

    def test_publication_does_not_change_other_channel(self):
        other = f"other-1.0_1.{ARCH}.xbps"
        self.create_package("other-1.0_1", self.remote)
        self.index.unlink()
        Path(str(self.index) + ".sig2").unlink(missing_ok=True)
        self.index_packages(GONE, KEEP, other)
        self.create_package("prod-1.0_1", self.prod_remote)
        self.index_packages(f"prod-1.0_1.{ARCH}.xbps", directory=self.prod_remote)
        prod_before = {path.name: path.read_bytes() for path in self.prod_remote.iterdir()}

        result, _ = self.publish()
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assert_no_surfer()
        self.assertEqual(self.advertised(), {"keep-1.0_1", "other-1.0_1"})
        self.assert_package_files(KEEP, other)
        self.assertEqual({path.name: path.read_bytes() for path in self.prod_remote.iterdir()},
                         prod_before)
        requests = self.request_summary()
        self.assertTrue(requests)
        for method, path in requests:
            self.assertTrue(path == DAV_ROOT or path.startswith(DAV_ROOT + "/"),
                            f"{method} {path} escaped the testing channel")

    def test_purge_only_verifies_new_index_before_deleting_and_retries_idempotently(self):
        result, calls = self.publish(transport="surfer")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assert_purged()
        self.assertEqual(self.index.read_bytes(), self.offered.read_bytes())
        read_back = [f"get {INDEX}", f"put {INDEX}", f"get {INDEX}"]
        self.assertEqual(calls[:3], read_back)
        self.assertCountEqual(calls[3:], [f"del {GONE}", f"del {GONE}.sig2"])

        result, calls = self.publish(transport="surfer")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assert_purged()
        self.assertEqual(calls, read_back)

    def test_purge_removes_signature_orphan_without_archive(self):
        for transport in (None, "surfer"):
            with self.subTest(transport=transport or "webdav"):
                if transport is not None:
                    self.create_package("gone-1.0_1", self.remote)
                    self.index_packages(GONE, KEEP)
                (self.remote / GONE).unlink()
                result, calls = self.publish(transport=transport)
                self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
                self.assertIn(f"del {GONE}.sig2", calls)
                self.assert_purged()

    def test_stale_index_left_live_by_silently_skipped_upload_never_deletes(self):
        before = self.index.read_bytes()
        result, calls = self.publish("stale-read", transport="surfer")
        self.assertEqual(calls[:3], [f"get {INDEX}", f"put {INDEX}", f"get {INDEX}"])
        self.assertEqual(self.index.read_bytes(), before)
        self.assertNotEqual(self.offered.read_bytes(), before)
        self.assertEqual(self.advertised(), {"gone-1.0_1", "keep-1.0_1"})
        with self.subTest("no cleanup"):
            self.assertEqual(calls[3:], [], result.stdout + result.stderr)
            self.assert_package_files(GONE, KEEP)
        with self.subTest("failure exit"):
            self.assertNotEqual(result.returncode, 0, result.stdout + result.stderr)

    def test_failed_or_invalid_read_back_never_deletes_and_can_retry(self):
        for mode in ("failed-read", "invalid-read"):
            with self.subTest(mode=mode):
                result, calls = self.publish(mode, transport="surfer")
                self.assertEqual(calls, [f"get {INDEX}", f"put {INDEX}", "read-back failed"])
                self.assert_package_files(GONE, KEEP)
                self.assertEqual(self.advertised(), {"keep-1.0_1"})
                self.assertNotEqual(result.returncode, 0, result.stdout + result.stderr)
        result, _ = self.publish(transport="surfer")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assert_purged()

    def test_build_artifact_cannot_reintroduce_explicitly_purged_package(self):
        self.create_package("gone-2.0_1", self.build)
        result, calls = self.publish(transport="surfer")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assert_purged()
        self.assertNotIn(f"put gone-2.0_1.{ARCH}.xbps", calls)

    def test_failed_cleanup_is_reported_and_leaves_file_for_retry(self):
        result, calls = self.publish(failed_delete=f"{GONE}.sig2", transport="surfer")
        self.assertIn(f"del {GONE}.sig2", calls)
        self.assertEqual(self.advertised(), {"keep-1.0_1"})
        with self.subTest("failure exit"):
            self.assertNotEqual(result.returncode, 0, result.stdout + result.stderr)
        with self.subTest("still discoverable for retry"):
            self.assert_package_files(GONE, KEEP)
        result, _ = self.publish(transport="surfer")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assert_purged()

    def test_retry_cleans_an_unadvertised_archive_after_its_signature_is_gone(self):
        result, _ = self.publish(failed_delete=GONE, transport="surfer")
        self.assertNotEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertTrue((self.remote / GONE).is_file())
        self.assertFalse((self.remote / f"{GONE}.sig2").exists())
        result, _ = self.publish(transport="surfer")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assert_purged()

    def test_stale_equal_count_index_blocks_old_version_cleanup(self):
        self.env["SURF_PURGE_PACKAGES"] = ""
        self.create_package("keep-2.0_1", self.build)
        replacement = f"keep-2.0_1.{ARCH}.xbps"
        result, calls = self.publish("stale-read", transport="surfer")
        self.assertNotEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertNotIn(f"del {KEEP}", calls)
        self.assertNotIn(f"del {KEEP}.sig2", calls)
        self.assertEqual(self.advertised(), {"gone-1.0_1", "keep-1.0_1"})
        self.assert_package_files(GONE, KEEP, replacement)

        result, calls = self.publish(failed_delete=f"{KEEP}.sig2", transport="surfer")
        self.assertIn(f"del {KEEP}.sig2", calls)
        self.assertNotEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(self.advertised(), {"gone-1.0_1", "keep-2.0_1"})
        self.assert_package_files(GONE, KEEP, replacement)

        result, _ = self.publish(transport="surfer")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(self.advertised(), {"gone-1.0_1", "keep-2.0_1"})
        self.assert_package_files(GONE, replacement)

    def test_purge_matches_literal_name_without_deleting_other_advertised_files(self):
        dotted = f"gone.pkg-1.0_1.{ARCH}.xbps"
        survivor = f"gonexpkg-1.0_1.{ARCH}.xbps"
        for name in ("gone.pkg-1.0_1", "gonexpkg-1.0_1"):
            self.create_package(name, self.remote)
        self.index_packages(dotted, survivor)
        self.env["SURF_PURGE_PACKAGES"] = "gonexpkg"
        result, _ = self.publish(transport="surfer")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(self.advertised(), {"gone-1.0_1", "gone.pkg-1.0_1", "keep-1.0_1"})
        self.assert_package_files(GONE, KEEP, dotted)


if __name__ == "__main__":
    if sys.argv[1:2] == ["--surfer"]:
        surfer(sys.argv[2:])
    else:
        unittest.main()
