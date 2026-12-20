import hashlib
import http.client
import importlib.util
import io
import itertools
import json
import os
import socket
import struct
import tempfile
import threading
import time
import unittest
from contextlib import redirect_stderr, redirect_stdout, suppress
from email.message import Message
from http.server import ThreadingHTTPServer
from pathlib import Path
from unittest.mock import Mock, patch
from urllib.error import HTTPError
from urllib.request import HTTPSHandler, build_opener


def load(name, path):
    spec = importlib.util.spec_from_file_location(
        name, Path(__file__).resolve().parents[1] / path
    )
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


cli = load("dropbox_client", "scripts/dropbox-client.py")
server = load("server", "container/server.py")

ORIGIN = "https://drop.example"
RELEASE_ID = "11111111-aaaa-4444-8888-555555555555"


def response(payload, status=200, retry_after=None):
    headers = Message()
    headers["Content-Type"] = "application/json"
    if retry_after is not None:
        headers["Retry-After"] = str(retry_after)
    return HTTPError(
        ORIGIN, status, "fixture", headers, io.BytesIO(json.dumps(payload).encode())
    )


class ClientTests(unittest.TestCase):
    def setUp(self):
        self.client = cli.Client(ORIGIN, "fixture.access", "fixture-secret", 3)
        self.client.opener = Mock()
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.folder = Path(tmp.name)

    def test_chunked_upload_hashes_order_and_override(self):
        disc = self.folder / "Disc 1"
        disc.mkdir()
        (disc / "._ignore.flac").write_bytes(b"ignored")
        (self.folder / "__MACOSX").mkdir()
        (self.folder / "__MACOSX" / "ignore.flac").write_bytes(b"ignored")
        with (disc / "02.FLAC").open("wb") as track:
            track.seek(cli.CHUNK_BYTES)
            track.write(b"tail")
        (disc / "10.flac").write_bytes(b"next")
        calls = []

        def send(request, *, timeout):
            method = request.get_method()
            self.assertEqual(
                request.get_header("Cf-access-client-id"), "fixture.access"
            )
            self.assertEqual(
                request.get_header("Cf-access-client-secret"), "fixture-secret"
            )
            self.assertEqual(request.get_header("Accept"), "application/json")
            self.assertEqual(request.get_header("Origin"), ORIGIN)
            self.assertEqual(
                request.get_header("User-agent"), "nntune-dropbox-client/1.0"
            )
            if method == "POST":
                self.assertTrue(request.selector.endswith("/prepare"))
                self.assertEqual(
                    json.loads(request.data),
                    {"trackCount": 2, "mb_release_id": RELEASE_ID},
                )
                return response({"status": "prepared", "release": {"id": RELEASE_ID}})
            self.assertEqual(method, "PUT")
            self.assertEqual(
                request.get_header("X-chunk-sha256"),
                hashlib.sha256(request.data).hexdigest(),
            )
            offset = int(request.get_header("X-chunk-offset"))
            calls.append(
                (
                    request.selector.rsplit("/", 1)[-1],
                    offset,
                    len(request.data),
                    int(request.get_header("X-track-size")),
                )
            )
            return response({"received": offset + len(request.data)})

        self.client.opener.open.side_effect = send
        result = cli.upload_album(self.client, self.folder, RELEASE_ID)
        self.assertEqual(result["status"], "prepared")
        self.assertEqual(
            calls,
            [
                ("0", 0, cli.CHUNK_BYTES, cli.CHUNK_BYTES + 4),
                ("0", cli.CHUNK_BYTES, 4, cli.CHUNK_BYTES + 4),
                ("1", 0, 4, 4),
            ],
        )

    def test_retries_use_server_hint_and_never_retry_terminal_conflicts(self):
        retryable = [
            response({"code": "batch_active"}, 409, 5),
            response({"code": "request_busy"}, 409, 1),
            response({"code": "container_unavailable"}, 503),
            response({"code": "prepare_timeout"}, 408),
            response({"code": "incomplete_body"}, 400),
            response({"received": 3}),
        ]
        self.client.retries = 5
        self.client.opener.open.side_effect = retryable
        with patch.object(cli.time, "sleep") as sleep:
            result = self.client.request("PUT", "/api/batches/fixture/tracks/0", b"abc")
        self.assertEqual(result, {"received": 3})
        self.assertEqual(
            [call.args[0] for call in sleep.call_args_list], [5, 1, 4, 8, 16]
        )
        self.assertTrue(
            all(
                call.args[0].data == b"abc"
                for call in self.client.opener.open.call_args_list
            )
        )
        self.client.opener.open.reset_mock(side_effect=True)
        self.client.opener.open.side_effect = response(
            {"code": "chunk_conflict", "reason": "conflict"}, 409
        )
        with self.assertRaises(cli.ClientError) as raised:
            self.client.request("PUT", "/api/batches/fixture/tracks/0", b"abc")
        self.assertEqual(
            raised.exception.result,
            {
                "status": "failed",
                "code": "chunk_conflict",
                "reason": "conflict",
                "httpStatus": 409,
            },
        )
        self.client.opener.open.assert_called_once()

    def test_redirects_never_send_credentials_to_another_host(self):
        class RedirectingHTTPS(HTTPSHandler):
            def https_open(self, request):
                calls.append(request.full_url)
                redirect = response({}, 302)
                redirect.headers["Location"] = "https://other.example/"
                return redirect

        calls = []
        self.client.opener = build_opener(cli.NoRedirect(), RedirectingHTTPS())
        with self.assertRaises(cli.ClientError) as raised:
            self.client.request("GET", "/api/info")
        self.assertEqual(raised.exception.result["httpStatus"], 302)
        self.assertEqual(calls, [ORIGIN + "/api/info"])
        for invalid in (
            "http://drop.example",
            "https://user@drop.example",
            "https://drop.example/api",
        ):
            with self.assertRaises(cli.ClientError):
                cli.Client(invalid, "test", "test", 0)

    def test_upload_transport_reset_retries_the_same_chunk(self):
        self.client.opener.open.side_effect = [
            BrokenPipeError(),
            response({"received": 3}),
        ]
        with patch.object(cli.time, "sleep") as sleep:
            self.assertEqual(
                self.client.request("PUT", "/api/batches/fixture/tracks/0", b"abc"),
                {"received": 3},
            )
        sleep.assert_called_once_with(1)
        requests = [call.args[0] for call in self.client.opener.open.call_args_list]
        self.assertEqual(
            [(request.selector, request.data) for request in requests],
            [(requests[0].selector, b"abc")] * 2,
        )

        self.client.opener.open.reset_mock(side_effect=True)
        self.client.opener.open.side_effect = BrokenPipeError()
        with self.assertRaises(cli.ClientError):
            self.client.request("POST", "/api/batches/fixture/prepare", b"{}")
        self.client.opener.open.assert_called_once()

    def test_review_json_preserves_all_candidates_across_folders(self):
        first, second = self.folder / "first", self.folder / "second"
        candidates = [
            {
                "id": RELEASE_ID,
                "title": "One",
                "artist": "Artist",
                "edition": "2020",
                "tracks": 1,
            },
            {
                "id": "22222222-aaaa-4444-8888-555555555555",
                "title": "Two",
                "artist": "Artist",
                "edition": "2021",
                "tracks": 1,
            },
        ]
        for folder in (first, second):
            folder.mkdir()
            (folder / "one.flac").write_bytes(b"abc")
        self.client.opener.open.side_effect = [
            response({"received": 3}),
            response(
                {
                    "status": "needs-review",
                    "reason": "Ambiguous",
                    "candidates": candidates,
                }
            ),
            response({"received": 3}),
            response({"status": "prepared"}),
        ]
        with (
            patch.object(cli, "Client", return_value=self.client),
            redirect_stdout(io.StringIO()) as stdout,
        ):
            code = cli.main(["--json", "upload", str(first), str(second)])
        self.assertEqual(code, 2)
        result = json.loads(stdout.getvalue())
        self.assertEqual(result["status"], "needs-review")
        self.assertEqual(result["albums"][0]["candidates"], candidates)
        self.assertEqual(result["albums"][1]["status"], "prepared")
        self.assertNotEqual(
            result["albums"][0]["batchId"], result["albums"][1]["batchId"]
        )

    def test_cli_uses_environment_and_supports_probe_and_cancel(self):
        for command, method, path, payload in [
            (
                ["info", "--wake"],
                "GET",
                "/api/info?wake=1",
                {"status": "ok", "container": "ready"},
            ),
            (
                ["cancel", RELEASE_ID],
                "DELETE",
                "/api/batches/" + RELEASE_ID,
                {"status": "cancelled", "closed": True},
            ),
        ]:
            with (
                patch.dict(
                    os.environ,
                    {
                        "DROPBOX_URL": ORIGIN,
                        "CF_ACCESS_CLIENT_ID": "fixture.access",
                        "CF_ACCESS_CLIENT_SECRET": "fixture-secret",
                    },
                ),
                patch.object(cli, "Client", return_value=self.client) as factory,
                redirect_stdout(io.StringIO()) as stdout,
            ):
                self.client.opener.open.return_value = response(payload)
                self.assertEqual(cli.main(["--json", *command]), 0)
            factory.assert_called_once_with(
                ORIGIN, "fixture.access", "fixture-secret", 8
            )
            request = self.client.opener.open.call_args.args[0]
            self.assertEqual((request.get_method(), request.selector), (method, path))
            self.assertEqual(
                request.get_header("User-agent"), "nntune-dropbox-client/1.0"
            )
            self.assertEqual(request.get_header("Origin"), ORIGIN)
            result = json.loads(stdout.getvalue())
            if method == "DELETE":
                # The command cannot know whether the upload left a chunk on its way.
                self.assertEqual(result.pop("cleanup"), "unconfirmed")
                self.assertIn("still on its way", result.pop("cleanupReason"))
            self.assertEqual(result, payload)

    def test_origin_matches_the_workers_url_origin(self):
        for url, origin in [
            ("https://DROP.example:443/", ORIGIN),
            ("https://DROP.example:0444/", "https://drop.example:444"),
            ("https://[::1]:444/", "https://[::1]:444"),
        ]:
            with self.subTest(url=url):
                client = cli.Client(url, "fixture.access", "fixture-secret", 0)
                self.assertEqual(client.headers["Origin"], origin)


