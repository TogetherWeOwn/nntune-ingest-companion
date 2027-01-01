#!/usr/bin/env python3
"""Mirrors NNTune's exact Rust parser (`workers/ingest/src/audio_tags.rs`) and
positional sequence checks (`workers/ingest/src/matching/admin_policy.rs`).
"""

from __future__ import annotations

import argparse
import errno
import hashlib
import json
import os
import re
import shutil
import struct
import subprocess
import sys
import uuid
from dataclasses import dataclass, field
from enum import Enum
from pathlib import Path
from typing import Dict, FrozenSet, List, Optional, Tuple, Union

MAX_TAG_PREFIX_BYTES = 8 * 1024 * 1024
MAX_BLOCKS_AND_COMMENTS = 4096
MAX_TEXT_BYTES = 4096
TEMPFAIL_EXIT = 75

NNTUNE_FIELDS = (
    "TITLE",
    "ALBUM",
    "ALBUMARTIST",
    "ARTIST",
    "MUSICBRAINZ_ARTISTID",
    "MUSICBRAINZ_ALBUMARTISTID",
    "MUSICBRAINZ_ALBUMID",
    "MUSICBRAINZ_TRACKID",
    "DISCNUMBER",
    "TRACKNUMBER",
)
TOTAL_FIELDS = ("TRACKTOTAL", "TOTALTRACKS", "DISCTOTAL", "TOTALDISCS")
MBID_FIELDS = {
    "MUSICBRAINZ_ARTISTID",
    "MUSICBRAINZ_ALBUMARTISTID",
    "MUSICBRAINZ_ALBUMID",
    "MUSICBRAINZ_TRACKID",
}
MULTI_VALUE_FIELDS = {
    "ARTIST",
    "ALBUMARTIST",
    "MUSICBRAINZ_ARTISTID",
    "MUSICBRAINZ_ALBUMARTISTID",
}
UUID_RE = re.compile(
    r"^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$"
)


class DiscState(Enum):
    UNREADABLE = "unreadable"
    ABSENT = "absent"
    INVALID = "invalid"


@dataclass(frozen=True)
class NormalizedTags:
    values: Dict[str, List[str]]
    rejected: FrozenSet[str]
    errors: List[str]


@dataclass
class TrackReport:
    path: Path
    file_bytes: int
    content_sha256: str
    duration_ms: Optional[int]
    raw_fields: Dict[str, List[str]] = field(default_factory=dict)
    clean_fields: Dict[str, str] = field(default_factory=dict)
    multi_value_fields: Dict[str, List[str]] = field(default_factory=dict)
    track_no: Optional[int] = None
    disc: Union[int, DiscState] = DiscState.UNREADABLE
    errors: List[str] = field(default_factory=list)
    warnings: List[str] = field(default_factory=list)
    total_fields: Dict[str, List[str]] = field(default_factory=dict)

    @property
    def disc_no(self) -> Optional[int]:
        return (
            self.disc
            if isinstance(self.disc, int) and not isinstance(self.disc, bool)
            else None
        )


def has_control_char(text: str) -> bool:
    return any(
        ord(ch) < 32 or ord(ch) == 127 or (0x80 <= ord(ch) <= 0x9F) for ch in text
    )


def parse_position(raw: str) -> Optional[int]:
    """Parse positive integer N or N/T (1 <= N <= T), matching NNTune's position()."""
    parts = raw.split("/")
    if len(parts) > 2 or any(
        not part.isascii() or not part.isdecimal() for part in parts
    ):
        return None
    # Strip leading zeros before converting and enforce the parser's i32 range.
    digits = [part.lstrip("0") or "0" for part in parts]
    if any(len(part) > 10 for part in digits):
        return None
    numbers = [int(part) for part in digits]
    if not 0 < numbers[0] <= numbers[-1] <= 2_147_483_647:
        return None
    return numbers[0]


def compute_sha256_and_size(path: Path) -> Tuple[str, int]:
    digest = hashlib.sha256()
    size = 0
    with path.open("rb") as fh:
        while chunk := fh.read(1024 * 1024):
            digest.update(chunk)
            size += len(chunk)
    return digest.hexdigest(), size


def utf8(raw: bytes) -> str:
    try:
        return raw.decode("utf-8")
    except UnicodeDecodeError:
        raise ValueError("Tags are not valid UTF-8, so they can't be read") from None


