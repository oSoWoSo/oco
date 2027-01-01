#!/usr/bin/env python3
"""Exercise the WebDAV client over real HTTP on an isolated loopback socket."""

import base64
import contextlib
import http.client
import importlib.util
import io
import os
from pathlib import Path
import socket
import tempfile
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from unittest.mock import patch
from xml.sax.saxutils import escape


HELPER = Path(__file__).resolve().parents[1] / 'tools/repository/webdav-transport.py'
REAL_ENV = {
    'SURFER_USER': 'fixture-user', 'SURFER_TOKEN': 'fixture-token',
    'SURF_CONNECT_TIMEOUT': '1', 'SURF_MAX_TIME': '1', 'SURF_DEADLINE': '2',
    'SURF_BACKOFF': '0.01', 'SURF_BACKOFF_MAX': '0.02',
}
AUTH = 'Basic ' + base64.b64encode(b'fixture-user:fixture-token').decode('ascii')
ARCH = '/testing/x86_64'
DAV_ARCH = '/_webdav' + ARCH
INDEX = ARCH + '/x86_64-repodata'
DAV_INDEX = '/_webdav' + INDEX


def multistatus(*entries):
    return ('<?xml version="1.0"?><d:multistatus xmlns:d="DAV:" xmlns:x="DAV:">'
            + ''.join(entries) + '</d:multistatus>').encode()


def entry(href, *, collection=False, status='200 OK'):
    kind = '<d:collection/>' if collection else ''
    return (f'<x:response><d:href>{escape(href)}</d:href><x:propstat>'
            f'<d:prop><x:resourcetype>{kind}</x:resourcetype></d:prop>'
            f'<x:status>HTTP/1.1 {status}</x:status></x:propstat></x:response>')


class Handler(BaseHTTPRequestHandler):
    protocol_version = 'HTTP/1.1'

    def reply(self, status, body=b'', *, headers=(), length=None, reason=None):
        self.send_response(status, reason)
        self.send_header('Connection', 'close')
        self.send_header('Content-Length', str(len(body) if length is None else length))
        for name, value in headers:
            self.send_header(name, value)
        self.end_headers()
        if body:
            self.wfile.write(body)

    def handle_dav(self):
        self.server.requests.append((self.command, self.path, self.headers))
        self.server.dispatch(self)

    do_PROPFIND = do_GET = do_PUT = do_MKCOL = do_DELETE = handle_dav

    def log_message(self, *_):
        pass


@contextlib.contextmanager
def dav_server(dispatch):
    with ThreadingHTTPServer(('127.0.0.1', 0), Handler) as server:
        server.requests = []
        server.dispatch = dispatch
        thread = threading.Thread(target=server.serve_forever, kwargs={'poll_interval': 0.01})
        thread.start()
        try:
            yield server
        finally:
            server.shutdown()
            thread.join()


