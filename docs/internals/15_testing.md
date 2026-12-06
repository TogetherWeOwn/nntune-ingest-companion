# Testing

## What to test

TODO(owner): the keep bar for new tests, and what is not worth testing.

## Suites

- `tests/worker.test.js`: the Worker front door (Access verification, routing, headers), with signed test tokens from `tests/access-fixture.js`.
- `tests/validator_test.py`, `tests/dropbox_client_test.py`: the FLAC validator and the service-token CLI.
- `tests/integration.test.js`: the local Worker and Chromium against the Docker image, with generated FLACs and fixture responses (`tests/fixture/sitecustomize.py`) for AcoustID, MusicBrainz and Cover Art Archive.
- `tests/pqc_tls_test.py`: run inside the `pqc-test` Docker stage; the runtime image must offer X25519MLKEM768.

The Cloudflare-managed container lifecycle and the live Access policy are only covered by the staging release smoke.
