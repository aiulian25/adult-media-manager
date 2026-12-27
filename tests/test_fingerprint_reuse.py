"""A video is decoded for its perceptual hash once, and results stream as they are ready.

    python -m unittest tests.test_fingerprint_reuse

The hash made during a match is kept for that exact version of the file whatever
the provider answers, so the next pass decodes nothing. A match run sends each
finished fingerprint batch on its way before asking for the next.
"""

import asyncio
import json
import os
import tempfile
import unittest
from unittest import mock

os.environ.setdefault("DATA_DIR", tempfile.mkdtemp(prefix="amm-reuse-test-"))
os.environ.setdefault("AMM_NATIVE", "1")
os.environ.setdefault("AMM_UPDATE_CHECK", "0")

from app import main  # noqa: E402
from app.core.catalog import file_generation  # noqa: E402
from tests.test_fingerprint_matching import KNOWN_PHASH, SCENE, FakeStashDB, Fixture  # noqa: E402

UNKNOWN_PHASH = "0123456789abcdef"
SPRITE, FRAME = "sprite", "frame"
BATCHES_FOR_A_FULL_SESSION = -(-main._SSE_MAX_FILES // main._FP_BATCH_SIZE)


class NothingFound(FakeStashDB):
    """A provider that has no scene for any fingerprint."""

    def _scenes_for(self, group):
        return []

    async def find_by_fingerprint(self, oshash=None, phash=None):
        self.singles.append({"oshash": oshash, "phash": phash})
        return []


class Unreachable(NothingFound):
    async def find_by_fingerprints_batch(self, groups):
        self.batches.append(groups)
        return None

    async def find_by_fingerprint(self, oshash=None, phash=None):
        self.singles.append({"oshash": oshash, "phash": phash})
        self.last_error = "network"
        return []


class ReuseCase(Fixture):
    def setUp(self):
        super().setUp()
        self.hash_made = UNKNOWN_PHASH
        self.durations_given = []

        async def decode(path, duration=None):
            self.decodes.append(path)
            self.durations_given.append(duration)
            await asyncio.sleep(0)
            return self.hash_made

        patcher = mock.patch.object(main, "compute_phash_ffmpeg", decode)
        patcher.start()
        self.addCleanup(patcher.stop)

    def scanned(self, name="scene.mp4", content=b"x" * 200_000):
        entry = self.file(name, content)
        self.catalog.upsert_scanned([entry])
        return entry

    def stored(self, entry, algorithm=None):
        path = self.root / entry["filename"]
        return self.catalog.get_phash(str(path), file_generation(path.stat()), algorithm or main.phash_algorithm())


class MatchTimeReuseTest(ReuseCase):
    def test_a_second_pass_decodes_nothing_after_a_clean_miss(self):
        entry = self.scanned()
        self.match([entry], NothingFound())
        self.assertEqual(len(self.decodes), 1)
        self.assertEqual(self.stored(entry), UNKNOWN_PHASH, "the hash is kept though nothing was found")
        provider = NothingFound()
        self.match([entry], provider)
        self.assertEqual(len(self.decodes), 1, "the second pass decodes nothing")
        sent = [fingerprint["hash"] for group in provider.batches[0] for fingerprint in group]
        self.assertIn(UNKNOWN_PHASH, sent, "and the kept hash goes out with the batch")

    def test_the_hash_is_kept_when_the_provider_cannot_be_reached(self):
        entry = self.scanned()
        results = self.match([entry], Unreachable())
        self.assertEqual(self.stored(entry), UNKNOWN_PHASH)
        self.assertIsNone(results[0]["match"], "the outage is still not a match")
        self.match([entry], Unreachable())
        self.assertEqual(len(self.decodes), 1)

    def test_a_file_never_scanned_is_remembered_too(self):
        entry = self.file()
        self.match([entry], NothingFound())
        self.match([entry], NothingFound())
        self.assertEqual(len(self.decodes), 1)
        self.catalog.upsert_scanned([entry])
        self.assertEqual(self.stored(entry), UNKNOWN_PHASH, "a later scan of the same version keeps it")

    def test_a_failed_decode_stores_nothing_and_is_tried_again(self):
        entry = self.scanned()
        self.hash_made = None
        self.match([entry], NothingFound())
        self.assertIsNone(self.stored(entry))
        self.match([entry], NothingFound())
        self.assertEqual(len(self.decodes), 2)

    def test_a_file_replaced_at_the_same_path_is_decoded_again(self):
        entry = self.scanned()
        self.match([entry], NothingFound())
        replaced = self.scanned(content=b"y" * 200_001)
        self.assertIsNone(self.stored(replaced), "the old version's hash is not this file's")
        self.match([replaced], NothingFound())
        self.assertEqual(len(self.decodes), 2)

    def test_a_file_replaced_while_it_was_decoded_keeps_no_hash(self):
        entry = self.scanned()
        path = self.root / entry["filename"]

        async def decode_while_replaced(decoded_path, duration=None):
            self.decodes.append(decoded_path)
            path.write_bytes(b"z" * 200_002)
            return UNKNOWN_PHASH

        with mock.patch.object(main, "compute_phash_ffmpeg", decode_while_replaced):
            provider = NothingFound()
            self.match([entry], provider)
        self.assertIsNone(self.stored(entry))
        self.assertFalse([single for single in provider.singles if single["phash"]],
                         "and a hash of unknown content is not sent")

    def test_a_hash_from_another_algorithm_is_not_reused(self):
        entry = self.scanned()
        with mock.patch.object(main, "phash_algorithm", lambda: FRAME):
            self.match([entry], NothingFound())
            self.assertEqual(self.stored(entry, FRAME), UNKNOWN_PHASH)
        with mock.patch.object(main, "phash_algorithm", lambda: SPRITE):
            self.assertIsNone(self.stored(entry, SPRITE))
            self.match([entry], NothingFound())
            self.assertEqual(len(self.decodes), 2)
            self.assertEqual(self.stored(entry, SPRITE), UNKNOWN_PHASH)

    def test_two_requests_for_the_same_version_share_one_decode(self):
        entry = self.scanned()
        self.use(NothingFound())

        async def both():
            semaphore = asyncio.Semaphore(5)
            return await asyncio.gather(main._match_one_stashdb(dict(entry), semaphore),
                                        main._match_one_stashdb(dict(entry), semaphore))
        asyncio.run(both())
        self.assertEqual(len(self.decodes), 1)

    def test_a_caller_that_gives_up_does_not_lose_the_decode_for_the_other(self):
        entry = self.scanned()
        self.use(NothingFound())
        release = None

        async def slow_decode(path, duration=None):
            self.decodes.append(path)
            await release.wait()
            return UNKNOWN_PHASH

        async def one_gives_up():
            nonlocal release
            release = asyncio.Event()
            semaphore = asyncio.Semaphore(5)
            impatient = asyncio.create_task(main._match_one_stashdb(dict(entry), semaphore))
            patient = asyncio.create_task(main._match_one_stashdb(dict(entry), semaphore))
            while not self.decodes:
                await asyncio.sleep(0.01)
            impatient.cancel()
            release.set()
            return await patient

        with mock.patch.object(main, "compute_phash_ffmpeg", slow_decode):
            asyncio.run(one_gives_up())
        self.assertEqual(len(self.decodes), 1)
        self.assertEqual(self.stored(entry), UNKNOWN_PHASH)

    def test_a_shutdown_during_a_decode_keeps_nothing_and_leaves_nothing_behind(self):
        entry = self.scanned()
        self.use(NothingFound())

        async def never_finishes(path, duration=None):
            self.decodes.append(path)
            await asyncio.Event().wait()

        async def shut_down_mid_decode():
            matching = asyncio.create_task(main._match_one_stashdb(dict(entry), asyncio.Semaphore(1)))
            while not self.decodes:
                await asyncio.sleep(0.01)
            return matching   # the loop closes here, as it does when the server stops

        with mock.patch.object(main, "compute_phash_ffmpeg", never_finishes):
            matching = asyncio.run(shut_down_mid_decode())
        self.assertTrue(matching.cancelled())
        self.assertIsNone(self.stored(entry))
        self.assertEqual([key for key in main._phash_decodes if key[0] == str(self.root / entry["filename"])], [])

    def test_only_so_many_videos_are_decoded_at_once(self):
        entries = [self.scanned(f"scene-{number}.mp4", bytes([number]) * 200_000)
                   for number in range(main._LIVE_DECODE_LIMIT + 3)]
        self.use(NothingFound())
        running = peak = 0

        async def counted_decode(path, duration=None):
            nonlocal running, peak
            running += 1
            peak = max(peak, running)
            await asyncio.sleep(0.01)
            running -= 1
            return UNKNOWN_PHASH

        async def all_at_once():
            semaphore = asyncio.Semaphore(len(entries))
            await asyncio.gather(*[main._match_one_stashdb(entry, semaphore) for entry in entries])

        with mock.patch.object(main, "compute_phash_ffmpeg", counted_decode):
            asyncio.run(all_at_once())
        self.assertEqual(peak, main._LIVE_DECODE_LIMIT)


class ScanReuseTest(ReuseCase):
    def scan(self, path):
        known = self.catalog.get_scanned([str(path)])
        entry = main._build_file_entry(path, set(), False, known)
        self.catalog.upsert_scanned([entry])
        return entry

    def setUp(self):
        super().setUp()
        self.scan_decodes = []
        self.scan_durations = []

        def decode(path, duration=None):
            self.scan_decodes.append(path)
            self.scan_durations.append(duration)
            return KNOWN_PHASH

        for target, value in (("compute_phash_ffmpeg_sync", decode), ("_SCAN_PHASH", True),
                              ("_probe_duration_seconds", lambda path: 1200.0)):
            patcher = mock.patch.object(main, target, value)
            patcher.start()
            self.addCleanup(patcher.stop)
        self.video = self.root / "scene.mp4"
        self.video.write_bytes(b"x" * 200_000)

    def test_a_second_scan_of_an_unchanged_file_decodes_nothing(self):
        first = self.scan(self.video)
        second = self.scan(self.video)
        self.assertEqual(len(self.scan_decodes), 1)
        self.assertEqual((first["phash"], second["phash"]), (KNOWN_PHASH, KNOWN_PHASH))
        self.assertEqual(second["phash_algorithm"], main.phash_algorithm())

    def test_a_scan_hands_on_a_hash_a_match_made(self):
        entry = self.scan(self.video)
        self.assertEqual(len(self.scan_decodes), 1)
        self.catalog.save_phash(str(self.video), file_generation(self.video.stat()), UNKNOWN_PHASH,
                                main.phash_algorithm(), entry["oshash"])
        with mock.patch.object(main, "_SCAN_PHASH", False):
            again = self.scan(self.video)
        self.assertEqual(again["phash"], UNKNOWN_PHASH)
        self.assertEqual(len(self.scan_decodes), 1)

    def test_a_changed_file_and_a_changed_algorithm_are_decoded_again(self):
        self.scan(self.video)
        self.video.write_bytes(b"y" * 200_001)
        self.scan(self.video)
        self.assertEqual(len(self.scan_decodes), 2)
        with mock.patch.object(main, "phash_algorithm", lambda: FRAME):
            self.scan(self.video)
        self.assertEqual(len(self.scan_decodes), 3)

    def test_a_file_replaced_while_the_scan_decoded_it_gets_no_hash(self):
        def decode_while_replaced(path, duration=None):
            path.write_bytes(b"z" * 200_002)
            return KNOWN_PHASH

        with mock.patch.object(main, "compute_phash_ffmpeg_sync", decode_while_replaced):
            self.assertIsNone(self.scan(self.video)["phash"])

    def test_a_scan_without_a_known_duration_still_probes_it(self):
        with mock.patch.object(main, "_SCAN_PROBE_DURATION", False):
            self.scan(self.video)
        probes = []
        with mock.patch.object(main, "_probe_duration_seconds", lambda path: probes.append(path) or 1200.0):
            entry = self.scan(self.video)
        self.assertEqual((len(probes), entry["duration_seconds"]), (1, 1200.0))


class SavePhashTest(ReuseCase):
    def test_a_hash_is_saved_only_for_the_version_the_catalog_holds(self):
        entry = self.scanned()
        path = self.root / entry["filename"]
        generation = file_generation(path.stat())
        stale = {**generation, "modified_ns": generation["modified_ns"] - 1}
        self.assertFalse(self.catalog.save_phash(str(path), stale, UNKNOWN_PHASH, SPRITE, entry["oshash"]))
        self.assertIsNone(self.stored(entry, SPRITE))
        self.assertTrue(self.catalog.save_phash(str(path), generation, UNKNOWN_PHASH, SPRITE, entry["oshash"]))
        self.assertEqual(self.stored(entry, SPRITE), UNKNOWN_PHASH)

    def test_saving_a_hash_leaves_a_match_decision_alone(self):
        entry = self.scanned()
        path = self.root / entry["filename"]
        self.catalog.mark_organized(str(path), oshash=entry["oshash"], scene_id="scene-1", source="stashdb",
                                    confidence=100.0, confirmed=True)
        self.catalog.save_phash(str(path), file_generation(path.stat()), UNKNOWN_PHASH, SPRITE, entry["oshash"])
        state = self.catalog.get_states([str(path)])[str(path)]
        self.assertEqual((state["user_confirmed"], state["canonical_scene_id"]), (True, "scene-1"))

    def test_a_payload_that_went_through_a_browser_still_counts_as_this_version(self):
        entry = self.scanned()
        path = self.root / entry["filename"]
        through_browser = json.loads(json.dumps({**entry, "phash": KNOWN_PHASH, "phash_algorithm": main.phash_algorithm(),
                                                 "modified_ns": float(entry["modified_ns"])}))
        with mock.patch.object(self.catalog, "get_phash", side_effect=AssertionError("the payload was enough")):
            self.assertEqual(main._cheap_phash(through_browser, path), KNOWN_PHASH)


SHORT_PHASH = "f0f0f0f0f0f0f"        # a hash whose first digits are zero is written without them
SHORTEST_PHASH = "0"
KNOWN_DURATION = 1234.567891


class SerializationTest(ReuseCase):
    """The sprite hash is hex without padding, so it is not always sixteen digits."""

    def test_a_hash_shorter_than_sixteen_digits_is_reused_like_any_other(self):
        for made in (SHORT_PHASH, SHORTEST_PHASH):
            with self.subTest(hash=made):
                entry = self.scanned(f"{made}.mp4", made.encode() * 50_000)
                self.hash_made = made
                self.decodes.clear()
                self.match([entry], NothingFound())
                self.assertEqual(self.stored(entry), made, "stored exactly as it was made")
                provider = NothingFound()
                self.match([entry], provider)
                self.assertEqual(len(self.decodes), 1, "and not decoded a second time")
                self.assertIn(made, [fingerprint["hash"] for group in provider.batches[0] for fingerprint in group])

    def test_a_short_hash_in_the_scan_result_is_accepted_too(self):
        entry = {**self.scanned(), "phash": SHORT_PHASH, "phash_algorithm": main.phash_algorithm()}
        self.assertEqual(main._cheap_phash(entry, self.root / entry["filename"]), SHORT_PHASH)

    def test_something_that_is_not_a_hash_is_still_refused(self):
        path = self.root / self.scanned()["filename"]
        for not_a_hash in ("", "F0F0", "g0f0", "f0f0f0f0f0f0f0f0f", "f0 f0", 12, None):
            with self.subTest(value=str(not_a_hash)):
                entry = {**self.scanned(), "phash": not_a_hash, "phash_algorithm": main.phash_algorithm()}
                self.assertIsNone(main._cheap_phash(entry, path))

    def test_a_legacy_decimal_hash_is_kept_apart_from_a_sprite_hash(self):
        entry = self.scanned()
        path = self.root / entry["filename"]
        generation = file_generation(path.stat())
        self.catalog.save_phash(str(path), generation, "17361641481138401520", FRAME, entry["oshash"])
        self.assertEqual(self.stored(entry, FRAME), "17361641481138401520")
        self.assertIsNone(self.stored(entry, SPRITE))
        with mock.patch.object(main, "phash_algorithm", lambda: SPRITE):
            self.assertIsNone(main._cheap_phash(entry, path))


class KnownDurationTest(ReuseCase):
    """A duration already measured for this version of the file is handed to the decoder."""

    def with_duration(self, entry, duration=KNOWN_DURATION):
        self.catalog.upsert_scanned([{**entry, "duration_seconds": duration}])
        return entry

    def test_a_match_passes_on_the_duration_the_catalog_holds_for_this_version(self):
        entry = self.with_duration(self.file())
        self.match([entry], NothingFound())
        self.assertEqual(self.durations_given, [KNOWN_DURATION])

    def test_a_duration_the_request_claims_is_not_trusted(self):
        entry = {**self.scanned(), "duration_seconds": 5.0}
        self.catalog.upsert_scanned([{**entry, "duration_seconds": None}])
        self.match([entry], NothingFound())
        self.assertEqual(self.durations_given, [None])

    def test_a_duration_measured_for_an_earlier_version_is_not_used(self):
        entry = self.with_duration(self.file())
        (self.root / entry["filename"]).write_bytes(b"y" * 200_001)
        replaced = main._build_file_entry(self.root / entry["filename"], set(), False, {})
        self.match([replaced], NothingFound())
        self.assertEqual(self.durations_given, [None])

    def test_a_scan_passes_on_the_duration_it_has_just_measured_or_reused(self):
        video = self.root / "scanned.mp4"
        video.write_bytes(b"x" * 200_000)
        durations = []

        def decode(path, duration=None):
            durations.append(duration)
            return KNOWN_PHASH

        with mock.patch.object(main, "compute_phash_ffmpeg_sync", decode), mock.patch.object(main, "_SCAN_PHASH", True), \
                mock.patch.object(main, "_probe_duration_seconds", lambda path: KNOWN_DURATION):
            main._build_file_entry(video, set(), False, {})
        self.assertEqual(durations, [KNOWN_DURATION])


WINDOW_SECONDS = 0.05
OSHASHES = [f"{number:016x}" for number in range(60)]


class JoinedLookupsTest(unittest.TestCase):
    """Hashes computed at nearly the same time are looked up in one request."""

    def setUp(self):
        self.provider = FakeStashDB(batch_answer=lambda groups: [[group[0]["hash"]] for group in groups])
        self.provider.find_by_fingerprint = self.alone
        for target, value in (("stashdb", self.provider), ("_FP_JOIN_SECONDS", WINDOW_SECONDS)):
            patcher = mock.patch.object(main, target, value)
            patcher.start()
            self.addCleanup(patcher.stop)

    async def alone(self, oshash=None, phash=None):
        self.provider.singles.append({"oshash": oshash, "phash": phash})
        return [f"alone:{oshash}"]

    def look_up(self, count, gap=0.0):
        async def run():
            lookups = main._fingerprint_lookups()

            async def one(position):
                await asyncio.sleep(position * gap)
                return await lookups.scenes({"OSHASH": OSHASHES[position]})

            return await asyncio.gather(*[one(position) for position in range(count)])
        return asyncio.run(run())

    def test_a_lookup_on_its_own_is_asked_as_before(self):
        self.assertEqual(self.look_up(1), [[f"alone:{OSHASHES[0]}"]])
        self.assertEqual((len(self.provider.singles), self.provider.batches), (1, []))

    def test_lookups_made_together_cost_one_request_and_each_gets_its_own_answer(self):
        answers = self.look_up(5)
        self.assertEqual(answers, [[OSHASHES[position]] for position in range(5)])
        self.assertEqual(([len(batch) for batch in self.provider.batches], self.provider.singles), ([5], []))

    def test_lookups_too_far_apart_are_not_held_for_each_other(self):
        self.look_up(3, gap=WINDOW_SECONDS * 3)
        self.assertEqual((len(self.provider.singles), self.provider.batches), (3, []))

    def test_a_full_request_is_sent_without_waiting(self):
        with mock.patch.object(main, "_FP_JOIN_SECONDS", 3600):
            answers = self.look_up(main._FP_BATCH_SIZE)
        self.assertEqual(len(answers), main._FP_BATCH_SIZE)
        self.assertEqual([len(batch) for batch in self.provider.batches], [main._FP_BATCH_SIZE])

    def test_more_than_one_request_is_split(self):
        self.look_up(main._FP_BATCH_SIZE + 5)
        self.assertEqual([len(batch) for batch in self.provider.batches], [main._FP_BATCH_SIZE, 5])

    def test_a_request_that_is_not_answered_leaves_each_file_to_be_asked_alone(self):
        self.provider.batch_answer = lambda groups: None
        answers = self.look_up(3)
        self.assertEqual(answers, [[f"alone:{OSHASHES[position]}"] for position in range(3)])

    def test_a_position_that_is_not_answered_is_asked_alone_and_the_rest_are_not(self):
        self.provider.batch_answer = lambda groups: [[groups[0][0]["hash"]], None, [groups[2][0]["hash"]]]
        answers = self.look_up(3)
        self.assertEqual(answers, [[OSHASHES[0]], [f"alone:{OSHASHES[1]}"], [OSHASHES[2]]])
        self.assertEqual(len(self.provider.singles), 1)

    def test_a_caller_that_gives_up_does_not_cost_the_others_their_answer(self):
        async def run():
            lookups = main._fingerprint_lookups()
            leaving = asyncio.create_task(lookups.scenes({"OSHASH": OSHASHES[0]}))
            staying = asyncio.create_task(lookups.scenes({"OSHASH": OSHASHES[1]}))
            await asyncio.sleep(0)
            leaving.cancel()
            return await staying

        self.assertEqual(asyncio.run(run()), [OSHASHES[1]])

    def test_a_request_that_breaks_is_reported_to_every_caller_and_none_is_left_waiting(self):
        def broken(groups):
            raise RuntimeError("the provider answer could not be read")

        self.provider.batch_answer = broken

        async def run():
            lookups = main._fingerprint_lookups()
            return await asyncio.gather(*[lookups.scenes({"OSHASH": OSHASHES[position]}) for position in range(3)],
                                        return_exceptions=True)

        self.assertEqual([type(answer) for answer in asyncio.run(run())], [RuntimeError] * 3)

    def test_a_shutdown_while_lookups_wait_ends_cleanly(self):
        async def run():
            waiting = asyncio.create_task(main._fingerprint_lookups().scenes({"OSHASH": OSHASHES[0]}))
            await asyncio.sleep(0)
            return waiting   # the loop closes with the lookup still waiting to be sent

        with mock.patch.object(main, "_FP_JOIN_SECONDS", 3600):
            waiting = asyncio.run(run())
        self.assertTrue(waiting.cancelled())
        self.assertEqual((self.provider.singles, self.provider.batches), ([], []))


class JoinedDecodesTest(ReuseCase):
    def test_files_decoded_at_the_same_time_are_looked_up_together(self):
        entries = [self.scanned(f"scene-{number}.mp4", bytes([number]) * 200_000) for number in range(5)]
        provider = self.use(NothingFound())

        async def all_at_once():
            semaphore = asyncio.Semaphore(len(entries))
            searched = {"scenes": [], "searched": {"OSHASH"}}
            await asyncio.gather(*[main._match_one_stashdb(entry, semaphore, dict(searched)) for entry in entries])

        with mock.patch.object(main, "_FP_JOIN_SECONDS", WINDOW_SECONDS):
            asyncio.run(all_at_once())
        self.assertEqual(len(self.decodes), 5)
        self.assertEqual(([len(batch) for batch in provider.batches], provider.singles), ([5], []),
                         "five decoded hashes, one request")


class Request:
    async def is_disconnected(self):
        return False


class StreamOrderTest(ReuseCase):
    def stream(self, files, provider, refresh=True, datasource="stashdb"):
        """The stream's events in order, each with the number of batches asked for by then."""
        self.use(provider)

        async def read():
            session = await main.create_match_session(
                main.MatchRequest(files=files, datasource=datasource, refresh=refresh))
            response = await main.match_stream(Request(), session["session_id"])
            events = []
            async for chunk in response.body_iterator:
                name, _newline, data = chunk.partition("\n")
                events.append((name.removeprefix("event: "), json.loads(data.removeprefix("data: ")),
                               len(provider.batches)))
            return events
        return asyncio.run(read())

    def many_files(self, count):
        template = self.scanned()
        return [{**template, "oshash": f"{number:016x}", "phash": KNOWN_PHASH,
                 "phash_algorithm": main.phash_algorithm()} for number in range(count)]

    def test_the_first_results_arrive_before_the_last_batch_is_asked_for(self):
        class SlowBatches(FakeStashDB):
            async def find_by_fingerprints_batch(self, groups):
                await asyncio.sleep(0.01)
                return await super().find_by_fingerprints_batch(groups)

        events = self.stream(self.many_files(main._SSE_MAX_FILES), SlowBatches())
        results = [event for event in events if event[0] == "result"]
        self.assertEqual(len(results), main._SSE_MAX_FILES)
        self.assertEqual(results[0][2], 1, "the first result follows the first batch")
        self.assertLess(results[0][2], BATCHES_FOR_A_FULL_SESSION)
        self.assertEqual(sorted(result[1]["index"] for result in results), list(range(main._SSE_MAX_FILES)),
                         "every file is answered once, under its own index")
        self.assertEqual(events[-1][0], "done")
        self.assertEqual(events[-1][1], {"matched": main._SSE_MAX_FILES, "total": main._SSE_MAX_FILES})

    def test_a_remembered_match_is_sent_before_any_batch(self):
        files = self.many_files(main._FP_BATCH_SIZE + 2)
        main._match_cache_confirm(files[-1]["oshash"], {"id": "scene-1", "title": "Remembered"}, "stashdb")
        provider = FakeStashDB()
        events = self.stream(files, provider, refresh=False)
        first = next(event for event in events if event[0] == "result")
        self.assertEqual((first[1]["index"], first[2]), (len(files) - 1, 0))
        self.assertTrue(first[1]["match"]["user_confirmed"])
        asked = sum(len(batch) for batch in provider.batches)
        self.assertEqual(asked, len(files) - 1, "and it is not asked about")

    def test_a_batch_that_is_not_answered_leaves_its_files_to_be_asked_one_by_one(self):
        files = self.many_files(main._FP_BATCH_SIZE + 5)
        failed_once = []

        def first_batch_fails(groups):
            if not failed_once:
                failed_once.append(True)
                return None
            return [[SCENE] for _group in groups]

        provider = FakeStashDB(batch_answer=first_batch_fails)
        events = self.stream(files, provider)
        # Every file is asked about once in its first batch; whatever is asked beyond that is a retry.
        asked_again = len(provider.singles) + sum(len(batch) for batch in provider.batches) - len(files)
        self.assertEqual(asked_again, main._FP_BATCH_SIZE, "each unanswered file is asked about again")
        self.assertEqual(events[-1][1]["matched"], len(files))

    def test_a_position_the_provider_skipped_is_still_asked(self):
        files = self.many_files(3)
        provider = FakeStashDB(batch_answer=lambda groups: [[SCENE], None, [SCENE]])
        events = self.stream(files, provider)
        self.assertEqual(len(provider.singles), 1)
        self.assertEqual(events[-1][1]["matched"], 3)

    def test_a_reader_that_leaves_stops_the_work(self):
        files = self.many_files(main._FP_BATCH_SIZE * 3)
        provider = self.use(FakeStashDB())

        class Leaves:
            def __init__(self):
                self.asked = 0

            async def is_disconnected(self):
                self.asked += 1
                return self.asked > 2

        async def read():
            session = await main.create_match_session(
                main.MatchRequest(files=files, datasource="stashdb", refresh=True))
            response = await main.match_stream(Leaves(), session["session_id"])
            received = [chunk async for chunk in response.body_iterator]
            await asyncio.sleep(0.05)
            return received, len(provider.batches)

        received, batches_at_the_end = asyncio.run(read())
        self.assertLess(sum("event: result" in chunk for chunk in received), len(files))
        self.assertLess(batches_at_the_end, 3, "no further batch is asked for")


    def test_a_stream_closed_part_way_stops_the_work_too(self):
        files = self.many_files(main._FP_BATCH_SIZE * 4)

        class SlowBatches(FakeStashDB):
            async def find_by_fingerprints_batch(self, groups):
                await asyncio.sleep(0.02)
                return await super().find_by_fingerprints_batch(groups)

        provider = self.use(SlowBatches())

        async def read_a_little():
            session = await main.create_match_session(
                main.MatchRequest(files=files, datasource="stashdb", refresh=True))
            response = await main.match_stream(Request(), session["session_id"])
            events = response.body_iterator
            await anext(events)
            await events.aclose()
            asked_when_closed = len(provider.batches)
            await asyncio.sleep(0.2)
            return asked_when_closed, len(provider.batches)

        asked_when_closed, asked_later = asyncio.run(read_a_little())
        self.assertEqual(asked_later, asked_when_closed, "no batch is asked for after the reader is gone")
        self.assertLess(asked_later, 4)


if __name__ == "__main__":
    unittest.main()
