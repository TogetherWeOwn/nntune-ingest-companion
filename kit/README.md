# NNTune Music Ingest Kit (Picard + beets + Drop-Folder Pipeline)

Everything here matches NNTune's exact FLAC parser and album-matching rules so your music imports cleanly on the first try.

The validator preserves individual artist credits and MusicBrainz artist IDs, deduplicates identical values, and rejects conflicting singular tags. It checks the 8 MiB metadata prefix and requires contiguous disc numbers and track numbers starting at 1. The manifest keeps the first valid artist value in `tags` for existing consumers and all valid values in `multi_value_tags`.

---

## Option A: Manual GUI Prep with MusicBrainz Picard

1. **Install MusicBrainz Picard** (Windows, macOS, or Linux) from picard.musicbrainz.org.
2. **Enable AcoustID fingerprinting** (identifies untagged files by sound):
   - Open **Options → Fingerprinting**
   - Select **Use AcoustID** and follow the one-click link to sign in / get your free AcoustID API key.
3. **Configure clean FLAC / Vorbis tags**:
   - Open **Options → Tags**
   - Keep **Write tags to files** checked.
   - Under **Before Tagging**, uncheck **Preserve embedded images** if old files contain oversized 10+ MB scans.
4. **Cap embedded cover art size**:
   - Open **Options → Cover Art → Cover Art Archive**
   - Set max image size to **1200px or 1000px** (keeps metadata blocks compact and well under NNTune's 8 MiB metadata prefix limit).
5. **Install the NNTune Tagger Script**:
   - Open **Options → Scripting**
   - Click **Add new script**, name it `NNTune Clean Tags`, check the box to enable it, and paste the full contents of `picard-nntune-tagger.pts`.
   - Click **Make It So!** / **Save**.
6. **Workflow per album batch**:
   - **Add Folder** (drag albums into the left pane) → **Cluster** → **Lookup** (if already partially tagged) or **Scan** (AcoustID fingerprint for untagged files).
   - Confirm each album turns **gold** on the right pane with complete green/musical-note track slots (`1..N` on each disc).
   - Press **Ctrl+S** (**Save**) to write clean NNTune-ready tags.

---

## Option B: Automated Drop-Folder Pipeline (`beets` + AcoustID + Validator)

### 1. Get your free AcoustID API key
Sign in at https://acoustid.org/new-application, copy your application key, and paste it into `beets-config.yaml` under `acoustid: apikey:`.

### 2. Run via Docker (recommended — bundles `beets`, `fpcalc`, `flac`, `metaflac`)
```bash
mkdir -p music/inbox music/ready music/needs-review music/logs
touch music/beets-library.db
docker compose up -d
```
Drop any raw or untagged FLAC album folder into `music/inbox/`:
- **Confident matches** are fingerprinted, tagged with MusicBrainz IDs, FLAC-integrity checked (`flac -t`), multi-value normalized, validated, given an `nntune-manifest.json`, and moved to `music/ready/`.
- **Ambiguous or unmatched albums** are never guessed — they move to `music/needs-review/` with `.nntune-reason.txt` explaining why so you can inspect them in Picard.

During an import, the album waits in a hidden folder in `music/inbox/`, and beets works on a copy of it and of its library. An album appears in `music/ready/` and in your beets library only when it is complete and valid. If beets skips a track, everything that it did not import goes to `music/needs-review/`.

The watcher never changes or deletes what you drop in `music/inbox/`. When it is done with an album, it sets the original aside in `music/inbox/.nntune-originals/`, with its logs and scans. If a program was still writing to a file, the original has all of it. If you drop a link to a folder, only the link moves there, and the files that it leads to stay as they are.

The originals need as much space as the albums themselves, and the watcher never removes them. Delete them when you have checked the result:
```bash
docker compose exec nntune-ingest-companion rm -r /data/inbox/.nntune-originals
```
With Docker, an album that you put straight into `music/ready/` and that fails validation is set aside in the same way, in a `.nntune-originals/` folder beside it. Without Docker, an album that goes to `music/needs-review/` as a whole is the original itself.

If the watcher stops, the next start finishes the import or the move. Anything that you drop in the meantime is a separate album, also when it has the same name. An album never joins a folder that is already there. If a folder or an older library entry has its name, it gets a number after the name. Files dropped straight into `music/ready/` stay there when they fail validation, so put each album in its own folder.

### 3. Run directly without Docker (Linux/macOS with `flac`, `metaflac`, `fpcalc`, and `beets` installed)
One-off validation + duplicate-tag repair on an already tagged album folder:
```bash
python3 nntune-validate-flac.py --fix-multivalue "/path/to/Artist - Album"
```

One-pass drop-folder run:
```bash
python3 nntune-watch-and-upload.py \
  --data-dir ./music \
  --beets-config ./beets-config.yaml \
  --once
```

The watcher does not support the beets settings `duplicate_action: remove`, `merge` and `upgrade`. With those, every album goes to `music/needs-review/`.

Validated albums stay in `music/ready/` with their manifest. Publishing to NNTune waits for its ingest API.
