#!/usr/bin/env python3
from __future__ import annotations

import argparse
import contextlib
import errno
import filecmp
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from typing import Iterator, List, Optional, Tuple

SCRIPT_DIR = Path(__file__).resolve().parent
DEFAULT_VALIDATOR = SCRIPT_DIR / "nntune-validate-flac.py"
DEFAULT_BEETS_CONFIG = SCRIPT_DIR / "beets-config.yaml"
MANIFEST = "nntune-manifest.json"
REASON = ".nntune-reason.txt"
RECORD = "record.json"
# Unfinished work has its own folder. Its name starts with this, but only the
# record inside shows that the watcher made it. Any other folder is left alone.
MOVE = ".nntune-move-"


def folder_is_settled(folder: Path, settle_seconds: float) -> bool:
    now = time.time()
    for item in folder.rglob("*"):
        if item.is_file() and (now - item.stat().st_mtime) < settle_seconds:
            return False
    return True


def start_work(parent: Path, prefix: str, record: dict) -> Path:
    work = Path(tempfile.mkdtemp(prefix=prefix, dir=parent))
    (work / RECORD).write_text(json.dumps({**record, "folder": work.name}))
    return work


def end_work(work: Path) -> None:
    if (work / "copy").is_dir():
        shutil.rmtree(work / "copy")
    for name in ("copy", "reason", RECORD):
        (work / name).unlink(missing_ok=True)
    with contextlib.suppress(OSError):  # Anything else in the folder is not ours.
        work.rmdir()


def unfinished_work(parent: Path, prefix: str) -> Iterator[Tuple[Path, dict]]:
    for work in sorted(parent.glob(prefix + "????????")):
        record = work / RECORD
        try:
            if all(p == record and not p.stat().st_size for p in work.iterdir()):
                end_work(work)  # Stopped before the record was written.
                continue
            values = json.loads(record.read_text())
        except (OSError, ValueError):
            continue
        if isinstance(values, dict) and values.get("folder") == work.name:
            yield work, values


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


def copied_entries(source: Path, copy: Path) -> List[Path]:
    """List source, deepest entries first, if copy has all of it. Otherwise list nothing."""
    entries = [source]
    if not source.is_symlink():
        entries += source.rglob("*")
    if all(same_entry(entry, copy / entry.relative_to(source)) for entry in entries):
        return sorted(entries, reverse=True)
    return []


def delete(entries: List[Path]) -> None:
    for entry in entries:
        if entry.is_dir() and not entry.is_symlink():
            with contextlib.suppress(OSError):  # Something new arrived in the folder.
                entry.rmdir()
        else:
            entry.unlink()


def finish_move(move: Path, record: dict) -> None:
    """Carry on from any step. The album is under its own name in move only when complete."""
    source = Path(os.path.normpath(move.parent / record["source"]))
    album = move / "album"
    if os.path.lexists(album):
        # A different album can have taken the place of the original since.
        if os.path.lexists(source):
            delete(copied_entries(source, album))
        if album.is_dir():
            reason, target = move / "reason", album / REASON
            reason.write_text(record["reason"], encoding="utf-8")
            if os.path.lexists(target) and not same_entry(reason, target):
                target.rename(free_path(target))
            shutil.move(str(reason), str(target))
        album.rename(free_path(move.parent / source.name))
    end_work(move)


def move_to_needs_review(src: Path, needs_review_dir: Path, reason: str) -> None:
    record = {
        "source": os.path.relpath(src, needs_review_dir),
        "reason": reason.strip() + "\n",
    }
    move = start_work(needs_review_dir, MOVE, record)
    try:
        src.rename(move / "album")
    except OSError as error:
        if error.errno != errno.EXDEV:
            raise
        # Docker mounts each folder separately, so the album has to be copied.
        if src.is_symlink():
            (move / "album").symlink_to(os.readlink(src))
        else:
            shutil.copytree(src, move / "copy", symlinks=True)
            copied = copied_entries(src, move / "copy")
            if not copied:
                end_work(move)
                print(f"[REVIEW] {src.name} changed during the copy. Trying again.")
                return
            (move / "copy").rename(move / "album")
            delete(copied)
    finish_move(move, record)
    print(f"[REVIEW] Moved {src.name} -> {needs_review_dir} ({reason})")


def find_tracks(root: Path) -> List[Path]:
    return sorted(
        p for p in root.rglob("*") if p.is_file() and p.suffix.lower() == ".flac"
    )


def unpublished(ready_dir: Path) -> List[Path]:
    return [p for p in find_tracks(ready_dir) if not (p.parent / MANIFEST).exists()]


def run_beets_on_album(album_dir: Path, beets_config: Path) -> Optional[str]:
    if not beets_config.is_file():
        return f"Missing beets config: {beets_config}"
    proc = subprocess.run(
        ["beet", "-c", str(beets_config), "import", "-q", str(album_dir)],
        capture_output=True,
        text=True,
    )
    if proc.returncode != 0:
        return f"beets exited {proc.returncode}: {(proc.stderr or proc.stdout).strip()}"
    remaining_flacs = list(album_dir.rglob("*.flac"))
    if remaining_flacs:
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
    for work, record in unfinished_work(needs_review_dir, MOVE):
        finish_move(work, record)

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
            err = run_beets_on_album(item, beets_config)
            if err:
                move_to_needs_review(item, needs_review_dir, err)
            elif not any(item.iterdir()):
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
