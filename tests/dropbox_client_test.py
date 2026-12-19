import hashlib
import importlib.util
import io
import json
import os
import socket
import struct
import tempfile
import threading
import unittest
from contextlib import redirect_stdout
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
            response({"code": "upload_timeout"}, 408),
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
                {"status": "cancelled"},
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
            self.assertEqual(json.loads(stdout.getvalue()), payload)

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
        self.source = {"1.flac": b"track-one", "2.flac": b"track-two!"}
        for name, data in self.source.items():
            (self.album / name).write_bytes(data)
        pipeline = root / "pipeline.py"
        pipeline.write_text(PIPELINE.format(runs=str(self.runs)))
        for target, name, value in (
            (cli, "CHUNK_BYTES", 4),
            (server, "CHUNK_BYTES", 4),
            (server, "PIPELINE", pipeline),
            (cli, "time", Mock()),
        ):
            self.enterContext(patch.object(target, name, value))
        self.start()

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
        """Deliver all but the last body byte, then end the connection."""
        scratch = self.http.scratch
        address = ("127.0.0.1", self.http.server_port)
        with socket.create_connection(address) as connection:
            head = [f"{request.get_method()} {request.selector} HTTP/1.1"]
            head += [f"{name}: {value}" for name, value in request.header_items()]
            head += [f"Content-Length: {len(request.data)}", "", ""]
            connection.sendall("\r\n".join(head).encode() + request.data[:-1])
            while not scratch.lock.locked():
                pass
            if fault == "reset":
                linger = struct.pack("ii", 1, 0)
                connection.setsockopt(socket.SOL_SOCKET, socket.SO_LINGER, linger)
            elif fault == "stalled":
                if scratch.batch:
                    scratch.batch.deadline = 0  # A stall can outlast the idle limit.
                self.assertEqual(connection.recv(1), b"")
        with scratch.lock:
            pass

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
                self.interrupt(request, pending.pop())
                return response({"code": "container_unavailable"}, 503)
            return deliver(request, timeout=timeout)

        client.opener = Mock(open=send)
        return sent

    def prepared(self):
        return [json.loads(line) for line in self.runs.read_text().splitlines()]

    def test_interrupted_track_or_prepare_resumes_with_every_accepted_chunk(self):
        uploads = [
            ("PUT", f"tracks/{track}", offset)
            for track in (0, 1)
            for offset in ("0", "4", "8")
        ]
        requests = [*uploads, ("POST", "prepare", None)]
        digests = [hashlib.sha256(data).hexdigest() for data in self.source.values()]
        setup = server.Handler.setup

        def impatient(handler):
            setup(handler)
            handler.connection.settimeout(0.5)

        for cut in (3, 4, 5, 6):
            for fault in ("closed", "reset", "stalled"):
                with (
                    self.subTest(request=requests[cut], fault=fault),
                    patch.object(server.Handler, "setup", impatient),
                ):
                    self.runs.write_text("")
                    client = self.connect("operator")
                    sent = self.interrupt_once(client, *requests[cut], fault)
                    result = cli.upload_album(client, self.album, None)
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

    def test_interrupted_batch_still_ends_on_every_terminal_path(self):
        def cancel(batch):
            self.client.request("DELETE", f"/api/batches/{batch}")

        def expire(_batch):
            with self.http.scratch.lock:
                self.http.scratch.batch.deadline = 0
            self.http.scratch.expire()

        def restart(_batch):
            self.stop(self.http)
            self.start()

        def wrong_digest(batch):
            headers = {"X-Chunk-Offset": "0", "X-Track-Size": "3"}
            headers["X-Chunk-SHA256"] = "0" * 64
            path = f"/api/batches/{batch}/tracks/1"
            self.client.request("PUT", path, b"two", headers)

        for end, code in (
            (cancel, None),
            (expire, None),
            (restart, None),
            (wrong_digest, "checksum_mismatch"),
            (
                lambda batch: self.put(self.client, batch, 0, 0, b"new", 3),
                "chunk_conflict",
            ),
            (
                lambda batch: self.put(self.client, batch, 1, 0, b"two!", 4),
                "chunk_conflict",
            ),
            (
                lambda batch: self.put(self.client, batch, 2, 0, b"six", 3),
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
                self.client = self.connect("operator")
                batch = cli.uuid4()
                self.put(self.client, batch, 0, 0, b"one", 3)
                sent = self.interrupt_once(
                    self.client, "PUT", "tracks/1", "0", "closed"
                )
                self.client.retries = 0
                with self.assertRaises(cli.ClientError):
                    self.put(self.client, batch, 1, 0, b"two", 3)
                self.assertEqual(len(sent), 1)
                self.assertNotEqual(list(self.scratch.iterdir()), [])
                if code:
                    with self.assertRaises(cli.ClientError) as raised:
                        end(batch)
                    self.assertEqual(raised.exception.result["code"], code)
                else:
                    end(batch)
                self.assertEqual(list(self.scratch.iterdir()), [])
                with self.assertRaises(cli.ClientError) as raised:
                    self.put(self.client, batch, 1, 0, b"two", 3)
                self.assertEqual(raised.exception.result["code"], "batch_expired")
                self.assertEqual(self.prepared(), [])

    def test_interruption_before_any_accepted_chunk_frees_the_drop_box(self):
        self.interrupt_once(self.client, "PUT", "tracks/0", "0", "closed")
        self.client.retries = 0
        with self.assertRaises(cli.ClientError):
            self.put(self.client, cli.uuid4(), 0, 0, b"one", 3)
        self.assertEqual(list(self.scratch.iterdir()), [])
        other = self.connect("colleague")
        self.assertEqual(self.put(other, cli.uuid4(), 0, 0, b"one", 3), {"received": 3})


if __name__ == "__main__":
    unittest.main()
