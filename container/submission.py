import fcntl
import hashlib
import json
import os
import re
import secrets
import shutil
from contextlib import ExitStack
from io import BytesIO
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
MANIFEST = "nntune-manifest.json"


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


def unnamed_file(folder):
    """Open a file without a name. The kernel removes it when the process ends."""
    return open(os.open(folder, os.O_TMPFILE | os.O_RDWR, 0o666), "w+b")


def give_name(file, path):
    """Name a complete unnamed file. Never replace an existing file."""
    file.flush()
    # os.link follows the link in /proc only if it gets a directory descriptor.
    os.link(f"/proc/self/fd/{file.fileno()}", path, src_dir_fd=file.fileno())


def save(source, path):
    with unnamed_file(path.parent) as copy:
        shutil.copyfileobj(source, copy)
        give_name(copy, path)


def is_copy(path, digest):
    return (
        path.is_file()
        and not path.is_symlink()
        and compute_sha256_and_size(path)[0] == digest
    )


def is_prepared(path, digest, original):
    """Check that a file has this digest and holds the audio of the original."""
    try:
        return is_copy(path, digest) and audio_sha256(path) == audio_sha256(original)
    except (OSError, ValueError):  # Unreadable or not a FLAC file.
        return False


def is_checkpoint(path, original):
    named = CHECKPOINT.fullmatch(path.name)
    return named is not None and is_prepared(path, named["prepared"], original)


def source_list(reference):
    """Return the content of sources.json, which ties the checkpoints to one album."""
    return json.dumps([row["content_sha256"] for row in reference["tracks"]]).encode()


def is_pinned(pending, reference):
    sources = hashlib.sha256(source_list(reference)).hexdigest()
    return is_copy(pending / "sources.json", sources)


def staged_name(listing, target, reference):
    """Tie a staged album to its manifest, its exact sources and its place of delivery."""
    parts = (os.fsencode(target), source_list(reference), listing)
    digests = b"".join(hashlib.sha256(part).digest() for part in parts)
    return hashlib.sha256(digests).hexdigest() + ".album"


def resume_track(item, picture, pending, reference):
    path = Path(os.fsdecode(item.path))
    digest = reference["tracks"][int(path.stem)]["content_sha256"]
    # Match the fields beets writes, excluding scratch paths and timestamps.
    tags = {k: v for k, v in dict(item).items() if k in item._media_fields}
    metadata = hashlib.sha256(json.dumps(tags, sort_keys=True).encode())
    if picture:
        metadata.update(picture.write())
    key = f"{digest}.{metadata.hexdigest()}"
    cached = list(pending.glob(f"{digest}.*.flac"))
    if cached:
        if len(cached) != 1 or not is_checkpoint(cached[0], path):
            raise BadAlbum("Invalid or damaged preparation checkpoint.")
        if CHECKPOINT.fullmatch(cached[0].name)["key"] == key:
            shutil.copyfile(cached[0], path)
            return
        cached[0].unlink()
    pipeline.write_flac(item, picture)
    pending.mkdir(mode=0o700, exist_ok=True)
    if not is_pinned(pending, reference):
        save(BytesIO(source_list(reference)), pending / "sources.json")
    prepared = compute_sha256_and_size(path)[0]
    with path.open("rb") as file:
        save(file, pending / f"{key}.{prepared}.flac")


def listed_tracks(album):
    listing = json.loads((album / MANIFEST).read_text())
    return [
        (album / row["filename"], row["content_sha256"]) for row in listing["tracks"]
    ]


def own_folders(parent, pattern):
    return [
        path
        for path in parent.iterdir()
        if re.fullmatch(pattern, path.name) and path.is_dir() and not path.is_symlink()
    ]


def remove_if_empty(folder):
    if not any(folder.iterdir()):
        folder.rmdir()


def is_staged(album, target, reference):
    listing = album / MANIFEST
    return (
        listing.is_file()
        and not listing.is_symlink()
        and album.name == staged_name(listing.read_bytes(), target, reference)
    )


