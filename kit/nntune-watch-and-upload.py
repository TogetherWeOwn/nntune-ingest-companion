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
import shutil
import subprocess
import sys
import tempfile
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Dict, IO, Iterator, List, Optional, Tuple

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
    for name in ("copy", "reason"):
        delete(entries(work.folder / name))
    with contextlib.suppress(OSError):  # Someone else put a file there.
        work.away.rmdir()
    (work.folder / RECORD).unlink()
    with contextlib.suppress(OSError):
        work.folder.rmdir()


def free_path(path: Path) -> Path:
    """Return path, or a free name like it that fits the usual limit of 255 bytes."""
    name, number = path.name, int(time.time())
    while os.path.lexists(path):
        end = f"-{number}"
        start = os.fsencode(name)[: 255 - len(end)].decode("utf-8", "ignore")
        path = path.with_name(start + end)
        number += 1
    return path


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
    if any(
        audio and os.path.lexists(album / name) and audio_of(album / name) != audio
        for name, audio in files.items()
    ):
        # A different album has this name now, so keep the two apart.
        album = album.with_name(f"{album.name}-{work.folder.name[-8:]}")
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


def publish(folder: Path, target: Path, ready_dir: Path) -> None:
    """Move each album in one step, so that nobody sees part of one."""
    if target.is_dir() and all(p.is_dir() for p in folder.iterdir()):
        for inner in sorted(folder.iterdir()):
            publish(inner, target / inner.name, ready_dir)
        folder.rmdir()
        return
    try:
        folder.rename(free_path(target))
    except OSError as error:
        if error.errno != errno.EXDEV:
            raise
        # The artist's folder is on another disk.
        folder.rename(free_path(ready_dir / folder.name))


def finish_import(work: Work, needs_review_dir: Path, error: str = "") -> None:
    """Publish what beets finished. Otherwise put the album back or send it to review."""
    importing, imported = work.away / "importing", work.away / "imported"
    name, ready_dir = work.record["name"], work.away.parent
    if imported.is_dir():
        loose = any(not path.is_dir() for path in imported.iterdir())
        publish(imported, ready_dir / name if loose else ready_dir, ready_dir)
    elif importing.is_dir():
        files = work.record["files"]
        album, missing = undo_import(work)
        if missing:
            error += "\nThe import was stopped, and these files are missing:\n"
            error += "\n".join(missing)
        if error and len(missing) < len(files):
            move_to_needs_review(album, needs_review_dir, error)
        left = [path for path in importing.rglob("*") if not path.is_dir()]
        known = set(files.values()) - {""}
        if (missing and left) or any(
            audio_of(track) not in known for track in find_tracks(importing)
        ):
            # One of these can be what the album lacks, such as a half-written track.
            reason = error or "The import was stopped, and these files are left over."
            move_to_needs_review(importing, needs_review_dir, reason, name)
        delete(entries(importing))  # The album has all of its files without these.
    end_work(work)


def run_beets_on_album(
    album_dir: Path, beets_config: Path, ready_dir: Path, needs_review_dir: Path
) -> Optional[str]:
    if not beets_config.is_file():
        return f"Missing beets config: {beets_config}"
    files = {
        str(path.relative_to(album_dir)): audio_of(path)
        for path in sorted(album_dir.rglob("*"))
        if path.is_symlink() or not path.is_dir()
    }
    record = {"name": album_dir.name, "files": files}
    with start_work(IMPORT, album_dir.parent, ready_dir, record) as work:
        # beets 2.10 and newer store paths relative to this directory, so its library
        # is still right when the album moves to ready/.
        importing = work.away / "importing"
        importing.mkdir()
        beet = ["beet", "-c", str(beets_config), "-d", str(importing)]
        proc = subprocess.run(
            [*beet, "import", "-q", str(album_dir)],
            capture_output=True,
            text=True,
            pass_fds=[work.lock.fileno()],
        )
        error = ""
        if proc.returncode == 0:
            importing.rename(work.away / "imported")
        else:
            error = f"beets exited {proc.returncode}: {(proc.stderr or proc.stdout).strip()}"
        finish_import(work, needs_review_dir, error)
    if list(album_dir.rglob("*.flac")):
        return (
            "beets skipped auto-tagging (ambiguous match or missing AcoustID key/match). "
            "Tag manually with MusicBrainz Picard or `beet import` interactively."
        )
    return None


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
    for work in unfinished_work(inbox_dir, IMPORT):
        finish_import(work, needs_review_dir)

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
            err = run_beets_on_album(item, beets_config, ready_dir, needs_review_dir)
            if err:
                move_to_needs_review(item, needs_review_dir, err)
            elif item.is_dir() and not any(item.iterdir()):
                item.rmdir()

    failures = 0
    for album_dir in sorted({track.parent for track in unpublished(ready_dir)}):
        if not album_dir.is_dir():
            continue  # It went to review inside the folder above it.
        err = run_validator(album_dir, validator_path)
        if err:
            failures += 1
            if album_dir == ready_dir:
                # This folder holds the other albums, and under Docker it is a mount.
                print(
                    f"[REVIEW] Put the loose files in {ready_dir} in a folder ({err})"
                )
                continue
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
