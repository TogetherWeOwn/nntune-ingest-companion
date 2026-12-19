#!/usr/bin/env python3
"""Prepare local FLAC albums through the Cloudflare Access drop-box API."""

import argparse
import hashlib
import http.client
import json
import os
import re
import sys
import time
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.parse import urlsplit
from urllib.request import HTTPRedirectHandler, Request, build_opener
from uuid import uuid4

CHUNK_BYTES = 32 * 1024 * 1024
TRACK_BYTES = 1024**3
MAX_RESPONSE = 1024 * 1024
# The drop box still holds every accepted chunk after these, so the same request can be sent again.
RETRY_CODES = {
    "batch_active",
    "request_busy",
    "incomplete_body",
    "upload_timeout",
    "prepare_timeout",
}
UUID = re.compile(r"[0-9a-f]{8}-(?:[0-9a-f]{4}-){3}[0-9a-f]{12}")


class ClientError(Exception):
    def __init__(self, code, reason, status=None):
        super().__init__(reason)
        self.result = {"status": "failed", "code": code, "reason": reason}
        if status is not None:
            self.result["httpStatus"] = status


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        # Do not send Access credentials to a redirect target.
        return None


class Client:
    def __init__(self, url, client_id, secret, retries):
        try:
            parts = urlsplit(url)
            port = parts.port
        except ValueError:
            raise ClientError(
                "invalid_url", "Use the drop box's HTTPS origin."
            ) from None
        if (
            parts.scheme != "https"
            or not parts.hostname
            or parts.username is not None
            or parts.path not in ("", "/")
            or "?" in url
            or "#" in url
            or port == 0
            or any(char.isspace() or ord(char) < 32 for char in url)
        ):
            raise ClientError("invalid_url", "Use the drop box's HTTPS origin.")
        if any(not re.fullmatch(r"[!-~]+", value) for value in (client_id, secret)):
            raise ClientError(
                "missing_credentials",
                "Set CF_ACCESS_CLIENT_ID and CF_ACCESS_CLIENT_SECRET.",
            )
        self.url = url.rstrip("/")
        host = parts.hostname
        if ":" in host:
            host = f"[{host}]"
        origin = f"https://{host}"
        if port not in (None, 443):
            origin += f":{port}"
        self.headers = {
            "CF-Access-Client-Id": client_id,
            "CF-Access-Client-Secret": secret,
            "Accept": "application/json",
            "User-Agent": "nntune-dropbox-client/1.0",
            # Access service tokens can reach the Worker with a subject that requires Origin.
            "Origin": origin,
        }
        self.opener = build_opener(NoRedirect())
        self.retries = retries

    def request(self, method, path, body=None, headers=None, *, retries=None):
        attempts = 1 + (self.retries if retries is None else retries)
        headers = {**self.headers, **(headers or {})}
        for attempt in range(attempts):
            request = Request(self.url + path, body, headers, method=method)
            backoff = min(30, 2 ** min(attempt, 5))
            try:
                try:
                    response = self.opener.open(request, timeout=60)
                except HTTPError as error:
                    response = error
                with response:
                    status = response.code
                    retry_after = response.headers.get("Retry-After", "")
                    raw = response.read(MAX_RESPONSE + 1)
                    result = None
                    if (
                        len(raw) <= MAX_RESPONSE
                        and response.headers.get_content_type() == "application/json"
                    ):
                        try:
                            result = json.loads(raw)
                        except (ValueError, RecursionError):
                            pass
            except (URLError, OSError, http.client.HTTPException) as exc:
                cause = exc.reason if isinstance(exc, URLError) else exc
                if (
                    method in ("GET", "PUT")
                    and attempt + 1 < attempts
                    and isinstance(
                        cause,
                        (ConnectionError, TimeoutError, http.client.IncompleteRead),
                    )
                ):
                    time.sleep(backoff)
                    continue
                raise ClientError(
                    "connection_error", "The drop-box response could not be read."
                ) from None

            if not isinstance(result, dict):
                result = {}
            if status == 200 and result:
                return result
            code = result.get("code")
            retryable = status == 503 or code in RETRY_CODES
            if retryable and attempt + 1 < attempts:
                delay = (
                    int(retry_after)
                    if re.fullmatch(r"[0-9]{1,6}", retry_after)
                    else backoff
                )
                time.sleep(min(delay, 60))
                continue
            if status == 200:
                raise ClientError(
                    "invalid_response",
                    "Expected a JSON object from the drop box.",
                    status,
                )
            reason = result.get("reason")
            if 300 <= status < 400:
                reason = "The drop box redirected the request. Confirm the origin and Access service token."
            raise ClientError(
                code or "http_error",
                reason or f"Drop box returned HTTP {status}.",
                status,
            )


def album_tracks(folder):
    if not folder.is_dir():
        raise ClientError(
            "invalid_album", "Provide an album directory containing FLAC tracks."
        )

    def sort_key(path):
        name = path.relative_to(folder).as_posix().casefold()
        return [
            int(part) if i % 2 else part
            for i, part in enumerate(re.split(r"([0-9]+)", name))
        ], path.as_posix()

    files = sorted(
        (
            path
            for path in folder.rglob("*")
            if path.suffix.casefold() == ".flac"
            and not any(
                part == "__MACOSX" or part.startswith("._")
                for part in path.relative_to(folder).parts
            )
            and not path.is_symlink()
            and path.is_file()
        ),
        key=sort_key,
    )
    tracks = [(path, path.stat().st_size) for path in files]
    if (
        not 1 <= len(tracks) <= 256
        or any(not 1 <= size <= TRACK_BYTES for _, size in tracks)
        or sum(size for _, size in tracks) > 2 * TRACK_BYTES
    ):
        raise ClientError(
            "invalid_album",
            "Use 1–256 FLAC tracks, up to 1 GiB per track and 2 GiB per album.",
        )
    return tracks


