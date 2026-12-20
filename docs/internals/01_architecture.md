# Architecture

The drop box is one Cloudflare Worker (`worker/`) with static assets (`public/`) and one Containers-backed Durable Object, `DropBoxContainer`, that runs the Python preparation server (`container/`). The ingest kit (`kit/`) is a separate local workflow; its validator `kit/nntune-validate-flac.py` is also the container's `validate_flac.py` (see `Dockerfile`).

## Trust boundaries

- Cloudflare Access is the outer gate. The Worker verifies the Access application JWT (signature, issuer, audience, expiry, issued-at) on every request, including static assets, and ties each batch to the verified identity that created it. See [Drop-box API · Authentication](../api.md#authentication).
- Browser writes (upload, prepare, cancel, explicit wake) need an `Origin` that exactly matches the drop-box origin. Service tokens may omit `Origin` only when they carry no `CF_Authorization` cookie.
- The container holds uploaded audio only in scratch (`DROPBOX_SCRATCH`, `/scratch`). It wipes the album directory and beets DB before returning any outcome, including `needs-review`, and on failure, cancellation, expiry and restart. An interrupted request is not an outcome: its own bytes are discarded when it ends, and accepted chunks stay for the rest of the idle window so the same caller can resume. Only an acknowledged chunk renews that window, including a resent one. Expiry and cancellation wait for the active request, so clients must treat audio as staged until `DELETE` is confirmed. A first chunk can arrive after `DELETE`, so absence alone is not proof. The container refuses IDs that it remembers as closed, but that memory is bounded and lost on restart, so clients confirm a cleanup only when every first chunk got a definite reply ([Confirm that audio is gone](../api.md#confirm-that-audio-is-gone)). If no chunk was accepted yet, the batch is wiped to free the drop box.
- `prep-only` is the only mode deployed. The companion has no NNTune DB, KV or KEK bindings; publishing to the library waits for the live Rank 158 ingest API (Scheme-2 AEAD and ciphertext upload).

## Durable decisions

- One album at a time: the container is shared and holds one batch; others get `409 batch_active` with `Retry-After`.
- Uploads are ordered, SHA-256-verified chunks of at most 32 MiB; limits are 256 tracks, 1 GiB per track and 2 GiB per album (the `basic` instance leaves scratch room for metadata rewrites).
- `GET /api/info` is served by the Worker without waking the container; only the first chunk of track 0 or an explicit `?wake=1` starts it. Cloudflare stops it after five idle minutes.
- Production only ever runs an image digest a staging run built, smoked and recorded (see the [release runbook](../operations/03_release.md)).
- Every Python image stays on Debian trixie (OpenSSL 3.5+), pinned by digest, so outbound TLS offers the hybrid post-quantum group X25519MLKEM768. `ci/pqc-tls-guard.sh` and the `pqc-test` Docker stage enforce it.
