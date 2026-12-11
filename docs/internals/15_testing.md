# Testing

## What to test

- **Proof is not a permanent test.** Every fix needs proof in the PR: a repro, a temporary test or a staging run. Zero new tests is a valid outcome for a narrow fix.
- **Keep bar.** Commit a new test only when it catches a realistic regression that existing tests miss, and either an operator would hit it or it guards the Access check, scratch wiping, the validator or tag correctness.
- **Leave out:** trivial logic, mock-call mirrors, exotic edges with harmless outcomes, page copy and spacing.
- **Extend before you add.** Add a case to an existing test before writing a new one.
- **No sleeps.** A test that needs a timeout or a retry to pass is wrong.

## Suites

`make test` runs every suite except the workflow tests, which CI runs with `node --test .github/scripts/*.test.cjs`. The release test there runs the real release resolver against a fake `gh`. The integration test drives the local Worker and Chromium against the Docker image, where `tests/fixture/sitecustomize.py` answers AcoustID, MusicBrainz and Cover Art Archive and refuses any other request. The Cloudflare-managed container lifecycle and the live Access policy are only covered by the staging release smoke.
