import builtins
import contextlib
import errno
import importlib.util
import hashlib
import io
import itertools
import json
import os
import re
import resource
import shutil
import signal
import sqlite3
import stat
import struct
import subprocess
import sys
import tempfile
import threading
import unittest
import wave
from http.client import HTTPConnection
from pathlib import Path
from unittest import mock

root = Path(__file__).resolve().parents[1]
validator = root / "kit" / "nntune-validate-flac.py"
spec = importlib.util.spec_from_file_location("validate_flac", validator)
flac = sys.modules[spec.name] = importlib.util.module_from_spec(spec)
spec.loader.exec_module(flac)

spec = importlib.util.spec_from_file_location(
    "dropbox_server", root / "container" / "server.py"
)
dropbox = sys.modules[spec.name] = importlib.util.module_from_spec(spec)
spec.loader.exec_module(dropbox)

watcher = root / "kit" / "nntune-watch-and-upload.py"
spec = importlib.util.spec_from_file_location("watch", watcher)
watch = sys.modules[spec.name] = importlib.util.module_from_spec(spec)
spec.loader.exec_module(watch)


class DropboxProtocolTests(unittest.TestCase):
    batch = "/api/batches/aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee"
    subject = "service:fixture.access"

    def setUp(self):
        scratch = tempfile.TemporaryDirectory()
        self.addCleanup(scratch.cleanup)
        self.server = dropbox.ThreadingHTTPServer(("127.0.0.1", 0), dropbox.Handler)
        self.server.scratch = dropbox.Scratch(Path(scratch.name))
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.server.scratch.wipe)
        self.addCleanup(self.server.shutdown)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def request(self, method, path, subject=None, body=None, headers=None):
        connection = HTTPConnection("127.0.0.1", self.server.server_port, timeout=5)
        try:
            connection.request(
                method,
                path,
                body,
                {"X-Dropbox-Subject": subject or self.subject, **(headers or {})},
            )
            response = connection.getresponse()
            return (
                response.status,
                response.getheader("Retry-After"),
                json.loads(response.read()),
            )
        finally:
            connection.close()

    def stage(self, subject=None):
        return self.request(
            "PUT",
            self.batch + "/tracks/0",
            subject,
            b"abc",
            {
                "X-Chunk-Offset": "0",
                "X-Track-Size": "3",
                "X-Chunk-SHA256": hashlib.sha256(b"abc").hexdigest(),
            },
        )

    def test_service_identity_and_batch_ownership(self):
        for subject in (
            "service:",
            "service:bad:name",
            "service:" + "x" * 129,
            "browser.with.dot",
        ):
            status, _, body = self.stage(subject)
            self.assertEqual((status, body["code"]), (403, "invalid_subject"))
        self.assertEqual(self.stage(), (200, None, {"received": 3}))
        self.assertEqual(self.stage(), (200, None, {"received": 3}))
        status, retry, body = self.stage("fixture")
        self.assertEqual((status, retry, body["code"]), (409, "5", "batch_active"))
        status, _, body = self.request("DELETE", self.batch, "fixture")
        self.assertEqual((status, body["code"]), (410, "batch_expired"))
        self.assertEqual(
            self.request("DELETE", self.batch),
            (200, None, {"status": "cancelled", "closed": True}),
        )
        self.assertIsNone(self.server.scratch.batch)

    def test_retry_hints_and_terminal_conflicts(self):
        self.stage()
        with self.server.scratch.lock:
            status, retry, body = self.request("DELETE", self.batch)
        self.assertEqual((status, retry, body["code"]), (409, "1", "request_busy"))
        status, retry, body = self.request(
            "POST", self.batch + "/prepare", body=b'{"trackCount":2}'
        )
        self.assertEqual(
            (status, retry, body["code"]), (409, None, "upload_incomplete")
        )
        self.assertIsNone(self.server.scratch.batch)
        self.server.scratch.stopping.set()
        for result in (self.stage(), self.request("GET", "/api/info")):
            status, retry, body = result
            self.assertEqual(
                (status, retry, body["code"]), (503, "5", "container_unavailable")
            )

    def test_restart_wipes_abandoned_batches(self):
        with tempfile.TemporaryDirectory() as name:
            abandoned = Path(name, "batch-abandoned")
            abandoned.mkdir()
            (abandoned / "01.flac").write_bytes(b"audio")
            dropbox.Scratch(Path(name))
            self.assertEqual(list(Path(name).iterdir()), [])

    def test_prepare_keeps_tool_state_in_scratch_and_answers_after_the_wipe(self):
        root = self.server.scratch.root
        with tempfile.TemporaryDirectory() as name:
            pipeline = Path(name, "pipeline.py")
            pipeline.write_text(
                "import json, os, sys, tempfile\n"
                "from pathlib import Path\n"
                "state = [os.environ['BEETSDIR'], tempfile.gettempdir(), str(Path.home())]\n"
                "result = {'status': 'prepared', 'state': state}\n"
                "Path(sys.argv[1], 'result.json').write_text(json.dumps(result))\n"
            )
            batches_at_frame = []
            frame = dropbox.Handler.frame

            def record(handler, payload):
                batches_at_frame.append(list(root.glob("batch-*")))
                frame(handler, payload)

            with (
                mock.patch.object(dropbox, "PIPELINE", pipeline),
                mock.patch.object(dropbox.Handler, "frame", record),
            ):
                self.stage()
                status, _, result = self.request(
                    "POST",
                    self.batch + "/prepare",
                    body=b'{"trackCount":1}',
                    headers={"Accept": "application/json"},
                )
        self.assertEqual((status, result["status"]), (200, "prepared"))
        for path in result["state"]:
            self.assertTrue(Path(path).is_relative_to(root), path)
            self.assertTrue(Path(path).relative_to(root).parts[0].startswith("batch-"))
        self.assertEqual(batches_at_frame, [[]])


not_as_root = unittest.skipIf(not os.geteuid(), "root can move a read-only folder")


