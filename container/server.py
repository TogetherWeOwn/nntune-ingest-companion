"""Private HTTP endpoint reached through the Access-verifying Worker."""

import hashlib
import json
import logging
import os
import re
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import time
from collections import deque
from dataclasses import dataclass, field
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

CHUNK_BYTES = 32 * 1024 * 1024
TRACK_BYTES = 1024 * 1024 * 1024
BATCH_BYTES = 2 * TRACK_BYTES
MAX_TRACKS = 256
IDLE_SECONDS = 300
HEARTBEAT_SECONDS = 15
PREP_SECONDS = 20 * 60
UPLOAD_SECONDS = 10 * 60
UUID = r"[a-f0-9]{8}-(?:[a-f0-9]{4}-){3}[a-f0-9]{12}"
BATCH_ROUTE = rf"/api/batches/(?P<batch>{UUID})"
SUBJECT = re.compile(r"(?:[a-zA-Z0-9_-]{1,128}|service:[a-zA-Z0-9._-]{1,128})")
PIPELINE = Path(__file__).with_name("pipeline.py")


class ApiError(Exception):
    def __init__(self, status, code, reason, retry_after=None):
        super().__init__(reason)
        self.status = status
        self.code = code
        self.reason = reason
        self.retry_after = retry_after


def batch_expired():
    return ApiError(
        410, "batch_expired", "Upload session expired. Upload the album again."
    )


class BodyInterrupted(ApiError):
    """The request body stopped early. Chunks accepted before it are intact."""


@dataclass
class Track:
    size: int
    received: int = 0
    chunks: dict[int, str] = field(default_factory=dict)


@dataclass
class Batch:
    key: tuple[str, str]
    path: Path
    tracks: dict[int, Track] = field(default_factory=dict)
    total: int = 0
    deadline: float = 0


