"""Writing the match cache never holds up the event loop.

    python -m unittest tests.test_cache_writes

Every save rewrites the whole cache file: about 100 ms at 10,000 entries. Routes
that save it hand the write to a worker thread, so other requests keep being
answered meanwhile.
"""

import asyncio
import os
import tempfile
import threading
import unittest
from pathlib import Path
from unittest import mock

os.environ.setdefault("DATA_DIR", tempfile.mkdtemp(prefix="amm-cache-write-test-"))
os.environ.setdefault("AMM_NATIVE", "1")
os.environ.setdefault("AMM_UPDATE_CHECK", "0")

from app import main  # noqa: E402
from tests.settled_client import SettledClient  # noqa: E402
from tests.test_api_path_policy import PathFixture  # noqa: E402
from tests.test_fingerprint_matching import FakeStashDB, KNOWN_PHASH  # noqa: E402

OSHASH = "00112233aabbccdd"
SCENE = {"id": "scene-1", "title": "Morning Light", "source": "tpdb"}
WORKER_THREAD_PREFIX = "asyncio_"   # the event loop's default executor


class Request:
    async def is_disconnected(self):
        return False


class CacheWriteCase(PathFixture):
    """Records which thread each write of the match cache ran on."""

    def setUp(self):
        super().setUp()
        self.writers = []
        store = main._JsonStore(self.root / "match_cache.json", dict)
        real_write = store._write_file

        def recorded_write(text):
            self.writers.append(threading.current_thread().name)
            real_write(text)

        store._write_file = recorded_write
        for target, value in (("_match_cache_store", store), ("_add_known_site", lambda *names: None)):
            patcher = mock.patch.object(main, target, value)
            patcher.start()
            self.addCleanup(patcher.stop)
        self.store = store

    def assert_written_off_the_loop(self):
        self.assertTrue(self.writers, "the cache was written")
        for name in self.writers:
            self.assertTrue(name.startswith(WORKER_THREAD_PREFIX), f"written on {name}")

    def scanned(self):
        entry = main._build_file_entry(self.video, set(), False, {})
        return {**entry, "phash": KNOWN_PHASH, "phash_algorithm": main.phash_algorithm()}


class RouteTest(CacheWriteCase):
    def test_confirming_a_match(self):
        response = self.client.post("/api/confirm-match", json={"oshash": OSHASH, "scene": SCENE})
        self.assertEqual(response.status_code, 200, response.text)
        self.assert_written_off_the_loop()
        self.assertTrue(self.store.get_key(OSHASH)["user_confirmed"])

    def test_a_rename(self):
        response = self.client.post("/api/rename", json={
            "action": "move", "embed_mode": "nfo_only", "on_conflict": "fail",
            "operations": [{"old_path": str(self.video), "scene_data": SCENE,
                            "file_data": {"path": str(self.video), "oshash": OSHASH},
                            "template": "{scene}", "flat": True}]})
        self.assertTrue(response.json()["results"][0]["success"], response.text)
        self.assert_written_off_the_loop()
        self.assertTrue(self.store.get_key(OSHASH)["user_confirmed"])

    def test_a_match_run_and_a_match_stream(self):
        entry = self.scanned()
        with mock.patch.object(main, "stashdb", FakeStashDB()):
            matched = self.client.post("/api/match", json={"files": [entry], "datasource": "stashdb"})
            self.assertEqual(matched.json()["matches"][0]["match"]["id"], "scene-1")
            self.assert_written_off_the_loop()
            self.writers.clear()

            async def stream():
                session = await main.create_match_session(
                    main.MatchRequest(files=[entry], datasource="stashdb", refresh=True))
                response = await main.match_stream(Request(), session["session_id"])
                return [chunk async for chunk in response.body_iterator]

            events = asyncio.run(stream())
        self.assertIn("event: done", events[-1])
        self.assert_written_off_the_loop()
        self.assertEqual(len(self.writers), 1, "one write for the whole run")
        self.assertEqual(self.store.get_key(entry["oshash"])["scene"]["id"], "scene-1",
                         "and it is there by the time the stream says done")

    def test_a_stream_cut_short_still_keeps_what_it_matched(self):
        entry = self.scanned()

        async def read_one_result():
            session = await main.create_match_session(
                main.MatchRequest(files=[entry], datasource="stashdb", refresh=True))
            response = await main.match_stream(Request(), session["session_id"])
            events = response.body_iterator
            async for chunk in events:
                if chunk.startswith("event: result"):
                    break
            await events.aclose()

        with mock.patch.object(main, "stashdb", FakeStashDB()):
            asyncio.run(read_one_result())
        self.assertEqual(self.store.get_key(entry["oshash"])["scene"]["id"], "scene-1")


