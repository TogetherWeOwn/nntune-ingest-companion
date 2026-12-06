# Development

## First checkout

Use Node 24, Docker, `ffmpeg`, `flac` and `metaflac`.

```sh
npm ci
npx playwright install chromium
node --test tests/worker.test.js
python3 tests/validator_test.py
python3 tests/dropbox_client_test.py
node --test tests/integration.test.js
npx wrangler deploy --dry-run --env staging
npx wrangler deploy --dry-run --env production
```

The integration test runs the local Worker and Chromium against the Docker image over a test HTTP binding. It uses generated FLACs, signed Access test tokens and fixture responses for AcoustID, MusicBrainz and Cover Art Archive. The Cloudflare-managed container lifecycle and live Access policy require staging verification.

## Make targets

CI runs the same commands through `make` (`.github/workflows/ci.yml`):

| Target | Runs |
| --- | --- |
| `make deps` | `npm ci` and Playwright Chromium with its system packages (CI) |
| `make lint` | `shellcheck` on the shell scripts and the PQC TLS guard (`ci/pqc-tls-guard.sh`) |
| `make typecheck` | a syntax check of every JavaScript and Python file (the code has no type annotations) |
| `make test` | the four test suites above and the `pqc-test` Docker stage |
| `make build` | both Wrangler deploy dry runs |
| `make check` | fmt-check, lint, typecheck and test |

`ci/pqc-tls-guard.sh` runs the fleet PQC TLS guard (`ci/t3-pqc-tls-guard`, a verbatim copy) on the checked-out commit and requires every Python base image to be `python:<version>-slim-trixie` pinned by digest, with `kit/Dockerfile` on the same base as the tested runtime. `docker build --target pqc-test .` checks that the runtime image offers the hybrid post-quantum group X25519MLKEM768.

The ingest kit runs on its own; see [kit/README.md](../../kit/README.md).