def upload_album(client, folder, release):
    tracks = album_tracks(folder)
    batch = str(uuid4())
    base = f"/api/batches/{batch}"
    try:
        for index, (path, size) in enumerate(tracks):
            with path.open("rb") as source:
                for offset in range(0, size, CHUNK_BYTES):
                    length = min(CHUNK_BYTES, size - offset)
                    data = source.read(length)
                    if len(data) != length:
                        raise ClientError(
                            "track_changed", f"{path.name} changed size during upload."
                        )
                    chunk = client.request(
                        "PUT",
                        f"{base}/tracks/{index}",
                        data,
                        {
                            "Content-Type": "application/octet-stream",
                            "X-Chunk-Offset": str(offset),
                            "X-Track-Size": str(size),
                            "X-Chunk-SHA256": hashlib.sha256(data).hexdigest(),
                        },
                    )
                    if chunk.get("received") != offset + length:
                        raise ClientError(
                            "invalid_response",
                            "The drop box did not acknowledge the uploaded chunk.",
                        )
                if source.read(1):
                    raise ClientError(
                        "track_changed", f"{path.name} changed size during upload."
                    )
        payload = {"trackCount": len(tracks)}
        if release:
            payload["mb_release_id"] = release
        result = client.request(
            "POST",
            f"{base}/prepare",
            json.dumps(payload).encode(),
            {"Content-Type": "application/json"},
        )
        if result.get("status") not in ("prepared", "needs-review", "failed"):
            raise ClientError(
                "invalid_response", "The drop box did not return a preparation result."
            )
    except (ClientError, OSError, KeyboardInterrupt) as exc:
        try:
            client.request(
                "DELETE",
                base,
                retries=None if isinstance(exc, KeyboardInterrupt) else 0,
            )
        except ClientError:
            pass
        if isinstance(exc, KeyboardInterrupt):
            raise
        result = (
            exc.result
            if isinstance(exc, ClientError)
            else {"status": "failed", "code": "local_io", "reason": str(exc)}
        )
    return {**result, "folder": str(folder), "batchId": batch}


def uuid_arg(value):
    value = value.lower()
    if not UUID.fullmatch(value):
        raise argparse.ArgumentTypeError("expected a UUID")
    return value


def print_result(result, as_json):
    if as_json or "albums" not in result:
        print(json.dumps(result, ensure_ascii=True))
        return
    for album in result["albums"]:
        print(f"{album['folder']}: {album['status']}")
        if album.get("reason"):
            print(f"  {album['reason']}")
        if album["status"] == "needs-review":
            for candidate in album["candidates"]:
                print(
                    f"  {candidate['id']}  {candidate['artist']} — {candidate['title']}  {candidate['edition']}"
                )
            print(
                "  Upload this folder again with --mb-release-id and the chosen UUID."
            )


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--url",
        default=os.getenv("DROPBOX_URL", ""),
        help="HTTPS origin (or set DROPBOX_URL)",
    )
    parser.add_argument("--json", action="store_true", help="emit a single JSON result")
    parser.add_argument(
        "--retries",
        type=int,
        default=8,
        help="retries per request on busy or unavailable responses (default 8)",
    )
    commands = parser.add_subparsers(dest="command", required=True)
    info = commands.add_parser("info", help="read drop-box capabilities")
    info.add_argument(
        "--wake", action="store_true", help="start the container and check readiness"
    )
    upload = commands.add_parser(
        "upload", help="upload and prepare one or more album folders"
    )
    upload.add_argument("folders", nargs="+", type=Path)
    upload.add_argument(
        "--mb-release-id",
        type=uuid_arg,
        help="choose a MusicBrainz release for one album",
    )
    commands.add_parser("cancel", help="wipe a staged batch").add_argument(
        "batch", type=uuid_arg
    )
    args = parser.parse_args(argv)
    if args.retries < 0:
        parser.error("--retries must be nonnegative")
    if args.command == "upload" and args.mb_release_id and len(args.folders) != 1:
        parser.error("--mb-release-id requires exactly one album folder")

    try:
        client = Client(
            args.url,
            os.getenv("CF_ACCESS_CLIENT_ID", ""),
            os.getenv("CF_ACCESS_CLIENT_SECRET", ""),
            args.retries,
        )
        if args.command == "info":
            result = client.request(
                "GET", "/api/info?wake=1" if args.wake else "/api/info"
            )
        elif args.command == "cancel":
            result = client.request("DELETE", f"/api/batches/{args.batch}")
        else:
            albums = []
            for folder in args.folders:
                try:
                    albums.append(upload_album(client, folder, args.mb_release_id))
                except (ClientError, OSError) as exc:
                    failure = (
                        exc.result
                        if isinstance(exc, ClientError)
                        else {
                            "status": "failed",
                            "code": "local_io",
                            "reason": str(exc),
                        }
                    )
                    albums.append({**failure, "folder": str(folder)})
            statuses = {album["status"] for album in albums}
            status = (
                "failed"
                if "failed" in statuses
                else "needs-review"
                if "needs-review" in statuses
                else "prepared"
            )
            result = {"status": status, "albums": albums}
    except ClientError as error:
        result = error.result
    except KeyboardInterrupt:
        print_result({"status": "cancelled", "code": "interrupted"}, args.json)
        return 130
    print_result(result, args.json)
    return {"needs-review": 2, "failed": 1}.get(result.get("status"), 0)


if __name__ == "__main__":
    sys.exit(main())
