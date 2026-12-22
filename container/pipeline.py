import json
import logging
import os
import sys
from collections import Counter
from functools import partial
from io import BytesIO
from pathlib import Path
from urllib.parse import urljoin, urlsplit

import requests
from beets import config, plugins
from beets.autotag.match import Recommendation, tag_album
from beets.autotag.source import Source
from beets.library import Item, Library
from mutagen.flac import FLAC, Picture
from PIL import Image, UnidentifiedImageError

from validate_flac import (
    MAX_TAG_PREFIX_BYTES,
    UUID_RE,
    audio_sha256,
    normalize_fields,
    parse_position,
    read_flac_metadata,
    validate_album_directory,
    verify_flac_audio,
)


class BadAlbum(Exception):
    pass


def describe(match):
    info = match.info
    return {
        "id": info.album_id,
        "title": (info.album or "")[:300],
        "artist": (info.artist or "")[:300],
        "edition": ", ".join(
            str(x)[:100]
            for x in (
                info.year,
                info.country,
                info.media,
                info.albumdisambig,
                info.catalognum,
            )
            if x
        ),
        "tracks": len(info.tracks),
    }


def find_matches(items, release_id, key):
    config["plugins"] = (
        ["musicbrainz", "chroma"] if key and not release_id else ["musicbrainz"]
    )
    config["per_disc_numbering"] = True
    config["artist_credit"] = True
    config["match"]["strong_rec_thresh"] = 0.10
    config["match"]["rec_gap_thresh"] = 0.05
    plugins.load_plugins()

    if key and not release_id:
        from beetsplug import chroma

        # Pinned beets uses the plugin's app key for lookups and its config key for submissions.
        chroma.API_KEY = key
        chroma.acoustid.set_base_url("https://api.acoustid.org/v2/")
        chroma.acoustid.fingerprint_file = partial(
            chroma.acoustid.fingerprint_file, force_fpcalc=True
        )
        for item in items:
            chroma.acoustid_match(logging.getLogger("beets"), item.path)

    source = Source.from_items(items)
    return tag_album(source, search_ids=[release_id] if release_id else [])


def review_reason(proposal, release_id, source_tags):
    if not proposal.candidates:
        if release_id:
            return f"MusicBrainz did not return a release for {release_id}."
        return "Beets found no MusicBrainz release for these tracks."
    first = proposal.candidates[0]
    if release_id and first.info.album_id != release_id:
        return "MusicBrainz returned a different release ID. Choose the exact edition and retry."
    if first.extra_items or first.extra_tracks:
        return (
            f"Beets could not map the complete album: {len(first.extra_items)} uploaded "
            f"track(s) unmatched and {len(first.extra_tracks)} release track(s) missing."
        )
    if not release_id:
        if len(proposal.candidates) > 1:
            gap = proposal.candidates[1].distance - first.distance
            if gap < config["match"]["rec_gap_thresh"].as_number():
                return "Beets found multiple releases with similar match scores."
        if proposal.recommendation != Recommendation.strong:
            return f"Beets rated the best release match {proposal.recommendation.name}, below the required strong match."

    if not UUID_RE.fullmatch(first.info.album_id or ""):
        raise BadAlbum("Beets did not resolve a valid MusicBrainz release ID.")
    titles = Counter(track.name.strip().casefold() for track in first.info.tracks)
    for item, track in first.mapping.items():
        if not UUID_RE.fullmatch(track.track_id or ""):
            raise BadAlbum("Beets did not resolve a valid MusicBrainz recording ID.")
        tags = source_tags[Path(os.fsdecode(item.path))]
        if titles[track.name.strip().casefold()] > 1 and (
            "TRACKNUMBER" not in tags
            or (first.info.mediums != 1 and "DISCNUMBER" not in tags)
        ):
            return "This release has repeated titles. Check DISCNUMBER and TRACKNUMBER on copies of the files, then select those copies. A release ID alone cannot place these tracks."
        expected = {
            "DISCNUMBER": track.medium,
            "TRACKNUMBER": track.medium_index,
            "MUSICBRAINZ_ALBUMID": first.info.album_id.lower(),
            "MUSICBRAINZ_TRACKID": track.track_id.lower(),
        }
        if any(tags[key] != expected[key] for key in tags.keys() & expected.keys()):
            return "The match conflicts with the original disc, track or MusicBrainz IDs. Check the edition and source tags before retrying."
        if any(
            declared and declared != total
            for declared, total in (
                (item.disctotal, first.info.mediums),
                (tags.get("DISCTOTAL"), first.info.mediums),
                (item.tracktotal, track.medium_total),
                (tags.get("TRACKTOTAL"), track.medium_total),
            )
        ):
            return "The source tags declare a different total of discs or tracks than this release has. Add the missing files or choose the matching edition."
    return None


