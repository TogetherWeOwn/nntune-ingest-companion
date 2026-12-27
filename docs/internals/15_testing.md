# Testing

## What to test

"Assert what the code's users can observe, so that the test fails when that behavior breaks and keeps passing when only the internals change." ([pstack](https://github.com/backnotprop/pstack/blob/main/skills/principle-test-behavior-not-implementation/SKILL.md))

## Suites

`make test` runs every suite except two. `make test-watcher` runs the offline watcher recovery tests, which need only Python and have their own CI job. CI runs the workflow tests with `node --test .github/scripts/*.test.cjs`. The release test there runs the real release resolver against a fake `gh`. The integration test drives the local Worker and Chromium against the Docker image, where `tests/fixture/sitecustomize.py` answers AcoustID, MusicBrainz and Cover Art Archive and refuses any other request. The Cloudflare-managed container lifecycle and the live Access policy are only covered by the staging release smoke.
