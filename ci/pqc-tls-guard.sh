#!/usr/bin/env bash
# Runs the fleet PQC TLS guard (ci/t3-pqc-tls-guard, a verbatim copy of t3-handoff
# bin/t3-pqc-tls-guard, sha256 a1945a35aa58b8e182f0d0681cab7c96b2127f125f767aa7454a8571fb64a117)
# on the checked-out commit. A finding fails the job: this repo's PQC-KX work is done.
set -euo pipefail

root=$(git rev-parse --show-toplevel)
tmp=$(mktemp -d)
trap 'rm -r -- "$tmp"' EXIT

# Every Python base image stays on Debian trixie (OpenSSL >= 3.5), pinned by digest.
for f in "$root/Dockerfile" "$root/kit/Dockerfile"; do
  if ! grep -Eq '^FROM python:[0-9.]+-slim-trixie@sha256:[a-f0-9]{64}( |$)' "$f"; then
    echo "${f#"$root/"}: base image must be python:<version>-slim-trixie pinned by digest" >&2
    exit 1
  fi
done

# The guard scans origin/main of $T3_PQC_WORK/<repo>; point that at a clone of HEAD.
repo="$tmp/work/nntune-ingest-companion"
git clone -q --no-local --no-checkout "$root" "$repo"
git -C "$repo" update-ref refs/remotes/origin/main "$(git -C "$root" rev-parse HEAD)"
mkdir -p "$tmp/handoff/progress/optloop"
echo '{"products": {"nntune-ingest-companion": {"repos": ["nntune-ingest-companion"]}}}' \
  > "$tmp/handoff/progress/optloop/config.json"
echo '{"products": {"nntune-ingest-companion": {"row": "PQC-KX"}}}' > "$tmp/handoff/pqc-tls-guard.json"

T3_PQC_HANDOFF="$tmp/handoff" T3_PQC_WORK="$tmp/work" python3 -I "$root/ci/t3-pqc-tls-guard" --no-fetch
