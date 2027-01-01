#!/usr/bin/env python3
"""Direct HTTPS WebDAV transport for package publication.

The deployed CLI has a fixed production origin.  Tests use the private
``_connection_factory`` argument to inject a loopback HTTP connection.
"""

from __future__ import annotations

import base64
import contextlib
import http.client
import math
import os
from pathlib import Path
import re
import select
import socket
import ssl
import sys
import tempfile
import time
from typing import BinaryIO, Callable, Iterator, Mapping, Optional, Sequence
from urllib.parse import quote, unquote, urlsplit
import xml.etree.ElementTree as ET


PRODUCTION_ORIGIN = 'https://repo.osowoso.org'
_PRODUCTION_URL = urlsplit(PRODUCTION_ORIGIN)
PRODUCTION_HOST = _PRODUCTION_URL.hostname
WEBDAV_ROOT = '/_webdav'
ARCHITECTURES = frozenset(('x86_64', 'aarch64', 'x86_64-musl', 'aarch64-musl'))
_CHANNELS = frozenset(('', 'testing'))
_DAV_NS = 'DAV:'
_DAV = '{' + _DAV_NS + '}'
_MAX_XML_BYTES = 16 * 1024 * 1024
# Once response readiness is observed, give header parsing a small bounded
# grace even if the request deadline expired while a large body was sending.
# This does not extend retry deadlines or response-body reads.
_EARLY_RESPONSE_GRACE = 0.25
_CONTROL_OR_SPACE = re.compile(r'[\x00-\x20\x7f]')
_CONTROL = re.compile(r'[\x00-\x1f\x7f]')
_STATUS_RE = re.compile(r'HTTP/\d+(?:\.\d+)?\s+([0-9]{3})(?:\s+[^\r\n]*)?')


class WebDAVError(Exception):
    """Base error with a sanitized message suitable for stderr."""


class AuthenticationError(WebDAVError):
    """HTTP 401/403 or missing credentials."""


class MissingResource(WebDAVError):
    """Confirmed missing GET target (CLI exit status 1)."""


class ProtocolError(WebDAVError):
    """Invalid response, TLS verification failure, or invalid remote path."""


class TransportTimeout(WebDAVError):
    """The retry deadline or a request deadline expired."""


class TransportFailure(WebDAVError):
    """A bounded retry sequence exhausted without a definitive response."""


class _Retryable(Exception):
    def __init__(self, message: str, kind: str = 'transport') -> None:
        super().__init__(message)
        self.message = message
        self.kind = kind


class _RetryConfig:
    __slots__ = ('connect_timeout', 'max_time', 'deadline', 'backoff', 'backoff_max')

    def __init__(
        self,
        connect_timeout: float,
        max_time: float,
        deadline: float,
        backoff: float,
        backoff_max: float,
    ) -> None:
        self.connect_timeout = connect_timeout
        self.max_time = max_time
        self.deadline = deadline
        self.backoff = backoff
        self.backoff_max = backoff_max


def _env_number(env: Mapping[str, str], name: str, default: float) -> float:
    raw = env.get(name, str(default))
    try:
        value = float(raw)
    except (TypeError, ValueError):
        raise ProtocolError(f'invalid {name}') from None
    if not math.isfinite(value) or value < 0:
        raise ProtocolError(f'invalid {name}')
    return value


def _connection_default(host: str, *, timeout: float) -> http.client.HTTPSConnection:
    if _PRODUCTION_URL.scheme != 'https' or host != PRODUCTION_HOST:
        raise ProtocolError('invalid production WebDAV origin')
    return http.client.HTTPSConnection(
        host,
        timeout=timeout,
        context=ssl.create_default_context(),
    )


def _quote_component(component: str) -> str:
    return quote(component, safe='', encoding='utf-8', errors='strict')


def _validate_filename(arch: str, name: str) -> None:
    if not name or name in ('.', '..'):
        raise ProtocolError('invalid remote file name')
    if _CONTROL.search(name):
        raise ProtocolError('invalid remote file name')
    if any(ch in name for ch in '/\\?#'):
        raise ProtocolError('invalid remote file name')
    if name.endswith('.xbps') or name.endswith('.xbps.sig2'):
        return
    if name in (f'{arch}-repodata', f'{arch}-repodata.sig2'):
        return
    raise ProtocolError('unsupported remote file type')


