#!/usr/bin/env bash
set -euo pipefail
cd "$(dirname "${BASH_SOURCE[0]}")/.."
unset GIT_DIR GIT_WORK_TREE GIT_COMMON_DIR GIT_INDEX_FILE

case "${#}:${1:-}" in
  1:unit)
    node --test .github/scripts/*.test.cjs
    make typecheck
    python3 -I ci/wrangler-guard.py
    python3 -I -S tests/dropbox_client_test.py
    ;;
  *)
    echo "usage: agent-check.sh unit" >&2
    exit 64
    ;;
esac
