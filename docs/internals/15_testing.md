# Testing

## What to test

- **Proof is not a permanent test.** Every fix needs proof in the PR: a repro, a temporary test or a staging run. Zero new tests is a valid outcome for a narrow fix.
- **Keep bar.** Commit a new test only when it catches a realistic regression that existing tests miss, and either an operator would hit it or it guards the Access check, scratch wiping, the validator or tag correctness.
- **Leave out:** trivial logic, mock-call mirrors, exotic edges with harmless outcomes, page copy and spacing.
- **Extend before you add.** Add a case to an existing test before writing a new one.
- **No sleeps.** A test that needs a timeout or a retry to pass is wrong.

## Suites

- `tests/worker.test.js`: the Worker front door (Access verification, routing, headers), with signed test tokens from `tests/access-fixture.js`.
- `tests/validator_test.py`, `tests/dropbox_client_test.py`: the FLAC validator and the service-token CLI.
- `tests/integration.test.js`: the local Worker and Chromium against the Docker image, with generated FLACs and fixture responses (`tests/fixture/sitecustomize.py`) for AcoustID, MusicBrainz and Cover Art Archive.
- `tests/pqc_tls_test.py`: run inside the `pqc-test` Docker stage; the runtime image must offer X25519MLKEM768.

The Cloudflare-managed container lifecycle and the live Access policy are only covered by the staging release smoke.
