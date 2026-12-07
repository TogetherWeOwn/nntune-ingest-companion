# Use NNTune Ingest Companion

There is nothing to install for the browser: sign in at `https://drop.nntune.com` through Cloudflare Access.

For scripts, use `scripts/dropbox-client.py` (Python standard library only) with an Access service token: set `DROPBOX_URL`, `CF_ACCESS_CLIENT_ID` and `CF_ACCESS_CLIENT_SECRET`, then follow [Drop-box API · Python CLI](../api.md#python-cli).

To prepare albums locally instead, follow the [ingest kit](../../kit/README.md) (Picard, or Docker with beets).
