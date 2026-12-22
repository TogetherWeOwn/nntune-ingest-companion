import fcntl
import hashlib
import json
import os
import re
import shutil
from pathlib import Path
from tempfile import TemporaryDirectory

import pipeline
from pipeline import BadAlbum
from validate_flac import (
    audio_sha256,
    build_manifest,
    compute_sha256_and_size,
    validate_album_directory,
)


def manifest(folder):
    reports, errors = validate_album_directory(folder, False, False)
    for report in reports:
        if report.errors:
            raise BadAlbum(report.errors[0])
    if errors:
        raise BadAlbum(errors[0])
    return build_manifest(folder, reports)


def check_source(source, reference):
    actual = manifest(source)
    if actual != {**reference, "album_dir": str(source)}:
        raise BadAlbum("Source files differ from the approved manifest.")
    release = actual["musicbrainz_albumid"]
    for row in actual["tracks"]:
        tags = row["tags"]
        if (
            not release
            or tags.get("MUSICBRAINZ_ALBUMID") != release
            or not tags.get("MUSICBRAINZ_TRACKID")
            or "DISCNUMBER" not in tags
        ):
            raise BadAlbum(
                "Every source track needs an edition, recording and position."
            )
    return release


def check_output(source, reference, folder):
    result = manifest(folder)
    if result["track_count"] != reference["track_count"]:
        raise BadAlbum("Incomplete submission.")
    for original, prepared in zip(reference["tracks"], result["tracks"], strict=True):
        if (
            original["disc_number"] != prepared["disc_number"]
            or original["track_number"] != prepared["track_number"]
            or any(
                original["tags"][key] != prepared["tags"].get(key)
                for key in ("MUSICBRAINZ_ALBUMID", "MUSICBRAINZ_TRACKID")
            )
            or audio_sha256(source / original["filename"])
            != audio_sha256(folder / prepared["filename"])
        ):
            raise BadAlbum("Submission does not match the source at every position.")
    return result


def resume_track(item, picture, pending, inputs):
    path = Path(os.fsdecode(item.path))
    digest = inputs[int(path.stem)]
    # Match the fields beets writes, excluding scratch paths and timestamps.
    tags = {k: v for k, v in dict(item).items() if k in item._media_fields}
    metadata = hashlib.sha256(json.dumps(tags, sort_keys=True).encode())
    if picture:
        metadata.update(picture.write())
    key = f"{digest}.{metadata.hexdigest()}"
    partial = path.with_suffix(".part")
    cached = list(pending.glob(f"{digest}.*.flac"))
    if cached:
        if len(cached) != 1 or cached[0].is_symlink():
            raise BadAlbum("Invalid preparation checkpoint.")
        saved_key, _, prepared = cached[0].stem.rpartition(".")
        # Older checkpoints have only the source and prepared digests.
        if saved_key != digest and not re.fullmatch(
            r"[0-9a-f]{64}", saved_key.removeprefix(f"{digest}.")
        ):
            raise BadAlbum("Invalid preparation checkpoint.")
        shutil.copyfile(cached[0], partial)
        if compute_sha256_and_size(partial)[0] != prepared:
            raise BadAlbum("Damaged preparation checkpoint.")
        if saved_key == key:
            partial.replace(path)
            return
        cached[0].unlink()
    pipeline.write_flac(item, picture)
    prepared = compute_sha256_and_size(path)[0]
    shutil.copyfile(path, partial)
    partial.rename(pending / f"{key}.{prepared}.flac")


def submit_local(source, reference, outbox):
    """Prepare copies against a trusted kit manifest. Return True only on first delivery."""
    source, outbox = source.resolve(), outbox.resolve()
    if outbox.is_relative_to(source) or source.is_relative_to(outbox):
        raise BadAlbum("Keep the outbox separate from the source.")
    release = check_source(source, reference)
    inputs = [row["content_sha256"] for row in reference["tracks"]]
    outbox.mkdir(mode=0o700, parents=True, exist_ok=True)
    target = outbox / release
    pending = outbox / f".{release}.pending"

    with (outbox / ".lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        if pending.is_symlink() or target.is_symlink():
            raise BadAlbum("Expected a local album directory.")
        if target.exists():
            saved = json.loads((target / "nntune-manifest.json").read_text())
            if check_output(source, reference, target) != saved:
                raise BadAlbum("The submitted album has changed.")
            # An interruption after delivery can leave the prepared copies behind.
            if pending.exists():
                shutil.rmtree(pending)
            return False

        pinned = pending / "sources.json"
        if not any(pending.glob("*.flac")):
            # Nothing is prepared yet, so a corrected album can start again.
            if pending.exists():
                shutil.rmtree(pending)
            pending.mkdir(mode=0o700)
            pinned.write_text(json.dumps(inputs))
        elif not pinned.is_file() or json.loads(pinned.read_text()) != inputs:
            raise BadAlbum("Pending source digests do not match this album.")

        with TemporaryDirectory(dir=pending) as tmp:
            work = Path(tmp)
            for index, row in enumerate(reference["tracks"]):
                copy = work / f"{index:03}.flac"
                shutil.copyfile(source / row["filename"], copy)
                if compute_sha256_and_size(copy)[0] != row["content_sha256"]:
                    raise BadAlbum("Source changed during preparation.")

            def write_track(item, picture):
                resume_track(item, picture, pending, inputs)

            result = pipeline.prepare(work, release, None, write_track=write_track)
            if result["status"] != "prepared":
                raise BadAlbum(result["reason"])
            album = work / "album"
            album.mkdir()
            for path in work.glob("*.flac"):
                path.rename(album / path.name)
            check_source(source, reference)
            output = check_output(source, reference, album)
            output["album_dir"] = str(target)
            (album / "nntune-manifest.json").write_text(
                json.dumps(output, indent=2) + "\n"
            )
            album.rename(target)
        shutil.rmtree(pending)
        return True
