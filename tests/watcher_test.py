import contextlib
import errno
import hashlib
import importlib.util
import io
import json
import os
import shutil
import signal
import sqlite3
import struct
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
WATCHER = ROOT / "kit" / "nntune-watch-and-upload.py"
spec = importlib.util.spec_from_file_location("watch_standalone", WATCHER)
watch = sys.modules[spec.name] = importlib.util.module_from_spec(spec)
spec.loader.exec_module(watch)

not_as_root = unittest.skipIf(not os.geteuid(), "root can move a read-only folder")

SYNTHETIC_VALIDATOR = r"""#!/usr/bin/env python3
import hashlib
import json
import sys
import uuid
from pathlib import Path

args = sys.argv[1:]
manifest_arg = None
positional = []
i = 0
while i < len(args):
    if args[i] == "--manifest":
        manifest_arg = Path(args[i + 1])
        i += 2
    elif args[i].startswith("--"):
        i += 1
    else:
        positional.append(args[i])
        i += 1

album_dir = Path(positional[0])
flacs = sorted(
    p for p in album_dir.rglob("*") if p.is_file() and p.suffix.lower() == ".flac"
)
if not flacs:
    print(f"No .flac files found under {album_dir}", file=sys.stderr)
    sys.exit(1)

tracks = []
errors = []
for track in flacs:
    data = track.read_bytes()
    if not data.startswith(b"VALID:"):
        errors.append(f"{track.name}: invalid synthetic fixture")
    else:
        tracks.append(
            {
                "filename": str(track.relative_to(album_dir)),
                "file_bytes": len(data),
                "content_sha256": hashlib.sha256(data).hexdigest(),
                "marker": data.decode("utf-8"),
            }
        )

if errors:
    print("\n".join(errors), file=sys.stderr)
    sys.exit(1)

payload = {
    "schema_version": 1,
    "album_dir": str(album_dir),
    "track_count": len(tracks),
    "tracks": tracks,
}
text = json.dumps(payload, indent=2) + "\n"
target = manifest_arg or (album_dir / "nntune-manifest.json")
if manifest_arg is not None:
    target.write_text(text, encoding="utf-8")
else:
    partial = target.with_name(f".{target.name}.{uuid.uuid4().hex}")
    try:
        with partial.open("x", encoding="utf-8") as handle:
            handle.write(text)
        partial.replace(target)
    except BaseException:
        partial.unlink(missing_ok=True)
        raise
"""

SYNTHETIC_BEETS = r"""#!/usr/bin/env python3
import os
import shutil
import sqlite3
import sys
from pathlib import Path

args = sys.argv[1:]
options = {"-d": os.environ["MUSIC"], "-l": os.environ["LIBRARY"]}
while args and args[0].startswith("-"):
    flag = args.pop(0)
    options[flag] = "" if flag == "-vv" else args.pop(0)

music = Path(options["-d"])
library = sqlite3.connect(options["-l"])
for table in (
    "items (id INTEGER PRIMARY KEY, album_id INTEGER, title TEXT, path BLOB,"
    " album TEXT, disc TEXT, track TEXT)",
    "albums (id INTEGER PRIMARY KEY, album TEXT, artpath BLOB)",
    "item_attributes (id INTEGER PRIMARY KEY, entity_id, key, value)",
    "album_attributes (id INTEGER PRIMARY KEY, entity_id, key, value)",
):
    library.execute(f"CREATE TABLE IF NOT EXISTS {table}")

if args[0] == "config":
    print(f"library database: {options['-l']}", file=sys.stderr)
    print(f"library directory: {music}", file=sys.stderr)
    sys.exit(0)

if args[0] == "import":
    if os.environ.get("BEET_MODE", "skip") != "match":
        sys.exit(0)
    extra = [a.split("=", 1) for flag, a in zip(args, args[1:]) if flag == "--set"]
    drop = Path(args[-1])
    if os.environ.get("BEET_CALLS"):
        with open(os.environ["BEET_CALLS"], "a") as calls:
            print(drop.name, file=calls)
    tracks = sorted(
        p for p in drop.rglob("*") if p.is_file() and p.suffix.lower() == ".flac"
    )
    if not tracks:
        sys.exit(0)
    album_root = music / "Artist" / drop.name
    album_id = library.execute(
        "INSERT INTO albums (album, artpath) VALUES (?, ?)", (drop.name, b"")
    ).lastrowid
    library.executemany(
        "INSERT INTO album_attributes (entity_id, key, value) VALUES (?, ?, ?)",
        [(album_id, k, v) for k, v in extra],
    )
    for idx, track in enumerate(tracks, 1):
        rel = track.relative_to(drop)
        dest = album_root / rel
        dest.parent.mkdir(parents=True, exist_ok=True)
        shutil.move(str(track), str(dest))
        rel_music = dest.relative_to(music) if music in dest.parents else dest
        item_id = library.execute(
            "INSERT INTO items (album_id, title, path, album, disc, track)"
            " VALUES (?, ?, ?, ?, ?, ?)",
            (album_id, f"Track {idx}", os.fsencode(rel_music), drop.name, "1", str(idx)),
        ).lastrowid
        library.executemany(
            "INSERT INTO item_attributes (entity_id, key, value) VALUES (?, ?, ?)",
            [(item_id, k, v) for k, v in extra],
        )
        if os.environ.get("BEET_HOOK_MANIFEST_CD1") and rel.parts[0] == "CD1":
            (dest.parent / "nntune-manifest.json").write_text(
                '{"album_dir": "staging", "track_count": 1, "tracks": []}\n',
                encoding="utf-8",
            )
    library.commit()
    if drop.name == "A" and os.environ.get("BEET_STREAMS"):
        for name in os.environ["BEET_STREAMS"].split():
            stream = getattr(sys, name)
            stream.buffer.write(name.encode() + b" track \xff unreadable\n")
        sys.exit(int(os.environ["BEET_EXIT"]))
"""


class ReadyDiscTotalsTests(unittest.TestCase):
    root = Path("ready")
    album = root / "Set"
    first = album / "East"
    second = album / "West"

    def ready(self, left, right, settle_seconds=0):
        tags = {
            "ALBUM": ["Set"],
            "ARTIST": ["Artist"],
            "TITLE": ["Track"],
            "TRACKNUMBER": ["1"],
        }
        tracks = {
            self.first / "track": tags | {"DISCNUMBER": ["1"]} | left,
            self.second / "track": tags | {"DISCNUMBER": ["2"]} | right,
        }

        def metadata(path, *, include_totals):
            self.assertTrue(include_totals)
            return None, tracks[path]

        with (
            mock.patch.object(watch, "originals", return_value=set()),
            mock.patch.object(watch, "find_tracks", return_value=list(tracks)),
            mock.patch.object(Path, "exists", return_value=False),
            mock.patch.object(watch.validate_flac, "read_flac_metadata", metadata),
        ):
            return watch.ready_albums(self.root, set(), settle_seconds)

    def test_bad_totals_on_one_disc_keep_the_set_together_for_validation(self):
        for bad in (
            {"DISCTOTAL": ["2"], "TOTALDISCS": ["3"]},
            {"TOTALDISCS": [""]},
            {"DISCTOTAL": ["2", "bad"]},
            {"TOTALDISCS": ["2", "03"]},
            {"DISCTOTAL": ["2\t"]},
        ):
            for damaged, other in (("1", "2"), ("2", "1")):
                broken = {"DISCNUMBER": [damaged], **bad}
                plain = {"DISCNUMBER": [other]}
                for left, right in ((broken, plain), (plain, broken)):
                    with self.subTest(left=left, right=right):
                        self.assertEqual(self.ready(left, right), {self.album})

    def test_disc_two_cannot_be_a_single_disc_album(self):
        self.assertEqual(self.ready({}, {"TOTALDISCS": ["1"]}), {self.album})

    def test_independent_siblings_stay_separate(self):
        for left, right in (
            ({}, {"ALBUM": ["Other"], "TOTALDISCS": [""]}),
            ({}, {"ARTIST": ["Other"], "DISCTOTAL": ["bad"]}),
            (
                {"MUSICBRAINZ_ALBUMID": ["11111111-aaaa-4444-8888-555555555555"]},
                {"MUSICBRAINZ_ALBUMID": ["22222222-aaaa-4444-8888-555555555555"]},
            ),
            ({}, {"DISCNUMBER": ["1"]}),
            ({"DISCNUMBER": ["1/2"]}, {"DISCNUMBER": ["3"]}),
            ({"DISCTOTAL": ["3"]}, {"TOTALDISCS": ["2"]}),
            ({"DISCTOTAL": ["02", "3"]}, {"DISCNUMBER": ["2/2"]}),
            ({"DISCNUMBER": ["1/1"]}, {"TOTALDISCS": [""]}),
            ({"TOTALDISCS": ["01"]}, {}),
        ):
            with self.subTest(left=left, right=right):
                self.assertEqual(self.ready(left, right), {self.first, self.second})

    def test_wait_for_copy_unless_disc_is_a_complete_single(self):
        with mock.patch.object(
            watch, "folder_is_settled", side_effect=lambda p, *a, **kw: p == self.first
        ):
            self.assertEqual(self.ready({"DISCTOTAL": ["2", ""]}, {}, 5), set())
            self.assertEqual(self.ready({"DISCNUMBER": ["1/1"]}, {}, 5), {self.first})
        self.assertEqual(
            self.ready({"DISCTOTAL": ["2", "02"]}, {"DISCNUMBER": ["2/2"]}),
            {self.album},
        )


def scan_json(data, now=None, tags=None):
    """Run one ready pass with JSON tags and the metadata-only validator."""
    flac = watch.validate_flac

    def read(path, **kwargs):
        if tags and path in tags:
            return 1000, tags[path]
        return 1000, json.loads(path.read_text())

    def validate(folder, validator, manifest_path=None, **kwargs):
        argv = ["validate", "--skip-audio-test", str(folder)]
        if manifest_path is not None:
            argv += ["--manifest", str(manifest_path)]
        for excluded in kwargs.get("waiting", ()):
            if folder in excluded.parents:
                argv += ["--exclude-dir", str(excluded)]
        with mock.patch.object(sys, "argv", argv):
            if flac.main():
                return "Invalid fixture"

    with (
        mock.patch.object(flac, "read_flac_metadata", read),
        mock.patch.object(watch, "run_validator", validate),
        mock.patch.object(watch.time, "time", return_value=now or time.time() + 60),
        contextlib.redirect_stdout(io.StringIO()),
    ):
        return watch.process_once(
            data / "inbox",
            data / "ready",
            data / "review",
            None,
            None,
            skip_beets=True,
            settle_seconds=5,
        )


def metadata_flac(*tags):
    # STREAMINFO and Vorbis comments only, with no audio frames.
    info = struct.pack(">10xQ16x", (44100 << 44) | 44100)
    body = struct.pack("<II", 0, len(tags))
    body += b"".join(struct.pack("<I", len(tag)) + tag for tag in tags)
    return (
        b"fLaC\x00\x00\x00\x22" + info + b"\x84" + len(body).to_bytes(3, "big") + body
    )


def scan_flac(data):
    return watch.process_once(
        data / "inbox",
        data / "ready",
        data / "needs-review",
        watch.DEFAULT_BEETS_CONFIG,
        data / "validator.py",
        skip_beets=True,
        settle_seconds=0,
    )


def stop_after_manifest_replace(data):
    replace = Path.replace
    manifest = data / "ready/Set" / watch.MANIFEST

    def publish(partial, target):
        result = replace(partial, target)
        if target == manifest:
            (data / "3").rename(manifest.parent / "3")
            os.kill(os.getpid(), signal.SIGKILL)
        return result

    with mock.patch.object(Path, "replace", publish):
        return scan_flac(data)