class SerializedInPiecesTest(unittest.TestCase):
    VALUES = (
        {}, [], {"a": 1}, [1, "two", None, 3.5, True],
        {"é": {"nested": ["ü", {"deep": None}], "quote": 'say "hi"', "slash": "a/b\\c"}, "second": []},
        [{"path": "/m/a.mp4", "n": 1}, {"path": "/m/ü.mp4", "n": 2}],
        {1: "a key that is not text", "b": 2}, "just text", 7, None,
    )

    def test_the_text_is_what_one_call_would_write(self):
        import json
        for value in self.VALUES:
            with self.subTest(value=str(value)[:40]):
                self.assertEqual(main._json_in_pieces(value), json.dumps(value, ensure_ascii=False))

    def test_no_single_call_serializes_a_whole_store(self):
        import json
        entries = {f"{number:016x}": {"scene": {"title": "T"}} for number in range(50)}
        longest = []
        real_dumps = json.dumps

        def measured(value, **options):
            text = real_dumps(value, **options)
            longest.append(len(text))
            return text

        with mock.patch.object(main.json, "dumps", measured):
            whole = main._json_in_pieces(entries)
        self.assertLess(max(longest), len(whole) // 10)

    def test_an_entry_moved_while_the_text_is_made_is_in_it_once(self):
        """Nothing is held between entries, so another thread can move one meanwhile."""
        import json
        entries = {"a": {"n": 1}, "b": {"n": 2}, "c": {"n": 3}}

        class MovesAnEntryAfterTheListing:
            entered = 0

            def __enter__(self):
                self.entered += 1
                if self.entered == 2:
                    entries["moved"] = entries.pop("c")
                    entries["b"]["n"] = 20

            def __exit__(self, *exception):
                return False

        text = main._json_in_pieces(entries, MovesAnEntryAfterTheListing())
        self.assertEqual(json.loads(text), {"a": {"n": 1}, "b": {"n": 20}, "c": {"n": 3}})

    def test_a_store_reads_back_what_it_wrote(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "store.json"
            store = main._JsonStore(path, dict)
            store.mutate(lambda cache: cache.update({"é": {"scene": {"title": "Ü"}}, "plain": [1, 2]}) or True)
            self.assertEqual(main._JsonStore(path, dict).get(), {"é": {"scene": {"title": "Ü"}}, "plain": [1, 2]})


class ReadersDoNotWaitTest(unittest.TestCase):
    """The store is not locked for the length of a write, only an entry at a time."""

    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.path = Path(directory.name) / "store.json"
        self.store = main._JsonStore(self.path, dict)
        self.store.mutate(lambda cache: cache.update({"a": {"n": 1}, "b": {"n": 2}}) or True)
        self.writing = threading.Event()
        self.may_finish = threading.Event()
        self.addCleanup(self.may_finish.set)
        real_write = self.store._write_temporary

        def held_write(tmp, text):
            self.writing.set()
            self.may_finish.wait(5)
            real_write(tmp, text)

        self.store._write_temporary = held_write

    def on_disk(self) -> dict:
        return main._JsonStore(self.path, dict).get()

    def during_a_write(self, work):
        """Run `work` on another thread while a write is held up; what it returned, or None if it waited."""
        self.store.mutate(lambda cache: cache.update({"c": {"n": 3}}) or True, defer=True)
        writer = threading.Thread(target=self.store.flush)
        writer.start()
        self.assertTrue(self.writing.wait(5))
        done = []
        worker = threading.Thread(target=lambda: done.append(work()))
        worker.start()
        worker.join(1)
        waited = worker.is_alive()
        self.may_finish.set()
        writer.join(5)
        worker.join(5)
        return None if waited else done[0]

    def test_a_read_does_not_wait_for_a_write(self):
        self.assertEqual(self.during_a_write(lambda: self.store.get_key("a")), {"n": 1})

    def test_a_change_made_during_a_write_is_kept_for_the_next_one(self):
        change = lambda: self.store.mutate(lambda cache: cache.update({"d": {"n": 4}}) or True, defer=True)  # noqa: E731
        self.assertTrue(self.during_a_write(change))
        self.assertNotIn("d", self.on_disk(), "the write under way had already taken its copy")
        self.assertTrue(self.store.flush(), "so the store still has something to save")
        self.assertEqual(self.on_disk()["d"], {"n": 4})
        self.assertFalse(self.store.flush())

    def test_an_entry_moved_during_a_write_is_never_missing_from_the_file(self):
        def move(cache):
            cache["moved"] = cache.pop("a")
            return True

        self.during_a_write(lambda: self.store.mutate(move, defer=True))
        self.assertEqual(self.on_disk()["a"], {"n": 1}, "the file has it under the old name until the next write")
        self.store.flush()
        self.assertEqual(self.on_disk()["moved"], {"n": 1})

    def test_two_saves_at_once_both_reach_the_file(self):
        self.may_finish.set()
        savers = [threading.Thread(target=self.store.mutate, args=(lambda cache, n=n: cache.update({f"k{n}": n}) or True,))
                  for n in range(8)]
        for saver in savers:
            saver.start()
        for saver in savers:
            saver.join(5)
        self.assertEqual({key: value for key, value in self.on_disk().items() if key.startswith("k")},
                         {f"k{n}": n for n in range(8)})

    def test_a_write_that_fails_is_tried_again(self):
        self.may_finish.set()
        self.store.mutate(lambda cache: cache.update({"c": {"n": 3}}) or True, defer=True)
        with mock.patch.object(self.store, "_write_temporary", side_effect=OSError("disk full")):
            with self.assertRaises(OSError):
                self.store.flush()
        self.assertNotIn("c", self.on_disk())
        self.assertTrue(self.store.flush())
        self.assertEqual(self.on_disk()["c"], {"n": 3})


class LoopStaysFreeTest(CacheWriteCase):
    def test_other_work_goes_on_while_the_cache_is_written(self):
        writing = threading.Event()
        may_finish = threading.Event()
        real_write = self.store._write_file

        def slow_write(text):
            writing.set()
            may_finish.wait(5)
            real_write(text)

        self.store._write_file = slow_write

        async def confirm_while_ticking():
            confirming = asyncio.create_task(main.confirm_match(
                main.ConfirmMatchRequest(oshash=OSHASH, scene=SCENE)))
            await asyncio.to_thread(writing.wait, 5)
            ticks = 0
            for _tick in range(20):
                await asyncio.sleep(0)
                ticks += 1
            still_writing = not confirming.done()
            may_finish.set()
            await confirming
            return ticks, still_writing

        ticks, still_writing = asyncio.run(confirm_while_ticking())
        self.assertTrue(still_writing)
        self.assertEqual(ticks, 20, "the loop kept running during the write")


if __name__ == "__main__":
    unittest.main()
