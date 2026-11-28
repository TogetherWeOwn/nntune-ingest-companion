# NNTune Ingest Companion

The drop box prepares one FLAC album at a time. Open the Access-gated page, then drop an album folder with any disc subfolders or select the FLAC files. Each track has a progress bar. If beets finds an ambiguous match, the page explains why and shows candidate MusicBrainz releases. Pick a release or enter its ID within five minutes. Keep the tab open so the browser can resend the original files after the first attempt's scratch space has been wiped.

## Phase A

- The Worker verifies the Access application JWT on every request, including static assets. Page loads come from Worker assets. The first upload chunk starts the shared `DropBoxContainer`.
- Tracks upload in order using SHA-256-verified chunks of at most 32 MiB. The `basic` container accepts up to 256 tracks, 1 GiB per track and 2 GiB per album, leaving scratch space for metadata rewrites.
- The container runs `flac -t`, uses the beets autotagger with MusicBrainz and optional fpcalc/AcoustID, embeds a verified Cover Art Archive thumbnail up to 1000 pixels on either axis, and validates the final tags and album numbering. It retains distinct artist credits and artist MBIDs as separate Vorbis frames. The complete metadata prefix must fit within 8 MiB.
- Preparation runs inside a streaming request with heartbeats. The container wipes its temporary album directory and beets DB before returning a result, including `needs-review`. Failed uploads, cancellation, expiry, and process restart also clear scratch. Cloudflare stops the container after five idle minutes.
- `prep-only` displays the validated release and track count. Phase B will add Scheme-2 AEAD and ciphertext upload through `POST /v1/ingest/sessions` after Rank 158. The companion has no NNTune DB, KV or KEK bindings.

## Phase A.5

Scripts can upload, prepare, review, retry, and cancel albums with an Access Service Token. `GET /api/info` reports capabilities without waking the container. See the API reference for credentials, endpoints, and CLI examples. [Drop-box API](docs/api.md)

## Deployment

The Operator confirmed Containers entitlement at a $0 added base fee on the primary Workers Paid account. Both environments inherit that account from `wrangler.toml`. The config targets `drop-staging.nntune.com` and `drop.nntune.com` with workers.dev and preview URLs disabled.

A live rollout requires a protected release workflow and an owner-only Cloudflare Access application for each hostname. Provide each environment's `ACCESS_ISSUER` (the HTTPS team origin) and `ACCESS_AUD` (the application audience). Set the optional `ACOUSTID_API_KEY` as a Worker secret to enable fingerprint lookup.

## Local verification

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

The original local drop-folder workflow is under [kit/](kit/).