class ReadyFlacRaceTests(unittest.TestCase):
    def setUp(self):
        scratch = tempfile.TemporaryDirectory()
        self.addCleanup(scratch.cleanup)
        self.data = Path(scratch.name)
        self.ready = self.data / "ready"
        self.review = self.data / "needs-review"
        self.album = self.ready / "Set"
        (self.data / "validator.py").write_text(
            "import runpy, sys\n"
            "sys.argv.insert(1, '--skip-audio-test')\n"
            f"runpy.run_path({str(watch.DEFAULT_VALIDATOR)!r}, run_name='__main__')\n"
        )

    def track(
        self, disc, *, incoming=False, total=None, release=None, album_artist=None
    ):
        parent = self.data if incoming else self.album
        path = parent / str(disc) / "01.flac"
        path.parent.mkdir(parents=True)
        tags = [b"ALBUM=Set", b"ARTIST=Artist", b"TRACKNUMBER=1"]
        tags += [f"TITLE=Disc {disc}".encode(), f"DISCNUMBER={disc}".encode()]
        if total is not None:
            tags.append(f"DISCTOTAL={total}".encode())
        if release:
            tags.append(f"MUSICBRAINZ_ALBUMID={release}".encode())
        if album_artist:
            tags.append(f"MUSICBRAINZ_ALBUMARTISTID={album_artist}".encode())
        path.write_bytes(metadata_flac(*tags))
        return path

    def run_in_new_process(self, action):
        return subprocess.run(
            [
                sys.executable,
                "-I",
                "-S",
                "-B",
                "-c",
                "import runpy, sys; from pathlib import Path; "
                "sys.exit(runpy.run_path(sys.argv[1])[sys.argv[2]](Path(sys.argv[3])))",
                __file__,
                action,
                self.data,
            ],
            capture_output=True,
            text=True,
            timeout=10,
        )

    def assert_published(self, count):
        manifest = self.album / watch.MANIFEST
        self.assertEqual(list(self.ready.rglob(watch.MANIFEST)), [manifest])
        payload = json.loads(manifest.read_text())
        self.assertEqual(payload["track_count"], count)
        expected = [f"{disc}/01.flac" for disc in range(1, count + 1)]
        self.assertEqual([track["filename"] for track in payload["tracks"]], expected)
        self.assertEqual(
            sorted(
                str(path.relative_to(self.album)) for path in self.ready.rglob("*.flac")
            ),
            expected,
        )
        self.assertEqual(list(self.review.iterdir()), [])

    def assert_recovers(self, count):
        restarted = self.run_in_new_process("scan_flac")
        self.assertEqual(restarted.returncode, 0, restarted.stdout + restarted.stderr)
        self.assert_published(count)

    def test_grouped_manifest_recovers_after_sigkill_at_replace(self):
        self.track(1)
        self.track(2)
        self.track(3, incoming=True)
        stopped = self.run_in_new_process("stop_after_manifest_replace")
        self.assertEqual(stopped.returncode, -signal.SIGKILL, stopped.stderr)
        self.assertEqual(len(list(self.album.rglob("*.flac"))), 3)
        self.assertEqual(
            json.loads((self.album / watch.MANIFEST).read_text())["track_count"], 2
        )
        self.assert_recovers(3)

    def test_grouped_review_rechecks_disc_arriving_through_open_directory(self):
        self.track(1, total=3)
        self.track(2, total=3)
        staged = self.track(3, incoming=True, total=3).parent
        rename = Path.rename

        def move(source, target):
            result = rename(source, target)
            if source.name == target.name == "album" and target.is_relative_to(
                self.review
            ):
                os.rename(staged, "3", dst_dir_fd=directory)
            return result

        directory = os.open(self.album, os.O_RDONLY | os.O_DIRECTORY)
        try:
            with mock.patch.object(Path, "rename", move):
                status = scan_flac(self.data)
        finally:
            os.close(directory)
        self.assertFalse(staged.exists())
        self.assertEqual(list(self.review.iterdir()), [])
        self.assertEqual(status, 0)
        self.assert_recovers(3)

    def test_release_id_on_only_one_disc_publishes_one_manifest(self):
        self.track(1, total=2)
        self.track(2, total=2, release="11111111-aaaa-4444-8888-555555555555")
        self.assertEqual(scan_flac(self.data), 0)
        self.assert_published(2)

    def test_album_artist_id_on_only_one_disc_publishes_one_manifest(self):
        self.track(1, total=2)
        self.track(2, total=2, album_artist="11111111-aaaa-4444-8888-555555555555")
        self.assertEqual(scan_flac(self.data), 0)
        self.assert_published(2)

    def test_disc_at_review_rename(self):
        self.check_review_rename(False)

    def test_disc_at_review_rename_across_mounts(self):
        self.check_review_rename(True)

    def test_restart_after_cross_device_review_rename(self):
        self.check_review_rename(True, interrupt=True)

    def check_review_rename(self, separate_mounts, interrupt=False):
        self.track(1, total=3)
        self.track(2, total=3)
        staged = self.track(3, incoming=True, total=3).parent
        rename = Path.rename

        def move(source, target):
            if (
                separate_mounts
                and source.is_relative_to(self.ready)
                and target.is_relative_to(self.review)
            ):
                raise OSError(errno.EXDEV, "Invalid cross-device link")
            if target == self.review / "Set":
                os.rename(staged, "3", dst_dir_fd=directory)
                if interrupt:
                    rename(source, target)
                    raise InterruptedError
            return rename(source, target)

        directory = os.open(self.album, os.O_RDONLY | os.O_DIRECTORY)
        try:
            with mock.patch.object(Path, "rename", move):
                if interrupt:
                    with self.assertRaises(InterruptedError):
                        scan_flac(self.data)
                    self.assertFalse((self.review / "Set" / watch.REASON).exists())
                else:
                    status = scan_flac(self.data)
        finally:
            os.close(directory)
        if interrupt:
            status = scan_flac(self.data)
        self.assertFalse(staged.exists())
        self.assertEqual(list(self.review.iterdir()), [])
        self.assertEqual(list(self.ready.iterdir()), [self.album])
        self.assertFalse((self.album / watch.REASON).exists())
        self.assertEqual(status, 0)
        self.assert_recovers(3)

    def test_late_absolute_link_with_reused_album_path(self):
        self.check_late_absolute_link(False)

    def test_late_absolute_link_with_reused_album_path_across_mounts(self):
        self.check_late_absolute_link(True)

    def test_late_absolute_link_with_reused_album_path_after_restart(self):
        self.check_late_absolute_link(True, interrupt=True)

    def check_late_absolute_link(self, separate_mounts, interrupt=False):
        self.track(1, total=3)
        self.track(2, total=3)
        late = self.track(3, incoming=True, total=3)
        recording = late.with_suffix(".recording")
        late.rename(recording)
        contents = recording.read_bytes()
        late_link = self.album / late.relative_to(self.data)
        late_recording = late_link.with_suffix(".recording")
        late.symlink_to(late_recording)
        # A replacement may have a file at the link's absolute target, or omit it.
        replacement = late_recording.with_stem("new") if interrupt else late_recording
        rename = Path.rename

        def move(source, target):
            if (
                separate_mounts
                and source.is_relative_to(self.ready)
                and target.is_relative_to(self.review)
            ):
                raise OSError(errno.EXDEV, "Invalid cross-device link")
            if target == self.review / "Set":
                replacement.parent.mkdir(parents=True)
                replacement.write_bytes(b"replacement drop")
                os.rename(late.parent, late.parent.name, dst_dir_fd=directory)
                if interrupt:
                    rename(source, target)
                    raise InterruptedError
            return rename(source, target)

        directory = os.open(self.album, os.O_RDONLY | os.O_DIRECTORY)
        try:
            with mock.patch.object(Path, "rename", move):
                if interrupt:
                    with self.assertRaises(InterruptedError):
                        scan_flac(self.data)
                else:
                    self.assertEqual(scan_flac(self.data), 0)
        finally:
            os.close(directory)
        if interrupt:
            self.assertEqual(scan_flac(self.data), 0)

        self.assertEqual(list(self.review.iterdir()), [])
        self.assertEqual(replacement.read_bytes(), b"replacement drop")
        [restored] = self.ready.glob("Set-*")
        link = restored / late_link.relative_to(self.album)
        self.assertTrue(link.is_symlink())
        self.assertEqual(link.read_bytes(), contents)
        self.assertEqual(link.resolve(), link.with_suffix(".recording"))
        self.album = restored
        self.assert_recovers(3)

    def test_returning_disc_defers_child_manifest_during_validation(self):
        first = self.track(1)
        second = self.track(2, incoming=True)
        validate = watch.run_validator

        def run(folder, *args, **kwargs):
            result = validate(folder, *args, **kwargs)
            if folder == first.parent:
                second.parent.rename(self.album / "2")
            return result

        with mock.patch.object(watch, "run_validator", run):
            self.assertEqual(scan_flac(self.data), 0)
        self.assertTrue((self.album / "2/01.flac").is_file())
        self.assertEqual(list(self.album.rglob(watch.MANIFEST)), [])
        self.assert_recovers(2)

    def test_ready_disk_full_waits_and_keeps_processing(self):
        healthy = self.track(1).parent
        self.album = self.ready / "A"
        tracks = [self.track(1), self.track(2)]
        manifest = self.album / watch.MANIFEST
        pending = self.album / watch.READY_PUBLICATION
        replace, unlink = Path.replace, Path.unlink

        def publish(partial, target):
            if target == manifest:
                raise OSError(errno.ENOSPC, "ready volume is full")
            return replace(partial, target)

        def recover(path, *args, **kwargs):
            if path == pending:
                raise OSError(errno.ENOSPC, "ready volume is full")
            return unlink(path, *args, **kwargs)

        for operation, method, fail in (
            ("publication", "replace", publish),
            ("recovery", "unlink", recover),
        ):
            with self.subTest(operation=operation):
                if operation == "recovery":
                    pending.touch()
                    (healthy / watch.MANIFEST).unlink(missing_ok=True)
                with (
                    mock.patch.object(Path, method, fail),
                    contextlib.redirect_stdout(io.StringIO()) as stdout,
                ):
                    self.assertEqual(scan_flac(self.data), 1)
                self.assertIn("[WAIT]", stdout.getvalue())
                self.assertIn("disk is full", stdout.getvalue())
                self.assertTrue((healthy / watch.MANIFEST).is_file())
                self.assertEqual(list(self.album.rglob(watch.MANIFEST)), [])
                self.assertEqual(
                    list(self.album.glob(f".{watch.MANIFEST}.*")),
                    [pending] if operation == "recovery" else [],
                )
                self.assertEqual(sorted(self.album.rglob("*.flac")), tracks)
                self.assertEqual(list(self.review.iterdir()), [])
        self.assertEqual(scan_flac(self.data), 0)
        self.assertFalse(pending.exists())
        self.assertEqual(json.loads(manifest.read_text())["track_count"], 2)

    def test_sibling_pending_recovery_disk_full_keeps_other_disc_out_of_review(self):
        healthy = self.track(1).parent
        self.album = self.ready / "A"
        tracks = [self.track(1), self.track(2)]
        pending = (self.album / "1") / watch.READY_PUBLICATION
        pending.touch()
        unlink = Path.unlink

        def fail_unlink(path, *args, **kwargs):
            if path == pending:
                raise OSError(errno.ENOSPC, "ready volume is full")
            return unlink(path, *args, **kwargs)

        with (
            mock.patch.object(Path, "unlink", fail_unlink),
            contextlib.redirect_stdout(io.StringIO()) as stdout,
        ):
            self.assertEqual(scan_flac(self.data), 1)
        self.assertIn("[WAIT]", stdout.getvalue())
        self.assertTrue((healthy / watch.MANIFEST).is_file())
        self.assertEqual(list(self.review.iterdir()), [])
        self.assertEqual(sorted(self.album.rglob("*.flac")), tracks)
        self.assertEqual(list(self.album.rglob(watch.MANIFEST)), [])

        self.assertEqual(scan_flac(self.data), 0)
        self.assertFalse(pending.exists())
        self.assertEqual(
            json.loads((self.album / watch.MANIFEST).read_text())["track_count"], 2
        )

    def test_validator_manifest_write_disk_full_waits_and_keeps_processing(self):
        healthy = self.track(1).parent
        self.album = self.ready / "A"
        tracks = [self.track(1), self.track(2)]
        shim = self.data / "validator-enospc.py"
        shim.write_text(
            "import errno, runpy, sys\n"
            "from pathlib import Path\n"
            "orig_write_text = Path.write_text\n"
            "def fail_text(self, *a, **kw):\n"
            f"    if {str(self.album)!r} in str(self):\n"
            "        raise OSError(errno.ENOSPC, 'ready volume is full')\n"
            "    return orig_write_text(self, *a, **kw)\n"
            "Path.write_text = fail_text\n"
            "sys.argv.insert(1, '--skip-audio-test')\n"
            f"runpy.run_path({str(watch.DEFAULT_VALIDATOR)!r}, run_name='__main__')\n",
            encoding="utf-8",
        )
        with contextlib.redirect_stdout(io.StringIO()) as stdout:
            rc = watch.process_once(
                self.data / "inbox",
                self.ready,
                self.review,
                watch.DEFAULT_BEETS_CONFIG,
                shim,
                skip_beets=True,
                settle_seconds=0,
            )
        self.assertEqual(rc, 1)
        self.assertIn("[WAIT]", stdout.getvalue())
        self.assertTrue((healthy / watch.MANIFEST).is_file())
        self.assertEqual(list(self.review.iterdir()), [])
        self.assertEqual(sorted(self.album.rglob("*.flac")), tracks)
        self.assertEqual(list(self.album.rglob(watch.MANIFEST)), [])

        self.assertEqual(scan_flac(self.data), 0)
        self.assertEqual(
            json.loads((self.album / watch.MANIFEST).read_text())["track_count"], 2
        )

    def test_in_place_track_edits_defer_ready_manifest(self):
        validate, replace, stat = watch.run_validator, Path.replace, Path.stat
        cases = (
            (False, "validation", b"frame-A", b"frame-B"),
            (False, "validation", b"TITLE=", b"title="),
            (True, "publication", b"frame-A", b"frame-B"),
            (True, "temporary", b"frame-A", b"frame-B"),
        )
        for case, (grouped, stage, before, after) in enumerate(cases, start=1):
            with self.subTest(grouped=grouped, stage=stage, edit=before):
                self.album = self.ready / f"Set-{case}"
                track = self.track(1)
                with track.open("ab") as recording:
                    recording.write(b"frame-A")
                if grouped:
                    self.track(2)
                folder = self.album if grouped else track.parent
                manifest = folder / watch.MANIFEST
                original_stat = track.stat()
                original_tags = watch.disc_tags(track)

                def edit(old=before, new=after):
                    data = track.read_bytes()
                    self.assertIn(old, data)
                    with track.open("r+b") as recording:
                        recording.seek(data.index(old))
                        recording.write(new)
                    os.utime(
                        track, ns=(original_stat.st_atime_ns, original_stat.st_mtime_ns)
                    )

                def run(album, *args, **kwargs):
                    if album == folder and stage == "temporary":
                        edit()
                        try:
                            return validate(album, *args, **kwargs)
                        finally:
                            edit(after, before)
                    result = validate(album, *args, **kwargs)
                    if album == folder and stage == "validation":
                        edit()
                    return result

                def publish(partial, target):
                    result = replace(partial, target)
                    if target == manifest and stage == "publication":
                        edit()
                    return result

                def cached_stat(path, *args, **kwargs):
                    # Model a ready mount that still reports cached file stats.
                    return (
                        original_stat if path == track else stat(path, *args, **kwargs)
                    )

                with (
                    mock.patch.object(watch, "run_validator", run),
                    mock.patch.object(Path, "replace", publish),
                    mock.patch.object(Path, "stat", cached_stat),
                ):
                    self.assertEqual(scan_flac(self.data), 0)
                current = track.stat()
                self.assertEqual(current.st_ino, original_stat.st_ino)
                self.assertEqual(current.st_size, original_stat.st_size)
                self.assertEqual(current.st_mtime_ns, original_stat.st_mtime_ns)
                self.assertEqual(watch.disc_tags(track), original_tags)
                self.assertEqual(list(self.album.rglob(watch.MANIFEST)), [])
                self.assertEqual(list(self.review.iterdir()), [])
                self.assertEqual(scan_flac(self.data), 0)
                records = json.loads(manifest.read_text())["tracks"]
                self.assertEqual(len(records), 2 if grouped else 1)
                for record in records:
                    contents = (folder / record["filename"]).read_bytes()
                    self.assertEqual(
                        record["content_sha256"], hashlib.sha256(contents).hexdigest()
                    )


