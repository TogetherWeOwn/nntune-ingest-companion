# NNTune Music Ingest Kit (Picard + beets + Drop-Folder Pipeline)

Use the standalone validator to check a tagged album folder before import.

The validator preserves individual artist credits and MusicBrainz artist IDs, deduplicates identical values, and rejects conflicting singular tags. It checks the 8 MiB metadata prefix and requires contiguous disc numbers and track numbers starting at 1. The manifest keeps the first valid artist value in `tags` for existing consumers and all valid values in `multi_value_tags`.

Totals are optional. The standalone validator checks the denominator in `DISCNUMBER` and `TRACKNUMBER` (such as `1/2`), plus `DISCTOTAL`, `TOTALDISCS`, `TRACKTOTAL` and `TOTALTRACKS`. Disc totals must match the number of discs present. Track totals can match each disc separately, or every disc must declare the same album-wide count. For two discs with 2 and 3 tracks, use 2 and 3 respectively, or 5 on both. Number tracks from 1 on each disc either way.

Repeated totals such as `2` and `02` agree. Invalid, conflicting or ambiguous totals fail validation and the watcher sends the album to review. Without totals, a missing last track or disc can go undetected. These folder checks do not change MusicBrainz release matching.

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

With beets 2.15.0 and the shipped `beets-config.yaml`, this pipeline validates albums but does not match them to MusicBrainz yet. Tag each album in Picard first, then put it in `music/ready/`.

### 1. Tag the album in Picard
Follow Option A in a folder outside `music/`. Put all FLAC files of the album directly in one folder, or use one subfolder per disc as described below. You do not need an AcoustID key in `beets-config.yaml`.

### 2. Run via Docker (recommended — bundles `beets`, `fpcalc`, `flac`, `metaflac`)
```bash
mkdir -p music/inbox music/ready music/needs-review music/logs
touch music/beets-library.db
docker compose up -d
```
Then, for each album:

1. If you want to keep an untouched album, make a copy of the folder outside `music/` and use the copy in the next steps. The watcher can rewrite repeated tags in the files, even when the album then fails.
2. Check that the folder is complete and saved in Picard. Give it a name that no folder in `music/ready/` or `music/needs-review/` has. Delete any `nntune-manifest.json` or `.nntune-reason.txt` from an earlier check. The watcher skips a folder that already has a manifest.
3. Stop the watcher, move the folder, and start the watcher again. If the move fails, the watcher stays stopped:
   ```bash
   docker compose stop &&
     mv "/path/to/Artist - Album" music/ready/ &&
     docker compose start
   ```
4. Check the result:
   ```bash
   cat "music/ready/Artist - Album/nntune-manifest.json"
   ```
   The watcher writes this file only when the album passes every check. Compare its `track_count` with the album, because missing last tracks can pass validation when the tags do not declare totals.

An album that fails goes to `music/needs-review/`, and `.nntune-reason.txt` in its folder says why. If you find neither file, the watcher may still be checking the album.

