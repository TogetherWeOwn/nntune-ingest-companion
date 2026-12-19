import hashlib
import json
import subprocess
import sys
import tempfile
import unittest
from copy import deepcopy
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, "/app")
import provider_fixture as fixture
import pipeline
import submission

RELEASE = fixture.RELEASES[0]
RECORDINGS = [fixture.RECORDING, "12345678-cccc-4444-8888-123456789013"]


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
        self.release = fixture.release(RELEASE)
        media = self.release["media"]
        media.append(deepcopy(media[0]))
        self.files = []
        for disc, medium in enumerate(media, 1):
            medium["position"] = disc
            track = medium["tracks"][0]
            recording = track["recording"]
            track["title"] = recording["title"] = "Echo"
            track["length"] = recording["length"] = 1000
            track["id"] = track["id"][:-1] + str(disc)
            recording["id"] = RECORDINGS[disc - 1]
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