PIPELINE = """
import hashlib, json, sys
from pathlib import Path
path = Path(sys.argv[1])
digests = [hashlib.sha256(f.read_bytes()).hexdigest() for f in sorted(path.glob("*.flac"))]
with open({runs!r}, "a") as runs:
    runs.write(json.dumps(digests) + "\\n")
(path / "result.json").write_text(json.dumps({{"status": "prepared", "trackCount": len(digests)}}))
"""


CHUNK = 64 * 1024
ONE, TWO = b"one." * 8192, b"two!" * 8192


class InterruptionTests(unittest.TestCase):
    """Run the CLI against the container server with a stand-in pipeline."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        self.album, self.scratch = root / "album", root / "scratch"
        self.runs = root / "runs"
        self.album.mkdir()
        self.runs.touch()
        self.source = {"1.flac": ONE * 5, "2.flac": TWO * 5}
        for name, data in self.source.items():
            (self.album / name).write_bytes(data)
        pipeline = root / "pipeline.py"
        pipeline.write_text(PIPELINE.format(runs=str(self.runs)))
        self.elapsed = self.tick = 0
        self.sleeps = []
        for target, name, value in (
            (cli, "CHUNK_BYTES", CHUNK),
            (server, "CHUNK_BYTES", CHUNK),
            (server, "time", Mock(monotonic=self.clock)),
            (server, "PIPELINE", pipeline),
            (cli, "time", Mock(monotonic=self.clock, sleep=self.sleep)),
        ):
            self.enterContext(patch.object(target, name, value))
        self.start()

    def clock(self):
        self.elapsed += self.tick
        return time.monotonic() + self.elapsed

    def sleep(self, seconds):
        self.sleeps.append(seconds)
        self.elapsed += seconds

    def staged(self):
        return b"".join(f.read_bytes() for f in sorted(self.scratch.glob("*/*.flac")))

    def start(self):
        self.http = ThreadingHTTPServer(("127.0.0.1", 0), server.Handler)
        self.http.scratch = server.Scratch(self.scratch)
        threading.Thread(target=self.http.serve_forever, daemon=True).start()
        self.addCleanup(self.stop, self.http)
        self.client = self.connect("operator")

    def stop(self, http):
        http.shutdown()
        http.server_close()
        if http.scratch.timer:
            http.scratch.timer.cancel()

    def restart(self):
        self.stop(self.http)
        self.start()

    def connect(self, subject):
        client = cli.Client(ORIGIN, "fixture.access", "fixture-secret", 3)
        client.url = f"http://127.0.0.1:{self.http.server_port}"
        client.headers["X-Dropbox-Subject"] = subject
        return client

    def put(self, client, batch, track, offset, data, size):
        return client.request(
            "PUT",
            f"/api/batches/{batch}/tracks/{track}",
            data,
            {
                "X-Chunk-Offset": str(offset),
                "X-Track-Size": str(size),
                "X-Chunk-SHA256": hashlib.sha256(data).hexdigest(),
            },
        )

    def interrupt(self, request, fault):
        """End the request mid-body and check that only accepted bytes stay on disk."""
        scratch = self.http.scratch
        accepted = self.staged()
        upload = request.get_method() == "PUT"
        if fault == "timed out" and not upload:
            self.tick = 16  # Each look at the clock passes the 15 second limit.
        address = ("127.0.0.1", self.http.server_port)
        with socket.create_connection(address) as connection:
            head = [f"{request.get_method()} {request.selector} HTTP/1.1"]
            head += [f"{name}: {value}" for name, value in request.header_items()]
            head += [f"Content-Length: {len(request.data)}", "", ""]
            connection.sendall("\r\n".join(head).encode() + request.data[:-2])
            while upload and len(self.staged()) == len(accepted):
                pass  # Wait until part of the chunk is on disk.
            while not upload and not (scratch.lock.locked() or self.elapsed):
                pass
            if fault == "reset":
                linger = struct.pack("ii", 1, 0)
                connection.setsockopt(socket.SOL_SOCKET, socket.SO_LINGER, linger)
            elif fault == "stalled":
                self.assertEqual(connection.recv(1), b"")
            elif fault == "timed out":
                if upload:
                    self.elapsed += server.UPLOAD_SECONDS
                    connection.sendall(request.data[-2:-1])
                with suppress(ConnectionError):
                    connection.recv(1)
        with scratch.lock:
            self.tick = 0
            expired = upload and fault == "timed out"
            self.assertEqual(self.staged(), b"" if expired else accepted)

    def interrupt_once(self, client, method, path, offset, fault):
        """Record each request. Cut the first match and answer as the Worker does."""
        deliver, sent, pending = client.opener.open, [], [fault]

        def send(request, *, timeout):
            key = (
                request.get_method(),
                request.selector.split("/", 4)[-1],
                request.get_header("X-chunk-offset"),
            )
            sent.append(key)
            if key == (method, path, offset) and pending:
                fault = pending.pop()
                self.interrupt(request, fault)
                if fault == "timed out":
                    step = "upload" if method == "PUT" else "prepare"
                    return response({"code": f"{step}_timeout"}, 408)
                return response({"code": "container_unavailable"}, 503)
            return deliver(request, timeout=timeout)

        client.opener = Mock(open=send)
        return sent

    def run_upload(self, faults, deletes=(), *, as_json=True):
        """Run the CLI. Keep back chunks of a track while it has faults, and answer DELETE first
        from a list."""
        deliver, held, deletes = self.client.opener.open, [], iter(deletes)
        faults = {str(track): iter(replies) for track, replies in faults.items()}

        def send(request, *, timeout):
            if request.get_method() == "DELETE":
                reply = next(deletes, None)
            else:
                reply = next(
                    faults.get(request.selector.split("/")[-1], iter(())), None
                )
                if reply is not None:
                    held.append(request)
            if reply is None:
                return deliver(request, timeout=timeout)
            if isinstance(reply, BaseException):
                raise reply
            return response(*reply)

        self.client.opener = Mock(open=send)
        self.sleeps.clear()
        with (
            patch.object(cli, "Client", return_value=self.client),
            redirect_stdout(io.StringIO()) as stdout,
            redirect_stderr(io.StringIO()) as stderr,
        ):
            options = ["--json"] if as_json else []
            code = cli.main([*options, "upload", str(self.album)])
        self.client.opener = Mock(open=deliver)
        return code, stdout.getvalue(), stderr.getvalue(), held

    def prepared(self):
        return [json.loads(line) for line in self.runs.read_text().splitlines()]

    def test_interrupted_track_or_prepare_resumes_with_every_accepted_chunk(self):
        uploads = [
            ("PUT", f"tracks/{track}", offset)
            for track in (0, 1)
            for offset in ("0", str(CHUNK), str(2 * CHUNK))
        ]
        requests = [*uploads, ("POST", "prepare", None)]
        digests = [hashlib.sha256(data).hexdigest() for data in self.source.values()]
        setup = server.Handler.setup

        def impatient(handler):
            setup(handler)
            handler.connection.settimeout(0.5)

        for cut in (3, 4, 5, 6):
            for fault in ("closed", "reset", "stalled", "timed out"):
                if fault == "timed out" and cut != 6:
                    continue  # A chunk times out after the idle window. See below.
                with (
                    self.subTest(request=requests[cut], fault=fault),
                    patch.object(server.Handler, "setup", impatient),
                ):
                    self.restart()
                    self.runs.write_text("")
                    sent = self.interrupt_once(self.client, *requests[cut], fault)
                    result = cli.upload_album(self.client, self.album, None)
                    self.assertEqual(result["status"], "prepared", result)
                    self.assertEqual(result["trackCount"], 2)
                    self.assertEqual(self.prepared(), [digests])
                    self.assertEqual(
                        sent,
                        [*requests[: cut + 1], requests[cut], *requests[cut + 1 :]],
                    )
                    self.assertEqual(list(self.scratch.iterdir()), [])
        for name, data in self.source.items():
            self.assertEqual((self.album / name).read_bytes(), data)

    def test_failed_requests_never_extend_the_idle_window(self):
        for retry_after_expiry in (False, True):
            with self.subTest(retry_after_expiry=retry_after_expiry):
                self.restart()
                batch = cli.uuid4()
                self.client.retries = 0
                self.put(self.client, batch, 0, 0, ONE, len(ONE))
                send = self.client.opener
                for fault in ("closed", "reset", "closed"):
                    self.elapsed += server.IDLE_SECONDS / 3 - 1
                    self.client.opener = send
                    self.interrupt_once(self.client, "PUT", "tracks/1", "0", fault)
                    with self.assertRaises(cli.ClientError):
                        self.put(self.client, batch, 1, 0, TWO, len(TWO))
                    self.http.scratch.expire()
                    self.assertEqual(self.staged(), ONE)
                self.elapsed += 3
                if retry_after_expiry:
                    with self.assertRaises(cli.ClientError) as raised:
                        self.put(self.client, batch, 1, 0, TWO, len(TWO))
                    self.assertEqual(raised.exception.result["code"], "batch_expired")
                else:
                    self.http.scratch.expire()
                self.assertEqual(list(self.scratch.iterdir()), [])

    def test_active_request_delays_expiry_and_only_an_acknowledged_one_renews(self):
        read_chunk = server.Handler.read_chunk
        path = "/api/batches/{}/tracks/0"
        headers = {
            "X-Dropbox-Subject": "operator",
            "X-Chunk-Offset": "0",
            "X-Track-Size": str(len(ONE)),
            "X-Chunk-SHA256": hashlib.sha256(ONE).hexdigest(),
            "Content-Length": str(len(ONE)),
        }
        for acknowledged in (True, False):
            reading = threading.Event()

            def read(*args, reading=reading):
                reading.set()
                read_chunk(*args)

            with self.subTest(acknowledged=acknowledged):
                self.restart()
                batch = cli.uuid4()
                self.put(self.client, batch, 0, 0, ONE, len(ONE))
                duplicate = http.client.HTTPConnection(
                    "127.0.0.1", self.http.server_port
                )
                self.addCleanup(duplicate.close)
                with patch.object(server.Handler, "read_chunk", read):
                    duplicate.putrequest("PUT", path.format(batch))
                    for name, value in headers.items():
                        duplicate.putheader(name, value)
                    duplicate.endheaders(ONE[:-1])
                    self.assertTrue(reading.wait(10))
                self.elapsed += server.IDLE_SECONDS
                expiry = threading.Thread(target=self.http.scratch.expire)
                expiry.start()
                self.assertTrue(self.http.scratch.lock.locked())
                self.assertEqual(self.staged(), ONE)
                if acknowledged:
                    duplicate.send(ONE[-1:])
                    self.assertEqual(duplicate.getresponse().status, 200)
                else:
                    duplicate.sock.shutdown(socket.SHUT_WR)
                    self.assertEqual(duplicate.getresponse().status, 400)
                expiry.join()
                self.assertEqual(self.staged(), ONE if acknowledged else b"")
                if acknowledged:
                    self.elapsed += server.IDLE_SECONDS - 5
                    self.http.scratch.expire()
                    self.assertEqual(self.staged(), ONE)
                    self.elapsed += 5
                    self.http.scratch.expire()
                self.assertEqual(list(self.scratch.iterdir()), [])

    def test_chunk_that_times_out_after_the_idle_window_ends_the_batch(self):
        sent = self.interrupt_once(self.client, "PUT", "tracks/1", "0", "timed out")
        result = cli.upload_album(self.client, self.album, None)
        self.assertEqual(result["code"], "upload_timeout")
        self.assertEqual(
            sent[-2:], [("PUT", "tracks/1", "0"), ("DELETE", sent[-1][1], None)]
        )
        self.assertEqual(list(self.scratch.iterdir()), [])
        self.assertEqual(self.prepared(), [])

    def test_interrupted_batch_still_ends_on_every_terminal_path(self):
        def cancel(batch):
            self.client.request("DELETE", f"/api/batches/{batch}")

        def expire(_batch):
            self.elapsed += server.IDLE_SECONDS
            self.http.scratch.expire()

        def wrong_digest(batch):
            headers = {"X-Chunk-Offset": "0", "X-Track-Size": str(len(TWO))}
            headers["X-Chunk-SHA256"] = "0" * 64
            path = f"/api/batches/{batch}/tracks/1"
            self.client.request("PUT", path, TWO, headers)

        for end, code in (
            (cancel, None),
            (expire, None),
            (lambda _batch: self.restart(), None),
            (wrong_digest, "checksum_mismatch"),
            (
                lambda batch: self.put(self.client, batch, 0, 0, TWO, len(ONE)),
                "chunk_conflict",
            ),
            (
                lambda batch: self.put(self.client, batch, 1, 0, b"two", 3),
                "chunk_conflict",
            ),
            (
                lambda batch: self.put(self.client, batch, 2, 0, TWO, len(TWO)),
                "upload_order",
            ),
            *(
                (
                    lambda batch, count=count: self.client.request(
                        "POST",
                        f"/api/batches/{batch}/prepare",
                        json.dumps({"trackCount": count}).encode(),
                    ),
                    "upload_incomplete",
                )
                for count in (1, 2, 3)
            ),
        ):
            with self.subTest(code=code or end.__name__):
                self.restart()
                batch = cli.uuid4()
                self.put(self.client, batch, 0, 0, ONE, len(ONE))
                sent = self.interrupt_once(
                    self.client, "PUT", "tracks/1", "0", "closed"
                )
                self.client.retries = 0
                with self.assertRaises(cli.ClientError):
                    self.put(self.client, batch, 1, 0, TWO, len(TWO))
                self.assertEqual(len(sent), 1)
                self.assertEqual(self.staged(), ONE)
                if code:
                    with self.assertRaises(cli.ClientError) as raised:
                        end(batch)
                    self.assertEqual(raised.exception.result["code"], code)
                else:
                    end(batch)
                self.assertEqual(list(self.scratch.iterdir()), [])
                with self.assertRaises(cli.ClientError) as raised:
                    self.put(self.client, batch, 1, 0, TWO, len(TWO))
                self.assertEqual(raised.exception.result["code"], "batch_expired")
                self.assertEqual(self.prepared(), [])

    def test_late_first_chunk_never_reopens_a_batch_that_ended(self):
        def prepare(batch):
            body = json.dumps({"trackCount": 1}).encode()
            self.client.request("POST", f"/api/batches/{batch}/prepare", body)

        def cancel(batch):
            path = f"/api/batches/{batch}"
            self.assertIs(self.client.request("DELETE", path)["closed"], True)

        def cancel_before_arrival(batch):
            with self.assertRaises(cli.ClientError) as raised:
                self.client.request("DELETE", f"/api/batches/{batch}")
            self.assertEqual(raised.exception.result["code"], "batch_expired")
            self.assertTrue(raised.exception.closed)

        for end in (prepare, cancel, cancel_before_arrival):
            with self.subTest(end=end.__name__):
                self.restart()
                batch, other = cli.uuid4(), cli.uuid4()
                if end is not cancel_before_arrival:
                    self.put(self.client, batch, 0, 0, ONE, len(ONE))
                end(batch)
                colleague = self.connect("colleague")
                for active in (b"", TWO):
                    if active:
                        self.put(colleague, other, 0, 0, TWO, len(TWO))
                    with self.assertRaises(cli.ClientError) as raised:
                        self.put(self.client, batch, 0, 0, ONE, len(ONE))
                    self.assertEqual(raised.exception.result["code"], "batch_expired")
                    self.assertEqual(self.staged(), active)
                colleague.request("DELETE", f"/api/batches/{other}")
                self.assertEqual(list(self.scratch.iterdir()), [])

    def deliver(self, requests):
        """Send requests that were kept back, and return the error codes."""
        codes = set()
        for request in requests:
            request.full_url = self.client.url + request.selector
            try:
                self.client.opener.open(request, timeout=10).close()
                codes.add(None)
            except HTTPError as error:
                codes.add(json.load(error)["code"])
        return codes

    def test_late_first_chunk_is_never_reported_as_confirmed_cleanup(self):
        def evict():
            for _ in range(self.http.scratch.closed.maxlen):
                with self.assertRaises(cli.ClientError):
                    self.client.request("DELETE", f"/api/batches/{cli.uuid4()}")

        for (fault, code, status), forget in itertools.product(
            (
                (KeyboardInterrupt(), 130, "cancelled"),
                (ConnectionResetError(), 1, "failed"),
            ),
            (None, self.restart, evict),
        ):
            name = forget and forget.__name__
            with self.subTest(status=status, forget=name):
                self.restart()
                exit_code, stdout, _, late = self.run_upload(
                    {0: itertools.repeat(fault)}
                )
                self.assertGreater(len(late), 0)
                result = json.loads(stdout)
                result = result.get("albums", [result])[0]
                self.assertEqual((exit_code, result["status"]), (code, status))
                self.assertEqual(result["cleanup"], "unconfirmed")
                self.assertIn("may still arrive", result["cleanupReason"])
                self.assertEqual(self.sleeps[-1:], [4] if code == 1 else [])

                if forget is None:
                    self.assertEqual(self.deliver(late), {"batch_expired"})
                    self.assertEqual(list(self.scratch.iterdir()), [])
                    continue
                forget()
                colleague, other = self.connect("colleague"), cli.uuid4()
                self.put(colleague, other, 0, 0, TWO, len(TWO))
                self.assertEqual(self.deliver(late), {"batch_active"})
                self.assertEqual(self.staged(), TWO)
                colleague.request("DELETE", f"/api/batches/{other}")
                self.assertEqual(self.deliver(late), {None})
                self.assertEqual(self.staged(), late[0].data)
                self.elapsed += server.IDLE_SECONDS
                self.http.scratch.expire()
                self.assertEqual(list(self.scratch.iterdir()), [])

    def test_cli_reports_cleanup_as_confirmed_only_with_proof(self):
        def busy(retry_after):
            return {"code": "request_busy", "reason": "Busy."}, 409, retry_after

        gone = {"code": "batch_expired", "reason": "Gone."}, 410
        late = "The first part got no reply and may still arrive."
        reset = "The drop-box response could not be read."
        again = itertools.repeat
        stops = (
            (KeyboardInterrupt(), 130, "cancelled", "interrupted"),
            (({"code": "internal_error", "reason": "Broken."}, 500), 1, "failed", None),
        )
        for track, deletes, cause, waits in (
            (1, [busy(1), busy(7)], None, [1, 7]),
            (1, again(busy(1)), "Busy.", [1, 2, 4, *[8] * 14]),
            (1, again(busy(50)), "Busy.", [50, 50]),
            (1, [busy(121)], "Busy.", []),
            (1, [ConnectionResetError()], reset, []),
            (1, [({"status": "done"},)], "The drop box sent an unexpected reply.", []),
            (1, [gone], None, []),
            (0, again(gone), late, [1, 2, 4, *[8] * 14]),
            (0, again(({"status": "cancelled"},)), late, [1, 2, 4, *[8] * 14]),
            (0, [gone, gone], late, [1, 2]),
            (1, [KeyboardInterrupt()], "The cleanup was interrupted.", []),
        ):
            deletes = deletes if isinstance(deletes, again) else [*deletes]
            for fault, exit_code, status, error in stops:
                with self.subTest(track=track, cause=cause, waits=waits, stop=status):
                    self.restart()
                    stopped = cause == "The cleanup was interrupted."
                    code, stdout, _, _ = self.run_upload({track: again(fault)}, deletes)
                    self.assertEqual(code, 130 if stopped else exit_code)
                    result = json.loads(stdout)
                    if stopped and not error:
                        self.assertEqual(result["failure"]["reason"], "Broken.")
                    elif not error:
                        result = result["albums"][0]
                        self.assertEqual(result["code"], "internal_error")
                        self.assertEqual(result["reason"], "Broken.")
                    if error or stopped:
                        self.assertEqual(result["status"], "cancelled")
                        self.assertEqual(result["code"], "interrupted")
                    self.assertRegex(result["batchId"], cli.UUID)
                    self.assertEqual(
                        result["cleanup"], "unconfirmed" if cause else "confirmed"
                    )
                    self.assertEqual(result.get("cleanupReason"), cause)
                    self.assertEqual(self.sleeps, waits)
                    if track and cause:
                        self.assertEqual(self.staged(), self.source["1.flac"])
                    elif waits and not cause:
                        self.assertEqual(self.staged(), b"")
        for fault, *_ in stops:
            self.restart()
            _, stdout, stderr, _ = self.run_upload(
                {1: again(fault)}, [busy(121)], as_json=False
            )
            self.assertRegex(stdout + stderr, "may still be in the drop box.*Busy")

    def test_cleanup_is_confirmed_when_every_first_chunk_got_a_definite_reply(self):
        broken = {"code": "internal_error", "reason": "Broken."}, 500
        for first, cleanup in (
            ([], "confirmed"),
            ([({"code": "batch_active"}, 409)], "confirmed"),
            ([({"code": "checksum_mismatch"}, 422)], "confirmed"),
            ([({"code": "container_unavailable"}, 503)], "unconfirmed"),
            ([ConnectionResetError()], "unconfirmed"),
            ([({}, 403)], "unconfirmed"),
            ([({"received": 1},)], "unconfirmed"),
        ):
            with self.subTest(first=first):
                self.restart()
                faults = {0: first, 1: itertools.repeat(broken)}
                code, stdout, _, _ = self.run_upload(faults)
                self.assertEqual(code, 1)
                self.assertEqual(json.loads(stdout)["albums"][0]["cleanup"], cleanup)
                self.assertEqual(list(self.scratch.iterdir()), [])

    def test_interruption_before_any_accepted_chunk_frees_the_drop_box(self):
        self.interrupt_once(self.client, "PUT", "tracks/0", "0", "closed")
        self.client.retries = 0
        with self.assertRaises(cli.ClientError):
            self.put(self.client, cli.uuid4(), 0, 0, ONE, len(ONE))
        self.assertEqual(list(self.scratch.iterdir()), [])
        other = self.connect("colleague")
        self.assertEqual(self.put(other, cli.uuid4(), 0, 0, b"one", 3), {"received": 3})


if __name__ == "__main__":
    unittest.main()
