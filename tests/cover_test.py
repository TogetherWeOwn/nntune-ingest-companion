import importlib
import sys
import unittest
from io import BytesIO
from unittest import mock

from PIL import Image

sys.path.insert(0, "/app")
pipeline = importlib.import_module("pipeline")
RELEASE = "11111111-aaaa-4444-8888-555555555555"


def image(size, kind="JPEG"):
    data = BytesIO()
    Image.new("RGB", size).save(data, kind)
    return data.getvalue()


class Response:
    def __init__(self, body=b"", location=None):
        self.body = body
        self.is_redirect = location is not None
        self.headers = {"Location": location}

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def raise_for_status(self):
        pass

    def iter_content(self, size):
        for start in range(0, len(self.body), size):
            yield self.body[start : start + size]


class CoverTests(unittest.TestCase):
    def fetch(self, *responses):
        with mock.patch.object(pipeline.requests, "get", side_effect=responses) as get:
            return pipeline.fetch_cover(RELEASE), get

    def test_accepts_a_small_jpeg_or_png_from_the_archive(self):
        cover, _ = self.fetch(
            Response(location="https://ia800.us.archive.org/0/front.jpg"),
            Response(image((500, 500))),
        )
        self.assertEqual(
            (cover.mime, cover.width, cover.height), ("image/jpeg", 500, 500)
        )
        cover, _ = self.fetch(Response(image((300, 200), "PNG")))
        self.assertEqual(cover.mime, "image/png")

    def test_refuses_redirects_away_from_the_archive_over_https(self):
        for location in (
            "https://archive.org.example/front.jpg",
            "http://archive.org/front.jpg",
        ):
            cover, get = self.fetch(
                Response(location=location), Response(image((500, 500)))
            )
            self.assertIsNone(cover, location)
            self.assertEqual(get.call_count, 1)

    def test_refuses_oversized_bodies_large_images_and_other_formats(self):
        for body in (
            image((500, 500)) + bytes(pipeline.MAX_TAG_PREFIX_BYTES),
            image((1001, 10)),
            image((10, 10), "GIF"),
        ):
            cover, _ = self.fetch(Response(body))
            self.assertIsNone(cover)


if __name__ == "__main__":
    unittest.main()
