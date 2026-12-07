# Scripts

- `scripts/dropbox-client.py` is a product tool (the service-token CLI documented in [docs/api.md](../api.md)); keep it on the Python standard library.
- `scripts/check-request-reference.sh` runs inside the release workflow against a live environment; it reads `DROPBOX_URL`, the Access service token and `RUNNER_TEMP`.
- `ci/t3-pqc-tls-guard` is a verbatim copy of the fleet guard; change it upstream, then recopy it and its sha256 in `ci/pqc-tls-guard.sh`.
- `scripts/setup-worktree.sh` and `scripts/check-changed.sh` come from the repo blueprint.
