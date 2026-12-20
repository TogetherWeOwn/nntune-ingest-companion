# NNTune Ingest Companion user guide

The drop box prepares one FLAC album at a time for NNTune. Open the Access-gated page, drop an album folder (disc subfolders are fine) or select its FLAC files, and select **Prepare album**. If the match is ambiguous, the page shows candidate MusicBrainz releases; pick one or enter its ID within five minutes, and keep the tab open so the browser can resend the files.

If a title appears more than once, check each copy’s track number and, for multi-disc albums, its disc number. A release ID alone cannot distinguish the recordings. If the drop box flags a conflict, add any missing files or correct the tags on copies and select those files again. Keep the originals unchanged.

- Scripts: [Drop-box API](../api.md) and its Python CLI.
- Local preparation without the drop box: the [ingest kit](../../kit/README.md).
