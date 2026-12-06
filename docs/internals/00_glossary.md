# Glossary

- **Drop box**: this service, the Access-gated page and API at `drop.nntune.com` (staging `drop-staging.nntune.com`).
- **Batch**: one album upload, named by a lowercase UUID the client generates. A batch belongs to the identity that opened it.
- **Track** / **chunk**: tracks are numbered from zero in album order; each uploads as chunks of at most 32 MiB with `X-Chunk-Offset` and `X-Chunk-SHA256`.
- **Prepare**: the container step that tests, tags, adds cover art and validates a complete batch, then wipes scratch.
- **`prepared` / `needs-review` / `failed`**: the final outcomes of a prepare. `needs-review` carries the ranked MusicBrainz candidates.
- **`prep-only`**: the mode in which the drop box validates and reports, without publishing to the NNTune library.
- **Scratch**: the container's temporary album directory (`/scratch`), wiped before every outcome.
- **Service token**: a Cloudflare Access service credential (`CF-Access-Client-Id`, `CF-Access-Client-Secret`) for scripts and the release smoke.
- **Staging run**: a successful `staging` dispatch of **Release drop box**; production promotes one by its run ID.
- **Ingest kit**: the local Picard, beets and drop-folder tools under `kit/`.
