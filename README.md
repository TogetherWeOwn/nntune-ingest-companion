# NNTune Ingest Companion (`nntune-dropbox-*`)

Private auto-sleeping Cloudflare Containers + Cloudflare Access Web UI FLAC drop-box companion for NNTune (`nntune-dropbox-staging` / `nntune-dropbox-production`).

## Architecture

- **Edge Auth:** Cloudflare Access owner-only policy (`workers_dev = false`) + Worker-level `Cf-Access-Jwt-Assertion` verification.
- **Front-Door Worker + Static Assets (`[assets]`):** Serves the private drag-and-drop Web UI (recursive album folder drop, per-track progress, `needs-review` inspection) without waking the Container until files are uploaded.
- **Chunked / Per-Track Upload:** Sends one FLAC file at a time; files `>32 MiB` are sliced into `<=32 MiB` HTTP chunks with per-chunk SHA-256 to stay safely under Cloudflare's 100 MB request cap.
- **Auto-Waking / Auto-Sleeping Container Durable Object (`DropBoxContainer`):**
  - `sleepAfter = "5m"`, `max_instances = 1` (`$0` idle cost within the existing `$5/mo` Workers Paid plan, pending pre-deploy Cloudflare Containers billing/entitlement verification).
  - Ephemeral per-batch pipeline: stage chunks → `flac -t` → `beets` + `fpcalc` (AcoustID + MusicBrainz + cover art `<=1000px` / `<8 MiB` metadata) → Rank-156-parity FLAC tag/sequence validator → 1-click MusicBrainz Release ID override UI for `needs-review` matches → ADR 0015 Scheme-2 AEAD client-side encryption (`nntune-seal` / `media_envelope_vectors.txt`) → `POST /v1/ingest/sessions` + ciphertext part PUTs + completion → strict `finally:` wipe of temp batch directory and ephemeral beets DB.
- **Zero-KEK-Exposure Boundary:** Never holds NNTune's Worker KEK and never shares internal DB/KV bindings with `TogetherWeOwn/nntunev2`.

## Baseline Kit

Tested local scripts, `beets` config, Picard tagger script, and baseline `Dockerfile` are preserved under [`kit/`](kit/).
