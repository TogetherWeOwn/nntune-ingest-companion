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
        release = fixture.release(RELEASE)
        media = release["media"]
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
        self.enterContext(patch.object(fixture, "release", return_value=release))

    def test_release_override_cannot_assign_untagged_repeated_titles(self):
        result = pipeline.prepare(self.source, RELEASE, None)
        self.assertEqual(result["status"], "needs-review")
        self.assertIn("DISCNUMBER", result["reason"])

    def test_resume_rejects_replaced_audio_and_delivers_the_original_once(self):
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
        reference = submission.manifest(self.source)

        def submit():
            return submission.submit_local(self.source, reference, self.outbox)

        write = pipeline.write_flac

        def interrupt(item, picture):
            if item.disc == 2:
                raise KeyboardInterrupt
            write(item, picture)

        with (
            patch.object(pipeline, "write_flac", interrupt),
            self.assertRaises(KeyboardInterrupt),
        ):
            submit()
        self.assertFalse(self.target.exists())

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

        with patch.object(pipeline, "write_flac", wraps=write) as writes:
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
