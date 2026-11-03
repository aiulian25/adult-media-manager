"""Scans say when they are still listing folders, and a held step says for how long (F27).

A scan sent nothing until every folder had been walked, so a large library
looked idle. The embed queue showed "waiting for space" but no time, although
the release notes promised the elapsed hold.
"""

import os
import tempfile
import time
import unittest
import uuid
from pathlib import Path
from unittest import mock

os.environ.setdefault("DATA_DIR", tempfile.mkdtemp(prefix="amm-streaming-"))
os.environ.setdefault("AMM_UPDATE_CHECK", "0")

import app.main as main
from tests.settled_client import SettledClient

HELD_SECONDS = 42.0


def events(stream_text: str) -> list[str]:
    return [line.split(": ", 1)[1] for line in stream_text.splitlines() if line.startswith("event: ")]


class ScanListingTest(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.root = Path(self.directory.name).resolve()
        for name in ("one.mp4", "two.mp4"):
            (self.root / name).write_bytes(b"\0" * 64)
        for patcher in (mock.patch.object(main, "_AMM_NATIVE", False),
                        mock.patch.object(main, "ALLOWED_ROOTS", frozenset({self.root}))):
            patcher.start()
            self.addCleanup(patcher.stop)
        self.client = SettledClient(main.app)

    def tearDown(self):
        self.directory.cleanup()

    def test_the_stream_says_it_is_listing_before_any_file(self):
        session = self.client.post("/api/scan-session", json={"path": str(self.root)}).json()["session_id"]
        stream = self.client.get(f"/api/scan-stream?session_id={session}").text
        order = events(stream)
        self.assertEqual(order[0], "stage")
        self.assertIn('"stage": "listing"', stream.split("\n\n")[0])
        self.assertEqual(order[1], "progress", "the total is known before the first file")
        self.assertIn('"done": 0, "total": 2', stream.split("\n\n")[1])
        self.assertEqual(order.count("result"), 2)
        self.assertEqual(order[-1], "done")


class StageElapsedTest(unittest.TestCase):
    def setUp(self):
        self.job_id = uuid.uuid4().hex
        self.job = main._job_create(self.job_id, 2)
        self.addCleanup(main._embed_jobs.pop, self.job_id, None)
        self.client = SettledClient(main.app)

    def test_a_held_stage_reports_how_long(self):
        waiting = {"name": "big.mkv", "status": "embedding", "stage": None}
        idle = {"name": "next.mkv", "status": "pending", "stage": None}
        self.job["files"].extend([waiting, idle])
        started = time.monotonic()
        with mock.patch.object(main._time, "monotonic", return_value=started - HELD_SECONDS):
            main._set_file_stage(waiting, main._STAGE_WAITING)
        files = self.client.get(f"/api/embed-status/{self.job_id}").json()["files"]
        self.assertGreaterEqual(files[0]["stage_elapsed"], HELD_SECONDS)
        self.assertLess(files[0]["stage_elapsed"], HELD_SECONDS + 5)
        self.assertIsNone(files[1]["stage_elapsed"], "a file in no stage has no hold")
        self.assertTrue(all(main._STAGE_SINCE not in row for row in files), "the clock reading stays internal")

    def test_a_new_stage_restarts_the_clock(self):
        entry = {"name": "a.mkv", "status": "embedding", "stage": None}
        self.job["files"].append(entry)
        with mock.patch.object(main._time, "monotonic", return_value=time.monotonic() - HELD_SECONDS):
            main._set_file_stage(entry, main._STAGE_WAITING)
        main._set_file_stage(entry, main._STAGE_MUXING)
        files = self.client.get(f"/api/embed-status/{self.job_id}").json()["files"]
        self.assertEqual(files[0]["stage"], main._STAGE_MUXING)
        self.assertLess(files[0]["stage_elapsed"], 5)


if __name__ == "__main__":
    unittest.main()
