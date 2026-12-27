"""A rescan reads only what changed, keeps its workers busy, and still reports every file.

    python -m unittest tests.test_incremental_scan

With "skip organised" a file the catalog has settled is left out before it is
hashed or parsed. A streamed scan hands a finished worker the next file at once,
and still emits results in the order of the listing.
"""

import json
import os
import tempfile
import threading
import unittest
from pathlib import Path
from unittest import mock

os.environ.setdefault("DATA_DIR", tempfile.mkdtemp(prefix="amm-incremental-test-"))
os.environ.setdefault("AMM_NATIVE", "1")
os.environ.setdefault("AMM_UPDATE_CHECK", "0")

import app.main as main  # noqa: E402
from app.core.catalog import Catalog  # noqa: E402
from tests.settled_client import SettledClient  # noqa: E402

NFO = "<movie><title>Morning Light</title><studio>Aurora</studio></movie>"
SCENE_ID = "scene-1"
SLOW_FILE_WAIT_SECONDS = 10


def stream_events(text: str) -> list[tuple[str, dict]]:
    blocks = [block for block in text.split("\n\n") if block.strip()]
    return [(block.split("\n")[0].removeprefix("event: "), json.loads(block.split("\n")[1].removeprefix("data: ")))
            for block in blocks]


class ScanCase(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name).resolve() / "media"
        self.root.mkdir()
        self.catalog = Catalog(self.root.parent / "catalog.db")
        self.addCleanup(self.catalog.close)
        self.read = []
        real_oshash = main.compute_oshash

        def counted_oshash(path):
            self.read.append(path.name)
            return real_oshash(path)

        for target, value in (("_AMM_NATIVE", False), ("ALLOWED_ROOTS", frozenset({self.root})),
                              ("catalog", self.catalog), ("compute_oshash", counted_oshash),
                              ("_probe_duration_seconds", lambda path: 1200.0)):
            patcher = mock.patch.object(main, target, value)
            patcher.start()
            self.addCleanup(patcher.stop)
        self.client = SettledClient(main.app)

    def video(self, name, content=b"x" * 4000, organised=False):
        path = self.root / name
        path.write_bytes(content)
        if organised:
            path.with_suffix(".nfo").write_text(NFO, encoding="utf-8")
        return path

    def scan(self, **options):
        self.read.clear()
        response = self.client.post("/api/scan", json={"path": str(self.root), **options})
        return [entry["filename"] for entry in response.json()["files"]]

    def stream(self, **options):
        self.read.clear()
        session = self.client.post("/api/scan-session", json={"path": str(self.root), **options}).json()["session_id"]
        return stream_events(self.client.get(f"/api/scan-stream?session_id={session}").text)

    def organise(self, path):
        """What a rename leaves behind: a catalog row for this version, marked organised and confirmed."""
        self.scan()
        entry = main._build_file_entry(path, set(), False, {})
        self.catalog.mark_organized(str(path), oshash=entry["oshash"], scene_id=SCENE_ID, source="tpdb",
                                    confidence=100.0, confirmed=True)

    def state(self, path):
        return self.catalog.get_states([str(path)])[str(path)]


