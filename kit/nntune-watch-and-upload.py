#!/usr/bin/env python3
from __future__ import annotations

import argparse
import contextlib
import errno
import fcntl
import filecmp
import importlib.util
import json
import os
import re
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Dict, IO, Iterator, List, Optional, Tuple

SCRIPT_DIR = Path(__file__).resolve().parent
DEFAULT_VALIDATOR = SCRIPT_DIR / "nntune-validate-flac.py"
DEFAULT_BEETS_CONFIG = SCRIPT_DIR / "beets-config.yaml"
MANIFEST = "nntune-manifest.json"
REASON = ".nntune-reason.txt"
RECORD = "record.json"
MOVE = ".nntune-move-"
IMPORT = ".nntune-import-"
FIELDS = {
    MOVE: {"folder", "away", "name", "source", "reason"},
    IMPORT: {"folder", "away", "name", "files"},
}
NEW = (
    "nntune_new"  # beets sets this field on what it imports. It never leaves the copy.
)
TABLES = {"items", "albums", "item_attributes", "album_attributes", "migrations"}

spec = importlib.util.spec_from_file_location("nntune_validate_flac", DEFAULT_VALIDATOR)
validate_flac = sys.modules[spec.name] = importlib.util.module_from_spec(spec)
spec.loader.exec_module(validate_flac)


def folder_is_settled(folder: Path, settle_seconds: float) -> bool:
    now = time.time()
    for item in folder.rglob("*"):
        if item.is_file() and (now - item.stat().st_mtime) < settle_seconds:
            return False
    return True


@dataclass
class Work:
    """Two folders for one move or import, one on each side of it.

    The watcher makes both folders itself, and nothing else writes in them. That is the
    only proof that a file is its own, so it deletes nothing outside them. A name or
    matching content proves nothing, because a person can have the same file.
    """

    folder: Path  # Holds the record. Without a complete one, the folder is left alone.
    away: Path
    record: dict
    lock: IO[str]  # beets holds it too, in case only the watcher stops.


@contextlib.contextmanager
def start_work(
    kind: str, parent: Path, away_parent: Path, record: dict
) -> Iterator[Work]:
    with contextlib.ExitStack() as undo:  # A full disk must not leave folders behind.
        folder = Path(tempfile.mkdtemp(prefix=kind, dir=parent))
        undo.callback(shutil.rmtree, folder)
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
    for name in ("copy", "reason", "move.json", "library.json", "library.db"):
        delete(entries(work.folder / name))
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


def in_copy(root: Path, copy: Path) -> List[Path]:
    return [p for p in entries(root) if same_entry(p, copy / p.relative_to(root))]


def delete(listed: List[Path]) -> None:
    for entry in listed:
        if entry.is_dir() and not entry.is_symlink():
            with contextlib.suppress(OSError):  # Something new arrived in the folder.
                entry.rmdir()
        else:
            entry.unlink()


def finish_move(work: Work) -> bool:
    """Carry on from any step. The folder has the album once it has all of it."""
    source = Path(os.path.normpath(work.folder.parent / work.record["source"]))
    taken, album = work.away / "album", work.folder / "album"
    copied = None
    if os.path.lexists(taken) and not os.path.lexists(album):
        try:
            taken.rename(album)
        except OSError as error:
            if error.errno != errno.EXDEV:
                raise
            # Docker mounts each folder separately, so the album has to be copied.
            copy = work.folder / "copy"
            delete(entries(copy))
            if taken.is_symlink():
                copy.symlink_to(os.readlink(taken))
            else:
                shutil.copytree(taken, copy, symlinks=True)
            copied = in_copy(taken, copy)
            if len(copied) == len(entries(taken)):
                copy.rename(album)
    if os.path.lexists(album):
        delete(in_copy(taken, album) if copied is None else copied)
    if os.path.lexists(taken):  # Someone was still writing in it.
        taken.rename(free_path(source))
    if not os.path.lexists(album):
        end_work(work)
        return False
    if album.is_dir():
        reason, target = work.folder / "reason", album / REASON
        reason.write_text(work.record["reason"], encoding="utf-8")
        if os.path.lexists(target) and not same_entry(reason, target):
            target.rename(free_path(target))
        if not os.path.lexists(target):
            shutil.move(str(reason), str(target))
    album.rename(free_path(work.folder.parent / work.record["name"]))
    end_work(work)
    return True


def move_to_needs_review(
    src: Path, needs_review_dir: Path, reason: str, name: str = ""
) -> None:
    name = name or src.name
    record = {
        "name": name,
        "source": os.path.relpath(src, needs_review_dir),
        "reason": reason.strip() + "\n",
    }
    with start_work(MOVE, needs_review_dir, src.parent, record) as work:
        # From here on, whatever has the old name is a new album.
        src.rename(work.away / "album")
        if finish_move(work):
            print(f"[REVIEW] Moved {name} -> {needs_review_dir} ({reason})")
        else:
            print(f"[REVIEW] {name} changed during the move. Trying again.")


