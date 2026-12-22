# Development

## First checkout

Use Node 24, Python 3.11 or later, Docker, `ffmpeg`, `flac`, `metaflac` and `shellcheck`.

```sh
make setup
npx playwright install chromium
make check build
```

`make check build` runs what CI runs. The [Makefile](../../Makefile) lists the commands behind each target, and [15_testing.md](../internals/15_testing.md) says what each suite covers and what only staging can check.

The ingest kit runs on its own; see [kit/README.md](../../kit/README.md).

## Check a local submission

The `cover-test` image stage also runs the [synthetic submission tests](../../tests/submission_test.py). Run `docker build --target cover-test --progress=plain .` with the build dependencies available. The tests supply local provider responses and compare decoded audio at each position.

For a synthetic rehearsal, check that every source file explicitly identifies its edition (`MUSICBRAINZ_ALBUMID`), recording (`MUSICBRAINZ_TRACKID`), disc (`DISCNUMBER`) and position on the disc (`TRACKNUMBER`). Even on a single disc, local submission requires `DISCNUMBER=1` in the file. If the tags also declare disc or track totals, they must match the release. The kit can default the manifest’s disc number to 1 when the tag is absent.

Keep a trusted version 1 kit manifest from that checked source. Pass the source directory, that manifest and a separate local outbox to [`submit_local`](../../container/submission.py) under the fixture providers. After interruption, repeat the call with the original manifest. Regenerating it from changed files would lose the evidence needed to detect a swap. If the album was refused before any track was prepared, correct the source and pass a new manifest. Resume checks cached copies for damage and prepares them again if the provider tags or artwork have changed. Only the completed release directory counts as a submission. Cleanup deletes only the files that `submit_local` can identify as its own. If `.<release>.pending` stays in the outbox after delivery, check its files before you delete it. If a call refuses the album because of a file in that folder, move the file out and repeat the call. The HTTP service stays in `prep-only` mode and wipes scratch as usual.
