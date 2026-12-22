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
ORIGINALS = ".nntune-originals"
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


def folder_is_settled(folder: Path, settle_seconds: float) -> bool:
    now = time.time()
    for item in folder.rglob("*"):
        if item.is_file() and (now - item.stat().st_mtime) < settle_seconds:
            return False
    return True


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
    lock: IO[str]  # beets holds it too, in case only the watcher stops.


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
    names = ("copy", "reason", "move.json", "library.json", "library.db", "files.json")
    for name in names:
        delete_copy(work.folder / name)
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


def set_aside(album: Path, parent: Path, name: str) -> None:
    """Keep what someone dropped, once the watcher has its own copy.

    A program can have a file open and write to it at any time. No check and no pause can
    rule that out. After a rename such a write is still kept, but not after a deletion.
    """

    def used(path: Path) -> bool:  # Someone else can have a file or link there.
        return os.path.lexists(path) and (path.is_symlink() or not path.is_dir())

    originals = free_path(parent / ORIGINALS, used)
    originals.mkdir(exist_ok=True)
    album.rename(free_path(originals / name))


def copy_album(source: Path, copy: Path) -> bool:
    """Copy an album. Return whether the copy is complete and nothing changed meanwhile."""
    delete_copy(copy)
    if not source.is_dir():
        return False
    shutil.copytree(source, copy, symlinks=True)
    make_writable(copy)
    listed = entries(source)
    return all(same_entry(path, copy / path.relative_to(source)) for path in listed)


def finish_move(work: Work) -> bool:
    """Carry on from any step. The folder has the album once it has all of it."""
    source = Path(os.path.normpath(work.folder.parent / work.record["source"]))
    taken, album = work.away / "album", work.folder / "album"
    if os.path.lexists(taken) and not os.path.lexists(album):
        original, copy = taken, work.folder / "copy"
        if taken.is_symlink():  # Work on the album must not change what it leads to.
            original = (source.parent / os.readlink(taken)).resolve()
        else:
            try:
                taken.rename(album)
            except OSError as error:  # Docker mounts each folder separately.
                if error.errno != errno.EXDEV:
                    raise
        if os.path.lexists(taken) and copy_album(original, copy):
            copy.rename(album)
    if os.path.lexists(album) and os.path.lexists(taken):
        set_aside(taken, work.away.parent, work.record["name"])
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
    src: Path,
    needs_review_dir: Path,
    reason: str,
    name: str = "",
    old: Optional[Path] = None,
) -> None:
    """Move an album. If it changes meanwhile, it goes back to its old path."""
    name = name or src.name
    record = {
        "name": name,
        "source": os.path.relpath(old or src, needs_review_dir),
        "reason": reason.strip() + "\n",
    }
    with start_work(MOVE, needs_review_dir, src.parent, record) as work:
        # From here on, whatever is at the old path is a new album.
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
    return [
        track
        for track in find_tracks(ready_dir)
        if not (track.parent / MANIFEST).exists()
        and ORIGINALS not in str(track.relative_to(ready_dir))
    ]


def taken_album(work: Work) -> Path:
    """Where the album waits during its import.

    It is as deep as in the inbox, so that a relative link in it still works.
    """
    return work.folder.with_name(work.folder.name + "-album")


def copied_album(work: Work) -> Path:
    """The copy of the album that beets takes the tracks from."""
    return work.away / "source" / work.record["name"]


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
        for item, album, _ in inbox_entries(work, real):  # beets replaced its copies.
            remove("item", item)
            query = "SELECT 1 FROM main.items WHERE album_id = ?"
            if not real.execute(query, (album,)).fetchone():
                remove("album", album)
        real.commit()


def import_copy(work: Work, beets_config: Path, library: Path) -> str:
    """Let beets import a copy of the album. Return what went wrong, if anything."""
    source, importing = copied_album(work), work.away / "importing"

    def broken_links(folder: str, names: List[str]) -> List[str]:
        return [n for n in names if not os.path.exists(os.path.join(folder, n))]

    try:
        shutil.copytree(taken_album(work), source, ignore=broken_links)
        make_writable(source)
        copied = [path for path in source.rglob("*") if path.is_file()]
        files = {str(path.relative_to(source)): digest_of(path) for path in copied}
        (work.folder / "files.json").write_text(json.dumps(files))
    except OSError as error:
        return f"The album could not be copied: {error}"
    with contextlib.closing(sqlite3.connect(library)) as own:
        # beets replaces an entry when it imports a file with the same path.
        for item, _, name in inbox_entries(work, own):
            path = os.fsencode(source / name)
            own.execute("UPDATE items SET path = ? WHERE id = ?", (path, item))
        own.commit()
    importing.mkdir()
    beet = ["beet", "-c", str(beets_config), "-d", str(importing), "-l", str(library)]
    proc = subprocess.run(
        [*beet, "import", "-q", "--set", f"{NEW}=1", str(source)],
        capture_output=True,
        text=True,
        pass_fds=[work.lock.fileno()],
    )
    if proc.returncode != 0:
        return f"beets exited {proc.returncode}: {(proc.stderr or proc.stdout).strip()}"
    shutil.copy(library, work.folder / "library.db")
    if not library_matches_files(work):
        return "The files that beets moved do not match its library."
    importing.rename(work.away / "imported")
    return ""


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
    set_aside(taken, work.folder.parent, work.record["name"])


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
            reason = "\n".join(err for _, err in invalid_albums(album, validator_path))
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
        tracks = find_tracks(rest)
        if tracks:
            changed = added and changed_tracks(work, rest) == tracks
            error = CHANGED if changed else SKIPPED
    if error:
        move_to_needs_review(rest, needs_review_dir, error, name, old)
    elif os.path.lexists(taken):
        taken.rename(free_path(old))
    # The rest is only copies.
    for copy in (*work.away.rglob(ORIGINALS), work.away / "importing"):
        delete_copy(copy)
    delete_copy(work.away / "source")
    for folder in entries(imported):
        with contextlib.suppress(OSError):  # It is not empty.
            folder.rmdir()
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
    error = ""
    if not is_imported(work) and find_tracks(taken_album(work)):
        if not folder_is_settled(taken_album(work), settle_seconds):
            return 0  # Someone is still writing it. The next pass looks again.
        print(f"[INBOX] Processing {work.record['name']} via beets + AcoustID...")
        delete_copy(work.away / "source")
        delete_copy(work.away / "importing")
        with tempfile.TemporaryDirectory(prefix="nntune-") as temp:
            library = Path(temp) / "library.db"
            error = copy_library(beets_config, work.folder, library)
            error = error or import_copy(work, beets_config, library)
    return finish_import(work, needs_review_dir, validator_path, error)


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
            with start_work(IMPORT, inbox_dir, ready_dir, record) as work:
                # From here on, whatever has the old name is a new album.
                taken = taken_album(work)
                if loose:
                    taken.mkdir()
                    taken /= item.name
                item.rename(taken)
                failures += import_album(
                    work, beets_config, needs_review_dir, validator_path, settle_seconds
                )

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