class SkipSettledTest(ScanCase):
    def setUp(self):
        super().setUp()
        self.done = self.video("done.mp4", organised=True)
        self.new = self.video("new.mp4")
        self.organise(self.done)

    def test_a_settled_file_is_left_out_without_being_read(self):
        for scan in (lambda: self.scan(skip_organized=True),
                     lambda: [data["file"]["filename"] for name, data in self.stream(skip_organized=True)
                              if name == "result"]):
            with self.subTest(route="stream" if self.read else "batch"):
                self.assertEqual(scan(), ["new.mp4"])
                self.assertEqual(self.read, ["new.mp4"], "the organised file was not hashed")

    def test_the_stream_still_counts_every_file(self):
        events = self.stream(skip_organized=True)
        progress = [data for name, data in events if name == "progress"]
        self.assertEqual(progress[-1]["done"], progress[-1]["total"], "the sidecar and both videos are counted")
        self.assertEqual(events[-1][1]["scanned"], 1)
        self.assertEqual(events[-1][1]["skipped"], {"non_media": 1, "hidden": 0, "unreadable": 0},
                         "the settled video is not reported as a skipped file; its sidecar is not media")

    def test_a_full_scan_still_reads_and_lists_it(self):
        self.assertEqual(sorted(self.scan()), ["done.mp4", "new.mp4"])
        self.assertEqual(sorted(self.read), ["done.mp4", "new.mp4"])

    def test_the_decision_made_for_it_is_kept(self):
        self.scan(skip_organized=True)
        state = self.state(self.done)
        self.assertEqual((state["organized"], state["user_confirmed"], state["canonical_scene_id"]),
                         (True, True, SCENE_ID))

    def test_a_changed_file_is_read_again(self):
        self.done.write_bytes(b"y" * 4001)
        self.scan(skip_organized=True)
        self.assertIn("done.mp4", self.read)
        self.assertTrue(self.state(self.done)["content_changed"], "and its old decision is no longer trusted")

    def test_a_file_whose_sidecar_is_gone_or_unreadable_is_read_and_listed_again(self):
        for damage in (lambda nfo: nfo.unlink(), lambda nfo: nfo.write_text("<movie", encoding="utf-8")):
            self.done.with_suffix(".nfo").write_text(NFO, encoding="utf-8")
            self.organise(self.done)
            damage(self.done.with_suffix(".nfo"))
            with self.subTest(sidecar="missing" if not self.done.with_suffix(".nfo").exists() else "unreadable"):
                self.assertEqual(sorted(self.scan(skip_organized=True)), ["done.mp4", "new.mp4"])
                self.assertIn("done.mp4", self.read)

    def test_a_file_with_a_sidecar_the_catalog_never_organised_is_still_read(self):
        stranger = self.video("stranger.mp4", organised=True)
        self.scan()   # the catalog now knows the file, but never organised it
        self.assertEqual(self.scan(skip_organized=True), ["new.mp4"], "it has a sidecar, so it is not listed")
        self.assertIn(stranger.name, self.read, "but nothing vouches for it, so it is read")


class BusyWorkersTest(ScanCase):
    def test_a_slow_file_holds_back_the_output_but_not_the_workers(self):
        names = [f"file-{number:03}.mp4" for number in range(main._SCAN_WINDOW + main._SCAN_WORKERS)]
        for name in names:
            self.video(name)
        enough_read = threading.Event()
        read_meanwhile = []
        real_build = main._build_file_entry

        def build(path, *arguments):
            if path.name == names[0]:
                enough_read.wait(SLOW_FILE_WAIT_SECONDS)
                read_meanwhile.extend(self.read)
                return real_build(path, *arguments)
            entry = real_build(path, *arguments)
            if len(self.read) > main._SCAN_WORKERS:
                enough_read.set()
            return entry

        with mock.patch.object(main, "_build_file_entry", build):
            events = self.stream()
        self.assertGreater(len(read_meanwhile), main._SCAN_WORKERS,
                           "more files than one group of workers were read while the first was slow")
        listed = [data["file"]["filename"] for name, data in events if name == "result"]
        self.assertEqual(listed, names, "and every file is still listed once, in order")
        self.assertEqual([data["done"] for name, data in events if name == "progress"][1:],
                         list(range(1, len(names) + 1)))

    def test_no_more_files_are_read_at_once_than_there_are_workers(self):
        for number in range(main._SCAN_WINDOW):
            self.video(f"file-{number:03}.mp4")
        lock = threading.Lock()
        running = peak = 0
        real_build = main._build_file_entry

        def build(path, *arguments):
            nonlocal running, peak
            with lock:
                running += 1
                peak = max(peak, running)
            try:
                return real_build(path, *arguments)
            finally:
                with lock:
                    running -= 1

        with mock.patch.object(main, "_build_file_entry", build):
            self.stream()
        self.assertLessEqual(peak, main._SCAN_WORKERS)

    def test_files_that_are_not_media_are_still_counted_as_skipped(self):
        self.video("one.mp4")
        (self.root / "notes.txt").write_text("not media")
        events = self.stream()
        self.assertEqual(events[-1][1]["skipped"]["non_media"], 1)
        self.assertEqual(events[-1][1]["scanned"], 1)


if __name__ == "__main__":
    unittest.main()