def find_tracks(root: Path) -> List[Path]:
    return sorted(
        p for p in root.rglob("*") if p.is_file() and p.suffix.lower() == ".flac"
    )


def unpublished(ready_dir: Path) -> List[Path]:
    return [p for p in find_tracks(ready_dir) if not (p.parent / MANIFEST).exists()]


def audio_of(track: Path) -> str:
    """Hash the audio, which stays the same when beets changes the tags."""
    if track.suffix.lower() == ".flac" and track.is_file():
        with contextlib.suppress(ValueError):  # beets cannot match a broken FLAC.
            return validate_flac.audio_sha256(track)
    return ""


def undo_import(work: Work) -> Tuple[Path, List[str]]:
    """Put back what beets had moved. Return the album and the files it still lacks."""
    files = work.record["files"]
    album = work.folder.parent / work.record["name"]
    there = {n: a for n, a in files.items() if a and os.path.lexists(album / n)}
    if any(audio_of(album / name) != audio for name, audio in there.items()) or (
        not there and find_tracks(album)
    ):
        # A different album has this name now, so keep the two apart.
        album = add_to_name(album, f"-{work.folder.name[-8:]}")
    moved: Dict[str, List[Path]] = {}
    for track in find_tracks(work.away / "importing"):
        moved.setdefault(audio_of(track), []).append(track)
    for audio in set(files.values()) - {""}:
        originals = [album / name for name in files if files[name] == audio]
        # Two tracks can have the same audio, so start with one that is not back yet.
        tracks = moved.get(audio, [])
        tracks.sort(key=lambda track: same_as_any(track, originals))
        for original in originals:
            if tracks and not os.path.lexists(original):
                original.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(tracks[0], work.folder / "copy")
                shutil.move(str(work.folder / "copy"), str(original))
                tracks.pop(0).unlink()
        delete([track for track in tracks if same_as_any(track, originals)])
    return album, [name for name in files if not os.path.lexists(album / name)]


def same_as_any(track: Path, others: List[Path]) -> bool:
    return any(same_entry(track, other) for other in others)


def copy_library(beets_config: Path, folder: Path, copy: Path) -> str:
    """Give beets a copy of its library to work on. Return what is wrong, if anything.

    An entry in the real library must never lead to another recording. The final path of
    an album is not known until beets is done, so its entries stay in the copy until then.
    """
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
    place = {"library": library, "music": music}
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
        for path in album.rglob(MANIFEST):
            manifest = json.loads(path.read_text(encoding="utf-8"))
            manifest["album_dir"] = str(target / path.parent.relative_to(album))
            validate_flac.write_manifest(path, json.dumps(manifest, indent=2) + "\n")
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
        return  # The watcher stopped before the move.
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
        # A stop of an older version left entries for the files in the inbox. beets
        # replaces those when it imports the files again.
        for name in work.record["files"]:
            path = work.folder.parent / work.record["name"] / name
            either = (os.fsencode(path), os.fsencode(os.path.relpath(path, music)))
            query = "SELECT id, album_id FROM main.items WHERE path IN (?, ?)"
            for item, album in real.execute(query, either).fetchall():
                remove("item", item)
                query = "SELECT 1 FROM main.items WHERE album_id = ?"
                if not real.execute(query, (album,)).fetchone():
                    remove("album", album)
        real.commit()


def finish_import(
    work: Work, needs_review_dir: Path, validator_path: Path, error: str = ""
) -> int:
    """Publish what beets finished. Otherwise put the album back or send it to review.

    Return how many albums failed validation.
    """
    importing, imported = work.away / "importing", work.away / "imported"
    name, ready_dir, failures = work.record["name"], work.away.parent, 0
    if (work.folder / "move.json").exists() or imported.is_dir():
        update_library(work, ready_dir)
        for folder in album_folders(added_tracks(work)):
            album = imported / folder
            if not album.is_dir():
                continue
            reason = "\n".join(err for _, err in invalid_albums(album, validator_path))
            if reason:
                failures += 1
                move_to_needs_review(
                    album, needs_review_dir, reason, folder.name or name
                )
            else:
                publish(work, folder, ready_dir)
        delete([path for path in entries(imported) if path.is_dir()])
    elif importing.is_dir():
        files = work.record["files"]
        album, missing = undo_import(work)
        if missing:
            error += "\nThe import was stopped, and these files are missing:\n"
            error += "\n".join(missing)
        if error and len(missing) < len(files):
            move_to_needs_review(album, needs_review_dir, error)
        left = [path for path in importing.rglob("*") if not path.is_dir()]
        if (missing and left) or find_tracks(importing):
            # One of these can be what the album lacks, such as a half-written track.
            # A track can also have tags that its replacement in the inbox does not have.
            reason = error or "The import was stopped, and these files are left over."
            move_to_needs_review(importing, needs_review_dir, reason, name)
        delete(entries(importing))  # The album has all of its files without these.
    end_work(work)
    return failures


