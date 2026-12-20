import hashlib
import json
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, "/app")
import provider_fixture as fixture
import pipeline
import submission

RELEASE = fixture.RELEASES[0]
RECORDINGS = fixture.REPEATED_RECORDINGS


def pcm(path):
    return subprocess.check_output(
        ["flac", "-dcs", "--force-raw-format", "--endian=little", "--sign=signed", path]
    )


class SubmissionTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        self.source = root / "source"
        self.source.mkdir()
        self.outbox = root / "outbox"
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


if __name__ == "__main__":
    unittest.main()