def _parse_remote(remote: str, *, directory: bool) -> tuple[str, str, Optional[str]]:
    if not isinstance(remote, str) or not remote.startswith('/') or remote.startswith('//'):
        raise ProtocolError('invalid remote path')
    if remote.endswith('/'):
        raise ProtocolError('invalid remote path')
    if any(ch in remote for ch in '\\?#') or _CONTROL.search(remote):
        raise ProtocolError('invalid remote path')
    segments = remote[1:].split('/')
    if any(seg in ('', '.', '..') for seg in segments):
        raise ProtocolError('invalid remote path')
    if segments[0] == 'testing':
        if len(segments) not in (2, 3):
            raise ProtocolError('invalid remote path')
        channel, arch, names = 'testing', segments[1], segments[2:]
    else:
        if len(segments) not in (1, 2):
            raise ProtocolError('invalid remote path')
        channel, arch, names = '', segments[0], segments[1:]
    if arch not in ARCHITECTURES:
        raise ProtocolError('invalid remote path')
    if not names:
        if not directory:
            raise ProtocolError('expected a remote file')
        return channel, arch, None
    if directory or len(names) != 1:
        raise ProtocolError('invalid remote path')
    _validate_filename(arch, names[0])
    return channel, arch, names[0]


def _dav_collection_path(channel: str, arch: str) -> str:
    parts = [WEBDAV_ROOT, channel, arch] if channel else [WEBDAV_ROOT, arch]
    return '/'.join(parts)


def _dav_path(channel: str, arch: str, name: Optional[str] = None) -> str:
    base = _dav_collection_path(channel, arch)
    if name is None:
        return base
    return base + '/' + _quote_component(name)


def _expected_components(channel: str, arch: str) -> tuple[str, ...]:
    return (channel, arch) if channel else (arch,)


def _decode_href_segment(raw: str) -> str:
    if not raw or raw in ('.', '..'):
        raise ProtocolError('invalid DAV href')
    index = 0
    while index < len(raw):
        if raw[index] == '%':
            if index + 2 >= len(raw) or not re.fullmatch(
                r'[0-9A-Fa-f]{2}', raw[index + 1:index + 3],
            ):
                raise ProtocolError('invalid DAV href')
            index += 3
        else:
            if ord(raw[index]) <= 0x20 or ord(raw[index]) == 0x7f:
                raise ProtocolError('invalid DAV href')
            index += 1
    try:
        decoded = unquote(raw, encoding='utf-8', errors='strict')
    except UnicodeDecodeError:
        raise ProtocolError('invalid DAV href') from None
    if decoded in ('', '.', '..') or _CONTROL.search(decoded):
        raise ProtocolError('invalid DAV href')
    if any(ch in decoded for ch in '/\\?#'):
        raise ProtocolError('invalid DAV href')
    return decoded


def _parse_href(href: Optional[str]) -> tuple[tuple[str, ...], bool]:
    if not href or href != href.strip():
        raise ProtocolError('invalid DAV href')
    if any(ch in href for ch in '\\?#') or _CONTROL_OR_SPACE.search(href):
        raise ProtocolError('invalid DAV href')
    if href.startswith('//'):
        raise ProtocolError('DAV href outside WebDAV root')
    try:
        parsed = urlsplit(href)
        if parsed.scheme or parsed.netloc:
            if (
                parsed.scheme.lower() != 'https'
                or parsed.hostname != PRODUCTION_HOST
                or parsed.port not in (None, 443)
                or parsed.username is not None
                or parsed.password is not None
                or parsed.query
                or parsed.fragment
            ):
                raise ProtocolError('DAV href outside WebDAV root')
            href = parsed.path
    except ValueError:
        raise ProtocolError('invalid DAV href') from None
    if not href.startswith(WEBDAV_ROOT):
        raise ProtocolError('DAV href outside WebDAV root')
    if href == WEBDAV_ROOT:
        return (), False
    if not href.startswith(WEBDAV_ROOT + '/'):
        raise ProtocolError('invalid DAV href')
    trailing = href.endswith('/')
    path = href[1:-1] if trailing else href[1:]
    raw_segments = path.split('/')
    if raw_segments[0] != '_webdav' or any(seg == '' for seg in raw_segments):
        raise ProtocolError('invalid DAV href')
    decoded = tuple(_decode_href_segment(seg) for seg in raw_segments[1:])
    return decoded, trailing


def _parse_http_status(text: Optional[str]) -> int:
    if not text:
        raise ProtocolError('invalid DAV status')
    match = _STATUS_RE.fullmatch(text.strip())
    if not match:
        raise ProtocolError('invalid DAV status')
    return int(match.group(1))


