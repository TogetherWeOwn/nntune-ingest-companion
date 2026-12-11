#!/usr/bin/env bash
# Runs the fleet PQC TLS guard on the checked-out commit. A finding fails the job:
# this repo's PQC-KX work is done.
set -euo pipefail

root=$(git rev-parse --show-toplevel)
tmp=$(mktemp -d)
trap 'rm -r -- "$tmp"' EXIT

upstream_sha256=0a49205754f9ed78905b261ab691aa3163e4f18ad966e81230ba13cb60561900
if [[ "$(sha256sum < "$root/ci/t3-pqc-tls-guard")" != "$upstream_sha256  -" ]]; then
  echo "ci/t3-pqc-tls-guard: not the pinned copy of t3-handoff bin/t3-pqc-tls-guard. Change the guard upstream, recopy it here and update upstream_sha256 in ci/pqc-tls-guard.sh." >&2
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

# The guard scans origin/main of $T3_PQC_WORK/<repo>; point that at a clone of HEAD.
repo="$tmp/work/nntune-ingest-companion"
git clone -q --no-local --no-checkout "$root" "$repo"
git -C "$repo" update-ref refs/remotes/origin/main "$(git -C "$root" rev-parse HEAD)"
mkdir -p "$tmp/handoff/progress/optloop"
echo '{"products": {"nntune-ingest-companion": {"repos": ["nntune-ingest-companion"]}}}' \
  > "$tmp/handoff/progress/optloop/config.json"
echo '{"products": {"nntune-ingest-companion": {"row": "PQC-KX"}}}' > "$tmp/handoff/pqc-tls-guard.json"

# The guard exits 0 when a repo was not scanned, so require a clean scan explicitly.
T3_PQC_HANDOFF="$tmp/handoff" T3_PQC_WORK="$tmp/work" python3 -I "$root/ci/t3-pqc-tls-guard" --no-fetch --json \
  > "$tmp/report.json"
python3 -I - "$tmp/report.json" <<'PY'
import json, sys
report = json.load(open(sys.argv[1]))["nntune-ingest-companion"]
print(json.dumps(report))
sys.exit(0 if report["status"] == "ok" and not report["findings"] and not report["gaps"] else 1)
PY
