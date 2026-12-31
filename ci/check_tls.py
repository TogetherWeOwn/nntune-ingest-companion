"""Check the tracked TLS policy in the selected commit without checking out its code."""

import hashlib
import re
import subprocess
import tomllib
from pathlib import PurePosixPath


def git(*args):
    return subprocess.check_output(["git", *args])


def check_file(name, data):
    if name.name == "Cargo.lock":
        for package in tomllib.loads(data).get("package", []):
            if package["name"] != "rustls":
                continue
            dependencies = {
                dep.split(" ", 1)[0] for dep in package.get("dependencies", [])
            }
            if not dependencies.intersection({"aws-lc-rs", "ml-kem"}):
                raise ValueError(
                    f"{name}: rustls needs a direct hybrid provider dependency"
                )
    elif name.suffix == ".rs":
        if re.search(
            r"\b(?:ring\s*::\s*default_provider|rustls_rustcrypto\s*::\s*provider)\s*\(",
            data,
        ):
            raise ValueError(f"{name}: classic TLS provider requires separate review")
        if re.search(
            r"with_protocol_versions\s*\(\s*&\s*\[\s*&\s*(?:rustls\s*::\s*)?version\s*::\s*TLS12\s*,?\s*\]",
            data,
        ):
            raise ValueError(f"{name}: TLS 1.2 alone cannot offer hybrid exchange")


def check_commit():
    head = git("rev-parse", "--verify", "HEAD^{commit}").decode().strip()
    entries = git("ls-tree", "--full-tree", "-r", "-z", head).split(b"\0")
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
            # Pin the complete, reviewed handshake assertions. A group name in a
            # comment or an empty test cannot replace the executable Docker test.
            proof = (
                hashlib.sha256(data.encode()).hexdigest()
                == "5d95b0370afb730807eb4a2e5c6f8243aa39d96b5e0fdd9edaebb4e70b292531"
            )
        check_file(path, data)
    if not proof:
        raise ValueError("review the handshake test and update its policy digest")


if __name__ == "__main__":
    check_commit()