class ReadyReviewMoveTests(unittest.TestCase):
    def setUp(self):
        scratch = tempfile.TemporaryDirectory()
        self.addCleanup(scratch.cleanup)
        self.data = Path(scratch.name)
        self.artist = self.data / "ready/Artist"
        self.track("M")

    def track(self, name, **tags):
        folder = self.artist / name
        folder.mkdir(parents=True, exist_ok=True)
        fields = {
            "ALBUM": [name],
            "ARTIST": ["Artist"],
            "TITLE": ["Title"],
            "DISCNUMBER": ["1"],
            "TRACKNUMBER": ["1"],
        }
        (folder / "01.flac").write_text(json.dumps(fields | tags))

    def reject(self, name):
        self.track(name, DISCTOTAL=["2"], TOTALDISCS=["3"])
        with contextlib.redirect_stderr(io.StringIO()) as errors:
            self.assertEqual(scan_json(self.data), 1)
        self.assertIn("Declared disc totals [2, 3]", errors.getvalue())
        self.assertTrue((self.data / "review" / name / watch.REASON).is_file())
        self.assertFalse((self.artist / name).exists())

    def test_repeated_review_moves_do_not_starve_independent_albums(self):
        self.track("Z")
        for cycle in range(5):
            with self.subTest(cycle=cycle):
                self.reject(f"A{cycle}")
                self.assertEqual(
                    {p.parent.name for p in self.data.rglob(watch.MANIFEST)}, {"M", "Z"}
                )

    def change_during_review(self, change, *, grouped=False):
        self.track("Z")
        finish = watch.finish_move

        def move(work):
            moved = finish(work)
            change()
            return moved

        with mock.patch.object(watch, "finish_move", move):
            self.reject("A0")
        self.assertFalse((self.artist / "M" / watch.MANIFEST).exists())
        self.assertFalse((self.artist / watch.MANIFEST).exists())
        expected = (
            ["M/01.flac", "N/01.flac", "Z/01.flac"]
            if grouped
            else ["M/01.flac", "Z/01.flac"]
        )
        self.assertEqual(
            sorted(
                str(path.relative_to(self.artist))
                for path in self.artist.rglob("*.flac")
            ),
            expected,
        )
        if grouped:
            independent = self.artist / "Z"
            self.assertTrue((independent / watch.MANIFEST).is_file())
            # The prepared album leaves ready before the discs can group.
            independent.rename(self.data / "prepared")
        self.assertEqual(scan_json(self.data), 0)
        album = self.artist if grouped else self.artist / "M"
        tracks = json.loads((album / watch.MANIFEST).read_text())["tracks"]
        self.assertEqual(
            [(track["filename"], track["disc_number"]) for track in tracks],
            [("M/01.flac", 1), ("N/01.flac", 2)] if grouped else [("01.flac", 1)],
        )

    def test_review_move_does_not_hide_an_arriving_disc(self):
        self.change_during_review(
            lambda: self.track("N", ALBUM=["M"], DISCNUMBER=["2"]), grouped=True
        )

    def test_review_move_does_not_hide_a_changed_album(self):
        self.change_during_review(lambda: self.track("M", ALBUM=["Other"]))

    def test_review_move_leaves_one_independent_album(self):
        self.reject("A0")
        self.assertTrue((self.artist / "M" / watch.MANIFEST).is_file())

    def test_review_move_exposes_a_disc_set_for_the_next_scan(self):
        self.track("Z", ALBUM=["M"], DISCNUMBER=["2"])
        self.reject("A0")
        self.assertFalse(list(self.artist.rglob(watch.MANIFEST)))
        self.assertEqual(scan_json(self.data), 0)
        self.assertEqual(
            list(self.artist.rglob(watch.MANIFEST)), [self.artist / watch.MANIFEST]
        )


