import errno
import fcntl
import hashlib
import json
import os
import re
import secrets
import shutil
import stat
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
MARK = "[0-9a-f]{32}"
# Earlier versions wrote names without a mark, and the first ones also without metadata.
CHECKPOINT = re.compile(
    rf"(?P<source>{HASH})\.(?:(?P<metadata>{MARK}){MARK}\.)?(?P<prepared>{HASH})\.flac"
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
    try:
        return (
            path.is_file()
            and not path.is_symlink()
            and compute_sha256_and_size(path)[0] == digest
        )
    except OSError:
        return False


def sign(*parts):
    """Hash each part on its own first, so that bytes cannot move from one part to the next."""
    digests = b"".join(hashlib.sha256(os.fsencode(part)).digest() for part in parts)
    return hashlib.sha256(digests).hexdigest()


def open_lock(path):
    """Open the lock file. Do not follow a link, because an ID can be written into the file."""
    try:
        file = os.open(path, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o666)
    except OSError as error:
        if error.errno != errno.ELOOP:
            raise
        raise BadAlbum("The lock file of the outbox is a link.") from error
    return open(file, "r+b", buffering=0)


def outbox_id(lock):
    """Identify this outbox by a random number and an inode. A copy has another inode.

    Hold the lock. Only an empty file without another name can get a number.
    """
    status = os.fstat(lock.fileno())
    if not stat.S_ISREG(status.st_mode) or status.st_nlink != 1:
        raise BadAlbum("The lock file of the outbox is a link or not a file.")
    number = lock.read(65)
    if not number:
        number = secrets.token_hex(32).encode()
        lock.write(number)
    elif not re.fullmatch(HASH.encode(), number):
        raise BadAlbum("The lock file of the outbox holds other data.")
    return f"{number.decode()} {status.st_ino}"


def source_list(reference):
    return json.dumps([row["content_sha256"] for row in reference["tracks"]]).encode()


def signed_source_list(owner, reference):
    """Sign the list in white space. JSON ignores that, so earlier versions can read the list."""
    bits = f"{int(owner, 16):0256b}".encode()
    return source_list(reference) + bits.translate(bytes.maketrans(b"01", b" \t"))


def is_pinned(pending, reference):
    """Check for a list of exactly these sources, whoever wrote it."""
    pinned = pending / "sources.json"
    return (
        pinned.is_file()
        and not pinned.is_symlink()
        and pinned.read_bytes().rstrip() == source_list(reference)
    )


def checkpoint_name(owner, source, metadata, prepared):
    mark = sign(owner, source, metadata, prepared)[:32]
    return f"{source}.{metadata}{mark}.{prepared}.flac"


def own_checkpoints(pending, owner):
    """Find the prepared tracks of this submission. Only their names show whose they are."""
    found = []
    for path in pending.glob("*.flac"):
        named = CHECKPOINT.fullmatch(path.name)
        if (
            named
            and named["metadata"]
            and path.name == checkpoint_name(owner, **named.groupdict())
        ):
            found.append((path, named))
    return found


def work_folder(target, place, nonce):
    mark = sign(place, nonce)[:32]
    return target.with_name(f".{target.name}.{nonce}.{mark}.work")


def staged_name(listing, owner):
    return sign(owner, listing) + ".album"


def resume_track(item, picture, pending, owner, reference):
    path = Path(os.fsdecode(item.path))
    source = reference["tracks"][int(path.stem)]["content_sha256"]
    # Match the fields beets writes, excluding scratch paths and timestamps.
    tags = {k: v for k, v in dict(item).items() if k in item._media_fields}
    metadata = hashlib.sha256(json.dumps(tags, sort_keys=True).encode())
    if picture:
        metadata.update(picture.write())
    metadata = metadata.hexdigest()[:32]
    for saved, named in own_checkpoints(pending, owner):
        if (named["source"], named["metadata"]) == (source, metadata):
            if not is_copy(saved, named["prepared"]):
                raise BadAlbum("Damaged preparation checkpoint.")
            shutil.copyfile(saved, path)
            return
    pipeline.write_flac(item, picture)
    pending.mkdir(mode=0o700, exist_ok=True)
    if not is_pinned(pending, reference):
        listing = signed_source_list(owner, reference)
        save(BytesIO(listing), pending / "sources.json")
    prepared = compute_sha256_and_size(path)[0]
    with path.open("rb") as file:
        save(file, pending / checkpoint_name(owner, source, metadata, prepared))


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


def is_staged(album, owner):
    listing = album / MANIFEST
    return (
        listing.is_file()
        and not listing.is_symlink()
        and album.name == staged_name(listing.read_bytes(), owner)
    )


def clear_work(target, place, owner):
    """Delete staged albums of this submission and dead links of any run for this release."""
    name = rf"\.{target.name}\.([0-9a-f]{{16}})\.{MARK}\.work"
    for work in own_folders(target.parent, name):
        if work != work_folder(target, place, re.fullmatch(name, work.name)[1]):
            continue
        for album in own_folders(work, rf"{HASH}\.album"):
            if is_staged(album, owner):
                for path, digest in listed_tracks(album):
                    if is_copy(path, digest):
                        path.unlink()
                (album / MANIFEST).unlink()
            remove_if_empty(album)
        own_link = rf"{re.escape(str(work))}/[./]+/proc/\d+/fd/\d+"
        for path in work.glob("*.flac"):
            if path.is_symlink() and re.fullmatch(own_link, os.readlink(path)):
                path.unlink()
        remove_if_empty(work)


def clear_pending(pending, owner, reference):
    """Delete the prepared tracks and the source list that this submission wrote."""
    if not pending.is_dir():
        return
    for path, named in own_checkpoints(pending, owner):
        if is_copy(path, named["prepared"]):
            path.unlink()
    listing = hashlib.sha256(signed_source_list(owner, reference)).hexdigest()
    if is_copy(pending / "sources.json", listing):
        (pending / "sources.json").unlink()
    remove_if_empty(pending)


def prepare_album(source, reference, work, target, owner, write_track):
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
        album = work / staged_name(listing, owner)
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

    with open_lock(outbox / ".lock") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        # What a file contains cannot show whose it is. Two submissions can share a source.
        place = sign(outbox_id(lock), target)
        owner = sign(place, source_list(reference))
        if pending.is_symlink() or target.is_symlink():
            raise BadAlbum("Expected a local album directory.")
        if target.exists():
            saved = json.loads((target / MANIFEST).read_text())
            if check_output(source, reference, target) != saved:
                raise BadAlbum("The submitted album has changed.")
            # An interruption after delivery can leave the prepared copies behind.
            clear_work(target, place, owner)
            clear_pending(pending, owner, reference)
            return False

        if not is_pinned(pending, reference) and (
            pending.is_file()
            or os.path.lexists(pending / "sources.json")
            or any(CHECKPOINT.fullmatch(path.name) for path in pending.glob("*.flac"))
        ):
            raise BadAlbum("Pending source digests do not match this album.")

        def write_track(item, picture):
            resume_track(item, picture, pending, owner, reference)

        work = work_folder(target, place, secrets.token_hex(8))
        work.mkdir(mode=0o700)
        try:
            album = prepare_album(source, reference, work, target, owner, write_track)
            album.rename(target)
        finally:
            clear_work(target, place, owner)
        clear_pending(pending, owner, reference)
        return True
