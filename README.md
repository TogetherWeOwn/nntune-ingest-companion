# NNTune Ingest Companion

The drop box prepares one FLAC album at a time. Open the Access-gated page, then drop an album folder with any disc subfolders or select the FLAC files. Select **Prepare album** to upload the selection and see each track’s progress. If beets finds an ambiguous match, the page explains why and shows candidate MusicBrainz releases. Pick a release or enter its ID within five minutes. Keep the tab open so the browser can resend the original files after the first attempt's scratch space has been wiped.

## Phase A

- The Worker verifies the Access application JWT on every request, including static assets. Page loads come from Worker assets. The first upload chunk starts the shared `DropBoxContainer`.
- Tracks upload in order using SHA-256-verified chunks of at most 32 MiB. The `basic` container accepts up to 256 tracks, 1 GiB per track and 2 GiB per album, leaving scratch space for metadata rewrites.
- The container runs `flac -t`, uses the beets autotagger with MusicBrainz and optional fpcalc/AcoustID, embeds a verified Cover Art Archive thumbnail up to 1000 pixels on either axis, and validates the final tags and album numbering. It retains distinct artist credits and artist MBIDs as separate Vorbis frames. The complete metadata prefix must fit within 8 MiB.
- Preparation runs inside a streaming request with heartbeats. The container wipes its temporary album directory and beets DB before returning a result, including `needs-review`. Failed uploads, cancellation, expiry, and process restart also clear scratch. Cloudflare stops the container after five idle minutes.
- `prep-only` displays the validated release and track count. Publishing to the NNTune library depends on the live Rank 158 ingest API for Scheme-2 AEAD and ciphertext upload. The companion has no NNTune DB, KV or KEK bindings.

## Phase A.5

Scripts can upload, prepare, review, retry, and cancel albums with an Access Service Token. `GET /api/info` reports capabilities without waking the container. See the API reference for credentials, endpoints, and CLI examples. [Drop-box API](docs/api.md)

## Deployment

The Operator confirmed Containers entitlement at a $0 added base fee on the primary Workers Paid account. Both environments inherit that account from `wrangler.toml`. The config targets `drop-staging.nntune.com` and `drop.nntune.com` with workers.dev and preview URLs disabled.

Set up an Access application for each hostname with an owner Allow policy and a Service Auth policy for that environment’s smoke-test token. Use the `staging` and `production` GitHub environments restricted to `main`. Each needs environment secrets for `CLOUDFLARE_API_TOKEN` (primary account only, Workers and Containers deploy and custom domain route permissions), `ACCESS_ISSUER` (HTTPS Access team origin), `ACCESS_AUD` (application audience), `CF_ACCESS_CLIENT_ID`, and `CF_ACCESS_CLIENT_SECRET`. The optional `ACOUSTID_API_KEY` enables fingerprint lookup.

Dispatch **Release drop box** from `main` for staging. The run checks anonymous access and the authenticated passive API, waits until the container application runs the deployed digest with no active rollout, prepares a generated one-track album against a known MusicBrainz release in the container (expecting `needs-review` with that release as the first candidate), then records the container image digest. Verify an album through the owner browser and the service-token CLI. Use the Cloudflare Containers instance list to observe the instance running after upload and stopped after five idle minutes. Reopen the page and check `/api/info` while idle, then confirm they leave the instance stopped.

After release review, dispatch production from `main` with the successful staging run ID. Releases cannot be re-run; dispatch a new one instead. The staging run must have passed the rollout wait and the container smoke. Before deploying, production finds the previous release from the run names (`… production from run <id>`), confirms its image record (kept 90 days) has at least a day left, and writes the rollback dispatch into the job summary. It stops if that record has expired unless `offline_rollback_ok` accepts the offline rollback below. The workflow checks out the staged commit, which must be on `main`, and deploys its exact staged digest, then runs the same checks on production. Monitor for 30 minutes. If a production check fails or the watch shows a regression, roll back at once: dispatch production with the staging run ID of the previous release, and the workflow redeploys that commit's Worker and image. Run `46748647450` (the last release before the container smoke existed) is admitted only for that rollback, with its commit and image digest pinned in the workflow. A production smoke that reports the container busy with another album retries for up to 25 minutes. For a first release rollback, or the offline rollback, remove the production Worker custom domain route and stop the container. Keep the Access policy in place.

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
