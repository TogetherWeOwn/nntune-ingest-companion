---
name: test-dropbox
description: Verify a drop-box change end to end, locally against the Docker image and then on staging. Use after changing worker/, public/, container/, scripts/dropbox-client.py or the Dockerfile.
---

# Test the drop box

1. Locally (Node 24, Docker, `ffmpeg`, `flac`, `metaflac`): `npm ci`, `npx playwright install chromium`, then run the test that covers the change (`node --test tests/worker.test.js`, `python3 tests/validator_test.py`, `python3 tests/dropbox_client_test.py`) and `node --test tests/integration.test.js`, which runs the local Worker and Chromium against the Docker image with generated FLACs and fixture MusicBrainz, AcoustID and Cover Art Archive responses.
2. The live Access policy and the Cloudflare-managed container lifecycle only exist on staging. When the owner asks for a staging release, follow [the release runbook](../../../docs/operations/03_release.md#staging) and report the run's smoke result.

Report which suites ran, their output, and anything you could not run.
