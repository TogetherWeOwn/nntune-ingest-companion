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
