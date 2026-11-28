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
PIPELINE = Path(__file__).with_name("pipeline.py")


class ApiError(Exception):
    def __init__(self, status, reason):
        self.status = status
        self.reason = reason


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
        self.timer = None
        self.root.mkdir(mode=0o700, exist_ok=True)
        # A hard kill cannot execute finally. Clear abandoned data before accepting traffic.
        for abandoned in self.root.glob("batch-*"):
            shutil.rmtree(abandoned)

    def get(self, key, create=False):
        if self.batch and time.monotonic() >= self.batch.deadline:
            self.wipe()
        if not self.batch and create:
            path = Path(tempfile.mkdtemp(prefix="batch-", dir=self.root))
            self.batch = Batch(key, path)
        if not self.batch or self.batch.key != key:
            status = 409 if create else 410
            reason = "Another album is active." if create else "Upload session expired. Upload the album again."
            raise ApiError(status, reason)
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
            if self.batch and time.monotonic() >= self.batch.deadline:
                self.wipe()

    def wipe(self):
        if self.timer:
            self.timer.cancel()
            self.timer = None
        if self.batch:
            shutil.rmtree(self.batch.path)
            self.batch = None


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def setup(self):
        super().setup()
        self.connection.settimeout(30)
        self.started_stream = False

    def log_message(self, *_args):
        pass

    def json_response(self, status, **payload):
        body = json.dumps(payload).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        if self.close_connection:
            self.send_header("Connection", "close")
        self.end_headers()
        self.wfile.write(body)

    def dispatch(self, suffix, handle):
        route = re.fullmatch(BATCH_ROUTE + suffix, self.path)
        subject = self.headers.get("X-Dropbox-Subject", "")
        if not route or not re.fullmatch(r"[a-zA-Z0-9_-]{1,128}", subject):
            self.json_response(404, reason="Unknown API route.")
            return
        scratch = self.server.scratch
        if not scratch.lock.acquire(timeout=0.5):
            self.json_response(409, reason="Another request is active. Retry the album.")
            return
        try:
            if scratch.stopping.is_set():
                raise ApiError(503, "The drop box is stopping.")
            handle((subject, route["batch"]), route)
        except ApiError as exc:
            if scratch.batch and scratch.batch.key == (subject, route["batch"]):
                scratch.wipe()
            self.json_response(exc.status, reason=exc.reason)
        except (ConnectionError, TimeoutError):
            self.close_connection = True
        except Exception:
            logging.exception("Drop-box request failed")
            if not self.started_stream:
                self.json_response(500, reason="The drop box could not finish the request.")
        finally:
            scratch.lock.release()

    def do_GET(self):
        # The Container SDK uses a direct GET to check port readiness.
        if self.path == "/":
            self.json_response(200, status="ready")
        else:
            self.json_response(404, reason="Unknown route.")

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
            raise ApiError(400, f"Invalid {name} header.")
        return int(raw)

    def upload(self, key, route):
        scratch = self.server.scratch
        index = int(route["track"])
        offset = self.number_header("X-Chunk-Offset", 0, TRACK_BYTES)
        size = self.number_header("X-Track-Size", 1, TRACK_BYTES)
        length = self.number_header("Content-Length", 1, CHUNK_BYTES)
        expected = self.headers.get("X-Chunk-SHA256", "")
        if (index >= MAX_TRACKS or offset >= size or offset % CHUNK_BYTES
                or length != min(size - offset, CHUNK_BYTES)
                or not re.fullmatch(r"[a-f0-9]{64}", expected)):
            raise ApiError(400, "Invalid chunk number, size or SHA-256.")
        batch = scratch.get(key, create=index == 0 and offset == 0)
        ready = False
        try:
            track = batch.tracks.get(index)
            if track is None:
                if (index != len(batch.tracks) or offset != 0
                        or any(t.received != t.size for t in batch.tracks.values())):
                    raise ApiError(409, "Upload each track and chunk in order.")
                if batch.total + size > BATCH_BYTES:
                    raise ApiError(413, "Album exceeds the 2 GiB scratch limit.")
                track = batch.tracks[index] = Track(size)
                batch.total += size
            if size != track.size or offset > track.received:
                raise ApiError(409, "The chunk does not match the staged track.")

            duplicate = offset < track.received
            if duplicate and track.chunks.get(offset) != expected:
                raise ApiError(409, "The retried chunk differs from the staged chunk.")
            path = batch.path / f"{index:03}.flac"
            with path.open("ab") as output:
                self.read_chunk(length, expected, None if duplicate else output)
            if not duplicate:
                track.chunks[offset] = expected
                track.received += length
            scratch.refresh()
            ready = True
        finally:
            if not ready:
                scratch.wipe()
        self.json_response(200, received=track.received)

    def read_chunk(self, length, expected, output):
        digest = hashlib.sha256()
        deadline = time.monotonic() + UPLOAD_SECONDS
        while length:
            if time.monotonic() >= deadline or self.server.scratch.stopping.is_set():
                raise ApiError(408, "Upload timed out.")
            data = self.rfile.read1(min(length, 1024 * 1024))
            if not data:
                raise ApiError(400, "Chunk ended before its declared length.")
            length -= len(data)
            digest.update(data)
            if output:
                output.write(data)
        if digest.hexdigest() != expected:
            raise ApiError(422, "Chunk SHA-256 mismatch. Upload the album again.")

    def cancel(self, key, _route):
        self.server.scratch.get(key)
        self.server.scratch.wipe()
        self.json_response(200, status="cancelled")

    def prepare(self, key, _route):
        scratch = self.server.scratch
        batch = scratch.get(key)
        try:
            length = self.number_header("Content-Length", 1, 1024)
            try:
                request = json.loads(self.read_prepare(length))
            except (ValueError, RecursionError):
                raise ApiError(400, "Invalid preparation request.") from None
            if not isinstance(request, dict):
                raise ApiError(400, "Invalid preparation request.")
            count, release = request.get("trackCount"), request.get("releaseId")
            if (type(count) is not int or count != len(batch.tracks)
                    or any(t.size != t.received for t in batch.tracks.values())):
                raise ApiError(409, "The album upload is incomplete.")
            if release is not None and (not isinstance(release, str) or not re.fullmatch(UUID, release)):
                raise ApiError(400, "Enter a MusicBrainz release UUID.")

            self.started_stream = True
            self.send_response(200)
            self.send_header("Content-Type", "application/x-ndjson")
            self.send_header("Connection", "close")
            self.end_headers()
            try:
                result = self.run_pipeline(batch.path, release)
            except (ConnectionError, TimeoutError):
                raise
            except Exception:
                logging.exception("Album preparation failed")
                result = {"status": "failed", "reason": "The album preparation process failed."}
        finally:
            # The final frame acknowledges that the audio and the beets DB are gone.
            scratch.wipe()
        self.frame(result)

    def read_prepare(self, length):
        deadline = time.monotonic() + 15
        data = bytearray()
        while len(data) < length:
            if time.monotonic() >= deadline or self.server.scratch.stopping.is_set():
                raise ApiError(408, "Preparation request timed out.")
            part = self.rfile.read1(length - len(data))
            if not part:
                raise ApiError(400, "Preparation request ended before its declared length.")
            data.extend(part)
        return data

    def frame(self, payload):
        self.wfile.write(json.dumps(payload).encode() + b"\n")
        self.wfile.flush()

    def run_pipeline(self, path, release):
        self.frame({"status": "working"})
        result_path = path / "result.json"
        command = [sys.executable, str(PIPELINE), str(path)]
        if release:
            command.append(release)
        # Redirect per-session state and temporary files from all pipeline tools to scratch.
        env = {
            name: os.environ[name]
            for name in ("PATH", "LANG", "PYTHONPATH", "PYTHONDONTWRITEBYTECODE", "PYTHONUNBUFFERED", "ACOUSTID_API_KEY")
            if name in os.environ
        }
        env.update(HOME=str(path), TMPDIR=str(path), BEETSDIR=str(path))
        proc = subprocess.Popen(command, cwd=path, env=env, start_new_session=True)
        deadline = time.monotonic() + PREP_SECONDS
        try:
            while not self.server.scratch.stopping.is_set() and time.monotonic() < deadline:
                try:
                    code = proc.wait(timeout=HEARTBEAT_SECONDS)
                except subprocess.TimeoutExpired:
                    self.frame({"status": "working"})
                    continue
                if code == 0:
                    return json.loads(result_path.read_text())
                return {"status": "failed", "reason": "The album preparation process failed."}
            return {"status": "failed", "reason": "Album preparation was interrupted or exceeded 20 minutes."}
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
