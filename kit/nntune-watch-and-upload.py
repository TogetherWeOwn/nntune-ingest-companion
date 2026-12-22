#!/usr/bin/env python3
from __future__ import annotations

import argparse
import errno
import shutil
import subprocess
import sys
import time
from pathlib import Path
from typing import List, Optional

SCRIPT_DIR = Path(__file__).resolve().parent
DEFAULT_VALIDATOR = SCRIPT_DIR / "nntune-validate-flac.py"
DEFAULT_BEETS_CONFIG = SCRIPT_DIR / "beets-config.yaml"
MANIFEST = "nntune-manifest.json"
REASON = ".nntune-reason.txt"
# Docker mounts each folder separately, so an album is copied to review and then deleted.
# These folder names record how far that got, for the next pass to finish.
CLAIMED = ".to-review"
COPIED = ".copied"
PARTIAL = ".partial"


def folder_is_settled(folder: Path, settle_seconds: float) -> bool:
    now = time.time()
    for item in folder.rglob("*"):
        if item.is_file() and (now - item.stat().st_mtime) < settle_seconds:
            return False
    return True


def review_path(needs_review_dir: Path, name: str) -> Path:
    dest = needs_review_dir / name
    suffix = int(time.time())
    while dest.exists():
        dest = needs_review_dir / f"{name}-{suffix}"
        suffix += 1
    return dest


def finish_copied(copied: Path, needs_review_dir: Path) -> None:
    """Give the complete copy its name, then delete the original."""
    partial = needs_review_dir / PARTIAL
    if partial.exists():
        (album,) = copied.iterdir()
        partial.rename(review_path(needs_review_dir, album.name))
    shutil.rmtree(copied)


def finish_claimed(claimed: Path, needs_review_dir: Path) -> None:
    partial = needs_review_dir / PARTIAL
    if partial.exists():
        shutil.rmtree(partial)
    for album in claimed.iterdir():
        shutil.copytree(album, partial, symlinks=True)
        finish_copied(claimed.rename(claimed.with_name(COPIED)), needs_review_dir)
        return
    claimed.rmdir()


def move_to_needs_review(src: Path, needs_review_dir: Path, reason: str) -> None:
    (src / REASON).write_text(reason.strip() + "\n", encoding="utf-8")
    try:
        src.rename(review_path(needs_review_dir, src.name))
    except OSError as error:
        if error.errno != errno.EXDEV:
            raise
        claimed = src.parent / CLAIMED
        claimed.mkdir()
        src.rename(claimed / src.name)
        finish_claimed(claimed, needs_review_dir)
    print(f"[REVIEW] Moved {src.name} -> {needs_review_dir} ({reason})")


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


def find_album_dirs(root: Path) -> List[Path]:
    if not root.exists():
        return []
    parents = {
        p.parent for p in root.rglob("*") if p.is_file() and p.suffix.lower() == ".flac"
    }
    return sorted(parents)


def run_validator(album_dir: Path, validator_path: Path) -> Optional[str]:
    # An album with a manifest is never checked again, so only a finished one gets the name.
    partial = album_dir / f".{MANIFEST}.partial"
    proc = subprocess.run(
        [
            sys.executable,
            str(validator_path),
            "--fix-multivalue",
            "--manifest",
            str(partial),
            str(album_dir),
        ],
        capture_output=True,
        text=True,
    )
    if proc.returncode != 0:
        partial.unlink(missing_ok=True)
        detail = (proc.stderr or proc.stdout).strip()
        return f"NNTune validation failed:\n{detail}"
    partial.replace(album_dir / MANIFEST)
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
    for name, finish in ((COPIED, finish_copied), (CLAIMED, finish_claimed)):
        for d in (inbox_dir, ready_dir):
            for folder in sorted(d.rglob(name)):
                finish(folder, needs_review_dir)

    if not skip_beets:
        for item in sorted(inbox_dir.iterdir()):
            if item.name.startswith("."):
                continue
            if item.is_file() and item.suffix.lower() == ".flac":
                wrapped = inbox_dir / item.stem
                suffix = 1
                while wrapped.is_file() or (wrapped / item.name).exists():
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
            (item / REASON).unlink(missing_ok=True)
            err = run_beets_on_album(item, beets_config)
            if err:
                move_to_needs_review(item, needs_review_dir, err)
            elif not any(item.iterdir()):
                item.rmdir()

    failures = 0
    for album_dir in find_album_dirs(ready_dir):
        if (album_dir / MANIFEST).exists():
            continue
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
