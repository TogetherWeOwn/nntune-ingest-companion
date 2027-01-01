#!/usr/bin/env python3
from __future__ import annotations

import argparse
import contextlib
import errno
import fcntl
import filecmp
import hashlib
import importlib.util
import json
import math
import os
import re
import shutil
import sqlite3
import stat
import subprocess
import sys
import tempfile
import time
import uuid
from collections.abc import Collection
from dataclasses import dataclass
from pathlib import Path
from typing import (
    AbstractSet,
    Any,
    Callable,
    Dict,
    IO,
    Iterable,
    Iterator,
    List,
    Optional,
)
from typing import Set, Tuple

SCRIPT_DIR = Path(__file__).resolve().parent
DEFAULT_VALIDATOR = SCRIPT_DIR / "nntune-validate-flac.py"
DEFAULT_BEETS_CONFIG = SCRIPT_DIR / "beets-config.yaml"
MANIFEST = "nntune-manifest.json"
PUBLICATION_TEMP = ".publish-manifest.tmp"
PARTIAL_MANIFEST = re.compile(rf"\.{re.escape(MANIFEST)}\.[0-9a-f]{{32}}")
READY_PUBLICATION = f".{MANIFEST}.pending"
REVIEW_PUBLICATION = "review-pending.json"
REVIEW_TRACKS = "review-tracks.json"
REASON = ".nntune-reason.txt"
RECORD = "record.json"
MODE = "mode.json"
MOVE = ".nntune-move-"
IMPORT = ".nntune-import-"
RETRY_DIR = ".nntune-retries"
ORIGINAL = ".nntune-original-"
ORIGINAL_RECORD = f"{ORIGINAL}????????.json"
FIELDS = {
    MOVE: {"folder", "away", "name", "source", "reason"},
    IMPORT: {"folder", "away", "name"},
}
NEW = (
    "nntune_new"  # beets sets this field on what it imports. It never leaves the copy.
)
TABLES = {"items", "albums", "item_attributes", "album_attributes", "migrations"}
SKIPPED = (
    "beets skipped auto-tagging (ambiguous match or missing AcoustID key/match). "
    "Tag manually with MusicBrainz Picard or `beet import` interactively."
)
CHANGED = "These tracks changed during the import."

spec = importlib.util.spec_from_file_location("nntune_validate_flac", DEFAULT_VALIDATOR)
validate_flac = sys.modules[spec.name] = importlib.util.module_from_spec(spec)
spec.loader.exec_module(validate_flac)


def folder_is_settled(
    folder: Path,
    settle_seconds: float,
    ignore_partial_manifest: bool = False,
    excluded: Iterable[Path] = (),
    shared_parents: Tuple[Path, ...] = (),
) -> bool:
    skip = set(excluded)

    def paths() -> Iterator[Path]:
        yield from (p for p in folder.rglob("*") if p.is_file())
        for parent in shared_parents:
            for path in parent.iterdir():
                if (
                    path.is_file()
                    and path.name != MANIFEST
                    and not recorded_original(path)
                ):
                    yield path

    def snapshot() -> Dict[Path, Tuple[float, int, int]]:
        # A stopped validator can leave a partial manifest. A previous pass
        # can also leave a manifest or an original's record in a shared parent.
        files = (
            (p, p.stat())
            for p in paths()
            if not (ignore_partial_manifest and PARTIAL_MANIFEST.fullmatch(p.name))
            if not skip
            or (skip.isdisjoint(p.parents) and recorded_original(p) not in skip)
        )
        return {p: (i.st_mtime, i.st_size, i.st_ctime_ns) for p, i in files}

    try:
        now, before = time.time(), snapshot()
        if not before or settle_seconds <= 0:
            return True
        if any(0 <= now - date < settle_seconds for date, *_ in before.values()):
            return False
        # A writer can restore an old date after each write. Count quiet time
        # since the last change, unless a future date calls for a full wait.
        # Writes through a writable memory map can leave ctime unchanged (#62).
        wait = settle_seconds
        if all(date <= now for date, *_ in before.values()):
            changed = max(ctime_ns for _, _, ctime_ns in before.values()) / 1e9
            wait -= max(0, now - changed)
            if wait <= 0:
                return True
        time.sleep(wait)
        return snapshot() == before
    except FileNotFoundError:
        return False


@dataclass
class Work:
    """Two folders for one move or import, one on each side of it.

    The watcher makes both folders itself, and nothing else writes in them. An album that
    it imports waits beside the first one. Only its place tells which drop a file belongs
    to. A name or matching content does not, because a person can have the same file.
    """

    folder: Path  # Holds the record. Without a complete one, the folder is left alone.
    away: Path
    record: dict
    lock: IO[str]  # beets and the validator hold it too, if only the watcher stops.


@contextlib.contextmanager
def start_work(
    kind: str, parent: Path, away_parent: Path, record: dict
) -> Iterator[Work]:
    with contextlib.ExitStack() as undo:  # A full disk must not leave folders behind.
        folder = Path(tempfile.mkdtemp(prefix=kind, dir=parent))
        undo.callback(shutil.rmtree, folder)
        # With `incremental: yes`, beets skips a folder that it imported before. It knows
        # the folder by its path, so albums with the same name need the same path.
        name = hashlib.sha256(os.fsencode(record["name"])).hexdigest()[:8]
        away = away_parent / f"{kind}{name}"
        try:
            away.mkdir(mode=0o700)
        except FileExistsError:  # It can be someone else's.
            away = Path(tempfile.mkdtemp(prefix=kind, dir=away_parent))
        undo.callback(away.rmdir)
        away_name = os.path.relpath(away, parent)
        record = {**record, "folder": folder.name, "away": away_name}
        file = undo.enter_context((folder / RECORD).open("w"))
        wait_for_lock(file)
        file.write(json.dumps(record))
        file.flush()
        undo.pop_all()
    with file:
        yield Work(folder, away, record, file)


def unfinished_work(parent: Path, kind: str) -> Iterator[Work]:
    for folder in sorted(parent.glob(kind + "????????")):
        path = folder / RECORD
        try:
            file = path.open()
        except OSError:
            continue
        with file:
            try:
                record = json.load(file)
            except ValueError:
                continue
            if not isinstance(record, dict) or record.keys() != FIELDS[kind]:
                continue
            if record["folder"] != folder.name:
                continue
            wait_for_lock(file)
            if path.exists():
                away = Path(os.path.normpath(parent / record["away"]))
                yield Work(folder, away, record, file)


