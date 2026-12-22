import fcntl
import hashlib
import json
import os
import re
import secrets
import shutil
from pathlib import Path

import pipeline
from pipeline import BadAlbum
from validate_flac import (
    audio_sha256,
    build_manifest,
    compute_sha256_and_size,
    validate_album_directory,
)

HASH = "[0-9a-f]{64}"
# Source digest, metadata digest (older checkpoints have none), digest of the file itself.
CHECKPOINT = re.compile(
    rf"(?P<key>(?P<source>{HASH})(?:\.{HASH})?)\.(?P<prepared>{HASH})\.flac"
)
PINNED = re.compile(rf'\["{HASH}"(?:, "{HASH}")*\]'.encode())
# Includes the temporary files of libFLAC and SQLite, and the backups that beets makes.
WORKING = re.compile(
    r"[0-9]{3}\.(?:part|flac(?:\.metadata_edit)?)"
    r"|beets\.db(?:-before-\w+-\w+\.bak)?(?:-journal)?"
    r"|(?:sources|nntune-manifest)\.json"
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
        named = CHECKPOINT.fullmatch(cached[0].name)
        if len(cached) != 1 or cached[0].is_symlink() or not named:
            raise BadAlbum("Invalid preparation checkpoint.")
        shutil.copyfile(cached[0], partial)
        if compute_sha256_and_size(partial)[0] != named["prepared"]:
            raise BadAlbum("Damaged preparation checkpoint.")
        if named["key"] == key:
            partial.replace(path)
            return
        cached[0].unlink()
    pipeline.write_flac(item, picture)
    prepared = compute_sha256_and_size(path)[0]
    shutil.copyfile(path, partial)
    partial.rename(pending / f"{key}.{prepared}.flac")


def is_regular(path):
    return path.is_file() and not path.is_symlink()


def pinned_sources(path):
    """Return the digests from a sources.json that submit_local wrote, else None."""
    data = path.read_bytes() if is_regular(path) else b""
    return json.loads(data) if PINNED.fullmatch(data) else None


def work_name(release, token):
    """The checksum tells a directory made here from one with a similar name."""
    return f"{token}.{hashlib.sha256(f'{release}.{token}'.encode()).hexdigest()}.work"


def remove_if_empty(folder):
    if not any(folder.iterdir()):
        folder.rmdir()


def clear_work(pending, release):
    """Delete the working files of this run and of interrupted runs. Keep any other file."""
    for work in pending.glob("*.work"):
        if work.name != work_name(release, work.name.partition(".")[0]):
            continue
        for folder in (work / "album", work):
            if folder.is_symlink() or not folder.is_dir():
                continue
            for path in folder.iterdir():
                if WORKING.fullmatch(path.name) and is_regular(path):
                    path.unlink()
            remove_if_empty(folder)


def clear_pending(pending, release, inputs):
    """Delete what is left of a delivered album. Keep any file not proven to be its copy."""
    if not pending.is_dir():
        return
    clear_work(pending, release)
    for path in pending.glob("*.flac"):
        named = CHECKPOINT.fullmatch(path.name)
        if (
            named
            and named["source"] in inputs
            and is_regular(path)
            and compute_sha256_and_size(path)[0] == named["prepared"]
        ):
            path.unlink()
    # Last, because it ties any remaining checkpoint to its sources.
    pinned = pending / "sources.json"
    if pinned_sources(pinned) == inputs:
        pinned.unlink()
    remove_if_empty(pending)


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
            clear_pending(pending, release, inputs)
            return False

        pinned = pending / "sources.json"
        saved = pinned_sources(pinned)
        # Until a track is prepared, a corrected album can replace the saved digests.
        if saved != inputs and (
            pending.is_file()
            or any(CHECKPOINT.fullmatch(path.name) for path in pending.glob("*.flac"))
            or (saved is None and os.path.lexists(pinned))
        ):
            raise BadAlbum("Pending source digests do not match this album.")

        pending.mkdir(mode=0o700, exist_ok=True)
        work = pending / work_name(release, secrets.token_hex(8))
        work.mkdir(mode=0o700)
        try:
            if saved != inputs:
                staged = work / "sources.json"
                staged.write_text(json.dumps(inputs))
                staged.replace(pinned)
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
        finally:
            clear_work(pending, release)
        clear_pending(pending, release, inputs)
        return True
