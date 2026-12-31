import runpy
import unittest
from pathlib import Path
from unittest.mock import patch

policy = runpy.run_path(str(Path(__file__).with_name("check_tls.py")))


class PolicyTest(unittest.TestCase):
    def test_lock(self):
        lock = '[[package]]\nname = "rustls"\n'
        check = policy["check_file"]
        with self.assertRaises(ValueError):
            check(Path("inner/Cargo.lock"), lock)
        check(Path("Cargo.lock"), lock + 'dependencies = ["aws-lc-rs"]')
        with self.assertRaises(ValueError):
            check(Path("Cargo.lock"), lock + '[[package]]\nname = "ml-kem"')
        check(Path("Cargo.lock"), lock + 'dependencies = ["aws-lc-rs 1.15.1"]')
        check(Path("Cargo.lock"), lock + 'dependencies = ["ml-kem"]')
        check(Path("Cargo.lock"), "version = 4")

    def test_providers_and_versions(self):
        check = policy["check_file"]
        for code in (
            "rustls::crypto::ring::default_provider()",
            "rustls_rustcrypto::provider()",
            "ring::default_provider(); // X25519MLKEM768",
            "rustls::builder().with_protocol_versions(&[&version::TLS12])",
            "x.with_protocol_versions( &[ &rustls::version::TLS12, ])",
        ):
            with self.subTest(code), self.assertRaises(ValueError):
                check(Path("src/lib.rs"), code)
        check(Path("src/lib.rs"), "fn main() {}")
        check(Path("src/lib.rs"), "rustls::crypto::aws_lc_rs::default_provider()")

    def test_handshake_must_be_a_regular_file(self):
        tree = b"120000 blob ab\ttests/pqc_tls_test.py\0"
        with (
            patch("subprocess.check_output", side_effect=[b"head", tree]),
            self.assertRaisesRegex(ValueError, "expected a regular file"),
        ):
            policy["check_commit"]()

    def test_incomplete_tree(self):
        for tree, data in (
            (b"", b""),
            (b"100644 blob ab\ttests/pqc_tls_test.py\0", b""),
            (b"100644 blob ab\ttests/pqc_tls_test.py\0", b"# X25519MLKEM768"),
        ):
            with (
                self.subTest(tree),
                patch("subprocess.check_output", side_effect=[b"head", tree, data]),
                self.assertRaises(ValueError),
            ):
                policy["check_commit"]()


if __name__ == "__main__":
    unittest.main()
