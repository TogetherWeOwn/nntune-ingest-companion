# Release runbook

How the drop box ships. The whole flow lives in `.github/workflows/release.yml` (**Release drop box**), dispatched by hand from `main`. It deploys the Worker and its container image to `staging`, then promotes the exact staged commit and image digest to `production`.

## One-time setup

The Operator confirmed Containers entitlement at a $0 added base fee on the primary Workers Paid account. Both environments inherit that account from `wrangler.toml`. The config targets `drop-staging.nntune.com` and `drop.nntune.com` with workers.dev and preview URLs disabled.

Set up an Access application for each hostname with an owner Allow policy and a Service Auth policy for that environment’s smoke-test token. Use the `staging` and `production` GitHub environments restricted to `main`. Each needs environment secrets for `CLOUDFLARE_API_TOKEN` (primary account only, Workers and Containers deploy and custom domain route permissions), `ACCESS_ISSUER` (HTTPS Access team origin), `ACCESS_AUD` (application audience), `CF_ACCESS_CLIENT_ID`, and `CF_ACCESS_CLIENT_SECRET`. The optional `ACOUSTID_API_KEY` enables fingerprint lookup.

## Staging

Dispatch **Release drop box** from `main` for staging. The run checks anonymous access and the authenticated passive API, waits until the container application runs the deployed digest with no active rollout, prepares a generated one-track album against a known MusicBrainz release in the container (expecting `needs-review` with that release as the first candidate), then records the container image digest. Verify an album through the owner browser and the service-token CLI. Use the Cloudflare Containers instance list to observe the instance running after upload and stopped after five idle minutes. Reopen the page and check `/api/info` while idle, then confirm they leave the instance stopped.

## Production

After release review, dispatch production from `main` with the successful staging run ID. Releases cannot be re-run; dispatch a new one instead. The staging run must have passed the rollout wait and the container smoke. Before deploying, production finds the previous release from the run names (`… production from run <id>`), confirms its image record (kept 90 days) has at least a day left, and writes the rollback dispatch into the job summary. It stops if that record has expired unless `offline_rollback_ok` accepts the offline rollback below. The workflow checks out the staged commit, which must be on `main`, and deploys its exact staged digest, then runs the same checks on production. Monitor for 30 minutes.

## Rollback

If a production check fails or the watch shows a regression, roll back at once: dispatch production with the staging run ID of the previous release, and the workflow redeploys that commit's Worker and image. Run `46748647450` (the last release before the container smoke existed) is admitted only for that rollback, with its commit and image digest pinned in the workflow. A production smoke that reports the container busy with another album retries for up to 25 minutes.

### Offline rollback

For a first release rollback, or the offline rollback, remove the production Worker custom domain route and stop the container. Keep the Access policy in place.

## Why there is no nightly train yet

The blueprint's scheduled nightly→stable train (`release_service`) is not enabled here: its deploy jobs have no slot for the environment secrets, Node setup and image-digest promotion this workflow needs. Until it does, this workflow is the release. Versions, when tags start, are semver (`vX.Y.Z`); the repository has no tags today.