class WatcherTests(unittest.TestCase):
    """Runs the drop-folder pass with a stand-in for beets that never finds a match."""

    # Names that the watcher uses or used for its own work. A person can use them too.
    names = (".copied", ".to-review", ".partial", ".nntune-move-abcd1234")
    names += (".nntune-import-abcd1234", ".nntune-manifest.json.partial")
    names += (".nntune-originals", ".nntune-original-abcd1234-Album")
    album = hashlib.sha256(b"Album").hexdigest()[:8]
    names += (f".nntune-import-{album}", f".nntune-move-{album}")

    def setUp(self):
        scratch = tempfile.TemporaryDirectory()
        self.addCleanup(scratch.cleanup)
        root = Path(scratch.name)
        beet = root / "bin" / "beet"
        beet.parent.mkdir()
        fake = Path(__file__).with_name("fake_beets.py").read_text()
        beet.write_text(f"#!{sys.executable}\n{fake}")
        beet.chmod(0o755)
        self.data = root / "data"
        self.library = self.data / "beets-library.db"
        settings = {
            "PATH": f"{beet.parent}{os.pathsep}{os.environ['PATH']}",
            "LIBRARY": str(self.library),
            "MUSIC": str(self.data / "ready"),
        }
        self.enterContext(mock.patch.dict(os.environ, settings))
        self.inbox, self.ready, self.review = (
            self.data / name for name in ("inbox", "ready", "needs-review")
        )
        self.empty()
        self.tracks = {}
        self.separate_mounts = True
        self.enterContext(mock.patch.object(os, "rename", self.rename))
        # The watcher waits after a new file, also if its date is old. Only the wait is
        # left out here. watcher_test.py really waits.
        self.enterContext(mock.patch.object(watch.time, "sleep"))

    def empty(self):
        shutil.rmtree(self.data, ignore_errors=True)
        for folder in (self.inbox, self.ready, self.review):
            folder.mkdir(parents=True)

    def rename(self, source, target, *, move=os.rename, **kwargs):
        """Refuse to rename between the three folders, as Docker's separate mounts do."""
        mounts = {
            Path(path).relative_to(self.data).parts[0] for path in (source, target)
        }
        if len(mounts) > 1 and self.separate_mounts:
            raise OSError(errno.EXDEV, "Invalid cross-device link")
        move(source, target, **kwargs)

    def put(self, files):
        """Write files with an old date, so that no one seems to be writing them."""
        for path, content in files.items():
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(content)
            os.utime(path, (1, 1))

    def run_pass(self, settle_seconds=5, validator=validator, skip_beets=False):
        with contextlib.redirect_stdout(io.StringIO()) as out:
            self.status = watch.process_once(
                self.inbox,
                self.ready,
                self.review,
                watch.DEFAULT_BEETS_CONFIG,
                validator,
                skip_beets=skip_beets,
                settle_seconds=settle_seconds,
            )
        return out.getvalue()

    def killed_before_change(self, step):
        """Run one pass in a child process that is killed before its nth filesystem change."""
        return self.before_change(step, lambda: os.kill(os.getpid(), signal.SIGKILL))

    # What counts as a change, next to opening a file to write.
    changes = {"os.mkdir", "os.rename", "os.remove", "os.rmdir", "os.symlink"}
    changes |= {"sqlite3.connect"}

    def before_change(self, step, act, codes=(0, 2, -signal.SIGKILL)):
        """Run one pass in a child process that acts before its nth filesystem change.

        Return whether there were that many changes.
        """
        seen = 0

        def watch_changes(event, args):
            nonlocal seen
            writes = event == "open" and args[2] & (os.O_WRONLY | os.O_RDWR)
            if writes or event in self.changes:
                seen += 1
                if seen == step:
                    act()

        child = os.fork()
        if not child:
            try:
                sys.addaudithook(watch_changes)
                self.run_pass()
                os._exit(2 if seen >= step else 0)
            finally:
                os._exit(1)
        code = os.waitstatus_to_exitcode(os.waitpid(child, 0)[1])
        self.assertIn(code, codes)
        return code != 0

    def kill_at_each_step(self, prepare, check, every=1):
        """Prepare, stop a pass at one step, run one more pass, then check."""
        for self.separate_mounts in (True, False):
            step, killed = 1, True
            while killed:
                self.empty()
                prepare()
                killed = self.killed_before_change(step)
                with self.subTest(step=step, separate_mounts=self.separate_mounts):
                    self.run_pass()
                    check()
                step += every
            self.assertGreater(step, 5)

    def listed(self, folder):
        """What is in a folder, except a private one from a stop before it had a record."""
        for path in folder.glob(".nntune-*-????????"):
            left = [(p.name, p.read_bytes()) for p in path.rglob("*") if p.is_file()]
            self.assertIn(left, ([], [("record.json", b"")]))
        self.assertEqual(list(folder.glob(".nntune-*-album")), [])
        return [p for p in folder.iterdir() if not p.name.startswith(".nntune-")]

    def files(self, root):
        """Everything under root, except empty folders and what the watcher writes."""
        return {
            str(path.relative_to(root)): path.read_bytes()
            for path in root.rglob("*")
            if path.is_file()
            and path.name not in ("nntune-manifest.json", ".nntune-reason.txt")
        }

    def found(self, pattern="*.flac"):
        """The files that match, except the originals that the watcher set aside."""
        aside = set(self.set_aside())
        return [p for p in self.data.rglob(pattern) if aside.isdisjoint(p.parents)]

    def set_aside(self):
        """The albums that the watcher set aside, by name. Each has a record beside it."""
        albums = []
        for record in self.data.rglob(".nntune-original-????????.json"):
            albums += record.parent.glob(f"{record.stem}-*")
        return sorted(albums, key=lambda album: album.name.split("-", 3)[3])

    def originals(self):
        """Each drop that the watcher set aside, as the files that it has."""
        return [self.files(album) for album in self.set_aside()]

    def audio(self):
        return sorted(path.read_bytes() for path in self.found())

    def test_a_kill_at_any_step_leaves_one_copy_under_review_with_its_reason(self):
        album = {"1/Echo.flac": b"one", "2/Echo.flac": b"two"}
        album |= {f"{name}/note.txt": name.encode() for name in self.names[-2:]}

        def prepare():
            self.put({self.inbox / "Album" / name: album[name] for name in album})

        def check():
            self.assertEqual(self.listed(self.inbox), [])
            self.assertEqual([p.name for p in self.listed(self.review)], ["Album"])
            self.assertEqual(self.files(self.review / "Album"), album)
            reason = (self.review / "Album" / ".nntune-reason.txt").read_text()
            self.assertIn("beets", reason)

        self.kill_at_each_step(prepare, check)

    def test_a_kill_at_any_step_moves_an_album_in_ready_to_review_once(self):
        def prepare():
            self.put({self.ready / "Alice" / "Album" / "01.flac": b"one"})

        def check():
            self.assertEqual([p.name for p in self.listed(self.review)], ["Album"])
            self.assertEqual(self.files(self.review / "Album"), {"01.flac": b"one"})
            self.assertEqual(self.audio(), [b"one"])

        self.kill_at_each_step(prepare, check)

    def test_files_that_use_the_watchers_own_names_are_kept(self):
        kept = {}
        for number, folder in enumerate((self.inbox, self.ready, self.review)):
            for name in self.names:
                kept[folder / name / "Other" / "note.txt"] = f"{number}{name}".encode()
                kept[folder / name / "record.json"] = f'{{"{number}": 1}}'.encode()

        def prepare():
            self.put(kept)
            self.put({self.inbox / "Album" / "01.flac": b"one"})

        def check():
            found = {path: path.read_bytes() for path in kept if path.is_file()}
            self.assertEqual(found, kept)
            self.assertEqual(self.files(self.review / "Album"), {"01.flac": b"one"})
            self.assertEqual(self.audio(), [b"one"])

        self.kill_at_each_step(prepare, check, every=3)

    def lookalikes(self, track, manifest):
        """What a person could have that looks like the watcher's or beets' own work."""
        kept = {}
        for folder in (self.inbox, self.ready, self.review):
            for place in (folder, folder / "Other" / "Nested"):
                for name in (".1.flac.x.beets", ".Echo.beets", "1.flac.beets"):
                    kept[place / name] = track
                kept[place / ".part.beets"] = track[:4]
                kept[place / ".empty.beets"] = b""
                for name in (".nntune-import-abcd1234", ".nntune-move-abcd1234"):
                    kept[place / name / "record.json"] = b""
                    kept[place / name.replace("abcd", "copy") / "copy"] = track
        for number, part in enumerate((manifest, manifest[:9], b"")):
            album = self.ready / f"Prepared {number}"
            kept[album / ".nntune-manifest.json.partial"] = part
            kept[album / f".nntune-manifest.json.{number}.partial"] = part
        return kept

    def test_files_that_were_there_first_are_never_changed_or_deleted(self):
        source = self.two_tracks()
        prepared = self.data.parent / "prepared.flac"
        self.flac(prepared, 5, "TRACKNUMBER=1", "TITLE=Ready")
        self.put({self.ready / "Prepared 0" / "1.flac": prepared.read_bytes()})
        self.run_pass()
        manifest = (self.ready / "Prepared 0" / "nntune-manifest.json").read_bytes()
        kept = self.lookalikes((source / "1.flac").read_bytes(), manifest)
        empty = [self.inbox / ".nntune-import-none1234", self.ready / ".nntune-import-"]

        for after in ("never", "0", "0.5", "1", "2"):
            step, killed = 1, True
            while killed:
                self.empty()
                self.put(kept)
                for folder in empty:
                    folder.mkdir()
                for number in range(3):
                    album = self.ready / f"Prepared {number}"
                    self.put({album / "1.flac": prepared.read_bytes()})
                shutil.copytree(source, self.inbox / "Album")
                self.pass_that_stops(after)
                killed = after != "never" and self.killed_before_change(step)
                self.run_pass(settle_seconds=0)
                with self.subTest(after=after, step=step):
                    changed = [
                        str(path.relative_to(self.data))
                        for path, content in kept.items()
                        if not path.is_file() or path.read_bytes() != content
                    ]
                    self.assertEqual(changed, [])
                    self.assertEqual([f for f in empty if not f.is_dir()], [])
                    want = [["Echo 1", "Echo 2"], ["Ready"], ["Ready"], ["Ready"]]
                    self.assertEqual(self.published(), want)
                step += 9  # Other tests stop at every step.

    def test_a_record_without_every_field_is_left_alone(self):
        kept = {}
        for folder in (self.inbox, self.ready, self.review):
            for name in (".nntune-import-abcd1234", ".nntune-move-abcd1234"):
                record = json.dumps({"folder": name}).encode()
                kept[folder / name / "record.json"] = record
        self.put(kept)
        self.run_pass()
        self.assertEqual({path: path.read_bytes() for path in kept}, kept)

    def test_files_that_arrive_after_a_stop_are_never_deleted(self):
        source, titles = self.two_tracks(), ["Echo 1", "Echo 2"]
        for after in ("0.5", "1", "2"):
            self.empty()
            shutil.copytree(source, self.inbox / "Album")
            self.pass_that_stops(after)
            copies = [self.ready / "Mine" / n for n in ("1.flac", ".1.flac.x.beets")]
            self.put({path: (source / "1.flac").read_bytes() for path in copies})
            shutil.copytree(source, self.inbox / "Album", dirs_exist_ok=True)
            with self.subTest(after=after):
                self.run_pass(settle_seconds=0)
                self.assertEqual([path for path in copies if not path.is_file()], [])
                # Without a stop, the same files are also a second drop.
                self.assertEqual(self.published(), [["Echo 1"], *[titles] * 2])
                self.assertEqual(len(self.found()), 5)
                self.assertEqual(self.originals(), [self.files(source)] * 2)

    def test_an_import_that_fails_partway_goes_to_review_whole(self):
        source = self.two_tracks()
        for after in ("0", "0.5", "1", "1.5"):
            self.empty()
            shutil.copytree(source, self.inbox / "Album")
            with self.subTest(after=after):
                self.pass_that_stops(after, stop="fail")
                (album,) = self.review.iterdir()
                self.assertEqual(set(self.files(album)), {"1.flac", "2.flac"})
                reason = (album / ".nntune-reason.txt").read_text()
                self.assertIn("no space left", reason)
                self.assertEqual(len(self.found("*.flac*")), 2)
                self.assertEqual(self.originals(), [self.files(source)])
                self.assertEqual(self.listed(self.inbox), [])

    def test_a_full_disk_leaves_no_folders_behind(self):
        self.put({self.inbox / "Album" / "01.flac": b"one"})
        child = os.fork()
        if not child:
            try:
                resource.setrlimit(resource.RLIMIT_FSIZE, (0, 0))
                with self.assertRaises(OSError):
                    self.run_pass()
                os._exit(0)
            finally:
                os._exit(1)
        self.assertEqual(os.waitpid(child, 0)[1], 0)
        self.assertEqual(os.listdir(self.inbox), ["Album"])
        self.assertEqual(os.listdir(self.ready), [])

    def test_a_disk_that_is_full_at_any_step_leaves_no_stray_record(self):
        def fill_disk():
            resource.setrlimit(resource.RLIMIT_FSIZE, (0, 0))

        self.separate_mounts, step, full = True, 1, True
        while full:
            self.empty()
            self.put({self.ready / "Album" / "01.flac": b"one"})
            full = self.before_change(step, fill_disk, codes=(0, 1, 2))
            with self.subTest(step=step):
                self.run_pass()
                self.assertEqual(self.files(self.review / "Album"), {"01.flac": b"one"})
                self.assertEqual(self.originals(), [{"01.flac": b"one"}])
                records = [*self.ready.rglob(".nntune-original-????????.json")]
                self.assertEqual(len(records), 1)
            step += 1

    def disk_with(self, room, known=True, writes=False):
        """Give the disk room for this many bytes. Python copies files with sendfile."""

        def used():
            files = (path for path in self.data.rglob("*") if path.is_file())
            return sum(path.stat().st_size for path in files)

        def copy(target, source, offset, count, send=os.sendfile):
            if used() + os.fstat(source).st_size - offset > end:
                raise OSError(errno.ENOSPC, "No space left on device")
            return send(target, source, offset, count)

        def usage(_):
            return mock.Mock(free=end - used() if known else 2**40)

        data_root = self.data.resolve()

        class LimitedFile:
            def __init__(self, handle):
                self._handle = handle

            def __enter__(self):
                self._handle.__enter__()
                return self

            def __exit__(self, *args):
                return self._handle.__exit__(*args)

            def write(self, data):
                encoding = getattr(self._handle, "encoding", None) or "utf-8"
                size = (
                    len(data)
                    if isinstance(data, (bytes, bytearray, memoryview))
                    else len(data.encode(encoding))
                )
                if used() + size > end:
                    raise OSError(errno.ENOSPC, "No space left on device")
                return self._handle.write(data)

            def writelines(self, lines):
                for line in lines:
                    self.write(line)

            def __getattr__(self, name):
                return getattr(self._handle, name)

        real_open = builtins.open

        def open_file(file, mode="r", *args, **kwargs):
            handle = real_open(file, mode, *args, **kwargs)
            if (
                isinstance(file, (str, os.PathLike))
                and any(flag in mode for flag in "wax+")
                and Path(os.fsdecode(file)).resolve().is_relative_to(data_root)
            ):
                return LimitedFile(handle)
            return handle

        end, disk = used() + room, contextlib.ExitStack()
        disk.enter_context(mock.patch.object(os, "sendfile", copy))
        disk.enter_context(mock.patch.object(shutil, "disk_usage", usage))
        if writes:
            disk.enter_context(mock.patch.object(builtins, "open", open_file))
            disk.enter_context(mock.patch.object(io, "open", open_file))
        return disk

    def big_and_small_album(self):
        """Make an album of more than 100 kB, and one of less than 25 kB."""
        albums = [self.two_tracks("Big"), self.two_tracks("Small", sample=2)]
        for track in albums[0].iterdir():
            subprocess.run(["metaflac", "--add-padding=50000", track], check=True)
            os.utime(track, (1, 1))
        return albums

    def drop(self, *albums):
        self.empty()
        for album in albums:
            shutil.copytree(album, self.inbox / album.name)
        return [self.files(album) for album in albums]

    def test_an_album_waits_for_room_for_its_copy_and_the_others_go_on(self):
        # The disk can be full from the start, or something else can fill it meanwhile.
        albums, both = self.big_and_small_album(), (True, False)
        for known, self.separate_mounts in itertools.product(both, both):
            big, small = self.drop(*albums)
            with self.subTest(known=known, separate_mounts=self.separate_mounts):
                with self.disk_with(80_000, known):
                    for _ in range(2):
                        said = self.run_pass()
                        (line,) = [s for s in said.splitlines() if "[WAIT]" in s]
                        self.assertIn("no room for a copy of it", line)
                        self.assertEqual(self.published(), [["Small 1", "Small 2"]])
                        self.assertEqual([*self.ready.rglob("source/**/*.flac")], [])
                self.run_pass()
                titles = [["Big 1", "Big 2"], ["Small 1", "Small 2"]]
                self.assertEqual(self.published(), titles)
                self.assertEqual(self.originals(), [big, small])
                self.assertEqual(list(self.review.iterdir()), [])
                self.assertEqual(self.run_pass(), "")

    def test_a_full_disk_saving_the_library_leaves_room_for_smaller_albums(self):
        big, small = self.drop(*self.big_and_small_album())
        with self.disk_with(145_000):
            # Big fits until the watcher saves the library beside it.
            for _ in range(2):
                self.assertIn("[WAIT]", self.run_pass())
                self.assertEqual(self.published(), [["Small 1", "Small 2"]])
        self.run_pass()
        self.assertEqual(self.published(), [["Big 1", "Big 2"], ["Small 1", "Small 2"]])
        self.assertEqual(self.originals(), [big, small])
        self.assertEqual(self.run_pass(), "")

    def test_a_full_disk_saving_the_library_with_history_still_publishes(self):
        history = self.data.parent / "history"
        os.environ["HISTORY"] = str(history)
        albums = self.big_and_small_album()
        for known, self.separate_mounts in itertools.product(
            (True, False), (True, False)
        ):
            history.unlink(missing_ok=True)
            big, small = self.drop(*albums)
            with self.subTest(known=known, separate_mounts=self.separate_mounts):
                with self.disk_with(145_000, known):
                    for _ in range(2):
                        self.assertIn("[WAIT]", self.run_pass())
                        self.assertEqual(self.published(), [["Small 1", "Small 2"]])
                        self.assertEqual(list(self.review.iterdir()), [])
                self.run_pass()
                self.assertEqual(
                    self.published(), [["Big 1", "Big 2"], ["Small 1", "Small 2"]]
                )
                self.assertEqual(list(self.review.iterdir()), [])
                self.assertEqual(self.originals(), [big, small])
                self.check_published()
                self.assertEqual([*self.data.rglob("retry*")], [])
                self.assertEqual(self.run_pass(), "")
                # A later drop with the same name is still skipped by beets history.
                shutil.copytree(albums[0], self.inbox / "Big")
                self.run_pass()
                self.assertEqual(self.files(self.review / "Big"), big)

    def test_separate_mount_full_inbox_history_retry_still_publishes(self):
        history = self.data.parent / "history"
        os.environ["HISTORY"] = str(history)
        os.environ["MATCH"] = "1"
        albums = self.big_and_small_album()
        real_run = subprocess.run
        real_open = builtins.open
        real_sendfile = os.sendfile

        for case, code in (
            ("inbox-only", errno.ENOSPC),
            ("inbox-only", errno.EDQUOT),
            ("both-mounts", errno.ENOSPC),
        ):
            history.unlink(missing_ok=True)
            self.separate_mounts = True
            big, small = self.drop(*albums)
            roots = (
                (self.inbox.resolve(),)
                if case == "inbox-only"
                else (self.inbox.resolve(), self.ready.resolve())
            )
            full, triggered = [False], [False]

            def in_full_mount(path, roots=roots):
                target = Path(os.fsdecode(path)).resolve()
                return any(target.is_relative_to(root) for root in roots)

            def full_error(code=code):
                return OSError(code, os.strerror(code))

            class BlockedWriter:
                def __init__(self, handle):
                    self._handle = handle

                def __enter__(self):
                    self._handle.__enter__()
                    return self

                def __exit__(self, *args):
                    return self._handle.__exit__(*args)

                def write(self, data):
                    if full[0]:
                        raise full_error()
                    return self._handle.write(data)

                def writelines(self, lines):
                    for line in lines:
                        self.write(line)

                def __getattr__(self, name):
                    return getattr(self._handle, name)

            def open_file(path, mode="r", *args, **kwargs):
                handle = real_open(path, mode, *args, **kwargs)
                if (
                    isinstance(path, (str, os.PathLike))
                    and any(flag in mode for flag in "wax+")
                    and in_full_mount(path)
                ):
                    return BlockedWriter(handle)
                return handle

            def sendfile(dst, src, offset, count):
                if full[0] and in_full_mount(os.readlink(f"/proc/self/fd/{dst}")):
                    raise full_error()
                return real_sendfile(dst, src, offset, count)

            def disk_usage(path):
                return mock.Mock(free=0 if full[0] and in_full_mount(path) else 10**7)

            def run_beet(command, **options):
                result = real_run(command, **options)
                if (
                    command[0] == "beet"
                    and "import" in command
                    and Path(command[-1]).name == "Big"
                    and not triggered[0]
                ):
                    full[0] = triggered[0] = True
                return result

            with self.subTest(case=case, code=code):
                with (
                    mock.patch.object(shutil, "disk_usage", side_effect=disk_usage),
                    mock.patch.object(os, "sendfile", side_effect=sendfile),
                    mock.patch.object(builtins, "open", side_effect=open_file),
                    mock.patch.object(io, "open", side_effect=open_file),
                    mock.patch.object(subprocess, "run", side_effect=run_beet),
                ):
                    self.assertIn("[WAIT]", self.run_pass())
                    self.assertTrue([*self.data.rglob("retry*")])
                    self.assertEqual([*self.data.rglob("source")], [])
                    self.assertEqual([*self.data.rglob(watch.RETRY_DIR)], [])
                    self.assertEqual([*self.data.rglob("importing")], [])
                    self.assertEqual([*self.data.rglob("library.db")], [])
                    full[0] = False
                    self.run_pass()
                self.assertEqual(
                    self.published(), [["Big 1", "Big 2"], ["Small 1", "Small 2"]]
                )
                self.assertEqual(list(self.review.iterdir()), [])
                self.assertEqual(self.originals(), [big, small])
                self.check_published()
                self.assertEqual([*self.data.rglob("retry*")], [])
                self.assertEqual([*self.data.rglob(watch.RETRY_DIR)], [])
                self.assertEqual(self.run_pass(), "")
                shutil.copytree(albums[0], self.inbox / "Big")
                self.run_pass()
                self.assertEqual(self.files(self.review / "Big"), big)

    def test_missing_root_folder_waits_on_full_disk_and_recovers_in_main(self):
        small = self.two_tracks("Small", sample=2)
        real_mkdir = os.mkdir

        for root_name, code in itertools.product(
            ("review", "inbox"), (errno.ENOSPC, errno.EDQUOT)
        ):
            self.drop(small)
            target = getattr(self, root_name)
            shutil.rmtree(target)

            def fail_root(path, *args, target=target, code=code, **kwargs):
                if Path(path) == target:
                    raise OSError(code, os.strerror(code))
                return real_mkdir(path, *args, **kwargs)

            with self.subTest(root=root_name, code=code):
                with mock.patch.object(os, "mkdir", side_effect=fail_root):
                    said = self.run_pass()
                self.assertIn("[WAIT] A disk is full", said)
                self.assertEqual(self.status, 1)
                self.assertEqual(self.published(), [])
                self.assertFalse(target.exists())
                self.run_pass()
                self.assertEqual(self.status, 0)
                self.assertTrue(target.is_dir())
                if root_name == "review":
                    self.assertEqual(self.published(), [["Small 1", "Small 2"]])

        with self.subTest(case="main-daemon-recovers"):
            self.drop(small)
            shutil.rmtree(self.review)
            blocked, sleeps = [True], [0]

            def fail_review(path, *args, **kwargs):
                if blocked[0] and Path(path) == self.review:
                    raise OSError(errno.ENOSPC, "No space left on device")
                return real_mkdir(path, *args, **kwargs)

            def fake_sleep(_):
                sleeps[0] += 1
                if sleeps[0] == 1:
                    blocked[0] = False
                else:
                    raise StopIteration

            argv = ["watch", "--data-dir", str(self.data), "--interval", "1"]
            argv += ["--settle-seconds", "0"]  # Only the interval sleeps.
            with (
                mock.patch.object(os, "mkdir", side_effect=fail_review),
                mock.patch.object(watch.time, "sleep", side_effect=fake_sleep),
                mock.patch("sys.argv", argv),
                contextlib.redirect_stdout(io.StringIO()),
            ):
                with self.assertRaises(StopIteration):
                    watch.main()
            self.assertEqual(sleeps[0], 2)
            self.assertTrue(self.review.is_dir())
            self.assertEqual(self.published(), [["Small 1", "Small 2"]])

        with self.subTest(case="eacces-not-masked"):
            self.drop(small)
            shutil.rmtree(self.review)

            def deny_review(path, *args, **kwargs):
                if Path(path) == self.review:
                    raise PermissionError(errno.EACCES, "Permission denied")
                return real_mkdir(path, *args, **kwargs)

            with mock.patch.object(os, "mkdir", side_effect=deny_review):
                with self.assertRaises(PermissionError):
                    self.run_pass()

    def test_a_copy_counts_artwork_in_a_linked_folder(self):
        self.drop(self.two_tracks())
        art = self.data / "art"
        self.put({art / "poster": b"x" * 2**20})
        (art / "loop").symlink_to(art)
        (self.inbox / "Echo" / "art").symlink_to(art)
        disk = mock.Mock(free=2**20)
        with mock.patch.object(shutil, "disk_usage", return_value=disk):
            for _ in range(2):
                self.assertIn("needs 2 MiB", self.run_pass())
                self.assertEqual(self.published(), [])
        self.run_pass()
        self.assertEqual(self.published(), [["Echo 1", "Echo 2"]])

    def test_a_copy_of_exactly_one_mib_reports_one_mib(self):
        self.put({self.inbox / "Album" / "01.flac": b"x" * 2**20})
        with self.disk_with(0):
            self.assertIn("needs 1 MiB", self.run_pass())

    def test_copy_size_check_handles_linked_folder_dag_without_exponential_walk(self):
        dag = self.data.parent / "dag"
        shutil.rmtree(dag, ignore_errors=True)
        self.put({dag / "d0" / "cover": b"x" * 100})
        for i in range(1, 21):
            level = dag / f"d{i}"
            level.mkdir()
            (level / "a").symlink_to(f"../d{i - 1}")
            (level / "b").symlink_to(f"../d{i - 1}")
        self.drop(self.two_tracks("Big"), self.two_tracks("Small", sample=2))
        (self.inbox / "Big" / "art").symlink_to(dag / "d20")
        dag_root = dag.resolve()
        real_iterdir = Path.iterdir
        visits = [0]

        def count_iterdir(path):
            resolved = path.resolve()
            if resolved == dag_root or dag_root in resolved.parents:
                visits[0] += 1
            return real_iterdir(path)

        with (
            self.disk_with(80_000),
            mock.patch.object(Path, "iterdir", count_iterdir),
        ):
            said = self.run_pass()
        self.assertIn("needs 101 MiB", said)
        self.assertEqual(self.published(), [["Small 1", "Small 2"]])
        self.assertLess(visits[0], 100)

    def test_partial_retry_import_leaves_skipped_tracks_at_standard_source_path(self):
        history = self.data.parent / "history"
        os.environ["HISTORY"] = str(history)
        os.environ["MATCH"] = "1"
        album = self.big_and_small_album()[0]
        self.put({album / "CD2" / "3.flac": b"three"})
        self.drop(album)
        seen = []
        real_finish = watch.finish_import

        def check_source(work, *args, **kwargs):
            seen.append(
                (
                    (work.away / "source" / "Big" / "CD2" / "3.flac").is_file(),
                    (work.away / "source" / "retry-1").exists(),
                    (work.away / "source" / watch.RETRY_DIR).exists(),
                )
            )
            return real_finish(work, *args, **kwargs)

        with self.disk_with(145_000, known=False):
            self.assertIn("[WAIT]", self.run_pass())
        self.assertTrue([*self.data.rglob("retry*")])
        with mock.patch.object(watch, "finish_import", side_effect=check_source):
            self.run_pass()
        self.assertEqual(seen, [(True, False, False)])
        self.assertEqual(self.published(), [["Big 1", "Big 2"]])
        self.assertEqual(self.files(self.review / "Big"), {"CD2/3.flac": b"three"})
        note = (self.review / "Big" / ".nntune-reason.txt").read_text()
        self.assertIn("beets skipped", note)
        self.assertEqual([*self.data.rglob("retry*")], [])
        self.assertEqual(self.run_pass(), "")

    def assert_no_temp_retry_state(self):
        self.assertEqual([*self.data.rglob(".nntune-import-*")], [])
        self.assertEqual([*self.data.rglob(".nntune-move-*")], [])
        self.assertEqual([*self.data.rglob(watch.RETRY_DIR)], [])
        for folder in (self.inbox, self.ready):
            self.assertEqual([*folder.glob("retry")], [])
            self.assertEqual([*folder.glob("retry-*")], [])

    def test_retrying_album_named_like_retry_metadata_with_skipped_track_and_restart(
        self,
    ):
        history = self.data.parent / "history"
        os.environ["HISTORY"] = str(history)
        os.environ["MATCH"] = "1"
        self.separate_mounts = True
        big, small = self.big_and_small_album()

        for case, name, retries, extra in (
            ("retry-1", "retry-1", 1, {"CD2/3.flac": b"three"}),
            ("retry-2", "retry-2", 2, {"CD2/3.flac": b"three"}),
            ("retry-1-nested-subdir", "retry-1", 1, {"retry-1/3.flac": b"three"}),
        ):
            with self.subTest(case=case):
                history.unlink(missing_ok=True)
                self.empty()
                album = self.inbox / name
                shutil.copytree(big, album)
                self.put({album / rel: data for rel, data in extra.items()})
                expected_original = self.files(album)
                expected_small = self.files(small)
                with self.disk_with(145_000, known=False):
                    for attempt in range(1, retries + 1):
                        said = self.run_pass()
                        self.assertIn("[WAIT]", said)
                        self.assertEqual(self.status, 1)
                        markers = [
                            p.read_text(encoding="utf-8")
                            for p in self.data.rglob(".nntune-import-*/retry")
                        ]
                        self.assertEqual(markers, [str(attempt)])
                shutil.copytree(small, self.inbox / "Small")
                self.run_pass()
                self.assertEqual(self.status, 0)
                self.assertEqual((self.run_pass(), self.status), ("", 0))
                self.assertEqual(
                    self.published(), [["Big 1", "Big 2"], ["Small 1", "Small 2"]]
                )
                self.check_published()
                self.assertEqual(self.listed(self.review), [self.review / name])
                self.assertEqual(self.files(self.review / name), extra)
                note = (self.review / name / ".nntune-reason.txt").read_text()
                self.assertIn("beets skipped", note)
                self.assertCountEqual(
                    self.originals(), [expected_original, expected_small]
                )
                self.assertEqual(self.listed(self.inbox), [])
                self.assert_no_temp_retry_state()
                if case == "retry-1":
                    shutil.copytree(big, self.inbox / name)
                    self.run_pass()
                    self.assertEqual(len(self.listed(self.review)), 2)

        with self.subTest(case="retry-1-changed-track"):
            history.unlink(missing_ok=True)
            self.empty()
            album = self.inbox / "retry-1"
            shutil.copytree(big, album)
            other = self.data.parent / "changed-retry-2.flac"
            self.flac(other, 9, "TRACKNUMBER=2", "TITLE=Big 2")
            changed_bytes = other.read_bytes()
            expected_original = {**self.files(album), "2.flac": changed_bytes}
            with self.disk_with(145_000, known=False):
                self.assertIn("[WAIT]", self.run_pass())
            real_finish = watch.finish_import

            def stop_once(*args, **kwargs):
                raise RuntimeError("stop before finish_import")

            with mock.patch.object(watch, "finish_import", side_effect=stop_once):
                with self.assertRaisesRegex(RuntimeError, "stop before finish_import"):
                    self.run_pass()
            (taken,) = self.inbox.glob(".nntune-import-*-album")
            (taken / "2.flac").write_bytes(changed_bytes)
            os.utime(taken / "2.flac", (1, 1))
            said = self.run_pass()
            self.assertNotIn("Processing", said)
            self.assertEqual(self.status, 0)
            self.assertEqual((self.run_pass(), self.status), ("", 0))
            self.assertEqual(self.published(), [["Big 1", "Big 2"]])
            self.check_published()
            self.assertEqual(self.listed(self.review), [self.review / "retry-1"])
            self.assertEqual(
                self.files(self.review / "retry-1"), {"2.flac": changed_bytes}
            )
            note = (self.review / "retry-1" / ".nntune-reason.txt").read_text()
            self.assertEqual(note.strip(), watch.CHANGED)
            self.assertEqual(self.originals(), [expected_original])
            self.assertEqual(self.listed(self.inbox), [])
            self.assert_no_temp_retry_state()
            self.assertIs(watch.finish_import, real_finish)

        with self.subTest(case="retry-1-late-arriving-nested-track"):
            history.unlink(missing_ok=True)
            self.empty()
            album = self.inbox / "retry-1"
            shutil.copytree(big, album)
            late = self.data.parent / "late-nested-3.flac"
            self.flac(late, 10, "TRACKNUMBER=3", "TITLE=Late 3")
            late_bytes = late.read_bytes()
            expected_original = {**self.files(album), "retry-1/3.flac": late_bytes}
            with self.disk_with(145_000, known=False):
                self.assertIn("[WAIT]", self.run_pass())

            def stop_once(*args, **kwargs):
                raise RuntimeError("stop before finish_import")

            with mock.patch.object(watch, "finish_import", side_effect=stop_once):
                with self.assertRaisesRegex(RuntimeError, "stop before finish_import"):
                    self.run_pass()
            (taken,) = self.inbox.glob(".nntune-import-*-album")
            self.put({taken / "retry-1" / "3.flac": late_bytes})
            with self.full_review_disk():
                said = self.run_pass()
            self.assertIn("[WAIT]", said)
            self.assertNotIn("Processing", said)
            said = self.run_pass()
            self.assertNotIn("Processing", said)
            self.assertEqual(self.status, 0)
            self.assertEqual((self.run_pass(), self.status), ("", 0))
            self.assertEqual(self.published(), [["Big 1", "Big 2"]])
            self.check_published()
            self.assertEqual(self.listed(self.review), [self.review / "retry-1"])
            self.assertEqual(
                self.files(self.review / "retry-1"), {"retry-1/3.flac": late_bytes}
            )
            note = (self.review / "retry-1" / ".nntune-reason.txt").read_text()
            self.assertEqual(note.strip(), watch.CHANGED)
            self.assertEqual(self.originals(), [expected_original])
            self.assertEqual(self.listed(self.inbox), [])
            self.assert_no_temp_retry_state()

    def test_pending_old_retry_work_is_preserved_across_upgrade_and_restart(self):
        history = self.data.parent / "history"
        os.environ["HISTORY"] = str(history)
        os.environ["MATCH"] = "1"
        self.separate_mounts = True
        big, small = self.big_and_small_album()

        def strip_retries_flag():
            for path in self.inbox.glob(".nntune-import-*/library.json"):
                data = json.loads(path.read_text(encoding="utf-8"))
                data.pop("retries", None)
                path.write_text(json.dumps(data), encoding="utf-8")

        def legacy_source(work):
            attempt = watch.retry_attempt(work)
            base = work.away / "source"
            if attempt > 0:
                base /= f"retry-{attempt}"
            return base / work.record["name"]

        def crash_like_c955e7b5(work):
            plain = work.away / "source" / work.record["name"]
            source = legacy_source(work)
            if source != plain:
                source.rename(plain)

        with self.subTest(case="legacy-c955e7b5-crash-retry-1"):
            history.unlink(missing_ok=True)
            self.empty()
            album = self.inbox / "retry-1"
            shutil.copytree(big, album)
            self.put({album / "CD2" / "3.flac": b"three"})
            expected_original = self.files(album)
            expected_small = self.files(small)
            with self.disk_with(145_000, known=False):
                self.assertIn("[WAIT]", self.run_pass())
            shutil.copytree(small, self.inbox / "Small")
            with (
                mock.patch.object(watch, "retry_source", side_effect=legacy_source),
                mock.patch.object(
                    watch, "normalize_retry_source", side_effect=crash_like_c955e7b5
                ),
            ):
                with self.assertRaises(OSError) as caught:
                    self.run_pass()
            self.assertEqual(caught.exception.errno, errno.ENOTEMPTY)
            strip_retries_flag()
            (away,) = self.ready.glob(".nntune-import-*")
            self.assertTrue(
                (away / "source" / "retry-1" / "retry-1" / "CD2" / "3.flac").is_file()
            )
            self.assertTrue((away / "importing").is_dir())
            self.assertTrue(any(self.inbox.glob(".nntune-import-*/library.db")))
            recorded = history.read_text(encoding="utf-8").splitlines()
            self.assertIn(str(away / "source" / "retry-1"), recorded)
            self.assertIn(str(away / "source" / "retry-1" / "retry-1"), recorded)
            self.run_pass()
            self.assertEqual(self.status, 0)
            self.assertEqual((self.run_pass(), self.status), ("", 0))
            self.assertEqual(
                self.published(), [["Big 1", "Big 2"], ["Small 1", "Small 2"]]
            )
            self.check_published()
            self.assertEqual(self.listed(self.review), [self.review / "retry-1"])
            self.assertEqual(
                self.files(self.review / "retry-1"), {"CD2/3.flac": b"three"}
            )
            note = (self.review / "retry-1" / ".nntune-reason.txt").read_text()
            self.assertIn("beets skipped", note)
            self.assertCountEqual(self.originals(), [expected_original, expected_small])
            self.assertEqual(self.listed(self.inbox), [])
            self.assert_no_temp_retry_state()

        for name in ("retry-1", "Big"):
            with self.subTest(case=f"legacy-imported-{name}"):
                history.unlink(missing_ok=True)
                self.empty()
                album = self.inbox / name
                shutil.copytree(big, album)
                self.put({album / "CD2" / "3.flac": b"three"})
                expected_original = self.files(album)
                expected_small = self.files(small)
                with self.disk_with(145_000, known=False):
                    self.assertIn("[WAIT]", self.run_pass())

                def stop_once(*args, **kwargs):
                    raise RuntimeError("stop before finish_import")

                with mock.patch.object(watch, "finish_import", side_effect=stop_once):
                    with self.assertRaisesRegex(
                        RuntimeError, "stop before finish_import"
                    ):
                        self.run_pass()
                strip_retries_flag()
                (away,) = self.ready.glob(".nntune-import-*")
                plain = away / "source" / name
                tmp = away / "source-tmp"
                plain.rename(tmp)
                nested = away / "source" / "retry-1" / name
                nested.parent.mkdir(parents=True, exist_ok=True)
                tmp.rename(nested)
                shutil.copytree(small, self.inbox / "Small")
                said = self.run_pass()
                self.assertNotIn("Processing " + name, said)
                self.assertEqual(self.status, 0)
                self.assertEqual((self.run_pass(), self.status), ("", 0))
                self.assertEqual(
                    self.published(), [["Big 1", "Big 2"], ["Small 1", "Small 2"]]
                )
                self.check_published()
                self.assertEqual(self.listed(self.review), [self.review / name])
                self.assertEqual(
                    self.files(self.review / name), {"CD2/3.flac": b"three"}
                )
                note = (self.review / name / ".nntune-reason.txt").read_text()
                self.assertIn("beets skipped", note)
                self.assertCountEqual(
                    self.originals(), [expected_original, expected_small]
                )
                self.assertEqual(self.listed(self.inbox), [])
                self.assert_no_temp_retry_state()

        with self.subTest(case="legacy-imported-retry-1-overlapping-keys"):
            history.unlink(missing_ok=True)
            self.empty()
            album = self.inbox / "retry-1"
            shutil.copytree(big, album)
            extra = {
                "retry-1/3.flac": b"outer",
                "retry-1/retry-1/3.flac": b"inner",
            }
            self.put({album / rel: data for rel, data in extra.items()})
            expected_original = self.files(album)
            with self.disk_with(145_000, known=False):
                self.assertIn("[WAIT]", self.run_pass())

            def stop_once(*args, **kwargs):
                raise RuntimeError("stop before finish_import")

            with mock.patch.object(watch, "finish_import", side_effect=stop_once):
                with self.assertRaisesRegex(RuntimeError, "stop before finish_import"):
                    self.run_pass()
            strip_retries_flag()
            (away,) = self.ready.glob(".nntune-import-*")
            plain = away / "source" / "retry-1"
            tmp = away / "source-tmp"
            plain.rename(tmp)
            nested = away / "source" / "retry-1" / "retry-1"
            nested.parent.mkdir(parents=True, exist_ok=True)
            tmp.rename(nested)
            said = self.run_pass()
            self.assertNotIn("Processing", said)
            self.assertEqual(self.status, 0)
            self.assertEqual((self.run_pass(), self.status), ("", 0))
            self.assertEqual(self.published(), [["Big 1", "Big 2"]])
            self.check_published()
            self.assertEqual(self.listed(self.review), [self.review / "retry-1"])
            self.assertEqual(self.files(self.review / "retry-1"), extra)
            note = (self.review / "retry-1" / ".nntune-reason.txt").read_text()
            self.assertIn("beets skipped", note)
            self.assertEqual(self.originals(), [expected_original])
            self.assertEqual(self.listed(self.inbox), [])
            self.assert_no_temp_retry_state()

        with self.subTest(case="legacy-beets-was-done-retry-1"):
            history.unlink(missing_ok=True)
            self.empty()
            album = self.inbox / "retry-1"
            shutil.copytree(big, album)
            self.flac(album / "CD2" / "3.flac", 3, "TITLE=Bonus", "TRACKNUMBER=3")
            os.utime(album / "CD2" / "3.flac", (1, 1))
            skipped_bytes = (album / "CD2" / "3.flac").read_bytes()
            expected_original = self.files(album)
            with self.disk_with(145_000 + len(skipped_bytes), known=False):
                self.assertIn("[WAIT]", self.run_pass())
            with (
                mock.patch.object(watch, "retry_source", side_effect=legacy_source),
                mock.patch.object(
                    watch, "normalize_retry_source", side_effect=crash_like_c955e7b5
                ),
            ):
                with self.assertRaises(OSError) as caught:
                    self.run_pass()
            self.assertEqual(caught.exception.errno, errno.ENOTEMPTY)
            strip_retries_flag()
            said = self.run_pass()
            self.assertNotIn("Processing", said)
            self.assertEqual(self.status, 0)
            self.assertEqual((self.run_pass(), self.status), ("", 0))
            self.assertEqual(self.published(), [["Big 1", "Big 2"]])
            self.check_published()
            self.assertEqual(self.listed(self.review), [self.review / "retry-1"])
            self.assertEqual(
                self.files(self.review / "retry-1"), {"CD2/3.flac": skipped_bytes}
            )
            note = (self.review / "retry-1" / ".nntune-reason.txt").read_text()
            self.assertIn("beets skipped", note)
            self.assertEqual(self.originals(), [expected_original])
            self.assertEqual(self.listed(self.inbox), [])
            self.assert_no_temp_retry_state()

    def test_enclosing_invalid_ready_folder_waits_for_nested_review_move(self):
        self.separate_mounts = True
        parent = self.ready / "Parent"
        child = parent / "Child"
        self.flac(child / "2.flac", 2, "TITLE=Child", "TRACKNUMBER=2")
        os.utime(child / "2.flac", (1, 1))
        child_files = self.files(child)
        with self.full_review_disk():
            self.assertIn("[WAIT]", self.run_pass(skip_beets=True))
        self.assertTrue(list(self.review.glob(".nntune-move-*")))
        self.assertTrue(list(parent.glob(".nntune-move-*")))
        self.flac(parent / "bad.flac", 1, "TRACKNUMBER=1")
        os.utime(parent / "bad.flac", (1, 1))
        parent_files = {"bad.flac": (parent / "bad.flac").read_bytes()}

        real_finish_move = watch.finish_move
        real_usage = shutil.disk_usage
        in_child_move = [False]

        def wait_child_move(work):
            in_child_move[0] = True
            try:
                return real_finish_move(work)
            finally:
                in_child_move[0] = False

        def space(path):
            if in_child_move[0] and path == self.review:
                return real_usage(path)._replace(free=0)
            return real_usage(path)

        with (
            mock.patch.object(watch, "finish_move", side_effect=wait_child_move),
            mock.patch.object(shutil, "disk_usage", side_effect=space),
        ):
            said = self.run_pass(skip_beets=True)
        self.assertIn("waits for unfinished work inside it", said)
        self.assertEqual(self.status, 1)
        self.assertTrue(list(self.review.glob(".nntune-move-*")))
        self.assertTrue(list(parent.glob(".nntune-move-*")))
        self.assertFalse((self.review / "Parent").exists())

        self.run_pass(skip_beets=True, settle_seconds=0)
        self.assertEqual(self.status, 1)
        self.assertEqual(
            (self.run_pass(skip_beets=True, settle_seconds=0), self.status), ("", 0)
        )
        self.assertEqual(self.files(self.review / "Child"), child_files)
        self.assertIn(
            "contiguous", (self.review / "Child" / ".nntune-reason.txt").read_text()
        )
        self.assertEqual(
            (self.review / "Parent" / "bad.flac").read_bytes(),
            parent_files["bad.flac"],
        )
        self.assertEqual(list((self.review / "Parent").glob(".nntune-move-*")), [])
        self.assertIn(
            "Missing required tag 'TITLE'",
            (self.review / "Parent" / ".nntune-reason.txt").read_text(),
        )
        self.assert_no_temp_retry_state()

    def test_enclosing_invalid_ready_folder_waits_for_pending_library_update(self):
        os.environ["MATCH"] = "1"
        self.separate_mounts = True
        small = self.two_tracks("Small", sample=2)
        shutil.copytree(small, self.inbox / "Small")
        bad = self.ready / "Alice" / "bad.flac"
        self.flac(bad, 9, "TRACKNUMBER=1")
        os.utime(bad, (1, 1))
        real_update = watch.update_library
        fail_once = [True]

        def fail_update_once(*args, **kwargs):
            if fail_once[0] and list(self.inbox.glob(".nntune-import-*/move.json")):
                fail_once[0] = False
                raise OSError(errno.ENOSPC, "No space left on device")
            return real_update(*args, **kwargs)

        with mock.patch.object(watch, "update_library", side_effect=fail_update_once):
            said = self.run_pass(settle_seconds=0)
        self.assertIn("[WAIT]", said)
        self.assertIn("waits for unfinished work inside it", said)
        self.assertEqual(self.status, 1)
        self.assertTrue((self.ready / "Alice" / "Small").is_dir())
        self.assertEqual(list(self.review.iterdir()), [])
        self.assertTrue(list(self.inbox.glob(".nntune-import-*/move.json")))
        self.assertEqual(self.entries(), {})

        bad.unlink()
        self.run_pass()
        self.assertEqual(self.status, 0)
        self.assertEqual((self.run_pass(), self.status), ("", 0))
        self.assertEqual(self.published(), [["Small 1", "Small 2"]])
        self.assertEqual(
            self.entries(), {"Small 1": ["Small 1"], "Small 2": ["Small 2"]}
        )
        self.check_published()
        self.assert_no_temp_retry_state()

    def full_review_disk(self):
        usage = shutil.disk_usage

        def space(path):
            return usage(path)._replace(free=0) if path == self.review else usage(path)

        return mock.patch.object(shutil, "disk_usage", space)

    def test_review_keeps_skipped_and_invalid_tracks_after_repeated_waits(self):
        source = self.two_tracks()
        for reason in ("beets skipped", "NNTune validation failed"):
            with self.subTest(reason=reason):
                self.drop(source)
                album = self.inbox / "Echo"
                if reason == "beets skipped":
                    self.put({album / "CD2/3.flac": b"three"})
                    tracks = {"CD2/3.flac"}
                else:
                    self.flac(album / "3.flac", 3, "TITLE=No track number")
                    tracks = {"1.flac", "2.flac", "3.flac"}
                with self.full_review_disk():
                    for _ in range(2):
                        self.assertIn("no room for a copy", self.run_pass())
                self.run_pass()
                self.assertEqual(self.run_pass(), "")
                self.assertEqual(set(self.files(self.review / "Echo")), tracks)
                note = self.review / "Echo" / ".nntune-reason.txt"
                self.assertIn(reason, note.read_text())

    def test_an_album_in_ready_excludes_tracks_waiting_for_review(self):
        with self.subTest(case="album-parent"):
            self.flac(
                self.ready / "Artist" / "Old" / "2.flac",
                2,
                "TITLE=Old",
                "TRACKNUMBER=2",
            )
            with self.full_review_disk():
                self.assertIn("[WAIT]", self.run_pass(skip_beets=True))
            self.flac(self.ready / "Artist" / "1.flac", 1, "TITLE=New", "TRACKNUMBER=1")
            with self.full_review_disk():
                self.assertIn("[WAIT]", self.run_pass(skip_beets=True))
                self.assertEqual(self.published(), [["New"]])
            self.run_pass(skip_beets=True)
            self.assertEqual(self.run_pass(skip_beets=True), "")
            self.assertTrue((self.review / "Old" / "2.flac").is_file())
            manifest = json.loads((self.ready / "Artist" / watch.MANIFEST).read_text())
            self.assertEqual([t["filename"] for t in manifest["tracks"]], ["1.flac"])
            self.assertTrue((self.ready / "Artist" / "1.flac").is_file())

        with self.subTest(case="loose-in-ready"):
            self.empty()
            os.environ["MATCH"] = "1"
            self.flac(self.inbox / "Old" / "2.flac", 2, "TITLE=Old", "TRACKNUMBER=2")
            self.flac(self.ready / "1.flac", 1, "TITLE=New", "TRACKNUMBER=1")
            with self.full_review_disk():
                said = self.run_pass()
                self.assertIn("[WAIT]", said)
                self.assertIn("Put the loose files", said)
                self.assertEqual(self.status, 1)
                self.assertEqual(self.published(), [])
                self.assertFalse((self.ready / watch.MANIFEST).exists())
            self.run_pass()
            self.assertTrue((self.review / "Old" / "2.flac").is_file())
            self.assertFalse((self.ready / watch.MANIFEST).exists())
            self.assertTrue((self.ready / "1.flac").is_file())

    def test_a_subfolder_of_an_album_waiting_for_review_is_not_published(self):
        box = self.ready / "Box"
        for sample, folder in enumerate((box, box / "Bonus", self.ready / "Solo"), 1):
            self.flac(
                folder / "1.flac", sample, f"TITLE={folder.name}", "TRACKNUMBER=1"
            )
        tracks = self.files(box)
        mkdir = os.mkdir

        def full_review(path, *args, **kwargs):
            if Path(path).parent == self.review:
                raise OSError(errno.ENOSPC, "No space left on device")
            return mkdir(path, *args, **kwargs)

        with mock.patch.object(os, "mkdir", full_review):
            for _ in range(2):
                self.assertIn("[WAIT]", self.run_pass(skip_beets=True))
                self.assertEqual(self.published(), [["Solo"]])
                self.assertEqual(self.files(box), tracks)
        self.run_pass(skip_beets=True)
        self.assertEqual(self.files(self.review / "Box"), tracks)
        self.assertEqual(list(self.review.rglob("nntune-manifest.json")), [])
        self.assertEqual(self.published(), [["Solo"]])

    def test_an_album_waits_for_room_on_its_way_to_review(self):
        big = {"1.flac": b"a" * 60_000, "2.flac": b"b" * 60_000}
        small = {"1.flac": b"c" * 16_000}
        for known in (True, False):
            self.empty()
            self.put({self.ready / "Big" / name: data for name, data in big.items()})
            self.put(
                {self.ready / "Small" / name: data for name, data in small.items()}
            )
            with self.subTest(known=known), self.disk_with(80_000, known):
                for _ in range(2):
                    self.assertIn("no room for a copy", self.run_pass())
                    self.assertEqual(self.files(self.review / "Small"), small)
                    self.assertEqual([*self.review.rglob("copy/*")], [])
            self.run_pass()
            self.assertEqual(self.files(self.review / "Big"), big)
            self.assertEqual(self.originals(), [big, small])
            self.assertEqual(self.run_pass(), "")

    def test_failed_import_releases_copies_for_review_and_smaller_albums(self):
        albums = self.big_and_small_album()
        real_run = subprocess.run
        real_mkdir = os.mkdir
        real_matches = watch.library_matches_files
        full = OSError(errno.ENOSPC, "No space left on device")

        with self.subTest(case="beets-exits-nonzero"):
            self.separate_mounts = False
            os.environ["MATCH"] = "1"
            self.drop(*albums)
            big_calls = [0]

            def fill_and_fail(command, **options):
                if command[0] == "beet" and "import" in command:
                    if Path(command[-1]).name == "Big":
                        big_calls[0] += 1
                        dest = Path(command[command.index("-d") + 1])
                        partial = dest / "Alice" / "Big" / ".1.flac.x.beets"
                        partial.parent.mkdir(parents=True, exist_ok=True)
                        partial.write_bytes(b"x" * shutil.disk_usage(self.data).free)
                        return subprocess.CompletedProcess(
                            command,
                            1,
                            "",
                            "OSError: [Errno 28] No space left on device",
                        )
                return real_run(command, **options)

            with (
                self.disk_with(160_000, writes=True),
                mock.patch.object(subprocess, "run", side_effect=fill_and_fail),
            ):
                for i in range(3):
                    said = self.run_pass()
                    if i > 0:
                        self.assertEqual(said, "")
                    self.assertEqual(self.published(), [["Small 1", "Small 2"]])
                    note = (self.review / "Big" / ".nntune-reason.txt").read_text()
                    self.assertIn("beets exited 1", note)
                    self.assertEqual([*self.data.rglob("source")], [])
                    self.assertEqual([*self.data.rglob("importing")], [])
            self.assertEqual(big_calls[0], 1)

        with self.subTest(case="unsure-titles"):
            self.separate_mounts = False
            os.environ["MATCH"] = "1"
            self.empty()
            repeated = self.data.parent / "RepeatedBig"
            shutil.rmtree(repeated, ignore_errors=True)
            for number in (1, 2):
                track = repeated / f"{number}.flac"
                self.flac(track, number, "TITLE=Echo")
                subprocess.run(["metaflac", "--add-padding=50000", track], check=True)
                os.utime(track, (1, 1))
            self.drop(repeated, albums[1])
            places = json.dumps(
                [
                    {"TITLE": "Echo", "DISCNUMBER": "1", "TRACKNUMBER": "1"},
                    {"TITLE": "Echo", "DISCNUMBER": "2", "TRACKNUMBER": "1"},
                ]
            )

            def run_with_places(command, **options):
                if command[0] == "beet" and "import" in command:
                    env = {**os.environ}
                    if Path(command[-1]).name == "RepeatedBig":
                        env["PLACES"] = places
                    else:
                        env.pop("PLACES", None)
                    return real_run(command, env=env, **options)
                return real_run(command, **options)

            with (
                self.disk_with(140_000, known=False, writes=True),
                mock.patch.object(subprocess, "run", side_effect=run_with_places),
            ):
                self.run_pass()
                self.assertEqual(self.published(), [["Small 1", "Small 2"]])
                note = (self.review / "RepeatedBig" / ".nntune-reason.txt").read_text()
                self.assertIn("repeated titles", note)
                self.assertEqual([*self.data.rglob("source")], [])
                self.assertEqual([*self.data.rglob("importing")], [])
                self.assertEqual(self.run_pass(), "")

        with self.subTest(case="library-mismatch"):
            self.separate_mounts = False
            os.environ["MATCH"] = "1"
            self.drop(*albums)

            def mismatch_big(work):
                if work.record["name"] == "Big":
                    return False
                return real_matches(work)

            with (
                self.disk_with(160_000, writes=True),
                mock.patch.object(
                    watch, "library_matches_files", side_effect=mismatch_big
                ),
            ):
                self.run_pass()
                self.assertEqual(self.published(), [["Small 1", "Small 2"]])
                note = (self.review / "Big" / ".nntune-reason.txt").read_text()
                self.assertIn("do not match its library", note)
                self.assertEqual([*self.data.rglob("source")], [])
                self.assertEqual([*self.data.rglob("importing")], [])
                self.assertEqual([*self.data.rglob("library.db")], [])
                self.assertEqual(self.run_pass(), "")

        with self.subTest(case="full-review-record"):
            self.separate_mounts = True
            os.environ["MATCH"] = "1"
            self.drop(*albums)
            big_calls = [0]
            block_review = [True]

            def fail_big(command, **options):
                if command[0] == "beet" and "import" in command:
                    if Path(command[-1]).name == "Big":
                        big_calls[0] += 1
                        dest = Path(command[command.index("-d") + 1])
                        partial = dest / "Alice" / "Big" / ".1.flac.x.beets"
                        partial.parent.mkdir(parents=True, exist_ok=True)
                        partial.write_bytes(b"partial")
                        return subprocess.CompletedProcess(
                            command, 1, "", "beets failed"
                        )
                return real_run(command, **options)

            def fail_review_mkdir(path, *args, **kwargs):
                if block_review[0] and Path(path).parent == self.review:
                    raise full
                return real_mkdir(path, *args, **kwargs)

            with (
                mock.patch.object(subprocess, "run", side_effect=fail_big),
                mock.patch.object(os, "mkdir", side_effect=fail_review_mkdir),
            ):
                for _ in range(2):
                    self.assertIn("[WAIT]", self.run_pass())
                    self.assertEqual(self.published(), [["Small 1", "Small 2"]])
                    self.assertEqual([*self.data.rglob("source")], [])
                    self.assertEqual([*self.data.rglob("importing")], [])
                    self.assertEqual(big_calls[0], 1)
                block_review[0] = False
                self.run_pass()
                note = (self.review / "Big" / ".nntune-reason.txt").read_text()
                self.assertIn("beets exited 1", note)
                self.assertEqual(big_calls[0], 1)
                self.assertEqual(self.run_pass(), "")

    def test_unmatched_album_releases_copies_before_moving_to_review(self):
        albums = self.big_and_small_album()
        real_run = subprocess.run

        def match_only_small(command, **options):
            if command[0] == "beet" and "import" in command:
                env = {**os.environ}
                if Path(command[-1]).name == "Big":
                    env.pop("MATCH", None)
                else:
                    env["MATCH"] = "1"
                return real_run(command, env=env, **options)
            return real_run(command, **options)

        for room, known in ((158_000, True), (140_000, False)):
            self.separate_mounts = False
            self.drop(*albums)
            with (
                self.subTest(room=room, known=known),
                self.disk_with(room, known, writes=True),
                mock.patch.object(subprocess, "run", side_effect=match_only_small),
            ):
                for i in range(3):
                    said = self.run_pass()
                    if i > 0:
                        self.assertEqual(said, "")
                    self.assertEqual(self.published(), [["Small 1", "Small 2"]])
                    note = (self.review / "Big" / ".nntune-reason.txt").read_text()
                    self.assertIn("beets skipped", note)
                    self.assertEqual([*self.data.rglob("source")], [])
                    self.assertEqual([*self.data.rglob("importing")], [])
                    self.assertEqual([*self.data.rglob("imported")], [])
                    self.assertEqual([*self.data.rglob("library.db")], [])

    def test_an_album_waits_when_making_a_copy_folder_hits_a_full_disk(self):
        albums = self.big_and_small_album()
        self.put({albums[0] / "extras" / "art": b"cover"})
        full = OSError(errno.ENOSPC, "No space left on device")
        real_mkdir = os.mkdir

        del os.environ["MATCH"]
        self.separate_mounts = True
        big, small = self.drop(*albums)

        def fail_copy_extras(path, *args, **kwargs):
            if Path(path).parts[-2:] == ("copy", "extras"):
                raise full
            return real_mkdir(path, *args, **kwargs)

        with self.subTest(case="review-nested-mkdir"):
            with mock.patch.object(os, "mkdir", side_effect=fail_copy_extras):
                for _ in range(2):
                    said = self.run_pass()
                    self.assertIn("no room for a copy", said)
                    self.assertEqual(self.files(self.review / "Small"), small)
                    self.assertEqual([*self.review.rglob("copy")], [])
            for _ in range(2):
                self.run_pass()
            self.assertEqual(self.files(self.review / "Big"), big)
            self.assertEqual(self.originals(), [big, small])
            self.assertEqual(self.run_pass(), "")

        os.environ["MATCH"] = "1"
        self.separate_mounts = False
        for case, parts, once in (
            ("import-source-mkdir", ("source",), True),
            ("import-album-mkdir", ("source", "Big"), True),
            ("import-nested-mkdir", ("source", "Big", "extras"), False),
        ):
            big, small = self.drop(*albums)
            remaining = [1]

            def fail_import_mkdir(path, *args, parts=parts, once=once, **kwargs):
                if Path(path).parts[-len(parts) :] == parts and (
                    not once or remaining[0] > 0
                ):
                    remaining[0] -= 1
                    raise full
                return real_mkdir(path, *args, **kwargs)

            with self.subTest(case=case):
                with mock.patch.object(os, "mkdir", side_effect=fail_import_mkdir):
                    for _ in range(1 if once else 2):
                        said = self.run_pass()
                        self.assertIn("no room for a copy", said)
                        self.assertEqual(self.published(), [["Small 1", "Small 2"]])
                        self.assertEqual(list(self.review.iterdir()), [])
                        self.assertEqual([*self.ready.rglob("source")], [])
                for _ in range(2):
                    self.run_pass()
                titles = [["Big 1", "Big 2"], ["Small 1", "Small 2"]]
                self.assertEqual(self.published(), titles)
                self.assertEqual(self.originals(), [big, small])
                self.assertEqual(list(self.review.iterdir()), [])
                self.assertEqual(self.run_pass(), "")

    def test_a_disk_without_room_for_a_record_does_not_stop_the_watcher(self):
        file = OSError(errno.ENOSPC, "No space left on device")
        library = sqlite3.OperationalError("database or disk is full")
        library.sqlite_errorcode = sqlite3.SQLITE_FULL
        steps = ((tempfile, "mkdtemp", file), (watch, "import_copy", library))
        for place, step, full in steps:
            self.empty()
            self.put({self.inbox / "Album" / "01.flac": b"one"})
            with self.subTest(step=step):
                with mock.patch.object(place, step, side_effect=full):
                    self.assertIn("[WAIT] A disk is full", self.run_pass())
                self.assertEqual(self.audio(), [b"one"])
                self.run_pass()
                self.assertEqual(self.files(self.review / "Album"), {"01.flac": b"one"})

    def test_an_import_that_outlives_the_watcher_is_waited_for(self):
        source = self.two_tracks()
        for after in ("0", "0.5", "1", "1.5"):
            self.empty()
            shutil.copytree(source, self.inbox / "Album")
            with self.subTest(after=after):
                self.pass_that_stops(after, stop="outlive")
                self.run_pass(settle_seconds=0)
                self.assertEqual(self.published(), [["Echo 1", "Echo 2"]])
                self.assertEqual(len(self.found("*.flac*")), 2)
                self.assertEqual(self.originals(), [self.files(source)])

    def test_a_track_that_a_stop_damaged_is_imported_again(self):
        shutil.copytree(self.two_tracks(), self.inbox / "Album")
        self.pass_that_stops("1")
        (track,) = self.ready.rglob("importing/**/1.flac")
        track.write_bytes(track.read_bytes()[:-9])
        self.run_pass(settle_seconds=0)
        self.assertEqual(self.published(), [["Echo 1", "Echo 2"]])
        self.assertEqual(len(self.found("*.flac*")), 2)

    def test_a_track_that_changes_during_its_import_is_kept(self):
        shutil.copytree(self.two_tracks(), self.inbox / "Album")
        track, run = self.inbox / "Album" / "2.flac", subprocess.run
        grown = track.read_bytes() + b"more"

        def run_and_write(command, **options):
            result = run(command, **options)
            if "import" in command:
                file.write(b"more")
                file.flush()
            return result

        with (
            track.open("ab") as file,
            mock.patch.object(subprocess, "run", run_and_write),
        ):
            self.run_pass(settle_seconds=0)
        self.assertEqual(self.published(), [["Echo 1", "Echo 2"]])
        self.assertEqual(self.files(self.review), {"Album/2.flac": grown})
        (original,) = self.originals()
        self.assertEqual(
            (sorted(original), original["2.flac"]), (["1.flac", "2.flac"], grown)
        )
        reason = (self.review / "Album" / ".nntune-reason.txt").read_text()
        self.assertIn("changed during the import", reason)

    def test_the_original_is_set_aside_whole(self):
        source, album = self.two_tracks(), self.inbox / "Album"
        linked = self.data / "linked.flac"
        for after in ("never", "0", "1", "2"):
            step, killed = 1, True
            while killed:
                self.empty()
                files = {"rip.log": b"log", "Scans/1.png": b"scan"}
                self.put({album / name: files[name] for name in files})
                files["1.flac"] = (source / "1.flac").read_bytes()
                shutil.copy2(source / "1.flac", album / "1.flac")
                files["2.flac"] = (source / "2.flac").read_bytes()
                shutil.copy2(source / "2.flac", linked)
                (album / "2.flac").symlink_to("../../linked.flac")
                (album / "missing").symlink_to("nowhere")
                (album / "Empty").mkdir()
                self.pass_that_stops(after)
                killed = after != "never" and self.killed_before_change(step)
                with self.subTest(after=after, step=step):
                    for _ in range(2):
                        self.run_pass(settle_seconds=0)
                        self.assertEqual(self.published(), [["Echo 1", "Echo 2"]])
                        self.assertEqual(self.originals(), [files])
                        (original,) = self.set_aside()
                        self.assertTrue((original / "2.flac").samefile(linked))
                        self.assertEqual(os.readlink(original / "missing"), "nowhere")
                        self.assertTrue((original / "Empty").is_dir())
                        self.assertEqual(self.listed(self.inbox), [])
                        self.assertEqual(self.listed(self.review), [])
                        self.assertEqual(linked.read_bytes(), files["2.flac"])
                step += 9  # Other tests stop at every step.

    def test_what_beets_skips_goes_to_review_once(self):
        source, album = self.two_tracks(), self.inbox / "Album"
        left = {"CD2/3.flac": b"three", "rip.log": b"log"}  # The stand-in skips CD2.
        for self.separate_mounts in (True, False):
            step, killed = 1, True
            while killed:
                self.empty()
                shutil.copytree(source, album)
                self.put({album / name: left[name] for name in left})
                killed = self.killed_before_change(step)
                with self.subTest(step=step, separate_mounts=self.separate_mounts):
                    for _ in range(2):
                        self.run_pass()
                        self.assertEqual(self.published(), [["Echo 1", "Echo 2"]])
                        (review,) = self.listed(self.review)
                        self.assertEqual(self.files(review), left)
                        reason = (review / ".nntune-reason.txt").read_text()
                        self.assertIn("beets skipped", reason)
                        self.assertEqual(self.originals(), [self.files(source) | left])
                        self.assertEqual(self.listed(self.inbox), [])
                step += 5

    def test_a_write_to_a_dropped_file_is_never_lost(self):
        """A program can keep a file open and write to it at any time, also much later."""
        source = self.two_tracks()
        tracks, other = self.files(source), {"1.flac": b"one", "2.flac": b"two"}
        for outcome, folder, files, every in (
            ("imported", self.inbox, tracks, 7),
            ("under review", self.inbox, other, 3),
            ("not valid", self.ready, other, 3),
        ):
            os.environ["MATCH"] = "1" if outcome == "imported" else ""
            for stop, self.separate_mounts in (
                (False, True),
                (False, False),
                (True, True),
                (True, False),
            ):
                step, reached = 1, True
                while reached:
                    self.empty()
                    self.put({folder / "Album" / name: files[name] for name in files})
                    with (folder / "Album" / "2.flac").open("ab", 0) as file:
                        if stop:
                            reached = self.killed_before_change(step)
                            file.write(b"late")
                        else:
                            reached = self.before_change(
                                step, lambda: file.write(b"late")
                            )
                        for _ in range(2):
                            self.run_pass(settle_seconds=0)
                        file.write(b" and later")
                        self.run_pass(settle_seconds=0)
                    late = b"late" if reached or stop else b""
                    found = list(self.files(self.data).values())
                    with self.subTest(
                        outcome,
                        stop=stop,
                        separate_mounts=self.separate_mounts,
                        step=step,
                    ):
                        self.assertIn(files["1.flac"], found)
                        self.assertIn(files["2.flac"] + late + b" and later", found)
                        if outcome != "imported":
                            self.assertEqual(len(self.listed(self.review)), 1)
                    step += every

    def test_the_originals_never_join_what_someone_else_has(self):
        source = self.two_tracks()
        names = (".nntune-originals", ".nntune-original-Album", *self.names)
        mine = {self.inbox / name / "Album" / "1.flac": b"mine" for name in names}
        mine[self.inbox / ".nntune-original-abcd1234.json"] = b"mine"
        self.put(mine)
        for _ in range(2):
            shutil.copytree(source, self.inbox / "Album")
            self.run_pass(settle_seconds=0)
        self.assertEqual({path: path.read_bytes() for path in mine}, mine)
        someone_elses = {self.inbox / name for name in names}
        aside = [album for album in self.set_aside() if album not in someone_elses]
        self.assertEqual([self.files(p) for p in aside], [self.files(source)] * 2)
        self.assertEqual({album.parent for album in aside}, {self.inbox})
        for album in aside:  # Another user can run the watcher later.
            record = album.with_name(album.name.replace("-Album", ".json"))
            self.assertEqual(record.stat().st_mode & 0o777, 0o644)

    def test_an_album_never_joins_a_folder_that_has_its_name(self):
        source = self.two_tracks()
        kept = {self.ready / "Alice" / "Album" / "cover.jpg": b"mine"}
        for after in ("never", "1", "2"):
            self.empty()
            self.put(kept)
            shutil.copytree(source, self.inbox / "Album")
            with self.subTest(after=after):
                self.pass_that_stops(after)
                self.run_pass(settle_seconds=0)
                self.assertEqual({p: p.read_bytes() for p in kept}, kept)
                self.assertEqual(
                    os.listdir(self.ready / "Alice" / "Album"), ["cover.jpg"]
                )
                self.assertEqual(self.published(), [["Echo 1", "Echo 2"]])

    def test_the_same_album_dropped_again_after_a_stop_is_kept(self):
        album = {"01.flac": b"one", "02.flac": b"two"}
        for self.separate_mounts in (True, False):
            step, killed, taken = 1, True, False
            while killed:
                self.empty()
                self.put({self.inbox / "Album" / name: album[name] for name in album})
                killed = self.killed_before_change(step)
                # Once the watcher has taken the album, the name stays free.
                taken = taken or not (self.inbox / "Album").exists()
                if taken:
                    self.put({self.inbox / "Album" / n: album[n] for n in album})
                with self.subTest(step=step, separate_mounts=self.separate_mounts):
                    self.run_pass()
                    albums = [self.files(path) for path in self.listed(self.review)]
                    self.assertEqual(albums, [album] * (1 + taken))
                step += 1

    def test_an_album_dropped_after_a_stop_is_not_taken_for_the_original(self):
        first = {"01.flac": b"one", "02.flac": b"two", "cover.jpg": b"same"}
        second = {"01.flac": b"ONE", "cover.jpg": b"same"}
        for self.separate_mounts in (True, False):
            for step in range(1, 20):
                self.empty()
                self.put({self.inbox / "Album" / name: first[name] for name in first})
                self.killed_before_change(step)
                shutil.rmtree(self.inbox / "Album", ignore_errors=True)
                self.put({self.inbox / "Album" / name: second[name] for name in second})
                with self.subTest(step=step, separate_mounts=self.separate_mounts):
                    self.run_pass()
                    albums = [self.files(path) for path in self.review.iterdir()]
                    self.assertIn(second, albums)

    def test_a_reason_or_temporary_manifest_from_someone_else_is_kept(self):
        self.put({self.inbox / "Album" / "01.flac": b"one"})
        self.put({self.inbox / "Album" / ".nntune-reason.txt": b"mine"})
        album = self.valid_album()
        self.put({album / ".nntune-manifest.json.partial": b"mine too"})
        self.run_pass()
        texts = [
            path.read_bytes() for path in self.data.rglob(".nntune*") if path.is_file()
        ]
        self.assertIn(b"mine", texts)
        self.assertIn(b"mine too", texts)
        reason = (self.review / "Album" / ".nntune-reason.txt").read_text()
        self.assertIn("beets", reason)
        self.assertTrue((album / "nntune-manifest.json").is_file())

    def test_the_default_settle_time_decides_when_an_album_is_moved(self):
        track = self.inbox / "Album" / "01.flac"
        argv = ["watch", "--once", "--data-dir", str(self.data)]
        for age, moved in ((4.9, False), (5.1, True)):
            self.put({track: b"one"})
            now = mock.Mock(time=mock.Mock(return_value=1 + age))
            with mock.patch.object(watch, "time", now), mock.patch("sys.argv", argv):
                with contextlib.redirect_stdout(io.StringIO()):
                    watch.main()
            self.assertEqual((self.review / "Album" / "01.flac").exists(), moved)

    def test_files_with_a_date_ahead_of_the_clock_are_imported(self):
        os.environ["MATCH"] = "1"
        shutil.copytree(self.two_tracks(), self.inbox / "Album")
        self.flac(self.inbox / "Loose.flac", 3, "TITLE=Loose", "TRACKNUMBER=1")
        for track in (self.inbox / "Album" / "2.flac", self.inbox / "Loose.flac"):
            os.utime(track, (2**32, 2**32))
        self.run_pass(settle_seconds=0.1)
        self.assertEqual(self.published(), [["Echo 1", "Echo 2"], ["Loose"]])
        self.assertEqual(self.listed(self.inbox), [])

    def test_a_file_that_is_written_with_a_date_ahead_of_the_clock_waits(self):
        track = self.inbox / "Album" / "01.flac"
        self.put({track: b"one"})
        os.utime(track, (2**32, 2**32))

        def write_on(_):
            os.utime(track, (2**32 + 1, 2**32 + 1))

        with mock.patch.object(watch.time, "sleep", write_on):
            self.run_pass()
        self.assertEqual(self.files(self.inbox), {"Album/01.flac": b"one"})

    def test_a_file_that_is_filled_in_place_with_a_fixed_future_date_waits(self):
        track = self.inbox / "Album" / "01.flac"
        self.put({track: b"   "})
        os.utime(track, (2**32, 2**32))

        def fill(_):
            seen = track.stat().st_ctime_ns
            while track.stat().st_ctime_ns == seen:  # Its clock ticks in milliseconds.
                track.write_bytes(b"one")
                os.utime(track, (2**32, 2**32))

        with mock.patch.object(watch.time, "sleep", fill):
            self.run_pass()
        self.assertEqual(self.files(self.inbox), {"Album/01.flac": b"one"})

    def test_a_growing_file_with_a_fixed_future_date_waits_then_imports(self):
        os.environ["MATCH"] = "1"
        source = self.data.parent / "Loose.flac"
        self.flac(source, 3, "TITLE=Loose", "TRACKNUMBER=1")
        data = source.read_bytes()
        mid = len(data) // 2
        self.assertGreater(mid, 64)
        track = self.inbox / "Loose.flac"
        future = (2**32, 2**32)

        with track.open("wb") as writer:
            writer.write(data[:64])
            writer.flush()
            os.utime(writer.fileno(), future)

            def grow(_):
                writer.write(data[64:mid])
                writer.flush()
                os.utime(writer.fileno(), future)

            with mock.patch.object(watch.time, "sleep", grow):
                self.run_pass()
            self.assertEqual(self.published(), [])
            self.assertEqual(list(self.review.iterdir()), [])

            writer.write(data[mid:])
            writer.flush()
            os.utime(writer.fileno(), future)

        self.run_pass(settle_seconds=0.1)
        self.assertEqual(self.published(), [["Loose"]])
        self.assertEqual(list(self.review.iterdir()), [])
        self.assertEqual(self.listed(self.inbox), [])

    def flac(self, path, sample, *tags):
        path.parent.mkdir(parents=True, exist_ok=True)
        raw = "--force-raw-format --endian=little --sign=signed --channels=1 --bps=16"
        subprocess.run(
            ["flac", "-s", *raw.split(), "--sample-rate=8000", "-", "-o", path],
            input=bytes([sample, 0]) * 800,
            check=True,
        )
        tags = ("ALBUM=Test", "ARTIST=Alice", *tags)
        subprocess.run(
            ["metaflac", *(f"--set-tag={tag}" for tag in tags), path], check=True
        )
        os.utime(path, (1, 1))

    def two_tracks(self, title="Echo", sample=0):
        os.environ["MATCH"] = "1"
        source = self.data.parent / title
        for number in (1, 2):
            tags = (f"TRACKNUMBER={number}", f"TITLE={title} {number}")
            self.flac(source / f"{number}.flac", sample + number, *tags)
        return source

    def repeated_track(self):
        """Tracks 1 and 3 have the same audio, so only their tags tell them apart."""
        os.environ["MATCH"] = "1"
        source = self.data.parent / "source"
        for number, sample in ((1, 1), (2, 2), (3, 1)):
            path = source / f"{number}.flac"
            self.flac(path, sample, f"TRACKNUMBER={number}", f"TITLE=Echo {number}")
        return source

    def track(self, path):
        """What tells a track apart: edition, disc, position, title and audio."""
        content = path.read_bytes()
        if content not in self.tracks:
            names = ("ALBUM", "DISCNUMBER", "TRACKNUMBER", "TITLE")
            show = ["metaflac", *(f"--show-tag={name}" for name in names), path]
            lines = subprocess.check_output(show, text=True).splitlines()
            tags = dict(line.split("=", 1) for line in lines)
            audio = flac.audio_sha256(path)
            self.tracks[content] = (*(tags.get(name, "") for name in names), audio)
        return self.tracks[content]

    def entries(self):
        """The title of each library entry, and of the file that it leads to."""
        with contextlib.closing(sqlite3.connect(self.library)) as library:
            rows = library.execute("SELECT title, path FROM items").fetchall()
            query = "SELECT value FROM item_attributes WHERE key = 'artpath'"
            covers = [cover for (cover,) in library.execute(query)]
            self.assertNotIn("nntune", "".join(library.iterdump()))
        self.assertEqual([cover for cover in covers if b".nntune-" in cover], [])
        titles = {}
        for title, path in rows:
            path = self.ready / os.fsdecode(path)
            found = path.is_file() and self.track(path)[3]
            titles.setdefault(title, []).append(found)
        return titles

    def published(self):
        """The titles that each manifest in ready/ lists."""
        texts = [p.read_text() for p in self.ready.rglob("nntune-manifest.json")]
        tracks = [json.loads(text)["tracks"] for text in texts]
        return sorted([track["tags"]["TITLE"] for track in album] for album in tracks)

    def pass_that_stops(self, after, stop=""):
        child = os.fork()
        if not child:
            try:
                os.environ.update(STOP_AFTER=after, STOP=stop)
                self.run_pass()
            finally:
                os._exit(0)
        return os.waitpid(child, 0)[1]

    def test_an_interrupted_import_is_never_published_in_part(self):
        source = self.repeated_track()

        def stop_import(after):
            self.empty()
            shutil.copytree(source, self.inbox / "Album")
            self.assertEqual(self.pass_that_stops(after), signal.SIGKILL)

        want = ["Echo 1", "Echo 2", "Echo 3"]
        entries = {title: [title] for title in want}
        for after in ("0", "0.5", "1", "1.5", "2", "2.5", "3"):
            step, killed = 1, True
            while killed:
                stop_import(after)
                killed = self.killed_before_change(step)
                with self.subTest(after=after, step=step):
                    self.assertIn(self.published(), ([], [want]))
                    self.assertIn(self.entries(), ({}, entries))
                    self.run_pass(settle_seconds=0)
                    self.assertEqual(self.published(), [want])
                    self.assertEqual(self.entries(), entries)
                    self.assertEqual(len(self.found("*.flac*")), 3)
                    self.assertEqual(self.originals(), [self.files(source)])
                    self.assertEqual(self.listed(self.inbox), [])
                    self.assertEqual(self.listed(self.review), [])
                step += 1 if after == "2" else 1000  # What moved does not matter.

    def stopped_at(self, event, name, size=None):
        """Run one pass in a child process that is killed just before an event.

        With a size, it is killed later, once it wrote that many bytes to one file.
        """

        def stop(now, args):
            if now != event or not any(str(arg).endswith(name) for arg in args):
                return
            if size is None:
                os.kill(os.getpid(), signal.SIGKILL)
            signal.signal(signal.SIGXFSZ, signal.SIG_DFL)  # Python ignores it.
            resource.setrlimit(resource.RLIMIT_CORE, (0, 0))
            resource.setrlimit(resource.RLIMIT_FSIZE, (size, size))

        child = os.fork()
        if not child:
            try:
                sys.addaudithook(stop)
                self.run_pass()
            finally:
                os._exit(1)
        code = os.waitstatus_to_exitcode(os.waitpid(child, 0)[1])
        self.assertEqual(code, -(signal.SIGKILL if size is None else signal.SIGXFSZ))

    # Where the watcher can stop once beets is done.
    before_copy = ("shutil.copyfile", "library.db")
    before_mode = ("shutil.copymode", "library.db")
    before_check = ("sqlite3.connect", "library.db?immutable=1")
    before_rename = ("os.rename", "importing")

    def test_a_completed_import_is_published_after_a_stop_without_another_one(self):
        history = self.data.parent / "history"
        os.environ["HISTORY"] = str(history)  # With it, beets skips a second import.
        source = self.repeated_track()
        want = ["Echo 1", "Echo 2", "Echo 3"]
        for stop, lost, skip_beets, self.separate_mounts in itertools.product(
            (self.before_mode, self.before_check, self.before_rename),
            (False, True),
            (False, True),
            (True, False),
        ):
            # Also stop the second pass at each step. Once is enough for that.
            twice = stop == self.before_mode and not lost and not skip_beets
            for again in itertools.count():
                self.empty()
                history.unlink(missing_ok=True)
                shutil.copytree(source, self.inbox / "Album")
                self.stopped_at(*stop)
                self.assertEqual((self.published(), self.entries()), ([], {}))
                if lost:
                    history.unlink()
                killed = again and self.killed_before_change(again)
                with self.subTest(
                    stop=stop,
                    lost=lost,
                    skip_beets=skip_beets,
                    separate_mounts=self.separate_mounts,
                    again=again,
                ):
                    said = self.run_pass(skip_beets=skip_beets)
                    self.assertNotIn("Processing", said)
                    self.assertEqual(self.published(), [want])
                    self.assertEqual(self.entries(), {title: [title] for title in want})
                    self.assertEqual(self.albums(self.ready), self.albums(source))
                    self.assertEqual(self.originals(), [self.files(source)])
                    self.assertEqual(len(self.found("*.flac*")), 3)
                    self.assertEqual(self.listed(self.inbox), [])
                    self.assertEqual(self.listed(self.review), [])
                    self.assertEqual(self.run_pass(), "")
                    self.assertEqual(history.exists(), not lost)  # No second import.
                if not twice or again and not killed:
                    break

    def test_an_import_that_is_not_proven_complete_goes_to_review_whole(self):
        os.environ["HISTORY"] = str(self.data.parent / "history")
        source = self.repeated_track()
        other = self.data.parent / "other.flac"
        self.flac(other, 9, "TRACKNUMBER=2", "TITLE=Echo 2")
        run = subprocess.run

        def one(pattern):
            (path,) = self.data.rglob(pattern)
            return path

        def cut(size):
            """Stop the copy of the library itself, after a part of it."""
            return lambda: self.stopped_at(*self.before_copy, size=size)

        def then(change):
            def stop_and_change():
                self.stopped_at(*self.before_rename)
                change()

            return stop_and_change

        def other_audio():
            """Let beets itself leave another recording than it got."""

            def run_and_change(command, **options):
                result = run(command, **options)
                if "import" in command:
                    shutil.copy(other, one("importing/**/2.flac"))
                return result

            with mock.patch.object(subprocess, "run", run_and_change):
                self.stopped_at(*self.before_rename)

        def older_library():
            """Stop the second import inside beets. The library is of the first one."""
            self.stopped_at(*self.before_rename)
            track = one(".nntune-import-*-album/2.flac")
            run(["metaflac", "--set-tag=TITLE=New", track], check=True)
            os.utime(track, (1, 1))
            Path(os.environ["HISTORY"]).unlink()
            self.assertEqual(self.pass_that_stops("3"), signal.SIGKILL)
            self.assertEqual(len(list(self.data.rglob("importing/**/*.flac"))), 3)

        def restart():
            """Stop the next pass too, while it deletes the copies to start again."""
            self.put({one("importing/Alice/Album") / "cover.jpg": b"old"})
            track = one(".nntune-import-*-album/2.flac")
            before = track.read_bytes()
            self.put({track: other.read_bytes()})
            self.stopped_at("os.remove", "3.flac")
            self.assertEqual(self.found("importing/**/cover.jpg"), [])
            self.put({track: before})

        def spoil_library():
            """Cause a fault that SQLite reports only when it is asked to look for one."""
            with one(".nntune-import-*/library.db").open("r+b") as library:
                library.seek(36)  # How many pages are free.
                library.write(bytes([0, 0, 0, 5]))

        self.empty()
        shutil.copytree(source, self.inbox / "Album")
        self.stopped_at(*self.before_rename)
        whole = one(".nntune-import-*/library.db").stat().st_size
        taken = ".nntune-import-*-album"
        sizes = (0, 1, 100, 4096, whole // 2, whole - 4096, whole - 1)
        cases = {f"the first {size} bytes": cut(size) for size in sizes}
        cases |= {
            "no library": lambda: self.stopped_at(*self.before_copy),
            "a spoiled library": then(spoil_library),
            "the library of an older import": older_library,
            "copies that are deleted in part": then(restart),
            "a track that beets changed": other_audio,
            "another track": then(
                lambda: shutil.copy(other, one("importing/**/2.flac"))
            ),
            "one recording too often": then(
                lambda: shutil.copy(source / "1.flac", one("importing/**/2.flac"))
            ),
            "a track that is gone": then(lambda: one("importing/**/3.flac").unlink()),
            "a track with another name": then(
                lambda: one("importing/**/3.flac").rename(
                    one("importing/Alice/Album") / "4.flac"
                )
            ),
            "a changed original": then(
                lambda: shutil.copy2(other, one(f"{taken}/2.flac"))
            ),
            "a new file in the original": then(
                lambda: shutil.copy2(other, one(taken) / "4.flac")
            ),
            "a file less in the original": then(
                lambda: one(f"{taken}/2.flac").unlink()
            ),
            "another cover in the original": then(
                lambda: self.put({one(f"{taken}/cover.jpg"): b"new"})
            ),
        }
        for (case, stop), self.separate_mounts in itertools.product(
            cases.items(), (True, False)
        ):
            self.empty()
            Path(os.environ["HISTORY"]).unlink(missing_ok=True)
            shutil.copytree(source, self.inbox / "Album")
            self.put({self.inbox / "Album" / "cover.jpg": b"old"})
            with self.subTest(case, separate_mounts=self.separate_mounts):
                stop()
                files = self.files(one(taken))
                self.assertIn("Processing Album", self.run_pass())
                self.assertEqual((self.published(), self.entries()), ([], {}))
                self.assertEqual(self.files(self.review), self.under("Album", files))
                # On one mount, the album itself moves.
                aside = [files] if self.separate_mounts else []
                self.assertEqual(self.originals(), aside)
                self.assertEqual(self.listed(self.inbox), [])
                self.assertEqual(self.run_pass(), "")

    def under(self, folder, files):
        return {f"{folder}/{name}": files[name] for name in files}

    def test_an_album_dropped_after_a_completed_import_stays_apart(self):
        os.environ["HISTORY"] = str(self.data.parent / "history")
        first, second = self.two_tracks(), self.two_tracks("Other", sample=4)
        for self.separate_mounts in (True, False):
            self.empty()
            Path(os.environ["HISTORY"]).unlink(missing_ok=True)
            shutil.copytree(first, self.inbox / "Album")
            self.stopped_at(*self.before_rename)
            shutil.copytree(second, self.inbox / "Album")
            with self.subTest(separate_mounts=self.separate_mounts):
                self.run_pass()
                self.assertEqual(self.published(), [["Echo 1", "Echo 2"]])
                self.assertEqual(self.albums(self.ready), self.albums(first))
                # beets remembers the name, so it skips the second album as before.
                want = self.under("Album", self.files(second))
                self.assertEqual(self.files(self.review), want)
                aside = [first, second] if self.separate_mounts else [first]
                self.assertCountEqual(self.originals(), map(self.files, aside))
                self.assertEqual(self.listed(self.inbox), [])
                self.assertEqual(self.run_pass(), "")

    def albums(self, root, originals=False):
        """Every folder under root that has tracks, as the tracks that it has.

        These are either the originals that the watcher set aside, or all others.
        """
        folders, aside = {}, set(self.set_aside())
        for path in root.rglob("*.flac"):
            if aside.isdisjoint(path.parents) != originals:
                folders.setdefault(path.parent, []).append(self.track(path))
        return sorted(sorted(tracks) for tracks in folders.values())

    def check_published(self):
        """Each manifest and each library album has the tracks of one folder in ready/."""
        listed, tags = [], ("ALBUM", "DISCNUMBER", "TRACKNUMBER", "TITLE")
        for path in self.ready.rglob("nntune-manifest.json"):
            tracks = json.loads(path.read_text())["tracks"]
            files = [self.track(path.parent / track["filename"]) for track in tracks]
            named = [tuple(t["tags"].get(tag, "") for tag in tags) for t in tracks]
            self.assertEqual(named, [track[:-1] for track in files])
            listed.append(sorted(files))
        self.assertEqual(sorted(listed), self.albums(self.ready))
        entries = {}
        with contextlib.closing(sqlite3.connect(self.library)) as library:
            query = "SELECT album_id, path, album, disc, track, title FROM items"
            for album, path, *named in library.execute(query):
                track = self.track(self.ready / os.fsdecode(path))
                self.assertEqual(tuple(named), track[:-1])
                entries.setdefault(album, []).append(track)
        self.assertEqual(sorted(map(sorted, entries.values())), sorted(listed))

    def test_an_album_dropped_after_a_stop_never_mixes_with_the_first_one(self):
        os.environ["MATCH"] = "1"
        sources = self.data.parent / "sources"

        def drop(name, *tracks):
            for file, sample, *tags in tracks:
                self.flac(sources / name / file, sample, *tags)
            return sources / name

        # The title repeats, and only the disc tells the first and the last track apart.
        one, two = ("DISCNUMBER=1", "TRACKNUMBER=1"), ("DISCNUMBER=1", "TRACKNUMBER=2")
        echo = [
            ("1.flac", 1, *one, "TITLE=Echo"),
            ("2.flac", 2, *two, "TITLE=Echo"),
            ("3.flac", 1, "DISCNUMBER=2", "TRACKNUMBER=1", "TITLE=Echo"),
        ]
        first = drop("first", *echo)
        deluxe = [(*track, "ALBUM=Test (Deluxe)") for track in echo]
        drops = [
            drop("same audio, other title", ("1.flac", 1, *one, "TITLE=Other")),
            drop("same audio, other edition", *deluxe),
            drop("same first file", echo[0], ("2.flac", 9, *two, "TITLE=Other")),
            drop("same files, other names", ("2.flac", *echo[0][1:])),
            drop("another file name", ("9.flac", 9, *one, "TITLE=Late")),
            first,
        ]
        name = "\u97f3" * 85  # 255 bytes, the limit on Linux

        def check(second):
            passed = 0
            for restart in (1, 2):
                self.run_pass(settle_seconds=0)
                with self.subTest(restart=restart):
                    want = self.albums(first) + self.albums(second)
                    self.assertEqual(self.albums(self.data), sorted(want))
                    kept = self.albums(self.data, originals=True)
                    self.assertEqual(kept, sorted(want))
                    self.check_published()
                    self.assertEqual(self.listed(self.inbox), [])
                    passed += 1
            return passed == 2

        def stop_and_drop(after, second):
            self.empty()
            shutil.copytree(first, self.inbox / name)
            self.assertEqual(self.pass_that_stops(after), signal.SIGKILL)
            shutil.copytree(second, self.inbox / name, dirs_exist_ok=True)

        for second in drops:
            for after in ("1", "3"):  # In the middle, and after the last track.
                with self.subTest(second=second.name, after=after):
                    stop_and_drop(after, second)
                    check(second)

        step, more = 1, True
        while more:
            more = False
            with self.subTest("stopped again", step=step):
                stop_and_drop("3", drops[0])
                killed = self.killed_before_change(step)
                more = check(drops[0]) and killed
            step += 9  # Other tests stop at every step.

    def test_each_library_entry_leads_to_its_own_recording(self):
        new, other = self.two_tracks(), self.two_tracks("Other", sample=4)
        own = {title: [title] for title in ("Echo 1", "Echo 2")}
        album = self.ready / "Alice" / "Album"
        for there, whole in (
            ("nothing", ""),
            ("cover", ""),
            ("a file with the artist's name", ""),
            ("files", ""),
            ("entries", ""),
            ("files and entries", ""),
            ("files and entries", "1"),
        ):
            for after in ("never", "0", "1", "2"):
                self.empty()
                os.environ["WHOLE_PATHS"] = whole
                want = dict(own)
                if there == "cover":
                    self.put({album / "cover.jpg": b"mine"})
                elif there.startswith("a file"):
                    self.put({self.ready / "Alice": b"mine"})
                elif there != "nothing":  # The same file names, with other audio.
                    shutil.copytree(other, self.inbox / "Album")
                    self.run_pass(settle_seconds=0)
                    want |= {"Other 1": ["Other 1"], "Other 2": ["Other 2"]}
                if there == "files":
                    self.library.unlink()
                    want = own
                elif there == "entries":
                    shutil.rmtree(self.ready / "Alice")
                    want |= {"Other 1": [False], "Other 2": [False]}
                kept = {p: p.read_bytes() for p in self.ready.rglob("*") if p.is_file()}
                shutil.copytree(new, self.inbox / "Album")
                with self.subTest(there=there, whole_paths=bool(whole), after=after):
                    self.pass_that_stops(after)
                    self.assertLessEqual(self.entries().items(), want.items())
                    for _ in range(2):
                        self.run_pass(settle_seconds=0)
                        self.assertEqual(self.entries(), want)
                        self.assertIn(["Echo 1", "Echo 2"], self.published())
                    self.assertEqual({p: p.read_bytes() for p in kept}, kept)
                    for path in self.ready.rglob("nntune-manifest.json"):
                        manifest = json.loads(path.read_text())
                        self.assertEqual(manifest["album_dir"], str(path.parent))

    def test_an_album_that_fails_validation_never_reaches_ready_or_the_library(self):
        os.environ["MATCH"] = "1"
        self.flac(self.inbox / "Album" / "1.flac", 1, "TITLE=No track number")
        self.run_pass(settle_seconds=0)
        (album,) = self.review.iterdir()
        self.assertEqual(set(self.files(album)), {"1.flac"})
        reason = (album / ".nntune-reason.txt").read_text()
        self.assertIn("NNTune validation failed", reason)
        self.assertEqual((self.files(self.ready), self.entries()), ({}, {}))

    def drop_repeated(self, dropped, placed, samples=()):
        """Drop tracks and say which tags beets gives them.

        Each has other audio, unless `samples` says which audio each has.
        """
        self.empty()
        for number, tags in enumerate(dropped, 1):
            sample = samples[number - 1] if samples else number
            tags = [f"{name}={value}" for name, value in tags.items()]
            self.flac(self.inbox / "Album" / f"{number}.flac", sample, *tags)
        os.environ.update(MATCH="1", PLACES=json.dumps(placed))
        return self.files(self.inbox / "Album")

    def place(self, disc=None, track=None, title="Echo", recording=None):
        names = ("DISCNUMBER", "TRACKNUMBER", "TITLE", "MUSICBRAINZ_TRACKID")
        ids = {n: f"12345678-cccc-4444-8888-12345678901{n}" for n in (1, 2)}
        values = (disc, track, title, ids.get(recording))
        return {name: str(value) for name, value in zip(names, values) if value}

    def test_repeated_titles_that_can_have_swapped_places_go_to_review(self):
        place = self.place
        right = [place(1, 1), place(2, 1)]
        ids = [place(1, 1, recording=1), place(2, 1, recording=2)]
        untitled = [place(title="Untitled"), place(title="Untitled")]
        for name, dropped, placed in (
            ("both discs swapped", right, right[::-1]),
            ("no disc", [place(track=1)] * 2, right),
            ("no position", [place()] * 2, right),
            ("a position that is no number", [place(track="A1")] * 2, right),
            ("no title or position", [{}, {}], right),
            (
                "only the dropped titles repeat",
                untitled,
                [place(1, 1, "A"), place(1, 2, "B")],
            ),
            ("tracks swapped", [place(1, 1), place(1, 2)], [place(1, 2), place(1, 1)]),
            (
                "recordings swapped",
                ids,
                [place(1, 1, recording=2), place(2, 1, recording=1)],
            ),
            ("one of three", [*right, place(track=1)], [*right, place(3, 1)]),
            ("other case", right, [place(2, 1, "ECHO"), place(1, 1)]),
        ):
            files = self.drop_repeated(dropped, placed)
            with self.subTest(name):
                for _ in range(2):
                    self.run_pass(settle_seconds=0)
                    (album,) = self.listed(self.review)
                    self.assertEqual(self.files(album), files)
                    reason = (album / ".nntune-reason.txt").read_text()
                    self.assertIn("repeated titles", reason)
                    self.assertIn(f'"{placed[0]["TITLE"]}" as disc', reason)
                    self.assertEqual((self.published(), self.entries()), ([], {}))
                    self.assertEqual(self.listed(self.inbox), [])

    def test_repeated_titles_with_a_sure_place_are_published(self):
        place = self.place
        right = [place(1, 1), place(2, 1)]
        ids = [place(1, 1, recording=1), place(2, 1, recording=2)]
        for name, dropped, placed in (
            ("whole positions", right, right),
            (
                "one disc without its number",
                [place(track=1), place(track=2)],
                [place(1, 1), place(1, 2)],
            ),
            (
                "another track number on each disc",
                [place(track=1), place(track=1, title="B"), place(track=2)],
                [place(1, 1), place(2, 1, "B"), place(2, 2)],
            ),
            ("only recordings", [place(recording=1), place(recording=2)], ids),
            (
                "titles that do not repeat",
                [{}, {}],
                [place(1, 1, "A"), place(1, 2, "B")],
            ),
        ):
            files = self.drop_repeated(dropped, placed)
            with self.subTest(name):
                self.run_pass(settle_seconds=0)
                self.assertEqual(self.listed(self.review), [])
                self.assertEqual(len(self.published()), 1)
                self.assertEqual(self.originals(), [files])

    def test_a_title_can_be_at_the_same_place_on_two_albums(self):
        ids = [f"12345678-aaaa-4444-8888-12345678901{n}" for n in (1, 2)]
        tags = [{**self.place(1, 1), "MUSICBRAINZ_ALBUMID": id} for id in ids]
        self.drop_repeated(tags, [])
        albums = watch.placed_tracks(self.inbox / "Album")
        self.assertEqual(len(albums), 2)
        self.assertEqual(watch.unsure_titles(albums, albums), "")

    def test_tracks_with_the_same_audio_can_trade_places(self):
        self.drop_repeated([self.place()], [])
        shutil.copy2(self.inbox / "Album" / "1.flac", self.inbox / "Album" / "2.flac")
        os.environ["PLACES"] = json.dumps([self.place(1, 1), self.place(2, 1)])
        self.run_pass(settle_seconds=0)
        self.assertEqual(self.published(), [["Echo", "Echo"]])

    def test_a_copy_of_the_same_audio_confirms_only_one_place(self):
        place = self.place
        a1, a2, b1, b2 = place(1, 1), place(1, 2), place(2, 1), place(2, 2)
        for name, dropped, placed, published in (
            ("whole positions", [a1, a2, b1, b2], [a2, a1, b1, b2], True),
            # The first copy of each audio fits both its places, and the second only one.
            (
                "one way to match the copies",
                [place(track=1), a1, place(track=2), b2],
                [a1, b1, b2, a2],
                True,
            ),
            (
                "exchanged, with two discs missing",
                [place(track=1), a2, b1, place(track=2)],
                [a1, b1, a2, b2],
                False,
            ),
            (
                "exchanged, with two track numbers missing",
                [place(1), b1, a2, place(2)],
                [a1, a2, b1, b2],
                False,
            ),
            (
                "two copies without a position",
                [place(track=1), place(), place(track=2), place()],
                [a1, b1, a2, b2],
                False,
            ),
        ):
            files = self.drop_repeated(dropped, placed, samples=(1, 1, 2, 2))
            with self.subTest(name):
                self.run_pass(settle_seconds=0)
                if published:
                    self.assertEqual(self.published(), [["Echo"] * 4])
                    self.assertEqual(self.originals(), [files])
                    continue
                self.assertEqual((self.published(), self.entries()), ([], {}))
                (album,) = self.listed(self.review)
                self.assertEqual(self.files(album), files)
                reason = (album / ".nntune-reason.txt").read_text()
                self.assertIn("repeated titles", reason)

    def test_a_kill_at_any_step_never_publishes_swapped_titles(self):
        right = [self.place(1, 1), self.place(2, 1)]
        step, killed = 1, True
        while killed:
            files = self.drop_repeated(right, right[::-1])
            killed = self.killed_before_change(step)
            with self.subTest(step=step):
                self.assertEqual(self.published(), [])
                self.run_pass(settle_seconds=0)
                self.assertEqual((self.published(), self.entries()), ([], {}))
                (album,) = self.listed(self.review)
                self.assertEqual(self.files(album), files)
                self.assertEqual(self.listed(self.inbox), [])
            step += 1

    def test_entries_that_a_stop_left_for_files_in_the_inbox_are_replaced(self):
        shutil.copytree(self.two_tracks(), self.inbox / "Album")
        stopped = {**os.environ, "STOP_AFTER": "0", "STOP": "fail"}
        subprocess.run(
            ["beet", "import", self.inbox / "Album"], env=stopped, capture_output=True
        )
        self.assertEqual(len(self.entries()), 2)
        self.run_pass(settle_seconds=0)
        self.assertEqual(self.entries(), {"Echo 1": ["Echo 1"], "Echo 2": ["Echo 2"]})

    def pass_with_backup_error(self, statement):
        connect = sqlite3.connect
        copies = []

        def prepare_copy(path, *args, **kwargs):
            db = connect(path, *args, **kwargs)
            if Path(path).name == "library.db":
                copies.append(Path(path))
                db.execute(statement)
            return db

        with mock.patch.object(sqlite3, "connect", prepare_copy):
            said = self.run_pass()
        (copy,) = copies
        self.assertFalse(copy.exists())
        return said

    def test_an_album_waits_when_the_library_backup_runs_out_of_space(self):
        source = self.two_tracks()
        shutil.copytree(source, self.inbox / "Album")
        said = self.pass_with_backup_error("PRAGMA max_page_count = 1")
        self.assertIn("[WAIT]", said)
        self.assertEqual(self.status, 1)
        (queued,) = self.inbox.glob("*/1.flac")
        self.assertEqual(self.files(queued.parent), self.files(source))
        self.assertEqual(list(self.review.iterdir()), [])
        self.assertEqual(self.files(self.ready), {})
        self.assertEqual(self.published(), [])
        self.assertEqual(self.entries(), {})

        for _ in range(2):
            self.run_pass()
            self.assertEqual(self.status, 0)
            self.assertEqual(self.published(), [["Echo 1", "Echo 2"]])
            self.check_published()
            self.assertEqual(self.originals(), [self.files(source)])
            self.assertEqual(self.listed(self.inbox), [])
            self.assertEqual(list(self.review.iterdir()), [])

    def test_other_library_backup_errors_go_to_review(self):
        source = self.two_tracks()
        shutil.copytree(source, self.inbox / "Album")
        said = self.pass_with_backup_error("BEGIN IMMEDIATE")
        self.assertNotIn("[WAIT]", said)
        (album,) = self.review.iterdir()
        self.assertEqual(self.files(album), self.files(source))
        reason = (album / ".nntune-reason.txt").read_text()
        self.assertIn("destination database is in use", reason)

    def test_a_library_that_cannot_be_kept_right_stops_the_import_first(self):
        source = self.two_tracks()
        whole = {path.name: path.read_bytes() for path in source.iterdir()}
        for settings, table, reason in (
            ("import:\n    duplicate_action: remove", "", "duplicate_action: remove"),
            ("", "CREATE TABLE genres (id)", "this version of beets"),
            ("", "not a library", "did not open its library"),
            ("", "read-only", "readonly database"),
        ):
            if table == "read-only" and not os.getuid():
                continue  # root can write to it.
            self.empty()
            os.environ["SETTINGS"] = settings
            if table.startswith("CREATE"):
                with contextlib.closing(sqlite3.connect(self.library)) as library:
                    library.execute(table)
            elif table == "read-only":
                subprocess.run(["beet", "config"], capture_output=True, check=True)
                self.library.chmod(0o444)
            elif table:
                self.library.write_text(table * 99)
            shutil.copytree(source, self.inbox / "Album")
            with self.subTest(reason=reason):
                self.run_pass(settle_seconds=0)
                (album,) = self.review.iterdir()
                self.assertEqual(self.files(album), whole)
                self.assertIn(reason, (album / ".nntune-reason.txt").read_text())
                self.assertEqual(self.listed(self.ready), [])

    def test_loose_files_that_share_a_name_are_all_kept(self):
        (self.inbox / "Echo-1").write_text("a file where a folder could go")
        for content in (b"one", b"two", b"three"):
            (self.inbox / "Echo.flac").write_bytes(content)
            self.run_pass(settle_seconds=60)
        self.run_pass(settle_seconds=0)
        self.assertEqual(self.audio(), [b"one", b"three", b"two"])
        self.assertEqual(len(list(self.review.iterdir())), 3)

    def test_beets_still_skips_a_folder_name_that_it_imported_before(self):
        os.environ["HISTORY"] = str(self.data.parent / "history")
        first, second = self.two_tracks(), self.two_tracks("Other", sample=4)
        for source, name in ((first, "Album"), (second, "Album"), (second, "New")):
            shutil.copytree(source, self.inbox / name)
            self.run_pass(settle_seconds=0)
        self.assertEqual(
            self.published(), [["Echo 1", "Echo 2"], ["Other 1", "Other 2"]]
        )
        self.assertEqual([path.name for path in self.review.iterdir()], ["Album"])
        whole = {path.name: path.read_bytes() for path in second.iterdir()}
        self.assertEqual(self.files(self.review / "Album"), whole)

    def test_a_folder_that_a_link_leads_to_is_never_changed(self):
        source, outside = self.two_tracks(), self.data / "outside"

        def state():
            return {
                path: (path.lstat().st_ino, path.lstat().st_mtime_ns, data)
                for path in [outside, *outside.rglob("*")]
                for data in [path.read_bytes() if path.is_file() else b""]
            }

        for match, separate, disc in (
            ("1", True, False),
            ("1", False, False),
            ("1", True, True),
            ("", True, False),
            ("", False, False),
        ):
            os.environ["MATCH"], self.separate_mounts = match, separate
            step, killed = 1, True
            while killed:
                self.empty()
                shutil.copytree(source, outside)
                self.put({outside / "rip.log": b"log"})
                files, link = self.files(outside), self.inbox / "Album"
                if disc:
                    shutil.copytree(source, link)
                    (link / "CD2").symlink_to("../../outside")
                else:
                    link.symlink_to("../outside")
                before = state()
                killed = self.killed_before_change(step)
                stopped = state()
                with self.subTest(match=match, separate=separate, disc=disc, step=step):
                    self.assertEqual(stopped, before)
                    for _ in range(2):
                        self.run_pass()
                        self.assertEqual(state(), before)
                        published = [["Echo 1", "Echo 2"]] if match else []
                        self.assertEqual(self.published(), published)
                        self.assertEqual(self.listed(self.inbox), [])
                        review = [self.files(p) for p in self.listed(self.review)]
                        if disc:  # The stand-in for beets skips it.
                            files = {
                                f"CD2/{p.name}": before[p][2]
                                for p in before
                                if p.suffix
                            }
                        self.assertEqual(review, [] if match and not disc else [files])
                        (original,) = self.set_aside()
                        link = original / "CD2" if disc else original
                        self.assertTrue(link.is_symlink() and link.samefile(outside))
                step += 5

    def test_an_album_is_checked_whatever_its_name_is(self):
        """Only an album that the watcher set aside is no longer checked."""
        os.environ["MATCH"] = ""
        for self.separate_mounts in (True, False):
            self.empty()
            self.put({self.ready / "Album" / "1.flac": b"first"})
            self.run_pass()
            aside = {path: self.files(path) for path in self.set_aside()}
            self.assertEqual(len(aside), self.separate_mounts)
            names = [".nntune-originals", ".nntune-original-", *self.names]
            names += [path.name for path in aside]
            folders = [f"Mix{name}" for name in names]
            folders += [f"Mix/{name}" for name in names]
            folders += [f"Mix/{name}/CD1" for name in names]
            folders += names[: -len(aside)] if aside else names
            bad = {
                self.ready / folder / track: f"{folder}/{track}".encode()
                for folder in folders
                for track in ("1.flac", "1.nntune-originals.flac")
            }
            self.put(bad)
            for _ in range(2):
                self.run_pass()
                with self.subTest(separate_mounts=self.separate_mounts):
                    self.assertEqual([path for path in bad if path.exists()], [])
                    review = self.files(self.review).values()
                    self.assertCountEqual(review, [b"first", *bad.values()])
                    now = {path: self.files(path) for path in aside}
                    self.assertEqual(now, aside)

    def test_an_album_is_checked_before_it_is_published_whatever_its_name_is(self):
        os.environ["MATCH"] = "1"
        for name in (".nntune-originals", ".nntune-original-abcd1234-Album"):
            for album, track in ((f"Mix{name}", "1.flac"), ("Mix", f"1{name}.flac")):
                self.empty()
                self.flac(self.inbox / album / track, 1, "TITLE=No track number")
                with self.subTest(album=album, track=track):
                    self.run_pass()
                    self.assertEqual(self.listed(self.ready), [])
                    (review,) = self.listed(self.review)
                    self.assertEqual(list(self.files(review)), [track])
                    self.assertEqual(self.entries(), {})

    def through(self, folder):
        """The tracks that someone who opens the folder finds in it, also behind links."""
        found = {}
        for path, folders, names in os.walk(folder, followlinks=True):
            for loop in [name for name in folders if name == "Loop"]:
                self.assertTrue(Path(path, loop).samefile(folder))
                folders.remove(loop)
            for track in (Path(path, name) for name in names):
                if track.suffix == ".flac":
                    found[str(track.relative_to(folder))] = track.read_bytes()
        return found

    def test_each_link_leads_to_the_same_file_after_its_album_moved(self):
        tracks = {}
        for number, name in enumerate(
            ("one", "disc", "loose", "album", "own", "wrong")
        ):
            path = self.data.parent / "tracks" / f"{name}.flac"
            self.flac(path, number, "TRACKNUMBER=1", f"TITLE={name}")
            tracks[name] = path.read_bytes()
        outside = self.data / ".outside"
        there = {
            outside / "1.flac": tracks["one"],
            outside / "Disc" / "2.flac": tracks["disc"],
            outside / "Loose.flac": tracks["loose"],
            outside / "Linked" / "4.flac": tracks["album"],
        }
        # The same text leads here from a folder that is one level further up or down.
        names = [path.relative_to(outside) for path in there]
        for place in (self.data.parent, self.inbox, self.ready, self.review):
            for name in names:
                there[place / ".outside" / name] = tracks["wrong"]
                there[place / ".outside" / name.with_name("nntune-manifest.json")] = b""
        want = {
            "1.flac": tracks["one"],
            "CD2/1.flac": tracks["one"],
            "Disc/2.flac": tracks["disc"],
            "5.flac": tracks["own"],
            "6.flac": tracks["own"],
            "CD2/7.flac": tracks["own"],
            "8.flac": tracks["one"],
            "9.flac": tracks["album"],
        }
        loose = [{"Loose.flac": tracks["loose"]}, {"4.flac": tracks["album"]}]

        def drop(album, whole):
            self.put({album / "5.flac": tracks["own"]})
            (album / "CD2").mkdir()
            links = {
                album / "1.flac": outside / "1.flac",
                album / "CD2" / "1.flac": outside / "1.flac",
                album / "Disc": outside / "Disc",
                album / "6.flac": album / "5.flac",
                album / "CD2" / "7.flac": album / "5.flac",
                album / "9.flac": album / "Disc" / ".." / "Linked" / "4.flac",
                album / "Loop": album,
                album / "CD2" / "Loop": album,
                self.inbox / "Loose.flac": outside / "Loose.flac",
                self.inbox / "Linked": outside / "Linked",
            }
            for link, target in links.items():
                if not whole:  # Go up to the data folder, and down again by name.
                    up = os.path.relpath(self.data, link.parent)
                    target = Path(up, target.relative_to(self.data))
                link.symlink_to(target)
            up = os.path.relpath(self.data, album)
            (album / "8.flac").symlink_to(Path("CD2", "..", up, ".outside", "1.flac"))

        for album, matches in (
            (self.inbox / "Album", ("1", "")),
            (self.ready / "Alice" / "Album", ("",)),
        ):
            for match, whole, self.separate_mounts in itertools.product(
                matches, (True, False), (True, False)
            ):
                os.environ["MATCH"] = match
                step, killed = 1, True
                while killed:
                    self.empty()
                    self.put(there)
                    drop(album, whole)
                    killed = self.killed_before_change(step)
                    second = not os.path.lexists(album)
                    if second:  # From now on, the old name leads to another album.
                        self.put({album / "5.flac": tracks["wrong"]})
                    with self.subTest(
                        album=album.parent.name,
                        match=match,
                        whole=whole,
                        separate_mounts=self.separate_mounts,
                        step=step,
                    ):
                        for _ in range(2):
                            self.run_pass()
                            aside = [self.through(p) for p in self.set_aside()]
                            for drops in (want, *loose):
                                self.assertEqual(aside.count(drops), 1)
                            self.assertLessEqual(len(aside), 3 + second)
                            review = [self.through(p) for p in self.review.iterdir()]
                            if not match:
                                for drops in (want, *loose):
                                    self.assertEqual(review.count(drops), 1)
                            now = {path: path.read_bytes() for path in there}
                            self.assertEqual(now, there)
                    step += 97

    def modes(self):
        """The permissions of everything, by the number that it keeps when it moves."""
        found = (path.lstat() for path in self.data.rglob("*") if not path.is_symlink())
        return {entry.st_ino: oct(stat.S_IMODE(entry.st_mode)) for entry in found}

    def test_a_link_in_a_read_only_album_keeps_its_file(self):
        self.changes = self.changes | {"os.chmod"}
        source, outside = self.two_tracks(), self.data / "outside"

        def drop(album, mode):
            shutil.copytree(source, album)
            (album / "Extras").mkdir()
            self.put({album / "Scans" / "1.png": b"scan"})
            (album / "1.flac").rename(album / "Extras" / "one")
            (album / "1.flac").symlink_to(album / "Extras" / "one")
            (album / "Extras" / "two").symlink_to(album / "2.flac")
            if album.parent != self.inbox:  # A track that is there twice is not valid.
                shutil.copy2(album / "1.flac", album / "3.flac")
            self.put({outside / "1.flac": b"other"})
            for path, bits in (
                (outside / "1.flac", 0o440),
                (outside, 0o550),
                (album / "2.flac", 0o444),
                (album / "Scans", 0o555),
                (album / "Extras", 0o2510),
                (album, mode),
            ):
                path.chmod(bits)

        # Without root, a folder must be writable to go to review, but not what is in it.
        for album, match, mode in (
            (self.inbox / "Album", "1", 0o555),
            (self.inbox / "Album", "", 0o755),
            (self.ready / "Alice" / "Album", "", 0o755),
        ):
            os.environ["MATCH"] = match
            for self.separate_mounts in (True, False):
                step, again, killed = 1, 0, True
                while killed:
                    self.empty()
                    drop(album, mode)
                    modes, files = self.modes(), self.files(album)
                    killed = self.killed_before_change(step)
                    changed = modes.items() - self.modes().items()
                    if again:
                        self.killed_before_change(again)
                    with self.subTest(
                        album=album.parent.name,
                        match=match,
                        separate_mounts=self.separate_mounts,
                        step=step,
                        again=again,
                    ):
                        for _ in range(2):
                            self.run_pass()
                            self.assertEqual(
                                modes.items() - self.modes().items(), set()
                            )
                            (original,) = self.set_aside()
                            self.assertEqual(self.files(original), files)
                            for link, track in (
                                ("1.flac", "Extras/one"),
                                ("Extras/two", "2.flac"),
                            ):
                                link, track = original / link, original / track
                                self.assertTrue(link.is_symlink())
                                self.assertTrue(link.samefile(track))
                            self.assertEqual(self.files(outside), {"1.flac": b"other"})
                            review = [self.files(p) for p in self.listed(self.review)]
                            if match:
                                self.check_published()
                                self.assertEqual(
                                    self.published(), [["Echo 1", "Echo 2"]]
                                )
                            self.assertEqual(review, [] if match else [files])
                    for path in self.data.rglob("*/"):
                        path.chmod(0o755)
                    # After a stop inside the repair, stop at each step of the next one too.
                    more = changed and self.separate_mounts and again < 16
                    again = again + 1 if more else 0
                    if not again:  # The repair of the links comes first.
                        step += 1 if step < 25 else 9

    def test_the_copies_of_an_import_that_waits_are_no_albums(self):
        """After a stop, a program can still write to the album. Then the import waits."""
        source = self.two_tracks()
        for match in ("1", ""):  # Without a match, the album is not valid either.
            os.environ["MATCH"] = match
            step, waits = 1, True
            while waits:
                self.empty()
                shutil.copytree(source, self.inbox / "Album")
                if not match:
                    (self.inbox / "Album" / "1.flac").unlink()
                files = self.files(self.inbox / "Album")
                self.assertTrue(self.killed_before_change(step))
                for track in self.inbox.glob(".nntune-import-*-album/2.flac"):
                    os.utime(track)
                    with self.subTest(match=match, step=step):
                        self.run_pass()
                        waits = track.exists()  # Until beets is done with it.
                        if waits:
                            self.assertEqual(self.listed(self.review), [])
                            self.assertEqual(self.published(), [])
                            os.utime(track, (1, 1))
                        self.run_pass()
                        self.check_published()
                        review = [self.files(p) for p in self.listed(self.review)]
                        self.assertEqual(review, [] if match else [files])
                        self.assertEqual(self.originals(), [files])
                step += 1

    def as_root(self, *command):
        """Give a file what the watcher cannot give it. Without sudo, skip the test."""
        sudo = shutil.which("sudo")
        if not os.getuid() or not sudo:
            self.skipTest("needs a normal user with sudo")
        if subprocess.run([sudo, "-n", *command], stderr=subprocess.DEVNULL).returncode:
            self.skipTest("sudo asks for a password")

    def drop_with_link(self, album):
        """Drop an album with a link in a read-only setgid folder. Return the folder."""
        shutil.copytree(self.data.parent / "Echo", album)
        extras = album / "Extras"
        extras.mkdir()
        (extras / "two").symlink_to(album / "2.flac")
        if album.parent != self.inbox:  # A track that is there twice is not valid.
            shutil.copy2(album / "1.flac", album / "3.flac")
        extras.chmod(0o2555)
        return extras

    def own_everything(self):
        self.as_root("chown", "-hR", f"{os.getuid()}:{os.getgid()}", self.data)
        for path in self.data.rglob("*/"):
            path.chmod(0o755)

    def test_an_album_waits_if_a_folder_in_it_would_lose_permissions(self):
        """Linux removes the setgid bit if the watcher is not in the group of the folder."""
        self.changes = self.changes | {"os.chmod"}
        self.two_tracks()
        later = self.two_tracks("Next", 3)
        # What makes the album wait, what lets it go on, and the permissions after that.
        me = f"{os.getuid()}:{os.getgid()}"
        cases = {
            "own group": ((), (), 0o2555),
            "other group": (("chgrp", "0"), ("chmod", "2755"), 0o2755),
            "other owner": (("chown", "0:0"), ("chown", me), 0o2555),
            "other owner, sticky": (("chmod", "3777"), ("chmod", "2777"), 0o2777),
        }
        places = (
            (self.inbox / "Album", "1"),
            (self.inbox / "Album", ""),
            (self.ready / "Alice" / "Album", ""),
        )
        for (case, (change, allow, after)), (
            album,
            match,
        ), self.separate_mounts in itertools.product(
            cases.items(), places, (True, False)
        ):
            if "owner" in case and not self.separate_mounts:
                continue
            os.environ["MATCH"] = match
            # Without links, an album goes to review itself if the folders are on one mount.
            whole = [self.files(later)] if match or self.separate_mounts else []
            step, killed = 1, True
            while killed:
                self.empty()
                extras = self.drop_with_link(album)
                if "sticky" in case:
                    self.as_root("chown", "-h", "0:0", extras, extras / "two")
                if change:
                    self.as_root(*change, extras)
                shutil.copytree(later, self.inbox / "Later")
                modes, files = self.modes(), self.files(album)
                text, number = os.readlink(extras / "two"), album.stat().st_ino
                killed = self.killed_before_change(step)
                with self.subTest(
                    case=case,
                    album=album.parent.name,
                    match=match,
                    separate_mounts=self.separate_mounts,
                    step=step,
                ):
                    for _ in range(2):
                        said = self.run_pass()
                        self.assertEqual(modes.items() - self.modes().items(), set())
                        review = [self.files(p) for p in self.listed(self.review)]
                        if match:
                            self.check_published()
                        if not change:
                            self.assertNotIn("[WAIT]", said)
                            continue
                        # It is as it was dropped, and the other album did not wait for it.
                        self.assertIn(f"[WAIT] {album}", said)
                        self.assertIn(str(extras), said)
                        self.assertEqual(album.stat().st_ino, number)
                        self.assertEqual(self.files(album), files)
                        self.assertEqual(os.readlink(extras / "two"), text)
                        self.assertEqual(self.originals(), whole)
                        want = [["Next 1", "Next 2"]] if match else []
                        self.assertEqual(self.published(), want)
                        self.assertEqual(review, [] if match else [self.files(later)])
                    if change:
                        self.as_root(*allow, extras)
                        modes[extras.stat().st_ino] = oct(after)
                        self.assertNotIn("[WAIT]", self.run_pass())
                    self.assertEqual(modes.items() - self.modes().items(), set())
                    original = self.set_aside()[0]
                    self.assertEqual(self.files(original), files)
                    link = original / "Extras" / "two"
                    self.assertTrue(link.is_symlink())
                    self.assertTrue(link.samefile(original / "2.flac"))
                    self.assertFalse(os.path.lexists(album))
                    review = [self.files(p) for p in self.listed(self.review)]
                    want = [["Echo 1", "Echo 2"], ["Next 1", "Next 2"]] if match else []
                    self.assertEqual(self.published(), want)
                    self.assertCountEqual(
                        review, [] if match else [files, self.files(later)]
                    )
                self.own_everything()
                if case != "other group":
                    break  # Other tests stop at every step.
                step += 1 if step < 4 else 31

    def test_a_stopped_repair_waits_until_it_can_give_the_permissions_back(self):
        """The watcher can start again without the group that it had before."""
        self.changes = self.changes | {"os.chmod"}
        later = self.two_tracks("Next", 3)
        self.two_tracks()
        for album in (self.inbox / "Album", self.ready / "Alice" / "Album"):
            step, stops = 1, 0
            while stops < 2:
                self.empty()
                extras = self.drop_with_link(album)
                number, files = extras.stat().st_ino, self.files(album)
                self.assertTrue(self.killed_before_change(step))
                if self.modes()[number] == oct(0o2755):  # It stopped inside the repair.
                    stops += 1
                    (extras,) = self.data.rglob("Extras")
                    self.as_root("chgrp", "0", extras)
                    shutil.copytree(later, album)  # The old text leads to this one now.
                    with self.subTest(album=album.parent.name, step=step):
                        for _ in range(2):
                            self.assertIn("[WAIT]", self.run_pass())
                            self.assertEqual(self.modes()[number], oct(0o2755))
                            self.assertEqual(self.published(), [["Next 1", "Next 2"]])
                        self.as_root("chgrp", str(os.getgid()), extras)
                        self.assertNotIn("[WAIT]", self.run_pass())
                        self.assertEqual(self.modes()[number], oct(0o2555))
                        aside = self.set_aside()
                        (original,) = (p for p in aside if (p / "Extras").exists())
                        self.assertEqual(self.files(original), files)
                        link = original / "Extras" / "two"
                        self.assertTrue(link.samefile(original / "2.flac"))
                self.own_everything()
                step += 1

    def folder_with(self, number):
        """Where the folder with this number is now."""
        (folder,) = (p for p in self.data.rglob("*/") if p.stat().st_ino == number)
        return folder

    def unlock(self):
        for path in self.data.rglob("*/"):
            path.chmod(0o755)

    def own_work(self):
        """What the watcher made for its own work, by kind and place."""
        found = self.data.glob("*/.nntune-*")
        return sorted(str(p.relative_to(self.data))[:-8] for p in found)

    def check_waits(self, album, number, files, modes, said):
        """The album is as it was dropped, and the log says where it is and what to change."""
        now = self.folder_with(number)
        self.assertEqual(self.files(now), files)
        self.assertEqual(modes.items() - self.modes().items(), set())
        (line,) = (text for text in said.splitlines() if "[WAIT]" in text)
        self.assertTrue(line.startswith(f"[WAIT] {now} waits. "), line)
        self.assertIn(f"cannot move {album} to review", line)
        return now, line

    @not_as_root
    def test_a_read_only_album_waits_and_later_albums_go_on(self):
        """Without root, Linux does not move a read-only folder to another parent."""
        no_match = {"MATCH": ""}
        fails = {"MATCH": "1", "STOP": "fail", "STOP_AFTER": "0"}
        for (album, locked, beets), self.separate_mounts in itertools.product(
            (
                (self.inbox / "Album", ".", no_match),
                (self.inbox / "Album", ".", fails),
                (self.ready / "Alice" / "Album", ".", no_match),
                (self.ready / "Alice" / "Album", "..", no_match),
            ),
            (True, False),
        ):
            self.unlock()
            self.empty()
            os.environ.update(beets)
            # Discs that are writable make no difference. In ready/, each is an album.
            discs = ("1/", "2/") if album.parent == self.inbox else ("1", "2")
            files = {f"{disc}Echo.flac": disc.encode() for disc in discs}
            self.put({album / name: files[name] for name in files})
            (album / locked).chmod(0o555)
            modes, number = self.modes(), album.stat().st_ino
            lock = (album / locked).stat().st_ino
            said, work = [], []
            with self.subTest(
                album=album.parent.name,
                locked=locked,
                beets=beets,
                separate_mounts=self.separate_mounts,
            ):
                for later in ("B", "C", ""):
                    if later:  # It sorts after the album that waits.
                        self.put(
                            {album.parents[locked == ".."] / later / "1.flac": b"x"}
                        )
                    said.append(self.run_pass())
                    work.append(self.own_work())
                    _, line = self.check_waits("Album", number, files, modes, said[-1])
                    self.assertIn(f"{self.folder_with(lock)} is read-only", line)
                    for name in filter(None, ("B", later)):
                        self.assertEqual(
                            self.files(self.review / name), {"1.flac": b"x"}
                        )
                self.folder_with(lock).chmod(0o755)
                said.append(self.run_pass())
                self.assertNotIn("[WAIT]", said[-1])
                self.assertEqual(self.files(self.review / "Album"), files)
                self.assertEqual(self.run_pass(), "")
                self.assertEqual(len(self.found()), 4)
                self.assertEqual(self.listed(self.inbox), [])
                self.assertEqual(len(self.listed(self.review)), 3)
                imports = 1 if album.parent == self.inbox else 0
                self.assertEqual("".join(said).count("Processing Album"), imports)
        # Any other folder that is read-only still stops the pass with an error.
        self.empty()
        self.put({self.inbox / "Album" / "1.flac": b"one"})
        self.review.chmod(0o555)
        with self.assertRaises(PermissionError):
            self.run_pass()
        self.unlock()

    @not_as_root
    def test_a_wait_is_one_line_and_review_gets_the_whole_reason(self):
        for self.separate_mounts in (True, False):
            self.unlock()
            self.empty()
            self.library.write_text("not a library" * 99)
            album, files = self.inbox / "Album", {"1.flac": b"one"}
            self.put({album / "1.flac": b"one"})
            album.chmod(0o555)
            number, modes, said = album.stat().st_ino, self.modes(), []
            with self.subTest(separate_mounts=self.separate_mounts):
                for later in ("Later", "", ""):
                    if later:
                        self.put({self.inbox / later / "1.flac": b"x"})
                    said.append(self.run_pass())
                    self.assertEqual(self.status, 1)
                    now, line = self.check_waits(
                        "Album", number, files, modes, said[-1]
                    )
                    self.assertIn(f"{now} is read-only", line)
                    self.assertTrue(
                        line.endswith("Error: file is not a database)"), line
                    )
                    self.assertEqual(
                        self.files(self.review / "Later"), {"1.flac": b"x"}
                    )
                self.assertEqual(said[1:], [f"{line}\n"] * 2)
                now.chmod(0o755)
                said.append(self.run_pass())
                self.assertEqual(self.status, 0)
                self.assertEqual("".join(said).count("Processing Album"), 1)
                self.assertEqual(self.files(self.review / "Album"), files)
                reason = (self.review / "Album" / ".nntune-reason.txt").read_text()
                self.assertIn("did not open its library: Traceback", reason)
                self.assertIn("file is not a database", reason)
                self.assertEqual((self.run_pass(), self.status), ("", 0))
                self.assertEqual(len(self.listed(self.review)), 2)

    # Look at every nth step, because each one takes several passes.
    every = 17

    @not_as_root
    def test_a_stop_never_loses_or_repeats_a_read_only_album(self):
        history = self.data.parent / "history"
        source, later = self.two_tracks(), self.two_tracks("Next", 3)
        files, alice = self.files(source), self.ready / "Alice" / "Album"
        # With the history, beets skips an album if the stop comes just after its import.
        match = {"MATCH": "1", "STOP": "", "HISTORY": str(history)}
        fails = {**match, "STOP": "fail", "STOP_AFTER": "0", "HISTORY": ""}
        no_match = {**fails, "MATCH": ""}
        for (album, beets, before), at, self.separate_mounts in itertools.product(
            (
                (self.inbox / "Album", no_match, 0o555),
                (self.inbox / "Album", no_match, 0o755),  # Read-only after the stop.
                (self.inbox / "Album", fails, 0o555),
                (self.inbox / "Album", match, 0o555),
                (alice, no_match, 0o555),
            ),
            ("first pass", "while it waits", "once it is writable"),
            (True, False),
        ):
            os.environ.update({"STOP_AFTER": "", **beets})
            if at != "first pass" and (before == 0o755 or beets == match):
                continue  # It does not wait there.
            step, more = 1, True
            while more:
                more = False  # Only a step that passes leads to the next one.
                self.unlock()
                self.empty()
                history.unlink(missing_ok=True)
                shutil.copytree(source, album)
                if album == alice:  # Without its first track, it is not valid.
                    (album / "1.flac").unlink()
                    files = self.files(album)
                number = album.stat().st_ino
                album.chmod(before)
                modes = self.modes()
                with self.subTest(
                    album=album.parent.name,
                    beets=beets,
                    before=oct(before),
                    at=at,
                    separate_mounts=self.separate_mounts,
                    step=step,
                ):
                    if at != "first pass":
                        self.assertIn("[WAIT]", self.run_pass())
                        shutil.copytree(later, album.with_name("Next"))
                    if at == "once it is writable":
                        self.assertIn("[WAIT]", self.run_pass())
                        self.folder_with(number).chmod(0o755)
                        modes[number] = oct(0o755)
                    killed = self.killed_before_change(step)
                    moves = any(self.data.rglob(".nntune-move-*"))
                    # In this case, look at each step of the move, but of nothing else.
                    if before == 0o755 and killed and not moves:
                        step, more = step + 1, True
                        continue
                    if at == "first pass":
                        shutil.copytree(later, album.with_name("Next"))
                        self.folder_with(number).chmod(0o555)
                        modes[number] = oct(0o555)
                    work, said = [], ""
                    for _ in range(2):
                        said = self.run_pass()
                        work.append(self.own_work())
                        if "[WAIT]" in said:
                            self.check_waits("Album", number, files, modes, said)
                        if at != "first pass":
                            self.assertNotIn("Processing Album", said)
                        self.assertEqual(modes.items() - self.modes().items(), set())
                    self.assertEqual(*work)
                    if "[WAIT]" in said:
                        self.assertNotEqual(at, "once it is writable")
                        self.folder_with(number).chmod(0o755)
                        self.assertNotIn("Processing", self.run_pass())
                    self.assertEqual(self.run_pass(), "")
                    self.assertEqual(self.listed(self.inbox), [])
                    found = [self.files(p) for p in self.listed(self.review)]
                    if beets == match:
                        self.check_published()
                    done = self.published()
                    want = [files] * (["Echo 1", "Echo 2"] not in done)
                    want += [self.files(later)] * (["Next 1", "Next 2"] not in done)
                    self.assertCountEqual(found, want)
                    self.assertEqual(self.files(self.folder_with(number)), files)
                    self.assertEqual(len(self.found()), len(files) + 2)
                    more = killed
                step += 1 if before == 0o755 else self.every

    @not_as_root
    def test_a_stopped_repair_is_undone_before_a_read_only_album_waits(self):
        self.changes = self.changes | {"os.chmod"}
        self.two_tracks()
        os.environ["MATCH"] = ""
        album = self.ready / "Alice" / "Album"
        for step in itertools.count(1):
            self.unlock()
            self.empty()
            extras = self.drop_with_link(album).stat().st_ino
            number, files, modes = album.stat().st_ino, self.files(album), self.modes()
            self.assertTrue(self.killed_before_change(step))
            moved = self.folder_with(number).match(".nntune-move-*/album")
            if moved and self.modes()[extras] != modes[extras]:
                break
        self.folder_with(number).chmod(0o555)
        modes[number] = oct(0o555)
        for _ in range(2):
            self.check_waits("Album", number, files, modes, self.run_pass())
        self.folder_with(number).chmod(0o755)
        self.assertNotIn("[WAIT]", self.run_pass())
        self.assertEqual(self.modes()[extras], modes[extras])
        self.assertEqual(self.originals(), [files])
        self.assertEqual([self.files(p) for p in self.listed(self.review)], [files])

    def test_a_repair_of_tags_never_reaches_a_linked_file(self):
        outside = self.data / "outside" / "1.flac"
        # metaflac writes in place if there is room for the tags. Otherwise it makes a file.
        for padding in (4096, 0):
            for link in ("whole", "relative", "hard"):
                self.empty()
                tags = ("TITLE=Echo", "ARTIST=Alice", "ARTIST=Alice", "TRACKNUMBER=1")
                self.flac(outside, 1, *tags)
                command = ["metaflac", "--dont-use-padding", f"--add-padding={padding}"]
                subprocess.run([*command, outside], check=True)
                os.utime(outside, (1, 1))
                track = self.ready / "Album" / "1.flac"
                track.parent.mkdir()
                if link == "hard":
                    track.hardlink_to(outside)
                else:
                    text = outside if link == "whole" else "../../outside/1.flac"
                    track.symlink_to(text)
                before = (outside.read_bytes(), outside.stat().st_ino)
                with self.subTest(link=link, padding=padding):
                    for _ in range(2):
                        self.run_pass()
                    after = (outside.read_bytes(), outside.stat().st_ino)
                    self.assertEqual(after, before)
                    self.assertEqual(self.published(), [["Echo"]])
                    _, fields = flac.read_flac_metadata(track)
                    self.assertEqual(fields["ARTIST"], ["Alice"])

    def test_a_link_to_a_read_only_folder_can_be_imported(self):
        self.changes = self.changes | {"os.chmod"}
        source, outside = self.two_tracks(), self.data / "outside"
        for match, published in (("1", [["Echo 1", "Echo 2"]]), ("", [])):
            os.environ["MATCH"] = match
            step, killed = 1, True
            while killed:
                self.empty()
                shutil.copytree(source, outside)
                for path in [*outside.iterdir(), outside]:
                    path.chmod(0o555)
                (self.inbox / "Album").symlink_to("../outside")
                killed = self.killed_before_change(step)
                with self.subTest(match=match, step=step):
                    for _ in range(2):
                        self.run_pass()
                    self.assertEqual(self.published(), published)
                    self.assertEqual(len(self.listed(self.review)), 0 if match else 1)
                    self.assertEqual(self.files(outside), self.files(source))
                for path in (outside, *self.data.rglob("*/")):
                    path.chmod(0o755)
                step += 3

    def test_a_loose_file_never_joins_an_album_that_has_its_name(self):
        loose = {self.inbox / "Album.flac": b"two"}
        album = {self.inbox / "Album" / "Album.flac": b"one"}
        self.put(loose)
        self.run_pass(settle_seconds=1e12)  # Nothing is still for that long.
        self.put(album)
        self.run_pass(settle_seconds=1e12)
        self.assertEqual(self.audio(), [b"one", b"two"])
        step, killed = 1, True
        while killed:
            self.empty()
            self.put(loose)
            killed = self.killed_before_change(step)
            self.put(album)
            with self.subTest(step=step):
                self.run_pass()
                tracks = [self.files(path) for path in self.listed(self.review)]
                want = [{"Album.flac": b"one"}, {"Album.flac": b"two"}]
                self.assertCountEqual(tracks, want)
            step += 3  # Other tests stop at every step.

    def test_different_albums_that_share_a_name_are_all_kept(self):
        # Same sizes and times throughout, and the second drop repeats the first one's audio.
        for link, content in enumerate((b"one", b"one", b"two")):
            album = self.inbox / "Album"
            album.mkdir()
            (album / "01.flac").write_bytes(content)
            os.utime(album / "01.flac", (1, 1))
            (album / "cover.jpg").symlink_to(f"missing-{link}")
            self.run_pass()
        self.assertEqual(self.audio(), [b"one", b"one", b"two"])
        links = {os.readlink(path) for path in self.review.glob("*/cover.jpg")}
        self.assertEqual(links, {"missing-0", "missing-1", "missing-2"})

    def test_a_name_that_is_not_utf8_never_stops_the_other_albums(self):
        name = os.fsdecode(b"Bj\xf6rk")
        command = [sys.executable, watcher, "--once", "--data-dir", self.data]
        command += ["--settle-seconds", "0"]
        # How Python prints such a name: not at all in most locales, as raw bytes in C.UTF-8.
        for errors in ("strict", "surrogateescape"):
            self.empty()
            dropped = {self.inbox / f"A {name}" / "1.flac": b"one"}
            self.put({**dropped, self.inbox / "B" / "1.flac": b"two"})
            self.flac(self.ready / "A" / f"{name}.flac", 0)  # Without a title.
            album = self.valid_album()
            env = {**os.environ, "PYTHONIOENCODING": f"utf-8:{errors}"}
            with self.subTest(errors=errors):
                for code in (1, 0):  # Only the first pass finds an album that fails.
                    done = subprocess.run(command, capture_output=True, env=env)
                    self.assertEqual((done.returncode, done.stderr), (code, b""))
                review = {path.name for path in self.listed(self.review)}
                self.assertEqual(review, {f"A {name}", "B", "A"})
                self.assertTrue((album / "nntune-manifest.json").is_file())
                reason = (self.review / "A" / ".nntune-reason.txt").read_text()
                self.assertIn("[FAIL] Bj\\udcf6rk.flac: Missing required tag", reason)

    def test_the_longest_folder_name_can_be_moved_to_review(self):
        name = "\u97f3" * 85  # 255 bytes, the limit on Linux
        for content in (b"one", b"two"):
            self.put({self.inbox / name / "01.flac": content})
            self.run_pass()
        self.assertIn(name, [path.name for path in self.review.iterdir()])
        self.assertEqual(self.audio(), [b"one", b"two"])
        self.assertEqual(self.listed(self.inbox), [])

    def valid_album(self):
        self.flac(self.ready / "Album" / "01.flac", 0, "TITLE=Echo", "TRACKNUMBER=1")
        return self.ready / "Album"

    def test_loose_files_in_ready_do_not_move_the_albums_beside_them(self):
        album = self.valid_album()
        (self.ready / "loose.flac").write_bytes(b"one")
        for _ in range(2):
            self.run_pass()
        self.assertTrue((album / "nntune-manifest.json").is_file())
        self.assertTrue((self.ready / "loose.flac").is_file())
        self.assertEqual(list(self.review.iterdir()), [])

    def test_a_new_album_manifest_does_not_hide_a_loose_file_error_on_retry(self):
        self.valid_album()
        self.put({self.ready / "loose.flac": b"broken"})
        for _ in range(2):
            output = self.run_pass()
            self.assertEqual(self.status, 1)
            self.assertIn("Put the loose files", output)
            self.assertEqual(self.published(), [["Echo"]])

        # Checking the loose file must not repair tags in a copy still in progress.
        track = self.ready / "Incoming" / "1.flac"
        self.flac(track, 1, "TITLE=New", "TRACKNUMBER=1", "ARTIST=Alice")
        track.touch()
        before = track.read_bytes()
        self.assertIn("Put the loose files", self.run_pass())
        self.assertEqual(track.read_bytes(), before)

    def test_valid_loose_tracks_in_ready_never_get_a_root_manifest(self):
        source = self.two_tracks()
        for with_album in (True, False):
            self.empty()
            expected = []
            if with_album:
                shutil.copytree(source, self.ready / "Old0")
                self.run_pass()
                expected = [["Echo 1", "Echo 2"]]
                self.assertEqual(self.published(), expected)
            with self.subTest(with_album=with_album):
                for name in ("1.flac", "2.flac"):
                    shutil.copy(source / name, self.ready / name)
                    output = self.run_pass()
                    self.assertEqual(self.status, 1)
                    self.assertIn("Put the loose files", output)
                    self.assertFalse((self.ready / "nntune-manifest.json").exists())
                for name in ("1.flac", "2.flac"):
                    os.utime(self.ready / name, (1, 1))
                output = self.run_pass()
                self.assertEqual(self.status, 1)
                self.assertIn("Put the loose files", output)
                self.assertFalse((self.ready / "nntune-manifest.json").exists())
                self.assertEqual(self.published(), expected)
                self.assertEqual(list(self.review.iterdir()), [])

    def test_an_album_that_is_still_copied_into_ready_waits_for_all_tracks(self):
        source, album = self.two_tracks(), self.ready / "Album"
        album.mkdir()
        shutil.copy(source / "1.flac", album)  # This one has the time of the copy.
        self.run_pass()
        self.assertEqual(self.published(), [])
        self.assertEqual(list(self.review.iterdir()), [])
        shutil.copy2(source / "2.flac", album)
        os.utime(album / "1.flac", (1, 1))
        self.run_pass()
        self.assertEqual(self.published(), [["Echo 1", "Echo 2"]])

    def test_cover_started_during_disc_wait_defers_the_manifest(self):
        source = self.two_tracks()
        disc = self.ready / "Album" / "CD1"
        disc.mkdir(parents=True)
        shutil.copy2(source / "1.flac", disc)
        cover = disc.parent / "cover.jpg"

        def copy_cover(seconds):
            with cover.open("ab") as file:
                file.write(b"partial")

        with mock.patch.object(watch.time, "sleep", side_effect=copy_cover):
            self.run_pass(skip_beets=True)
        self.assertTrue(cover.exists())
        self.assertEqual(self.published(), [])
        self.assertEqual(self.status, 0)

        shutil.copy2(source / "2.flac", disc)
        cover.write_bytes(b"complete")
        with mock.patch.object(
            watch.time, "time", return_value=cover.stat().st_mtime + 6
        ):
            self.run_pass(skip_beets=True)
        self.assertEqual(self.status, 0)
        self.assertEqual(self.published(), [["Echo 1", "Echo 2"]])
        self.assertEqual(list(self.review.iterdir()), [])

    def test_a_nested_track_waits_for_the_whole_album_before_review(self):
        album = self.valid_album()
        self.flac(album / "Extras" / "3.flac", 3, "TITLE=Echo 3", "TRACKNUMBER=3")
        cover = album / "cover.jpg"
        cover.write_bytes(b"cover")
        files = self.files(album)

        self.run_pass()
        self.assertEqual(list(self.review.iterdir()), [])
        self.assertEqual(self.published(), [])
        self.assertEqual(self.files(album), files)

        os.utime(cover, (1, 1))
        self.run_pass()
        self.assertEqual(self.files(self.review / "Album"), files)
        self.assertEqual(self.published(), [])

    def test_tracks_with_a_manifest_prefix_still_wait_before_import_or_validation(self):
        source = self.two_tracks()
        for place in (self.inbox, self.ready):
            self.empty()
            album = place / "Album"
            album.mkdir()
            first = album / ".nntune-manifest.json.1.flac"
            shutil.copy(source / "1.flac", first)  # Fresh mtime.
            with self.subTest(place=place.name):
                self.run_pass()
                self.assertEqual(self.published(), [])
                self.assertEqual(list(self.review.iterdir()), [])
                if place == self.inbox:
                    self.assertTrue(first.is_file())
                shutil.copy2(source / "2.flac", album / "2.flac")
                os.utime(first, (1, 1))
                self.run_pass()
                self.assertEqual(self.published(), [["Echo 1", "Echo 2"]])
                self.assertEqual(list(self.review.iterdir()), [])

    def test_an_interrupted_validation_never_leaves_a_partial_manifest(self):
        # Runs the real validator, but stops it and the watcher halfway through a write.
        stopped = self.data.parent / "stopped.py"
        stopped.write_text(
            "import os, runpy, signal, sys\n"
            "def stop(event, args, seen=[]):\n"
            "    if event != 'open' or seen or '.json' not in str(args[0]): return\n"
            "    if args[2] & os.O_CREAT:\n"
            "        seen.append(args)\n"
            "        os.close(os.open(args[0], args[2], 0o644))\n"
            "        os.kill(os.getppid(), signal.SIGKILL)\n"
            "        os.kill(os.getpid(), signal.SIGKILL)\n"
            "sys.addaudithook(stop)\n"
            f"sys.argv[0] = {str(validator)!r}\n"
            "runpy.run_path(sys.argv[0], run_name='__main__')\n"
        )
        album = self.valid_album()
        child = os.fork()
        if not child:
            try:
                self.run_pass(validator=stopped)
            finally:
                os._exit(1)
        self.assertEqual(os.waitpid(child, 0)[1], signal.SIGKILL)
        self.assertFalse((album / "nntune-manifest.json").exists())
        self.run_pass()
        manifest = json.loads((album / "nntune-manifest.json").read_text())
        self.assertEqual(manifest["track_count"], 1)
        names = {path.name for path in album.iterdir() if path.stat().st_size}
        self.assertEqual(names, {"01.flac", "nntune-manifest.json"})


class ValidatorTests(unittest.TestCase):
    def setUp(self):
        scratch = tempfile.TemporaryDirectory()
        self.addCleanup(scratch.cleanup)
        self.path = Path(scratch.name)
        self.wav = self.path / "sample.wav"
        with wave.open(str(self.wav), "wb") as output:
            output.setparams((1, 2, 8000, 800, "NONE", "not compressed"))
            output.writeframes(b"\0\0" * 800)

    def audio(self, filename, *tags, track="1", disc=None):
        path = self.path / filename
        subprocess.run(["flac", "--silent", "-o", path, self.wav], check=True)
        fields = [
            "ALBUM=Test",
            "TITLE=Track",
            "ARTIST=Alice",
            f"TRACKNUMBER={track}",
            *tags,
        ]
        if disc is not None:
            fields.append(f"DISCNUMBER={disc}")
        subprocess.run(
            ["metaflac", *(f"--set-tag={field}" for field in fields), path], check=True
        )
        return path

    def test_preserves_distinct_artist_frames_and_deduplicates_identical_frames(self):
        mb_one = "11111111-aaaa-4444-8888-555555555555"
        mb_two = "22222222-aaaa-4444-8888-555555555555"
        path = self.audio(
            "one.flac",
            "ARTIST=Alice",
            "artist=Bob",
            "ALBUMARTIST=Alice",
            "ALBUMARTIST=Bob",
            "ALBUMARTIST=Alice",
            f"MUSICBRAINZ_ARTISTID={mb_one}",
            f"MUSICBRAINZ_ARTISTID={mb_one.upper()}",
            f"MUSICBRAINZ_ARTISTID={mb_two}",
            f"MUSICBRAINZ_ALBUMARTISTID={mb_one}",
            f"MUSICBRAINZ_ALBUMARTISTID={mb_two}",
            "TITLE= Track ",
            "TRACKNUMBER=1",
        )
        report = flac.validate_track(path, fix_multivalue=True, skip_audio_test=False)
        self.assertFalse(report.errors)
        values = report.raw_fields
        self.assertEqual(values["ARTIST"], ["Alice", "Bob"])
        self.assertEqual(values["ALBUMARTIST"], ["Alice", "Bob"])
        self.assertEqual(values["MUSICBRAINZ_ARTISTID"], [mb_one, mb_two])
        self.assertEqual(values["MUSICBRAINZ_ALBUMARTISTID"], [mb_one, mb_two])
        self.assertEqual(values["TITLE"], ["Track"])
        self.assertEqual(values["TRACKNUMBER"], ["1"])
        manifest = flac.build_manifest(self.path, [report])
        self.assertEqual(
            manifest["tracks"][0]["multi_value_tags"], report.multi_value_fields
        )

    def test_singular_conflict_cannot_be_repaired(self):
        path = self.audio(
            "one.flac", "TITLE=Other title", "title=Track", "DISCNUMBER=2", disc="1"
        )
        report = flac.validate_track(path, fix_multivalue=True, skip_audio_test=False)
        self.assertIn("Conflicting values for singular tag 'TITLE'", report.errors)
        self.assertIn("Conflicting values for singular tag 'DISCNUMBER'", report.errors)
        self.assertNotIn("Missing required tag 'TITLE'", report.errors)
        self.assertEqual(report.raw_fields["TITLE"], ["Track", "Other title", "Track"])

    def test_disc_and_track_sequences_must_be_contiguous(self):
        self.audio("one.flac", track="1/2", disc="1/2")
        self.audio("two.flac", track="2/2", disc="1/2")
        third = self.audio("three.flac", track="1", disc="2/2")
        _, errors = flac.validate_album_directory(self.path, False, False)
        self.assertFalse(errors)
        subprocess.run(
            ["metaflac", "--remove-tag=DISCNUMBER", "--set-tag=DISCNUMBER=3", third],
            check=True,
        )
        _, errors = flac.validate_album_directory(self.path, False, False)
        self.assertTrue(
            any("Disc numbers must be contiguous" in error for error in errors)
        )
        subprocess.run(
            ["metaflac", "--remove-tag=TRACKNUMBER", "--set-tag=TRACKNUMBER=5", third],
            check=True,
        )
        _, errors = flac.validate_album_directory(self.path, False, False)
        self.assertTrue(
            any("Disc 3 track numbers must be contiguous" in error for error in errors)
        )
        subprocess.run(["metaflac", "--remove-tag=DISCNUMBER", third], check=True)
        _, errors = flac.validate_album_directory(self.path, False, False)
        self.assertTrue(any("Inconsistent DISCNUMBER" in error for error in errors))
        # A file whose tags can't be read fails alone; the album is not blamed for it.
        subprocess.run(["metaflac", "--set-tag=DISCNUMBER=2", third], check=True)
        data = third.read_bytes()
        third.write_bytes(data.replace(b"DISCNUMBER=2", b"\xff" * 12))
        reports, errors = flac.validate_album_directory(self.path, False, False)
        self.assertEqual(errors, [])
        unreadable = next(r for r in reports if r.path == third)
        self.assertEqual(
            unreadable.errors, ["Tags are not valid UTF-8, so they can't be read"]
        )

    def test_metadata_is_read_from_a_bounded_prefix_in_stream_order(self):
        padded = self.audio("padded.flac")
        subprocess.run(["metaflac", "--add-padding=9437184", padded], check=True)
        with self.assertRaises(ValueError):
            flac.read_flac_metadata(padded)
        comments_first = self.path / "comments-first.flac"
        comments_first.write_bytes(
            b"fLaC" + bytes([0x84, 0, 0, 8]) + struct.pack("<II", 0, 0)
        )
        with self.assertRaises(ValueError):
            flac.read_flac_metadata(comments_first)

    def test_beets_import_never_guesses_and_keeps_musicbrainz_ids(self):
        config = (root / "kit" / "beets-config.yaml").read_text()
        self.assertRegex(config, r"(?m)^import:\n(?:  .*\n)*  quiet_fallback: skip$")
        zeroed = re.search(r"(?m)^zero:\n(?:  .*\n)*?  fields: (.*)$", config)
        self.assertNotIn("musicbrainz", zeroed.group(1).lower())

    def test_position_accepts_ascii_signed_32_bit_range_only(self):
        self.assertEqual(flac.parse_position("1/2147483647"), 1)
        for value in ("0", "2147483648", "1/2147483648", "²", "１", "2/1", "1/2/3"):
            self.assertIsNone(flac.parse_position(value))


class GroupedArtistValidatorTests(unittest.TestCase):
    first = "11111111-aaaa-4444-8888-555555555555"
    second = "22222222-aaaa-4444-8888-555555555555"
    other = "33333333-aaaa-4444-8888-555555555555"

    def make_album(self, *, flat=False, **credits):
        scratch = tempfile.TemporaryDirectory()
        self.addCleanup(scratch.cleanup)
        self.album = Path(scratch.name).resolve() / "Set"
        self.tags = {}
        for disc in ("1", "2"):
            path = (
                self.album / f"{disc}.flac" if flat else self.album / disc / "01.flac"
            )
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text("plain fixture " + disc)
            self.tags[path] = {
                "ALBUM": ["Set"],
                "TITLE": ["Title"],
                "ARTIST": ["Alice", "Bob"],
                "DISCNUMBER": [disc],
                "TRACKNUMBER": ["1"],
                **credits,
            }
        return tuple(self.tags)

    def read(self, path, *, include_totals):
        return 1000, self.tags[path]

    def validate(self, *, valid=True):
        with (
            mock.patch.object(
                flac, "read_flac_metadata", side_effect=self.read
            ) as read,
            mock.patch.object(
                sys, "argv", [str(validator), "--skip-audio-test", str(self.album)]
            ),
            contextlib.redirect_stdout(io.StringIO()),
            contextlib.redirect_stderr(io.StringIO()) as stderr,
        ):
            status = flac.main()
        self.assertCountEqual([c.args[0] for c in read.call_args_list], self.tags)
        manifest = self.album / watch.MANIFEST
        self.assertEqual(
            (status, manifest.exists()), (0 if valid else 1, valid), stderr.getvalue()
        )
        if valid:
            return json.loads(manifest.read_text())["tracks"]
        self.assertIn("artist", stderr.getvalue().lower())

    def test_artist_changes_after_final_sibling_check(self):
        ids = [self.first, self.second]
        names = ["Alice", "Bob"]
        for key, original, changed, explicit in (
            ("MUSICBRAINZ_ALBUMARTISTID", ids, [self.first, self.other], True),
            ("MUSICBRAINZ_ALBUMARTISTID", ids, [self.first], False),
            ("MUSICBRAINZ_ARTISTID", ids, [self.first, self.other], False),
            ("ALBUMARTIST", names, ["Alice", "Carol"], True),
            ("ARTIST", names, ["Alice", "Carol"], False),
        ):
            with self.subTest(key=key, changed=changed):
                credits = {"ALBUMARTIST": names} if explicit else {}
                credits[key] = original
                _, right = self.make_album(**credits)
                checks = {}
                mtime = right.stat().st_mtime_ns
                with mock.patch.object(
                    watch.validate_flac, "read_flac_metadata", self.read
                ):
                    self.assertEqual(
                        watch.ready_albums(self.album.parent, set(), checks=checks),
                        {self.album},
                    )
                    self.assertTrue(checks[self.album].unchanged())
                self.tags[right][key] = changed
                self.validate(valid=False)
                self.assertEqual(right.stat().st_mtime_ns, mtime)

    def test_matching_fallback_artist_ids(self):
        ids = [self.first, self.second]
        self.make_album(MUSICBRAINZ_ARTISTID=ids)
        for track in self.validate():
            self.assertEqual(track["multi_value_tags"]["MUSICBRAINZ_ARTISTID"], ids)

    def test_compilation_preserves_multi_artist_credits_and_track_ids(self):
        a, b = self.make_album(ALBUMARTIST=["Alice", "Bob"])
        self.tags[a]["MUSICBRAINZ_ARTISTID"] = [self.first]
        self.tags[a]["MUSICBRAINZ_ALBUMARTISTID"] = [self.first, self.second]
        self.tags[b]["ARTIST"] = ["Carol"]
        self.tags[b]["MUSICBRAINZ_ARTISTID"] = [self.second]
        self.tags[b]["MUSICBRAINZ_ALBUMARTISTID"] = [
            self.first.upper(),
            self.second,
            self.second,
        ]
        left, right = self.validate()
        self.assertEqual(left["multi_value_tags"]["ARTIST"], ["Alice", "Bob"])
        self.assertEqual(
            right["multi_value_tags"]["MUSICBRAINZ_ALBUMARTISTID"],
            [self.first, self.second],
        )
        self.assertEqual(right["tags"]["MUSICBRAINZ_ARTISTID"], self.second)

    def test_flat_album_allows_different_track_artists_without_albumartist(self):
        a, b = self.make_album(flat=True)
        self.tags[a]["MUSICBRAINZ_ARTISTID"] = [self.first]
        self.tags[b]["ARTIST"] = ["Carol"]
        self.tags[b]["MUSICBRAINZ_ARTISTID"] = [self.second]
        self.assertEqual(len(self.validate()), 2)


class SyntheticMetadataValidatorTests(unittest.TestCase):
    mb_album_one = "11111111-aaaa-4444-8888-555555555555"
    mb_album_two = "22222222-aaaa-4444-8888-555555555555"
    mb_track_one = "33333333-aaaa-4444-8888-555555555555"
    mb_track_two = "44444444-aaaa-4444-8888-555555555555"

    def setUp(self):
        scratch = tempfile.TemporaryDirectory()
        self.addCleanup(scratch.cleanup)
        self.root = Path(scratch.name)

    def flac_bytes(self, comments, *, vendor=b"synthetic"):
        rate, channels, bps, samples = 44100, 1, 16, 44100
        packed = (rate << 44) | ((channels - 1) << 41) | ((bps - 1) << 36) | samples
        streaminfo = struct.pack(
            ">HH3s3sQ16s",
            4096,
            4096,
            b"\x00\x00\x00",
            b"\x00\x00\x00",
            packed,
            b"\x00" * 16,
        )
        block = bytearray()
        block += struct.pack("<I", len(vendor)) + vendor
        block += struct.pack("<I", len(comments))
        for item in comments:
            raw = item.encode("utf-8") if isinstance(item, str) else item
            block += struct.pack("<I", len(raw)) + raw
        stream_header = bytes([0x00, 0, 0, len(streaminfo)])
        size = len(block)
        comment_header = bytes(
            [0x84, (size >> 16) & 0xFF, (size >> 8) & 0xFF, size & 0xFF]
        )
        return b"fLaC" + stream_header + streaminfo + comment_header + bytes(block)

    def write_track(
        self,
        folder,
        name,
        extra=(),
        *,
        track="1",
        disc=None,
        include_defaults=True,
        vendor=b"synthetic",
    ):
        comments = []
        if include_defaults:
            comments.extend(["ALBUM=Test", "TITLE=Track", "ARTIST=Alice"])
            if track is not None:
                comments.append(f"TRACKNUMBER={track}")
            if disc is not None:
                comments.append(f"DISCNUMBER={disc}")
        comments.extend(extra)
        path = folder / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(self.flac_bytes(comments, vendor=vendor))
        return path

    def album(self, name):
        folder = self.root / name
        folder.mkdir(parents=True, exist_ok=True)
        return folder

    def test_album_artist_id_on_only_one_disc_validates(self):
        album = self.album("optional-album-artist-id")
        artist_id = "11111111-aaaa-4444-8888-555555555555"
        tag = "MUSICBRAINZ_ALBUMARTISTID"
        self.write_track(
            album / "East",
            "01.flac",
            ["ALBUMARTIST=Alice", f"{tag}={artist_id}"],
            disc="1",
        )
        self.write_track(album / "West", "01.flac", ["ALBUMARTIST=Alice"], disc="2")

        result = subprocess.run(
            [sys.executable, str(validator), "--skip-audio-test", str(album)],
            capture_output=True,
            text=True,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        first, second = json.loads((album / watch.MANIFEST).read_text())["tracks"]
        self.assertEqual(first["multi_value_tags"][tag], [artist_id])
        self.assertNotIn(tag, second["multi_value_tags"])

    def test_invalid_utf8_track_fails_alone_without_false_album_numbering_errors(self):
        mixed = self.album("mixed-comment-utf8")
        self.write_track(mixed, "01.flac", track="1/2", disc="1/2")
        self.write_track(mixed, "02.flac", track="2/2", disc="1/2")
        bad = self.write_track(
            mixed,
            "03.flac",
            extra=[b"TITLE=Bad\xff", "ALBUM=Test", "ARTIST=Alice", "TRACKNUMBER=1"],
            include_defaults=False,
        )
        reports, album_errors = flac.validate_album_directory(mixed, False, True)
        self.assertEqual(album_errors, [])
        by_path = {report.path: report for report in reports}
        self.assertEqual(by_path[mixed / "01.flac"].errors, [])
        self.assertEqual(by_path[mixed / "02.flac"].errors, [])
        self.assertEqual(
            by_path[bad].errors, ["Tags are not valid UTF-8, so they can't be read"]
        )

        cli = subprocess.run(
            [sys.executable, str(validator), "--skip-audio-test", str(mixed)],
            capture_output=True,
            text=True,
        )
        self.assertEqual(cli.returncode, 1)
        self.assertIn("[FAIL] 03.flac: Tags are not valid UTF-8", cli.stderr)
        self.assertNotIn("[FAIL] Album:", cli.stderr)
        self.assertFalse((mixed / "nntune-manifest.json").exists())

        vendor_bad = self.album("mixed-vendor-utf8")
        self.write_track(vendor_bad, "01.flac", track="1", disc="1")
        bad_vendor = self.write_track(
            vendor_bad, "02.flac", track="2", disc="1", vendor=b"bad\xffvendor"
        )
        reports, album_errors = flac.validate_album_directory(vendor_bad, False, True)
        self.assertEqual(album_errors, [])
        self.assertEqual(
            next(r for r in reports if r.path == bad_vendor).errors,
            ["Tags are not valid UTF-8, so they can't be read"],
        )

        mixed_inconsistent = self.album("mixed-with-real-inconsistent-disc")
        self.write_track(mixed_inconsistent, "01.flac", track="1", disc="1")
        self.write_track(mixed_inconsistent, "02.flac", track="2", disc=None)
        bad_third = self.write_track(
            mixed_inconsistent, "03.flac", extra=[b"\xff\xfe"], include_defaults=False
        )
        reports, album_errors = flac.validate_album_directory(
            mixed_inconsistent, False, True
        )
        self.assertTrue(any("Inconsistent DISCNUMBER" in err for err in album_errors))
        self.assertEqual(
            next(r for r in reports if r.path == bad_third).errors,
            ["Tags are not valid UTF-8, so they can't be read"],
        )

        track_gap = self.album("real-track-gap")
        self.write_track(track_gap, "01.flac", track="1", disc="1")
        self.write_track(track_gap, "02.flac", track="3", disc="1")
        _, album_errors = flac.validate_album_directory(track_gap, False, True)
        self.assertTrue(
            any(
                "Disc 1 track numbers must be contiguous" in err for err in album_errors
            )
        )

        disc_gap = self.album("real-disc-gap")
        self.write_track(disc_gap, "01.flac", track="1", disc="1")
        self.write_track(disc_gap, "02.flac", track="1", disc="3")
        _, album_errors = flac.validate_album_directory(disc_gap, False, True)
        self.assertTrue(
            any("Disc numbers must be contiguous" in err for err in album_errors)
        )

        valid = self.album("valid-multidisc")
        self.write_track(valid, "01.flac", track="1/2", disc="1/2")
        self.write_track(valid, "02.flac", track="2/2", disc="1/2")
        self.write_track(valid, "03.flac", track="1/1", disc="2/2")
        ok = subprocess.run(
            [sys.executable, str(validator), "--skip-audio-test", str(valid)],
            capture_output=True,
            text=True,
        )
        self.assertEqual(ok.returncode, 0, ok.stderr)
        manifest = json.loads((valid / "nntune-manifest.json").read_text())
        self.assertEqual(
            [(t["disc_number"], t["track_number"]) for t in manifest["tracks"]],
            [(1, 1), (1, 2), (2, 1)],
        )

        single_disc = self.album("valid-single-disc")
        self.write_track(single_disc, "01.flac", track="1", disc=None)
        self.write_track(single_disc, "02.flac", track="2", disc=None)
        reports, album_errors = flac.validate_album_directory(single_disc, False, True)
        self.assertEqual(album_errors, [])
        self.assertEqual([r.errors for r in reports], [[], []])
        single_manifest = flac.build_manifest(single_disc, reports)
        self.assertEqual(
            [(t["disc_number"], t["track_number"]) for t in single_manifest["tracks"]],
            [(1, 1), (1, 2)],
        )

    def test_conflicting_or_invalid_singular_tags_are_not_reported_as_missing(self):
        folder = self.album("singular-tags")
        conflicting = self.write_track(
            folder,
            "conflict.flac",
            extra=[
                "ARTIST=Alice",
                "TITLE=One",
                "TITLE=Two",
                "ALBUM=Album A",
                "ALBUM=Album B",
                "TRACKNUMBER=1",
                "TRACKNUMBER=2",
                f"MUSICBRAINZ_ALBUMID={self.mb_album_one}",
                f"MUSICBRAINZ_ALBUMID={self.mb_album_two}",
                f"MUSICBRAINZ_TRACKID={self.mb_track_one}",
                f"MUSICBRAINZ_TRACKID={self.mb_track_two}",
            ],
            include_defaults=False,
        )
        report = flac.validate_track(conflicting, False, True)
        for key in (
            "TITLE",
            "ALBUM",
            "TRACKNUMBER",
            "MUSICBRAINZ_ALBUMID",
            "MUSICBRAINZ_TRACKID",
        ):
            self.assertIn(f"Conflicting values for singular tag '{key}'", report.errors)
        self.assertFalse(any(err.startswith("Missing ") for err in report.errors))
        self.assertFalse(any(warn.startswith("Missing ") for warn in report.warnings))

        invalid = self.write_track(
            folder,
            "invalid.flac",
            extra=[
                "ARTIST=Alice",
                "TITLE=   ",
                "ALBUM=Bad\x00Album",
                "TRACKNUMBER=",
                "MUSICBRAINZ_ALBUMID=not-a-uuid",
                "MUSICBRAINZ_TRACKID=not-a-uuid",
            ],
            include_defaults=False,
        )
        report = flac.validate_track(invalid, False, True)
        for key in (
            "TITLE",
            "ALBUM",
            "TRACKNUMBER",
            "MUSICBRAINZ_ALBUMID",
            "MUSICBRAINZ_TRACKID",
        ):
            self.assertIn(f"Invalid value for singular tag '{key}'", report.errors)
        self.assertFalse(any(err.startswith("Missing ") for err in report.errors))
        self.assertFalse(any(warn.startswith("Missing ") for warn in report.warnings))

        absent = self.write_track(
            folder, "absent.flac", extra=["ARTIST=Alice"], include_defaults=False
        )
        report = flac.validate_track(absent, False, True)
        self.assertIn("Missing required tag 'TITLE'", report.errors)
        self.assertIn("Missing required tag 'ALBUM'", report.errors)
        self.assertIn("Missing TRACKNUMBER", report.errors)
        self.assertTrue(
            any("Missing MUSICBRAINZ_ALBUMID" in warn for warn in report.warnings)
        )
        self.assertTrue(
            any("Missing MUSICBRAINZ_TRACKID" in warn for warn in report.warnings)
        )

    def test_conflicting_or_invalid_discnumber_causes_no_false_album_numbering_errors(
        self,
    ):
        cases = (
            (
                "conflict",
                ["DISCNUMBER=1", "DISCNUMBER=2"],
                "Conflicting values for singular tag 'DISCNUMBER'",
            ),
            ("unparseable", ["DISCNUMBER=abc"], "Invalid DISCNUMBER: 'abc'"),
            ("empty", ["DISCNUMBER="], "Invalid value for singular tag 'DISCNUMBER'"),
        )
        for name, extra, expected_error in cases:
            with self.subTest(case=name):
                folder = self.album(f"disc-{name}")
                self.write_track(folder, "01.flac", track="1", disc="1")
                bad = self.write_track(
                    folder, "02.flac", extra=extra, track="2", disc=None
                )
                reports, album_errors = flac.validate_album_directory(
                    folder, False, True
                )
                self.assertEqual(album_errors, [])
                self.assertEqual(
                    next(r for r in reports if r.path == bad).errors, [expected_error]
                )

        all_conflicting = self.album("all-conflicting-disc")
        self.write_track(
            all_conflicting,
            "01.flac",
            extra=["DISCNUMBER=1", "DISCNUMBER=2"],
            track="1",
            disc=None,
        )
        self.write_track(
            all_conflicting,
            "02.flac",
            extra=["DISCNUMBER=2", "DISCNUMBER=3"],
            track="1",
            disc=None,
        )
        reports, album_errors = flac.validate_album_directory(
            all_conflicting, False, True
        )
        self.assertEqual(album_errors, [])
        for report in reports:
            self.assertEqual(
                report.errors, ["Conflicting values for singular tag 'DISCNUMBER'"]
            )

        control = self.album("conflicting-plus-real-inconsistent")
        self.write_track(control, "01.flac", track="1", disc="1")
        self.write_track(control, "02.flac", track="2", disc=None)
        third = self.write_track(
            control,
            "03.flac",
            extra=["DISCNUMBER=2", "DISCNUMBER=3"],
            track="1",
            disc=None,
        )
        reports, album_errors = flac.validate_album_directory(control, False, True)
        self.assertTrue(any("Inconsistent DISCNUMBER" in err for err in album_errors))
        self.assertEqual(
            next(r for r in reports if r.path == third).errors,
            ["Conflicting values for singular tag 'DISCNUMBER'"],
        )

    def test_standalone_track_total_scope(self):
        for first, second, valid in (
            ("1/2", "1/1", True),
            ("1/3", "1/3", True),
            ("1/2", "1", True),
            ("1/3", "1", False),
            ("1/2", "1/3", False),
            ("1/4", "1/4", False),
            ("1/1", "1/1", False),
        ):
            with self.subTest(first=first, second=second):
                folder = self.album("scope")
                self.write_track(folder, "a.flac", track=first, disc="1/2")
                self.write_track(folder, "b.flac", track="2", disc="1")
                self.write_track(folder, "c.flac", track=second, disc="2")
                reports, errors = flac.validate_album_directory(
                    folder, False, True, check_totals=True
                )
                self.assertFalse(any(r.errors for r in reports))
                self.assertEqual(not errors, valid, errors)

    def metadata_validator(self):
        metadata_validator = self.root / "metadata_validator.py"
        metadata_validator.write_text(
            "import runpy, sys\n"
            "sys.argv.insert(1, '--skip-audio-test')\n"
            f"runpy.run_path({str(validator)!r}, run_name='__main__')\n"
        )
        return metadata_validator

    def ready_pass(self, settle_seconds=0):
        return watch.process_once(
            self.root / "inbox",
            self.root / "ready",
            self.root / "review",
            self.root / "unused",
            self.metadata_validator(),
            skip_beets=True,
            settle_seconds=settle_seconds,
        )

    def test_ready_discs_wait_together_and_publish_repeated_titles_once(self):
        album = self.album("ready/Artist/Set")
        self.write_track(album / "West", "01.flac", track="1/2", disc="01/02")
        last = self.write_track(
            album / "East", "01.flac", ["TOTALDISCS=2"], track="1/2", disc="2"
        )
        now = int(last.stat().st_mtime) + 60
        os.utime(last, (now, now))
        with (
            mock.patch.object(
                watch, "folder_is_settled", wraps=watch.folder_is_settled
            ) as settle,
            mock.patch.object(watch, "run_validator", wraps=watch.run_validator) as run,
        ):
            with mock.patch.object(watch.time, "time", return_value=now):
                self.assertEqual(self.ready_pass(5), 0)
            run.assert_not_called()
            self.assertEqual(self.ready_pass(), 0)
            self.assertEqual(self.ready_pass(), 0)
            self.assertEqual([c.args[0] for c in settle.call_args_list], [album, album])
            self.assertEqual([c.args[0] for c in run.call_args_list], [album])
        manifest = album / watch.MANIFEST
        self.assertEqual(list(album.rglob(watch.MANIFEST)), [manifest])
        tracks = json.loads(manifest.read_text())["tracks"]
        self.assertEqual(
            [
                (t["filename"], t["disc_number"], t["track_number"], t["tags"]["TITLE"])
                for t in tracks
            ],
            [("West/01.flac", 1, 1, "Track"), ("East/01.flac", 2, 1, "Track")],
        )

    def test_ready_unreadable_disc_waits_then_joins_the_set(self):
        album = self.album("ready/Artist/Set")
        first = self.write_track(album / "West", "01.flac", disc="1/2")
        second = self.write_track(album / "East", "01.flac", disc="2/2")
        other = self.write_track(album.parent / "Other", "solo.flac", disc="1/1")
        original, complete = first.read_bytes(), second.read_bytes()
        second.write_bytes(complete[:12])
        now = int(second.stat().st_ctime) + 60
        os.utime(second, (now, now))
        with mock.patch.object(watch.time, "time", return_value=now):
            self.assertEqual(self.ready_pass(5), 0)
        self.assertEqual(first.read_bytes(), original)
        self.assertEqual(second.read_bytes(), complete[:12])
        self.assertEqual(
            list(album.parent.rglob(watch.MANIFEST)), [other.parent / watch.MANIFEST]
        )
        self.assertFalse(list((self.root / "review").iterdir()))

        second.write_bytes(complete)
        os.utime(second, (now + 1, now + 1))
        with mock.patch.object(watch.time, "time", return_value=now + 6):
            self.assertEqual(self.ready_pass(5), 0)
            manifest = album / watch.MANIFEST
            saved = manifest.read_bytes()
            self.assertEqual(self.ready_pass(5), 0)
        self.assertEqual(list(album.rglob(watch.MANIFEST)), [manifest])
        self.assertEqual(manifest.read_bytes(), saved)
        self.assertEqual(
            [(t["filename"], t["disc_number"]) for t in json.loads(saved)["tracks"]],
            [("West/01.flac", 1), ("East/01.flac", 2)],
        )
        self.assertFalse(list((self.root / "review").iterdir()))

    def test_ready_complete_single_disc_does_not_wait_for_unknown_sibling(self):
        artist = self.album("ready/Artist")
        done = self.write_track(artist / "Done", "01.flac", disc="1/1")
        copying = self.write_track(artist / "Copying", "01.flac")
        copying.write_bytes(b"fLaC")
        now = int(copying.stat().st_ctime) + 60
        os.utime(copying, (now, now))
        with mock.patch.object(watch.time, "time", return_value=now):
            self.assertEqual(self.ready_pass(5), 0)
        self.assertEqual(
            list(artist.rglob(watch.MANIFEST)), [done.parent / watch.MANIFEST]
        )
        self.assertFalse(list((self.root / "review").iterdir()))

    def test_ready_repeated_disc_totals_compare_as_numbers(self):
        for key in ("DISCTOTAL", "TOTALDISCS"):
            with self.subTest(key=key):
                album = self.album("ready/" + key)
                self.write_track(
                    album / "West", "01.flac", [f"{key}=2", f"{key}=02"], disc="1"
                )
                self.write_track(album / "East", "01.flac", disc="2/02")
                self.assertEqual(self.ready_pass(), 0)
                manifest = album / watch.MANIFEST
                self.assertEqual(list(album.rglob(watch.MANIFEST)), [manifest])
                self.assertEqual(json.loads(manifest.read_text())["track_count"], 2)

    def test_conflicting_repeated_disc_totals_prevent_grouping_and_validation(self):
        album = self.album("ready/Set")
        first = self.write_track(
            album / "West", "01.flac", ["DISCTOTAL=02", "DISCTOTAL=3"], disc="1"
        )
        second = self.write_track(album / "East", "01.flac", disc="2/2")
        self.assertEqual(
            watch.ready_albums(album.parent, set()), {first.parent, second.parent}
        )
        self.assertIn(
            "Declared disc totals [2, 3]",
            watch.run_validator(album, self.metadata_validator()),
        )
        self.assertFalse(list(album.rglob(watch.MANIFEST)))

    def test_ready_incomplete_disc_set_resumes_one_review_move(self):
        album = self.album("ready/Artist/Set")
        for disc in ("1", "2"):
            self.write_track(album / disc, "01.flac", disc=disc + "/3")
        (album / "cover.jpg").touch()
        with (
            mock.patch.object(watch, "finish_move", side_effect=InterruptedError),
            self.assertRaises(InterruptedError),
        ):
            self.ready_pass()
        with mock.patch.object(
            watch, "run_validator", wraps=watch.run_validator
        ) as run:
            self.assertEqual(self.ready_pass(), 0)
            self.assertEqual(self.ready_pass(), 0)
            run.assert_not_called()
        review = self.root / "review" / "Set"
        self.assertEqual(list(review.parent.iterdir()), [review])
        self.assertTrue((review / "cover.jpg").exists())
        self.assertEqual(len(list(review.rglob("*.flac"))), 2)
        self.assertIn(
            "Declared disc totals [3] but found 2 discs",
            (review / watch.REASON).read_text(),
        )
        self.assertFalse(list(self.root.rglob(watch.MANIFEST)))

    def test_ready_flat_album_and_independent_siblings(self):
        artist = self.album("ready/Artist")
        for disc in ("1/2", "2/2"):
            self.write_track(artist / "Flat", disc[0] + ".flac", disc=disc)
        for disc in ("1", "2"):
            name = "CD" + disc
            self.write_track(artist / name, "01.flac", disc="1")
            self.write_track(artist / "Set" / name, "01.flac", disc=disc)
        self.assertEqual(self.ready_pass(), 0)
        self.assertEqual(
            {p.parent for p in artist.rglob(watch.MANIFEST)},
            {artist / name for name in ("Flat", "CD1", "CD2", "Set")},
        )

    def test_ready_ambiguous_disc_folders_stay_independent(self):
        artist = self.album("ready/Artist")
        first, second = artist / "CD1", artist / "CD2"
        for key, left, right in (
            ("ALBUM", "One", "Two"),
            ("ARTIST", "Alice", "Bob"),
            ("ALBUMARTIST", "A", "B"),
            ("MUSICBRAINZ_ALBUMID", self.mb_album_one, self.mb_album_two),
            ("DISCTOTAL", "3", "2"),
            ("DISCNUMBER", "1", "1"),
            ("DISCNUMBER", "1", "0"),
        ):
            with self.subTest(key=key, right=right):
                for folder, number, value in ((first, "1", left), (second, "2", right)):
                    tags = {"ALBUM": "Test", "ARTIST": "Alice", "DISCNUMBER": number}
                    tags[key] = value
                    comments = ["TITLE=Track", "TRACKNUMBER=1"]
                    comments.extend(f"{k}={v}" for k, v in tags.items())
                    self.write_track(
                        folder, "01.flac", comments, include_defaults=False
                    )
                self.assertEqual(
                    watch.ready_albums(artist.parent, set()), {first, second}
                )

    def test_ready_disc_set_cannot_absorb_another_album(self):
        parent = self.album("ready/Artist")
        first, second = parent / "A", parent / "B"
        self.write_track(first, "01.flac", disc="1")
        self.write_track(second, "01.flac", disc="2")
        other = parent / "Other" / "Album"
        self.write_track(other, "01.flac")
        self.assertEqual(
            watch.ready_albums(parent.parent, set()), {first, second, other}
        )
        (other / watch.MANIFEST).touch()
        self.assertEqual(watch.ready_albums(parent.parent, set()), {first, second})

    def test_imported_disc_subfolders_validate_totals_as_one_album(self):
        album = self.album("imported")
        self.write_track(album / "CD1", "01.flac", track="1/2", disc="1/2")
        second = self.write_track(album / "CD2", "01.flac", track="1/2", disc="2/2")
        work_dir = self.album("work")
        metadata_validator = self.metadata_validator()
        with (work_dir / "lock").open("w") as lock:
            work = watch.Work(work_dir, album.parent, {}, lock)
            self.assertEqual(
                watch.validate_imported(work, Path("Album"), album, metadata_validator),
                "",
            )
            staged = work_dir / "manifests" / "Album"
            self.assertEqual(
                sorted(
                    path.parent.name for path in staged.rglob("nntune-manifest.json")
                ),
                ["CD1", "CD2"],
            )
            second.unlink()
            self.assertIn(
                "Declared disc totals [2] but found 1 discs",
                watch.validate_imported(work, Path("Album"), album, metadata_validator),
            )
            self.assertFalse(list(staged.rglob("nntune-manifest.json")))

    def test_standalone_named_totals_and_shared_defaults(self):
        folder = self.album("named")
        path = self.write_track(
            folder,
            "a.flac",
            ["tracktotal=02", "TRACKTOTAL=2", "totaldiscs=2"],
            track="1/2",
            disc="1/2",
        )
        self.write_track(folder, "b.flac", ["TOTALTRACKS=2", "DISCTOTAL=2"], disc="2")
        _, fields = flac.read_flac_metadata(path)
        self.assertTrue(set(fields).isdisjoint(flac.TOTAL_FIELDS))
        reports, errors = flac.validate_album_directory(
            folder, True, True, check_totals=True
        )
        self.assertEqual(errors, [])
        for report in reports:
            self.assertEqual(report.errors, [])
            self.assertTrue(set(report.clean_fields).isdisjoint(flac.TOTAL_FIELDS))

    def test_standalone_rejects_bad_totals_before_manifest(self):
        folder = self.album("invalid")
        invalid = ("", "0", "1/1", "１", "1\t", "2147483648")
        disc_error = "Declared disc totals [2] but found 1 discs"
        conflicting_track = "Disc 1 declares track totals [1, 2] but has 1 tracks"
        for track, disc, extra, message in (
            ("1/2", None, [], "Disc 1 declares track totals [2] but has 1 tracks"),
            ("1", "1/2", [], disc_error),
            ("1", None, ["TOTALDISCS=2"], disc_error),
            ("1/1", "1", ["TRACKTOTAL=2"], conflicting_track),
            (
                "1",
                "1/1",
                ["DISCTOTAL=2"],
                "Declared disc totals [1, 2] but found 1 discs",
            ),
            ("1", None, ["TOTALTRACKS=1", "TRACKTOTAL=2"], conflicting_track),
            ("1", None, ["TRACKTOTAL=1", "TRACKTOTAL=2"], conflicting_track),
            *(
                ("1", None, [f"TRACKTOTAL={v}"], f"Invalid TRACKTOTAL: {v!r}")
                for v in invalid
            ),
        ):
            with self.subTest(track=track, disc=disc, extra=extra):
                self.write_track(folder, "a.flac", extra, track=track, disc=disc)
                reports, errors = flac.validate_album_directory(folder, False, True)
                self.assertEqual((reports[0].errors, errors), ([], []))
                with (
                    mock.patch.object(
                        sys, "argv", [str(validator), "--skip-audio-test", str(folder)]
                    ),
                    contextlib.redirect_stdout(io.StringIO()),
                    contextlib.redirect_stderr(io.StringIO()) as stderr,
                ):
                    self.assertEqual(flac.main(), 1)
                self.assertIn(message, stderr.getvalue())
                self.assertFalse((folder / "nntune-manifest.json").exists())

    def test_failed_tag_deduplication_causes_no_false_album_numbering_errors(self):
        folder = self.album("dedup-failure")
        self.write_track(folder, "01.flac", track="1", disc="1")
        failed = self.write_track(
            folder, "02.flac", extra=["ARTIST=Alice"], track="2", disc="1"
        )

        def fail_second(path, raw_fields, normalized):
            if path == failed:
                raise OSError("disk full")
            return []

        with mock.patch.object(flac, "deduplicate_tags", side_effect=fail_second):
            reports, album_errors = flac.validate_album_directory(folder, True, True)
        self.assertEqual(album_errors, [])
        by_path = {report.path: report for report in reports}
        self.assertEqual(by_path[folder / "01.flac"].errors, [])
        self.assertEqual(
            by_path[failed].errors, ["Could not deduplicate tags: disk full"]
        )

    def test_album_disc_rules_hold_across_all_track_state_combinations(self):
        variants = {
            "disc_1": {"track": "1", "disc": "1"},
            "disc_2": {"track": "1", "disc": "2"},
            "no_disc": {"track": "1", "disc": None},
            "unreadable": {"extra": [b"\xff\xfe"], "include_defaults": False},
            "conflict_disc": {
                "extra": ["DISCNUMBER=1", "DISCNUMBER=2"],
                "track": "1",
                "disc": None,
            },
            "bad_disc": {"extra": ["DISCNUMBER=0"], "track": "1", "disc": None},
        }
        unresolved = {"unreadable", "conflict_disc", "bad_disc"}
        valid_discs = {"disc_1", "disc_2"}

        for first, second in itertools.product(variants, repeat=2):
            with self.subTest(first=first, second=second):
                folder = self.album(f"combo-{first}-{second}")
                self.write_track(folder, "01.flac", **variants[first])
                self.write_track(folder, "02.flac", **variants[second])
                _, album_errors = flac.validate_album_directory(folder, False, True)
                pair = {first, second}
                want_inconsistent = bool(pair & valid_discs) and "no_disc" in pair
                self.assertEqual(
                    any("Inconsistent DISCNUMBER" in err for err in album_errors),
                    want_inconsistent,
                )
                sequence_errors = [
                    err for err in album_errors if "must be contiguous" in err
                ]
                if pair & unresolved or want_inconsistent or pair == valid_discs:
                    self.assertEqual(sequence_errors, [])
                else:
                    self.assertTrue(sequence_errors)


if __name__ == "__main__":
    unittest.main()