def parse_vorbis_comments(
    body: bytes, *, include_totals: bool = False
) -> Dict[str, List[str]]:
    """Decode a FLAC VORBIS_COMMENT block strictly like NNTune's comments()."""
    pos = 0
    if len(body) < 8:
        raise ValueError("Truncated Vorbis comment header")
    vendor_len = struct.unpack_from("<I", body, pos)[0]
    pos += 4
    if pos + vendor_len + 4 > len(body):
        raise ValueError("Truncated Vorbis vendor string")
    utf8(body[pos : pos + vendor_len])
    pos += vendor_len
    count = struct.unpack_from("<I", body, pos)[0]
    pos += 4
    if count > MAX_BLOCKS_AND_COMMENTS:
        raise ValueError(
            f"Vorbis comment count {count} exceeds limit {MAX_BLOCKS_AND_COMMENTS}"
        )

    found: Dict[str, List[str]] = {}
    field_lookup = {name: name for name in NNTUNE_FIELDS}
    if include_totals:
        field_lookup.update((name, name) for name in TOTAL_FIELDS)
    for _ in range(count):
        if pos + 4 > len(body):
            raise ValueError("Truncated comment length")
        item_len = struct.unpack_from("<I", body, pos)[0]
        pos += 4
        if pos + item_len > len(body):
            raise ValueError("Truncated comment payload")
        raw = utf8(body[pos : pos + item_len])
        pos += item_len
        if "=" not in raw:
            raise ValueError("Comment missing '=' delimiter")
        name, value = raw.split("=", 1)
        if not name or any(not (0x20 <= ord(ch) <= 0x7D) for ch in name):
            raise ValueError(f"Invalid Vorbis comment key: {name!r}")
        canonical = field_lookup.get(name.upper())
        if canonical:
            found.setdefault(canonical, []).append(value)

    if pos != len(body):
        raise ValueError("Trailing bytes in VORBIS_COMMENT block")
    return found


def read_flac_metadata(
    path: Path, *, require_comments: bool = True, include_totals: bool = False
) -> Tuple[Optional[int], Dict[str, List[str]]]:
    with path.open("rb") as fh:
        prefix = fh.read(MAX_TAG_PREFIX_BYTES)
    duration, fields, _ = _parse_prefix(prefix, require_comments, include_totals)
    return duration, fields


def audio_sha256(path: Path) -> str:
    """Hash STREAMINFO and encoded frames, excluding tags, artwork and padding."""
    with path.open("rb") as fh:
        prefix = fh.read(MAX_TAG_PREFIX_BYTES)
        _, _, offset = _parse_prefix(prefix, False)
        digest = hashlib.sha256(prefix[8:42])
        digest.update(memoryview(prefix)[offset:])
        while chunk := fh.read(1024 * 1024):
            digest.update(chunk)
    return digest.hexdigest()