def _parse_multistatus(
    body: bytes,
    *,
    label: str,
) -> list[tuple[tuple[str, ...], bool, bool]]:
    if len(body) > _MAX_XML_BYTES:
        raise ProtocolError(f'{label} failed: DAV response too large')
    if b'<!doctype' in body.lower() or b'<!entity' in body.lower():
        raise ProtocolError(f'{label} failed: invalid DAV XML')
    try:
        root = ET.fromstring(body)
    except ET.ParseError:
        raise ProtocolError(f'{label} failed: invalid DAV XML') from None
    if root.tag != _DAV + 'multistatus':
        raise ProtocolError(f'{label} failed: invalid DAV multistatus')
    entries: list[tuple[tuple[str, ...], bool, bool]] = []
    seen = set()
    for child in list(root):
        if child.tag in (_DAV + 'response', _DAV + 'sync-token', _DAV + 'responsedescription'):
            continue
        raise ProtocolError(f'{label} failed: invalid DAV multistatus')
    for response in root.findall(_DAV + 'response'):
        children = list(response)
        allowed = {
            _DAV + 'href', _DAV + 'propstat', _DAV + 'status',
            _DAV + 'error', _DAV + 'responsedescription',
        }
        if any(child.tag not in allowed for child in children):
            raise ProtocolError(f'{label} failed: invalid DAV response')
        hrefs = [child for child in children if child.tag == _DAV + 'href']
        if len(hrefs) != 1:
            raise ProtocolError(f'{label} failed: ambiguous DAV href')
        href_text = hrefs[0].text or ''
        try:
            decoded, trailing = _parse_href(href_text)
        except ProtocolError as exc:
            raise ProtocolError(f'{label} failed: {exc}') from None
        if decoded in seen:
            raise ProtocolError(f'{label} failed: duplicate DAV href')
        seen.add(decoded)

        statuses = [child for child in children if child.tag == _DAV + 'status']
        if len(statuses) > 1:
            raise ProtocolError(f'{label} failed: ambiguous DAV status')
        for status_element in statuses:
            code = _parse_http_status(status_element.text)
            if not 200 <= code < 300:
                raise ProtocolError(f'{label} failed: DAV entry HTTP {code}')
        propstats = [child for child in children if child.tag == _DAV + 'propstat']
        if not propstats:
            raise ProtocolError(f'{label} failed: DAV entry missing properties')
        resourcetypes = []
        for propstat in propstats:
            ps_children = list(propstat)
            ps_allowed = {
                _DAV + 'prop', _DAV + 'status', _DAV + 'error',
                _DAV + 'responsedescription',
            }
            if any(child.tag not in ps_allowed for child in ps_children):
                raise ProtocolError(f'{label} failed: invalid DAV propstat')
            ps_statuses = [child for child in ps_children if child.tag == _DAV + 'status']
            props = [child for child in ps_children if child.tag == _DAV + 'prop']
            if len(ps_statuses) != 1 or len(props) != 1:
                raise ProtocolError(f'{label} failed: invalid DAV propstat')
            code = _parse_http_status(ps_statuses[0].text)
            if not 200 <= code < 300:
                raise ProtocolError(f'{label} failed: DAV entry HTTP {code}')
            prop_resourcetypes = [
                child for child in list(props[0]) if child.tag == _DAV + 'resourcetype'
            ]
            if len(prop_resourcetypes) > 1:
                raise ProtocolError(f'{label} failed: ambiguous DAV resource type')
            resourcetypes.extend(prop_resourcetypes)
        if len(resourcetypes) != 1:
            raise ProtocolError(f'{label} failed: DAV entry missing resource type')
        resourcetype = resourcetypes[0]
        is_collection = any(
            child.tag == _DAV + 'collection' for child in list(resourcetype)
        )
        entries.append((decoded, trailing, is_collection))
    return entries


def _validate_listing_entries(
    entries: Sequence[tuple[tuple[str, ...], bool, bool]],
    expected: tuple[str, ...],
    arch: str,
    label: str,
    *,
    include_signatures: bool = False,
) -> list[str]:
    packages: list[str] = []
    for decoded, trailing, is_collection in entries:
        if decoded == expected:
            if not is_collection:
                raise ProtocolError(f'{label} failed: collection expected')
            continue
        if len(decoded) != len(expected) + 1 or decoded[:len(expected)] != expected:
            raise ProtocolError(f'{label} failed: DAV href outside collection')
        name = decoded[-1]
        if is_collection:
            continue
        if trailing:
            raise ProtocolError(f'{label} failed: invalid DAV file href')
        if _CONTROL.search(name) or any(ch in name for ch in '/\\?#'):
            raise ProtocolError(f'{label} failed: invalid DAV file name')
        if name.endswith('.xbps.sig2'):
            if include_signatures:
                _validate_filename(arch, name)
                packages.append(name)
        elif name.endswith('.xbps'):
            _validate_filename(arch, name)
            packages.append(name)
    return sorted(packages)


def _is_collection_entry(
    entries: Sequence[tuple[tuple[str, ...], bool, bool]],
    expected: tuple[str, ...],
    label: str,
) -> bool:
    if len(entries) != 1:
        raise ProtocolError(f'{label} failed: expected one DAV collection')
    decoded, _trailing, is_collection = entries[0]
    if decoded != expected or not is_collection:
        raise ProtocolError(f'{label} failed: expected DAV collection')
    return True