def clear_work(target, source, reference):
    """Delete what runs of this submission left in their working folders."""
    for work in own_folders(target.parent, rf"\.{target.name}\.[0-9a-f]{{16}}\.work"):
        for album in own_folders(work, rf"{HASH}\.album"):
            if is_staged(album, target, reference):
                for original, (path, digest) in zip(
                    reference["tracks"], listed_tracks(album), strict=True
                ):
                    if is_prepared(path, digest, source / original["filename"]):
                        path.unlink()
                (album / MANIFEST).unlink()
            remove_if_empty(album)
        own_link = rf"{re.escape(str(work))}/[./]+/proc/\d+/fd/\d+"
        for path in work.glob("*.flac"):
            if path.is_symlink() and re.fullmatch(own_link, os.readlink(path)):
                path.unlink()
        remove_if_empty(work)


def clear_pending(pending, source, reference):
    """Delete the checkpoints of a delivered album, if the content proves they are its copies."""
    if not pending.is_dir():
        return
    for row in reference["tracks"]:
        for path in pending.glob(f"{row['content_sha256']}.*.flac"):
            if is_checkpoint(path, source / row["filename"]):
                path.unlink()
    # Last, so that any remaining checkpoint can still be resumed.
    if is_pinned(pending, reference):
        (pending / "sources.json").unlink()
    remove_if_empty(pending)


def prepare_album(source, reference, work, target, write_track):
    """Prepare unnamed copies of the source. Return a complete album in the working folder."""
    with ExitStack() as opened:
        copies = {}
        for index, row in enumerate(reference["tracks"]):
            path = work / f"{index:03}.flac"
            copy = copies[path.name] = opened.enter_context(unnamed_file(work))
            with (source / row["filename"]).open("rb") as original:
                shutil.copyfileobj(original, copy)
            copy.flush()
            # The path starts at the working folder, so cleanup can tell whose link it is.
            opened_file = f"/proc/{os.getpid()}/fd/{copy.fileno()}"
            path.symlink_to(work / os.path.relpath(opened_file, work))
            if compute_sha256_and_size(path)[0] != row["content_sha256"]:
                raise BadAlbum("Source changed during preparation.")

        # Keep the beets database in memory. Its backups would still be files.
        pipeline.config["create_backup_before_migrations"] = False
        result = pipeline.prepare(
            work, target.name, None, write_track=write_track, database=":memory:"
        )
        if result["status"] != "prepared":
            raise BadAlbum(result["reason"])
        check_source(source, reference)
        output = check_output(source, reference, work)
        output["album_dir"] = str(target)
        listing = (json.dumps(output, indent=2) + "\n").encode()
        album = work / staged_name(listing, target, reference)
        album.mkdir()
        save(BytesIO(listing), album / MANIFEST)
        for path, digest in listed_tracks(album):
            give_name(copies[path.name], path)
            if not is_copy(path, digest):
                raise BadAlbum("A prepared track changed before delivery.")
        return album


def submit_local(source, reference, outbox):
    """Prepare copies against a trusted kit manifest. Return True only on first delivery."""
    source, outbox = source.resolve(), outbox.resolve()
    if outbox.is_relative_to(source) or source.is_relative_to(outbox):
        raise BadAlbum("Keep the outbox separate from the source.")
    release = check_source(source, reference)
    outbox.mkdir(mode=0o700, parents=True, exist_ok=True)
    target = outbox / release
    pending = outbox / f".{release}.pending"

    with (outbox / ".lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        if pending.is_symlink() or target.is_symlink():
            raise BadAlbum("Expected a local album directory.")
        if target.exists():
            saved = json.loads((target / MANIFEST).read_text())
            if check_output(source, reference, target) != saved:
                raise BadAlbum("The submitted album has changed.")
            # An interruption after delivery can leave the prepared copies behind.
            clear_work(target, source, reference)
            clear_pending(pending, source, reference)
            return False

        if not is_pinned(pending, reference) and (
            pending.is_file()
            or os.path.lexists(pending / "sources.json")
            or any(CHECKPOINT.fullmatch(path.name) for path in pending.glob("*.flac"))
        ):
            raise BadAlbum("Pending source digests do not match this album.")

        def write_track(item, picture):
            resume_track(item, picture, pending, reference)

        work = outbox / f".{release}.{secrets.token_hex(8)}.work"
        work.mkdir(mode=0o700)
        try:
            album = prepare_album(source, reference, work, target, write_track)
            album.rename(target)
        finally:
            clear_work(target, source, reference)
        clear_pending(pending, source, reference)
        return True
