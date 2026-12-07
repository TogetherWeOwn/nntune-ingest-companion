"""Hybrid post-quantum TLS key exchange for the companion image.

Runs inside the companion image (Dockerfile target `pqc-test`). Python's
default TLS context must offer X25519MLKEM768 in its first ClientHello, so a
peer that enables the hybrid group upgrades without a retry, and must still
complete a handshake with a classic X25519-only peer.
"""

import os
import re
import socket
import ssl
import subprocess
import tempfile
import time
import unittest

HYBRID = "X25519MLKEM768"
CLASSIC = "X25519"
CLASSIC_TRACE = "ecdh_x25519"  # how `openssl -trace` names the classic X25519 group


def free_port():
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


class HybridKeyExchangeTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.dir = tempfile.TemporaryDirectory()
        cls.cert = os.path.join(cls.dir.name, "cert.pem")
        cls.key = os.path.join(cls.dir.name, "key.pem")
        subprocess.run(
            [
                "openssl",
                "req",
                "-x509",
                "-newkey",
                "ec",
                "-pkeyopt",
                "ec_paramgen_curve:P-256",
                "-nodes",
                "-days",
                "1",
                "-subj",
                "/CN=localhost",
                "-addext",
                "subjectAltName=DNS:localhost",
                "-keyout",
                cls.key,
                "-out",
                cls.cert,
            ],
            check=True,
            capture_output=True,
            timeout=30,
        )

    @classmethod
    def tearDownClass(cls):
        cls.dir.cleanup()

    def handshake(self, groups):
        """Handshake against `openssl s_server -groups <groups>`; return (TLS version, server trace)."""
        port = free_port()
        log = tempfile.TemporaryFile(
            "w+"
        )  # a pipe would fill with the trace and stall the server
        self.addCleanup(log.close)
        server = subprocess.Popen(
            [
                "openssl",
                "s_server",
                "-accept",
                f"127.0.0.1:{port}",
                "-cert",
                self.cert,
                "-key",
                self.key,
                "-groups",
                groups,
                "-naccept",
                "1",
                "-trace",
            ],
            stdin=subprocess.PIPE,
            stdout=log,
            stderr=subprocess.STDOUT,
            text=True,
        )
        try:
            deadline = time.monotonic() + 10
            while True:
                try:
                    sock = socket.create_connection(("127.0.0.1", port), timeout=5)
                    break
                except OSError:
                    if server.poll() is not None or time.monotonic() > deadline:
                        raise
                    time.sleep(0.05)
            context = ssl.create_default_context(cafile=self.cert)
            with sock, context.wrap_socket(sock, server_hostname="localhost") as tls:
                version = tls.version()
            server.stdin.close()
            server.wait(timeout=10)
        finally:
            if server.poll() is None:
                server.kill()
                server.wait()
        log.seek(0)
        return version, log.read()

    @staticmethod
    def client_hello_groups(trace, extension):
        """Named groups in the first ClientHello's `extension` (key_share or supported_groups)."""
        hello = trace.split("ClientHello", 1)[1].split("Received Record", 1)[0]
        block = hello.split(f"extension_type={extension}(", 1)[1].split(
            "extension_type=", 1
        )[0]
        return re.findall(
            r"^\s+(?:NamedGroup: )?(\w+) (?:\([^()]*\) )?\(\d+\)$", block, re.M
        )

    def test_openssl_supports_ml_kem(self):
        self.assertGreaterEqual(
            ssl.OPENSSL_VERSION_INFO[:2], (3, 5), ssl.OPENSSL_VERSION
        )

    def test_hybrid_group_is_offered_first_and_negotiated(self):
        version, trace = self.handshake(HYBRID)
        self.assertEqual(version, "TLSv1.3")
        self.assertNotIn("HelloRetryRequest", trace)
        self.assertEqual(
            self.client_hello_groups(trace, "supported_groups")[:1], [HYBRID], trace
        )
        shares = self.client_hello_groups(trace, "key_share")
        self.assertEqual(shares[:1], [HYBRID], trace)
        self.assertIn(CLASSIC_TRACE, shares, trace)
        server_hello = trace.split("ServerHello", 1)[1]
        self.assertRegex(server_hello, rf"NamedGroup: {HYBRID} ", trace)

    def test_classic_only_peer_falls_back_to_x25519(self):
        version, trace = self.handshake(CLASSIC)
        self.assertEqual(version, "TLSv1.3")
        self.assertNotIn("HelloRetryRequest", trace)
        server_hello = trace.split("ServerHello", 1)[1]
        self.assertRegex(server_hello, rf"NamedGroup: {CLASSIC_TRACE} ", trace)


if __name__ == "__main__":
    unittest.main(verbosity=2)
