"""F14: a fingerprint batch only rules out what it actually searched.

The provider is a stand-in that records every request; the files are real
temporary files, so OSHash and catalog reuse run for real. pHash computation is
counted, not run.
"""

import asyncio
import os
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

os.environ.setdefault("DATA_DIR", tempfile.mkdtemp(prefix="amm-fingerprint-test-"))
os.environ.setdefault("AMM_NATIVE", "1")
os.environ.setdefault("AMM_UPDATE_CHECK", "0")

from app import main  # noqa: E402
from app.api import stashdb as stashdb_module  # noqa: E402
from app.api.stashdb import StashDBScene  # noqa: E402
from app.core.catalog import Catalog  # noqa: E402
from app.core.operations import child_processes  # noqa: E402
from tests.settled_client import SettledClient  # noqa: E402

KNOWN_PHASH = "f0f0f0f0f0f0f0f0"
SCENE = StashDBScene(id="scene-1", title="The Fixture Scene", site="Studio")


class FakeStashDB:
    """Answers like StashDB would, and remembers what it was asked."""

    def __init__(self, batch_answer=None):
        self.batch_answer = batch_answer     # callable(groups) -> response, or None for the real shape
        self.batches: list[list] = []
        self.singles: list[dict] = []
        self.last_error = None

    def _scenes_for(self, group):
        return [SCENE] if any(fp["hash"] == KNOWN_PHASH for fp in group) else []

    async def find_by_fingerprints_batch(self, groups):
        self.batches.append(groups)
        if self.batch_answer is not None:
            return self.batch_answer(groups)
        return [self._scenes_for(group) for group in groups]

    async def find_by_fingerprint(self, oshash=None, phash=None):
        self.singles.append({"oshash": oshash, "phash": phash})
        return [SCENE] if phash == KNOWN_PHASH else []

    async def search_scene(self, *arguments, **options):
        return []

    async def find_scene_by_id(self, *arguments, **options):
        return None


