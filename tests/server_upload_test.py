import hashlib
import importlib.util
import json
import socket
import struct
import tempfile
import threading
import time
import unittest
from contextlib import suppress
from http.client import HTTPConnection, HTTPException
from http.server import ThreadingHTTPServer
from pathlib import Path
from unittest.mock import Mock, patch
from uuid import uuid4


def load_server():
    path = Path(__file__).resolve().parents[1] / "container" / "server.py"
    spec = importlib.util.spec_from_file_location("dropbox_server", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


server = load_server()

CHUNK = 16 * 1024
SUBJECT = "service:upload.fixture"
PIPELINE_STUB = """
import hashlib, json, sys
from pathlib import Path

folder = Path(sys.argv[1])
files = {{
    path.name: [path.stat().st_size, hashlib.sha256(path.read_bytes()).hexdigest()]
    for path in sorted(folder.glob("*.flac"))
}}
with open({runs!r}, "a", encoding="utf-8") as log:
    log.write(json.dumps(files) + "\\n")
result = {{"status": "prepared", "trackCount": len(files)}}
(folder / "result.json").write_text(json.dumps(result), encoding="utf-8")
"""


def synthetic_track(seed, size):
    blocks = []
    index = 0
    while sum(len(part) for part in blocks) < size:
        blocks.append(hashlib.sha256(f"{seed}:{index}".encode()).digest())
        index += 1
    return b"".join(blocks)[:size]


def split_chunks(data):
    return [
        (offset, data[offset : offset + CHUNK]) for offset in range(0, len(data), CHUNK)
    ]


class FaultingHandler(server.Handler):
    def setup(self):
        super().setup()
        self.connection.settimeout(self.server.socket_timeout)
        if self.server.drop_next_response:
            self.server.drop_next_response = False
            wfile = self.wfile

            def fail_write(_data):
                raise ConnectionResetError("dropped response")

            wfile.write = fail_write


class ServerUploadTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        self.scratch = root / "scratch"
        self.runs = root / "runs.jsonl"
        self.runs.touch()
        pipeline = root / "pipeline.py"
        pipeline.write_text(PIPELINE_STUB.format(runs=str(self.runs)), encoding="utf-8")
        self.elapsed = 100.0
        self.tick = 0.0
        self.tracks = [
            synthetic_track("track-0", 2 * CHUNK + 1234),
            synthetic_track("track-1", 2 * CHUNK + 2345),
        ]
        self.expected_prepared = {
            f"{index:03}.flac": [len(data), hashlib.sha256(data).hexdigest()]
            for index, data in enumerate(self.tracks)
        }
        for name, value in (
            ("CHUNK_BYTES", CHUNK),
            ("PIPELINE", pipeline),
            ("time", Mock(monotonic=self.clock)),
        ):
            self.enterContext(patch.object(server, name, value))
        self.start_server()

    def clock(self):
        self.elapsed += self.tick
        return self.elapsed

    def start_server(self, *, socket_timeout=5.0):
        http = ThreadingHTTPServer(("127.0.0.1", 0), FaultingHandler)
        http.scratch = server.Scratch(self.scratch)
        http.socket_timeout = socket_timeout
        http.drop_next_response = False
        threading.Thread(
            target=http.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True
        ).start()
        self.addCleanup(self.stop_server, http)
        self.http = http

    def stop_server(self, http):
        http.shutdown()
        http.server_close()
        if http.scratch.timer:
            http.scratch.timer.cancel()

    def restart_server(self, *, socket_timeout=5.0):
        self.stop_server(self.http)
        self.runs.write_text("", encoding="utf-8")
        self.elapsed = 100.0
        self.tick = 0.0
        self.start_server(socket_timeout=socket_timeout)

    def staged_files(self):
        with self.http.scratch.lock:
            return {
                path.name: path.read_bytes()
                for path in sorted(self.scratch.glob("*/*.flac"))
            }

    def scratch_entries(self):
        with self.http.scratch.lock:
            return list(self.scratch.iterdir())

    def prepared_runs(self):
        return [
            json.loads(line)
            for line in self.runs.read_text(encoding="utf-8").splitlines()
        ]

    def request(self, method, path, body=b"", headers=None, *, subject=SUBJECT):
        conn = HTTPConnection("127.0.0.1", self.http.server_port, timeout=5)
        try:
            conn.request(
                method,
                path,
                body if body else None,
                {"X-Dropbox-Subject": subject, **(headers or {})},
            )
            response = conn.getresponse()
            return (
                response.status,
                response.getheader("Retry-After"),
                json.loads(response.read()),
            )
        finally:
            conn.close()

    def put_chunk(
        self, batch, track_index, offset, data, total, *, digest=None, subject=SUBJECT
    ):
        return self.request(
            "PUT",
            f"/api/batches/{batch}/tracks/{track_index}",
            data,
            {
                "X-Chunk-Offset": str(offset),
                "X-Track-Size": str(total),
                "X-Chunk-SHA256": digest or hashlib.sha256(data).hexdigest(),
            },
            subject=subject,
        )

    def prepare(self, batch, track_count=2, *, subject=SUBJECT):
        return self.request(
            "POST",
            f"/api/batches/{batch}/prepare",
            json.dumps({"trackCount": track_count}).encode(),
            {"Accept": "application/json"},
            subject=subject,
        )

    def send_interrupted(
        self, method, path, headers, body, cut_at, fault, *, wait_disk_growth=False
    ):
        before_bytes = sum(len(data) for data in self.staged_files().values())
        start_elapsed = self.elapsed
        head = [
            f"{method} {path} HTTP/1.1",
            f"Host: 127.0.0.1:{self.http.server_port}",
            f"X-Dropbox-Subject: {SUBJECT}",
            *(f"{name}: {value}" for name, value in headers.items()),
            f"Content-Length: {len(body)}",
            "",
            "",
        ]
        reply_parts = []
        with socket.create_connection(
            ("127.0.0.1", self.http.server_port), timeout=5
        ) as sock:
            sock.sendall("\r\n".join(head).encode() + body[:cut_at])
            deadline = time.monotonic() + 3.0
            if wait_disk_growth:
                while time.monotonic() < deadline:
                    current = sum(
                        path.stat().st_size for path in self.scratch.glob("*/*.flac")
                    )
                    if current > before_bytes:
                        break
                    time.sleep(0.005)
                else:
                    self.fail("partial chunk bytes never reached scratch")
            else:
                while time.monotonic() < deadline and not (
                    self.http.scratch.lock.locked() or self.elapsed > start_elapsed
                ):
                    time.sleep(0.005)
            if fault == "eof":
                sock.shutdown(socket.SHUT_WR)
                with suppress(ConnectionError, TimeoutError):
                    while part := sock.recv(4096):
                        reply_parts.append(part)
            elif fault == "reset":
                sock.setsockopt(
                    socket.SOL_SOCKET, socket.SO_LINGER, struct.pack("ii", 1, 0)
                )
            elif fault == "stalled":
                self.assertEqual(sock.recv(1), b"")
            elif fault == "timeout":
                with suppress(ConnectionError, TimeoutError):
                    while part := sock.recv(4096):
                        reply_parts.append(part)
            else:
                self.fail(f"unknown fault: {fault}")
        with self.http.scratch.lock:
            self.tick = 0.0
        return b"".join(reply_parts)

    def interrupt_chunk(
        self,
        batch,
        track_index,
        offset,
        data,
        total,
        cut_at,
        fault,
        *,
        wait_disk_growth=False,
    ):
        return self.send_interrupted(
            "PUT",
            f"/api/batches/{batch}/tracks/{track_index}",
            {
                "X-Chunk-Offset": str(offset),
                "X-Track-Size": str(total),
                "X-Chunk-SHA256": hashlib.sha256(data).hexdigest(),
            },
            data,
            cut_at,
            fault,
            wait_disk_growth=wait_disk_growth,
        )

    def finish_album_from(self, batch, start_track, start_chunk_index):
        for track_index, track in enumerate(self.tracks):
            if track_index < start_track:
                continue
            chunks = split_chunks(track)
            first = start_chunk_index if track_index == start_track else 0
            for offset, chunk in chunks[first:]:
                status, _, body = self.put_chunk(
                    batch, track_index, offset, chunk, len(track)
                )
                self.assertEqual(
                    (status, body), (200, {"received": offset + len(chunk)})
                )
        status, _, body = self.prepare(batch, len(self.tracks))
        self.assertEqual(
            (status, body),
            (200, {"status": "prepared", "trackCount": len(self.tracks)}),
        )
        self.assertEqual(self.prepared_runs(), [self.expected_prepared])
        self.assertEqual(self.scratch_entries(), [])

    def test_interrupted_first_chunk_frees_scratch_and_allows_same_batch_retry(self):
        for fault in ("eof", "reset", "stalled"):
            with self.subTest(fault=fault):
                self.restart_server(socket_timeout=0.2 if fault == "stalled" else 5.0)
                batch = str(uuid4())
                first_offset, first_chunk = split_chunks(self.tracks[0])[0]
                reply = self.interrupt_chunk(
                    batch,
                    0,
                    first_offset,
                    first_chunk,
                    len(self.tracks[0]),
                    cut_at=12000,
                    fault=fault,
                    wait_disk_growth=True,
                )
                if fault == "eof":
                    self.assertIn(b"400 Bad Request", reply)
                    self.assertIn(b"incomplete_body", reply)
                self.assertEqual(self.scratch_entries(), [])
                self.finish_album_from(batch, 0, 0)

    def test_interrupted_chunks_preserve_accepted_tracks_and_trim_partial_bytes(self):
        cases = [
            (0, 1, 500, "eof", False),
            (0, 1, 12000, "reset", True),
            (0, 2, 500, "stalled", False),
            (1, 0, 500, "eof", False),
            (1, 0, 12000, "reset", True),
            (1, 1, 12000, "eof", True),
            (1, 1, 12000, "stalled", True),
            (1, 2, 500, "reset", False),
        ]
        for track_index, chunk_index, cut_at, fault, wait_disk_growth in cases:
            with self.subTest(
                track=track_index,
                chunk=chunk_index,
                cut_at=cut_at,
                fault=fault,
            ):
                self.restart_server(socket_timeout=0.2 if fault == "stalled" else 5.0)
                batch = str(uuid4())
                expected_staged = {}
                for prev_track in range(track_index):
                    track = self.tracks[prev_track]
                    for offset, chunk in split_chunks(track):
                        status, _, _ = self.put_chunk(
                            batch, prev_track, offset, chunk, len(track)
                        )
                        self.assertEqual(status, 200)
                    expected_staged[f"{prev_track:03}.flac"] = track
                current_track = self.tracks[track_index]
                current_chunks = split_chunks(current_track)
                accepted_prefix = b""
                for offset, chunk in current_chunks[:chunk_index]:
                    status, _, _ = self.put_chunk(
                        batch, track_index, offset, chunk, len(current_track)
                    )
                    self.assertEqual(status, 200)
                    accepted_prefix += chunk
                expected_staged[f"{track_index:03}.flac"] = accepted_prefix

                cut_offset, cut_chunk = current_chunks[chunk_index]
                reply = self.interrupt_chunk(
                    batch,
                    track_index,
                    cut_offset,
                    cut_chunk,
                    len(current_track),
                    cut_at=cut_at,
                    fault=fault,
                    wait_disk_growth=wait_disk_growth,
                )
                if fault == "eof":
                    self.assertIn(b"incomplete_body", reply)
                self.assertEqual(self.staged_files(), expected_staged)
                self.finish_album_from(batch, track_index, chunk_index)

    def test_repeated_interruptions_on_same_chunk_never_accumulate_bytes(self):
        batch = str(uuid4())
        for offset, chunk in split_chunks(self.tracks[0]):
            self.assertEqual(
                self.put_chunk(batch, 0, offset, chunk, len(self.tracks[0]))[0], 200
            )
        t1_chunks = split_chunks(self.tracks[1])
        self.assertEqual(
            self.put_chunk(
                batch, 1, t1_chunks[0][0], t1_chunks[0][1], len(self.tracks[1])
            )[0],
            200,
        )
        offset1, chunk1 = t1_chunks[1]
        for cut_at, fault, wait_disk in (
            (500, "eof", False),
            (12000, "reset", True),
            (9000, "eof", True),
        ):
            self.interrupt_chunk(
                batch,
                1,
                offset1,
                chunk1,
                len(self.tracks[1]),
                cut_at=cut_at,
                fault=fault,
                wait_disk_growth=wait_disk,
            )
            self.assertEqual(
                self.staged_files(),
                {"000.flac": self.tracks[0], "001.flac": t1_chunks[0][1]},
            )
        self.finish_album_from(batch, 1, 1)

    def test_interrupted_prepare_body_preserves_tracks_and_retry_prepares_once(self):
        payload = json.dumps({"trackCount": len(self.tracks)}).encode()
        for fault in ("eof", "reset", "stalled", "timeout"):
            with self.subTest(fault=fault):
                self.restart_server(socket_timeout=0.2 if fault == "stalled" else 5.0)
                batch = str(uuid4())
                for track_index, track in enumerate(self.tracks):
                    for offset, chunk in split_chunks(track):
                        self.assertEqual(
                            self.put_chunk(
                                batch, track_index, offset, chunk, len(track)
                            )[0],
                            200,
                        )
                if fault == "timeout":
                    self.tick = 16.0
                reply = self.send_interrupted(
                    "POST",
                    f"/api/batches/{batch}/prepare",
                    {"Accept": "application/json"},
                    payload,
                    cut_at=len(payload) - 2,
                    fault=fault,
                )
                if fault == "eof":
                    self.assertIn(b"incomplete_body", reply)
                elif fault == "timeout":
                    self.assertIn(b"prepare_timeout", reply)
                self.assertEqual(
                    self.staged_files(),
                    {"000.flac": self.tracks[0], "001.flac": self.tracks[1]},
                )
                self.assertEqual(self.prepared_runs(), [])
                status, _, body = self.prepare(batch, len(self.tracks))
                self.assertEqual(
                    (status, body), (200, {"status": "prepared", "trackCount": 2})
                )
                self.assertEqual(self.prepared_runs(), [self.expected_prepared])
                self.assertEqual(self.scratch_entries(), [])
                replay_status, _, replay_body = self.prepare(batch, len(self.tracks))
                self.assertEqual(
                    (replay_status, replay_body["code"]), (410, "batch_expired")
                )
                late_status, _, late_body = self.put_chunk(
                    batch,
                    0,
                    0,
                    split_chunks(self.tracks[0])[0][1],
                    len(self.tracks[0]),
                )
                self.assertEqual(
                    (late_status, late_body["code"]), (410, "batch_expired")
                )

    def test_dropped_200_response_keeps_accepted_chunk_and_duplicate_retry_avoids_duplication(
        self,
    ):
        for stage in ("first_chunk", "past_idle_window"):
            with self.subTest(stage=stage):
                self.restart_server()
                batch = str(uuid4())
                t0_chunks = split_chunks(self.tracks[0])
                t1_chunks = split_chunks(self.tracks[1])
                if stage == "first_chunk":
                    self.http.drop_next_response = True
                    with self.assertRaises((ConnectionError, HTTPException)):
                        self.put_chunk(
                            batch, 0, 0, t0_chunks[0][1], len(self.tracks[0])
                        )
                    self.assertEqual(self.staged_files(), {"000.flac": t0_chunks[0][1]})
                    status, _, body = self.put_chunk(
                        batch, 0, 0, t0_chunks[0][1], len(self.tracks[0])
                    )
                    self.assertEqual(
                        (status, body), (200, {"received": len(t0_chunks[0][1])})
                    )
                    self.assertEqual(self.staged_files(), {"000.flac": t0_chunks[0][1]})
                    self.finish_album_from(batch, 0, 1)
                else:
                    for offset, chunk in t0_chunks:
                        self.assertEqual(
                            self.put_chunk(
                                batch, 0, offset, chunk, len(self.tracks[0])
                            )[0],
                            200,
                        )
                    self.elapsed += server.IDLE_SECONDS - 2.0
                    self.tick = 1.0
                    self.http.drop_next_response = True
                    with self.assertRaises((ConnectionError, HTTPException)):
                        self.put_chunk(
                            batch, 1, 0, t1_chunks[0][1], len(self.tracks[1])
                        )
                    with self.http.scratch.lock:
                        self.tick = 0.0
                    self.assertEqual(
                        self.staged_files(),
                        {"000.flac": self.tracks[0], "001.flac": t1_chunks[0][1]},
                    )
                    status, _, body = self.put_chunk(
                        batch, 1, 0, t1_chunks[0][1], len(self.tracks[1])
                    )
                    self.assertEqual(
                        (status, body), (200, {"received": len(t1_chunks[0][1])})
                    )
                    self.assertEqual(
                        self.staged_files(),
                        {"000.flac": self.tracks[0], "001.flac": t1_chunks[0][1]},
                    )
                    self.finish_album_from(batch, 1, 1)

    def test_duplicate_retry_of_earlier_chunk_complete_or_interrupted_never_truncates_or_duplicates(
        self,
    ):
        batch = str(uuid4())
        t0_chunks = split_chunks(self.tracks[0])
        t1_chunks = split_chunks(self.tracks[1])
        for offset, chunk in t0_chunks:
            self.assertEqual(
                self.put_chunk(batch, 0, offset, chunk, len(self.tracks[0]))[0], 200
            )
        for offset, chunk in t1_chunks[:2]:
            self.assertEqual(
                self.put_chunk(batch, 1, offset, chunk, len(self.tracks[1]))[0], 200
            )
        expected = {
            "000.flac": self.tracks[0],
            "001.flac": t1_chunks[0][1] + t1_chunks[1][1],
        }
        for track_index, chunks, total in (
            (0, t0_chunks, len(self.tracks[0])),
            (1, t1_chunks, len(self.tracks[1])),
        ):
            for fault in ("eof", "reset"):
                self.interrupt_chunk(
                    batch,
                    track_index,
                    0,
                    chunks[0][1],
                    total,
                    cut_at=500,
                    fault=fault,
                )
                self.assertEqual(self.staged_files(), expected)
            status, _, body = self.put_chunk(batch, track_index, 0, chunks[0][1], total)
            self.assertEqual(
                (status, body),
                (200, {"received": len(expected[f"{track_index:03}.flac"])}),
            )
            self.assertEqual(self.staged_files(), expected)
        self.finish_album_from(batch, 1, 2)

        for conflict_kind in ("header_digest", "body_bytes"):
            with self.subTest(conflict_kind=conflict_kind):
                self.restart_server()
                batch = str(uuid4())
                chunk = t0_chunks[0][1]
                self.assertEqual(
                    self.put_chunk(batch, 0, 0, chunk, len(self.tracks[0]))[0], 200
                )
                if conflict_kind == "header_digest":
                    status, _, body = self.put_chunk(
                        batch, 0, 0, chunk, len(self.tracks[0]), digest="0" * 64
                    )
                    self.assertEqual((status, body["code"]), (409, "chunk_conflict"))
                else:
                    tampered = bytes([chunk[0] ^ 0xFF]) + chunk[1:]
                    status, _, body = self.put_chunk(
                        batch,
                        0,
                        0,
                        tampered,
                        len(self.tracks[0]),
                        digest=hashlib.sha256(chunk).hexdigest(),
                    )
                    self.assertEqual((status, body["code"]), (422, "checksum_mismatch"))
                self.assertEqual(self.scratch_entries(), [])

    def test_busy_and_other_caller_errors_preserve_accepted_tracks(self):
        batch = str(uuid4())
        other_batch = str(uuid4())
        t0_chunks = split_chunks(self.tracks[0])
        t1_chunks = split_chunks(self.tracks[1])
        for offset, chunk in t0_chunks:
            self.assertEqual(
                self.put_chunk(batch, 0, offset, chunk, len(self.tracks[0]))[0], 200
            )
        self.assertEqual(
            self.put_chunk(batch, 1, 0, t1_chunks[0][1], len(self.tracks[1]))[0], 200
        )

        with self.http.scratch.lock:
            status, retry, body = self.put_chunk(
                batch, 1, CHUNK, t1_chunks[1][1], len(self.tracks[1])
            )
            self.assertEqual((status, retry, body["code"]), (409, "1", "request_busy"))

        status, retry, body = self.put_chunk(
            other_batch, 0, 0, b"other", 5, subject="service:other.caller"
        )
        self.assertEqual((status, retry, body["code"]), (409, "5", "batch_active"))
        status, _, body = self.request(
            "DELETE", f"/api/batches/{batch}", subject="service:other.caller"
        )
        self.assertEqual((status, body["code"]), (410, "batch_expired"))

        self.assertEqual(
            self.staged_files(),
            {"000.flac": self.tracks[0], "001.flac": t1_chunks[0][1]},
        )
        self.finish_album_from(batch, 1, 1)


if __name__ == "__main__":
    unittest.main()
