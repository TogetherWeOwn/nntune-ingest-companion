#!/usr/bin/env python3
"""Automated drop-folder watcher, beets/AcoustID tagger, NNTune validator, and API uploader.

Workflow:
  inbox/<album>/ -> beets (Chromaprint AcoustID + MusicBrainz + flac -t) -> ready/<album>/
                 -> nntune-validate-flac.py --fix-multivalue -> nntune-manifest.json
                 -> [when --mode upload] POST /v1/ingest/sessions + encrypted S3 upload -> uploaded/
  Ambiguous/failed albums move safely to needs-review/<album>/ with a .reason.txt note.
"""

from __future__ import annotations

import argparse
import json
import os
import shutil
import subprocess
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Dict, List, Optional

SCRIPT_DIR = Path(__file__).resolve().parent
DEFAULT_VALIDATOR = SCRIPT_DIR / "nntune-validate-flac.py"
DEFAULT_BEETS_CONFIG = SCRIPT_DIR / "beets-config.yaml"


def folder_is_settled(folder: Path, settle_seconds: float) -> bool:
    """Ensure no files in the dropped album folder were modified within settle_seconds."""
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
    """Run beets non-interactive import; return None on success or error message on skip/fail."""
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
    """Find leaf directories containing .flac files under root."""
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


def api_request(
    url: str,
    method: str,
    token: str,
    body: Optional[Dict[str, object]] = None,
    extra_headers: Optional[Dict[str, str]] = None,
) -> Dict[str, object]:
    headers = {
        "Authorization": f"Bearer {token}",
        "Accept": "application/json",
    }
    if extra_headers:
        headers.update(extra_headers)
    data = None
    if body is not None:
        data = json.dumps(body).encode("utf-8")
        headers["Content-Type"] = "application/json"

    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=30) as resp:
            raw = resp.read().decode("utf-8")
            return json.loads(raw) if raw else {}
    except urllib.error.HTTPError as exc:
        err_body = exc.read().decode("utf-8", errors="replace")
        raise RuntimeError(f"HTTP {exc.code} from {url}: {err_body}") from exc


def upload_album_manifest(
    album_dir: Path,
    manifest_path: Path,
    api_url: str,
    token: str,
    uploaded_dir: Path,
) -> bool:
    """Create NNTune ingest sessions and upload client-side encrypted chunks when server API is active."""
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    base = api_url.rstrip("/")

    for track in manifest["tracks"]:
        tags = track["tags"]
        payload = {
            "file_bytes": track["file_bytes"],
            "content_sha256": track["content_sha256"],
            "title": tags["TITLE"],
            "artist": tags["ARTIST"],
            "album": tags.get("ALBUM"),
            "album_artist": tags.get("ALBUMARTIST"),
            "disc_number": track["disc_number"],
            "track_number": track["track_number"],
            "musicbrainz_albumid": tags.get("MUSICBRAINZ_ALBUMID"),
            "musicbrainz_trackid": tags.get("MUSICBRAINZ_TRACKID"),
            "musicbrainz_artistid": tags.get("MUSICBRAINZ_ARTISTID"),
            "musicbrainz_albumartistid": tags.get("MUSICBRAINZ_ALBUMARTISTID"),
        }
        try:
            session = api_request(
                f"{base}/v1/ingest/sessions",
                method="POST",
                token=token,
                body=payload,
                extra_headers={"Idempotency-Key": track["idempotency_key"]},
            )
        except RuntimeError as exc:
            msg = str(exc)
            if "HTTP 404" in msg or "HTTP 501" in msg:
                print(
                    "[HOLD] NNTune programmatic ingest endpoint (/v1/ingest/sessions) is not live yet; "
                    f"keeping validated album in {album_dir}"
                )
                return False
            raise

        # Once NNTune activates its finalized ADR 0015 seekable chunked AEAD format,
        # encrypt track bytes here before PUTting ciphertext parts to session["upload_urls"].
        session_id = session.get("session_id")
        if not session.get("upload_urls"):
            raise RuntimeError(
                f"Session {session_id} returned no upload_urls; wait for NNTune S3 ingest activation."
            )
        raise NotImplementedError(
            "Ciphertext chunk envelope upload hooks in here once ADR 0015 AEAD framing is finalized on the server."
        )

    uploaded_dir.mkdir(parents=True, exist_ok=True)
    dest = uploaded_dir / album_dir.name
    if dest.exists():
        dest = uploaded_dir / f"{album_dir.name}-{int(time.time())}"
    shutil.move(str(album_dir), str(dest))
    (dest / ".nntune-uploaded").write_text(
        f"{time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime())}\n"
    )
    print(f"[UPLOADED] {album_dir.name} -> {dest}")
    return True


def process_once(
    inbox_dir: Path,
    ready_dir: Path,
    needs_review_dir: Path,
    uploaded_dir: Path,
    beets_config: Path,
    validator_path: Path,
    mode: str,
    skip_beets: bool,
    settle_seconds: float,
    api_url: str,
    api_token: str,
) -> int:
    """Process one pass over inbox/ and ready/. Returns non-zero if any unexpected error occurred."""
    for d in (inbox_dir, ready_dir, needs_review_dir, uploaded_dir):
        d.mkdir(parents=True, exist_ok=True)

    # Stage 1: Process dropped albums in inbox/
    if not skip_beets:
        for item in sorted(inbox_dir.iterdir()):
            if item.name.startswith("."):
                continue
            if item.is_file() and item.suffix.lower() == ".flac":
                # Wrap loose single FLACs into a temporary folder for beets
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

    # Stage 2: Validate every album folder in ready/ and generate nntune-manifest.json
    failures = 0
    for album_dir in find_album_dirs(ready_dir):
        if (album_dir / ".nntune-uploaded").exists():
            continue
        manifest_path = album_dir / "nntune-manifest.json"
        if not manifest_path.exists():
            err = run_validator(album_dir, validator_path)
            if err:
                failures += 1
                move_to_needs_review(album_dir, needs_review_dir, err)
                continue

        if mode == "upload":
            if not api_url or not api_token:
                print(
                    "[ERROR] --mode upload requires NNTUNE_API_URL and NNTUNE_INGEST_TOKEN",
                    file=sys.stderr,
                )
                return 1
            upload_album_manifest(
                album_dir, manifest_path, api_url, api_token, uploaded_dir
            )

    return 1 if failures else 0


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Watch inbox/ FLAC drop folder and prepare/upload to NNTune."
    )
    parser.add_argument(
        "--data-dir",
        type=Path,
        default=Path("/data"),
        help="Root containing inbox/ready/needs-review/uploaded",
    )
    parser.add_argument("--beets-config", type=Path, default=DEFAULT_BEETS_CONFIG)
    parser.add_argument("--validator", type=Path, default=DEFAULT_VALIDATOR)
    parser.add_argument("--mode", choices=("prep-only", "upload"), default="prep-only")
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
    api_url = os.environ.get("NNTUNE_API_URL", "https://api.nntune.com")
    api_token = os.environ.get("NNTUNE_INGEST_TOKEN", "")

    while True:
        rc = process_once(
            inbox_dir=root / "inbox",
            ready_dir=root / "ready",
            needs_review_dir=root / "needs-review",
            uploaded_dir=root / "uploaded",
            beets_config=args.beets_config.resolve(),
            validator_path=args.validator.resolve(),
            mode=args.mode,
            skip_beets=args.skip_beets,
            settle_seconds=args.settle_seconds,
            api_url=api_url,
            api_token=api_token,
        )
        if args.once:
            return rc
        time.sleep(args.interval)


if __name__ == "__main__":
    sys.exit(main())
