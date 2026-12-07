"""Exercise the CLI without Access credentials or a live Cloudflare application."""

import hashlib
import importlib.util
import io
import json
import os
import tempfile
import unittest
from contextlib import redirect_stdout
from email.message import Message
from pathlib import Path
from unittest.mock import Mock, patch
from urllib.error import HTTPError
from urllib.request import HTTPSHandler, build_opener

spec = importlib.util.spec_from_file_location(
    "dropbox_client",
    Path(__file__).resolve().parents[1] / "scripts" / "dropbox-client.py",
)
cli = importlib.util.module_from_spec(spec)
spec.loader.exec_module(cli)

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
            response({"received": 3}),
        ]
        self.client.opener.open.side_effect = retryable
        with patch.object(cli.time, "sleep") as sleep:
            result = self.client.request("PUT", "/api/batches/fixture/tracks/0", b"abc")
        self.assertEqual(result, {"received": 3})
        self.assertEqual([call.args[0] for call in sleep.call_args_list], [5, 1, 4])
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


if __name__ == "__main__":
    unittest.main()
