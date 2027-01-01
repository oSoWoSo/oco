#!/usr/bin/env python3
"""Verify an XBPS .sig2 RSA SHA-256 signature using only the standard library.

Usage: verify-xbps-signature.py PUBLIC_KEY SIGNATURE ARCHIVE

XBPS signs the SHA-256 digest of the complete package archive with RSA
PKCS#1 v1.5 (upstream XBPS RSA_verify(NID_sha256)). The
.sig2 file contains the raw signature bytes.
"""

from __future__ import annotations

import base64
import binascii
import hashlib
import hmac
from pathlib import Path
import re
import sys

_RSA_OID = bytes.fromhex('2a864886f70d010101')
_SHA256_DIGEST_INFO = bytes.fromhex('3031300d060960864801650304020105000420')
_READ_CHUNK = 1024 * 1024
_PEM_BODY = re.compile(r'[A-Za-z0-9+/]+={0,2}')


class VerificationError(ValueError):
    """A malformed key, signature, archive, or an invalid signature."""


def _read_tlv(data: bytes, pos: int) -> tuple[int, bytes, int]:
    """Read one definite-length DER TLV and return (tag, value, next pos)."""
    if pos + 2 > len(data):
        raise VerificationError('truncated DER')
    tag = data[pos]
    pos += 1
    first = data[pos]
    pos += 1
    if first == 0x80:
        raise VerificationError('indefinite DER length')
    if first & 0x80:
        count = first & 0x7F
        if count == 0 or count > 4 or pos + count > len(data):
            raise VerificationError('invalid DER length')
        length = int.from_bytes(data[pos:pos + count], 'big')
        if length < 0x80 or data[pos] == 0:
            raise VerificationError('non-minimal DER length')
        pos += count
    else:
        length = first
    end = pos + length
    if end > len(data):
        raise VerificationError('truncated DER')
    return tag, data[pos:end], end


def _parse_positive_integer(value: bytes, label: str) -> int:
    if not value or value[0] & 0x80:
        raise VerificationError(f'invalid RSA {label}')
    if len(value) > 1 and value[0] == 0:
        if not value[1] & 0x80:
            raise VerificationError(f'non-minimal RSA {label}')
        value = value[1:]
    result = int.from_bytes(value, 'big')
    if result <= 0:
        raise VerificationError(f'invalid RSA {label}')
    return result


def _parse_rsa_public_key(der: bytes) -> tuple[int, int]:
    tag, sequence, end = _read_tlv(der, 0)
    if tag != 0x30 or end != len(der):
        raise VerificationError('invalid RSA public key DER')
    tag_modulus, modulus, pos = _read_tlv(sequence, 0)
    if tag_modulus != 0x02:
        raise VerificationError('RSA public key missing modulus')
    tag_exponent, exponent, pos = _read_tlv(sequence, pos)
    if tag_exponent != 0x02 or pos != len(sequence):
        raise VerificationError('invalid RSA public key DER')
    n = _parse_positive_integer(modulus, 'modulus')
    e = _parse_positive_integer(exponent, 'exponent')
    if e < 3 or e % 2 == 0:
        raise VerificationError('invalid RSA public exponent')
    return n, e


def _parse_spki(der: bytes) -> tuple[int, int]:
    tag, sequence, end = _read_tlv(der, 0)
    if tag != 0x30 or end != len(der):
        raise VerificationError('invalid public key DER')
    tag_algorithm, algorithm, pos = _read_tlv(sequence, 0)
    if tag_algorithm != 0x30:
        raise VerificationError('public key missing algorithm identifier')
    tag_oid, oid, alg_pos = _read_tlv(algorithm, 0)
    if tag_oid != 0x06 or oid != _RSA_OID:
        raise VerificationError('public key is not RSA')
    if alg_pos < len(algorithm):
        tag_params, params, alg_pos = _read_tlv(algorithm, alg_pos)
        if tag_params != 0x05 or params != b'':
            raise VerificationError('unsupported RSA algorithm parameters')
    if alg_pos != len(algorithm):
        raise VerificationError('invalid algorithm identifier')
    tag_bits, bits, pos = _read_tlv(sequence, pos)
    if tag_bits != 0x03 or pos != len(sequence) or not bits or bits[0] != 0:
        raise VerificationError('invalid public key bit string')
    return _parse_rsa_public_key(bits[1:])


def _load_public_key(path: Path) -> tuple[int, int]:
    try:
        text = path.read_text(encoding='ascii')
    except UnicodeDecodeError:
        raise VerificationError('public key is not ASCII PEM') from None
    lines = [line.strip() for line in text.strip().splitlines()]
    if len(lines) < 3:
        raise VerificationError('public key is not PEM')
    match = re.fullmatch(r'-----BEGIN (PUBLIC KEY|RSA PUBLIC KEY)-----', lines[0])
    if not match:
        raise VerificationError('public key is not a supported PEM public key')
    label = match.group(1)
    if lines[-1] != f'-----END {label}-----':
        raise VerificationError('public key PEM is not terminated')
    body = ''.join(lines[1:-1])
    if not body or not _PEM_BODY.fullmatch(body):
        raise VerificationError('invalid base64 in public key PEM')
    try:
        der = base64.b64decode(body, validate=True)
    except (binascii.Error, ValueError):
        raise VerificationError('invalid base64 in public key PEM') from None
    if label == 'PUBLIC KEY':
        return _parse_spki(der)
    return _parse_rsa_public_key(der)


def _sha256_file(path: Path) -> bytes:
    digest = hashlib.sha256()
    with path.open('rb') as stream:
        while True:
            chunk = stream.read(_READ_CHUNK)
            if not chunk:
                break
            digest.update(chunk)
    return digest.digest()


def verify(public_key_path: Path, signature_path: Path, archive_path: Path) -> None:
    n, e = _load_public_key(public_key_path)
    modulus_bytes = (n.bit_length() + 7) // 8
    if modulus_bytes < len(_SHA256_DIGEST_INFO) + 11:
        raise VerificationError('RSA key is too small')
    try:
        signature = signature_path.read_bytes()
    except OSError as exc:
        raise VerificationError(
            f'cannot read signature {signature_path}: {exc.strerror or exc}'
        ) from None
    if len(signature) != modulus_bytes:
        raise VerificationError(
            f'invalid signature length: expected {modulus_bytes} bytes, got {len(signature)}'
        )
    value = int.from_bytes(signature, 'big')
    if value >= n:
        raise VerificationError('signature value out of range')
    encoded = pow(value, e, n).to_bytes(modulus_bytes, 'big')
    try:
        digest = _sha256_file(archive_path)
    except OSError as exc:
        raise VerificationError(
            f'cannot read archive {archive_path}: {exc.strerror or exc}'
        ) from None
    padding = modulus_bytes - len(_SHA256_DIGEST_INFO) - len(digest) - 3
    expected = (
        b'\x00\x01' + b'\xff' * padding + b'\x00'
        + _SHA256_DIGEST_INFO + digest
    )
    if not hmac.compare_digest(encoded, expected):
        raise VerificationError('signature does not match archive')


def main(argv: list[str] | None = None) -> int:
    args = list(sys.argv[1:] if argv is None else argv)
    if len(args) != 3:
        print('usage: verify-xbps-signature.py PUBLIC_KEY SIGNATURE ARCHIVE',
              file=sys.stderr)
        return 2
    try:
        verify(Path(args[0]), Path(args[1]), Path(args[2]))
    except (VerificationError, OSError) as exc:
        print(f'verify-xbps-signature: {exc}', file=sys.stderr)
        return 1
    return 0


if __name__ == '__main__':
    sys.exit(main())
