import hashlib
import json
import os
import shutil
import signal
import subprocess
import sys
import tempfile
import traceback
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, "/app")
import provider_fixture as fixture
import pipeline
import submission

RELEASE = fixture.RELEASES[0]
RECORDINGS = fixture.REPEATED_RECORDINGS
# The release has two tracks, so 002.flac is an extra position.
WORKING_NAMES = (
    "000.flac",
    "001.flac",
    "002.flac",
    "000.part",
    "beets.db",
    "sources.json",
    "nntune-manifest.json",
    "notes.txt",
)
# The first two use the same outbox but other source files. The others have the same source files.
OTHER_SUBMISSIONS = (
    "another release",
    "one other source file",
    "another outbox",
    "an earlier outbox at the same path",
    "a copied outbox at the same path",
)


def content(path):
    return os.readlink(path) if path.is_symlink() else path.read_bytes()


def pcm(path):
    return subprocess.check_output(
        ["flac", "-dcs", "--force-raw-format", "--endian=little", "--sign=signed", path]
    )


class SubmissionTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.source = self.root / "source"
        self.source.mkdir()
        self.outbox = self.root / "outbox"
        self.target = self.outbox / RELEASE
        self.release = fixture.repeated_titles(RELEASE)
        self.files = []
        for disc in (1, 2):
            path = self.source / f"{disc}.flac"
            self.files.append(path)
            subprocess.run(
                [
                    "flac",
                    "-s",
                    "--force-raw-format",
                    "--endian=little",
                    "--sign=signed",
                    "--channels=1",
                    "--bps=16",
                    "--sample-rate=8000",
                    "-o",
                    path,
                    "-",
                ],
                input=bytes([disc, 0]) * 8000,
                check=True,
            )
        self.enterContext(patch.object(fixture, "release", return_value=self.release))

    def test_release_override_cannot_assign_untagged_repeated_titles(self):
        result = pipeline.prepare(self.source, RELEASE, None)
        self.assertEqual(result["status"], "needs-review")
        self.assertIn("DISCNUMBER", result["reason"])

    def tag_source(self):
        for disc, path in enumerate(self.files, 1):
            audio = fixture.FLAC(path)
            audio["title"], audio["album"], audio["artist"] = (
                "Echo",
                "Synthetic Signals",
                "Alice",
            )
            audio["discnumber"], audio["tracknumber"] = str(disc), "1"
            audio["musicbrainz_albumid"] = RELEASE
            audio["musicbrainz_trackid"] = RECORDINGS[disc - 1]
            audio.save()
        return submission.manifest(self.source)

    def test_single_disc_needs_an_explicit_disc_number(self):
        self.release["media"].pop()
        self.files.pop().unlink()
        self.tag_source()
        audio = fixture.FLAC(self.files[0])
        del audio["discnumber"]
        audio.save()
        implicit = submission.manifest(self.source)
        self.assertEqual(implicit["tracks"][0]["disc_number"], 1)
        with self.assertRaisesRegex(pipeline.BadAlbum, "position"):
            submission.submit_local(self.source, implicit, self.outbox)
        self.assertFalse(self.outbox.exists())
        self.assertTrue(
            submission.submit_local(self.source, self.tag_source(), self.outbox)
        )

    def declare(self, **totals):
        for path in self.files:
            audio = fixture.FLAC(path)
            for tag, value in totals.items():
                audio[tag] = value
            audio.save()

    def test_declared_totals_must_agree_with_the_selected_release(self):
        self.tag_source()
        for totals, status in (
            ({"disctotal": "2", "tracktotal": "1"}, "prepared"),
            ({"disctotal": "3"}, "needs-review"),
            ({"disctotal": "2", "tracktotal": "4"}, "needs-review"),
            ({"tracktotal": "1", "tracknumber": "1/2"}, "needs-review"),
            ({"tracknumber": "1/1"}, "prepared"),
        ):
            with self.subTest(totals), tempfile.TemporaryDirectory() as tmp:
                self.declare(**totals)
                for path in self.files:
                    shutil.copy(path, tmp)
                result = pipeline.prepare(Path(tmp), RELEASE, None)
                self.assertEqual(result["status"], status, result)

    def test_missing_disc_is_rejected_even_when_a_smaller_edition_fits(self):
        self.files.pop().unlink()
        self.tag_source()
        self.declare(disctotal="2")
        reference = submission.manifest(self.source)
        with self.assertRaisesRegex(pipeline.BadAlbum, "missing"):
            submission.submit_local(self.source, reference, self.outbox)
        self.release["media"].pop()
        with self.assertRaisesRegex(pipeline.BadAlbum, "total"):
            submission.submit_local(self.source, reference, self.outbox)
        self.assertFalse(self.target.exists())
        self.assertEqual(reference, submission.manifest(self.source))

    def interrupt_after_first_track(self, reference):
        write = pipeline.write_flac

        def interrupt(item, picture):
            if item.disc == 2:
                raise KeyboardInterrupt
            write(item, picture)

        with (
            patch.object(pipeline, "write_flac", interrupt),
            self.assertRaises(KeyboardInterrupt),
        ):
            submission.submit_local(self.source, reference, self.outbox)
        self.assertFalse(self.target.exists())

    def resume_tracks(self, reference):
        self.assertTrue(submission.submit_local(self.source, reference, self.outbox))
        tracks = [fixture.FLAC(path) for path in self.target.glob("*.flac")]
        self.assertEqual(len(tracks), len(self.files))
        self.check_one_complete_submission()
        return tracks

    def test_resume_embeds_newly_available_cover_on_every_track(self):
        reference = self.tag_source()
        with patch.object(pipeline, "fetch_cover", return_value=None):
            self.interrupt_after_first_track(reference)
        expected = pipeline.fetch_cover(RELEASE).write()
        for track in self.resume_tracks(reference):
            self.assertEqual([p.write() for p in track.pictures], [expected])

    def test_resume_applies_revised_album_title_on_every_track(self):
        reference = self.tag_source()
        self.interrupt_after_first_track(reference)
        self.release["title"] = "Revised Signals"
        for track in self.resume_tracks(reference):
            self.assertEqual(track["album"], ["Revised Signals"])

    def test_resume_rejects_replaced_audio_and_delivers_the_original_once(self):
        reference = self.tag_source()
        self.interrupt_after_first_track(reference)

        def submit():
            return submission.submit_local(self.source, reference, self.outbox)

        first, second = self.files
        original = first.read_bytes()
        tags = fixture.FLAC(first).tags
        first.write_bytes(second.read_bytes())
        changed = fixture.FLAC(first)
        changed.tags.clear()
        changed.tags.extend(tags)
        changed.save()
        self.assertEqual(pcm(first), pcm(second))
        changed_reference = submission.manifest(self.source)
        with self.assertRaises(pipeline.BadAlbum):
            submit()
        with self.assertRaises(pipeline.BadAlbum):
            submission.submit_local(self.source, changed_reference, self.outbox)
        first.write_bytes(original)
        self.assertFalse(self.target.exists())

        with patch.object(pipeline, "write_flac", wraps=pipeline.write_flac) as writes:
            self.assertTrue(submit())
            self.assertEqual(writes.call_count, 1)
        self.assertFalse(submit())
        self.assertEqual(reference, submission.manifest(self.source))
        self.check_one_complete_submission()

    def add_unrelated_files(self):
        """Put files that submit_local did not make beside and inside everything it left.

        Inside, they take every file name that it uses. One replaces the first track.
        """
        pending = self.outbox / f".{RELEASE}.pending"
        pending.mkdir(parents=True, exist_ok=True)
        digest = hashlib.sha256(self.files[0].read_bytes()).hexdigest()
        inside = [
            folder / name
            for folder in self.outbox.rglob("*")
            if folder.is_dir() and not folder.is_relative_to(self.target)
            for name in WORKING_NAMES
            if name == "000.flac" or not os.path.lexists(folder / name)
            # There it stops the resume, which has its own test.
            if folder / name != pending / "sources.json"
        ]
        kept = {
            path: b"\xff unrelated " + path.name.encode()
            for path in (
                *inside,
                pending / "bonus.flac",
                pending / "sources.json.bak",
                pending / f"{digest}.flac.bak",
                pending / "nested" / "deep" / "cover.jpg",
                pending / "tmpabcdefgh" / "000.flac",
                pending / f"0123456789abcdef.{digest}.work" / "000.flac",
            )
        }
        for path, data in kept.items():
            path.parent.mkdir(parents=True, exist_ok=True)
            path.unlink(missing_ok=True)
            path.write_bytes(data)
        return kept

    def check_one_complete_submission(self, kept=None):
        kept = kept or {}
        expected = {self.outbox / ".lock", *kept}
        for path in kept:
            expected.update(p for p in path.parents if self.outbox in p.parents)
        self.assertEqual(
            {p for p in self.outbox.rglob("*") if not p.is_relative_to(self.target)},
            expected,
        )
        for path, data in kept.items():
            self.assertEqual(content(path), data)
        result = json.loads((self.target / "nntune-manifest.json").read_text())
        for disc, (source, row) in enumerate(
            zip(self.files, result["tracks"], strict=True), 1
        ):
            path = self.target / row["filename"]
            self.assertEqual(pcm(path), pcm(source))
            self.assertEqual(
                row["content_sha256"], hashlib.sha256(path.read_bytes()).hexdigest()
            )
            self.assertEqual((row["disc_number"], row["track_number"]), (disc, 1))
            self.assertEqual(row["tags"]["MUSICBRAINZ_ALBUMID"], RELEASE)
            self.assertEqual(row["tags"]["MUSICBRAINZ_TRACKID"], RECORDINGS[disc - 1])

    def start_child(self, reference, kill_before=None):
        """Submit in a child process.

        kill_before is the number of a change or the name of its audit event.
        """
        changes = {
            "os.mkdir",
            "os.symlink",
            "os.link",
            "os.rename",
            "os.remove",
            "os.rmdir",
            "shutil.copyfile",
        }
        seen = 0

        def kill(event, args):
            nonlocal seen
            writes = event == "open" and args[2] & (os.O_WRONLY | os.O_RDWR)
            if writes or event in changes:
                seen += 1
                if kill_before in (seen, event):
                    os.kill(os.getpid(), signal.SIGKILL)

        child = os.fork()
        if not child:
            try:
                sys.addaudithook(kill)
                os._exit(submission.submit_local(self.source, reference, self.outbox))
            except Exception:
                traceback.print_exc()
            finally:
                os._exit(2)
        return child

    def wait_for_child(self, child):
        """Return True on delivery, False on a replay, None if killed."""
        code = os.waitstatus_to_exitcode(os.waitpid(child, 0)[1])
        self.assertIn(code, (0, 1, -signal.SIGKILL))
        return None if code < 0 else bool(code)

    def submit_in_child(self, reference, kill_before=None):
        return self.wait_for_child(self.start_child(reference, kill_before))

    def test_a_kill_at_any_step_resumes_to_one_complete_submission(self):
        reference = self.tag_source()
        # The uninterrupted control also loads beets once for every child.
        submission.submit_local(self.source, reference, self.outbox)
        self.check_one_complete_submission()
        shutil.rmtree(self.outbox)
        step = 1
        while self.submit_in_child(reference, step) is None:
            with self.subTest(step=step):
                kept = self.add_unrelated_files()
                self.submit_in_child(reference)
                self.assertFalse(self.submit_in_child(reference))
                self.check_one_complete_submission(kept)
            shutil.rmtree(self.outbox)
            step += 1
        self.assertGreater(step, 20)
        self.assertEqual(reference, submission.manifest(self.source))

    def stop_another_submission(self, kind):
        """Stop another submission just before delivery. Return a folder with all it left."""
        source, outbox, title = (
            self.root / "other source",
            self.outbox,
            "Revised Signals",
        )
        shutil.copytree(self.source, source)
        release = RELEASE
        if kind == "another release":
            release = fixture.RELEASES[1]
            for path in source.iterdir():
                audio = fixture.FLAC(path)
                audio["musicbrainz_albumid"] = release
                audio.save()
        elif kind == "one other source file":
            audio = fixture.FLAC(source / self.files[1].name)
            audio["remark"] = kind
            audio.save()
        elif kind == "another outbox":
            outbox, title = self.root / "other outbox", self.release["title"]
        with (
            patch.multiple(self, source=source, outbox=outbox),
            patch.object(
                fixture,
                "release",
                return_value={**self.release, "id": release, "title": title},
            ),
        ):
            self.assertIsNone(
                self.submit_in_child(submission.manifest(source), "os.rename")
            )
        shutil.rmtree(source)
        left = outbox.rename(self.root / "left")
        (left / f".{release}.pending").rename(left / "pending")
        self.assertEqual(len(list(left.glob("pending/*.flac"))), len(self.files))
        self.assertEqual(len(list(left.glob("*.work/*.album/*.flac"))), len(self.files))
        return left

    def start_outbox(self, kind, left):
        """Give the outbox the lock file that this kind has."""
        self.outbox.mkdir()
        lock = self.outbox / ".lock"
        if kind == "a copied outbox at the same path":
            shutil.copy(left / ".lock", lock)
        elif kind != "another outbox":
            (left / ".lock").rename(lock)
        if kind == "an earlier outbox at the same path":
            # Only the inode is the same. A new file can get that of a deleted one.
            lock.write_bytes(b"")

    def end_outbox(self, left):
        if not (left / ".lock").exists():
            (self.outbox / ".lock").rename(left / ".lock")
        shutil.rmtree(self.outbox)

    def stop_this_submission(self, reference, stage):
        """Stop at a stage. Return True if the album was delivered."""
        if stage == "reset":
            second = self.files[1].read_bytes()
            self.files[1].unlink()
            self.assertIsNone(
                self.submit_in_child(submission.manifest(self.source), "os.symlink")
            )
            self.files[1].write_bytes(second)
        else:
            # Before the delivery, or before the first deletion after it.
            event = "os.remove" if stage == "replay" else "os.rename"
            self.assertIsNone(self.submit_in_child(reference, event))
        self.assertEqual(self.target.exists(), stage == "replay")
        return stage == "replay"

    def test_the_staged_album_of_another_submission_is_kept(self):
        reference = self.tag_source()
        # Load beets once for every child.
        submission.submit_local(self.source, reference, self.outbox)
        shutil.rmtree(self.outbox)
        for kind in OTHER_SUBMISSIONS:
            for stage in ("resume", "reset", "replay"):
                with self.subTest(kind=kind, stage=stage):
                    left = self.stop_another_submission(kind)
                    self.start_outbox(kind, left)
                    delivered = self.stop_this_submission(reference, stage)
                    (work,) = self.outbox.glob("*.work")
                    (theirs,) = left.glob("*.work")
                    (album,) = theirs.glob("*.album")
                    album = album.rename(work / album.name)
                    link = (theirs / "000.flac").rename(work / "002.flac")
                    theirs = theirs.rename(self.outbox / theirs.name)
                    paths = [link, *album.iterdir()]
                    # Dead links from this release and outbox are not worth keeping.
                    if kind != "one other source file":
                        paths += theirs.iterdir()
                    kept = {path: content(path) for path in paths}
                    self.assertEqual(self.submit_in_child(reference), not delivered)
                    self.assertFalse(self.submit_in_child(reference))
                    self.check_one_complete_submission(kept)
                shutil.rmtree(self.root / "left", ignore_errors=True)
                shutil.rmtree(self.outbox, ignore_errors=True)
        self.assertEqual(reference, submission.manifest(self.source))

    def test_the_pending_files_of_another_submission_are_kept(self):
        reference = self.tag_source()
        # Load beets once for every child.
        submission.submit_local(self.source, reference, self.outbox)
        shutil.rmtree(self.outbox)
        pending = self.outbox / f".{RELEASE}.pending"
        pinned = pending / "sources.json"
        for kind in OTHER_SUBMISSIONS:
            left = self.stop_another_submission(kind)
            theirs = (left / "pending" / "sources.json").read_bytes()
            same_sources = kind in OTHER_SUBMISSIONS[2:]
            for stage in ("first run", "resume", "reset", "replay"):
                for listing in ("ours", "theirs", "changed", "absent"):
                    if listing == "ours" and stage in ("first run", "reset"):
                        continue  # It has no list yet.
                    with self.subTest(kind=kind, stage=stage, listing=listing):
                        self.start_outbox(kind, left)
                        delivered = stage != "first run" and self.stop_this_submission(
                            reference, stage
                        )
                        pending.mkdir(parents=True, exist_ok=True)
                        kept = {}
                        for path in (left / "pending").glob("*.flac"):
                            kept[pending / path.name] = path.read_bytes()
                        if listing != "ours":
                            pinned.unlink(missing_ok=True)
                        if listing == "theirs":
                            kept[pinned] = theirs
                        elif listing == "changed":
                            digests = json.loads(theirs)[::-1]
                            kept[pinned] = json.dumps(digests).encode()
                        for path, data in kept.items():
                            path.write_bytes(data)
                        clear = listing == "ours" or (
                            listing == "theirs" and same_sources
                        )
                        if not delivered and not clear:
                            before = {p.name: content(p) for p in pending.iterdir()}
                            with self.assertRaisesRegex(pipeline.BadAlbum, "digests"):
                                submission.submit_local(
                                    self.source, reference, self.outbox
                                )
                            self.assertFalse(self.target.exists())
                            aside = pending.rename(self.root / "aside")
                            self.assertEqual(
                                {p.name: content(p) for p in aside.iterdir()}, before
                            )
                            kept = {}
                        self.assertEqual(self.submit_in_child(reference), not delivered)
                        self.assertFalse(self.submit_in_child(reference))
                        self.check_one_complete_submission(kept)
                    shutil.rmtree(self.root / "aside", ignore_errors=True)
                    self.end_outbox(left)
            shutil.rmtree(left)
        self.assertEqual(reference, submission.manifest(self.source))

    def all_files(self):
        """Describe every path of this test, so that any change to a file or a link shows."""
        files = {}
        for path in self.root.rglob("*"):
            data = content(path) if path.is_symlink() or path.is_file() else None
            status = path.lstat()
            files[path] = (data, status.st_ino, status.st_nlink, status.st_mtime_ns)
        return files

    def test_a_lock_file_from_elsewhere_is_refused_and_kept(self):
        reference = self.tag_source()
        # Load beets once for every child.
        submission.submit_local(self.source, reference, self.outbox)
        shutil.rmtree(self.outbox)
        lock, own_lock = self.outbox / ".lock", self.root / "own lock"
        notes, empty = self.root / "notes.txt", self.root / "empty.txt"
        missing = self.root / "missing.txt"
        notes.write_bytes(b"unrelated")
        empty.touch()
        contents = {path: path.read_bytes() for path in (*self.files, notes, empty)}
        locks = {
            "symbolic link to a source": lambda: lock.symlink_to(self.files[0]),
            "hard link to a source": lambda: os.link(self.files[0], lock),
            "symbolic link to notes": lambda: lock.symlink_to(notes),
            "hard link to notes": lambda: os.link(notes, lock),
            "symbolic link to an empty file": lambda: lock.symlink_to(empty),
            "hard link to an empty file": lambda: os.link(empty, lock),
            "symbolic link to nothing": lambda: lock.symlink_to(missing),
            "named pipe": lambda: os.mkfifo(lock),
            "other data": lambda: lock.write_bytes(b"\xff unrelated"),
            "an ID and other data": lambda: lock.write_bytes(b"0" * 64 + b"\n"),
        }
        for stage in ("first run", "resume", "replay"):
            for kind, add_lock in locks.items():
                with self.subTest(stage=stage, kind=kind):
                    delivered = False
                    if stage == "first run":
                        self.outbox.mkdir()
                    else:
                        delivered = self.stop_this_submission(reference, stage)
                        lock.rename(own_lock)
                    add_lock()
                    before = self.all_files()
                    with self.assertRaisesRegex(pipeline.BadAlbum, "lock file"):
                        submission.submit_local(self.source, reference, self.outbox)
                    self.assertEqual(self.all_files(), before)

                    lock.unlink()
                    if own_lock.exists():
                        own_lock.rename(lock)
                    self.assertEqual(self.submit_in_child(reference), not delivered)
                    self.assertFalse(self.submit_in_child(reference))
                    self.check_one_complete_submission()
                shutil.rmtree(self.outbox)
                own_lock.unlink(missing_ok=True)
                missing.unlink(missing_ok=True)
                for path, data in contents.items():
                    path.write_bytes(data)

    def test_an_ordinary_lock_file_stays_in_use(self):
        reference = self.tag_source()
        lock = self.outbox / ".lock"
        # The base version leaves an empty file.
        for first in (b"", b"0123456789abcdef" * 4):
            with self.subTest(first=first):
                self.outbox.mkdir()
                lock.write_bytes(first)
                inode = lock.stat().st_ino
                for delivered in (True, False):
                    self.assertEqual(
                        submission.submit_local(self.source, reference, self.outbox),
                        delivered,
                    )
                    first = first or lock.read_bytes()
                    self.assertRegex(first, rb"\A[0-9a-f]{64}\Z")
                    self.assertEqual(lock.read_bytes(), first)
                    self.assertEqual(lock.stat().st_ino, inode)
                self.check_one_complete_submission()
            shutil.rmtree(self.outbox)

    def test_calls_at_the_same_time_make_one_delivery(self):
        reference = self.tag_source()
        # Load beets once for every child.
        submission.submit_local(self.source, reference, self.outbox)
        shutil.rmtree(self.outbox)
        children = [self.start_child(reference) for _ in range(3)]
        results = [self.wait_for_child(child) for child in children]
        self.assertEqual(sorted(results), [False, False, True])
        self.check_one_complete_submission()

    def test_the_pending_files_of_an_earlier_version_are_kept(self):
        reference = self.tag_source()
        self.interrupt_after_first_track(reference)
        pending = self.outbox / f".{RELEASE}.pending"
        (track,) = pending.glob("*.flac")
        source, metadata, prepared, _ = track.name.split(".")
        # An earlier version must be able to read both after a rollback.
        digests = [row["content_sha256"] for row in reference["tracks"]]
        self.assertEqual(json.loads((pending / "sources.json").read_text()), digests)
        self.assertRegex(metadata, "^[0-9a-f]{64}$")
        self.assertEqual(prepared, hashlib.sha256(track.read_bytes()).hexdigest())
        kept = {
            pending / f"{source}.{'0' * 64}.{prepared}.flac": track.read_bytes(),
            pending / f"{source}.{prepared}.flac": track.read_bytes(),
            pending / "sources.json": json.dumps(digests).encode(),
        }
        for path, data in kept.items():
            path.write_bytes(data)
        self.assertTrue(submission.submit_local(self.source, reference, self.outbox))
        self.assertFalse(submission.submit_local(self.source, reference, self.outbox))
        self.check_one_complete_submission(kept)

    def test_a_refused_album_can_be_submitted_after_its_missing_disc_is_added(self):
        reference = self.tag_source()
        second = self.files[1].read_bytes()
        self.files[1].unlink()
        with self.assertRaisesRegex(pipeline.BadAlbum, "missing"):
            submission.submit_local(
                self.source, submission.manifest(self.source), self.outbox
            )
        self.assertEqual([path.name for path in self.outbox.iterdir()], [".lock"])
        kept = self.add_unrelated_files()
        self.files[1].write_bytes(second)
        self.assertTrue(submission.submit_local(self.source, reference, self.outbox))
        self.check_one_complete_submission(kept)

    def test_prepared_tracks_are_refused_without_their_source_list(self):
        reference = self.tag_source()
        self.interrupt_after_first_track(reference)
        pinned = self.outbox / f".{RELEASE}.pending" / "sources.json"
        sources = pinned.read_bytes()
        pinned.unlink()
        with self.assertRaises(pipeline.BadAlbum):
            submission.submit_local(self.source, reference, self.outbox)
        pinned.write_bytes(sources)
        self.assertTrue(submission.submit_local(self.source, reference, self.outbox))
        self.check_one_complete_submission()

    def test_a_file_under_a_submission_name_is_kept_when_its_content_differs(self):
        reference = self.tag_source()
        pending = self.outbox / f".{RELEASE}.pending"
        pending.mkdir(parents=True)
        pinned = pending / "sources.json"
        pinned.write_bytes(b"unrelated")
        with self.assertRaises(pipeline.BadAlbum):
            submission.submit_local(self.source, reference, self.outbox)
        self.assertFalse(self.target.exists())
        self.assertEqual(pinned.read_bytes(), b"unrelated")

        pinned.unlink()
        self.interrupt_after_first_track(reference)
        (checkpoint,) = pending.glob("*.flac")
        prepared = checkpoint.read_bytes()
        # The right audio with other tags.
        other_tags = self.files[0].read_bytes()
        checkpoint.write_bytes(other_tags)
        with self.assertRaisesRegex(pipeline.BadAlbum, "[Dd]amaged"):
            submission.submit_local(self.source, reference, self.outbox)
        self.assertFalse(self.target.exists())
        self.assertEqual(checkpoint.read_bytes(), other_tags)

        checkpoint.write_bytes(prepared)
        self.assertTrue(submission.submit_local(self.source, reference, self.outbox))
        pending.mkdir()
        kept = {pinned: b"unrelated", checkpoint: other_tags}
        for path, data in kept.items():
            path.write_bytes(data)
        self.assertFalse(submission.submit_local(self.source, reference, self.outbox))
        self.check_one_complete_submission(kept)


if __name__ == "__main__":
    unittest.main()
