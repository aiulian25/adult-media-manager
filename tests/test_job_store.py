"""JobStore progress writes arrive from a thread pool, so they can land out of order."""

import tempfile
import unittest
from pathlib import Path

from app.core.jobs import JobStore

JOB_ID = "job"
TOTAL_FILES = 3


class ProgressOrderTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.store = JobStore(Path(directory.name) / "jobs.db")
        self.store.create(JOB_ID, "rename", TOTAL_FILES)

    def test_an_older_count_does_not_overwrite_a_newer_one(self):
        self.store.progress(JOB_ID, 2, ["first", "second"])
        self.store.progress(JOB_ID, 1, ["first"])

        stored = self.store.get(JOB_ID)
        self.assertEqual(stored["done"], 2)
        self.assertEqual(stored["warnings"], ["first", "second"])

    def test_progress_still_advances(self):
        self.store.progress(JOB_ID, 1, [])
        self.store.progress(JOB_ID, 2, ["late warning"])
        self.store.progress(JOB_ID, 2, ["late warning", "same count"])

        stored = self.store.get(JOB_ID)
        self.assertEqual(stored["done"], 2)
        self.assertEqual(stored["warnings"], ["late warning", "same count"])


class DiscoveryTests(unittest.TestCase):
    def test_interrupted_jobs_are_listed_as_summaries(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        store = JobStore(Path(directory.name) / "jobs.db")
        store.create("stopped", "embed", TOTAL_FILES)
        store.progress("stopped", 1, [{"path": "/private/file.mp4", "warning": "x"}])
        store.create("finished", "embed", TOTAL_FILES)
        store.finish("finished")
        self.assertEqual(store.list_interrupted(), [])

        store.interrupt_running()

        rows = store.list_interrupted()
        self.assertEqual([(row["job_id"], row["done"], row["status"]) for row in rows],
                         [("stopped", 1, "interrupted")])
        self.assertNotIn("/private", str(rows), "summaries carry no file paths")


if __name__ == "__main__":
    unittest.main()