class Scratch:
    def __init__(self, root):
        self.root = root
        self.lock = threading.Lock()
        self.stopping = threading.Event()
        self.batch = None
        # A first chunk can arrive after its batch has ended. These IDs do not open again.
        # A restart or 1024 newer IDs remove an entry, so a closed ID is not proof to a client.
        self.closed = deque(maxlen=1024)
        self.timer = None
        self.root.mkdir(mode=0o700, exist_ok=True)
        # A hard kill cannot execute finally. Clear abandoned data before accepting traffic.
        for abandoned in self.root.glob("batch-*"):
            shutil.rmtree(abandoned)

    def get(self, key, create=False):
        self.wipe_expired()
        if key in self.closed:
            raise batch_expired()
        if not self.batch and create:
            path = Path(tempfile.mkdtemp(prefix="batch-", dir=self.root))
            self.batch = Batch(key, path)
        if not self.batch or self.batch.key != key:
            if create:
                raise ApiError(
                    409, "batch_active", "Another album is active. Retry shortly.", 5
                )
            raise batch_expired()
        return self.batch

    def refresh(self):
        if self.timer:
            self.timer.cancel()
        self.batch.deadline = time.monotonic() + IDLE_SECONDS
        self.timer = threading.Timer(IDLE_SECONDS, self.expire)
        self.timer.daemon = True
        self.timer.start()

    def expire(self):
        with self.lock:
            self.wipe_expired()

    def wipe(self):
        if self.timer:
            self.timer.cancel()
            self.timer = None
        if self.batch:
            shutil.rmtree(self.batch.path)
            # Until a chunk is accepted, the client can still resend the first one.
            if self.batch.deadline:
                self.closed.append(self.batch.key)
            self.batch = None

    def wipe_own(self, key):
        if self.batch and self.batch.key == key:
            self.wipe()

    def close(self, key):
        self.wipe_own(key)
        if key not in self.closed:
            self.closed.append(key)

    def wipe_expired(self):
        # The deadline is 0 until the first chunk is accepted.
        if self.batch and time.monotonic() >= self.batch.deadline:
            self.wipe()


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def setup(self):
        super().setup()
        self.connection.settimeout(30)
        self.started_stream = False

    def log_message(self, *_args):
        pass

    def json_response(self, http_status, *, retry_after=None, **payload):
        body = json.dumps(payload).encode()
        self.send_response(http_status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        if retry_after is not None:
            self.send_header("Retry-After", str(retry_after))
        if self.close_connection:
            self.send_header("Connection", "close")
        self.end_headers()
        self.wfile.write(body)

    def reject(self, error):
        upload_pending = self.command == "PUT" and error.status in (409, 410, 503)
        prepare_pending = self.command == "POST" and error.code in (
            "request_busy",
            "batch_expired",
            "container_unavailable",
        )
        if upload_pending or prepare_pending:
            # These errors can arrive before reading the body. Drain it without
            # holding the scratch lock so closing TCP does not reset a large upload.
            raw = self.headers.get("Content-Length", "")
            limit = CHUNK_BYTES if self.command == "PUT" else 1024
            if re.fullmatch(r"[0-9]{1,8}", raw) and 0 < int(raw) <= limit:
                length = int(raw)
                deadline = time.monotonic() + UPLOAD_SECONDS
                try:
                    while length and time.monotonic() < deadline:
                        data = self.rfile.read1(min(length, 1024 * 1024))
                        if not data:
                            break
                        length -= len(data)
                except (ConnectionError, TimeoutError):
                    return
        self.json_response(
            error.status,
            code=error.code,
            reason=error.reason,
            retry_after=error.retry_after,
        )

    def dispatch(self, suffix, handle):
        route = re.fullmatch(BATCH_ROUTE + suffix, self.path)
        subject = self.headers.get("X-Dropbox-Subject", "")
        if not route:
            self.json_response(404, code="unknown_route", reason="Unknown API route.")
            return
        if not SUBJECT.fullmatch(subject):
            self.json_response(
                403, code="invalid_subject", reason="Invalid drop-box identity."
            )
            return
        scratch = self.server.scratch
        if not scratch.lock.acquire(timeout=0.5):
            self.reject(
                ApiError(
                    409, "request_busy", "Another request is active. Retry shortly.", 1
                )
            )
            return
        rejected = None
        key = (subject, route["batch"])
        try:
            if scratch.stopping.is_set():
                raise ApiError(
                    503,
                    "container_unavailable",
                    "The drop box is stopping. Retry shortly.",
                    5,
                )
            handle(key, route)
        except BodyInterrupted as exc:
            # Only an acknowledged chunk renews the idle window. A failed request must not.
            scratch.wipe_expired()
            rejected = exc
        except ApiError as exc:
            scratch.wipe_own(key)
            rejected = exc
        except (ConnectionError, TimeoutError):
            scratch.wipe_expired()
            self.close_connection = True
        except Exception:
            logging.exception("Drop-box request failed")
            scratch.wipe_own(key)
            if not self.started_stream:
                self.json_response(
                    500,
                    code="internal_error",
                    reason="The drop box could not finish the request.",
                )
        finally:
            scratch.lock.release()
        if rejected:
            self.reject(rejected)

    def do_GET(self):
        # The Container SDK uses a direct GET to check port readiness.
        if self.path == "/":
            self.json_response(200, status="ready")
        elif self.path == "/api/info":
            if not SUBJECT.fullmatch(self.headers.get("X-Dropbox-Subject", "")):
                self.json_response(
                    403, code="invalid_subject", reason="Invalid drop-box identity."
                )
            elif self.server.scratch.stopping.is_set():
                self.json_response(
                    503,
                    code="container_unavailable",
                    reason="The drop box is stopping. Retry shortly.",
                    retry_after=5,
                )
            else:
                self.json_response(200, status="ready")
        else:
            self.json_response(404, code="unknown_route", reason="Unknown route.")

    def do_PUT(self):
        self.close_connection = True
        self.dispatch(r"/tracks/(?P<track>[0-9]{1,3})", self.upload)

    def do_POST(self):
        self.close_connection = True
        self.dispatch(r"/prepare", self.prepare)

    def do_DELETE(self):
        self.close_connection = True
        self.dispatch("", self.cancel)

    def number_header(self, name, minimum, maximum):
        raw = self.headers.get(name, "")
        if not re.fullmatch(r"[0-9]{1,10}", raw) or not minimum <= int(raw) <= maximum:
            raise ApiError(400, "invalid_header", f"Invalid {name} header.")
        return int(raw)

    def upload(self, key, route):
        scratch = self.server.scratch
        index = int(route["track"])
        offset = self.number_header("X-Chunk-Offset", 0, TRACK_BYTES)
        size = self.number_header("X-Track-Size", 1, TRACK_BYTES)
        length = self.number_header("Content-Length", 1, CHUNK_BYTES)
        expected = self.headers.get("X-Chunk-SHA256", "")
        if (
            index >= MAX_TRACKS
            or offset >= size
            or offset % CHUNK_BYTES
            or length != min(size - offset, CHUNK_BYTES)
            or not re.fullmatch(r"[a-f0-9]{64}", expected)
        ):
            raise ApiError(
                400, "invalid_chunk", "Invalid chunk number, size or SHA-256."
            )
        batch = scratch.get(key, create=index == 0 and offset == 0)
        track = batch.tracks.get(index)
        if track is None:
            if (
                index != len(batch.tracks)
                or offset != 0
                or any(t.received != t.size for t in batch.tracks.values())
            ):
                raise ApiError(
                    409, "upload_order", "Upload each track and chunk in order."
                )
            if batch.total + size > BATCH_BYTES:
                raise ApiError(
                    413, "album_too_large", "Album exceeds the 2 GiB scratch limit."
                )
            track = batch.tracks[index] = Track(size)
            batch.total += size
        if size != track.size or offset > track.received:
            raise ApiError(
                409, "chunk_conflict", "The chunk does not match the staged track."
            )

        duplicate = offset < track.received
        if duplicate and track.chunks.get(offset) != expected:
            raise ApiError(
                409,
                "chunk_conflict",
                "The retried chunk differs from the staged chunk.",
            )
        path = batch.path / f"{index:03}.flac"
        with path.open("ab") as output:
            try:
                self.read_chunk(length, expected, None if duplicate else output)
                if not duplicate:
                    track.chunks[offset] = expected
                    track.received += length
            finally:
                # An interrupted chunk leaves no bytes behind, even if nobody retries.
                output.truncate(track.received)
        scratch.refresh()
        self.json_response(200, received=track.received)

    def read_chunk(self, length, expected, output):
        digest = hashlib.sha256()
        deadline = time.monotonic() + UPLOAD_SECONDS
        while length:
            if time.monotonic() >= deadline or self.server.scratch.stopping.is_set():
                raise BodyInterrupted(408, "upload_timeout", "Upload timed out.")
            data = self.rfile.read1(min(length, 1024 * 1024))
            if not data:
                raise BodyInterrupted(
                    400, "incomplete_body", "Chunk ended before its declared length."
                )
            length -= len(data)
            digest.update(data)
            if output:
                output.write(data)
        if digest.hexdigest() != expected:
            raise ApiError(
                422,
                "checksum_mismatch",
                "Chunk SHA-256 mismatch. Upload the album again.",
            )

    def cancel(self, key, _route):
        scratch = self.server.scratch
        try:
            scratch.get(key)
        except ApiError as error:
            scratch.close(key)
            self.json_response(
                error.status, code=error.code, reason=error.reason, closed=True
            )
        else:
            scratch.close(key)
            self.json_response(200, status="cancelled", closed=True)

    def prepare(self, key, _route):
        scratch = self.server.scratch
        batch = scratch.get(key)
        body = self.read_prepare(self.number_header("Content-Length", 1, 1024))
        # The complete request uses up the batch, so one upload is prepared at most once.
        try:
            try:
                request = json.loads(body)
            except (ValueError, RecursionError):
                raise ApiError(
                    400, "invalid_prepare", "Invalid preparation request."
                ) from None
            if not isinstance(request, dict):
                raise ApiError(400, "invalid_prepare", "Invalid preparation request.")
            count = request.get("trackCount")
            release = request.get("mb_release_id")
            if (
                type(count) is not int
                or count != len(batch.tracks)
                or any(t.size != t.received for t in batch.tracks.values())
            ):
                raise ApiError(
                    409, "upload_incomplete", "The album upload is incomplete."
                )
            if release is not None and (
                not isinstance(release, str) or not re.fullmatch(UUID, release)
            ):
                raise ApiError(
                    400,
                    "invalid_release_id",
                    "Provide one unambiguous MusicBrainz release UUID.",
                )

            as_json = self.headers.get("Accept") == "application/json"
            self.started_stream = True
            self.send_response(200)
            self.send_header(
                "Content-Type",
                "application/json" if as_json else "application/x-ndjson",
            )
            self.send_header("Connection", "close")
            self.end_headers()
            try:
                result = self.run_pipeline(batch.path, release, as_json)
            except (ConnectionError, TimeoutError):
                raise
            except Exception:
                logging.exception("Album preparation failed")
                result = {
                    "status": "failed",
                    "code": "prepare_failed",
                    "reason": "The album preparation process failed.",
                }
        finally:
            scratch.wipe()
        self.frame(result)

    def read_prepare(self, length):
        deadline = time.monotonic() + 15
        data = bytearray()
        while len(data) < length:
            if time.monotonic() >= deadline or self.server.scratch.stopping.is_set():
                raise BodyInterrupted(
                    408, "prepare_timeout", "Preparation request timed out."
                )
            part = self.rfile.read1(length - len(data))
            if not part:
                raise BodyInterrupted(
                    400,
                    "incomplete_body",
                    "Preparation request ended before its declared length.",
                )
            data.extend(part)
        return data

    def frame(self, payload):
        self.wfile.write(json.dumps(payload).encode() + b"\n")
        self.wfile.flush()

    def heartbeat(self, as_json):
        if as_json:
            # JSON parsers ignore leading whitespace. Keep both formats active during preparation.
            self.wfile.write(b"\n")
            self.wfile.flush()
        else:
            self.frame({"status": "working"})

    def run_pipeline(self, path, release, as_json):
        self.heartbeat(as_json)
        result_path = path / "result.json"
        command = [sys.executable, str(PIPELINE), str(path)]
        if release:
            command.append(release)
        env = {
            name: os.environ[name]
            for name in (
                "PATH",
                "LANG",
                "PYTHONPATH",
                "PYTHONDONTWRITEBYTECODE",
                "PYTHONUNBUFFERED",
                "ACOUSTID_API_KEY",
            )
            if name in os.environ
        }
        env.update(HOME=str(path), TMPDIR=str(path), BEETSDIR=str(path))
        proc = subprocess.Popen(command, cwd=path, env=env, start_new_session=True)
        deadline = time.monotonic() + PREP_SECONDS
        try:
            while (
                not self.server.scratch.stopping.is_set()
                and time.monotonic() < deadline
            ):
                try:
                    code = proc.wait(timeout=HEARTBEAT_SECONDS)
                except subprocess.TimeoutExpired:
                    self.heartbeat(as_json)
                    continue
                if code == 0:
                    return json.loads(result_path.read_text())
                return {
                    "status": "failed",
                    "code": "prepare_failed",
                    "reason": "The album preparation process failed.",
                }
            return {
                "status": "failed",
                "code": "prepare_interrupted",
                "reason": "Album preparation was interrupted or exceeded 20 minutes.",
            }
        finally:
            if proc.returncode is None:
                try:
                    os.killpg(proc.pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
                proc.wait()


def main():
    if os.environ.get("DROPBOX_MODE") != "prep-only":
        raise SystemExit("DROPBOX_MODE must be prep-only")
    with ThreadingHTTPServer(("0.0.0.0", 8080), Handler) as server:
        server.scratch = Scratch(Path(os.environ.get("DROPBOX_SCRATCH", "/scratch")))

        def shutdown(_signal, _frame):
            server.scratch.stopping.set()
            threading.Thread(target=server.shutdown, daemon=True).start()

        signal.signal(signal.SIGTERM, shutdown)
        signal.signal(signal.SIGINT, shutdown)
        print("Drop box ready.", flush=True)
        try:
            server.serve_forever()
        finally:
            with server.scratch.lock:
                server.scratch.wipe()


if __name__ == "__main__":
    main()