def _parse_prefix(prefix: bytes, require_comments: bool, include_totals: bool = False):
    if len(prefix) < 4 or prefix[:4] != b"fLaC":
        raise ValueError("Not a valid FLAC file (missing fLaC header)")

    pos = 4
    seen_comments = False
    duration_ms: Optional[int] = None
    fields: Dict[str, List[str]] = {}

    for index in range(MAX_BLOCKS_AND_COMMENTS):
        if pos + 4 > len(prefix):
            raise ValueError(
                "Incomplete FLAC metadata block header within 8 MiB prefix"
            )
        header0, b1, b2, b3 = prefix[pos : pos + 4]
        pos += 4
        is_last = bool(header0 & 0x80)
        kind = header0 & 0x7F
        length = (b1 << 16) | (b2 << 8) | b3
        if pos + length > len(prefix) or pos + length > MAX_TAG_PREFIX_BYTES:
            raise ValueError(
                f"Metadata block exceeds 8 MiB prefix limit (offset {pos + length})"
            )
        body = prefix[pos : pos + length]
        pos += length

        if (index == 0 and kind != 0) or (index != 0 and kind == 0) or kind == 127:
            raise ValueError("Malformed FLAC metadata block order/type")
        if kind == 0:
            if len(body) != 34:
                raise ValueError("Malformed FLAC STREAMINFO block")
            packed = struct.unpack_from(">Q", body, 10)[0]
            rate = packed >> 44
            samples = packed & ((1 << 36) - 1)
            if rate == 0:
                raise ValueError("FLAC STREAMINFO sample rate is zero")
            duration_ms = (samples * 1000 // rate) if samples > 0 else None
        elif kind == 4:
            if seen_comments:
                raise ValueError(
                    "Multiple VORBIS_COMMENT blocks present (NNTune refuses)"
                )
            fields = parse_vorbis_comments(body, include_totals=include_totals)
            seen_comments = True

        if is_last:
            if require_comments and not seen_comments:
                raise ValueError("Missing VORBIS_COMMENT metadata block")
            return duration_ms, fields, pos

    raise ValueError("Exceeded maximum FLAC metadata block count")


def verify_flac_audio(path: Path) -> Optional[str]:
    proc = subprocess.run(
        ["flac", "-t", "--totally-silent", str(path)],
        capture_output=True,
        text=True,
    )
    if proc.returncode != 0:
        detail = proc.stderr.strip() or f"exit code {proc.returncode}"
        return f"FLAC integrity test failed: {detail}"
    return None


def classify_fields(raw_fields: Dict[str, List[str]]) -> NormalizedTags:
    values: Dict[str, List[str]] = {}
    rejected = set()
    errors = []
    for key, raw_values in raw_fields.items():
        cleaned = []
        invalid = False
        for raw in raw_values:
            value = raw.strip()
            if (
                not value
                or len(value.encode("utf-8")) > MAX_TEXT_BYTES
                or has_control_char(raw)
                or (key in MBID_FIELDS and not UUID_RE.fullmatch(value))
            ):
                invalid = True
                continue
            cleaned.append(value.lower() if key in MBID_FIELDS else value)

        unique = list(dict.fromkeys(cleaned))
        if key not in MULTI_VALUE_FIELDS and invalid:
            rejected.add(key)
            errors.append(f"Invalid value for singular tag '{key}'")
        elif key not in MULTI_VALUE_FIELDS and len(unique) > 1:
            rejected.add(key)
            errors.append(f"Conflicting values for singular tag '{key}'")
        elif unique:
            values[key] = unique
    return NormalizedTags(values, frozenset(rejected), errors)


def normalize_fields(
    raw_fields: Dict[str, List[str]],
) -> Tuple[Dict[str, List[str]], List[str]]:
    parsed = classify_fields(raw_fields)
    return parsed.values, parsed.errors


def deduplicate_tags(
    path: Path, raw_fields: Dict[str, List[str]], normalized: Dict[str, List[str]]
) -> List[str]:
    updated = {
        key: normalized.get(key, [])
        for key, values in raw_fields.items()
        if len(values) > 1 and values != normalized.get(key, [])
    }
    if updated:
        if path.is_symlink() or path.stat().st_nlink > 1:
            # metaflac can write in place, also in a file that is linked from elsewhere.
            own = path.with_name(f".{uuid.uuid4().hex}")
            try:
                shutil.copy2(path, own)
                own.replace(path)
            finally:
                own.unlink(missing_ok=True)
        lines = "".join(
            f"{key}={value}\n" for key, values in updated.items() for value in values
        )
        subprocess.run(
            [
                "metaflac",
                *(f"--remove-tag={key}" for key in updated),
                "--import-tags-from=-",
                str(path),
            ],
            input=lines.encode("utf-8"),
            capture_output=True,
            check=True,
            env={**os.environ, "LC_ALL": "C.UTF-8"},
        )
    return list(updated)


def validate_track(
    path: Path,
    fix_multivalue: bool,
    skip_audio_test: bool,
    *,
    check_totals: bool = False,
) -> TrackReport:
    sha256, size = compute_sha256_and_size(path)
    report = TrackReport(
        path=path, file_bytes=size, content_sha256=sha256, duration_ms=None
    )

    if not skip_audio_test:
        audio_err = verify_flac_audio(path)
        if audio_err:
            report.errors.append(audio_err)
            return report

    def read_tags():
        if not check_totals:
            return read_flac_metadata(path)
        # Keep standalone declarations out of repairs and manifest tags.
        duration, raw = read_flac_metadata(path, include_totals=True)
        fields = raw.copy()
        report.total_fields = {
            key: fields.pop(key) for key in TOTAL_FIELDS if key in fields
        }
        return duration, fields

    try:
        duration_ms, raw_fields = read_tags()
    except ValueError as exc:
        report.errors.append(str(exc))
        return report

    parsed = classify_fields(raw_fields)
    report.errors.extend(parsed.errors)
    if fix_multivalue and not parsed.errors:
        try:
            repaired = deduplicate_tags(path, raw_fields, parsed.values)
            if repaired:
                report.warnings.append(f"Deduplicated tag(s): {', '.join(repaired)}")
                report.content_sha256, report.file_bytes = compute_sha256_and_size(path)
                duration_ms, raw_fields = read_tags()
                parsed = classify_fields(raw_fields)
                report.errors.extend(parsed.errors)
        except (subprocess.CalledProcessError, OSError, ValueError) as exc:
            report.errors.append(f"Could not deduplicate tags: {exc}")
            return report

    report.duration_ms = duration_ms
    report.raw_fields = raw_fields
    report.clean_fields = {key: values[0] for key, values in parsed.values.items()}
    report.multi_value_fields = {
        key: values
        for key, values in parsed.values.items()
        if key in MULTI_VALUE_FIELDS
    }

    def missing(key: str) -> bool:
        return key not in report.clean_fields and key not in parsed.rejected

    for required in ("TITLE", "ALBUM", "ARTIST"):
        if missing(required):
            report.errors.append(f"Missing required tag '{required}'")

    if missing("ALBUMARTIST"):
        report.warnings.append(
            "ALBUMARTIST absent (recommended for compilations and consistent album grouping)"
        )

    for mb_req in ("MUSICBRAINZ_ALBUMID", "MUSICBRAINZ_TRACKID"):
        if missing(mb_req):
            report.warnings.append(
                f"Missing {mb_req} (auto-publish matching works best with MusicBrainz IDs)"
            )

    if missing("TRACKNUMBER"):
        report.errors.append("Missing TRACKNUMBER")
    elif "TRACKNUMBER" in report.clean_fields:
        tno = parse_position(report.clean_fields["TRACKNUMBER"])
        if tno is None:
            report.errors.append(
                f"Invalid TRACKNUMBER: {report.clean_fields['TRACKNUMBER']!r}"
            )
        else:
            report.track_no = tno

    if "DISCNUMBER" in parsed.rejected:
        report.disc = DiscState.INVALID
    elif "DISCNUMBER" in report.clean_fields:
        dno = parse_position(report.clean_fields["DISCNUMBER"])
        if dno is None:
            report.errors.append(
                f"Invalid DISCNUMBER: {report.clean_fields['DISCNUMBER']!r}"
            )
            report.disc = DiscState.INVALID
        else:
            report.disc = dno
    else:
        report.disc = DiscState.ABSENT

    return report


def parse_total(raw: str) -> int | None:
    value = raw.strip()
    if (
        "/" in value
        or has_control_char(raw)
        or len(value.encode("utf-8")) > MAX_TEXT_BYTES
    ):
        return None
    return parse_position(value)


def declared_totals(report: TrackReport, kind: str) -> set[int]:
    totals = set()
    suffix = report.clean_fields.get(kind + "NUMBER", "").partition("/")[2]
    if suffix:  # Position and denominator already validated together.
        totals.add(int(suffix.lstrip("0")))
    for key in (kind + "TOTAL", "TOTAL" + kind + "S"):
        for raw in report.total_fields.get(key, []):
            total = parse_total(raw)
            if total is None:
                report.errors.append(f"Invalid {key}: {raw!r}")
            else:
                totals.add(total)
    return totals


def validate_totals(by_disc: Dict[int, List[TrackReport]]) -> List[str]:
    errors = []
    album_size = sum(len(tracks) for tracks in by_disc.values())
    disc_totals = set()
    album_scope = set()
    for disc, tracks in by_disc.items():
        totals = set()
        for track in tracks:
            disc_totals.update(declared_totals(track, "DISC"))
            totals.update(declared_totals(track, "TRACK"))
        if not totals or totals == {len(tracks)}:
            continue
        if totals == {album_size}:
            album_scope.add(disc)
        else:
            errors.append(
                f"Disc {disc} declares track totals {sorted(totals)} "
                f"but has {len(tracks)} tracks ({album_size} in album)"
            )

    if disc_totals and disc_totals != {len(by_disc)}:
        errors.append(
            f"Declared disc totals {sorted(disc_totals)} but found {len(by_disc)} discs"
        )
    # A missing tail on one disc can coincidentally look like an album total.
    if album_scope and len(album_scope) != len(by_disc):
        errors.append(
            f"Ambiguous track totals: album count {album_size} declared only "
            f"on discs {sorted(album_scope)}"
        )
    return errors


def validate_grouped_artists(
    album_dir: Path, by_disc: dict[int, list[TrackReport]]
) -> list[str]:
    # Limit the check to the watcher's layout of one distinct disc per child.
    if len(by_disc) < 2:
        return []
    folders = set()
    for tracks in by_disc.values():
        folder = tracks[0].path.parent
        if folder.parent != album_dir or folder in folders:
            return []
        if any(track.path.parent != folder for track in tracks):
            return []
        folders.add(folder)

    # Match disc_set using the full normalized credits going into the manifest.
    identity = None
    album_artist_ids = set()
    for tracks in by_disc.values():
        for track in tracks:
            fields = track.multi_value_fields
            artist = "ALBUMARTIST" if "ALBUMARTIST" in track.raw_fields else "ARTIST"
            credit = (
                fields.get(artist),
                fields.get("MUSICBRAINZ_ARTISTID") if artist == "ARTIST" else None,
            )
            if artists := fields.get("MUSICBRAINZ_ALBUMARTISTID"):
                album_artist_ids.add(tuple(artists))
            if (
                artist not in fields
                or (identity is not None and credit != identity)
                or len(album_artist_ids) > 1
            ):
                return [
                    f"Inconsistent artist credits or IDs in disc folders: {track.path.relative_to(album_dir)}"
                ]
            identity = credit
    return []


def validate_album_directory(
    album_dir: Path,
    fix_multivalue: bool,
    skip_audio_test: bool,
    excluded: FrozenSet[Path] = frozenset(),
    *,
    check_totals: bool = False,
    album_scope_checked: bool = False,
) -> Tuple[List[TrackReport], List[str]]:
    """Opt into folder totals and grouped artist checks for standalone validation.

    Shared callers use their own release-aware policy for source declarations.
    """
    flacs = sorted(
        p
        for p in album_dir.rglob("*")
        if p.suffix.lower() == ".flac" and p.is_file()
        if not excluded or excluded.isdisjoint(p.parents)
    )
    if not flacs:
        return [], [f"No .flac files found under {album_dir}"]

    reports = [
        validate_track(p, fix_multivalue, skip_audio_test, check_totals=check_totals)
        for p in flacs
    ]
    album_errors: List[str] = []
    if album_scope_checked:
        return reports, album_errors

    has_disc = any(r.disc_no is not None for r in reports)
    omits_disc = any(r.disc is DiscState.ABSENT for r in reports)
    if has_disc and omits_disc:
        album_errors.append(
            "Inconsistent DISCNUMBER tags: either set DISCNUMBER on every track or omit it on all tracks of a single-disc album"
        )

    album_mbids = {
        r.clean_fields["MUSICBRAINZ_ALBUMID"].lower()
        for r in reports
        if "MUSICBRAINZ_ALBUMID" in r.clean_fields
    }
    if len(album_mbids) > 1:
        album_errors.append(
            f"Multiple distinct MUSICBRAINZ_ALBUMID values in one folder: {sorted(album_mbids)}"
        )

    resolved_discs = all(
        r.disc_no is not None or r.disc is DiscState.ABSENT for r in reports
    )
    if (
        all(r.track_no is not None for r in reports)
        and resolved_discs
        and not (has_disc and omits_disc)
    ):
        by_disc: Dict[int, List[TrackReport]] = {}
        for r in reports:
            by_disc.setdefault(r.disc_no if r.disc_no is not None else 1, []).append(r)

        discs = sorted(by_disc)
        if discs != list(range(1, len(discs) + 1)):
            album_errors.append(
                f"Disc numbers must be contiguous starting at 1; found {discs}"
            )

        for disc, tracks in sorted(by_disc.items()):
            nums = sorted(t.track_no for t in tracks if t.track_no is not None)
            expected = list(range(1, len(tracks) + 1))
            if nums != expected:
                album_errors.append(
                    f"Disc {disc} track numbers must be contiguous 1..{len(tracks)} with no gaps/duplicates; found {nums}"
                )

        if check_totals:
            album_errors.extend(validate_totals(by_disc))
            album_errors.extend(validate_grouped_artists(album_dir, by_disc))

    return reports, album_errors


def build_manifest(album_dir: Path, reports: List[TrackReport]) -> Dict[str, object]:
    ordered = sorted(
        reports, key=lambda r: (r.disc_no or 1, r.track_no or 0, str(r.path))
    )
    album_id = next(
        (
            r.clean_fields.get("MUSICBRAINZ_ALBUMID")
            for r in ordered
            if "MUSICBRAINZ_ALBUMID" in r.clean_fields
        ),
        None,
    )
    album_title = next(
        (r.clean_fields.get("ALBUM") for r in ordered if "ALBUM" in r.clean_fields),
        album_dir.name,
    )
    album_artist = next(
        (
            r.clean_fields.get("ALBUMARTIST") or r.clean_fields.get("ARTIST")
            for r in ordered
        ),
        None,
    )

    tracks_payload = []
    for r in ordered:
        idem_seed = f"nntune-ingest-v1|{r.content_sha256}|{r.file_bytes}".encode(
            "utf-8"
        )
        tracks_payload.append(
            {
                "filename": str(r.path.relative_to(album_dir)),
                "file_bytes": r.file_bytes,
                "content_sha256": r.content_sha256,
                "duration_ms": r.duration_ms,
                "idempotency_key": hashlib.sha256(idem_seed).hexdigest()[:32],
                "disc_number": r.disc_no or 1,
                "track_number": r.track_no,
                "tags": r.clean_fields,
                "multi_value_tags": r.multi_value_fields,
            }
        )

    return {
        "schema_version": 1,
        "album_dir": str(album_dir),
        "album": album_title,
        "album_artist": album_artist,
        "musicbrainz_albumid": album_id,
        "track_count": len(tracks_payload),
        "tracks": tracks_payload,
    }


def write_manifest(
    path: Path, text: str, *, staging_path: Optional[Path] = None
) -> None:
    """Atomically replace the manifest, reusing a caller-owned staging file if given."""
    partial = staging_path or path.with_name(f".{path.name}.{uuid.uuid4().hex}")
    try:
        with partial.open("w" if staging_path else "x", encoding="utf-8") as file:
            file.write(text)
        partial.replace(path)
    except BaseException:
        partial.unlink(missing_ok=True)
        raise


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Validate FLAC album tags and numbering for NNTune."
    )
    parser.add_argument(
        "album_dir", type=Path, help="Path to an album folder containing .flac files"
    )
    parser.add_argument(
        "--fix-multivalue",
        action="store_true",
        help="Deduplicate repeated tag values with metaflac",
    )
    parser.add_argument(
        "--skip-audio-test",
        action="store_true",
        help="Skip `flac -t` integrity check (metadata-only)",
    )
    parser.add_argument(
        "--manifest", type=Path, help="Optional output path for nntune-manifest.json"
    )
    parser.add_argument(
        "--exclude-dir",
        type=Path,
        action="append",
        default=[],
        help="Skip this directory and its subdirectories",
    )
    parser.add_argument(
        "--album-scope-checked",
        action="store_true",
        help="Generate a subfolder manifest after validating the whole album",
    )
    args = parser.parse_args()

    album_dir = args.album_dir.resolve()
    if not album_dir.is_dir():
        print(f"ERROR: Not a directory: {album_dir}", file=sys.stderr)
        return 1

    reports, album_errors = validate_album_directory(
        album_dir,
        fix_multivalue=args.fix_multivalue,
        skip_audio_test=args.skip_audio_test or args.album_scope_checked,
        check_totals=not args.album_scope_checked,
        album_scope_checked=args.album_scope_checked,
        excluded=frozenset(path.resolve() for path in args.exclude_dir),
    )

    had_errors = bool(album_errors)
    for r in reports:
        rel = r.path.relative_to(album_dir)
        for w in r.warnings:
            print(f"[WARN] {rel}: {w}")
        for e in r.errors:
            had_errors = True
            print(f"[FAIL] {rel}: {e}", file=sys.stderr)

    for e in album_errors:
        print(f"[FAIL] Album: {e}", file=sys.stderr)

    if had_errors:
        return 1

    manifest_path = args.manifest or (album_dir / "nntune-manifest.json")
    manifest = json.dumps(build_manifest(album_dir, reports), indent=2) + "\n"
    try:
        if args.manifest:
            manifest_path.write_text(manifest, encoding="utf-8")
        else:
            write_manifest(manifest_path, manifest)
    except OSError as exc:
        if exc.errno == errno.ENOSPC:
            print(f"[WAIT] {manifest_path}: {exc}", file=sys.stderr)
            return TEMPFAIL_EXIT
        raise
    print(f"[OK] {len(reports)} FLAC tracks validated for NNTune -> {manifest_path}")
    return 0


if __name__ == "__main__":
    # A name that is not UTF-8 must not stop the program when it is printed.
    sys.stdout.reconfigure(errors="backslashreplace")
    sys.exit(main())