class Fixture(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.catalog = Catalog(self.root / "catalog.db")
        self.addCleanup(self.catalog.close)
        self.decodes = []

        async def decode(path, duration=None):
            self.decodes.append(path)
            return KNOWN_PHASH

        store = main._JsonStore(self.root / "match_cache.json", dict)
        # One file is matched at a time here, so a lookup does not wait for others to join it.
        for target, value in (("catalog", self.catalog), ("compute_phash_ffmpeg", decode),
                              ("_match_cache_store", store), ("_FP_JOIN_SECONDS", 0)):
            patcher = mock.patch.object(main, target, value)
            patcher.start()
            self.addCleanup(patcher.stop)

    def file(self, name="scene.mp4", content=b"x" * 200_000):
        path = self.root / name
        path.write_bytes(content)
        entry = main._build_file_entry(path, set(), False, {})
        return entry

    def use(self, provider):
        patcher = mock.patch.object(main, "stashdb", provider)
        patcher.start()
        self.addCleanup(patcher.stop)
        return provider

    def match(self, files, provider):
        self.use(provider)

        async def run():
            prefetched = await main._prefetch_stashdb_fingerprints(files, False)
            semaphore = asyncio.Semaphore(5)
            return await asyncio.gather(*[
                main._match_one_stashdb(f, semaphore, prefetched.get(i)) for i, f in enumerate(files)])
        return asyncio.run(run())


class TierTest(Fixture):
    def test_an_oshash_miss_still_tries_the_phash(self):
        provider = FakeStashDB()
        [result] = self.match([self.file()], provider)
        self.assertEqual(result["match"]["id"], "scene-1")
        self.assertEqual(result["match_method"], "fingerprint")
        self.assertEqual(len(self.decodes), 1)
        self.assertEqual(provider.singles, [{"oshash": None, "phash": KNOWN_PHASH}],
                         "the OSHash the batch searched is not asked again")

    def test_a_reusable_phash_goes_in_the_batch_and_is_not_computed(self):
        entry = self.file()
        entry["phash"] = KNOWN_PHASH
        entry["phash_algorithm"] = main.phash_algorithm()
        provider = FakeStashDB()
        [result] = self.match([entry], provider)
        self.assertEqual(result["match"]["id"], "scene-1")
        self.assertEqual(self.decodes, [])
        self.assertEqual(provider.singles, [])
        self.assertIn("PHASH", {fp["algorithm"] for fp in provider.batches[0][0]})

    def test_a_searched_phash_miss_is_not_computed_again(self):
        entry = self.file()
        entry["phash"] = "0000000000000001"
        entry["phash_algorithm"] = main.phash_algorithm()
        provider = FakeStashDB()
        [result] = self.match([entry], provider)
        self.assertIsNone(result["match"])
        self.assertEqual(self.decodes, [])
        self.assertEqual(provider.singles, [], "straight to text search")

    def test_a_batch_hit_needs_nothing_else(self):
        provider = FakeStashDB(batch_answer=lambda groups: [[SCENE] for _ in groups])
        [result] = self.match([self.file()], provider)
        self.assertEqual(result["match"]["id"], "scene-1")
        self.assertEqual((self.decodes, provider.singles), ([], []))

    def test_a_failed_batch_falls_back_to_the_full_lookup(self):
        provider = FakeStashDB(batch_answer=lambda groups: None)
        [result] = self.match([self.file()], provider)
        self.assertEqual(result["match"]["id"], "scene-1")
        self.assertIsNotNone(provider.singles[0]["oshash"], "the OSHash was never searched, so it is")

    def test_the_slow_step_is_announced(self):
        provider = self.use(FakeStashDB())
        announced = []
        asyncio.run(main._match_one_stashdb(self.file(), asyncio.Semaphore(1),
                                            {"scenes": [], "searched": {"OSHASH"}},
                                            lambda: announced.append(True)))
        self.assertEqual(announced, [True])
        self.assertEqual(provider.singles[0]["phash"], KNOWN_PHASH)


class BatchShapeTest(Fixture):
    def run_batch(self, count, answered):
        provider = FakeStashDB(batch_answer=lambda groups: [[] for _ in groups[:answered(len(groups))]])
        files = [self.file(f"file{index}.mp4", bytes([index]) * 70_000) for index in range(count)]
        self.use(provider)
        prefetched = asyncio.run(main._prefetch_stashdb_fingerprints(files, False))
        return provider, prefetched

    def test_batches_split_at_forty(self):
        for count, sizes in ((39, [39]), (40, [40]), (41, [40, 1])):
            with self.subTest(files=count):
                provider, prefetched = self.run_batch(count, lambda size: size)
                self.assertEqual([len(batch) for batch in provider.batches], sizes)
                self.assertEqual(sorted(prefetched), list(range(count)))

    def test_a_short_answer_leaves_the_rest_unanswered(self):
        _, prefetched = self.run_batch(41, lambda size: size - 1)
        self.assertNotIn(39, prefetched, "the 40th file of the first batch got no answer")
        self.assertNotIn(40, prefetched, "nor the only file of the second")
        self.assertEqual(prefetched[0]["searched"], {"OSHASH"})

    def test_the_client_marks_unanswered_positions(self):
        client = stashdb_module.StashDBClient.__new__(stashdb_module.StashDBClient)
        client.last_error = None
        client._parse = lambda scene: scene

        async def query(_query, _variables):
            return {"findScenesBySceneFingerprints": [["hit"], "not a list"]}

        client._query = query
        answer = asyncio.run(client.find_by_fingerprints_batch([[1], [2], [3]]))
        self.assertEqual(answer, [["hit"], None, None])


class DecodeLifetimeTest(unittest.TestCase):
    def test_a_decode_that_takes_too_long_is_killed(self):
        async def run():
            process = await child_processes.spawn("sleep", "30", stdout=asyncio.subprocess.PIPE)
            with self.assertRaises(asyncio.TimeoutError):
                await stashdb_module._communicate_or_kill(process, 0.2)
            await process.wait()
            return process.returncode
        self.assertNotEqual(asyncio.run(run()), 0)

    def test_a_cancelled_decode_is_killed(self):
        async def run():
            process = await child_processes.spawn("sleep", "30", stdout=asyncio.subprocess.PIPE)
            waiting = asyncio.create_task(stashdb_module._communicate_or_kill(process, 30))
            await asyncio.sleep(0.2)
            waiting.cancel()
            await asyncio.gather(waiting, return_exceptions=True)
            started = time.monotonic()
            await process.wait()
            return process.returncode, time.monotonic() - started
        returncode, waited = asyncio.run(run())
        self.assertNotEqual(returncode, 0)
        self.assertLess(waited, 5)


class StreamTest(Fixture):
    def test_the_stream_waits_longer_than_one_decode(self):
        self.assertGreater(main._SSE_RESULT_TIMEOUT_S, main.PHASH_MATCH_TIMEOUT)

    def test_the_stream_reports_the_decode_and_the_match(self):
        self.use(FakeStashDB())
        client = SettledClient(main.app)
        session = client.post("/api/match-session", json={"files": [self.file()], "datasource": "stashdb"})
        body = client.get(f"/api/match-stream?session_id={session.json()['session_id']}").text
        self.assertIn("event: stage", body)
        self.assertIn('"stage": "fingerprint"', body)
        self.assertIn("scene-1", body)
        self.assertIn("event: done", body)


if __name__ == "__main__":
    unittest.main()
