"""Rank 156 tag semantics exercised against synthetic FLAC files."""

import importlib.util
import subprocess
import sys
import tempfile
import unittest
import wave
from pathlib import Path

validator = Path(__file__).resolve().parents[1] / "kit" / "nntune-validate-flac.py"
spec = importlib.util.spec_from_file_location("validate_flac", validator)
flac = sys.modules[spec.name] = importlib.util.module_from_spec(spec)
spec.loader.exec_module(flac)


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
        fields = ["ALBUM=Test", "TITLE=Track", "ARTIST=Alice", f"TRACKNUMBER={track}", *tags]
        if disc is not None:
            fields.append(f"DISCNUMBER={disc}")
        subprocess.run(["metaflac", *(f"--set-tag={field}" for field in fields), path], check=True)
        return path

    def test_preserves_distinct_artist_frames_and_deduplicates_identical_frames(self):
        mb_one = "11111111-aaaa-4444-8888-555555555555"
        mb_two = "22222222-aaaa-4444-8888-555555555555"
        path = self.audio(
            "one.flac", "ARTIST=Alice", "artist=Bob", "ALBUMARTIST=Alice",
            "ALBUMARTIST=Bob", "ALBUMARTIST=Alice",
            f"MUSICBRAINZ_ARTISTID={mb_one}", f"MUSICBRAINZ_ARTISTID={mb_one.upper()}",
            f"MUSICBRAINZ_ARTISTID={mb_two}", f"MUSICBRAINZ_ALBUMARTISTID={mb_one}",
            f"MUSICBRAINZ_ALBUMARTISTID={mb_two}", "TITLE= Track ", "TRACKNUMBER=1",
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
        self.assertEqual(manifest["tracks"][0]["multi_value_tags"], report.multi_value_fields)

    def test_singular_conflict_cannot_be_repaired(self):
        path = self.audio("one.flac", "TITLE=Other title", "title=Track", "DISCNUMBER=2", disc="1")
        report = flac.validate_track(path, fix_multivalue=True, skip_audio_test=False)
        self.assertIn("Conflicting values for singular tag 'TITLE'", report.errors)
        self.assertIn("Conflicting values for singular tag 'DISCNUMBER'", report.errors)
        self.assertEqual(report.raw_fields["TITLE"], ["Track", "Other title", "Track"])

    def test_disc_and_track_sequences_must_be_contiguous(self):
        self.audio("one.flac", track="1/2", disc="1/2")
        self.audio("two.flac", track="2/2", disc="1/2")
        third = self.audio("three.flac", track="1", disc="2/2")
        _, errors = flac.validate_album_directory(self.path, False, False)
        self.assertFalse(errors)
        subprocess.run(["metaflac", "--remove-tag=DISCNUMBER", "--set-tag=DISCNUMBER=3", third], check=True)
        _, errors = flac.validate_album_directory(self.path, False, False)
        self.assertTrue(any("Disc numbers must be contiguous" in error for error in errors))
        subprocess.run(["metaflac", "--remove-tag=TRACKNUMBER", "--set-tag=TRACKNUMBER=5", third], check=True)
        _, errors = flac.validate_album_directory(self.path, False, False)
        self.assertTrue(any("Disc 3 track numbers must be contiguous" in error for error in errors))
        subprocess.run(["metaflac", "--remove-tag=DISCNUMBER", third], check=True)
        _, errors = flac.validate_album_directory(self.path, False, False)
        self.assertTrue(any("Inconsistent DISCNUMBER" in error for error in errors))

    def test_position_accepts_ascii_signed_32_bit_range_only(self):
        self.assertEqual(flac.parse_position("1/2147483647"), 1)
        for value in ("0", "2147483648", "1/2147483648", "²", "１", "2/1", "1/2/3"):
            self.assertIsNone(flac.parse_position(value))


if __name__ == "__main__":
    unittest.main()