def fetch_cover(release_id):
    url = f"https://coverartarchive.org/release/{release_id}/front-500"
    try:
        for _ in range(4):
            with requests.get(
                url, stream=True, timeout=(5, 10), allow_redirects=False
            ) as response:
                if response.is_redirect:
                    url = urljoin(url, response.headers["Location"])
                    target = urlsplit(url)
                    if (
                        target.scheme != "https"
                        or not target.hostname
                        or not (
                            target.hostname in {"coverartarchive.org", "archive.org"}
                            or target.hostname.endswith(".archive.org")
                        )
                    ):
                        return None
                    continue
                response.raise_for_status()
                data = BytesIO()
                for chunk in response.iter_content(64 * 1024):
                    if data.tell() + len(chunk) >= MAX_TAG_PREFIX_BYTES:
                        return None
                    data.write(chunk)
                with Image.open(data, formats=("JPEG", "PNG")) as image:
                    width, height = image.size
                    if max(width, height) > 1000:
                        return None
                    mime = Image.MIME[image.format]
                    image.verify()
                picture = Picture()
                picture.type, picture.mime = 3, mime
                picture.width, picture.height, picture.data = (
                    width,
                    height,
                    data.getvalue(),
                )
                return picture
    except (
        requests.RequestException,
        UnidentifiedImageError,
        Image.DecompressionBombError,
        OSError,
        SyntaxError,
        ValueError,
    ):
        return None
    return None


def write_flac(item, picture):
    item.write()
    audio = FLAC(os.fsdecode(item.path))
    # MediaFile writes the credit lists as ARTISTS / ALBUMARTISTS. NNTune also
    # reads the individual ARTIST / ALBUMARTIST frames and all artist MBIDs.
    for tag, values in (
        ("ARTIST", item.artists or [item.artist]),
        ("ALBUMARTIST", item.albumartists or [item.albumartist]),
        ("MUSICBRAINZ_ARTISTID", item.mb_artistids or [item.mb_artistid]),
        (
            "MUSICBRAINZ_ALBUMARTISTID",
            item.mb_albumartistids or [item.mb_albumartistid],
        ),
    ):
        audio[tag] = list(dict.fromkeys(value for value in values if value))
    audio.clear_pictures()
    for tag in ("metadata_block_picture", "coverart", "coverartmime"):
        audio.pop(tag, None)
    if picture:
        audio.add_picture(picture)
    audio.save(padding=lambda _: 0)


def prepare(path, release_id, acoustid_key, *, write_track=write_flac, database=None):
    path = path.resolve()
    files = sorted(path.glob("*.flac"))
    if not files:
        raise BadAlbum("The album has no uploaded FLAC tracks.")
    source_tags = {}
    for track, file in enumerate(files, 1):
        if verify_flac_audio(file):
            raise BadAlbum(f"Track {track} failed flac -t integrity verification.")
        try:
            _, raw = read_flac_metadata(file, require_comments=False)
        except ValueError as exc:
            raise BadAlbum(f"Track {track}: {exc}") from None
        fields, errors = normalize_fields(raw)
        if errors:
            raise BadAlbum(f"Track {track}: {errors[0]}.")
        tags = {key: values[0] for key, values in fields.items()}
        for key, total in (("DISCNUMBER", "DISCTOTAL"), ("TRACKNUMBER", "TRACKTOTAL")):
            if key in tags:
                declared = tags[key].partition("/")[2]
                tags[key] = parse_position(tags[key])
                if tags[key] and declared:
                    tags[total] = int(declared)
        source_tags[file] = tags

    items = [Item.from_path(file) for file in files]
    proposal = find_matches(items, release_id, acoustid_key)
    reason = review_reason(proposal, release_id, source_tags)
    if reason:
        return {
            "status": "needs-review",
            "reason": reason,
            "candidates": [
                describe(match)
                for match in proposal.candidates
                if UUID_RE.fullmatch(match.info.album_id or "")
            ],
        }

    match = proposal.candidates[0]
    expected = {}
    for item, track in match.mapping.items():
        file = Path(os.fsdecode(item.path))
        expected[file] = (
            match.info.album_id.lower(),
            track.medium,
            track.medium_index,
            track.track_id.lower(),
            audio_sha256(file),
        )
    match.apply_metadata()
    library = Library(database or str(path / "beets.db"))
    album = library.add_album(items)
    match.apply_album_metadata(album)
    album.store()
    picture = fetch_cover(match.info.album_id)
    for item in items:
        write_track(item, picture)

    reports, errors = validate_album_directory(
        path, fix_multivalue=True, skip_audio_test=True
    )
    errors.extend(
        f"Track {int(report.path.stem) + 1}: {error}"
        for report in reports
        for error in report.errors
    )
    if errors:
        raise BadAlbum(f"Prepared tags failed validation: {errors[0]}")
    if len(reports) != len(files) or len(expected) != len(files):
        raise BadAlbum("Prepared album is incomplete.")
    for report in reports:
        actual = (
            report.clean_fields.get("MUSICBRAINZ_ALBUMID"),
            report.disc_no,
            report.track_no,
            report.clean_fields.get("MUSICBRAINZ_TRACKID"),
            audio_sha256(report.path),
        )
        if actual != expected.get(report.path):
            raise BadAlbum(
                "Prepared audio or tags do not match the selected release and source track."
            )
    return {
        "status": "prepared",
        "mode": "prep-only",
        "trackCount": len(reports),
        "release": describe(match),
        "coverEmbedded": picture is not None,
    }


def main():
    path = Path(sys.argv[1])
    release = sys.argv[2] if len(sys.argv) > 2 else None
    acoustid_key = os.environ.pop("ACOUSTID_API_KEY", None)
    try:
        result = prepare(path, release, acoustid_key)
    except BadAlbum as exc:
        result = {"status": "failed", "reason": str(exc)}
    except requests.RequestException:
        result = {
            "status": "needs-review",
            "reason": "MusicBrainz lookup failed. Retry with a release ID.",
            "candidates": [],
        }
    (path / "result.json").write_text(json.dumps(result), encoding="utf-8")


if __name__ == "__main__":
    main()
