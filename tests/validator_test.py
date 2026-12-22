import contextlib
import errno
import importlib.util
import hashlib
import io
import json
import os
import re
import shutil
import signal
import struct
import subprocess
import sys
import tempfile
import threading
import unittest
import wave
from http.client import HTTPConnection
from pathlib import Path
from unittest import mock

root = Path(__file__).resolve().parents[1]
validator = root / "kit" / "nntune-validate-flac.py"
spec = importlib.util.spec_from_file_location("validate_flac", validator)
flac = sys.modules[spec.name] = importlib.util.module_from_spec(spec)
spec.loader.exec_module(flac)

spec = importlib.util.spec_from_file_location(
    "dropbox_server", root / "container" / "server.py"
)
dropbox = sys.modules[spec.name] = importlib.util.module_from_spec(spec)
spec.loader.exec_module(dropbox)

watcher = root / "kit" / "nntune-watch-and-upload.py"
spec = importlib.util.spec_from_file_location("watch", watcher)
watch = sys.modules[spec.name] = importlib.util.module_from_spec(spec)
spec.loader.exec_module(watch)


class DropboxProtocolTests(unittest.TestCase):
    batch = "/api/batches/aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee"
    subject = "service:fixture.access"

    def setUp(self):
        scratch = tempfile.TemporaryDirectory()
        self.addCleanup(scratch.cleanup)
        self.server = dropbox.ThreadingHTTPServer(("127.0.0.1", 0), dropbox.Handler)
        self.server.scratch = dropbox.Scratch(Path(scratch.name))
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.server.scratch.wipe)
        self.addCleanup(self.server.shutdown)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def request(self, method, path, subject=None, body=None, headers=None):
        connection = HTTPConnection("127.0.0.1", self.server.server_port, timeout=5)
        try:
            connection.request(
                method,
                path,
                body,
                {"X-Dropbox-Subject": subject or self.subject, **(headers or {})},
            )
            response = connection.getresponse()
            return (
                response.status,
                response.getheader("Retry-After"),
                json.loads(response.read()),
            )
        finally:
            connection.close()

    def stage(self, subject=None):
        return self.request(
            "PUT",
            self.batch + "/tracks/0",
            subject,
            b"abc",
            {
                "X-Chunk-Offset": "0",
                "X-Track-Size": "3",
                "X-Chunk-SHA256": hashlib.sha256(b"abc").hexdigest(),
            },
        )

    def test_service_identity_and_batch_ownership(self):
        for subject in (
            "service:",
            "service:bad:name",
            "service:" + "x" * 129,
            "browser.with.dot",
        ):
            status, _, body = self.stage(subject)
            self.assertEqual((status, body["code"]), (403, "invalid_subject"))
        self.assertEqual(self.stage(), (200, None, {"received": 3}))
        self.assertEqual(self.stage(), (200, None, {"received": 3}))
        status, retry, body = self.stage("fixture")
        self.assertEqual((status, retry, body["code"]), (409, "5", "batch_active"))
        status, _, body = self.request("DELETE", self.batch, "fixture")
        self.assertEqual((status, body["code"]), (410, "batch_expired"))
        self.assertEqual(
            self.request("DELETE", self.batch),
            (200, None, {"status": "cancelled", "closed": True}),
        )
        self.assertIsNone(self.server.scratch.batch)

    def test_retry_hints_and_terminal_conflicts(self):
        self.stage()
        with self.server.scratch.lock:
            status, retry, body = self.request("DELETE", self.batch)
        self.assertEqual((status, retry, body["code"]), (409, "1", "request_busy"))
        status, retry, body = self.request(
            "POST", self.batch + "/prepare", body=b'{"trackCount":2}'
        )
        self.assertEqual(
            (status, retry, body["code"]), (409, None, "upload_incomplete")
        )
        self.assertIsNone(self.server.scratch.batch)
        self.server.scratch.stopping.set()
        for result in (self.stage(), self.request("GET", "/api/info")):
            status, retry, body = result
            self.assertEqual(
                (status, retry, body["code"]), (503, "5", "container_unavailable")
            )

    def test_restart_wipes_abandoned_batches(self):
        with tempfile.TemporaryDirectory() as name:
            abandoned = Path(name, "batch-abandoned")
            abandoned.mkdir()
            (abandoned / "01.flac").write_bytes(b"audio")
            dropbox.Scratch(Path(name))
            self.assertEqual(list(Path(name).iterdir()), [])

    def test_prepare_keeps_tool_state_in_scratch_and_answers_after_the_wipe(self):
        root = self.server.scratch.root
        with tempfile.TemporaryDirectory() as name:
            pipeline = Path(name, "pipeline.py")
            pipeline.write_text(
                "import json, os, sys, tempfile\n"
                "from pathlib import Path\n"
                "state = [os.environ['BEETSDIR'], tempfile.gettempdir(), str(Path.home())]\n"
                "result = {'status': 'prepared', 'state': state}\n"
                "Path(sys.argv[1], 'result.json').write_text(json.dumps(result))\n"
            )
            batches_at_frame = []
            frame = dropbox.Handler.frame

            def record(handler, payload):
                batches_at_frame.append(list(root.glob("batch-*")))
                frame(handler, payload)

            with (
                mock.patch.object(dropbox, "PIPELINE", pipeline),
                mock.patch.object(dropbox.Handler, "frame", record),
            ):
                self.stage()
                status, _, result = self.request(
                    "POST",
                    self.batch + "/prepare",
                    body=b'{"trackCount":1}',
                    headers={"Accept": "application/json"},
                )
        self.assertEqual((status, result["status"]), (200, "prepared"))
        for path in result["state"]:
            self.assertTrue(Path(path).is_relative_to(root), path)
            self.assertTrue(Path(path).relative_to(root).parts[0].startswith("batch-"))
        self.assertEqual(batches_at_frame, [[]])


