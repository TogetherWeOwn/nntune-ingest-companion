# NNTune Ingest Companion

The drop box prepares one FLAC album at a time. Open the Access-gated page, then drop an album folder with any disc subfolders or select the FLAC files. Select **Prepare album** to upload the selection and see each track’s progress. If beets finds an ambiguous match, the page explains why and shows candidate MusicBrainz releases. Pick a release or enter its ID within five minutes. Keep the tab open so the browser can resend the original files after the first attempt's scratch space has been wiped.

## Phase A

- The Worker verifies the Access application JWT on every request, including static assets. Page loads come from Worker assets. The first upload chunk starts the shared `DropBoxContainer`.
- Tracks upload in order using SHA-256-verified chunks of at most 32 MiB. The `basic` container accepts up to 256 tracks, 1 GiB per track and 2 GiB per album, leaving scratch space for metadata rewrites.
- The container runs `flac -t`, uses the beets autotagger with MusicBrainz and optional fpcalc/AcoustID, embeds a verified Cover Art Archive thumbnail up to 1000 pixels on either axis, and validates the final tags and album numbering. It retains distinct artist credits and artist MBIDs as separate Vorbis frames. The complete metadata prefix must fit within 8 MiB.
- Preparation runs inside a streaming request with heartbeats. The container wipes its temporary album directory and beets DB before returning a result, including `needs-review`. Cancellation, expiry, and process restart also clear scratch. After an interrupted upload, accepted chunks stay for a [limited time](docs/api.md#how-long-staged-audio-stays) so that it can resume. Cloudflare stops the container after five idle minutes.
- `prep-only` displays the validated release and track count. Publishing to the NNTune library depends on the live Rank 158 ingest API for Scheme-2 AEAD and ciphertext upload. The companion has no NNTune DB, KV or KEK bindings.

## Phase A.5

Scripts can upload, prepare, review, retry, and cancel albums with an Access Service Token. `GET /api/info` reports capabilities without waking the container. See the API reference for credentials, endpoints, and CLI examples. [Drop-box API](docs/api.md)

## Deployment and local verification

Releases, the container smoke, production promotion and rollback (including the offline rollback) are in the [release runbook](docs/operations/03_release.md). Local verification is in the [development runbook](docs/operations/00_development.md#first-checkout).

The original local drop-folder workflow is under [kit/](kit/).


## Documentation

- [Drop-box API](./docs/api.md)
- [User guide](./docs/user/README.md)
- [Release runbook](./docs/operations/03_release.md)
- [Ingest kit](./kit/README.md)

[All docs](./docs/README.md) has the full list.

## Contributing

We have limited review capacity. Small, focused fixes are the most likely to be merged. Features need an approved discussion first.

- Read [CONTRIBUTING.md](./CONTRIBUTING.md) before you report a bug or open a pull request.
- Put feature requests in [Ideas](https://github.com/TogetherWeOwn/nntune-ingest-companion/discussions/categories/ideas).
- Build from source with the [development runbook](./docs/operations/00_development.md#first-checkout). The [architecture overview](./docs/internals/01_architecture.md) explains how it works.

## License

Copyright (c) 2026 TWO Gaming LLC. All rights reserved. No licence is granted to use, copy, modify, or distribute the source code; see [LICENSE](./LICENSE).

## Trademarks

The **NNTune Ingest Companion** name, wordmark, logos, and application icons belong to TWO Gaming LLC. Do not use them in a way that suggests official status, sponsorship, or affiliation. For permission requests or to report impersonation, contact [legal@two.gg](mailto:legal@two.gg).