To fix the album, use the untouched one you saved outside `music/` in step 1, or copy the failed folder to a place outside `music/`. With Docker on Linux, files in `music/needs-review/` belong to root, so Picard cannot save them there. If you cannot read that copy and did not save an untouched album, copy the hidden [original](#originals) from `music/ready/.nntune-original-k3v9x2ab-Artist - Album` to a place outside `music/`. Use the eight characters for your drop in place of `k3v9x2ab`. The watcher may already have repaired repeated tags in this original. Fix the album in Picard and repeat the steps with a new folder name.

#### When the watcher takes an album

In both `music/inbox/` and `music/ready/`, the default quiet interval is five seconds. The watcher checks each file's change time as well as its modification time. Ordinary writes reset the wait even if the size stays the same and the writer restores an old date. This also works if the clock catches up with a future date during the copy.

In `music/ready/`, the watcher checks the whole album, including its subfolders. It also checks files directly in each parent folder below `music/ready/`. For example, a change to `Album/cover.jpg` makes `Album/CD1/` wait. If `Alice/` has no tracks of its own, copying `Alice/Next/` does not delay `Alice/Album/`.

Allow another polling interval (ten seconds by default) before processing starts. If a date is still in the future, the watcher compares the files five seconds apart. It can do this twice for an inbox album, before and after it takes the folder.

A pause of five seconds can look like a finished copy. Writes through a writable memory map can also leave the change time unchanged ([#62](https://github.com/TogetherWeOwn/nntune-ingest-companion/issues/62)). If a copy can pause that long or uses a writable memory map, stop the watcher until the copy finishes. You can also finish the album outside the watched folders and move it in afterwards.

#### Albums in `music/inbox/`

Do not rely on this folder for matching yet. In tests with beets 2.15.0 and the shipped config, albums from `music/inbox/` went to `music/needs-review/`, even one with MusicBrainz IDs. The files that you dropped stay unchanged. The Docker image does not pin beets, so it can contain another version. [#23](https://github.com/TogetherWeOwn/nntune-ingest-companion/issues/23) lists what is still open.

- **An AcoustID key does not fix it.** AcoustID can identify the audio, but beets needs its `musicbrainz` plugin to find the album, and the shipped `plugins:` list does not have it. `.nntune-reason.txt` still names a missing key as a possible cause.
- **Adding the plugin is not enough.** `chroma` then counts as a second metadata source. In the tests, beets added a penalty for that, and some albums whose tags all matched scored over the limit of 0.10 and went to review.
- **beets adds no artwork.** It reads the `sources:` line of `fetchart` as one unknown name and does not load `fetchart`. Picard can embed the cover instead (Option A, step 4).
- **Repeated titles** can lead to review only when tracks on the same edition share a title but have different audio. The watcher compares titles before and after import, ignoring case. The `DISCNUMBER`, `TRACKNUMBER` and `MUSICBRAINZ_TRACKID` tags you supply must fit the place beets chose and rule out every other place with that title and different audio. Files with identical audio can trade places with each other, but each of those places needs its own file with tags that fit. If the check fails, the album goes to `music/needs-review/` as you dropped it. Correct the tags, rename the folder and drop it again. beets skips a folder name that it imported before.

During an import, the album waits in a hidden folder in `music/inbox/`, and beets works on a copy of it and of its library. An album appears in `music/ready/` and in your beets library only when it is complete and valid. If beets skips a track, everything that it did not import goes to `music/needs-review/`.

The watcher never changes or deletes the files that you drop in `music/inbox/`. When it is done with an album, it sets the original aside there, with its logs and scans. If you drop a link to a folder, only the link is set aside. See [Originals](#originals) for how to delete or restore one.

If the watcher stops, the first pass after the next start finishes the import or the move, also with `--once`. Only an album with a file that changed in the last five seconds waits for a later pass. If beets was already done with an album, the watcher publishes it without another look-up. It does that only if it saved the whole library copy, the original is unchanged, and every recording is there. Otherwise beets starts again. beets can then skip the album because it remembers it, and the complete album goes to `music/needs-review/`. Anything that you drop in the meantime is a separate album, also when it has the same name. An album never joins a folder that is already there. If a folder or an older library entry has its name, it gets a number after the name.

#### Originals

Each original has a hidden folder of its own, beside the place where you dropped the album. The folder has a name such as `music/inbox/.nntune-original-k3v9x2ab-Album`, with eight characters that are different for each drop. The file `.nntune-original-k3v9x2ab.json` beside it tells the watcher that this folder is an original.

- If a program was still writing to a file, the original has all of it.
- A link in an original leads to the same file as before. A link to another album in `music/inbox/` stops working when the watcher takes that album.
- Sometimes the watcher has to change the text of a link for that. If it could not give the folder of the link its exact permissions back, the album waits where you put it, and the other albums go on. The log then has a line that starts with `[WAIT]`. It names the folder and says what to do. This can only happen when the watcher does not run as root.
- An album that has to go to `music/needs-review/` waits too if its own folder is read-only for the watcher. An album from `music/inbox/` then waits under the hidden name that the `[WAIT]` line gives. The line starts with the place where the album is now, and ends with the last line of the error. Make that folder writable, for example with `chmod u+w`, and the next pass moves the album. The whole error is then in its `.nntune-reason.txt`. beets does not look it up again.
- An original needs as much space as its album. While the watcher works on an album, it can need up to three times that space.
- If the disk has no room for a copy of an album, the album waits and the other albums go on. The `[WAIT]` line says how much room the copy needs. Once there is room, the next passes finish the album.
- After a stop, a `.json` file can remain without its folder. You can delete it.

The watcher never deletes an original. Delete them yourself, one album at a time:

1. Check the album in `music/ready/` or `music/needs-review/`.
2. Wait until no program writes to the original, such as a download or a copy.
3. Stop the watcher, and list the originals:
   ```bash
   docker compose stop
   docker compose run --rm --entrypoint find nntune-ingest-companion /data -name '.nntune-original-*' -prune
   ```
4. Delete the original of the album that you checked. Use its own eight characters:
   ```bash
   docker compose run --rm --entrypoint sh nntune-ingest-companion -c 'rm -r /data/inbox/.nntune-original-k3v9x2ab[-.]*'
   ```
5. Start the watcher again:
   ```bash
   docker compose start
   ```

To import an original again, replace step 4 with this command. It moves nothing if `music/inbox/Album` exists.
```bash
docker compose run --rm --entrypoint sh nntune-ingest-companion -c 'cd /data/inbox && [ ! -e Album ] && [ ! -L Album ] && mv .nntune-original-k3v9x2ab-Album Album && rm .nntune-original-k3v9x2ab.json'
```
If beets imported the album before, it now goes to `music/needs-review/`. For an original in a folder in `music/ready/`, use that folder in the commands.

#### Albums that you put straight into `music/ready/`

Put each album in its own folder. The watcher refuses loose FLAC files directly in `music/ready/` and leaves them in place. It reports them on every pass, even if `music/ready/nntune-manifest.json` exists. With `--once`, it exits with status 1.

For a multi-disc album, you can put tracks in `Artist/Album/West/` and `Artist/Album/East/`, for example. Keep all tracks one level below the album folder. The watcher groups two or more such folders when every track has the same `ALBUM` and `ALBUMARTIST` (or `ARTIST` if absent), with consistent MusicBrainz release and album artist IDs where supplied. Each folder needs a distinct `DISCNUMBER` on all its tracks. Folder names and repeated track titles do not identify discs.

The watcher waits for the whole set to settle, even if a disc being copied has unreadable tags. It writes one manifest in the album folder if validation passes. If validation detects a missing track, a missing disc or an invalid total, the whole set goes to review. For example, if disc 1 omits the total and disc 2 declares both `DISCTOTAL=2` and `TOTALDISCS=3`, neither disc gets a manifest. A blank or malformed total on disc 2 has the same result.

The watcher checks a lone disc folder on its own. A consistent single-disc declaration such as `DISCNUMBER=1/1` lets a settled album proceed even while a sibling is copying. The watcher checks ambiguous siblings separately, for example when different discs declare conflicting numeric totals or disc 3 appears beside disc 1 of 2. Keep each edition in its own album folder. Without distinct release IDs, editions with identical album and artist tags and complementary disc numbers can look like one set.

The watcher checks each folder in `music/ready/`, whatever its name is. A folder that already has a manifest is not checked again, so do not add tracks to it later. Before the other checks, it repairs repeated tags in the files themselves, so an album that fails a check can already have repaired tags. If you need an unchanged original, use `music/inbox/`. If a track is a link, the repair replaces the link with a file, and the file that the link led to stays as it is.

An album that fails goes to `music/needs-review/`. With Docker, that is a copy, and the original is set aside beside its old place. Without Docker, an album without links is moved itself, and no original is left. The same is true for an album from `music/inbox/` that goes to review as a whole.

Before you go back to an older version, let the watcher finish a pass. Then move the originals out of `music/ready/`, because an older version takes them for new albums.

### 3. Run directly without Docker (Linux/macOS with `flac`, `metaflac`, `fpcalc`, and `beets` installed)
One-off validation + duplicate-tag repair on an already tagged album folder:
```bash
python3 nntune-validate-flac.py --fix-multivalue "/path/to/Artist - Album"
```

Check the exit status. If a standalone recheck fails, any earlier manifest remains on disk and describes the last successful check. Remove it before asking the watcher to check the folder again.

One pass of the watcher. First put the tagged folder in `music/ready/`, with an unused name and without an old manifest. Use a copy if you want to keep an untouched album:
```bash
python3 nntune-watch-and-upload.py \
  --data-dir ./music \
  --beets-config ./beets-config.yaml \
  --once
```

The watcher does not support the beets settings `duplicate_action: remove`, `merge` and `upgrade`. With those, every album goes to `music/needs-review/`.

Validated albums stay in `music/ready/` with their manifest. Publishing to NNTune waits for its ingest API.