class WatcherTests(unittest.TestCase):
    """Runs the drop-folder pass with a beets stand-in that never finds a match."""

    def setUp(self):
        scratch = tempfile.TemporaryDirectory()
        self.addCleanup(scratch.cleanup)
        root = Path(scratch.name)
        beet = root / "bin" / "beet"
        beet.parent.mkdir()
        beet.write_text("#!/bin/sh\n")
        beet.chmod(0o755)
        path = f"{beet.parent}{os.pathsep}{os.environ['PATH']}"
        self.enterContext(mock.patch.dict(os.environ, PATH=path))
        self.data = root / "data"
        self.inbox, self.ready, self.review = (
            self.data / name for name in ("inbox", "ready", "needs-review")
        )
        for folder in (self.inbox, self.ready, self.review):
            folder.mkdir(parents=True)
        self.enterContext(mock.patch.object(os, "rename", self.rename))

    def rename(self, source, target, *, move=os.rename, **kwargs):
        """Refuse to rename between the three folders, as Docker's separate mounts do."""
        mounts = {
            Path(path).relative_to(self.data).parts[0] for path in (source, target)
        }
        if len(mounts) > 1:
            raise OSError(errno.EXDEV, "Invalid cross-device link")
        move(source, target, **kwargs)

    def run_pass(self, settle_seconds=0, validator=validator):
        with contextlib.redirect_stdout(io.StringIO()):
            watch.process_once(
                self.inbox,
                self.ready,
                self.review,
                watch.DEFAULT_BEETS_CONFIG,
                validator,
                skip_beets=False,
                settle_seconds=settle_seconds,
            )

    def killed_before_change(self, step):
        """Run one pass in a child process that is killed before its nth filesystem change."""
        changes = {"os.mkdir", "os.rename", "os.remove", "os.rmdir"}
        seen = 0

        def kill(event, args):
            nonlocal seen
            writes = event == "open" and args[2] & (os.O_WRONLY | os.O_RDWR)
            if writes or event in changes:
                seen += 1
                if seen == step:
                    os.kill(os.getpid(), signal.SIGKILL)

        child = os.fork()
        if not child:
            try:
                sys.addaudithook(kill)
                self.run_pass()
                os._exit(0)
            finally:
                os._exit(1)
        code = os.waitstatus_to_exitcode(os.waitpid(child, 0)[1])
        self.assertIn(code, (0, -signal.SIGKILL))
        return code != 0

    def audio(self):
        return sorted(
            p.read_bytes() for p in self.data.rglob("*") if p.suffix == ".flac"
        )

    def test_a_kill_at_any_step_leaves_one_copy_under_review_with_its_reason(self):
        tracks = {
            "1/Echo.flac": b"one",
            "2/Echo.flac": b"two",
            "2/Noise.flac": b"three",
        }
        step = 1
        killed = True
        while killed:
            for name, content in tracks.items():
                path = self.inbox / "Album" / name
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_bytes(content)
            killed = self.killed_before_change(step)
            with self.subTest(step=step):
                self.run_pass()
                self.assertEqual(list(self.inbox.iterdir()), [])
                (album,) = self.review.iterdir()
                self.assertEqual(album.name, "Album")
                self.assertEqual(
                    {name: (album / name).read_bytes() for name in tracks}, tracks
                )
                self.assertEqual(self.audio(), sorted(tracks.values()))
                self.assertIn("beets", (album / ".nntune-reason.txt").read_text())
            for folder in (self.inbox, self.review):
                shutil.rmtree(folder)
                folder.mkdir()
            step += 1
        self.assertGreater(step, 10)

    def test_loose_files_that_share_a_name_are_all_kept(self):
        (self.inbox / "Echo-1").write_text("a file where a folder could go")
        for content in (b"one", b"two", b"three"):
            (self.inbox / "Echo.flac").write_bytes(content)
            self.run_pass(settle_seconds=60)
        self.run_pass()
        self.assertEqual(self.audio(), [b"one", b"three", b"two"])
        self.assertEqual(len(list(self.review.iterdir())), 3)

    def test_different_albums_that_share_a_name_are_all_kept(self):
        # Same sizes and times throughout, and the second drop repeats the first one's audio.
        for link, content in enumerate((b"one", b"one", b"two")):
            album = self.inbox / "Album"
            album.mkdir()
            (album / "01.flac").write_bytes(content)
            os.utime(album / "01.flac", (1, 1))
            (album / "cover.jpg").symlink_to(f"missing-{link}")
            self.run_pass()
        self.assertEqual(self.audio(), [b"one", b"one", b"two"])
        links = {os.readlink(path) for path in self.review.glob("*/cover.jpg")}
        self.assertEqual(links, {"missing-0", "missing-1", "missing-2"})

    def test_the_longest_folder_name_can_be_moved_to_review(self):
        name = "\u97f3" * 85  # 255 bytes, the limit on Linux
        (self.inbox / name).mkdir()
        (self.inbox / name / "01.flac").write_bytes(b"one")
        self.run_pass()
        self.assertEqual([path.name for path in self.review.iterdir()], [name])
        self.assertEqual(self.audio(), [b"one"])
        self.assertEqual(list(self.inbox.iterdir()), [])

    def valid_album(self):
        track = self.ready / "Album" / "01.flac"
        track.parent.mkdir()
        raw = "--force-raw-format --endian=little --sign=signed --channels=1 --bps=16"
        subprocess.run(
            ["flac", "-s", *raw.split(), "--sample-rate=8000", "-", "-o", track],
            input=bytes(1600),
            check=True,
        )
        tags = ("TITLE=Echo", "ALBUM=Test", "ARTIST=Alice", "TRACKNUMBER=1")
        subprocess.run(
            ["metaflac", *(f"--set-tag={tag}" for tag in tags), track], check=True
        )
        return track.parent

    def test_loose_files_in_ready_do_not_move_the_albums_beside_them(self):
        album = self.valid_album()
        (self.ready / "loose.flac").write_bytes(b"one")
        for _ in range(2):
            self.run_pass()
        self.assertTrue((album / "nntune-manifest.json").is_file())
        self.assertTrue((self.ready / "loose.flac").is_file())
        self.assertEqual(list(self.review.iterdir()), [])

    def test_an_interrupted_validation_never_leaves_a_partial_manifest(self):
        album = self.valid_album()
        # Writes half a manifest where the real validator would, then dies with the watcher.
        killed = self.data.parent / "killed.py"
        killed.write_text(
            "import os, signal, sys\n"
            "from pathlib import Path\n"
            "*_, album = args = sys.argv\n"
            "at = args.index('--manifest') + 1 if '--manifest' in args else None\n"
            "Path(args[at] if at else album + '/nntune-manifest.json').write_text('{')\n"
            "os.kill(os.getppid(), signal.SIGKILL)\n"
        )
        child = os.fork()
        if not child:
            try:
                self.run_pass(validator=killed)
            finally:
                os._exit(1)
        self.assertEqual(os.waitpid(child, 0)[1], signal.SIGKILL)
        self.run_pass()
        manifest = json.loads((album / "nntune-manifest.json").read_text())
        self.assertEqual(manifest["track_count"], 1)
        self.assertEqual(
            {path.name for path in album.iterdir()}, {"01.flac", "nntune-manifest.json"}
        )