class WebDAVTransport:
    """Streaming direct WebDAV operations with sanitized failures."""

    def __init__(
        self,
        env: Optional[Mapping[str, str]] = None,
        *,
        connection_factory: Optional[Callable[..., http.client.HTTPConnection]] = None,
    ) -> None:
        self._env = os.environ if env is None else env
        self._connection_factory = connection_factory or _connection_default
        user = self._env.get('SURFER_USER')
        token = self._env.get('SURFER_TOKEN')
        if not user or not token:
            raise AuthenticationError('missing WebDAV credentials')
        credentials = base64.b64encode(f'{user}:{token}'.encode('utf-8')).decode('ascii')
        self._authorization = f'Basic {credentials}'
        self._config = _RetryConfig(
            connect_timeout=_env_number(self._env, 'SURF_CONNECT_TIMEOUT', 20),
            max_time=_env_number(self._env, 'SURF_MAX_TIME', 300),
            deadline=_env_number(self._env, 'SURF_DEADLINE', 1500),
            backoff=_env_number(self._env, 'SURF_BACKOFF', 3),
            backoff_max=_env_number(self._env, 'SURF_BACKOFF_MAX', 30),
        )

    @staticmethod
    def _close(conn: Optional[http.client.HTTPConnection], resp: object = None) -> None:
        if resp is not None:
            with contextlib.suppress(Exception):
                resp.close()  # type: ignore[attr-defined]
        if conn is not None:
            with contextlib.suppress(Exception):
                conn.close()

    def _retry(self, label: str, attempt: Callable[[float], object]) -> object:
        deadline_at = time.monotonic() + self._config.deadline
        delay = min(self._config.backoff, self._config.backoff_max)
        last: Optional[_Retryable] = None
        while True:
            now = time.monotonic()
            if last is None:
                # Always permit one attempt, including at SURF_DEADLINE=0,
                # matching ocoman's one-attempt convention.
                request_deadline = now + self._config.max_time
                if self._config.deadline > 0:
                    request_deadline = min(deadline_at, request_deadline)
            else:
                remaining = deadline_at - now
                if remaining <= 0:
                    if last.kind == 'timeout':
                        raise TransportTimeout(last.message)
                    raise TransportFailure(last.message)
                request_deadline = now + min(self._config.max_time, remaining)
            if self._config.max_time <= 0 or request_deadline <= now:
                raise TransportTimeout(f'{label} timed out')
            try:
                return attempt(request_deadline)
            except _Retryable as exc:
                last = exc
                now = time.monotonic()
                remaining = deadline_at - now
                if self._config.deadline <= 0 or remaining <= 0:
                    if exc.kind == 'timeout':
                        raise TransportTimeout(exc.message) from None
                    raise TransportFailure(exc.message) from None
                if delay > 0 and exc.kind != 'repair':
                    time.sleep(min(delay, remaining))
                if exc.kind != 'repair':
                    delay = min(delay * 2, self._config.backoff_max)

    def _new_connection(
        self,
        request_deadline: float,
        method: str,
        path: str,
    ) -> http.client.HTTPConnection:
        remaining = request_deadline - time.monotonic()
        if remaining <= 0:
            raise _Retryable(f'{method} {path} timed out', 'timeout')
        connect_timeout = min(self._config.connect_timeout, remaining)
        conn = None
        try:
            conn = self._connection_factory(PRODUCTION_HOST, timeout=connect_timeout)
            conn.connect()
        except (TimeoutError, socket.timeout):
            self._close(conn)
            raise _Retryable(f'{method} {path} timed out', 'timeout') from None
        except ssl.SSLCertVerificationError:
            self._close(conn)
            raise ProtocolError(f'{method} {path} failed: TLS verification failed') from None
        except ssl.SSLError:
            self._close(conn)
            raise _Retryable(f'{method} {path} transport failure', 'transport') from None
        except (OSError, http.client.HTTPException):
            self._close(conn)
            raise _Retryable(f'{method} {path} transport failure', 'transport') from None
        except BaseException:
            self._close(conn)
            raise
        return conn

    @staticmethod
    def _set_socket_timeout(
        conn: http.client.HTTPConnection,
        method: str,
        path: str,
        deadline: float,
        resp: Optional[http.client.HTTPResponse] = None,
    ) -> None:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise _Retryable(f'{method} {path} timed out', 'timeout')
        sock = getattr(conn, 'sock', None)
        if sock is None and resp is not None:
            fp = getattr(resp, 'fp', None)
            raw = getattr(fp, 'raw', None)
            sock = getattr(raw, '_sock', None)
        if sock is not None:
            with contextlib.suppress(OSError):
                sock.settimeout(max(0.001, remaining))

    @staticmethod
    def _response_ready(conn: http.client.HTTPConnection) -> bool:
        sock = getattr(conn, 'sock', None)
        if sock is None:
            return False
        try:
            readable, _, _ = select.select([sock], [], [], 0)
        except (OSError, ValueError):
            return False
        if readable:
            return True
        if isinstance(sock, ssl.SSLSocket):
            try:
                return bool(sock.pending())
            except (OSError, ValueError):
                return False
        return False

    def _get_response(
        self,
        conn: http.client.HTTPConnection,
        method: str,
        path: str,
        request_deadline: float,
    ) -> http.client.HTTPResponse:
        self._set_socket_timeout(conn, method, path, request_deadline)
        try:
            return conn.getresponse()
        except (TimeoutError, socket.timeout):
            raise _Retryable(f'{method} {path} timed out', 'timeout') from None
        except http.client.RemoteDisconnected:
            raise _Retryable(f'{method} {path} transport failure', 'transport') from None
        except http.client.IncompleteRead:
            raise _Retryable(f'{method} {path} received incomplete response', 'transport') from None
        except (http.client.BadStatusLine, http.client.LineTooLong,
                http.client.InvalidURL, http.client.HTTPException):
            raise ProtocolError(f'{method} {path} failed: invalid HTTP response') from None
        except (OSError, ValueError):
            raise _Retryable(f'{method} {path} transport failure', 'transport') from None

    @staticmethod
    def _ready_response_deadline(request_deadline: float) -> float:
        return max(request_deadline, time.monotonic() + _EARLY_RESPONSE_GRACE)

    def _early_response(
        self,
        conn: http.client.HTTPConnection,
        method: str,
        path: str,
        request_deadline: float,
    ) -> Optional[http.client.HTTPResponse]:
        if not self._response_ready(conn):
            return None
        try:
            return self._get_response(
                conn, method, path, self._ready_response_deadline(request_deadline),
            )
        except _Retryable:
            return None

    def _send_request(
        self,
        method: str,
        path: str,
        *,
        request_deadline: float,
        depth: Optional[str] = None,
        body_bytes: Optional[bytes] = None,
        body_file: Optional[BinaryIO] = None,
        body_size: Optional[int] = None,
    ) -> tuple[http.client.HTTPConnection, http.client.HTTPResponse]:
        conn = self._new_connection(request_deadline, method, path)
        try:
            try:
                self._set_socket_timeout(conn, method, path, request_deadline)
                conn.putrequest(method, path, skip_accept_encoding=True)
                conn.putheader('Authorization', self._authorization)
                conn.putheader('Connection', 'close')
                if depth is not None:
                    conn.putheader('Depth', depth)
                if body_bytes is not None:
                    conn.putheader('Content-Type', 'application/xml; charset=utf-8')
                    conn.putheader('Content-Length', str(len(body_bytes)))
                elif body_file is not None:
                    conn.putheader('Content-Type', 'application/octet-stream')
                    conn.putheader('Content-Length', str(body_size or 0))
                elif method == 'MKCOL':
                    conn.putheader('Content-Length', '0')
                self._set_socket_timeout(conn, method, path, request_deadline)
                conn.endheaders()
            except (TimeoutError, socket.timeout):
                raise _Retryable(f'{method} {path} timed out', 'timeout') from None
            except (OSError, http.client.HTTPException):
                raise _Retryable(f'{method} {path} transport failure', 'transport') from None
            # A server may reject a large body before consuming it.  Poll for an
            # early response and stop streaming; if a send races with the close,
            # recover that response instead of retrying the body as transport.
            if body_bytes is not None:
                if self._response_ready(conn):
                    return conn, self._get_response(
                        conn, method, path, self._ready_response_deadline(request_deadline),
                    )
                try:
                    self._set_socket_timeout(conn, method, path, request_deadline)
                    conn.send(body_bytes)
                except (TimeoutError, socket.timeout):
                    resp = self._early_response(conn, method, path, request_deadline)
                    if resp is not None:
                        return conn, resp
                    raise _Retryable(f'{method} {path} timed out', 'timeout') from None
                except (OSError, http.client.HTTPException):
                    resp = self._early_response(conn, method, path, request_deadline)
                    if resp is not None:
                        return conn, resp
                    raise _Retryable(f'{method} {path} transport failure', 'transport') from None
            elif body_file is not None:
                remaining = body_size or 0
                while remaining > 0:
                    try:
                        chunk = body_file.read(min(65536, remaining))
                    except OSError:
                        raise WebDAVError('cannot read local upload file') from None
                    if not chunk:
                        raise WebDAVError('local upload file changed')
                    if self._response_ready(conn):
                        return conn, self._get_response(
                            conn, method, path, self._ready_response_deadline(request_deadline),
                        )
                    self._set_socket_timeout(conn, method, path, request_deadline)
                    try:
                        conn.send(chunk)
                    except (TimeoutError, socket.timeout):
                        resp = self._early_response(conn, method, path, request_deadline)
                        if resp is not None:
                            return conn, resp
                        raise _Retryable(f'{method} {path} timed out', 'timeout') from None
                    except (OSError, http.client.HTTPException):
                        resp = self._early_response(conn, method, path, request_deadline)
                        if resp is not None:
                            return conn, resp
                        raise _Retryable(f'{method} {path} transport failure', 'transport') from None
                    remaining -= len(chunk)
                try:
                    extra = body_file.read(1)
                except OSError:
                    raise WebDAVError('cannot read local upload file') from None
                if extra:
                    raise WebDAVError('local upload file changed')
            return conn, self._get_response(conn, method, path, request_deadline)
        except BaseException:
            self._close(conn)
            raise

    def _read_chunks(
        self,
        conn: http.client.HTTPConnection,
        resp: http.client.HTTPResponse,
        method: str,
        path: str,
        deadline: float,
        *,
        limit: Optional[int] = None,
    ) -> Iterator[bytes]:
        expected: Optional[int] = None
        length_header = resp.getheader('Content-Length')
        if length_header is not None:
            stripped = length_header.strip()
            if not re.fullmatch(r'[0-9]+', stripped):
                raise ProtocolError(f'{method} {path} failed: invalid Content-Length')
            expected = int(stripped)
        total = 0
        while True:
            self._set_socket_timeout(conn, method, path, deadline, resp)
            try:
                chunk = resp.read(65536)
            except (TimeoutError, socket.timeout):
                raise _Retryable(f'{method} {path} timed out', 'timeout') from None
            except http.client.IncompleteRead:
                raise _Retryable(f'{method} {path} received incomplete response', 'transport') from None
            except (OSError, http.client.HTTPException):
                raise _Retryable(f'{method} {path} transport failure', 'transport') from None
            if not chunk:
                break
            total += len(chunk)
            if limit is not None and total > limit:
                raise ProtocolError(f'{method} {path} failed: response too large')
            yield chunk
        if expected is not None and total != expected:
            raise _Retryable(f'{method} {path} received incomplete response', 'transport')

    @staticmethod
    def _status_error(method: str, path: str, status: int) -> WebDAVError:
        message = f'{method} {path} failed: HTTP {status}'
        if status in (401, 403):
            return AuthenticationError(message)
        if 300 <= status < 400:
            return ProtocolError(message)
        return WebDAVError(message)

    def list(self, remote: str, *, include_signatures: bool = False) -> list[str]:
        channel, arch, _ = _parse_remote(remote, directory=True)
        expected = _expected_components(channel, arch)
        path = _dav_collection_path(channel, arch)
        label = f'PROPFIND {path}'
        body = (
            b'<?xml version="1.0" encoding="utf-8"?>'
            b'<d:propfind xmlns:d="DAV:"><d:prop><d:resourcetype/></d:prop></d:propfind>'
        )

        def attempt(request_deadline: float) -> list[str]:
            conn = None
            resp = None
            try:
                conn, resp = self._send_request(
                    'PROPFIND', path, request_deadline=request_deadline,
                    depth='1', body_bytes=body,
                )
                if resp.status == 404:
                    return []
                if 300 <= resp.status < 400 or resp.status in (401, 403):
                    raise self._status_error('PROPFIND', path, resp.status)
                if resp.status >= 500 or resp.status in (408, 429):
                    raise _Retryable(f'{label} failed: HTTP {resp.status}', 'transport')
                if resp.status != 207:
                    raise ProtocolError(f'{label} failed: HTTP {resp.status}')
                chunks = list(self._read_chunks(
                    conn, resp, 'PROPFIND', path, request_deadline, limit=_MAX_XML_BYTES,
                ))
                entries = _parse_multistatus(b''.join(chunks), label=label)
                return _validate_listing_entries(
                    entries, expected, arch, label,
                    include_signatures=include_signatures,
                )
            finally:
                self._close(conn, resp)

        return self._retry(label, attempt)  # type: ignore[return-value]

    def get(self, remote: str, destination: os.PathLike[str] | str) -> None:
        channel, arch, name = _parse_remote(remote, directory=False)
        assert name is not None
        path = _dav_path(channel, arch, name)
        destination_path = Path(destination)
        if not destination_path.parent.is_dir():
            raise WebDAVError('download destination directory is missing')
        if destination_path.exists() and destination_path.is_dir():
            raise WebDAVError('download destination is a directory')
        label = f'GET {path}'
        temp_path: Optional[str] = None

        def attempt(request_deadline: float) -> None:
            nonlocal temp_path
            conn = None
            resp = None
            try:
                conn, resp = self._send_request(
                    'GET', path, request_deadline=request_deadline,
                )
                if resp.status == 404:
                    raise MissingResource(f'{label} failed: HTTP 404')
                if resp.status in (401, 403) or 300 <= resp.status < 400:
                    raise self._status_error('GET', path, resp.status)
                if resp.status >= 500 or resp.status in (408, 429):
                    raise _Retryable(f'{label} failed: HTTP {resp.status}', 'transport')
                if resp.status != 200:
                    raise ProtocolError(f'{label} failed: HTTP {resp.status}')
                if temp_path is None:
                    try:
                        fd, temp_path = tempfile.mkstemp(
                            prefix=f'.{destination_path.name}.', dir=str(destination_path.parent),
                        )
                    except OSError:
                        raise WebDAVError('cannot create download scratch file') from None
                    os.close(fd)
                try:
                    out = open(temp_path, 'wb')
                except OSError:
                    raise WebDAVError('cannot open download scratch file') from None
                with out:
                    try:
                        for chunk in self._read_chunks(
                            conn, resp, 'GET', path, request_deadline,
                        ):
                            out.write(chunk)
                        out.flush()
                        os.fsync(out.fileno())
                    except WebDAVError:
                        raise
                    except OSError:
                        raise WebDAVError('cannot write download scratch file') from None
                try:
                    os.replace(temp_path, destination_path)
                except OSError:
                    raise WebDAVError('cannot replace download destination') from None
                temp_path = None
            finally:
                self._close(conn, resp)

        try:
            self._retry(label, attempt)
        except MissingResource:
            if temp_path is not None:
                with contextlib.suppress(OSError):
                    os.unlink(temp_path)
            raise
        except BaseException:
            if temp_path is not None:
                with contextlib.suppress(OSError):
                    os.unlink(temp_path)
            raise

    def _propfind_collection(
        self,
        collection_path: str,
        expected: tuple[str, ...],
        *,
        request_deadline: float,
        missing_is_false: bool,
    ) -> bool:
        label = f'PROPFIND {collection_path}'
        body = (
            b'<?xml version="1.0" encoding="utf-8"?>'
            b'<d:propfind xmlns:d="DAV:"><d:prop><d:resourcetype/></d:prop></d:propfind>'
        )
        conn = None
        resp = None
        try:
            conn, resp = self._send_request(
                'PROPFIND', collection_path, request_deadline=request_deadline,
                depth='0', body_bytes=body,
            )
            if resp.status == 404:
                if missing_is_false:
                    return False
                raise ProtocolError(f'{label} failed: collection missing')
            if resp.status in (401, 403) or 300 <= resp.status < 400:
                raise self._status_error('PROPFIND', collection_path, resp.status)
            if resp.status >= 500 or resp.status in (408, 429):
                raise _Retryable(f'{label} failed: HTTP {resp.status}', 'transport')
            if resp.status != 207:
                raise ProtocolError(f'{label} failed: HTTP {resp.status}')
            chunks = list(self._read_chunks(
                conn, resp, 'PROPFIND', collection_path, request_deadline,
                limit=_MAX_XML_BYTES,
            ))
            entries = _parse_multistatus(b''.join(chunks), label=label)
            return _is_collection_entry(entries, expected, label)
        finally:
            self._close(conn, resp)

    def _ensure_parent_collections(
        self,
        channel: str,
        arch: str,
        *,
        request_deadline: float,
    ) -> None:
        ancestors = []
        if channel:
            ancestors.append((channel,))
        ancestors.append((channel, arch) if channel else (arch,))
        for components in ancestors:
            collection_path = '/'.join((WEBDAV_ROOT,) + components)
            label = f'MKCOL {collection_path}'
            conn = None
            resp = None
            try:
                conn, resp = self._send_request(
                    'MKCOL', collection_path, request_deadline=request_deadline,
                )
                status = resp.status
                if 200 <= status < 300:
                    continue
                if status == 405:
                    confirmed = self._propfind_collection(
                        collection_path, components,
                        request_deadline=request_deadline,
                        missing_is_false=False,
                    )
                    if not confirmed:
                        raise ProtocolError(f'{label} failed: not an existing collection')
                    continue
                if status in (401, 403) or 300 <= status < 400:
                    raise self._status_error('MKCOL', collection_path, status)
                if status >= 500 or status in (408, 429):
                    raise _Retryable(f'{label} failed: HTTP {status}', 'transport')
                raise ProtocolError(f'{label} failed: HTTP {status}')
            finally:
                self._close(conn, resp)

    def put(self, source: os.PathLike[str] | str, remote: str) -> None:
        channel, arch, name = _parse_remote(remote, directory=False)
        assert name is not None
        source_path = Path(source)
        try:
            source_stat = source_path.stat()
        except OSError:
            raise WebDAVError('local upload file is unavailable') from None
        if not source_path.is_file():
            raise WebDAVError('local upload file is not a regular file')
        size = source_stat.st_size
        path = _dav_path(channel, arch, name)
        label = f'PUT {path}'
        parent_path = _dav_collection_path(channel, arch)
        parent_components = _expected_components(channel, arch)
        repaired = False

        def attempt(request_deadline: float) -> None:
            nonlocal repaired
            try:
                upload = open(source_path, 'rb')
            except OSError:
                raise WebDAVError('cannot read local upload file') from None
            with upload:
                try:
                    current_stat = os.fstat(upload.fileno())
                except OSError:
                    raise WebDAVError('cannot read local upload file') from None
                if current_stat.st_size != size:
                    raise WebDAVError('local upload file changed')
                conn = None
                resp = None
                try:
                    conn, resp = self._send_request(
                        'PUT', path, request_deadline=request_deadline,
                        body_file=upload, body_size=size,
                    )
                    status = resp.status
                    if 200 <= status < 300:
                        return
                    if status == 409 and not repaired:
                        exists = self._propfind_collection(
                            parent_path, parent_components,
                            request_deadline=request_deadline,
                            missing_is_false=True,
                        )
                        if exists:
                            raise WebDAVError(f'{label} failed: HTTP {status}')
                        self._ensure_parent_collections(
                            channel, arch, request_deadline=request_deadline,
                        )
                        repaired = True
                        raise _Retryable(f'{label} retrying after creating parent', 'repair')
                    if status in (401, 403) or 300 <= status < 400:
                        raise self._status_error('PUT', path, status)
                    if status >= 500 or status in (408, 429):
                        raise _Retryable(f'{label} failed: HTTP {status}', 'transport')
                    raise WebDAVError(f'{label} failed: HTTP {status}')
                finally:
                    self._close(conn, resp)

        self._retry(label, attempt)  # type: ignore[arg-type]

    def delete(self, remote: str) -> None:
        channel, arch, name = _parse_remote(remote, directory=False)
        assert name is not None
        path = _dav_path(channel, arch, name)
        label = f'DELETE {path}'

        def attempt(request_deadline: float) -> None:
            conn = None
            resp = None
            try:
                conn, resp = self._send_request(
                    'DELETE', path, request_deadline=request_deadline,
                )
                status = resp.status
                if 200 <= status < 300 or status == 404:
                    return
                if status in (401, 403) or 300 <= status < 400:
                    raise self._status_error('DELETE', path, status)
                if status >= 500 or status in (408, 429):
                    raise _Retryable(f'{label} failed: HTTP {status}', 'transport')
                raise WebDAVError(f'{label} failed: HTTP {status}')
            finally:
                self._close(conn, resp)

        self._retry(label, attempt)  # type: ignore[arg-type]


