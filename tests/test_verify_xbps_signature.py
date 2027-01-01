#!/usr/bin/env python3
"""Tests for the stdlib-only XBPS RSA SHA-256 signature verifier."""

import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
VERIFIER = ROOT / "tools/repository/verify-xbps-signature.py"


@unittest.skipUnless(shutil.which("openssl"), "openssl needed to generate RSA test signatures")
class VerifyXbpsSignatureTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory()
        cls.dir = Path(cls.tmp.name)
        cls.private = cls.dir / "private.pem"
        cls.public = cls.dir / "public.pem"
        cls.public_pkcs1 = cls.dir / "public-pkcs1.pem"
        cls.other_private = cls.dir / "other-private.pem"
        cls.other_public = cls.dir / "other-public.pem"
        subprocess.run(
            ["openssl", "genrsa", "-out", cls.private, "2048"],
            check=True, capture_output=True,
        )
        subprocess.run(
            ["openssl", "rsa", "-in", cls.private, "-pubout", "-out", cls.public],
            check=True, capture_output=True,
        )
        subprocess.run(
            ["openssl", "rsa", "-pubin", "-in", cls.public, "-RSAPublicKey_out",
             "-out", cls.public_pkcs1],
            check=True, capture_output=True,
        )
        subprocess.run(
            ["openssl", "genrsa", "-out", cls.other_private, "2048"],
            check=True, capture_output=True,
        )
        subprocess.run(
            ["openssl", "rsa", "-in", cls.other_private, "-pubout",
             "-out", cls.other_public],
            check=True, capture_output=True,
        )
        cls.archive = cls.dir / "package.xbps"
        cls.archive.write_bytes(b"fixture package archive bytes\n" * 64)
        cls.other_archive = cls.dir / "other-package.xbps"
        cls.other_archive.write_bytes(b"a different package archive\n" * 64)
        cls.signature = cls.dir / "package.xbps.sig2"
        cls.sign(cls.private, cls.archive, cls.signature)
        cls.other_signature = cls.dir / "other-package.xbps.sig2"
        cls.sign(cls.private, cls.other_archive, cls.other_signature)
        cls.other_key_signature = cls.dir / "package.xbps.other-key.sig2"
        cls.sign(cls.other_private, cls.archive, cls.other_key_signature)

    @classmethod
    def tearDownClass(cls):
        cls.tmp.cleanup()

    @staticmethod
    def sign(private_key, archive, output):
        subprocess.run(
            ["openssl", "dgst", "-sha256", "-sign", private_key,
             "-out", output, archive],
            check=True, capture_output=True,
        )

    def run_verifier(self, key=None, signature=None, archive=None):
        return subprocess.run(
            [
                sys.executable, str(VERIFIER),
                str(key or self.public),
                str(signature or self.signature),
                str(archive or self.archive),
            ],
            capture_output=True, text=True, timeout=20,
        )

    def assert_invalid(self, result, expected="signature"):
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertIn(expected, result.stderr.lower())

    def test_valid_signature_is_accepted(self):
        result = self.run_verifier()
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(result.stdout, "")

    def test_pkcs1_rsa_public_key_pem_is_accepted(self):
        result = self.run_verifier(key=self.public_pkcs1)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

    def test_tampered_archive_is_rejected(self):
        tampered = self.dir / "tampered.xbps"
        tampered.write_bytes(self.archive.read_bytes() + b"!")
        self.assert_invalid(self.run_verifier(archive=tampered), "does not match")

    def test_signature_for_another_archive_is_rejected(self):
        self.assert_invalid(self.run_verifier(signature=self.other_signature),
                            "does not match")

    def test_signature_from_another_key_is_rejected(self):
        self.assert_invalid(self.run_verifier(signature=self.other_key_signature),
                            "does not match")

    def test_tampered_signature_byte_is_rejected(self):
        data = bytearray(self.signature.read_bytes())
        data[-1] ^= 0x01
        tampered = self.dir / "tampered.sig2"
        tampered.write_bytes(bytes(data))
        self.assert_invalid(self.run_verifier(signature=tampered), "does not match")

    def test_empty_short_and_long_signatures_are_rejected(self):
        original = self.signature.read_bytes()
        for label, data in (
            ("empty", b""),
            ("short", original[:-1]),
            ("long", original + b"\x00"),
            ("html", b"<html>502 Bad Gateway</html>"),
        ):
            with self.subTest(label=label):
                path = self.dir / f"{label}.sig2"
                path.write_bytes(data)
                self.assert_invalid(self.run_verifier(signature=path),
                                    "signature length")

    def test_malformed_public_keys_are_rejected(self):
        cases = {
            "not-pem": b"not a public key\n",
            "bad-base64": b"-----BEGIN PUBLIC KEY-----\n!!!\n-----END PUBLIC KEY-----\n",
            "wrong-label": (b"-----BEGIN PRIVATE KEY-----\nAAAA\n"
                            b"-----END PRIVATE KEY-----\n"),
            "truncated-der": (b"-----BEGIN PUBLIC KEY-----\nMAYCAQAD\n"
                              b"-----END PUBLIC KEY-----\n"),
        }
        for label, data in cases.items():
            with self.subTest(label=label):
                path = self.dir / f"bad-{label}.pem"
                path.write_bytes(data)
                expected = "public key" if label != "truncated-der" else "der"
                self.assert_invalid(self.run_verifier(key=path), expected)

    def test_missing_files_and_usage_errors_fail(self):
        self.assert_invalid(
            self.run_verifier(signature=self.dir / "missing.sig2"),
            "cannot read signature",
        )
        self.assert_invalid(
            self.run_verifier(archive=self.dir / "missing.xbps"),
            "cannot read archive",
        )
        result = subprocess.run(
            [sys.executable, str(VERIFIER), str(self.public)],
            capture_output=True, text=True, timeout=20,
        )
        self.assertEqual(result.returncode, 2, result.stdout + result.stderr)

    def test_repository_public_key_is_valid_spki(self):
        result = self.run_verifier(key=ROOT / "oco-public.pem")
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertIn("signature length", result.stderr.lower())


if __name__ == "__main__":
    unittest.main()
