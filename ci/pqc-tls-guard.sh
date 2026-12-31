#!/usr/bin/env bash
# Keep the static policy and the two runtime images in sync.
set -euo pipefail

root=$(git rev-parse --show-toplevel)
policy_sha256=8be6cbd397e2eb72ae1a18495ef41098161e8093e8b04bf2ea4333b3971ab74b
if [[ "$(sha256sum < "$root/ci/check_tls.py")" != "$policy_sha256  -" ]]; then
  echo "TLS policy digest changed. Review the policy and its fixtures before updating the pin." >&2
  exit 1
fi

pinned='^FROM python:[0-9.]+-slim-trixie@sha256:[a-f0-9]{64}( AS [A-Za-z0-9_-]+)?$'
for f in "$root/Dockerfile" "$root/kit/Dockerfile"; do
  bases=$(grep -Ei '^[[:space:]]*FROM[[:space:]]+python:' "$f" || true)
  if [[ -z "$bases" ]] || grep -Evq "$pinned" <<<"$bases"; then
    echo "${f#"$root/"}: every Python base must be python:<version>-slim-trixie pinned by digest" >&2
    exit 1
  fi
done
runtime_base=$(sed -nE 's/^FROM (python:[^ ]+).*/\1/p' "$root/Dockerfile")
kit_base=$(sed -nE 's/^FROM (python:[^ ]+).*/\1/p' "$root/kit/Dockerfile")
if [[ "$kit_base" != "$runtime_base" ]]; then
  echo "kit/Dockerfile: base must equal the tested runtime base ($runtime_base)" >&2
  exit 1
fi

python3 -IS "$root/ci/check_tls_test.py"
python3 -IS "$root/ci/check_tls.py"