class WebDAVTransportTest(unittest.TestCase):
    def setUp(self):
        self.assertTrue(HELPER.is_file(), 'direct WebDAV CLI has not been implemented')
        spec = importlib.util.spec_from_file_location('webdav_transport', HELPER)
        self.helper = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(self.helper)
        self.scratch = Path(self.enterContext(tempfile.TemporaryDirectory()))

    def cli(self, server, *argv, **env):
        def connect(host, *, timeout):
            self.assertEqual(host, 'repo.osowoso.org')
            return http.client.HTTPConnection(*server.server_address, timeout=timeout)

        out, err = io.StringIO(), io.StringIO()
        with (patch.dict(os.environ, REAL_ENV | env, clear=True),
              contextlib.redirect_stdout(out), contextlib.redirect_stderr(err)):
            code = self.helper.main([str(arg) for arg in argv], _connection_factory=connect)
        return code, out.getvalue(), err.getvalue()

    def methods(self, server):
        return [(method, target) for method, target, _ in server.requests]

    def test_list_is_architecture_scoped(self):
        listing = multistatus(
            entry(DAV_ARCH + '/', collection=True),
            entry(DAV_ARCH + '/one%20%2B%25.xbps'),
            entry(DAV_ARCH + '/folder.xbps/', collection=True),
            entry(DAV_ARCH + '/x86_64-repodata'),
        )
        with dav_server(lambda req: req.reply(207, listing)) as server:
            self.assertEqual(self.cli(server, 'list', ARCH), (0, 'one +%.xbps\n', ''))
            self.assertEqual(self.methods(server), [('PROPFIND', DAV_ARCH)])
            self.assertEqual(server.requests[0][2]['Depth'], '1')
            self.assertEqual(server.requests[0][2]['Authorization'], AUTH)

    def test_list_fails_closed(self):
        good = entry(DAV_ARCH + '/first.xbps')
        for label, status, listing in (
            ('malformed', 207, b'<not-xml'),
            ('not DAV', 207, b'<multistatus/>'),
            ('wrong channel', 207, multistatus(good, entry('/_webdav/x86_64/bad.xbps'))),
            ('descendant', 207, multistatus(good, entry(DAV_ARCH + '/sub/bad.xbps'))),
            ('entry failed', 207, multistatus(good, entry(DAV_ARCH + '/bad.xbps', status='404 Not Found'))),
            ('response failed', 207, multistatus(good, f'<d:response><d:href>{DAV_ARCH}/bad.xbps</d:href>'
                                                '<d:status>HTTP/1.1 403 Forbidden</d:status></d:response>')),
            ('duplicate href', 207, multistatus(good, entry(DAV_ARCH + '/f%69rst.xbps'))),
            ('multiple hrefs', 207, multistatus(good.replace('<x:propstat>', '<d:href>/bad</d:href><x:propstat>'))),
            ('missing type', 207, multistatus(good.replace('<x:resourcetype></x:resourcetype>', ''))),
            ('encoded slash', 207, multistatus(good, entry(DAV_ARCH + '/a%2fb.xbps'))),
            ('encoded newline', 207, multistatus(good, entry(DAV_ARCH + '/a%0Ab.xbps'))),
            ('invalid encoding', 207, multistatus(good, entry(DAV_ARCH + '/bad%FF.xbps'))),
            ('credential URL', 207, multistatus(good, entry('https://***@example.invalid' + DAV_ARCH))),
            ('foreign origin URL', 207, multistatus(good, entry('https://repo.osowoso.org.evil.invalid' + DAV_ARCH))),
            ('unauthorized', 401, b''),
            ('forbidden', 403, b''),
            ('unavailable', 503, b''),
        ):
            with self.subTest(label=label), dav_server(lambda req: req.reply(status, listing)) as server:
                code, out, err = self.cli(server, 'list', ARCH, SURF_DEADLINE='0.25')
                self.assertEqual((code, out), (2, ''))
                self.assertNotIn('fixture-token', err)
                self.assertIn('PROPFIND', err)
                if status == 503:
                    self.assertGreater(len(server.requests), 1)
                else:
                    self.assertEqual(len(server.requests), 1)

    def test_list_accepts_same_origin_absolute_hrefs(self):
        hrefs = multistatus(
            entry('https://repo.osowoso.org' + DAV_ARCH, collection=True),
            entry('https://repo.osowoso.org' + DAV_ARCH + '/first.xbps'),
        )
        with dav_server(lambda req: req.reply(207, hrefs)) as server:
            self.assertEqual(self.cli(server, 'list', ARCH), (0, 'first.xbps\n', ''))

    def test_empty_collection(self):
        for listing in (multistatus(), multistatus(entry(DAV_ARCH, collection=True))):
            with self.subTest(listing=listing), dav_server(lambda req: req.reply(207, listing)) as server:
                self.assertEqual(self.cli(server, 'list', ARCH), (0, '', ''))

    def test_missing_collection_is_empty(self):
        with dav_server(lambda req: req.reply(404, b'not XML')) as server:
            self.assertEqual(self.cli(server, 'list', ARCH), (0, '', ''))
            self.assertEqual(self.methods(server), [('PROPFIND', DAV_ARCH)])

    def test_get_reports_confirmed_missing_without_a_file(self):
        target = self.scratch / 'index'
        with dav_server(lambda req: req.reply(404)) as server:
            code, out, _ = self.cli(server, 'get', INDEX, target)
            self.assertEqual((code, out), (1, ''))
            self.assertEqual(list(self.scratch.iterdir()), [])
            self.assertEqual(self.methods(server), [('GET', DAV_INDEX)])

    def test_get_atomically_replaces_only_after_complete_read(self):
        target = self.scratch / 'index'
        target.write_bytes(b'old')
        seen = []

        def dispatch(req):
            seen.append(target.read_bytes())
            if len(seen) == 1:
                req.reply(200, b'par', length=8)
            else:
                req.reply(200, b'complete')

        with dav_server(dispatch) as server:
            self.assertEqual(self.cli(server, 'get', INDEX, target), (0, '', ''))
        self.assertEqual(seen, [b'old', b'old'])
        self.assertEqual(target.read_bytes(), b'complete')
        self.assertEqual(list(self.scratch.iterdir()), [target])

    def test_put_retries_without_exposing_partial_index(self):
        source = self.scratch / 'index'
        new_index = bytes(range(256)) * 32768
        source.write_bytes(new_index)
        old_index = b'old-complete-repodata'
        published = [old_index]
        uploads = []
        halfway, resume, finished = (threading.Event() for _ in range(3))
        result = []

        def dispatch(req):
            if req.command == 'GET':
                req.reply(200, published[0])
                return
            length = int(req.headers['Content-Length'])
            part = req.rfile.read(min(65536, length))
            uploads.append(part)
            if len(uploads) == 1:
                req.connection.shutdown(socket.SHUT_RDWR)
                req.close_connection = True
                return
            halfway.set()
            if resume.wait(timeout=3):
                uploads[-1] += req.rfile.read(length - len(part))
                if len(uploads[-1]) == length:
                    published[0] = uploads[-1]
                req.reply(204)

        with dav_server(dispatch) as server:
            def upload():
                try:
                    result.append(self.cli(server, 'put', source, INDEX,
                                           SURF_MAX_TIME='4', SURF_DEADLINE='5'))
                finally:
                    finished.set()

            def read_index():
                with contextlib.closing(http.client.HTTPConnection(*server.server_address, timeout=1)) as conn:
                    conn.request('GET', DAV_INDEX)
                    return conn.getresponse().read()

            writer = threading.Thread(target=upload, daemon=True)
            writer.start()
            try:
                self.assertTrue(halfway.wait(timeout=3), 'replacement did not reach its retry')
                self.assertEqual([read_index() for _ in range(3)], [old_index] * 3)
            finally:
                resume.set()
                writer.join(timeout=6)
            self.assertTrue(finished.is_set())
            self.assertEqual(result, [(0, '', '')])
            self.assertEqual(read_index(), new_index)
            self.assertEqual([path for method, path in self.methods(server) if method == 'PUT'], [DAV_INDEX] * 2)
        self.assertEqual(uploads, [new_index[:65536], new_index])

    def test_put_creates_missing_collections(self):
        source = self.scratch / 'package'
        source.write_bytes(b'package')
        collections = {'/_webdav/testing'}
        bodies = []
        remote = ARCH + '/one +%.xbps'
        encoded = DAV_ARCH + '/one%20%2B%25.xbps'

        def dispatch(req):
            if req.command == 'PUT':
                bodies.append(req.rfile.read(int(req.headers['Content-Length'])))
                req.reply(201 if DAV_ARCH in collections else 409)
            elif req.command == 'PROPFIND':
                if req.path in collections:
                    req.reply(207, multistatus(entry(req.path + '/', collection=True)))
                else:
                    req.reply(404)
            elif req.path in collections:
                req.reply(405)
            else:
                collections.add(req.path)
                req.reply(201)

        with dav_server(dispatch) as server:
            self.assertEqual(self.cli(server, 'put', source, remote), (0, '', ''))
            self.assertEqual(self.methods(server), [
                ('PUT', encoded), ('PROPFIND', DAV_ARCH), ('MKCOL', '/_webdav/testing'),
                ('PROPFIND', '/_webdav/testing'), ('MKCOL', DAV_ARCH), ('PUT', encoded),
            ])
            self.assertEqual([headers['Depth'] for method, _, headers in server.requests
                              if method == 'PROPFIND'], ['0', '0'])
        self.assertEqual(bodies, [b'package', b'package'])

    def test_put_does_not_create_after_unrelated_conflict(self):
        source = self.scratch / 'index'
        source.write_bytes(b'new')

        def dispatch(req):
            if req.command == 'PUT':
                req.reply(409)
            else:
                req.reply(207, multistatus(entry(DAV_ARCH, collection=True)))

        with dav_server(dispatch) as server:
            self.assertEqual(self.cli(server, 'put', source, INDEX)[0], 2)
            self.assertEqual(self.methods(server), [('PUT', DAV_INDEX), ('PROPFIND', DAV_ARCH)])

    def test_mkcol_405_requires_existing_collection(self):
        source = self.scratch / 'index'
        source.write_bytes(b'new')

        def dispatch(req):
            if req.command == 'PUT':
                req.reply(409)
            elif req.command == 'MKCOL':
                req.reply(405)
            elif req.path == DAV_ARCH:
                req.reply(404)
            else:
                req.reply(207, multistatus(entry('/_webdav/testing')))

        with dav_server(dispatch) as server:
            code, out, err = self.cli(server, 'put', source, INDEX)
            self.assertEqual((code, out), (2, ''))
            self.assertIn('PROPFIND /_webdav/testing', err)
            self.assertEqual(self.methods(server), [
                ('PUT', DAV_INDEX), ('PROPFIND', DAV_ARCH), ('MKCOL', '/_webdav/testing'),
                ('PROPFIND', '/_webdav/testing'),
            ])

    def test_delete_is_idempotent(self):
        statuses = iter((204, 404, 403))
        remote = ARCH + '/old.xbps.sig2'
        with dav_server(lambda req: req.reply(next(statuses))) as server:
            self.assertEqual(self.cli(server, 'delete', remote), (0, '', ''))
            self.assertEqual(self.cli(server, 'delete', remote), (0, '', ''))
            self.assertEqual(self.cli(server, 'delete', remote)[0], 2)
            self.assertEqual(self.methods(server), [('DELETE', DAV_ARCH + '/old.xbps.sig2')] * 3)

    def test_auth_failure_and_redirect_are_not_retried(self):
        with dav_server(lambda req: req.reply(200)) as destination:
            host, port = destination.server_address
            headers = [('Location', f'http://{host}:{port}/leak?secret=fixture-token')]
            for status in (401, 403, 307):
                with self.subTest(status=status), dav_server(
                    lambda req: req.reply(status, AUTH.encode(), headers=headers, reason=AUTH)
                ) as server:
                    code, out, err = self.cli(server, 'get', INDEX, self.scratch / 'index')
                    self.assertEqual((code, out), (2, ''))
                    self.assertIn(f'HTTP {status}', err)
                    self.assertNotIn(AUTH, err)
                    self.assertNotIn('fixture-token', err)
                    self.assertEqual(self.methods(server), [('GET', DAV_INDEX)])
                    self.assertEqual(server.requests[0][2]['Authorization'], AUTH)
            self.assertEqual(destination.requests, [])
            self.assertEqual(list(self.scratch.iterdir()), [])

    def test_invalid_remote_paths_never_reach_server(self):
        with dav_server(lambda req: req.reply(200)) as server:
            for remote in (ARCH, '/testing', '/aarch64/x86_64/old.xbps', '//other/x86_64/old.xbps',
                           '/testing/../x86_64/old.xbps', ARCH + '/sub/old.xbps', ARCH + '/website.html'):
                with self.subTest(remote=remote):
                    self.assertEqual(self.cli(server, 'delete', remote)[0], 2)
            self.assertEqual(server.requests, [])

    def test_retry_deadline_bounds_stalled_reads(self):
        release = threading.Event()
        target = self.scratch / 'index'
        target.write_bytes(b'old')

        def dispatch(req):
            req.send_response(200)
            req.send_header('Content-Length', '8')
            req.end_headers()
            req.wfile.write(b'par')
            release.wait(timeout=2)

        with dav_server(dispatch) as server:
            start = time.monotonic()
            try:
                code, out, err = self.cli(server, 'get', INDEX, target,
                                          SURF_MAX_TIME='0.12', SURF_DEADLINE='0.38')
                self.assertLess(time.monotonic() - start, 1.5)
            finally:
                release.set()
            self.assertEqual((code, out), (2, ''))
            self.assertIn('timed out', err)
            self.assertGreater(len(server.requests), 1)
        self.assertEqual(target.read_bytes(), b'old')
        self.assertEqual(list(self.scratch.iterdir()), [target])

    def test_put_creates_missing_channel_and_arch_collections(self):
        source = self.scratch / 'package'
        source.write_bytes(b'package')
        collections = set()

        def dispatch(req):
            if req.command == 'PUT':
                req.rfile.read(int(req.headers['Content-Length']))
                req.reply(201 if DAV_ARCH in collections else 409)
            elif req.command == 'PROPFIND':
                if req.path in collections:
                    req.reply(207, multistatus(entry(req.path + '/', collection=True)))
                else:
                    req.reply(404)
            elif req.path in collections:
                req.reply(405)
            else:
                collections.add(req.path)
                req.reply(201)

        with dav_server(dispatch) as server:
            self.assertEqual(self.cli(server, 'put', source, INDEX), (0, '', ''))
            self.assertEqual(self.methods(server), [
                ('PUT', DAV_INDEX), ('PROPFIND', DAV_ARCH), ('MKCOL', '/_webdav/testing'),
                ('MKCOL', DAV_ARCH), ('PUT', DAV_INDEX),
            ])
        self.assertEqual(collections, {'/_webdav/testing', DAV_ARCH})

    def test_large_put_early_rejection_is_terminal(self):
        source = self.scratch / 'large.xbps'
        source.write_bytes(b'A' * (16 * 1024 * 1024))

        def reject(status):
            def dispatch(req):
                req.send_response(status)
                req.send_header('Connection', 'close')
                req.send_header('Content-Length', '0')
                req.end_headers()
                req.close_connection = True
                with contextlib.suppress(OSError):
                    req.connection.shutdown(socket.SHUT_RDWR)
            return dispatch

        for status in (401, 403, 413):
            with self.subTest(status=status), dav_server(reject(status)) as server:
                start = time.monotonic()
                code, out, err = self.cli(
                    server, 'put', source, ARCH + '/large.x86_64.xbps',
                    SURF_DEADLINE='0.2', SURF_MAX_TIME='0.1',
                    SURF_BACKOFF='0.01', SURF_BACKOFF_MAX='0.02',
                )
                self.assertLess(time.monotonic() - start, 1.0)
                self.assertEqual((code, out), (2, ''))
                self.assertIn(f'HTTP {status}', err)
                self.assertEqual(self.methods(server), [('PUT', DAV_ARCH + '/large.x86_64.xbps')])

    def test_large_put_early_rejection_with_lingering_socket_is_terminal(self):
        source = self.scratch / 'lingering.xbps'
        source.write_bytes(b'A' * (32 * 1024 * 1024))

        def reject(status):
            def dispatch(req):
                if req.command != 'PUT':
                    req.reply(404)
                    return
                time.sleep(0.05)
                req.send_response(status)
                req.send_header('Connection', 'close')
                req.send_header('Content-Length', '0')
                req.end_headers()
                # Keep the socket open without reading the body so the client's
                # send blocks until its request deadline.
                time.sleep(0.5)
            return dispatch

        for status in (401, 403, 413):
            with self.subTest(status=status), dav_server(reject(status)) as server:
                start = time.monotonic()
                code, out, err = self.cli(
                    server, 'put', source, ARCH + '/large.x86_64.xbps',
                    SURF_DEADLINE='0.4', SURF_MAX_TIME='0.15',
                    SURF_BACKOFF='0.01', SURF_BACKOFF_MAX='0.02',
                )
                self.assertLess(time.monotonic() - start, 1.0)
                self.assertEqual((code, out), (2, ''))
                self.assertIn(f'HTTP {status}', err)
                self.assertEqual(
                    self.methods(server),
                    [('PUT', DAV_ARCH + '/large.x86_64.xbps')],
                )

    def test_large_put_early_409_does_not_retry_existing_parent(self):
        source = self.scratch / 'large.xbps'
        source.write_bytes(b'A' * (16 * 1024 * 1024))

        def dispatch(req):
            if req.command == 'PUT':
                req.send_response(409)
                req.send_header('Connection', 'close')
                req.send_header('Content-Length', '0')
                req.end_headers()
                req.close_connection = True
                with contextlib.suppress(OSError):
                    req.connection.shutdown(socket.SHUT_RDWR)
            else:
                req.reply(207, multistatus(entry(DAV_ARCH + '/', collection=True)))

        with dav_server(dispatch) as server:
            code, out, err = self.cli(
                server, 'put', source, ARCH + '/large.x86_64.xbps',
                SURF_DEADLINE='0.2', SURF_MAX_TIME='0.1',
                SURF_BACKOFF='0.01', SURF_BACKOFF_MAX='0.02',
            )
            self.assertEqual((code, out), (2, ''))
            self.assertIn('HTTP 409', err)
            self.assertEqual(self.methods(server), [
                ('PUT', DAV_ARCH + '/large.x86_64.xbps'), ('PROPFIND', DAV_ARCH),
            ])

    def test_zero_deadline_attempts_once_without_retries(self):
        target = self.scratch / 'zero-index'
        with dav_server(lambda req: req.reply(200, b'zero')) as server:
            self.assertEqual(self.cli(server, 'get', INDEX, target, SURF_DEADLINE='0'),
                             (0, '', ''))
            self.assertEqual(target.read_bytes(), b'zero')
            self.assertEqual(self.methods(server), [('GET', DAV_INDEX)])

        missing = self.scratch / 'zero-missing'
        with dav_server(lambda req: req.reply(404)) as server:
            code, out, err = self.cli(server, 'get', INDEX, missing, SURF_DEADLINE='0')
            self.assertEqual((code, out), (1, ''))
            self.assertIn('HTTP 404', err)
            self.assertFalse(missing.exists())
            self.assertEqual(self.methods(server), [('GET', DAV_INDEX)])

        listing = multistatus(
            entry(DAV_ARCH + '/', collection=True),
            entry(DAV_ARCH + '/pkg.x86_64.xbps'),
        )
        with dav_server(lambda req: req.reply(207, listing)) as server:
            self.assertEqual(self.cli(server, 'list', ARCH, SURF_DEADLINE='0'),
                             (0, 'pkg.x86_64.xbps\n', ''))
            self.assertEqual(self.methods(server), [('PROPFIND', DAV_ARCH)])

        with dav_server(lambda req: req.reply(404)) as server:
            self.assertEqual(self.cli(server, 'list', ARCH, SURF_DEADLINE='0'),
                             (0, '', ''))
            self.assertEqual(self.methods(server), [('PROPFIND', DAV_ARCH)])

        def drop(req):
            req.close_connection = True
            with contextlib.suppress(OSError):
                req.connection.shutdown(socket.SHUT_RDWR)

        with dav_server(drop) as server:
            code, out, err = self.cli(server, 'list', ARCH, SURF_DEADLINE='0',
                                      SURF_MAX_TIME='0.5')
            self.assertEqual((code, out), (2, ''))
            self.assertIn('PROPFIND', err)
            self.assertEqual(len(server.requests), 1)

    def test_zero_deadline_instant_timeout_terminates(self):
        target = self.scratch / 'instant'
        with dav_server(lambda req: req.reply(200, b'never')) as server:
            start = time.monotonic()
            code, out, err = self.cli(server, 'get', INDEX, target,
                                      SURF_DEADLINE='0', SURF_MAX_TIME='0')
            self.assertLess(time.monotonic() - start, 1.0)
            self.assertEqual((code, out), (2, ''))
            self.assertIn('timed out', err)
            self.assertEqual(server.requests, [])

    def test_put_and_delete_retry_transient_statuses(self):
        source = self.scratch / 'package'
        source.write_bytes(b'payload')
        delete_remote = ARCH + '/old.xbps.sig2'
        delete_dav = DAV_ARCH + '/old.xbps.sig2'

        for status in (408, 429, 500, 503):
            with self.subTest(status=status):
                counts = {'PUT': 0, 'DELETE': 0}
                bodies = []

                def dispatch(req):
                    counts[req.command] += 1
                    if req.command == 'PUT':
                        bodies.append(req.rfile.read(int(req.headers['Content-Length'])))
                        req.reply(201 if counts['PUT'] > 1 else status)
                    else:
                        req.reply(204 if counts['DELETE'] > 1 else status)

                with dav_server(dispatch) as server:
                    self.assertEqual(self.cli(server, 'put', source, INDEX,
                                              SURF_DEADLINE='1'), (0, '', ''))
                    self.assertEqual(self.cli(server, 'delete', delete_remote,
                                              SURF_DEADLINE='1'), (0, '', ''))
                    self.assertEqual(self.methods(server), [
                        ('PUT', DAV_INDEX), ('PUT', DAV_INDEX),
                        ('DELETE', delete_dav), ('DELETE', delete_dav),
                    ])
                self.assertEqual(bodies, [b'payload', b'payload'])

    def test_connection_closed_on_connect_and_setup_failures(self):
        class FakeConn:
            def __init__(self, error=None):
                self.error = error
                self.closed = False

            def connect(self):
                if self.error is not None:
                    raise self.error

            def close(self):
                self.closed = True

        for error in (OSError('boom'), TimeoutError('slow')):
            with self.subTest(error=type(error).__name__):
                fake = FakeConn(error)
                transport = self.helper.WebDAVTransport(
                    env=REAL_ENV,
                    connection_factory=lambda host, *, timeout: fake,
                )
                with self.assertRaises(self.helper._Retryable):
                    transport._send_request(
                        'GET', DAV_ARCH, request_deadline=time.monotonic() + 1,
                    )
                self.assertTrue(fake.closed)

        fake = FakeConn()
        transport = self.helper.WebDAVTransport(
            env=REAL_ENV,
            connection_factory=lambda host, *, timeout: fake,
        )

        def timeout(conn, method, path, deadline, resp=None):
            raise self.helper._Retryable(f'{method} {path} timed out', 'timeout')

        transport._set_socket_timeout = timeout
        with self.assertRaises(self.helper._Retryable):
            transport._send_request(
                'GET', DAV_ARCH, request_deadline=time.monotonic() + 1,
            )
        self.assertTrue(fake.closed)


if __name__ == '__main__':
    unittest.main()