class ReadySiblingTests(unittest.TestCase):
    def setUp(self):
        scratch = tempfile.TemporaryDirectory()
        self.addCleanup(scratch.cleanup)
        self.data = Path(scratch.name)
        self.now = int(time.time()) + 60
        self.artist = self.data / "ready/Artist"
        self.album = self.artist / "Set"
        self.first = self.track(self.album, 1)
        self.second = self.track(self.album, 2)
        self.healthy = self.artist / "Unrelated"
        self.track(self.healthy, 1)
        self.track(self.healthy, 2)

    def track(self, album, disc, **fields):
        path = album / str(disc) / "01.flac"
        path.parent.mkdir(parents=True)
        tags = {
            "ALBUM": ["One"],
            "ARTIST": ["Artist"],
            "TITLE": ["Title"],
            "DISCNUMBER": [str(disc)],
            "TRACKNUMBER": ["1"],
            "MUSICBRAINZ_ALBUMARTISTID": ["11111111-aaaa-4444-8888-555555555555"],
            **fields,
        }
        path.write_text(json.dumps(tags))
        os.utime(path, (1, 1))
        return path

    def assert_deferred(self):
        self.assertEqual(list(self.album.rglob(watch.MANIFEST)), [])
        self.assertEqual(list((self.data / "review").iterdir()), [])
        manifest = self.healthy / watch.MANIFEST
        self.assertEqual(list(self.healthy.rglob(watch.MANIFEST)), [manifest])
        self.assertEqual(json.loads(manifest.read_text())["track_count"], 2)

    def scan_in_new_process(self):
        subprocess.run(
            [
                sys.executable,
                "-I",
                "-S",
                "-B",
                "-c",
                (
                    "import runpy, sys; from pathlib import Path; "
                    "scan = runpy.run_path(sys.argv[1])['scan_json']; "
                    "sys.exit(scan(Path(sys.argv[2]), int(sys.argv[3])))"
                ),
                __file__,
                self.data,
                str(self.now),
            ],
            check=True,
        )

    def assert_recovers(self, discs=2, reviewed=()):
        manifest = self.album / watch.MANIFEST
        saved = manifest.stat() if manifest.exists() else None
        for _ in range(2):
            self.scan_in_new_process()
            self.assertEqual(list(self.album.rglob(watch.MANIFEST)), [manifest])
            if saved is not None:
                self.assertEqual(manifest.stat().st_ino, saved.st_ino)
                self.assertEqual(manifest.stat().st_mtime_ns, saved.st_mtime_ns)
            saved = manifest.stat()
            tracks = json.loads(manifest.read_text())["tracks"]
            self.assertEqual(
                [t["filename"] for t in tracks],
                [f"{i}/01.flac" for i in range(1, discs + 1)],
            )
            self.assertEqual(sorted((self.data / "review").iterdir()), list(reviewed))

    def scan_during_wait(self, change):
        # Only the final quiet check includes this shared ancestor. Its future
        # date forces a wait even though the tracks have old timestamps.
        cover = self.artist / "cover.txt"
        cover.touch()
        os.utime(cover, (self.now + 100, self.now + 100))
        tags = {}
        changes = mock.Mock(side_effect=change)

        def finish(seconds):
            if not changes.called:
                changes(tags)

        try:
            with mock.patch.object(watch.time, "sleep", finish):
                status = scan_json(self.data, self.now, tags)
        finally:
            os.utime(cover, (1, 1))
        changes.assert_called_once()
        self.assert_deferred()
        self.assertEqual(status, 0)

    def during_wait(self, change, discs=2):
        self.scan_during_wait(change)
        self.assert_recovers(discs)

    def check_returning_discs(self, discs, declared):
        tracks = [self.first, self.second]
        if discs == 3:
            tracks.append(self.track(self.data, 3))
        if declared:
            for path in tracks:
                tags = json.loads(path.read_text())
                tags["DISCTOTAL"] = [str(discs)]
                path.write_text(json.dumps(tags))

        # Stop the first watcher with both discs present and the copy in progress.
        os.utime(self.second, (self.now, self.now))
        self.scan_in_new_process()
        self.assert_deferred()
        os.utime(self.second, (1, 1))
        self.second.parent.rename(self.data / "2")

        def finish(tags):
            for disc in range(2, discs + 1):
                (self.data / str(disc)).rename(self.album / str(disc))

        self.during_wait(finish, discs)

    def test_second_disc_returns_during_lone_child_wait(self):
        self.check_returning_discs(2, False)

    def test_declared_second_disc_returns_during_lone_child_wait(self):
        self.check_returning_discs(2, True)

    def test_second_and_third_discs_arrive_during_lone_child_wait(self):
        self.check_returning_discs(3, False)

    def test_declared_second_and_third_discs_arrive_during_lone_child_wait(self):
        self.check_returning_discs(3, True)

    def test_published_parent_still_covers_a_lone_child(self):
        self.assertEqual(scan_json(self.data, self.now), 0)
        manifest = self.album / watch.MANIFEST
        published = manifest.read_bytes()
        self.second.parent.rename(self.data / "away")
        self.assertEqual(watch.ready_albums(self.data / "ready", set()), set())
        self.assertEqual(scan_json(self.data, self.now), 0)
        self.assert_recovers()
        self.assertEqual(manifest.read_bytes(), published)

    def test_lone_album_and_direct_children_can_publish(self):
        self.second.parent.rename(self.data / "away")
        root = self.data / "ready"
        (root / watch.MANIFEST).touch()
        left = self.track(root, 1)
        right = self.track(root, 2)
        right.write_text(left.read_text())
        self.assertEqual(scan_json(self.data, self.now), 0)
        for path in (self.first, left, right):
            self.assertTrue((path.parent / watch.MANIFEST).is_file())
        self.assertFalse((self.album / watch.MANIFEST).exists())
        self.assertFalse(list((self.data / "review").iterdir()))

    def test_unreadable_sibling_finishes_during_first_child_wait(self):
        complete = self.second.read_text()
        self.second.write_text("")
        os.utime(self.second, (1, 1))

        def finish(tags):
            self.second.write_text(complete)
            os.utime(self.second, (1, 1))

        self.during_wait(finish)

    def unfinished(self, path):
        complete = path.read_bytes()
        path.write_bytes(b"{")
        os.utime(path, (1, 1))

        def finish(tags):
            before = path.stat().st_mtime_ns
            path.write_bytes(complete)
            os.utime(path, (1, 1))
            self.assertEqual(path.stat().st_mtime_ns, before)

        return finish

    def test_unreadable_third_cannot_hide_second_finishing_during_wait(self):
        self.unfinished(self.track(self.album, 3))
        self.scan_during_wait(self.unfinished(self.second))
        with contextlib.redirect_stderr(io.StringIO()):
            self.assertEqual(scan_json(self.data, self.now), 1)
        self.assertTrue((self.album / watch.MANIFEST).is_file())
        reviewed = self.data / "review/3"
        self.assertEqual((reviewed / "01.flac").read_bytes(), b"{")
        self.assertTrue((reviewed / watch.REASON).is_file())
        self.assert_recovers(reviewed=[reviewed])

    def test_unreadable_third_cannot_hide_second_changing_identity(self):
        finish = self.unfinished(self.track(self.album, 3))

        def change(tags):
            tags[self.second] = json.loads(self.second.read_text()) | {"ALBUM": ["Two"]}

        self.scan_during_wait(change)
        finish({})
        self.assert_recovers(3)

    def test_third_finishes_during_pair_wait(self):
        self.scan_during_wait(self.unfinished(self.track(self.album, 3)))
        self.assert_recovers(3)

    def test_unrelated_second_disc_beside_unreadable_third_stays_separate(self):
        third = self.track(self.album, 3)
        self.unfinished(third)
        tags = json.loads(self.second.read_text()) | {"ALBUM": ["Other"]}
        self.second.write_text(json.dumps(tags))
        with mock.patch.object(
            watch.validate_flac,
            "read_flac_metadata",
            lambda path, **kw: (1000, json.loads(path.read_text())),
        ):
            albums = watch.ready_albums(self.data / "ready", set(), checks={})
        self.assertEqual(
            albums, {self.first.parent, self.second.parent, third.parent, self.healthy}
        )

    def test_interrupted_scan_rediscovers_all_three_discs(self):
        finish_second = self.unfinished(self.second)
        finish_third = self.unfinished(self.track(self.album, 3))

        def interrupt(tags):
            finish_second(tags)
            raise InterruptedError

        with self.assertRaises(InterruptedError):
            self.scan_during_wait(interrupt)
        self.assertFalse(list(self.artist.rglob(watch.MANIFEST)))
        self.assertFalse(list((self.data / "review").iterdir()))
        finish_third({})
        self.assert_recovers(3)

    def test_pair_survives_interrupted_review_of_unreadable_third(self):
        self.unfinished(self.track(self.album, 3))
        with (
            contextlib.redirect_stderr(io.StringIO()),
            mock.patch.object(watch, "finish_move", side_effect=InterruptedError),
            self.assertRaises(InterruptedError),
        ):
            scan_json(self.data, self.now)
        self.assertFalse(list(self.album.rglob(watch.MANIFEST)))
        self.assertTrue(self.first.is_file())
        self.assertTrue(self.second.is_file())
        reviewed = self.data / "review/3"
        self.assert_recovers(reviewed=[reviewed])
        self.assertEqual((reviewed / "01.flac").read_bytes(), b"{")

    def test_pair_groups_after_cross_device_review_preserves_unreadable_third(self):
        third = self.track(self.album, 3)
        self.unfinished(third)
        review = self.data / "review"
        rename, finish = Path.rename, watch.finish_move

        def cross_device(source, target):
            if self.album in source.parents and review in target.parents:
                raise OSError(errno.EXDEV, "Invalid cross-device link")
            return rename(source, target)

        def stop_after_review(work):
            self.assertTrue(finish(work))
            raise InterruptedError

        with (
            mock.patch.object(Path, "rename", cross_device),
            mock.patch.object(watch, "finish_move", stop_after_review),
            contextlib.redirect_stderr(io.StringIO()),
            self.assertRaises(InterruptedError),
        ):
            scan_json(self.data, self.now)

        [original] = watch.originals(self.album)
        self.assertEqual((original / third.name).read_bytes(), b"{")
        reviewed = review / "3"
        self.assertEqual((reviewed / third.name).read_bytes(), b"{")
        self.assertFalse(list(self.album.rglob(watch.MANIFEST)))
        self.assert_recovers(reviewed=[reviewed])
        self.assertEqual((original / third.name).read_bytes(), b"{")

    def check_identity_change(self, key, value, both=False):
        # Change only what the parser reports, so even the file stats agree
        # across the wait. The next processes see the original coherent set.
        def change(tags):
            for path in (self.first, self.second) if both else (self.second,):
                tags[path] = json.loads(path.read_text())
                tags[path][key] = [value]

        self.during_wait(change)

    def test_album_changes_during_final_wait(self):
        self.check_identity_change("ALBUM", "Two")

    def test_album_artist_id_changes_during_final_wait(self):
        self.check_identity_change(
            "MUSICBRAINZ_ALBUMARTISTID", "22222222-aaaa-4444-8888-555555555555"
        )

    def test_discs_still_agree_but_identify_a_different_album(self):
        self.check_identity_change("ALBUM", "Two", both=True)

    def before_final_check(self, target, change):
        settled = watch.folder_is_settled

        def finish(folder, *args, **kwargs):
            if folder == target and kwargs.get("shared_parents"):
                change()
            return settled(folder, *args, **kwargs)

        with mock.patch.object(watch, "folder_is_settled", finish):
            status = scan_json(self.data, self.now)
        self.assert_deferred()
        self.assertEqual(status, 0)

    def test_unreadable_child_finishes_beside_a_recent_disc(self):
        complete = self.first.read_text()
        self.first.write_text("")
        os.utime(self.first, (1, 1))
        os.utime(self.second, (self.now, self.now))

        def finish():
            self.first.write_text(complete)
            os.utime(self.first, (1, 1))

        self.before_final_check(self.first.parent, finish)
        self.assertEqual(self.first.read_text(), complete)
        os.utime(self.second, (1, 1))
        self.assert_recovers()

    def test_another_disc_arrives_before_the_final_check(self):
        self.before_final_check(self.album, lambda: self.track(self.album, 3))
        self.assert_recovers(3)

    def test_grouped_disc_arrives_before_validator_scan(self):
        validate = watch.validate_flac.validate_album_directory

        def scan(folder, *args, **kwargs):
            if folder == self.album:
                self.track(self.album, 3)
            return validate(folder, *args, **kwargs)

        with mock.patch.object(watch.validate_flac, "validate_album_directory", scan):
            self.assertEqual(scan_json(self.data, self.now), 0)
        self.assert_deferred()
        self.assert_recovers(3)

    def test_grouped_disc_arrives_after_validator_scan(self):
        validate = watch.validate_flac.validate_album_directory

        def scan(folder, *args, **kwargs):
            result = validate(folder, *args, **kwargs)
            if folder == self.album:
                self.track(self.album, 3)
            return result

        with mock.patch.object(watch.validate_flac, "validate_album_directory", scan):
            self.assertEqual(scan_json(self.data, self.now), 0)
        self.assert_deferred()
        self.assert_recovers(3)

    def test_grouped_disc_arrives_at_manifest_publication(self):
        replace = Path.replace
        arrive = mock.Mock(side_effect=lambda: self.track(self.album, 3))

        def publish(partial, target):
            if target == self.album / watch.MANIFEST:
                arrive()
            return replace(partial, target)

        with mock.patch.object(Path, "replace", publish):
            self.assertEqual(scan_json(self.data, self.now), 0)
        arrive.assert_called_once()
        self.assert_deferred()
        self.assert_recovers(3)

    def test_grouped_disc_arrives_at_review_move(self):
        for path in (self.first, self.second):
            tags = json.loads(path.read_text()) | {"DISCTOTAL": ["3"]}
            path.write_text(json.dumps(tags))
            os.utime(path, (1, 1))
        rename = Path.rename
        arrive = mock.Mock(
            side_effect=lambda: self.track(self.album, 3, DISCTOTAL=["3"])
        )

        def take(source, target):
            if source == self.album:
                arrive()
            return rename(source, target)

        errors = io.StringIO()
        with (
            mock.patch.object(Path, "rename", take),
            contextlib.redirect_stderr(errors),
        ):
            status = scan_json(self.data, self.now)
        arrive.assert_called_once()
        self.assertIn("Declared disc totals [3] but found 2 discs", errors.getvalue())
        self.assert_deferred()
        self.assertEqual(status, 0)
        self.assert_recovers(3)

    def test_grouped_review_restores_absolute_link_when_new_drop_takes_name(self):
        for path in (self.first, self.second):
            tags = json.loads(path.read_text()) | {"DISCTOTAL": ["3"]}
            path.write_text(json.dumps(tags))
            os.utime(path, (1, 1))
        recording = self.first.with_suffix(".recording")
        self.first.rename(recording)
        self.first.symlink_to(recording)
        contents = recording.read_bytes()
        rename = Path.rename

        def take(source, target):
            result = rename(source, target)
            if source == self.album:
                self.track(target, 3, DISCTOTAL=["3"])
                recording.parent.mkdir(parents=True)
                recording.write_bytes(b"new drop")
            return result

        with (
            mock.patch.object(Path, "rename", take),
            contextlib.redirect_stderr(io.StringIO()),
        ):
            self.assertEqual(scan_json(self.data, self.now), 0)

        [restored] = self.artist.glob(f"{self.album.name}-*")
        link = restored / self.first.relative_to(self.album)
        self.assertTrue(link.is_symlink())
        self.assertEqual(link.read_bytes(), contents)
        self.assertEqual(link.resolve(), restored / recording.relative_to(self.album))
        self.assertTrue((restored / "3/01.flac").is_file())
        self.assertEqual(recording.read_bytes(), b"new drop")
        self.assertFalse(list((self.data / "review").iterdir()))

    def test_grouped_disc_changes_before_validator_failure(self):
        validate = watch.validate_flac.validate_album_directory
        complete = self.second.read_bytes()

        def scan(folder, *args, **kwargs):
            if folder == self.album:
                self.second.write_bytes(b"{")
            return validate(folder, *args, **kwargs)

        with mock.patch.object(watch.validate_flac, "validate_album_directory", scan):
            self.assertEqual(scan_json(self.data, self.now), 0)
        self.assert_deferred()
        self.assertEqual(self.second.read_bytes(), b"{")
        self.second.write_bytes(complete)
        os.utime(self.second, (1, 1))
        self.assert_recovers()

    def test_interrupted_copy_waits_for_a_fresh_scan(self):
        complete = self.second.read_text()
        self.second.write_text("{")
        os.utime(self.second, (self.now, self.now))
        self.assertEqual(scan_json(self.data, self.now), 0)
        self.assert_deferred()
        self.assertEqual(self.second.read_text(), "{")
        self.second.write_text(complete)
        os.utime(self.second, (1, 1))
        self.assert_recovers()