def wait_for_lock(file: IO[str]) -> None:
    with contextlib.suppress(OSError):  # Some network folders have no locks.
        try:
            fcntl.flock(file, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            print("[WAIT] An earlier import is still running.")
            fcntl.flock(file, fcntl.LOCK_EX)


def end_work(work: Work) -> None:
    names = (
        "copy",
        "reason",
        "reason.tmp",
        "link",
        "loose",
        "move.json",
        "library.json",
        REVIEW_TRACKS,
        REVIEW_PUBLICATION,
    )
    for name in (*names, "library.db", "files.json", "manifests", "manifest.tmp"):
        delete_copy(work.folder / name)
    for folder in (work.folder, work.away):
        for name in ("retry", "retry.tmp"):
            delete_copy(folder / name)
        for marker in folder.glob("retry-*"):
            delete_copy(marker)
    delete_copy(work.away / PUBLICATION_TEMP)
    with contextlib.suppress(OSError):  # Someone else put a file there.
        work.away.rmdir()
    (work.folder / RECORD).unlink()
    with contextlib.suppress(OSError):
        work.folder.rmdir()


def add_to_name(path: Path, end: str) -> Path:
    """Add end to the name, and keep the name within the usual limit of 255 bytes."""
    start = os.fsencode(path.name)[: 255 - len(end)].decode("utf-8", "ignore")
    return path.with_name(start + end)


def free_path(path: Path, used: Callable[[Path], bool] = os.path.lexists) -> Path:
    """Return path, or a free path like it with a number after the name."""
    free, number = path, int(time.time())
    while used(free):
        free = add_to_name(path, f"-{number}")
        number += 1
    return free


def same_entry(a: Path, b: Path) -> bool:
    if a.is_symlink() or b.is_symlink():
        return a.is_symlink() and b.is_symlink() and os.readlink(a) == os.readlink(b)
    if a.is_dir():
        return b.is_dir()
    filecmp.clear_cache()  # The cache trusts sizes and times.
    return a.is_file() and b.is_file() and filecmp.cmp(a, b, shallow=False)


def entries(root: Path) -> List[Path]:
    """List root and everything in it, deepest first."""
    if not os.path.lexists(root):
        return []
    inside = [] if root.is_symlink() else root.rglob("*")
    return [*sorted(inside, reverse=True), root]


def make_writable(copy: Path) -> None:
    """Allow work on a copy, also when the original is a read-only archive."""
    for path in entries(copy):
        if not path.is_symlink():
            path.chmod(path.stat().st_mode | (0o700 if path.is_dir() else 0o600))


def delete_copy(copy: Path) -> None:
    """Delete what the watcher made itself. What someone dropped is never deleted."""
    make_writable(copy)
    for entry in entries(copy):
        if entry.is_dir() and not entry.is_symlink():
            entry.rmdir()
        else:
            entry.unlink()


def set_aside(album: Path, name: str, parent: Path) -> None:
    """Keep what someone dropped, once the watcher has its own copy.

    A program can have a file open and write to it at any time. No check and no pause can
    rule that out. After a rename such a write is still kept, but not after a deletion.
    The album stays in the folder that it came from, so that its relative links still work.
    """
    handle, path = tempfile.mkstemp(prefix=ORIGINAL, suffix=".json", dir=parent)
    record = Path(path)
    original = add_to_name(record.with_name(f"{record.stem}-{name}"), "")
    try:
        with open(handle, "w") as file:
            os.fchmod(handle, 0o644)  # The watcher can run as another user next time.
            file.write(json.dumps({"folder": original.name, "name": name}))
        album.rename(original)
    except OSError:  # A full disk must not leave a record behind at each new start.
        record.unlink()
        raise


def recorded_original(record: Path) -> Optional[Path]:
    """Someone can use the same names, so a name alone does not identify an original."""
    if not record.match(ORIGINAL_RECORD):
        return None
    with contextlib.suppress(OSError, ValueError, TypeError, KeyError):
        original = record.with_name(json.loads(record.read_text())["folder"])
        if original.name.startswith(f"{record.stem}-"):
            return original
    return None


def originals(root: Path) -> Set[Path]:
    """List the albums under root that the watcher set aside."""
    found = set()
    for record in root.rglob(ORIGINAL_RECORD):
        original = recorded_original(record)
        if original is not None:
            found.add(original)
    return found


def target_of(text: str, inside: Path, place: Path, album: Path) -> Optional[Path]:
    """Return where a link at inside leads if its album is at place, or None if nowhere.

    The files of that album are in the folder album now. The last part can be a link too,
    or be missing.
    """
    here, rest, links = (place / inside).parent, [*reversed(Path(text).parts)], 0
    while rest:
        part = rest.pop()
        here = here.parent if part == ".." else here / part
        now = album / here.relative_to(place) if here.is_relative_to(place) else here
        if rest and os.path.islink(now):
            if links == 40:  # The limit that Linux has too.
                return None
            rest += reversed(Path(os.readlink(now)).parts)
            here, links = here.parent, links + 1
        elif rest[-1:] == [".."] and not os.path.isdir(now):
            return None
    return here


class AlbumWaits(Exception):
    """An album stays where it is until someone changes a folder. The others go on."""

    def __init__(self, album: Path, why: str) -> None:
        super().__init__(f"{album} waits. {why}")


class LinkStuck(AlbumWaits):
    """A link needs another text, but its folder would not stay as it is.

    Without that text, the link could lead to a file of another album. So its album waits.
    """

    def __init__(self, album: Path, folder: Path) -> None:
        super().__init__(
            album,
            f"The watcher cannot change the links in {folder} and keep the permissions "
            "of that folder. As root, give the folder to the user and group of the "
            "watcher, or make it writable for the watcher.",
        )


def check_writable_folders(
    album: Path, folders: Iterable[Path], name: str, reason: str
) -> None:
    for folder in folders:
        if folder.is_dir() and not os.access(folder, os.W_OK):
            error = reason.strip().splitlines()[-1]  # Review gets the whole reason.
            raise AlbumWaits(
                album,
                f"The watcher cannot move {name} to review, because {folder} is "
                f"read-only for it. Make that folder writable. ({error})",
            )


def check_writable(album: Path, name: str, reason: str) -> None:
    """Raise AlbumWaits if an album cannot move to another folder.

    A folder that gets another parent changes itself, because it has an entry for "..".
    So without root, Linux refuses that for a read-only folder, whatever is in it.
    """
    folders = (album.parent,) if album.is_symlink() else (album.parent, album)
    check_writable_folders(album, folders, name, reason)


def can_restore(folder: Path, near: Path) -> bool:
    """Whether the watcher can change the permissions of a folder and give all of them back.

    Without root, Linux removes the setgid bit at any such change if the watcher is not in
    the group of the folder. It reports no error, and the watcher cannot set the bit again.
    So try it first on a file of the watcher, which is in the folder near.
    """
    now = folder.stat()
    if os.geteuid() not in (0, now.st_uid):
        return False
    if not now.st_mode & stat.S_ISGID:
        return True
    try:
        with tempfile.TemporaryFile(prefix=".nntune-", dir=near) as file:
            os.fchown(file.fileno(), -1, now.st_gid)
            os.fchmod(file.fileno(), stat.S_ISGID | 0o700)
            return bool(os.fstat(file.fileno()).st_mode & stat.S_ISGID)
    except OSError:
        return False


def check_link(album: Path, link: Path, near: Path) -> None:
    """Raise LinkStuck if a link cannot get another text with its folder left as it is."""
    folder = link.parent.stat()
    if not os.access(link.parent, os.W_OK):
        free = can_restore(link.parent, near)
    elif folder.st_mode & stat.S_ISVTX:  # Only an owner can replace the link.
        free = os.geteuid() in (0, folder.st_uid, link.lstat().st_uid)
    else:
        free = True
    if not free:
        raise LinkStuck(album, link.parent)


def change_link(album: Path, link: Path, text: str, spare: Path) -> None:
    """Give a link another text in one step, also in a read-only folder.

    The watcher can stop before it makes the folder read-only again. The record then tells
    the next start which permissions the folder had.
    """
    folder, record = link.parent, spare.with_name(MODE)
    check_link(album, link, spare.parent)
    spare.unlink(missing_ok=True)
    spare.symlink_to(text)
    try:
        if not os.access(folder, os.W_OK):
            mode = stat.S_IMODE(folder.stat().st_mode)
            path = os.path.relpath(folder, record.parent)
            record.write_text(json.dumps({"folder": path, "mode": mode}))
            folder.chmod(mode | 0o700)
        spare.replace(link)
    except PermissionError as error:
        spare.unlink()
        raise LinkStuck(album, folder) from error
    finally:
        restore_mode(album, record, checked=True)


def restore_mode(album: Path, record: Path, checked: bool = False) -> None:
    """Give the folder in the record its own permissions again.

    After a stop, the watcher can start again without the group that it had before.
    """
    # Without a whole record, the folder was not changed yet.
    with contextlib.suppress(FileNotFoundError, ValueError):
        kept = json.loads(record.read_text())
        folder = record.parent / kept["folder"]
        if stat.S_IMODE(folder.stat().st_mode) != kept["mode"]:
            if not checked and not can_restore(folder, record.parent):
                raise LinkStuck(album, folder)
            folder.chmod(kept["mode"])
    record.unlink(missing_ok=True)


def links_to_change(album: Path, old: Path, new: Path) -> Dict[Path, str]:
    """List the links in an album that would lead elsewhere after it moves, and their texts.

    The album goes from old to the folder that has new in it. The name of new is one that
    no link can have in its text.
    """
    old, new = (path.parent.resolve() / path.name for path in (old, new))
    texts = {}
    for link in entries(album):
        if link == album or not link.is_symlink():
            continue
        text, inside = os.readlink(link), link.relative_to(album)
        target = target_of(text, inside, old, album)
        if target is None:
            continue
        if target.is_relative_to(old):
            target = new / target.relative_to(old)
        if target_of(text, inside, new, album) != target:
            texts[link] = os.path.relpath(target, (new / inside).parent)
    return texts


def check_links(album: Path, old: Path, kind: str) -> None:
    """Raise LinkStuck before an album moves if a link in it cannot be kept right."""
    for link in links_to_change(album, old, old.with_name(kind)):
        check_link(album, link, album.parent)


def keep_links(album: Path, old: Path, new: Path, spare: Path) -> None:
    """Let each link in an album that moved lead to the same file as before.

    Otherwise it could lead to a file of another album.
    """
    restore_mode(album, spare.with_name(MODE))
    for link, text in links_to_change(album, old, new).items():
        change_link(album, link, text, spare)


def is_full(error: Exception) -> bool:
    """Whether the disk is full, or the part of it that this user can have."""
    if isinstance(error, OSError):
        return error.errno in (errno.ENOSPC, errno.EDQUOT)
    return getattr(error, "sqlite_errorcode", None) == sqlite3.SQLITE_FULL


def copy_folder(
    album: Path,
    source: Path,
    copy: Path,
    disk: Path,
    symlinks: bool = False,
    ignore: Optional[Callable[[str, List[str]], List[str]]] = None,
) -> None:
    """Copy a folder of an album. Raise AlbumWaits if the disk has no room for the copy.

    A part of a copy would keep the disk full, and then the other albums could not go on.
    So look first, and delete the part if something else fills the disk meanwhile.
    """

    measured: Dict[str, int] = {}

    def copy_dir(
        src: Path,
        dst: Path,
        measure: bool = False,
        ancestors: Optional[Set[str]] = None,
    ) -> Tuple[int, bool]:
        """Count bytes first, following the same links as the copy."""
        real = os.path.realpath(src) if measure else ""
        if measure and real in measured:
            return measured[real], False
        seen = set() if ancestors is None else ancestors
        size, loop_hit = 0, False
        children = list(src.iterdir())
        skipped = (
            set(ignore(str(src), [child.name for child in children]))
            if ignore
            else set()
        )
        if measure and skipped and seen:
            loop_hit = any(os.path.realpath(src / name) in seen for name in skipped)
        if not measure:
            os.makedirs(dst)
        next_ancestors = seen | {real} if measure else seen
        for child in children:
            if child.name in skipped:
                continue
            target = dst / child.name
            if symlinks and child.is_symlink():
                if not measure:
                    os.symlink(os.readlink(child), target)
                    shutil.copystat(child, target, follow_symlinks=False)
            elif child.is_dir():
                sub_size, sub_loop = copy_dir(child, target, measure, next_ancestors)
                size += sub_size
                loop_hit = loop_hit or sub_loop
            elif measure:
                size += child.stat().st_size
            else:
                shutil.copy2(child, target)
        if not measure:
            shutil.copystat(src, dst)
        elif not loop_hit:
            measured[real] = size
        return size, loop_hit

    size, _ = copy_dir(source, copy, measure=True)
    full = AlbumWaits(
        album,
        f"The disk with {disk} has no room for a copy of it, which needs "
        f"{math.ceil(size / 2**20)} MiB. Make room there.",
    )
    if size > shutil.disk_usage(disk).free:
        raise full
    root = copy
    while root.parent != root and not root.parent.exists():
        root = root.parent
    try:
        copy_dir(source, copy)
    except OSError as error:
        delete_copy(root)
        if is_full(error):
            raise full from error
        raise
    except BaseException:
        delete_copy(root)
        raise


def copy_album(album: Path, source: Path, copy: Path, disk: Path) -> bool:
    """Copy an album. Return whether the copy is complete and nothing changed meanwhile."""
    delete_copy(copy)
    if not source.is_dir():
        return False
    copy_folder(album, source, copy, disk, symlinks=True)
    make_writable(copy)
    listed = entries(source)
    return all(same_entry(path, copy / path.relative_to(source)) for path in listed)


def finish_move(work: Work) -> bool | None:
    """Carry on from any step. Return None if grouped validation must run again."""
    source = Path(os.path.normpath(work.folder.parent / work.record["source"]))
    taken, album = work.away / "album", work.folder / "album"
    why = work.record["name"], work.record["reason"]
    guard = work.folder / REVIEW_TRACKS
    # A staged copy has its own inodes. Keep it distinguishable from a rename
    # so a restart after setting the original aside can finish the move.
    copied = work.folder / "review-copy"
    pending = work.folder / REVIEW_PUBLICATION
    reason = work.folder / "reason"
    if pending.exists() and not (album.exists() or copied.exists()):
        # A stop after the rename must not bypass the last check or start a
        # second copy. Only take back the directory we staged.
        name, staged, device, inode = json.loads(pending.read_text())
        destination = work.folder.parent / name
        if reason.exists() and destination.exists():
            info = destination.lstat()
            if (info.st_dev, info.st_ino) == (device, inode):
                destination.rename(work.folder / staged)
        pending.unlink()
    if os.path.lexists(copied):
        album = copied
    checked = None
    if (os.path.lexists(taken) or os.path.lexists(album)) and guard.exists():
        # A stop before the take can leave a partly written guard.
        checked = json.loads(guard.read_text())
    if os.path.lexists(taken) and not os.path.lexists(album):
        if checked is not None and track_snapshot(taken, source=source) != checked:
            # The rename can take a disc that arrived after validation.
            target = free_path(source)
            keep_links(taken, source, target, work.away / "link")
            taken.rename(target)
            end_work(work)
            return None
        original, old, copy = taken, source, work.folder / "copy"
        if taken.is_symlink():  # Work on the album must not change what it leads to.
            original = old = (source.parent / os.readlink(taken)).resolve()
        keep_links(
            taken, source, source.with_name(work.folder.name), work.away / "link"
        )
        check_writable(taken, *why)  # Someone can make it read-only after a stop.
        if not any(entry.is_symlink() for entry in entries(taken)):
            try:
                taken.rename(album)
            except OSError as error:  # Docker mounts each folder separately.
                if error.errno != errno.EXDEV:
                    raise
        disk = work.folder.parent
        if os.path.lexists(taken) and copy_album(taken, original, copy, disk):
            keep_links(copy, old, work.folder, work.folder / "link")
            if checked is not None:
                album = copied
            copy.rename(album)
    for folder in (taken, album):
        check_writable(folder, *why)
    if os.path.lexists(taken):
        check_writable_folders(taken, (source.parent,), *why)
    if checked is not None:
        original = taken if os.path.lexists(taken) else album
        # Rewritten links are relative to the album or its original parent.
        # Resolve against source so absolute links added after that rewrite
        # still reach the taken album, even if a new drop occupies source.

        def restore_changed_album():
            check_writable_folders(original, (source.parent,), *why)
            target = free_path(source)
            keep_links(original, source, target, original.parent / "link")
            if original == taken:
                delete_copy(copied)
            original.rename(target)
            end_work(work)

        # A completed copy may already have its original set aside after a stop.
        recheck = original != copied and original.exists()
        if recheck and track_snapshot(original, source=source) != checked:
            restore_changed_album()
            return None
        if album.exists():
            # A writer with an open directory descriptor can add a disc inside
            # rename(). Commit the review by installing the reason only after
            # rechecking the original, which stays available even on EXDEV.
            destination = free_path(work.folder.parent / work.record["name"])
            reason.write_text(work.record["reason"], encoding="utf-8")
            info = album.stat()
            pending.write_text(
                json.dumps([destination.name, album.name, info.st_dev, info.st_ino])
            )
            album.rename(destination)
            moved = taken if original == taken else destination
            if recheck and track_snapshot(moved, source=source) != checked:
                destination.rename(album)
                pending.unlink()
                restore_changed_album()
                return None
            album = destination
    if os.path.lexists(album) and os.path.lexists(taken):
        set_aside(taken, work.record["name"], source.parent)
    if os.path.lexists(taken):  # Someone was still writing in it.
        taken.rename(free_path(source))
    if not os.path.lexists(album):
        end_work(work)
        return False
    if album.is_dir():
        note = album / REASON
        if checked is None:
            reason.write_text(work.record["reason"], encoding="utf-8")
        if os.path.lexists(note) and not same_entry(reason, note):
            note.rename(free_path(note))
        if not os.path.lexists(note):
            shutil.move(str(reason), str(note))
    if checked is None:
        album.rename(free_path(work.folder.parent / work.record["name"]))
    end_work(work)
    return True


def move_to_needs_review(
    src: Path,
    needs_review_dir: Path,
    reason: str,
    name: str = "",
    old: Optional[Path] = None,
    *,
    checked_tracks: TrackSnapshot | None = None,
) -> bool | None:
    """Return True on success, or None if grouped validation must run again."""
    name, old = name or src.name, old or src
    check_writable(src, name, reason)
    check_links(src, old, MOVE)
    record = {
        "name": name,
        "source": os.path.relpath(old, needs_review_dir),
        "reason": reason.strip() + "\n",
    }
    with start_work(MOVE, needs_review_dir, src.parent, record) as work:
        if checked_tracks is not None:
            if track_snapshot(src) != checked_tracks:
                end_work(work)
                return None
            # Keep the check with the move so it also runs after a restart.
            (work.folder / REVIEW_TRACKS).write_text(json.dumps(checked_tracks))
        # From here on, whatever is at the old path is a new album.
        src.rename(work.away / "album")
        reviewed = finish_move(work)
        if reviewed:
            print(f"[REVIEW] Moved {name} -> {needs_review_dir} ({reason})")
        elif reviewed is False:
            print(f"[REVIEW] {name} changed during the move. Trying again.")
        return reviewed


def find_tracks(root: Path, excluded: AbstractSet[Path] = frozenset()) -> List[Path]:
    return sorted(
        p
        for p in root.rglob("*")
        if p.suffix.lower() == ".flac"
        and excluded.isdisjoint(p.parents)
        and p.is_file()
    )


TrackSnapshot = dict[str, list[int | str]]


def track_stats(target: Path) -> list[int]:
    info = target.stat()
    return [info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns]


def track_snapshot(folder: Path, *, source: Path | None = None) -> TrackSnapshot | None:
    """Record track stats and content, preserving link targets after a take."""
    tracks = {}
    excluded = originals(folder)
    if source is not None:
        source = source.parent.resolve() / source.name
    try:
        for path in folder.rglob("*"):
            if path.suffix.lower() != ".flac" or not excluded.isdisjoint(path.parents):
                continue
            name = path.relative_to(folder)
            target = path
            if source is not None and path.is_symlink():
                target = target_of(os.readlink(path), name, source, folder)
                if target is None:
                    continue
                if target.is_relative_to(source):
                    target = folder / target.relative_to(source)
            if target.is_file():
                before = track_stats(target)
                digest = digest_of(target)
                if track_stats(target) != before:
                    return None
                tracks[str(name)] = [*before, digest]
    except (FileNotFoundError, PermissionError):
        return None
    return tracks


@dataclass
class DiscSet:
    identity: tuple
    discs: dict[Path, int]
    totals: dict[int, set[int | None]]


def disc_tags(path: Path) -> dict | None:
    try:
        _, raw = validate_flac.read_flac_metadata(path, include_totals=True)
        return raw
    except (OSError, ValueError):
        return None


def disc_set(
    tracks: Iterable[Path], tags: dict[Path, dict | None] | None = None
) -> DiscSet | None:
    """Require one album and a different explicit disc per child folder.

    For one child, check whether it could belong to a larger set.
    Gaps and missing tracks are for the validator to report on the whole set.
    """
    identity = None
    release_ids = set()
    album_artist_ids = set()
    discs: dict[Path, int] = {}
    totals: dict[int, set[int | None]] = {}
    for path in tracks:
        raw = disc_tags(path) if tags is None else tags[path]
        if raw is None:
            return None
        parsed = validate_flac.classify_fields(raw)
        fields = parsed.values
        artist = "ALBUMARTIST" if "ALBUMARTIST" in raw else "ARTIST"
        if artist not in fields or "ALBUM" not in fields or "DISCNUMBER" not in fields:
            return None
        if "MUSICBRAINZ_ALBUMID" in parsed.rejected:
            return None
        if release := fields.get("MUSICBRAINZ_ALBUMID"):
            release_ids.add(release[0])
            if len(release_ids) > 1:
                return None
        if artists := fields.get("MUSICBRAINZ_ALBUMARTISTID"):
            album_artist_ids.add(tuple(artists))
            if len(album_artist_ids) > 1:
                return None
        album = (
            fields["ALBUM"],
            fields[artist],
            fields.get("MUSICBRAINZ_ARTISTID") if artist == "ARTIST" else None,
        )
        if identity is not None and identity != album:
            return None
        identity = album
        number = fields["DISCNUMBER"][0]
        disc = validate_flac.parse_position(number)
        if disc is None or discs.setdefault(path.parent, disc) != disc:
            return None
        declared = totals.setdefault(disc, set())
        denominator = number.partition("/")[2]
        if denominator:
            declared.add(int(denominator.lstrip("0")))
        # Compare every declaration numerically, including repeated tags.
        for key in ("DISCTOTAL", "TOTALDISCS"):
            for value in raw.get(key, []):
                declared.add(validate_flac.parse_total(value))
    if (
        identity is None
        or len(set(discs.values())) != len(discs)
        or totals.get(1) == {1}
    ):
        return None

    # A consistent total can rule out a higher-numbered sibling. A broken
    # declaration on just one disc belongs in whole-album validation.
    highest = max(discs.values(), default=0)
    claims = []
    for disc, values in totals.items():
        if len(values) == 1:
            (total,) = values
            if total is not None and disc <= total < highest:
                return None
        if numbers := values - {None}:
            claims.append(numbers)
    # Different numeric totals across discs can indicate separate editions.
    if len(claims) >= 2 and len(set.union(*claims)) != 1:
        return None
    return DiscSet(identity, discs, totals)


@dataclass
class TrackCheck:
    folder: Path
    tracks: list[Path]

    def unchanged(self, moved: Collection[Path] = ()) -> bool:
        return find_tracks(self.folder, originals(self.folder)) == self.tracks


@dataclass
class SiblingCheck:
    folder: Path
    tags: dict[Path, dict | None]

    def unchanged(self, moved: Collection[Path] = ()) -> bool:
        expected = {p: raw for p, raw in self.tags.items() if p.parent not in moved}
        current = find_tracks(self.folder, originals(self.folder))
        return {p: disc_tags(p) for p in current} == expected


class GroupedCheck(SiblingCheck):
    """The sibling folders form one album."""


def manifest_identity(path: Path) -> list[int]:
    info = path.lstat()
    return [info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns]


def remove_unconfirmed_manifest(manifest: Path, identity: list[int]) -> None:
    with contextlib.suppress(FileNotFoundError):
        if manifest_identity(manifest) == identity:
            manifest.unlink()


def recover_ready_publication(pending: Path) -> None:
    with contextlib.suppress(FileNotFoundError):
        with pending.open() as record:
            wait_for_lock(record)
            if not os.path.samestat(os.fstat(record.fileno()), pending.lstat()):
                return
            # An incomplete record means the watcher stopped before replacing.
            with contextlib.suppress(ValueError):
                remove_unconfirmed_manifest(
                    pending.with_name(MANIFEST), json.load(record)
                )
            pending.unlink()


def publish_ready_manifest(partial: Path, unchanged: Callable[[], bool]) -> bool:
    manifest = partial.with_name(MANIFEST)
    pending = partial.with_name(READY_PUBLICATION)
    identity = manifest_identity(partial)
    try:
        record = pending.open("x")
    except FileExistsError:
        return False
    with record, contextlib.suppress(FileNotFoundError):
        wait_for_lock(record)
        if not os.path.samestat(os.fstat(record.fileno()), pending.lstat()):
            return False
        confirmed = False
        try:
            if os.path.lexists(manifest):
                return False
            # A restart must recognize this manifest until the final check passes.
            json.dump(identity, record)
            record.flush()
            partial.replace(manifest)
            confirmed = unchanged()
        finally:
            if not confirmed:
                remove_unconfirmed_manifest(manifest, identity)
            pending.unlink()
        return confirmed
    return False


def validate_ready_discs(
    folder: Path,
    validator: Path,
    waiting: Collection[Path],
    checked_tracks: TrackSnapshot,
    unchanged: Callable[[], bool],
) -> str | None:
    """Return None when the disc set needs another pass, or the validation error."""
    partial = folder / f".{MANIFEST}.{uuid.uuid4().hex}"
    try:
        error = run_validator(folder, validator, partial, waiting=waiting)
        if not unchanged():
            return None
        if error:
            return error
        # The validator may have read different bytes even if the files now
        # match the snapshot again.
        tracks = json.loads(partial.read_text(encoding="utf-8"))["tracks"]
        if {t["filename"]: t["content_sha256"] for t in tracks} != {
            name: state[-1] for name, state in checked_tracks.items()
        }:
            return None
        return "" if publish_ready_manifest(partial, unchanged) else None
    finally:
        partial.unlink(missing_ok=True)


@dataclass
class ChildCheck:
    folder: Path
    tags: dict[Path, dict | None]
    published: set[Path]

    def related_tags(self, tags: dict[Path, dict | None]) -> dict[Path, dict | None]:
        children: dict[Path, dict[Path, dict | None]] = {}
        for path, raw in tags.items():
            children.setdefault(path.parent, {})[path] = raw
        own = children.pop(self.folder, {})
        related = own.copy()
        can_group = disc_set(own, own)
        for folder, sibling in children.items():
            if folder == self.folder.parent or self.folder in folder.parents:
                related.update(sibling)
            elif can_group:
                pair = own | sibling
                if None in sibling.values() or disc_set(pair, pair):
                    related.update(sibling)
        return related

    def unchanged(
        self,
        moved: Collection[Path] = (),
        *,
        checked_tracks: TrackSnapshot | None = None,
    ) -> bool:
        expected = {p: raw for p, raw in self.tags.items() if p.parent not in moved}
        published = {p for p in self.published if (p / MANIFEST).exists()}
        # Removing a sibling can leave a complete set for the next scan.
        if (
            not published
            and (expected != self.tags or self.published)
            and len({p.parent for p in expected}) > 1
            and disc_set(expected, expected)
        ):
            return False
        parent = self.folder.parent
        current = {
            p: disc_tags(p)
            for p in find_tracks(parent, originals(parent))
            if p.parent not in published
        }
        return self.related_tags(current) == self.related_tags(expected) and (
            checked_tracks is None or track_snapshot(self.folder) == checked_tracks
        )


def ready_albums(
    root: Path,
    waiting: set[Path],
    settle_seconds: float = 0,
    *,
    checks: dict[Path, TrackCheck | SiblingCheck | ChildCheck] | None = None,
) -> set[Path]:
    """Promote sibling track folders only when the parent contains just those discs."""
    preserved = originals(root)
    folders: dict[Path, list[Path]] = {}
    for track in find_tracks(root, preserved | waiting):
        folders.setdefault(track.parent, []).append(track)

    # Other albums and unfinished work prevent grouping. Preserved originals are skipped.
    blocked = {root, *folders}
    for folder in waiting:
        blocked.update(folder.parents)
    siblings: dict[Path, list[Path]] = {}
    published: dict[Path, set[Path]] = {}
    albums = set()
    for folder in folders:
        if folder == root:
            albums.add(root)
            continue
        blocked.update(folder.parent.parents)
        if (folder / MANIFEST).exists():
            published.setdefault(folder.parent, set()).add(folder)
            continue
        siblings.setdefault(folder.parent, []).append(folder)
    for parent, children in siblings.items():
        if parent in blocked:
            albums.update(children)
            continue
        if (parent / MANIFEST).exists():
            continue
        published_children = published.get(parent, set())
        if len(children) == 1 and not published_children:
            # Recheck for a related sibling that might return during the wait.
            (child,) = children
            albums.add(child)
            if checks is not None:
                own = {p: disc_tags(p) for p in folders[child]}
                if None in own.values():
                    checks[child] = TrackCheck(parent, folders[child])
                else:
                    checks[child] = ChildCheck(child, own, set())
            continue

        quiet = settle_seconds <= 0 or folder_is_settled(
            parent,
            settle_seconds,
            ignore_partial_manifest=True,
            excluded=published_children | preserved,
        )
        tags = {p: disc_tags(p) for child in children for p in folders[child]}
        siblings_check = SiblingCheck(parent, tags)
        unreadable = {p.parent for p, raw in tags.items() if raw is None}
        readable = {p: raw for p, raw in tags.items() if p.parent not in unreadable}
        if (
            not published_children
            and quiet
            and len(children) - len(unreadable) >= 2
            and disc_set(readable, tags)
        ):
            # Check unreadable children separately. The parent is safe to
            # validate only if exactly the readable set remains after review.
            albums.update(unreadable)
            if not unreadable or checks is not None:
                albums.add(parent)
            if checks is not None:
                checks[parent] = GroupedCheck(parent, readable)
                for child in unreadable:
                    checks[child] = siblings_check
            continue

        # A potential disc waits for compatible or unreadable siblings.
        # An independent album only needs its own files to settle.
        for child in children:
            own = {p: tags[p] for p in folders[child]}
            if quiet and child in unreadable and not published_children:
                check = siblings_check
            elif disc_set(own, own):
                check = ChildCheck(child, tags, published_children)
                if not quiet and any(
                    p.parent != child for p in check.related_tags(tags)
                ):
                    continue
            else:
                check = SiblingCheck(child, own)
            if not quiet and not folder_is_settled(
                child, settle_seconds, ignore_partial_manifest=True
            ):
                continue
            albums.add(child)
            if checks is not None:
                checks[child] = check
    return albums


def taken_album(work: Work) -> Path:
    """Where the album waits during its import.

    It is as deep as in the inbox, so that a relative link in it still works.
    """
    return work.folder.with_name(work.folder.name + "-album")


def keep_taken_links(work: Work) -> None:
    """Let the links in the album that the watcher took lead to the same files as before."""
    taken, loose = taken_album(work), work.folder / "loose"
    if os.path.lexists(loose):
        for link in taken.glob("*"):  # It is gone once it is set aside.
            change_link(taken, link, os.readlink(loose), work.folder / "link")
    else:
        old = work.folder.parent / work.record["name"]
        keep_links(taken, old, taken, work.folder / "link")


def retry_attempt(work: Work) -> int:
    """How many earlier attempts hit a full disk after beets ran."""
    attempt = 0
    for folder in (work.away, work.folder):
        with contextlib.suppress(OSError, ValueError):
            attempt = max(attempt, int((folder / "retry").read_text(encoding="utf-8")))
        with contextlib.suppress(OSError):
            for marker in folder.glob("retry-*"):
                with contextlib.suppress(ValueError):
                    attempt = max(attempt, int(marker.name.removeprefix("retry-")))
    return attempt


def retry_source(work: Work) -> Path:
    """Where this attempt copies the album for beets to import."""
    name = work.record["name"]
    attempt = retry_attempt(work)
    if attempt > 0:
        return work.away / "source" / RETRY_DIR / str(attempt) / name
    return work.away / "source" / name


def uses_retry_dir(work: Work) -> bool:
    """Whether this attempt was started with retry copies under RETRY_DIR."""
    with contextlib.suppress(OSError, ValueError):
        data = json.loads((work.folder / "library.json").read_text())
        return bool(data.get("retries"))
    return False


def copied_album(work: Work) -> Path:
    """The copy of the album that beets takes the tracks from."""
    name = work.record["name"]
    plain = work.away / "source" / name
    attempt = retry_attempt(work)
    if attempt > 0:
        current = work.away / "source" / RETRY_DIR / str(attempt) / name
        if os.path.lexists(current):
            return current
        if uses_retry_dir(work):
            return plain
        legacy = work.away / "source" / f"retry-{attempt}" / name
        if name == f"retry-{attempt}":
            if legacy.is_dir() and not legacy.is_symlink():
                return legacy
        elif not os.path.lexists(plain) and os.path.lexists(legacy):
            return legacy
    return plain


def normalize_retry_source(work: Work) -> None:
    """Put a finished retry attempt's source copy at source/<name>."""
    plain = work.away / "source" / work.record["name"]
    source = copied_album(work)
    if source == plain or not os.path.lexists(source):
        return
    if source.is_relative_to(plain):
        return  # Legacy source/retry-<n>/<name> where name == retry-<n>.
    source.rename(plain)
    with contextlib.suppress(OSError):
        source.parent.rmdir()
    delete_copy(work.away / "source" / RETRY_DIR)


def next_retry(work: Work) -> None:
    """Use a fresh source path on the next try so incremental beets does not skip it."""
    nxt = retry_attempt(work) + 1
    for folder in (work.away, work.folder):
        marker, tmp = folder / "retry", folder / "retry.tmp"
        try:
            tmp.write_text(str(nxt), encoding="utf-8")
            tmp.replace(marker)
            return
        except OSError as error:
            if not is_full(error):
                raise
            tmp.unlink(missing_ok=True)
    # Both mounts are out of space; renaming an existing file needs no blocks or inodes.
    for path in (
        *sorted(work.away.glob("retry-*")),
        *sorted(work.folder.glob("retry-*")),
        work.folder / "files.json",
    ):
        if path.is_file():
            path.replace(path.with_name(f"retry-{nxt}"))
            return


def is_imported(work: Work) -> bool:
    """Whether beets was done, so that the album has to be published."""
    step = work.folder / "move.json"
    return (work.away / "imported").is_dir() or step.exists()


def digest_of(path: Path) -> str:
    with path.open("rb") as file:
        return hashlib.file_digest(file, "sha256").hexdigest()


def copy_library(beets_config: Path, folder: Path, copy: Path) -> str:
    """Give beets a copy of its library to work on. Return what is wrong, if anything.

    An entry in the real library must never lead to another recording. The final path of
    an album is not known until beets is done, so its entries stay in the copy until then.
    """
    if not beets_config.is_file():
        return f"Missing beets config: {beets_config}"
    proc = subprocess.run(
        ["beet", "-vv", "-c", str(beets_config), "config"],
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
    )
    lines = r"^library database: (.+)\nlibrary directory: (.+)$"
    found = re.search(lines, proc.stderr, re.MULTILINE)
    if not found or not os.path.isfile(found[1]):
        return f"beets did not open its library: {proc.stderr.strip()}"
    setting = re.search(r"^ +duplicate_action: (\w+)$", proc.stdout, re.MULTILINE)
    if setting and setting[1] not in ("ask", "skip", "keep"):
        return f"The watcher does not support duplicate_action: {setting[1]}."
    library, music = map(os.path.realpath, found.groups())
    place = {
        "library": library,
        "music": music,
        "attempt": os.urandom(8).hex(),
        "retries": True,
    }
    (folder / "library.json").write_text(json.dumps(place))
    try:
        with contextlib.closing(sqlite3.connect(library, timeout=60)) as real:
            real.execute("BEGIN IMMEDIATE")
            real.execute("CREATE TABLE nntune (id)")  # Find out now if it is read-only.
            real.rollback()
            with contextlib.closing(sqlite3.connect(copy)) as own:
                real.backup(own)
                own.execute("PRAGMA journal_mode = DELETE")  # Keep it in one file.
                query = "SELECT name FROM sqlite_master WHERE type = 'table'"
                tables = {name for (name,) in own.execute(query)}
    except sqlite3.Error as error:
        if getattr(error, "sqlite_errorcode", None) == sqlite3.SQLITE_FULL:
            album = folder.with_name(folder.name + "-album")
            raise AlbumWaits(
                album, f"Free disk space to copy the beets library {library}: {error}"
            ) from error
        return f"Cannot use the beets library {library}: {error}"
    if not tables <= TABLES:
        return "The watcher does not support the library of this version of beets."
    return ""


@dataclass
class Added:
    """A track that beets added to its copy of the library."""

    id: int
    album: Optional[int]
    stored: bytes
    path: Path  # Relative to the folder that beets worked in.


def inbox_entries(
    work: Work, library: sqlite3.Connection
) -> List[Tuple[int, Optional[int], str]]:
    """List the entries that a stop of an older version left for files in the inbox.

    Return the id of each item, the id of its album, and the name of the file.
    """
    music = json.loads((work.folder / "library.json").read_text())["music"]
    album, names = work.folder.parent / work.record["name"], {}
    for name in json.loads((work.folder / "files.json").read_text()):
        for path in (album / name, os.path.relpath(album / name, music)):
            names[os.fsencode(path)] = name
    rows = library.execute("SELECT id, album_id, path FROM items").fetchall()
    return [(id, album_id, names[path]) for id, album_id, path in rows if path in names]


def library_copy(work: Work) -> str:
    """Return a URI that SQLite can read without locks, which some network folders lack."""
    return (work.folder / "library.db").as_uri() + "?immutable=1"


def staged_path(work: Work, stored: bytes) -> Path:
    """beets before 2.10 stores whole paths. Newer versions store relative ones."""
    root = os.fsencode(work.away / "importing")
    return Path(os.fsdecode(os.path.relpath(os.path.join(root, stored), root)))


def added_tracks(work: Work) -> List[Added]:
    with contextlib.closing(sqlite3.connect(library_copy(work), uri=True)) as copy:
        rows = copy.execute(
            "SELECT items.id, album_id, path FROM items"
            " JOIN item_attributes ON entity_id = items.id WHERE key = ?",
            (NEW,),
        ).fetchall()
    return [Added(*row, staged_path(work, row[2])) for row in rows]


def album_folders(added: List[Added]) -> List[Path]:
    """List the folders to publish. Each holds a whole album, or tracks without one."""
    albums: Dict[object, List[Path]] = {}
    for track in added:
        albums.setdefault(track.album or track.path, []).append(track.path.parent)
    folders = {Path(os.path.commonpath(parents)) for parents in albums.values()}
    return [f for f in sorted(folders) if folders.isdisjoint(f.parents)]


def library_matches_files(work: Work) -> bool:
    """Check that each track has one entry, and that no file is outside the albums."""
    root, added = work.away / "importing", added_tracks(work)
    paths, folders = {track.path for track in added}, set(album_folders(added))
    files = {p.relative_to(root) for p in root.rglob("*") if not p.is_dir()}
    tracks = {track.relative_to(root) for track in find_tracks(root)}
    inside = all(not folders.isdisjoint(file.parents) for file in files)
    return len(paths) == len(added) and tracks <= paths <= files and inside


def publish(work: Work, folder: Path, ready_dir: Path) -> None:
    """Move one album in one step, so that nobody sees part of it. Then add its entries."""
    album = work.away / "imported" / folder
    place = json.loads((work.folder / "library.json").read_text())
    with contextlib.closing(sqlite3.connect(place["library"], timeout=60)) as real:
        rows = real.execute("SELECT path FROM items").fetchall()
    known = [os.path.join(os.fsencode(place["music"]), path) for (path,) in rows]

    def used(target: Path) -> bool:
        # An entry can outlive its file. It must not lead to the new album.
        inside = os.fsencode(target) + b"/"
        return os.path.lexists(target) or any(p.startswith(inside) for p in known)

    def move(target: Path) -> None:
        target = free_path(target, used)
        staged_root = work.folder / "manifests" / folder
        sources: Dict[Path, Path] = {}
        for root in (album, staged_root):
            if root.is_dir():
                for path in sorted(root.rglob(MANIFEST)):
                    sources[path.parent.relative_to(root)] = path
        for rel_dir, source in sorted(sources.items()):
            manifest = json.loads(source.read_text(encoding="utf-8"))
            manifest["album_dir"] = str(target / rel_dir)
            dest = album / rel_dir / MANIFEST
            # Keep interrupted writes outside the album that will be published.
            validate_flac.write_manifest(
                dest,
                json.dumps(manifest, indent=2) + "\n",
                staging_path=work.away / PUBLICATION_TEMP,
            )
        step = {"folder": str(folder), "target": str(target.relative_to(ready_dir))}
        (work.folder / "move.json").write_text(json.dumps(step))
        target.parent.mkdir(parents=True, exist_ok=True)
        album.rename(target)

    target = ready_dir / (folder if folder.name else work.record["name"])
    try:
        move(target)
    except OSError as error:
        if error.errno not in (errno.EXDEV, errno.EEXIST, errno.ENOTDIR):
            raise
        # The artist's folder is on another disk, or it is a file.
        move(ready_dir / target.name)
    update_library(work, ready_dir)


def update_library(work: Work, ready_dir: Path) -> None:
    """Add the entries of the album that moved last, unless they are there already."""
    try:
        step = json.loads((work.folder / "move.json").read_text())
    except (OSError, ValueError):
        return
    folder, target = Path(step["folder"]), ready_dir / step["target"]
    if (work.away / "imported" / folder).is_dir():
        # Revalidation may now send this album to review instead.
        (work.folder / "move.json").unlink()
        return
    place = json.loads((work.folder / "library.json").read_text())
    music = Path(place["music"])

    def moved(value: Any) -> Any:
        """Change a path in the album's folder. Leave any other value as it is."""
        if not isinstance(value, bytes):
            return value
        path = staged_path(work, value)
        if folder not in path.parents:
            return value
        path = target / path.relative_to(folder)
        if not os.path.isabs(value) and music in path.parents:
            path = path.relative_to(music)
        return os.fsencode(path)

    def add(kind: str, id: int, **changes: object) -> Optional[int]:
        row = real.execute(f"SELECT * FROM copy.{kind}s WHERE id = ?", (id,)).fetchone()
        new = {key: moved(row[key]) for key in row.keys() if key != "id"} | changes
        columns, marks = ", ".join(new), ", ".join("?" * len(new))
        added = real.execute(
            f"INSERT INTO main.{kind}s ({columns}) VALUES ({marks})", [*new.values()]
        ).lastrowid
        fields = real.execute(
            f"SELECT key, value FROM copy.{kind}_attributes WHERE entity_id = ?", (id,)
        ).fetchall()
        real.executemany(
            f"INSERT INTO main.{kind}_attributes (entity_id, key, value)"
            " VALUES (?, ?, ?)",
            [(added, key, moved(value)) for key, value in fields if key != NEW],
        )
        return added

    def remove(kind: str, id: Optional[int]) -> None:
        real.execute(f"DELETE FROM main.{kind}s WHERE id = ?", (id,))
        query = f"DELETE FROM main.{kind}_attributes WHERE entity_id = ?"
        real.execute(query, (id,))

    with contextlib.closing(
        sqlite3.connect(place["library"], timeout=60, uri=True)
    ) as real:
        real.row_factory = sqlite3.Row
        real.execute("ATTACH ? AS copy", (library_copy(work),))
        real.execute("BEGIN IMMEDIATE")
        albums: Dict[Optional[int], Optional[int]] = {None: None}
        for track in added_tracks(work):
            query = "SELECT 1 FROM main.items WHERE path = ?"
            if (
                folder not in track.path.parents
                or real.execute(query, (moved(track.stored),)).fetchone()
            ):
                continue
            if track.album not in albums:
                albums[track.album] = add("album", track.album)
            add("item", track.id, album_id=albums[track.album])
        for item, album, _ in inbox_entries(work, real):  # beets replaced its copies.
            remove("item", item)
            query = "SELECT 1 FROM main.items WHERE album_id = ?"
            if not real.execute(query, (album,)).fetchone():
                remove("album", album)
        real.commit()


@dataclass
class Placed:
    """The place that the tags of a track give it on its album."""

    audio: str
    title: str
    edition: Tuple[Optional[str], ...]
    place: Tuple[object, ...]  # Disc, track and recording. None is unknown.

    def fits(self, other: "Placed") -> bool:
        """Whether nothing that is known here is different there."""
        return all(a in (None, b) for a, b in zip(self.place, other.place))


def placed_tracks(root: Path) -> List[Placed]:
    placed = []
    for path in find_tracks(root):
        try:
            _, raw = validate_flac.read_flac_metadata(path, require_comments=False)
            audio = validate_flac.audio_sha256(path)
        except ValueError:  # The validator reports it.
            continue
        fields, _ = validate_flac.normalize_fields(raw)
        tags = {key: values[0] for key, values in fields.items()}
        disc, track = (
            validate_flac.parse_position(tags.get(key, ""))
            for key in ("DISCNUMBER", "TRACKNUMBER")
        )
        edition = tags.get("MUSICBRAINZ_ALBUMID"), tags.get("ALBUM")
        place = disc, track, tags.get("MUSICBRAINZ_TRACKID")
        placed.append(Placed(audio, tags.get("TITLE", ""), edition, place))
    return placed


def unsure_titles(dropped: List[Placed], imported: List[Placed]) -> str:
    """Say which tracks share a title and can be in each other's place, if any.

    beets then has little to tell them apart, and any order of them passes validation. So
    the tags of the dropped file must fit the place that it got, and no other place that a
    track with that title got. Tracks with the same audio can trade places, but each of
    their dropped files confirms only one place.
    """
    sources: Dict[str, List[int]] = {}
    for index, track in enumerate(dropped):
        sources.setdefault(track.audio, []).append(index)

    def titles(track: Placed) -> Set[str]:
        same = [track, *(dropped[index] for index in sources.get(track.audio, []))]
        return {one.title.casefold() for one in same if one.title}

    candidates: Dict[int, List[int]] = {}  # The dropped files that fit each place.
    confirmed: Dict[int, int] = {}  # The place that each dropped file confirms.

    def confirm(place: int, tried: Set[int]) -> bool:
        """Give the place a dropped file, if need be by moving another place to a new one."""
        for source in candidates[place]:
            if source not in tried:
                tried.add(source)
                if source not in confirmed or confirm(confirmed[source], tried):
                    confirmed[source] = place
                    return True
        return False

    unsure = []
    for place, track in enumerate(imported):
        others = [
            other
            for other in imported
            if other.audio != track.audio
            and other.edition == track.edition
            and titles(other) & titles(track)
        ]
        candidates[place] = [
            source
            for source in sources.get(track.audio, [])
            if dropped[source].fits(track)
            and not any(dropped[source].fits(other) for other in others)
        ]
        if others and not confirm(place, set()):
            disc, number, _ = track.place
            unsure.append(f'"{track.title}" as disc {disc} track {number}')
    if not unsure:
        return ""
    return (
        "This album has repeated titles, and the tags of the dropped files do not confirm "
        f"where beets put them: {', '.join(sorted(unsure))}. Nothing was changed. Check "
        "DISCNUMBER, TRACKNUMBER and any MUSICBRAINZ_TRACKID of these files. Then rename "
        "the folder and drop it again."
    )


def discard_attempt(work: Work) -> None:
    """Release an unfinished import's copies. The dropped album is still intact."""
    delete_copy(work.away / "source")
    delete_copy(work.away / "importing")
    delete_copy(work.folder / "library.db")


def import_copy(work: Work, beets_config: Path, library: Path) -> str:
    """Let beets import a copy of the album. Return what went wrong, if anything."""
    discard_attempt(work)
    source, importing = retry_source(work), work.away / "importing"

    def useless_links(folder: str, names: List[str]) -> List[str]:
        """List the links that lead nowhere, or back to a folder above them."""
        above = {os.path.realpath(p) for p in (folder, *Path(folder).parents)}
        paths = [os.path.join(folder, name) for name in names]
        real = [os.path.realpath(path) for path in paths]
        return [n for n, r in zip(names, real) if r in above or not os.path.exists(r)]

    try:
        taken, disk = taken_album(work), work.away.parent
        copy_folder(taken, taken, source, disk, ignore=useless_links)
        make_writable(source)
        copied = [path for path in source.rglob("*") if path.is_file()]
        files = {str(path.relative_to(source)): digest_of(path) for path in copied}
        (work.folder / "files.json").write_text(json.dumps(files))
        dropped = placed_tracks(source)
    except OSError as error:
        if is_full(error):
            raise
        discard_attempt(work)
        return f"The album could not be copied: {error}"
    with contextlib.closing(sqlite3.connect(library)) as own:
        # beets replaces an entry when it imports a file with the same path.
        for item, _, name in inbox_entries(work, own):
            path = os.fsencode(source / name)
            own.execute("UPDATE items SET path = ? WHERE id = ?", (path, item))
        own.commit()
    need = library.stat().st_size
    if need > shutil.disk_usage(work.folder).free:
        discard_attempt(work)
        raise AlbumWaits(
            taken,
            f"The disk with {work.folder.parent} has no room for the library copy, "
            f"which needs {math.ceil(need / 2**20)} MiB. Make room there.",
        )
    importing.mkdir()
    attempt = json.loads((work.folder / "library.json").read_text())["attempt"]
    beet = ["beet", "-c", str(beets_config), "-d", str(importing), "-l", str(library)]
    proc = subprocess.run(
        [*beet, "import", "-q", "--set", f"{NEW}={attempt}", str(source)],
        capture_output=True,
        text=True,
        errors="backslashreplace",
        pass_fds=[work.lock.fileno()],
    )
    if proc.returncode != 0:
        discard_attempt(work)
        detail = f"{proc.stderr.rstrip()}\n{proc.stdout}".strip()
        return f"beets exited {proc.returncode}: {detail}"
    try:
        # Check this before the library is saved, so that a saved one is always of a sure import.
        unsure = unsure_titles(dropped, placed_tracks(importing))
        if unsure:
            discard_attempt(work)
            return unsure
        with contextlib.closing(sqlite3.connect(library)) as own:
            has_added = own.execute(
                "SELECT 1 FROM items JOIN item_attributes ON entity_id = items.id"
                " WHERE key = ? LIMIT 1",
                (NEW,),
            ).fetchone()
        if not has_added:
            left = any(not path.is_dir() for path in importing.rglob("*"))
            discard_attempt(work)
            if left:
                return "The files that beets moved do not match its library."
            return SKIPPED if find_tracks(taken_album(work)) else ""
        shutil.copy(library, work.folder / "library.db")
        if not library_matches_files(work):
            discard_attempt(work)
            return "The files that beets moved do not match its library."
        normalize_retry_source(work)
        importing.rename(work.away / "imported")
    except (OSError, sqlite3.Error) as error:
        if is_full(error) and not beets_was_done(work):
            discard_attempt(work)
            next_retry(work)
        raise
    return ""


def library_is_saved(work: Work) -> bool:
    """Whether the whole library of the last import is saved.

    That is the last step before the rename to imported. A stop can leave a part of the
    library, or an older one.
    """
    attempt = json.loads((work.folder / "library.json").read_text())["attempt"]
    with contextlib.closing(sqlite3.connect(library_copy(work), uri=True)) as copy:
        query = "SELECT * FROM pragma_page_count, pragma_page_size"
        pages, size = copy.execute(query).fetchone()
        faults = copy.execute("PRAGMA integrity_check").fetchall()
        query = "SELECT DISTINCT value FROM item_attributes WHERE key = ?"
        attempts = copy.execute(query, (NEW,)).fetchall()
    # SQLite reads zeros where the last page ends too early, and can find no fault in it.
    whole = pages * size == (work.folder / "library.db").stat().st_size
    return whole and faults == [("ok",)] and attempts == [(attempt,)]


def has_each_recording(work: Work) -> bool:
    """Whether the album did not change, and its copies have each recording as often."""
    taken = taken_album(work)
    files = json.loads((work.folder / "files.json").read_text())
    if changed_tracks(work, taken):
        return False
    if any(digest_of(taken / name) != files[name] for name in files):
        return False
    dropped = [taken / name for name in files if name.lower().endswith(".flac")]
    copies = find_tracks(work.away / "importing") + find_tracks(copied_album(work))
    before, now = (
        sorted(map(validate_flac.audio_sha256, tracks)) for tracks in (dropped, copies)
    )
    return before == now


def beets_was_done(work: Work) -> bool:
    """Whether a stop came after the import, but before is_imported could tell.

    beets would skip the album now, because its history has it. Without proof, the import
    still starts again.
    """
    try:
        saved = library_is_saved(work) and library_matches_files(work)
        return saved and has_each_recording(work)
    except (OSError, ValueError, KeyError, sqlite3.Error):
        return False


def changed_tracks(work: Work, root: Path) -> List[Path]:
    """List the tracks under root that are not what the watcher copied for beets."""
    digests = json.loads((work.folder / "files.json").read_text())
    tracks = find_tracks(root)
    return [t for t in tracks if digest_of(t) != digests.get(str(t.relative_to(root)))]


def keep_original(work: Work) -> None:
    """Set the album aside. First add the tracks that changed to what beets left."""
    taken, left = taken_album(work), copied_album(work)
    for track in changed_tracks(work, taken):
        target = left / track.relative_to(taken)
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(track, target)
    set_aside(taken, work.record["name"], taken.parent)


def has_pending_move_under(needs_review_dir: Path, root: Path) -> bool:
    normalized = Path(os.path.normpath(root))
    return any(
        move.away == normalized or normalized in move.away.parents
        for move in unfinished_work(needs_review_dir, MOVE)
    )


def has_pending_ready_work_under(
    ready_dir: Path, needs_review_dir: Path, inbox_dir: Path, root: Path
) -> bool:
    """Whether root holds a waiting review move or a pending library update target."""
    if has_pending_move_under(needs_review_dir, root):
        return True
    normalized = Path(os.path.normpath(root))
    for work in unfinished_work(inbox_dir, IMPORT):
        try:
            step = json.loads((work.folder / "move.json").read_text())
            target = Path(os.path.normpath(ready_dir / step["target"]))
        except (OSError, ValueError, KeyError, TypeError):
            continue
        if target == normalized or normalized in target.parents:
            return True
    return False


def validate_imported(
    work: Work, folder: Path, album: Path, validator_path: Path
) -> str:
    staged_root = work.folder / "manifests" / folder
    tmp = work.folder / "manifest.tmp"
    errors: List[str] = []
    # A stop can leave manifests in either location for an older set of tracks.
    delete_copy(staged_root)
    for manifest in album.rglob(MANIFEST):
        manifest.unlink()
    subfolders = sorted({track.parent for track in find_tracks(album)})
    validate_whole_album = subfolders != [album]
    if validate_whole_album:
        # Per-folder manifests are published separately, but totals describe the album.
        tmp.unlink(missing_ok=True)
        error = run_validator(album, validator_path, tmp, work.lock)
        tmp.unlink(missing_ok=True)
        if error:
            errors.append(error)
    for sub in subfolders if not errors else []:
        staged = staged_root / sub.relative_to(album) / MANIFEST
        staged.parent.mkdir(parents=True, exist_ok=True)
        tmp.unlink(missing_ok=True)
        error = run_validator(
            sub,
            validator_path,
            tmp,
            work.lock,
            album_scope_checked=validate_whole_album,
        )
        if error:
            tmp.unlink(missing_ok=True)
            errors.append(error)
        else:
            tmp.replace(staged)
    if errors:
        delete_copy(staged_root)
        return "\n".join(errors)
    return ""


def finish_import(
    work: Work, needs_review_dir: Path, validator_path: Path, error: str = ""
) -> int:
    """Publish what beets imported, and set the original aside. The rest goes to review.

    Return how many albums failed validation.
    """
    taken, imported = taken_album(work), work.away / "imported"
    name, ready_dir, failures = work.record["name"], work.away.parent, 0
    rest, old = taken, work.folder.parent / name
    if is_imported(work):
        update_library(work, ready_dir)
        added = added_tracks(work)
        for folder in album_folders(added):
            album = imported / folder
            if not album.is_dir():
                continue
            reason = validate_imported(work, folder, album, validator_path)
            if not reason:
                # Recovery validates the current files, but beets saved its paths earlier.
                paths = {
                    imported / track.path
                    for track in added
                    if folder in track.path.parents
                }
                if not set(find_tracks(album)) <= paths or any(
                    not path.is_file() for path in paths
                ):
                    reason = "The staged track paths no longer match the beets library."
            if reason:
                failures += 1
                move_to_needs_review(
                    album, needs_review_dir, reason, folder.name or name
                )
            else:
                publish(work, folder, ready_dir)
        if added:
            if os.path.lexists(taken):
                keep_original(work)
            rest = old = copied_album(work)
        else:
            delete_copy(work.away / "source")
        tracks = find_tracks(rest)
        if tracks:
            changed = added and changed_tracks(work, rest) == tracks
            error = CHANGED if changed else SKIPPED
    else:
        discard_attempt(work)
    if error:
        move_to_needs_review(rest, needs_review_dir, error, name, old)
    elif os.path.lexists(taken):
        taken.rename(free_path(old))
    if has_pending_move_under(needs_review_dir, work.away):
        return failures + 1
    for copies in (
        "source",
        "importing",
        "imported",
    ):  # What is left in them.
        delete_copy(work.away / copies)
    end_work(work)
    return failures


def import_album(
    work: Work,
    beets_config: Path,
    needs_review_dir: Path,
    validator_path: Path,
    settle_seconds: float,
) -> int:
    """Import the album that the watcher took. After a stop, go on or start again.

    The files that someone dropped stay as they are until beets has imported a copy of
    all of them, so starting again needs nothing from the first try.
    """
    known, failed = "", work.folder / "reason"
    unfinished = not is_imported(work) and find_tracks(taken_album(work))
    if unfinished and failed.exists():  # The album waits to go to review.
        known = failed.read_text(encoding="utf-8")
    error = known
    if unfinished and not known:
        if not folder_is_settled(taken_album(work), settle_seconds):
            return 0  # Someone is still writing it. The next pass looks again.
        print(f"[INBOX] Processing {work.record['name']} via beets + AcoustID...")
        with tempfile.TemporaryDirectory(prefix="nntune-") as temp:
            library = Path(temp) / "library.db"
            try:
                error = copy_library(beets_config, work.folder, library)
                error = error or import_copy(work, beets_config, library)
            except (OSError, sqlite3.Error) as why:
                if is_full(why) and not beets_was_done(work):
                    discard_attempt(work)
                raise
            if error:
                discard_attempt(work)
    if error and error != known:
        # Save the reason now so a stop or wait never makes beets try again.
        tmp = work.folder / "reason.tmp"
        try:
            tmp.write_text(error, encoding="utf-8")
            tmp.replace(failed)
        except OSError as write_error:
            if not is_full(write_error):
                raise
            tmp.unlink(missing_ok=True)
    return finish_import(work, needs_review_dir, validator_path, error)


def run_validator(
    album_dir: Path,
    validator_path: Path,
    manifest_path: Optional[Path] = None,
    lock: Optional[IO[str]] = None,
    waiting: Iterable[Path] = (),
    *,
    album_scope_checked: bool = False,
) -> Optional[str]:
    command = [sys.executable, str(validator_path), "--fix-multivalue"]
    if album_scope_checked:
        command.append("--album-scope-checked")
    if manifest_path is not None:
        command += ["--manifest", str(manifest_path)]
    for folder in waiting:
        if album_dir in folder.parents:
            command += ["--exclude-dir", str(folder)]
    command.append(str(album_dir))
    # If only the watcher stops, the next one waits until this validator is done too.
    held = [lock.fileno()] if lock else []
    proc = subprocess.run(
        command,
        capture_output=True,
        text=True,
        errors="backslashreplace",
        pass_fds=held,
    )
    if proc.returncode == 75:
        detail = (proc.stderr or proc.stdout).strip()
        raise OSError(errno.ENOSPC, detail or "No space left on device")
    if proc.returncode != 0:
        detail = (proc.stderr or proc.stdout).strip()
        return f"NNTune validation failed:\n{detail}"
    return None


def invalid_albums(
    root: Path,
    validator_path: Path,
    waiting: Iterable[Path] = (),
    settle_seconds: float = 0,
    *,
    waits: Callable[[], contextlib.AbstractContextManager[None]],
    moved: Collection[Path] = (),
) -> Iterator[tuple[Path, str, TrackSnapshot | None]]:
    """Validate each folder that has no manifest yet. List the ones that fail, and why.

    The caller records completed review moves in moved between iterations.
    Skip the folders in waiting. An album or a copy in those belongs to unfinished work.
    Skip a folder that someone is still writing too. A manifest of the first tracks would
    stay, because the watcher does not look at an album again once it has one.
    """
    waiting_set = waiting if isinstance(waiting, set) else set(waiting)
    excluded = waiting_set | originals(root)
    deferred: Set[Path] = set()
    for pending in root.rglob(READY_PUBLICATION):
        if excluded.isdisjoint(pending.parents):
            with waits():
                recover_ready_publication(pending)
                continue
            target = (
                pending.parent.parent
                if pending.parent != root and pending.parent.parent != root
                else pending.parent
            )
            deferred.add(target)
    checks: dict[Path, TrackCheck | SiblingCheck | ChildCheck] = {}
    albums = ready_albums(root, waiting_set | deferred, settle_seconds, checks=checks)
    # A review move can remove a failed sibling before the parent's final check.
    after_review = {c.folder for p, c in checks.items() if p != c.folder}
    for folder in sorted(albums, key=lambda p: (p in after_review, p)):
        skip = waiting_set | deferred
        if not {folder, *folder.parents}.isdisjoint(skip):
            continue
        if not folder.is_dir():  # It can have gone to review with the folder above it.
            continue
        if folder == root:
            # ready/ holds albums; loose tracks here must not be validated as one.
            yield folder, "loose files are not in an album folder", None
            continue
        # A review earlier in this pass can leave an original inside this album.
        skip.update(originals(folder))
        # Validation reads a whole album. A shared parent only contributes its own files.
        if not folder_is_settled(
            folder,
            settle_seconds,
            ignore_partial_manifest=True,
            excluded=skip,
            shared_parents=tuple(p for p in folder.parents if root in p.parents),
        ):
            deferred.add(folder)  # Nested tracks wait with their album.
            continue
        check = checks.get(folder)
        grouped = isinstance(check, GroupedCheck)
        guarded = grouped or isinstance(check, ChildCheck)
        checked_tracks = None
        error = None
        with waits():
            if guarded:
                checked_tracks = track_snapshot(folder)
            if (guarded and checked_tracks is None) or (
                check and not check.unchanged(moved)
            ):
                deferred.add(folder)
                continue
            if checked_tracks is not None:

                def unchanged() -> bool:
                    if isinstance(check, ChildCheck):
                        return check.unchanged(moved, checked_tracks=checked_tracks)
                    return track_snapshot(folder) == checked_tracks

                error = validate_ready_discs(
                    folder, validator_path, skip, checked_tracks, unchanged
                )
            else:
                error = run_validator(folder, validator_path, waiting=skip) or ""
        if error is None:
            deferred.add(folder)
        elif error:
            yield folder, error, checked_tracks if grouped else None


def process_once(
    inbox_dir: Path,
    ready_dir: Path,
    needs_review_dir: Path,
    beets_config: Path,
    validator_path: Path,
    skip_beets: bool,
    settle_seconds: float,
) -> int:
    failures = 0

    @contextlib.contextmanager
    def waits() -> Iterator[None]:
        """Let an album wait where it is if it cannot go on. The others go on."""
        nonlocal failures
        try:
            yield
        except AlbumWaits as why:
            failures += 1
            print(f"[WAIT] {why}")
        except (OSError, sqlite3.Error) as error:
            if not is_full(error):
                raise
            failures += 1
            print(f"[WAIT] A disk is full, so an album waits. Make room. ({error})")

    for d in (inbox_dir, ready_dir, needs_review_dir):
        with waits():
            d.mkdir(parents=True, exist_ok=True)
            continue
        return 1
    waiting_for_review = set()
    for work in unfinished_work(needs_review_dir, MOVE):
        with waits():
            finish_move(work)
            continue
        # A waiting move can still hold tracks inside an import's working folder.
        waiting_for_review.update(work.away.parents)
    for work in unfinished_work(inbox_dir, IMPORT):
        if work.away in waiting_for_review:
            continue
        with waits():
            keep_taken_links(work)
            if not is_imported(work) and beets_was_done(work):
                normalize_retry_source(work)
                (work.away / "importing").rename(work.away / "imported")
            if skip_beets:
                failures += finish_import(work, needs_review_dir, validator_path)
            else:
                failures += import_album(
                    work, beets_config, needs_review_dir, validator_path, settle_seconds
                )

    if not skip_beets:
        for item in sorted(inbox_dir.iterdir()):
            if item.name.startswith("."):
                continue
            loose = item.is_file() and item.suffix.lower() == ".flac"
            if not loose and not item.is_dir():
                continue
            if not loose and not find_tracks(item):  # Left of an album, or new.
                with contextlib.suppress(OSError):  # It is not empty, or gone.
                    if time.time() - item.stat().st_mtime > settle_seconds:
                        item.rmdir()
                continue
            if not loose and not folder_is_settled(item, settle_seconds):
                continue
            record = {"name": item.stem if loose else item.name}
            with waits():
                check_links(item, item, IMPORT)
                with start_work(IMPORT, inbox_dir, ready_dir, record) as work:
                    # From here on, whatever has the old name is a new album.
                    taken = taken_album(work)
                    if loose:
                        taken.mkdir()
                        taken /= item.name
                        if item.is_symlink():  # It will be one folder deeper.
                            link = os.path.join(os.pardir, os.readlink(item))
                            (work.folder / "loose").symlink_to(link)
                    item.rename(taken)
                    keep_taken_links(work)
                    failures += import_album(
                        work,
                        beets_config,
                        needs_review_dir,
                        validator_path,
                        settle_seconds,
                    )

    unfinished = ((needs_review_dir, MOVE), (inbox_dir, IMPORT))
    waiting = {w.away for place in unfinished for w in unfinished_work(*place)}
    moved: set[Path] = set()
    for album_dir, err, checked_tracks in invalid_albums(
        ready_dir, validator_path, waiting, settle_seconds, waits=waits, moved=moved
    ):
        if album_dir == ready_dir:
            failures += 1
            # This folder holds the other albums, and under Docker it is a mount.
            print(f"[REVIEW] Put the loose files in {ready_dir} in a folder ({err})")
        elif has_pending_ready_work_under(
            ready_dir, needs_review_dir, inbox_dir, album_dir
        ):
            failures += 1
            print(f"[WAIT] {album_dir} waits for unfinished work inside it.")
            waiting.add(album_dir)
        else:
            with waits():
                reviewed = move_to_needs_review(
                    album_dir, needs_review_dir, err, checked_tracks=checked_tracks
                )
                if reviewed:
                    moved.add(album_dir)
                if reviewed is not None:
                    failures += 1
                    continue
            # If the album is still in ready, its subfolders must wait too.
            waiting.add(album_dir)

    return 1 if failures else 0


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Watch the inbox/ FLAC drop folder and prepare albums for NNTune."
    )
    parser.add_argument(
        "--data-dir",
        type=Path,
        default=Path("/data"),
        help="Root containing inbox/ready/needs-review",
    )
    parser.add_argument("--beets-config", type=Path, default=DEFAULT_BEETS_CONFIG)
    parser.add_argument("--validator", type=Path, default=DEFAULT_VALIDATOR)
    parser.add_argument(
        "--skip-beets",
        action="store_true",
        help="Skip beets stage and validate ready/ directly",
    )
    parser.add_argument("--once", action="store_true", help="Run one pass and exit")
    parser.add_argument(
        "--interval", type=float, default=10.0, help="Poll interval in seconds"
    )
    parser.add_argument(
        "--settle-seconds",
        type=float,
        default=5.0,
        help="Seconds of quiet before importing dropped files",
    )
    args = parser.parse_args()

    root = args.data_dir.resolve()

    while True:
        rc = process_once(
            inbox_dir=root / "inbox",
            ready_dir=root / "ready",
            needs_review_dir=root / "needs-review",
            beets_config=args.beets_config.resolve(),
            validator_path=args.validator.resolve(),
            skip_beets=args.skip_beets,
            settle_seconds=args.settle_seconds,
        )
        if args.once:
            return rc
        time.sleep(args.interval)


if __name__ == "__main__":
    # A name that is not UTF-8 must not stop the program when it is printed.
    sys.stdout.reconfigure(errors="backslashreplace")
    sys.exit(main())