def run_beets_on_album(
    album_dir: Path,
    beets_config: Path,
    ready_dir: Path,
    needs_review_dir: Path,
    validator_path: Path,
) -> Tuple[Optional[str], int]:
    """Return why the album is still in the inbox, and how many albums failed validation."""
    if not beets_config.is_file():
        return f"Missing beets config: {beets_config}", 0
    files = {
        str(path.relative_to(album_dir)): audio_of(path)
        for path in sorted(album_dir.rglob("*"))
        if path.is_symlink() or not path.is_dir()
    }
    record = {"name": album_dir.name, "files": files}
    with (
        start_work(IMPORT, album_dir.parent, ready_dir, record) as work,
        tempfile.TemporaryDirectory(prefix="nntune-") as temp,
    ):
        library = Path(temp) / "library.db"
        error = copy_library(beets_config, work.folder, library)
        if error:
            end_work(work)
            return error, 0
        importing = work.away / "importing"
        importing.mkdir()
        beet = ["beet", "-c", str(beets_config), "-d", str(importing)]
        beet += ["-l", str(library)]
        proc = subprocess.run(
            [*beet, "import", "-q", "--set", f"{NEW}=1", str(album_dir)],
            capture_output=True,
            text=True,
            pass_fds=[work.lock.fileno()],
        )
        if proc.returncode != 0:
            error = f"beets exited {proc.returncode}: {(proc.stderr or proc.stdout).strip()}"
        else:
            shutil.copy(library, work.folder / "library.db")
            if library_matches_files(work):
                importing.rename(work.away / "imported")
            else:
                error = "The files that beets moved do not match its library."
        failures = finish_import(work, needs_review_dir, validator_path, error)
    if list(album_dir.rglob("*.flac")):
        return (
            "beets skipped auto-tagging (ambiguous match or missing AcoustID key/match). "
            "Tag manually with MusicBrainz Picard or `beet import` interactively."
        ), failures
    return None, failures


def run_validator(album_dir: Path, validator_path: Path) -> Optional[str]:
    proc = subprocess.run(
        [sys.executable, str(validator_path), "--fix-multivalue", str(album_dir)],
        capture_output=True,
        text=True,
    )
    if proc.returncode != 0:
        detail = (proc.stderr or proc.stdout).strip()
        return f"NNTune validation failed:\n{detail}"
    return None


def invalid_albums(root: Path, validator_path: Path) -> Iterator[Tuple[Path, str]]:
    """Validate each folder that has no manifest yet. List the ones that fail, and why."""
    for folder in sorted({track.parent for track in unpublished(root)}):
        if folder.is_dir():  # It can have gone to review with the folder above it.
            error = run_validator(folder, validator_path)
            if error:
                yield folder, error


def process_once(
    inbox_dir: Path,
    ready_dir: Path,
    needs_review_dir: Path,
    beets_config: Path,
    validator_path: Path,
    skip_beets: bool,
    settle_seconds: float,
) -> int:
    for d in (inbox_dir, ready_dir, needs_review_dir):
        d.mkdir(parents=True, exist_ok=True)
    for work in unfinished_work(needs_review_dir, MOVE):
        finish_move(work)
    failures = 0
    for work in unfinished_work(inbox_dir, IMPORT):
        failures += finish_import(work, needs_review_dir, validator_path)

    if not skip_beets:
        for item in sorted(inbox_dir.iterdir()):
            if item.name.startswith("."):
                continue
            if item.is_file() and item.suffix.lower() == ".flac":
                wrapped = inbox_dir / item.stem
                suffix = 1
                while os.path.lexists(wrapped / item.name) or (
                    os.path.lexists(wrapped) and not wrapped.is_dir()
                ):
                    wrapped = inbox_dir / f"{item.stem}-{suffix}"
                    suffix += 1
                wrapped.mkdir(exist_ok=True)
                shutil.move(str(item), str(wrapped / item.name))
                item = wrapped
            if not item.is_dir():
                continue
            if not folder_is_settled(item, settle_seconds):
                continue
            print(f"[INBOX] Processing {item.name} via beets + AcoustID...")
            err, failed = run_beets_on_album(
                item, beets_config, ready_dir, needs_review_dir, validator_path
            )
            failures += failed
            if err:
                move_to_needs_review(item, needs_review_dir, err)
            elif item.is_dir() and not any(item.iterdir()):
                item.rmdir()

    for album_dir, err in invalid_albums(ready_dir, validator_path):
        failures += 1
        if album_dir == ready_dir:
            # This folder holds the other albums, and under Docker it is a mount.
            print(f"[REVIEW] Put the loose files in {ready_dir} in a folder ({err})")
        else:
            move_to_needs_review(album_dir, needs_review_dir, err)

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
    sys.exit(main())