class ReadyAlbumSchedulingTests(unittest.TestCase):
    def setUp(self):
        scratch = tempfile.TemporaryDirectory()
        self.addCleanup(scratch.cleanup)
        self.data = Path(scratch.name)
        self.now = int(time.time()) + 60
        self.parent = self.data / "ready/Artist/Set"
        self.first = self.track("A", "Pair", 1)
        self.second = self.track("B", "Pair", 2)
        self.independent = self.track("Z", "Solo", 1)

    def track(self, name, album, disc):
        folder = self.parent / name
        folder.mkdir(parents=True)
        track = folder / "01.flac"
        track.write_text(
            json.dumps(
                {
                    "ALBUM": [album],
                    "ARTIST": ["Artist"],
                    "TITLE": ["Title"],
                    "DISCNUMBER": [str(disc)],
                    "TRACKNUMBER": ["1"],
                }
            )
        )
        os.utime(track, (1, 1))
        return folder

    def scan_with_returning_disc(self, first, returning, album):
        away = self.data / "returning"
        returning.rename(away)
        track = away / "01.flac"
        tags = json.loads(track.read_text())
        tags["ALBUM"] = [album]
        track.write_text(json.dumps(tags))
        os.utime(track, (1, 1))
        settled = watch.folder_is_settled
        restore = mock.Mock(side_effect=lambda: away.rename(returning))

        def settle(folder, *args, **kwargs):
            if folder == first and kwargs.get("shared_parents"):
                restore()
            return settled(folder, *args, **kwargs)

        with mock.patch.object(watch, "folder_is_settled", settle):
            self.assertEqual(scan_json(self.data, self.now), 0)
        restore.assert_called_once()

    def assert_manifests(self, expected):
        self.assertEqual(set(self.parent.rglob(watch.MANIFEST)), set(expected))
        self.assertEqual(list((self.data / "review").iterdir()), [])

    def assert_converges(self, published, discs):
        # The prepared album leaves ready/ before the watcher groups the discs.
        published.rename(self.data / "prepared")
        self.assertEqual(scan_json(self.data, self.now), 0)
        manifest = self.parent / watch.MANIFEST
        self.assert_manifests([manifest])
        tracks = json.loads(manifest.read_text())["tracks"]
        self.assertEqual([track["filename"] for track in tracks], discs)

    def test_returning_disc_does_not_starve_later_album(self):
        manifest = self.independent / watch.MANIFEST
        for scan in range(3):
            with self.subTest(scan=scan):
                self.scan_with_returning_disc(self.first, self.second, "Pair")
                self.assert_manifests([manifest])
        self.assert_converges(self.independent, ["A/01.flac", "B/01.flac"])

    def test_later_album_waits_for_its_returning_disc(self):
        self.scan_with_returning_disc(self.first, self.second, "Solo")
        self.assert_manifests([self.first / watch.MANIFEST])
        self.assert_converges(self.first, ["Z/01.flac", "B/01.flac"])

    def test_unrelated_arrival_does_not_delay_lone_single_disc(self):
        self.first.rename(self.data / "away")
        track = self.independent / "01.flac"
        tags = json.loads(track.read_text())
        tags["DISCNUMBER"] = ["1/1"]
        track.write_text(json.dumps(tags))
        os.utime(track, (1, 1))
        self.scan_with_returning_disc(self.independent, self.second, "Pair")
        self.assert_manifests([self.independent / watch.MANIFEST])

    def test_copy_in_progress_does_not_starve_independent_album(self):
        track = self.second / "01.flac"
        os.utime(track, (self.now, self.now))
        self.assertEqual(scan_json(self.data, self.now), 0)
        self.assert_manifests([self.independent / watch.MANIFEST])
        os.utime(track, (1, 1))
        self.assert_converges(self.independent, ["A/01.flac", "B/01.flac"])