def _usage() -> str:
    return ('usage: webdav-transport.py list REMOTE | list-files REMOTE | '
            'get REMOTE FILE | put FILE REMOTE | delete REMOTE')


def main(
    argv: Optional[Sequence[str]] = None,
    *,
    _connection_factory: Optional[Callable[..., http.client.HTTPConnection]] = None,
) -> int:
    args = list(sys.argv[1:] if argv is None else argv)
    if not args:
        print(_usage(), file=sys.stderr)
        return 2
    command, rest = args[0], args[1:]
    expected_count = {
        'list': 1, 'list-files': 1, 'get': 2, 'put': 2, 'delete': 1,
    }.get(command)
    if expected_count is None or len(rest) != expected_count:
        print(_usage(), file=sys.stderr)
        return 2
    try:
        transport = WebDAVTransport(
            connection_factory=_connection_factory,
        )
        if command in ('list', 'list-files'):
            names = transport.list(rest[0], include_signatures=command == 'list-files')
            if names:
                sys.stdout.write('\n'.join(names) + '\n')
        elif command == 'get':
            transport.get(rest[0], rest[1])
        elif command == 'put':
            transport.put(rest[0], rest[1])
        else:
            transport.delete(rest[0])
        return 0
    except MissingResource as exc:
        print(f'webdav: {exc}', file=sys.stderr)
        return 1
    except WebDAVError as exc:
        print(f'webdav: {exc}', file=sys.stderr)
        return 2
    except Exception:
        # Never expose raw transport or server text.
        print('webdav: unexpected transport failure', file=sys.stderr)
        return 2


if __name__ == '__main__':
    sys.exit(main())
