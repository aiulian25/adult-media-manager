"""Job progress survives writes landing late, out of order and after the finish.

Section 5 of the audit left this open: _job_progress hands each durable write to
a thread pool, so a later count can be committed before an earlier one, and the
last counts can arrive after _job_finish has already marked the row complete. A
client that reconnects, or a server that restarts, reads that row. Here every
background write is held behind a gate and released in a chosen order.
"""

import asyncio
import concurrent.futures
import os
import tempfile
import unittest
import uuid
from pathlib import Path
from unittest import mock

os.environ.setdefault("DATA_DIR", tempfile.mkdtemp(prefix="amm-progress-order-"))
os.environ.setdefault("AMM_UPDATE_CHECK", "0")

import app.main as main
from app.core.jobs import JobStore

WARNING = {"path": "/m/b.mkv", "warning": "poster skipped"}


class GatedExecutor(concurrent.futures.ThreadPoolExecutor):
    """Runs nothing until told to, then in the order it is told. (A thread pool
    only in type: asyncio accepts nothing else as the default executor.)"""

    def __init__(self):
        super().__init__(max_workers=1)
        self.held = []

    def submit(self, function, *arguments, **settings):
        future = concurrent.futures.Future()
        self.held.append((future, function, arguments, settings))
        return future

    def release(self, order):
        for index in order:
            future, function, arguments, settings = self.held[index]
            future.set_result(function(*arguments, **settings))


class ProgressOrderTest(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.database = Path(self.directory.name) / "jobs.db"
        self.store = JobStore(self.database)
        # Each test's own writes: one left behind by a failed test belongs to a
        # closed loop and must not be awaited by the next.
        for patcher in (mock.patch.object(main, "_job_store", self.store),
                        mock.patch.object(main, "_pending_job_writes", set())):
            patcher.start()
            self.addCleanup(patcher.stop)
        self.job_id = uuid.uuid4().hex
        self.addCleanup(main._embed_jobs.pop, self.job_id, None)

    def tearDown(self):
        self.store.close()
        self.directory.cleanup()

    def run_held(self, scenario):
        """Run `scenario(gate)` on a loop whose background writes wait for the gate."""
        async def body():
            gate = GatedExecutor()
            asyncio.get_running_loop().set_default_executor(gate)
            await scenario(gate)
            await asyncio.gather(*main._pending_job_writes)
        asyncio.run(body())

    def restart(self):
        """What a new process sees: a fresh store on the same file, after startup maintenance."""
        self.store.close()
        self.store = JobStore(self.database)
        main._embed_jobs.pop(self.job_id, None)
        return self.store.interrupt_running()

    def test_counts_landing_after_the_finish_in_reverse(self):
        observed = []

        async def scenario(gate):
            main._job_create(self.job_id, 3)
            main._job_progress(self.job_id)
            main._job_progress(self.job_id, WARNING)
            main._job_progress(self.job_id)
            main._job_finish(self.job_id)
            observed.append(self.store.get(self.job_id))
            for index in (2, 1, 0):
                gate.release([index])
                observed.append(self.store.get(self.job_id))

        self.run_held(scenario)
        self.assertTrue(all(row["status"] == "complete" and row["complete"] for row in observed),
                        "a late count never reopens a finished job")
        counts = [row["done"] for row in observed]
        self.assertEqual(counts, sorted(counts), f"done went backwards: {counts}")
        self.assertEqual(observed[-1]["done"], 3)
        self.assertEqual(observed[-1]["warnings"], [WARNING], "an older, shorter warning list never replaces it")

        self.assertEqual(self.restart(), 0, "startup leaves a finished job alone")
        after = self.store.get(self.job_id)
        self.assertEqual((after["status"], after["done"], after["warnings"]), ("complete", 3, [WARNING]))
        with mock.patch.object(main, "_job_store", self.store):
            served = asyncio.run(main.embed_status(self.job_id))
        self.assertEqual((served["complete"], served["done"], served["total"]), (True, 3, 3),
                         "a client reconnecting after the restart sees the final state")

    def test_a_batch_that_grows_after_finishing(self):
        async def scenario(gate):
            main._job_create(self.job_id, 2)
            main._job_progress(self.job_id)
            main._job_progress(self.job_id)
            main._job_finish(self.job_id)          # the first chunk ends…
            main._job_extend(self.job_id, 1)       # …and the next joins the same job
            self.assertEqual(self.store.get(self.job_id)["status"], "running")
            main._job_progress(self.job_id)
            gate.release([2])                      # the newest count lands first
            gate.release([0, 1])
            row = self.store.get(self.job_id)
            self.assertEqual((row["status"], row["done"], row["total"]), ("running", 3, 3))
            main._job_finish(self.job_id)

        self.run_held(scenario)
        row = self.store.get(self.job_id)
        self.assertEqual((row["status"], row["done"], row["total"]), ("complete", 3, 3))

    def test_a_job_cut_short_by_a_restart_keeps_its_last_count(self):
        async def scenario(gate):
            main._job_create(self.job_id, 4)
            main._job_progress(self.job_id)
            main._job_progress(self.job_id, WARNING)
            gate.release([1, 0])

        self.run_held(scenario)
        self.assertEqual(self.restart(), 1)
        row = self.store.get(self.job_id)
        self.assertEqual((row["status"], row["complete"], row["done"], row["warnings"]),
                         ("interrupted", True, 2, [WARNING]))
        listed = [job for job in self.store.list_interrupted() if job["job_id"] == self.job_id]
        self.assertEqual([(job["done"], job["total"]) for job in listed], [(2, 4)])


if __name__ == "__main__":
    unittest.main()