class ValidatorTests(unittest.TestCase):
    def setUp(self):
        scratch = tempfile.TemporaryDirectory()
        self.addCleanup(scratch.cleanup)
        self.path = Path(scratch.name)
        self.wav = self.path / "sample.wav"
        with wave.open(str(self.wav), "wb") as output:
            output.setparams((1, 2, 8000, 800, "NONE", "not compressed"))
            output.writeframes(b"\0\0" * 800)

    def audio(self, filename, *tags, track="1", disc=None):
        path = self.path / filename
        subprocess.run(["flac", "--silent", "-o", path, self.wav], check=True)
        fields = [
            "ALBUM=Test",
            "TITLE=Track",
            "ARTIST=Alice",
            f"TRACKNUMBER={track}",
            *tags,
        ]
        if disc is not None:
            fields.append(f"DISCNUMBER={disc}")
        subprocess.run(
            ["metaflac", *(f"--set-tag={field}" for field in fields), path], check=True
        )
        return path

    def test_preserves_distinct_artist_frames_and_deduplicates_identical_frames(self):
        mb_one = "11111111-aaaa-4444-8888-555555555555"
        mb_two = "22222222-aaaa-4444-8888-555555555555"
        path = self.audio(
            "one.flac",
            "ARTIST=Alice",
            "artist=Bob",
            "ALBUMARTIST=Alice",
            "ALBUMARTIST=Bob",
            "ALBUMARTIST=Alice",
            f"MUSICBRAINZ_ARTISTID={mb_one}",
            f"MUSICBRAINZ_ARTISTID={mb_one.upper()}",
            f"MUSICBRAINZ_ARTISTID={mb_two}",
            f"MUSICBRAINZ_ALBUMARTISTID={mb_one}",
            f"MUSICBRAINZ_ALBUMARTISTID={mb_two}",
            "TITLE= Track ",
            "TRACKNUMBER=1",
        )
        report = flac.validate_track(path, fix_multivalue=True, skip_audio_test=False)
        self.assertFalse(report.errors)
        values = report.raw_fields
        self.assertEqual(values["ARTIST"], ["Alice", "Bob"])
        self.assertEqual(values["ALBUMARTIST"], ["Alice", "Bob"])
        self.assertEqual(values["MUSICBRAINZ_ARTISTID"], [mb_one, mb_two])
        self.assertEqual(values["MUSICBRAINZ_ALBUMARTISTID"], [mb_one, mb_two])
        self.assertEqual(values["TITLE"], ["Track"])
        self.assertEqual(values["TRACKNUMBER"], ["1"])
        manifest = flac.build_manifest(self.path, [report])
        self.assertEqual(
            manifest["tracks"][0]["multi_value_tags"], report.multi_value_fields
        )

    def test_singular_conflict_cannot_be_repaired(self):
        path = self.audio(
            "one.flac", "TITLE=Other title", "title=Track", "DISCNUMBER=2", disc="1"
        )
        report = flac.validate_track(path, fix_multivalue=True, skip_audio_test=False)
        self.assertIn("Conflicting values for singular tag 'TITLE'", report.errors)
        self.assertIn("Conflicting values for singular tag 'DISCNUMBER'", report.errors)
        self.assertNotIn("Missing required tag 'TITLE'", report.errors)
        self.assertEqual(report.raw_fields["TITLE"], ["Track", "Other title", "Track"])

    def test_disc_and_track_sequences_must_be_contiguous(self):
        self.audio("one.flac", track="1/2", disc="1/2")
        self.audio("two.flac", track="2/2", disc="1/2")
        third = self.audio("three.flac", track="1", disc="2/2")
        _, errors = flac.validate_album_directory(self.path, False, False)
        self.assertFalse(errors)
        subprocess.run(
            ["metaflac", "--remove-tag=DISCNUMBER", "--set-tag=DISCNUMBER=3", third],
            check=True,
        )
        _, errors = flac.validate_album_directory(self.path, False, False)
        self.assertTrue(
            any("Disc numbers must be contiguous" in error for error in errors)
        )
        subprocess.run(
            ["metaflac", "--remove-tag=TRACKNUMBER", "--set-tag=TRACKNUMBER=5", third],
            check=True,
        )
        _, errors = flac.validate_album_directory(self.path, False, False)
        self.assertTrue(
            any("Disc 3 track numbers must be contiguous" in error for error in errors)
        )
        subprocess.run(["metaflac", "--remove-tag=DISCNUMBER", third], check=True)
        _, errors = flac.validate_album_directory(self.path, False, False)
        self.assertTrue(any("Inconsistent DISCNUMBER" in error for error in errors))
        # A file whose tags can't be read fails alone; the album is not blamed for it.
        subprocess.run(["metaflac", "--set-tag=DISCNUMBER=2", third], check=True)
        data = third.read_bytes()
        third.write_bytes(data.replace(b"DISCNUMBER=2", b"\xff" * 12))
        reports, errors = flac.validate_album_directory(self.path, False, False)
        self.assertEqual(errors, [])
        unreadable = next(r for r in reports if r.path == third)
        self.assertEqual(
            unreadable.errors, ["Tags are not valid UTF-8, so they can't be read"]
        )

    def test_metadata_is_read_from_a_bounded_prefix_in_stream_order(self):
        padded = self.audio("padded.flac")
        subprocess.run(["metaflac", "--add-padding=9437184", padded], check=True)
        with self.assertRaises(ValueError):
            flac.read_flac_metadata(padded)
        comments_first = self.path / "comments-first.flac"
        comments_first.write_bytes(
            b"fLaC" + bytes([0x84, 0, 0, 8]) + struct.pack("<II", 0, 0)
        )
        with self.assertRaises(ValueError):
            flac.read_flac_metadata(comments_first)

    def test_beets_import_never_guesses_and_keeps_musicbrainz_ids(self):
        config = (root / "kit" / "beets-config.yaml").read_text()
        self.assertRegex(config, r"(?m)^import:\n(?:  .*\n)*  quiet_fallback: skip$")
        zeroed = re.search(r"(?m)^zero:\n(?:  .*\n)*?  fields: (.*)$", config)
        self.assertNotIn("musicbrainz", zeroed.group(1).lower())

    def test_position_accepts_ascii_signed_32_bit_range_only(self):
        self.assertEqual(flac.parse_position("1/2147483647"), 1)
        for value in ("0", "2147483648", "1/2147483648", "²", "１", "2/1", "1/2/3"):
            self.assertIsNone(flac.parse_position(value))


if __name__ == "__main__":
    unittest.main()