class OfflineWatcherReviewRecoveryTests(unittest.TestCase):
    changes = {
        "os.mkdir",
        "os.rename",
        "os.remove",
        "os.rmdir",
        "os.symlink",
        "sqlite3.connect",
    }

    def setUp(self):
        scratch = tempfile.TemporaryDirectory(prefix="nntune-watcher-test-")
        self.addCleanup(self.unlock_all)
        self.addCleanup(scratch.cleanup)
        self.root = Path(scratch.name)
        self.bin_dir = self.root / "bin"
        self.bin_dir.mkdir()
        self.beet = self.bin_dir / "beet"
        self.beet.write_text(SYNTHETIC_BEETS, encoding="utf-8")
        self.beet.chmod(0o755)
        self.validator = self.root / "synthetic-validator.py"
        self.validator.write_text(SYNTHETIC_VALIDATOR, encoding="utf-8")
        self.validator.chmod(0o755)
        self.beets_config = self.root / "beets-config.yaml"
        self.beets_config.write_text("directory: /unused\n", encoding="utf-8")
        self.data = self.root / "data"
        self.inbox = self.data / "inbox"
        self.ready = self.data / "ready"
        self.review = self.data / "needs-review"
        self.library = self.data / "beets-library.db"
        self.separate_mounts = True
        self.empty()
        self.enterContext(
            mock.patch.dict(
                os.environ,
                {
                    "PATH": f"{self.bin_dir}{os.pathsep}{os.environ['PATH']}",
                    "LIBRARY": str(self.library),
                    "MUSIC": str(self.ready),
                    "BEET_MODE": "skip",
                },
            )
        )
        self.enterContext(mock.patch.object(os, "rename", self.rename))

    def unlock_all(self):
        if not self.data.exists():
            return
        for path in sorted(self.data.rglob("*"), reverse=True):
            if path.is_dir() and not path.is_symlink():
                with contextlib.suppress(OSError):
                    path.chmod(0o755)
        with contextlib.suppress(OSError):
            self.data.chmod(0o755)

    def empty(self):
        self.unlock_all()
        shutil.rmtree(self.data, ignore_errors=True)
        for folder in (self.inbox, self.ready, self.review):
            folder.mkdir(parents=True)

    def rename(self, src, dst, *, real_rename=os.rename, **kwargs):
        src_rel = Path(src).relative_to(self.data).parts[0]
        dst_rel = Path(dst).relative_to(self.data).parts[0]
        if self.separate_mounts and src_rel != dst_rel:
            raise OSError(errno.EXDEV, "Invalid cross-device link")
        real_rename(src, dst, **kwargs)

    def put(self, files):
        for path, content in files.items():
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(content)
            os.utime(path, (1, 1))

    def run_pass(self, *, beet_mode=None, skip_beets=False, settle_seconds=0):
        env = {"BEET_MODE": beet_mode} if beet_mode is not None else {}
        with (
            mock.patch.dict(os.environ, env),
            contextlib.redirect_stdout(io.StringIO()) as out,
        ):
            rc = watch.process_once(
                self.inbox,
                self.ready,
                self.review,
                self.beets_config,
                self.validator,
                skip_beets=skip_beets,
                settle_seconds=settle_seconds,
            )
        return rc, out.getvalue()

    def kill_before_change(self, step, *, beet_mode=None, skip_beets=False):
        seen = 0

        def on_audit(event, args):
            nonlocal seen
            writes = event == "open" and bool(args[2] & (os.O_WRONLY | os.O_RDWR))
            if writes or event in self.changes:
                seen += 1
                if seen == step:
                    os.kill(os.getpid(), signal.SIGKILL)

        pid = os.fork()
        if pid == 0:
            try:
                sys.addaudithook(on_audit)
                self.run_pass(beet_mode=beet_mode, skip_beets=skip_beets)
                os._exit(2 if seen >= step else 0)
            finally:
                os._exit(1)
        code = os.waitstatus_to_exitcode(os.waitpid(pid, 0)[1])
        self.assertIn(code, (0, 2, -signal.SIGKILL))
        return code == -signal.SIGKILL

    def files_in(self, folder):
        return {
            str(path.relative_to(folder)): path.read_bytes()
            for path in folder.rglob("*")
            if path.is_file()
            and path.name not in ("nntune-manifest.json", ".nntune-reason.txt")
        }

    def review_albums(self):
        return [
            (
                path.name,
                self.files_in(path),
                (path / ".nntune-reason.txt").is_file(),
            )
            for path in sorted(self.review.iterdir())
            if path.is_dir() and not path.name.startswith(".nntune-")
        ]

    def ready_manifests(self):
        return [
            (
                str(path.relative_to(self.ready)),
                json.loads(path.read_text(encoding="utf-8")),
            )
            for path in sorted(self.ready.rglob("nntune-manifest.json"))
        ]

    def sorted_albums(self, albums):
        return sorted(albums, key=lambda album: sorted(album.items()))

    def test_interrupted_ready_move_with_same_name_drop_never_mixes_or_exposes_partial_manifest(
        self,
    ):
        album1 = {"01.flac": b"BAD:album1:1", "02.flac": b"VALID:album1:2"}
        album2_valid = {"01.flac": b"VALID:album2:1", "03.flac": b"VALID:album2:3"}
        album2_invalid = {"01.flac": b"BAD:album2:1", "03.flac": b"BAD:album2:3"}

        for self.separate_mounts in (True, False):
            for kind, album2 in (
                ("none", None),
                ("valid", album2_valid),
                ("invalid", album2_invalid),
            ):
                step, more = 1, True
                while more:
                    more = False
                    self.empty()
                    self.put({self.ready / "Album" / k: v for k, v in album1.items()})
                    killed = self.kill_before_change(step, skip_beets=True)
                    redropped = False
                    if album2 is not None and not (self.ready / "Album").exists():
                        self.put(
                            {self.ready / "Album" / k: v for k, v in album2.items()}
                        )
                        redropped = True
                    with self.subTest(
                        separate_mounts=self.separate_mounts, kind=kind, step=step
                    ):
                        self.assertEqual(self.ready_manifests(), [])
                        self.run_pass(skip_beets=True)
                        manifests = self.ready_manifests()
                        reviews = self.review_albums()
                        self.assertTrue(all(has_reason for _, _, has_reason in reviews))
                        review_files = [files for _, files, _ in reviews]
                        if kind == "valid" and redropped:
                            self.assertEqual(
                                [rel for rel, _ in manifests],
                                ["Album/nntune-manifest.json"],
                            )
                            markers = [t["marker"] for t in manifests[0][1]["tracks"]]
                            self.assertEqual(
                                markers, ["VALID:album2:1", "VALID:album2:3"]
                            )
                            self.assertEqual(
                                manifests[0][1]["album_dir"], str(self.ready / "Album")
                            )
                            self.assertEqual(review_files, [album1])
                        elif kind == "invalid" and redropped:
                            self.assertEqual(manifests, [])
                            self.assertEqual(
                                self.sorted_albums(review_files),
                                self.sorted_albums([album1, album2_invalid]),
                            )
                        else:
                            self.assertEqual(manifests, [])
                            self.assertEqual(review_files, [album1])
                        self.assertEqual(self.run_pass(skip_beets=True), (0, ""))
                        more = killed
                    step += 1
                self.assertGreater(step, 5)

    def test_interrupted_inbox_move_and_recovery_with_same_name_drop_never_mixes(self):
        album1 = {"01.flac": b"BAD:album1:1", "02.flac": b"BAD:album1:2"}
        album2 = {"01.flac": b"VALID:album2:1", "03.flac": b"VALID:album2:3"}

        for self.separate_mounts in (True, False):
            step, more = 1, True
            while more:
                more = False
                self.empty()
                self.put({self.inbox / "Album" / k: v for k, v in album1.items()})
                killed = self.kill_before_change(step, beet_mode="skip")
                redropped = False
                if not (self.inbox / "Album").exists():
                    self.put({self.inbox / "Album" / k: v for k, v in album2.items()})
                    redropped = True
                if killed and redropped and step % 4 == 0:
                    self.kill_before_change(3, beet_mode="skip")
                with self.subTest(separate_mounts=self.separate_mounts, step=step):
                    self.run_pass(beet_mode="skip")
                    self.assertEqual(self.ready_manifests(), [])
                    reviews = self.review_albums()
                    self.assertTrue(all(has_reason for _, _, has_reason in reviews))
                    want = [album1, album2] if redropped else [album1]
                    self.assertEqual(
                        self.sorted_albums([files for _, files, _ in reviews]),
                        self.sorted_albums(want),
                    )
                    self.assertEqual(self.run_pass(beet_mode="skip"), (0, ""))
                    more = killed
                step += 1
            self.assertGreater(step, 5)

    @not_as_root
    def test_readonly_album_waiting_for_review_allows_same_name_drop_without_mixing(
        self,
    ):
        album1 = {"01.flac": b"BAD:ro1:1", "02.flac": b"VALID:ro1:2"}
        album2_valid = {"01.flac": b"VALID:rw2:1", "02.flac": b"VALID:rw2:2"}
        album2_bad = {"01.flac": b"BAD:rw2:1", "03.flac": b"BAD:rw2:3"}

        for self.separate_mounts in (True, False):
            for beet2, album2 in (("skip", album2_bad), ("match", album2_valid)):
                with self.subTest(
                    place="inbox", separate_mounts=self.separate_mounts, beet2=beet2
                ):
                    self.empty()
                    self.put({self.inbox / "Album" / k: v for k, v in album1.items()})
                    (self.inbox / "Album").chmod(0o555)
                    rc1, out1 = self.run_pass(beet_mode="skip")
                    self.assertEqual(rc1, 1)
                    self.assertIn("[WAIT]", out1)
                    self.assertFalse((self.inbox / "Album").exists())
                    waiting_dirs = list(self.inbox.glob(".nntune-import-*-album"))
                    self.assertEqual(len(waiting_dirs), 1)
                    self.assertEqual(waiting_dirs[0].stat().st_mode & 0o777, 0o555)

                    self.put({self.inbox / "Album" / k: v for k, v in album2.items()})
                    rc2, out2 = self.run_pass(beet_mode=beet2)
                    self.assertEqual(rc2, 1)
                    self.assertIn("[WAIT]", out2)
                    self.assertEqual(waiting_dirs[0].stat().st_mode & 0o777, 0o555)
                    if beet2 == "match":
                        manifests = self.ready_manifests()
                        self.assertEqual(len(manifests), 1)
                        self.assertEqual(
                            [t["marker"] for t in manifests[0][1]["tracks"]],
                            ["VALID:rw2:1", "VALID:rw2:2"],
                        )
                        self.assertEqual(self.review_albums(), [])
                    else:
                        self.assertEqual(self.ready_manifests(), [])
                        self.assertEqual(
                            [f for _, f, _ in self.review_albums()], [album2_bad]
                        )

                    waiting_dirs[0].chmod(0o755)
                    rc3, out3 = self.run_pass(beet_mode="skip")
                    self.assertEqual(rc3, 0)
                    self.assertNotIn("[WAIT]", out3)
                    want_reviews = (
                        [album1] if beet2 == "match" else [album1, album2_bad]
                    )
                    self.assertEqual(
                        self.sorted_albums([f for _, f, _ in self.review_albums()]),
                        self.sorted_albums(want_reviews),
                    )
                    self.assertEqual(self.run_pass(beet_mode="skip"), (0, ""))

            step, more, tested_wait = 1, True, False
            while more:
                more = False
                self.empty()
                self.put({self.ready / "Album" / k: v for k, v in album1.items()})
                killed = self.kill_before_change(step, skip_beets=True)
                moved = list(self.ready.glob(".nntune-move-*/album"))
                with self.subTest(
                    place="ready", separate_mounts=self.separate_mounts, step=step
                ):
                    if moved and not (self.ready / "Album").exists():
                        tested_wait = True
                        moved[0].chmod(0o555)
                        self.put(
                            {
                                self.ready / "Album" / k: v
                                for k, v in album2_valid.items()
                            }
                        )
                        rc2, out2 = self.run_pass(skip_beets=True)
                        self.assertEqual(rc2, 1)
                        self.assertIn("[WAIT]", out2)
                        manifests = self.ready_manifests()
                        self.assertEqual(
                            [rel for rel, _ in manifests],
                            ["Album/nntune-manifest.json"],
                        )
                        self.assertEqual(
                            [t["marker"] for t in manifests[0][1]["tracks"]],
                            ["VALID:rw2:1", "VALID:rw2:2"],
                        )
                        moved[0].chmod(0o755)
                        rc3, out3 = self.run_pass(skip_beets=True)
                        self.assertEqual(rc3, 0)
                        self.assertNotIn("[WAIT]", out3)
                        self.assertEqual(
                            [f for _, f, _ in self.review_albums()], [album1]
                        )
                        self.assertEqual(self.run_pass(skip_beets=True), (0, ""))
                    more = killed
                step += 1
            self.assertTrue(tested_wait)

    def test_resume_flat_import_before_manifest_replacement(self):
        self.validator.write_text(
            "import runpy, sys\n"
            "sys.argv.insert(1, '--skip-audio-test')\n"
            f"runpy.run_path({str(watch.DEFAULT_VALIDATOR)!r}, run_name='__main__')\n"
        )
        original = metadata_flac(
            b"ALBUM=Album", b"ARTIST=Artist", b"TITLE=One", b"TRACKNUMBER=1/1"
        )

        target = self.ready / "Artist/Album"

        def stop_before_move(event, args):
            if event == "os.rename":
                src, dest = map(Path, args[:2])
                if before_album:
                    if dest == target:
                        os.kill(os.getpid(), signal.SIGKILL)
                elif src.name == watch.PUBLICATION_TEMP and dest.name == watch.MANIFEST:
                    os.kill(os.getpid(), signal.SIGKILL)

        for changed, before_album in ((False, False), (True, False), (True, True)):
            with self.subTest(changed=changed, before_album=before_album):
                self.empty()
                self.put({self.inbox / "Album/01.flac": original})
                pid = os.fork()
                if pid == 0:
                    try:
                        sys.addaudithook(stop_before_move)
                        self.run_pass(beet_mode="match")
                    finally:
                        os._exit(1)
                self.assertEqual(
                    os.waitstatus_to_exitcode(os.waitpid(pid, 0)[1]), -signal.SIGKILL
                )
                [staged] = self.ready.rglob("01.flac")
                self.assertEqual(staged.read_bytes(), original)
                self.assertEqual(
                    (staged.parent / watch.MANIFEST).exists(), before_album
                )
                if changed:
                    incomplete = original.replace(b"1/1", b"1/2")
                    staged.write_bytes(incomplete)
                    reason = "declares track totals [2]"
                    self.assertIn(
                        reason, watch.run_validator(staged.parent, self.validator)
                    )

                if before_album:
                    # Stop again after review. The pending move must not add library rows.
                    with (
                        mock.patch.object(
                            watch, "keep_original", side_effect=InterruptedError
                        ),
                        self.assertRaises(InterruptedError),
                    ):
                        self.run_pass(beet_mode="match")
                else:
                    self.assertEqual(self.run_pass(beet_mode="match")[0], int(changed))
                self.assertEqual(self.run_pass(beet_mode="match"), (0, ""))
                [source] = watch.originals(self.inbox)
                self.assertEqual(self.files_in(source), {"01.flac": original})
                with contextlib.closing(sqlite3.connect(self.library)) as db:
                    rows = db.execute("SELECT path FROM items").fetchall()
                if changed:
                    self.assertEqual(rows, [])
                    self.assertFalse(list(self.ready.rglob(watch.MANIFEST)))
                    self.assertFalse(watch.find_tracks(self.ready))
                    self.assertEqual(
                        self.review_albums(), [("Album", {"01.flac": incomplete}, True)]
                    )
                    self.assertIn(
                        reason, (self.review / "Album/.nntune-reason.txt").read_text()
                    )
                    self.assertFalse(list(self.review.rglob(watch.MANIFEST)))
                else:
                    self.assertEqual(rows, [(b"Artist/Album/01.flac",)])
                    self.assertEqual(self.review_albums(), [])
                    [(path, manifest)] = self.ready_manifests()
                    self.assertEqual(path, "Artist/Album/" + watch.MANIFEST)
                    self.assertEqual(manifest["album_dir"], str(target))
                    self.assertEqual(
                        manifest["tracks"][0]["content_sha256"],
                        hashlib.sha256(original).hexdigest(),
                    )

    def test_resume_import_with_changed_staged_track_paths_goes_to_review(self):
        original = {"01.flac": b"VALID:one", "02.flac": b"VALID:two"}
        target = self.ready / "Artist/Album"

        def stop_before_publish(event, args):
            if event == "os.rename" and Path(args[1]) == target:
                os.kill(os.getpid(), signal.SIGKILL)

        for change, removed, added in (
            ("removed", "02.flac", None),
            ("added", None, "03.flac"),
            ("renamed", "02.flac", "03.flac"),
        ):
            with self.subTest(change=change):
                self.empty()
                self.put({self.inbox / "Album" / k: v for k, v in original.items()})
                pid = os.fork()
                if pid == 0:
                    try:
                        sys.addaudithook(stop_before_publish)
                        self.run_pass(beet_mode="match")
                    finally:
                        os._exit(1)
                self.assertEqual(
                    os.waitstatus_to_exitcode(os.waitpid(pid, 0)[1]), -signal.SIGKILL
                )
                self.assertFalse(target.exists())
                [staged] = self.ready.glob(".nntune-import-*/imported/Artist/Album")
                self.assertTrue((staged / watch.MANIFEST).is_file())
                current = original.copy()
                content = b"VALID:three"
                if removed:
                    content = current.pop(removed)
                    (staged / removed).unlink()
                if added:
                    current[added] = content
                    self.put({staged / added: content})

                status, output = self.run_pass(beet_mode="match")
                with contextlib.closing(sqlite3.connect(self.library)) as db:
                    paths = db.execute(
                        "SELECT path FROM items ORDER BY path"
                    ).fetchall()
                    albums = db.execute("SELECT album FROM albums").fetchall()
                manifest_tracks = [
                    t["filename"]
                    for _, m in self.ready_manifests()
                    for t in m["tracks"]
                ]
                self.assertEqual((manifest_tracks, paths, albums), ([], [], []))
                self.assertEqual(status, 1, output)
                self.assertEqual(self.review_albums(), [("Album", current, True)])
                note = self.review / "Album/.nntune-reason.txt"
                self.assertIn("no longer match the beets library", note.read_text())
                self.assertFalse(list(self.review.rglob(watch.MANIFEST)))
                [source] = watch.originals(self.inbox)
                self.assertEqual(self.files_in(source), original)
                self.assertEqual(self.run_pass(beet_mode="match"), (0, ""))

    def test_imported_multidisc_validation_failure_never_exposes_partial_manifest(self):
        album1 = {"CD1/01.flac": b"VALID:album1:cd1", "CD2/01.flac": b"BAD:album1:cd2"}
        album2 = {
            "CD1/01.flac": b"VALID:album2:cd1",
            "CD2/01.flac": b"VALID:album2:cd2",
        }

        for self.separate_mounts in (True, False):
            step, more = 1, True
            while more:
                more = False
                self.empty()
                self.put({self.inbox / "Album" / k: v for k, v in album1.items()})
                killed = self.kill_before_change(step, beet_mode="match")
                with self.subTest(separate_mounts=self.separate_mounts, step=step):
                    self.assertEqual(self.ready_manifests(), [])
                    redropped = False
                    if not (self.inbox / "Album").exists():
                        self.put(
                            {self.inbox / "Album" / k: v for k, v in album2.items()}
                        )
                        redropped = True
                    self.run_pass(beet_mode="match")
                    review_manifests = list(self.review.rglob("nntune-manifest.json"))
                    self.assertEqual(review_manifests, [])
                    reviews = self.review_albums()
                    self.assertEqual([f for _, f, _ in reviews], [album1])
                    self.assertTrue(reviews[0][2])
                    manifests = self.ready_manifests()
                    if redropped:
                        self.assertEqual(len(manifests), 2)
                        markers = sorted(
                            t["marker"] for _, m in manifests for t in m["tracks"]
                        )
                        self.assertEqual(
                            markers, ["VALID:album2:cd1", "VALID:album2:cd2"]
                        )
                        for rel, m in manifests:
                            self.assertFalse(rel.startswith(".nntune-"))
                            self.assertEqual(
                                m["album_dir"], str((self.ready / rel).parent)
                            )
                    else:
                        self.assertEqual(manifests, [])
                    self.assertEqual(self.run_pass(beet_mode="match"), (0, ""))
                    more = killed
                step += 1
            self.assertGreater(step, 10)

        self.separate_mounts = True
        self.empty()
        self.put({self.inbox / "Album" / k: v for k, v in album1.items()})
        with mock.patch.dict(os.environ, {"BEET_HOOK_MANIFEST_CD1": "1"}):
            self.run_pass(beet_mode="match")
        self.assertEqual(self.ready_manifests(), [])
        self.assertEqual(list(self.review.rglob("nntune-manifest.json")), [])
        self.assertEqual([f for _, f, _ in self.review_albums()], [album1])

    @not_as_root
    def test_waiting_move_under_import_staging_is_not_deleted_by_finish_import(self):
        album1 = {"01.flac": b"BAD:album1:1"}
        album2 = {"01.flac": b"VALID:album2:1"}
        self.separate_mounts = True
        step, more, exercised = 1, True, False
        while more:
            more = False
            self.empty()
            self.put({self.inbox / "Album" / k: v for k, v in album1.items()})
            killed = self.kill_before_change(step, beet_mode="match")
            moved = list(self.ready.rglob(".nntune-move-*/album"))
            with self.subTest(step=step):
                if moved:
                    exercised = True
                    moved[0].chmod(0o555)
                    self.put({self.inbox / "Album" / k: v for k, v in album2.items()})
                    rc1, out1 = self.run_pass(beet_mode="match")
                    self.assertEqual(rc1, 1)
                    self.assertIn("[WAIT]", out1)
                    self.assertTrue(moved[0].is_dir())
                    self.assertEqual(self.files_in(moved[0]), album1)
                    manifests = self.ready_manifests()
                    self.assertEqual(len(manifests), 1)
                    self.assertEqual(
                        [t["marker"] for t in manifests[0][1]["tracks"]],
                        ["VALID:album2:1"],
                    )
                    moved[0].chmod(0o755)
                    rc2, out2 = self.run_pass(beet_mode="match")
                    self.assertEqual(rc2, 0)
                    self.assertNotIn("[WAIT]", out2)
                    self.assertEqual([f for _, f, _ in self.review_albums()], [album1])
                    self.assertEqual(self.run_pass(beet_mode="match"), (0, ""))
                more = killed
            step += 1
        self.assertTrue(exercised)

    @not_as_root
    def test_readonly_source_parent_after_interrupted_move_waits_without_blocking_later_albums(
        self,
    ):
        album1 = {"01.flac": b"BAD:album1:1"}
        later = {"01.flac": b"BAD:later:1"}
        self.separate_mounts = True
        step, more, exercised = 1, True, False
        while more:
            more = False
            self.empty()
            self.put(
                {self.ready / "Artist" / "Album" / k: v for k, v in album1.items()}
            )
            killed = self.kill_before_change(step, skip_beets=True)
            moved = list((self.ready / "Artist").glob(".nntune-move-*/album"))
            with self.subTest(step=step):
                if moved:
                    exercised = True
                    self.put(
                        {
                            self.ready / "Other" / "Album" / k: v
                            for k, v in later.items()
                        }
                    )
                    (self.ready / "Artist").chmod(0o555)
                    rc1, out1 = self.run_pass(skip_beets=True)
                    self.assertEqual(rc1, 1)
                    self.assertIn(f"[WAIT] {moved[0]} waits. ", out1)
                    self.assertIn(f"because {self.ready / 'Artist'} is read-only", out1)
                    self.assertEqual([f for _, f, _ in self.review_albums()], [later])
                    (self.ready / "Artist").chmod(0o755)
                    rc2, out2 = self.run_pass(skip_beets=True)
                    self.assertEqual(rc2, 0)
                    self.assertNotIn("[WAIT]", out2)
                    self.assertEqual(
                        self.sorted_albums([f for _, f, _ in self.review_albums()]),
                        self.sorted_albums([album1, later]),
                    )
                    self.assertEqual(self.run_pass(skip_beets=True), (0, ""))
                more = killed
            step += 1
        self.assertTrue(exercised)

    def test_a_root_manifest_never_hides_loose_tracks_in_ready(self):
        manifest = self.ready / "nntune-manifest.json"
        track = self.ready / "loose.flac"
        self.put({manifest: b'{"tracks": []}\n', track: b"VALID:loose"})

        for _ in range(2):
            status, output = self.run_pass(skip_beets=True)
            self.assertEqual(status, 1, output)
            self.assertIn("Put the loose files", output)
            self.assertEqual(manifest.read_bytes(), b'{"tracks": []}\n')
            self.assertEqual(track.read_bytes(), b"VALID:loose")
            self.assertEqual(self.review_albums(), [])

    def test_nested_tracks_wait_for_a_quiet_ancestor_without_tracks(self):
        album = self.ready / "Album"
        cover = album / "cover.jpg"
        first = album / "Discs" / "CD1" / "01.flac"
        second = album / "Discs" / "CD2" / "01.flac"
        self.put(
            {
                cover: b"cover",
                first: b"VALID:first",
                second: b"incomplete",
                self.ready / "Other" / "01.flac": b"VALID:other",
            }
        )
        # Advance past the files' change times, leaving only the cover recent.
        now = int(time.time()) + 60
        os.utime(cover, (now, now))
        with mock.patch.object(time, "time", return_value=now):
            self.assertEqual(self.run_pass(skip_beets=True, settle_seconds=5), (0, ""))
        self.assertEqual(
            [path for path, _ in self.ready_manifests()], ["Other/nntune-manifest.json"]
        )
        self.assertEqual(second.read_bytes(), b"incomplete")
        self.assertEqual(self.review_albums(), [])

        self.put({second: b"VALID:second"})
        with mock.patch.object(time, "time", return_value=now + 5):
            self.assertEqual(self.run_pass(skip_beets=True, settle_seconds=5), (0, ""))
        self.assertEqual(
            {path: m["tracks"][0]["marker"] for path, m in self.ready_manifests()},
            {
                "Album/Discs/CD1/nntune-manifest.json": "VALID:first",
                "Album/Discs/CD2/nntune-manifest.json": "VALID:second",
                "Other/nntune-manifest.json": "VALID:other",
            },
        )
        self.assertEqual(self.review_albums(), [])

    def test_only_the_album_being_copied_waits_under_a_shared_parent(self):
        artist = self.ready / "Alice"
        incoming = artist / "Incoming" / "01.flac"
        # A user file can have the same name as a record of an original.
        note = artist / ".nntune-original-abcdefgh.json"
        self.put(
            {
                artist / "Album" / "01.flac": b"VALID:done",
                incoming: b"incomplete",
                note: b"{}",
            }
        )
        now = int(time.time()) + 60
        os.utime(note, (now, now))
        with mock.patch.object(time, "time", return_value=now):
            self.assertEqual(self.run_pass(skip_beets=True, settle_seconds=5), (0, ""))
        self.assertEqual(self.ready_manifests(), [])
        self.assertEqual(self.review_albums(), [])

        os.utime(incoming, (now + 5, now + 5))
        with mock.patch.object(time, "time", return_value=now + 5):
            self.assertEqual(self.run_pass(skip_beets=True, settle_seconds=5), (0, ""))
        self.assertEqual(
            [path for path, _ in self.ready_manifests()],
            ["Alice/Album/nntune-manifest.json"],
        )
        self.assertEqual(incoming.read_bytes(), b"incomplete")
        self.assertEqual(self.review_albums(), [])

    def test_restart_after_only_the_parent_manifest_was_written(self):
        album = self.ready / "Album"
        child = album / "Extras" / "02.flac"
        self.put({album / "01.flac": b"VALID:first", child: b"VALID:extra"})
        now = int(time.time()) + 60
        os.utime(child, (now, now))
        with mock.patch.object(time, "time", return_value=now):
            self.assertEqual(self.run_pass(skip_beets=True, settle_seconds=5), (0, ""))
        self.assertEqual(self.ready_manifests(), [])

        # Restore the state between the two manifest writes.
        self.assertEqual(self.run_pass(skip_beets=True), (0, ""))
        expected = self.ready_manifests()
        (child.parent / "nntune-manifest.json").unlink()
        os.utime(album / "nntune-manifest.json", (now + 5, now + 5))
        with mock.patch.object(time, "time", return_value=now + 5):
            self.assertEqual(self.run_pass(skip_beets=True, settle_seconds=5), (0, ""))
        self.assertEqual(self.ready_manifests(), expected)

    @not_as_root
    def test_sibling_outputs_do_not_delay_readonly_album_recovery(self):
        artist = self.ready / "Alice"
        album = artist / "Album"
        for sibling in (b"VALID:next", b"BAD:next"):
            with self.subTest(sibling=sibling):
                self.empty()
                self.put(
                    {
                        album / "01.flac": b"BAD:album",
                        artist / "Next" / "01.flac": sibling,
                    }
                )
                album.chmod(0o555)
                status, output = self.run_pass(skip_beets=True)
                self.assertEqual(status, 1)
                self.assertIn(f"[WAIT] {album} waits.", output)

                # Only the manifest or the record of the original is recent.
                (record,) = artist.rglob("*.json")
                now = int(time.time()) + 60
                os.utime(record, (now, now))
                with mock.patch.object(time, "time", return_value=now):
                    status, output = self.run_pass(skip_beets=True, settle_seconds=5)
                    self.assertEqual(output.count(f"[WAIT] {album} waits."), 1, output)
                    self.assertEqual(status, 1)
                    album.chmod(0o755)
                    status, output = self.run_pass(skip_beets=True, settle_seconds=5)
                    self.assertNotIn("[WAIT]", output)
                    self.assertEqual(status, 1)
                    self.assertEqual(
                        self.run_pass(skip_beets=True, settle_seconds=5), (0, "")
                    )
                expected = [("Album", {"01.flac": b"BAD:album"}, True)]
                if sibling == b"BAD:next":
                    expected.append(("Next", {"01.flac": sibling}, True))
                self.assertEqual(self.review_albums(), expected)

    def test_same_size_writes_with_a_preserved_date_wait_across_restarts(self):
        settle = 0.5
        command = [
            sys.executable,
            str(WATCHER),
            "--once",
            "--data-dir",
            str(self.data),
            "--beets-config",
            str(self.beets_config),
            "--validator",
            str(self.validator),
            "--settle-seconds",
            str(settle),
        ]
        for folder in (self.inbox, self.ready):
            # Scale the ten-second clock crossing and five-second wait down by ten.
            for offset in (-60, 1, 3600):
                with self.subTest(folder=folder.name, offset=offset):
                    self.empty()
                    track = folder / "Album" / "01.flac"
                    track.parent.mkdir()
                    stamp = time.time() + offset
                    with track.open("wb", buffering=0) as writer:

                        def write(title):
                            writer.seek(0)
                            writer.write(b"VALID:" + title)
                            os.utime(writer.fileno(), (stamp, stamp))

                        write(b"first")
                        until = time.monotonic() + 2
                        writes = 0
                        while time.monotonic() < until:
                            # Restart on every pass, keeping the writer open.
                            with subprocess.Popen(
                                command,
                                env=dict(os.environ, BEET_MODE="match"),
                                stdout=subprocess.PIPE,
                                text=True,
                            ) as proc:
                                while proc.poll() is None:
                                    writes += 1
                                    write(f"{writes:05d}".encode())
                                    time.sleep(0.05)
                                    if time.monotonic() > until + 5:
                                        proc.kill()
                                        self.fail("Watcher did not finish a pass")
                                output, _ = proc.communicate()
                            self.assertEqual(proc.returncode, 0)
                            self.assertNotIn("[INBOX] Processing", output)
                            self.assertTrue(track.is_file())
                            self.assertEqual(self.ready_manifests(), [])
                        write(b"final")

                    time.sleep(settle)
                    status, output = self.run_pass(
                        beet_mode="match", settle_seconds=settle
                    )
                    self.assertEqual(status, 0, output)
                    self.assertEqual(
                        output.count("[INBOX] Processing"), int(folder == self.inbox)
                    )
                    [(path, manifest)] = self.ready_manifests()
                    self.assertEqual(
                        [t["marker"] for t in manifest["tracks"]], ["VALID:final"]
                    )
                    with (self.ready / path).open() as published:
                        self.assertEqual(
                            self.run_pass(beet_mode="match", settle_seconds=settle),
                            (0, ""),
                        )
                        self.assertTrue(
                            os.path.samefile(published.fileno(), self.ready / path)
                        )
                    self.assertEqual(self.ready_manifests(), [(path, manifest)])
                    self.assertEqual(self.review_albums(), [])

    def test_a_validator_that_outlives_the_watcher_cannot_replace_a_manifest(self):
        """The first validator writes late: after the next run wrote its CD2 manifest."""
        marks = self.root / "marks"
        marks.mkdir()
        late = f"""#!/usr/bin/env python3
import sys, time
from pathlib import Path
marks, album = Path({str(marks)!r}), Path(sys.argv[-1])
def wait_for(name, seconds):
    end = time.monotonic() + seconds
    while not (marks / name).exists() and time.monotonic() < end:
        time.sleep(0.01)
first = not (marks / "started").exists()
if first:
    (marks / "started").touch()
    wait_for("CD2", 2)
"""
        body = SYNTHETIC_VALIDATOR.split("\n", 1)[1]
        end = """
(marks / ("late" if first else album.name)).touch()
if album.name == "CD2":
    wait_for("late", 10)
"""
        self.validator.write_text(late + body + end, encoding="utf-8")
        album = {"CD1/01.flac": b"VALID:cd1", "CD2/01.flac": b"VALID:cd2"}
        self.put({self.inbox / "Album" / k: v for k, v in album.items()})

        pid = os.fork()
        if pid == 0:
            try:
                self.run_pass(beet_mode="match")
            finally:
                os._exit(1)
        deadline = time.monotonic() + 30
        while not (marks / "started").exists() and time.monotonic() < deadline:
            time.sleep(0.01)
        os.kill(pid, signal.SIGKILL)
        os.waitpid(pid, 0)
        self.assertTrue((marks / "started").exists())
        self.assertFalse((marks / "late").exists())

        self.assertEqual(self.run_pass(beet_mode="match")[0], 0)
        self.assertTrue((marks / "late").exists())
        found = {
            Path(rel).parent.name: [track["marker"] for track in manifest["tracks"]]
            for rel, manifest in self.ready_manifests()
        }
        self.assertEqual(found, {"CD1": ["VALID:cd1"], "CD2": ["VALID:cd2"]})
        self.assertEqual(self.run_pass(beet_mode="match"), (0, ""))

    def test_raw_beets_output_preserves_import_result_and_next_album(self):
        calls = self.data / "calls"
        for streams, status in (
            ("stdout", 7),
            ("stderr", 7),
            ("stdout stderr", 7),
            ("stdout", 0),
            ("stderr", 0),
        ):
            with self.subTest(streams=streams, status=status):
                self.empty()
                tracks = {"A": b"VALID:one", "B": b"VALID:two"}
                self.put({self.inbox / a / "1.flac": t for a, t in tracks.items()})
                os.environ.update(
                    BEET_CALLS=str(calls), BEET_STREAMS=streams, BEET_EXIT=str(status)
                )
                imported = ["B"] if status else ["A", "B"]
                for _ in range(2):
                    rc, log = self.run_pass(beet_mode="match")
                    self.assertEqual(rc, 0, log)
                    self.assertEqual(calls.read_text().splitlines(), ["A", "B"])
                    self.assertEqual(
                        self.files_in(self.ready),
                        {f"Artist/{a}/1.flac": tracks[a] for a in imported},
                    )
                    manifests = [Path(p).parent.name for p, _ in self.ready_manifests()]
                    self.assertEqual(manifests, imported)
                    with contextlib.closing(sqlite3.connect(self.library)) as db:
                        for table in ("albums", "items"):
                            query = f"SELECT album FROM {table} ORDER BY album"
                            rows = db.execute(query)
                            self.assertEqual([a for (a,) in rows], imported)
                    review = {"A/1.flac": tracks["A"]} if status else {}
                    self.assertEqual(self.files_in(self.review), review)
                    if status:
                        reason = (self.review / "A" / ".nntune-reason.txt").read_text()
                        self.assertIn("beets exited 7:", reason)
                        for name in streams.split():
                            self.assertIn(rf"{name} track \xff unreadable", reason)

    def test_a_validator_that_prints_raw_bytes_sends_only_its_album_to_review(self):
        # A validator can print a name as it is on disk, and that is not always UTF-8.
        raw = "sys.stdout.buffer.write(b'Bj\\xf6rk\\n')\nargs = sys.argv[1:]"
        text = SYNTHETIC_VALIDATOR.replace("args = sys.argv[1:]", raw)
        text = text.replace("file=sys.stderr", "file=sys.stdout")
        self.validator.write_text(text, encoding="utf-8")
        self.put(
            {
                self.ready / "Bad" / "1.flac": b"BAD:one",
                self.ready / "Good" / "1.flac": b"VALID:two",
            }
        )
        self.run_pass(skip_beets=True)
        self.assertTrue((self.ready / "Good" / "nntune-manifest.json").is_file())
        reason = (self.review / "Bad" / ".nntune-reason.txt").read_text()
        self.assertIn("validation failed:\nBj\\xf6rk\n", reason)

    def test_cli_once_recovers_interrupted_move_and_same_name_drop_offline(self):
        album1 = {"01.flac": b"BAD:album1:1", "02.flac": b"VALID:album1:2"}
        album2 = {"01.flac": b"VALID:album2:1", "02.flac": b"VALID:album2:2"}
        claimed = False
        for step in range(1, 30):
            self.empty()
            self.put({self.ready / "Album" / k: v for k, v in album1.items()})
            if not self.kill_before_change(step, skip_beets=True):
                break
            if not (self.ready / "Album").exists():
                claimed = True
                break
        self.assertTrue(claimed)
        self.put({self.ready / "Album" / k: v for k, v in album2.items()})
        proc = subprocess.run(
            [
                sys.executable,
                str(WATCHER),
                "--once",
                "--skip-beets",
                "--data-dir",
                str(self.data),
                "--beets-config",
                str(self.beets_config),
                "--validator",
                str(self.validator),
                "--settle-seconds",
                "0",
            ],
            capture_output=True,
            text=True,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr + proc.stdout)
        self.assertEqual([f for _, f, _ in self.review_albums()], [album1])
        manifests = self.ready_manifests()
        self.assertEqual([rel for rel, _ in manifests], ["Album/nntune-manifest.json"])
        self.assertEqual(
            [t["marker"] for t in manifests[0][1]["tracks"]],
            ["VALID:album2:1", "VALID:album2:2"],
        )


if __name__ == "__main__":
    unittest.main()
