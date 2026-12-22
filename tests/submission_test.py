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

    def submit_in_child(self, reference, kill_before=None):
        """Return True on delivery, False on a replay, None if killed.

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
        code = os.waitstatus_to_exitcode(os.waitpid(child, 0)[1])
        self.assertIn(code, (0, 1, -signal.SIGKILL))
        return None if code < 0 else bool(code)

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

    def stage_another_submission(self, kind):
        """Stop another submission just before delivery. Return its staged album and a link."""
        source, outbox = self.root / "other source", self.outbox
        shutil.copytree(self.source, source)
        release = self.release
        if kind == "another release":
            release = {**self.release, "id": fixture.RELEASES[1]}
        elif kind == "another outbox":
            outbox = self.root / "other outbox"
        if kind != "another outbox":
            for path in source.iterdir():
                audio = fixture.FLAC(path)
                audio["musicbrainz_albumid"] = release["id"]
                audio["remark"] = kind
                audio.save()
        with (
            patch.multiple(self, source=source, outbox=outbox),
            patch.object(fixture, "release", return_value=release),
        ):
            reference = submission.manifest(source)
            self.assertIsNone(self.submit_in_child(reference, "os.rename"))
        (album,) = outbox.glob(f".{release['id']}.*.work/*.album")
        self.assertEqual(len(list(album.iterdir())), len(self.files) + 1)
        aside = self.root / "aside"
        aside.mkdir()
        link = (album.parent / "000.flac").rename(aside / "002.flac")
        album = album.rename(aside / album.name)
        shutil.rmtree(source)
        shutil.rmtree(outbox)
        return album, link

    def test_the_staged_album_of_another_submission_is_kept(self):
        reference = self.tag_source()
        # Load beets once for every child.
        submission.submit_local(self.source, reference, self.outbox)
        shutil.rmtree(self.outbox)
        second = self.files[1].read_bytes()
        self.files[1].unlink()
        incomplete = submission.manifest(self.source)
        self.files[1].write_bytes(second)
        for kind in ("another release", "another source", "another outbox"):
            for stage, event in (
                ("resume", "os.rename"),
                ("reset", "os.symlink"),
                ("replay", "os.remove"),
            ):
                with self.subTest(kind=kind, stage=stage):
                    others = self.stage_another_submission(kind)
                    if stage == "reset":
                        self.files[1].unlink()
                        self.assertIsNone(self.submit_in_child(incomplete, event))
                    else:
                        self.assertIsNone(self.submit_in_child(reference, event))
                    self.assertEqual(self.target.exists(), stage == "replay")
                    (work,) = self.outbox.glob("*.work")
                    kept = {}
                    for path in others:
                        path = path.rename(work / path.name)
                        files = path.iterdir() if path.is_dir() else [path]
                        kept.update((file, content(file)) for file in files)
                    if stage == "reset":
                        with self.assertRaisesRegex(pipeline.BadAlbum, "missing"):
                            submission.submit_local(
                                self.source, incomplete, self.outbox
                            )
                        self.files[1].write_bytes(second)
                    self.assertEqual(self.submit_in_child(reference), stage != "replay")
                    self.assertFalse(self.submit_in_child(reference))
                    self.check_one_complete_submission(kept)
                shutil.rmtree(self.root / "aside", ignore_errors=True)
                shutil.rmtree(self.outbox, ignore_errors=True)
                self.files[1].write_bytes(second)
        self.assertEqual(reference, submission.manifest(self.source))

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
        checkpoint.unlink()
        digest = reference["tracks"][0]["content_sha256"]
        own_digest = hashlib.sha256(b"unrelated").hexdigest()
        changed = {
            # The right audio with other tags, then a digest that matches other content.
            checkpoint: self.files[0].read_bytes(),
            pending / f"{digest}.{'0' * 64}.{own_digest}.flac": b"unrelated",
        }
        for path, data in changed.items():
            path.write_bytes(data)
            with self.assertRaises(pipeline.BadAlbum):
                submission.submit_local(self.source, reference, self.outbox)
            self.assertFalse(self.target.exists())
            self.assertEqual(path.read_bytes(), data)
            path.unlink()

        self.assertTrue(submission.submit_local(self.source, reference, self.outbox))
        pending.mkdir()
        kept = {pinned: b"unrelated", **changed}
        for path, data in kept.items():
            path.write_bytes(data)
        self.assertFalse(submission.submit_local(self.source, reference, self.outbox))
        self.check_one_complete_submission(kept)


if __name__ == "__main__":
    unittest.main()
