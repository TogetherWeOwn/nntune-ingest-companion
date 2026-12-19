import io
import json
from copy import deepcopy
from urllib.parse import parse_qs, urlsplit

import requests
from mutagen.flac import FLAC
from PIL import Image

RELEASES = [
    "12345678-aaaa-4444-8888-123456789012",
    "87654321-bbbb-4444-8888-123456789012",
]
RECORDING = "12345678-cccc-4444-8888-123456789012"
REPEATED = "12345678-ffff-4444-8888-123456789012"
REPEATED_RECORDINGS = [RECORDING, "12345678-cccc-4444-8888-123456789013"]
CREDITS = [
    {
        "name": name,
        "joinphrase": join,
        "artist": {"id": identifier, "name": name, "sort-name": name},
    }
    for name, join, identifier in (
        ("Alice", " & ", "abcdabcd-aaaa-4444-8888-123456789012"),
        ("Bob", "", "abcdabcd-bbbb-4444-8888-123456789012"),
    )
]


def release(release_id):
    return {
        "id": release_id,
        "title": "Synthetic Signals",
        "artist-credit": CREDITS,
        "country": "US",
        "date": "2026-01-01",
        "asin": None,
        "status": "Official",
        "disambiguation": "First edition"
        if release_id == RELEASES[0]
        else "Second edition",
        "text-representation": {"script": "Latn", "language": "eng"},
        "label-info": [],
        "release-group": {
            "id": "12345678-dddd-4444-8888-123456789012",
            "title": "Synthetic Signals",
            "primary-type": "Album",
            "secondary-types": [],
            "disambiguation": "",
            "first-release-date": "2026-01-01",
        },
        "media": [
            {
                "position": 1,
                "track-count": 1,
                "title": "",
                "format": "Digital Media",
                "tracks": [
                    {
                        "id": "12345678-eeee-4444-8888-123456789012",
                        "position": 1,
                        "number": "1",
                        "title": "Noise Study",
                        "length": 132000,
                        "artist-credit": CREDITS,
                        "recording": {
                            "id": RECORDING,
                            "title": "Noise Study",
                            "length": 132000,
                            "disambiguation": "",
                            "aliases": [],
                            "artist-credit": CREDITS,
                            "video": False,
                        },
                    }
                ],
            }
        ],
    }


def repeated_titles(release_id):
    """Return a two-disc edition with a different recording of one title on each disc."""
    result = release(release_id)
    media = result["media"]
    media.append(deepcopy(media[0]))
    for disc, medium in enumerate(media, 1):
        medium["position"] = disc
        track = medium["tracks"][0]
        recording = track["recording"]
        track["title"] = recording["title"] = "Echo"
        track["length"] = recording["length"] = 1000
        track["id"] = track["id"][:-1] + str(disc)
        recording["id"] = REPEATED_RECORDINGS[disc - 1]
    return result


def adapter_send(_adapter, request, **_kwargs):
    url = urlsplit(request.url)
    response = requests.Response()
    response.request, response.url = request, request.url
    response.status_code = 200
    assert url.scheme == "https", request.url
    if url.netloc == "api.acoustid.org" and url.path == "/v2/lookup":
        params = parse_qs(request.body)
        assert (
            params["client"] == ["fixture-app"] and len(params["fingerprint"][0]) > 10
        )
        print("Synthetic fpcalc fingerprint reached the AcoustID lookup.", flush=True)
        body = {
            "status": "ok",
            "results": [
                {
                    "id": "fixture-result",
                    "score": 1.0,
                    "recordings": [
                        {
                            "id": RECORDING,
                            "releases": [{"id": identifier} for identifier in RELEASES],
                        }
                    ],
                }
            ],
        }
    elif url.netloc == "musicbrainz.org" and url.path == "/ws/2/release":
        body = {"releases": [{"id": identifier} for identifier in RELEASES]}
    elif url.netloc == "musicbrainz.org" and url.path.startswith("/ws/2/release/"):
        identifier = url.path.rsplit("/", 1)[1]
        if identifier in RELEASES:
            body = release(identifier)
        elif identifier == REPEATED:
            body = repeated_titles(identifier)
        else:
            response.status_code, body = 404, {}
    elif url.netloc == "coverartarchive.org" and url.path.endswith("/front-500"):
        image = io.BytesIO()
        Image.new("RGB", (50, 60), "#17736c").save(image, "PNG")
        response.raw = io.BytesIO(image.getvalue())
        return response
    else:
        raise AssertionError(f"Unexpected fixture request: {request.url}")
    response.raw = io.BytesIO(json.dumps(body).encode())
    return response


requests.adapters.HTTPAdapter.send = adapter_send


save_flac = FLAC.save


def check_prepared_flac(audio, *args, **kwargs):
    save_flac(audio, *args, **kwargs)
    if audio.pictures:
        saved = FLAC(audio.filename)
        names = [credit["name"] for credit in CREDITS]
        ids = [credit["artist"]["id"] for credit in CREDITS]
        assert saved["ARTIST"] == saved["ALBUMARTIST"] == names
        assert (
            saved["MUSICBRAINZ_ARTISTID"] == saved["MUSICBRAINZ_ALBUMARTISTID"] == ids
        )
        assert len(saved.pictures) == 1 and (
            saved.pictures[0].width,
            saved.pictures[0].height,
        ) == (50, 60)
        print("Prepared FLAC retained artist frames, MBIDs and cover art.", flush=True)
        position = [
            saved[tag][0]
            for tag in (
                "MUSICBRAINZ_ALBUMID",
                "DISCNUMBER",
                "TRACKNUMBER",
                "MUSICBRAINZ_TRACKID",
            )
        ]
        print("Prepared", *position, f"{saved.info.md5_signature:032x}", flush=True)


FLAC.save = check_prepared_flac
