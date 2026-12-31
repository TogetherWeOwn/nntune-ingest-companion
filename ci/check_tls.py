"""Check the tracked TLS policy in the selected commit without checking out its code."""

import re
import subprocess
import tomllib
from pathlib import PurePosixPath


def git(*args):
    return subprocess.check_output(["git", *args])


def check_file(name, data):
    if name.name == "Cargo.lock":
        packages = tomllib.loads(data)["package"]
        kem = any(p["name"] == "ml-kem" for p in packages)
        for package in packages:
            if (
                package["name"] == "rustls"
                and not kem
                and "aws-lc-rs" not in package.get("dependencies", [])
            ):
                raise ValueError(f"{name}: rustls needs aws-lc-rs or ml-kem")
    elif name.suffix == ".rs":
        if (
            re.search(
                r"\b(?:ring\s*::\s*default_provider|rustls_rustcrypto\s*::\s*provider)\s*\(",
                data,
            )
            and "MLKEM768" not in data
        ):
            raise ValueError(f"{name}: classic TLS provider without hybrid support")
        if re.search(
            r"with_protocol_versions\s*\(\s*&\s*\[\s*&\s*(?:rustls\s*::\s*)?version\s*::\s*TLS12\s*,?\s*\]",
            data,
        ):
            raise ValueError(f"{name}: TLS 1.2 alone cannot offer hybrid exchange")


def check_commit():
    head = git("rev-parse", "--verify", "HEAD^{commit}").decode().strip()
    entries = git("ls-tree", "-r", "-z", head).split(b"\0")
    proof = False
    for entry in filter(None, entries):
        metadata, raw_path = entry.split(b"\t", 1)
        path = PurePosixPath(raw_path.decode())
        test = str(path) == "tests/pqc_tls_test.py"
        if not (test or path.name == "Cargo.lock" or path.suffix == ".rs"):
            continue
        mode, kind, oid = metadata.split()
        if kind != b"blob" or mode not in (b"100644", b"100755"):
            raise ValueError(f"{path}: expected a regular file")
        data = git("cat-file", "blob", oid.decode()).decode()
        if test:
            proof = "X25519MLKEM768" in data
        check_file(path, data)
    if not proof:
        raise ValueError("tests/pqc_tls_test.py must cover hybrid exchange")


if __name__ == "__main__":
    check_commit()
