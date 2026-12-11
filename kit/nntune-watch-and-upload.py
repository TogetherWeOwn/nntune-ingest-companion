#!/usr/bin/env python3
from __future__ import annotations

import argparse
import shutil
import subprocess
import sys
import time
from pathlib import Path
from typing import List, Optional

SCRIPT_DIR = Path(__file__).resolve().parent
DEFAULT_VALIDATOR = SCRIPT_DIR / "nntune-validate-flac.py"
DEFAULT_BEETS_CONFIG = SCRIPT_DIR / "beets-config.yaml"


def folder_is_settled(folder: Path, settle_seconds: float) -> bool:
    now = time.time()
    for item in folder.rglob("*"):
        if item.is_file() and (now - item.stat().st_mtime) < settle_seconds:
            return False
    return True


def move_to_needs_review(src: Path, needs_review_dir: Path, reason: str) -> Path:
    needs_review_dir.mkdir(parents=True, exist_ok=True)
    dest = needs_review_dir / src.name
    if dest.exists():
        dest = needs_review_dir / f"{src.name}-{int(time.time())}"
    shutil.move(str(src), str(dest))
    (dest / ".nntune-reason.txt").write_text(reason.strip() + "\n", encoding="utf-8")
    print(f"[REVIEW] Moved {src.name} -> {dest} ({reason})")
    return dest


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

    if not skip_beets:
        for item in sorted(inbox_dir.iterdir()):
            if item.name.startswith("."):
                continue
            if item.is_file() and item.suffix.lower() == ".flac":
                wrapped = inbox_dir / item.stem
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
    for album_dir in find_album_dirs(ready_dir):
        if (album_dir / "nntune-manifest.json").exists():
            continue
        err = run_validator(album_dir, validator_path)
        if err:
            failures += 1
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
