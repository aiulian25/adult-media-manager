"""F15: a fingerprint result carries what it rests on, and is labelled no stronger."""

import asyncio
import json
import os
import re
import tempfile
import unittest
from pathlib import Path
from unittest import mock

os.environ.setdefault("DATA_DIR", tempfile.mkdtemp(prefix="amm-provenance-test-"))
os.environ.setdefault("AMM_NATIVE", "1")
os.environ.setdefault("AMM_UPDATE_CHECK", "0")

from app import main  # noqa: E402
from app.api.stashdb import StashDBScene  # noqa: E402
from app.core.catalog import Catalog  # noqa: E402

REPOSITORY = Path(__file__).resolve().parent.parent
SCENE = StashDBScene(id="scene-1", title="Morning Light", site="Studio", performers=["Ann"],
                     duration=1800)
OTHER = StashDBScene(id="scene-2", title="Something Else", site="Elsewhere", performers=["Zoe"],
                     duration=600)


class Provider:
    def __init__(self, scenes):
        self.scenes = scenes
        self.last_error = None

    async def find_by_fingerprint(self, oshash=None, phash=None):
        return list(self.scenes)

    async def search_scene(self, *arguments, **options):
        return []

    async def find_scene_by_id(self, *arguments, **options):
        return None


class EvidenceCase(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        catalog = Catalog(self.root / "catalog.db")
        self.addCleanup(catalog.close)
        store = main._JsonStore(self.root / "match_cache.json", dict)
        for target, value in (("catalog", catalog), ("_match_cache_store", store),
                              ("_add_known_site", lambda *a: None), ("_FP_JOIN_SECONDS", 0)):
            patcher = mock.patch.object(main, target, value)
            patcher.start()
            self.addCleanup(patcher.stop)

    def file(self, **details):
        path = self.root / "Studio - Ann - Morning Light.mp4"
        path.write_bytes(b"x" * 150_000)
        entry = main._build_file_entry(path, set(), False, {})
        entry.update(details)
        return entry

    def match(self, scenes, prefetched=None, **details):
        async def decode(_path, _duration=None):
            return "f0f0f0f0f0f0f0f0"
        with mock.patch.object(main, "stashdb", Provider(scenes)), \
                mock.patch.object(main, "compute_phash_ffmpeg", decode):
            return asyncio.run(main._match_one_stashdb(self.file(**details), asyncio.Semaphore(1), prefetched))


class EvidenceTest(EvidenceCase):
    def test_an_oshash_only_hit_says_so(self):
        result = self.match([SCENE], {"scenes": [SCENE], "searched": {"OSHASH"}})
        self.assertEqual(result["fingerprint"]["queried"], ["OSHASH"])
        self.assertEqual(result["fingerprint"]["candidates"], 1)

    def test_a_lookup_that_included_the_phash_says_so(self):
        result = self.match([SCENE], {"scenes": [], "searched": {"OSHASH"}})
        self.assertEqual(result["fingerprint"]["queried"], ["PHASH"])

    def test_a_single_agreeing_hit_keeps_the_floor(self):
        result = self.match([SCENE], {"scenes": [SCENE], "searched": {"OSHASH"}}, duration_seconds=1810)
        self.assertEqual(result["fingerprint"]["conflicts"], [])
        self.assertGreaterEqual(result["confidence"], main._FINGERPRINT_FLOOR)

    def test_several_scenes_are_ambiguous_and_not_floored(self):
        result = self.match([OTHER, SCENE, OTHER], {"scenes": [OTHER, SCENE, OTHER], "searched": {"OSHASH"}})
        self.assertEqual(result["fingerprint"]["candidates"], 2, "duplicates count once")
        self.assertEqual(result["match"]["id"], SCENE.id, "the one the file's details fit leads")
        unreadable = self.match([OTHER, SCENE], {"scenes": [OTHER, SCENE], "searched": {"OSHASH"}},
                                performers=[], site="", scene_title="", clean_name="")
        self.assertLess(unreadable["confidence"], main._FINGERPRINT_FLOOR)

    def test_a_clearly_different_duration_is_a_conflict(self):
        result = self.match([SCENE], {"scenes": [SCENE], "searched": {"OSHASH"}}, duration_seconds=900)
        self.assertIn(main.CONFLICT_DURATION, result["fingerprint"]["conflicts"])
        self.assertLess(result["confidence"], main._FINGERPRINT_FLOOR)

    def test_disagreeing_details_are_a_conflict(self):
        result = self.match([OTHER], {"scenes": [OTHER], "searched": {"OSHASH"}}, performers=["Ann"])
        self.assertIn(main.CONFLICT_DETAILS, result["fingerprint"]["conflicts"])

    def test_too_few_details_to_judge_are_not_a_conflict(self):
        result = self.match([OTHER], {"scenes": [OTHER], "searched": {"OSHASH"}})
        self.assertNotIn(main.CONFLICT_DETAILS, result["fingerprint"]["conflicts"])

    def test_the_cache_keeps_the_evidence(self):
        evidence = {"queried": ["PHASH"], "candidates": 2, "conflicts": []}

        async def do_match():
            return {"match": {"id": "scene-1", "title": "T"}, "confidence": 60,
                    "match_method": "fingerprint", "fingerprint": evidence}

        updates = {}
        oshash = "0123456789abcdef"
        asyncio.run(main._cached_match({"oshash": oshash}, do_match, False, "stashdb", updates))
        main._match_cache_flush(updates)
        cached = main._match_cache_lookup(oshash, {"oshash": oshash}, "stashdb")
        self.assertEqual(cached["fingerprint"], evidence)

    def test_an_older_cache_entry_claims_nothing_it_did_not_record(self):
        oshash = "0123456789abcdef"
        file_data = {"oshash": oshash}

        def legacy(cache):
            cache[oshash] = {"scene": {"id": "scene-1", "title": "T"}, "source": "stashdb",
                             "confidence": 90, "match_method": "fingerprint", "user_confirmed": False,
                             "rules": main.MATCH_RULES_VERSION, "evidence": main._match_evidence(file_data)}
            return True

        main._match_cache_store.mutate(legacy)
        self.assertIsNone(main._match_cache_lookup(oshash, file_data, "stashdb")["fingerprint"])


DECODED_PHASH = "f0f0f0f0f0f0f0f0"
THREE_BITS_OFF = "f0f0f0f0f0f0f0f7"
FIVE_BITS_OFF = "f0f0f0f0f0f0f0ef"   # 0xf0 ^ 0xef = 0x1f


class MatchedAlgorithmTest(EvidenceCase):
    """Which of the hashes that were sent the chosen scene actually holds."""

    def stored(self, *fingerprints, scene=SCENE):
        return StashDBScene(id=scene.id, title=scene.title, site=scene.site, performers=scene.performers,
                            duration=scene.duration,
                            fingerprints=[{"algorithm": algorithm, "hash": value} for algorithm, value in fingerprints])

    def oshash(self):
        return self.file()["oshash"]

    def evidence(self, *scenes, prefetched=None):
        return self.match(list(scenes), prefetched)["fingerprint"]

    def test_a_scene_holding_the_files_oshash_matched_on_it(self):
        evidence = self.evidence(self.stored(("OSHASH", self.oshash())))
        self.assertEqual(evidence["queried"], ["OSHASH", "PHASH"])
        self.assertEqual((evidence["matched"], evidence["phash_distance"]), (["OSHASH"], None))

    def test_a_scene_holding_only_a_near_phash_matched_perceptually(self):
        evidence = self.evidence(self.stored(("PHASH", THREE_BITS_OFF), ("OSHASH", "0" * 16)))
        self.assertEqual((evidence["matched"], evidence["phash_distance"]), (["PHASH"], 3))

    def test_a_scene_holding_both_matched_on_both(self):
        evidence = self.evidence(self.stored(("OSHASH", self.oshash()), ("PHASH", DECODED_PHASH)))
        self.assertEqual((evidence["matched"], evidence["phash_distance"]), (["OSHASH", "PHASH"], 0))

    def test_a_near_phash_beside_a_matching_oshash_is_reported_as_a_distance_only(self):
        evidence = self.evidence(self.stored(("OSHASH", self.oshash()), ("PHASH", FIVE_BITS_OFF)))
        self.assertEqual((evidence["matched"], evidence["phash_distance"]), (["OSHASH"], 5))

    def test_the_nearest_of_several_stored_phashes_counts(self):
        evidence = self.evidence(self.stored(("PHASH", FIVE_BITS_OFF), ("PHASH", THREE_BITS_OFF)))
        self.assertEqual(evidence["phash_distance"], 3)

    def test_a_provider_that_lists_no_fingerprints_leaves_it_unknown(self):
        evidence = self.evidence(SCENE)
        self.assertEqual((evidence["matched"], evidence["phash_distance"]), ([], None))

    def test_a_stored_hash_that_is_not_one_is_ignored(self):
        evidence = self.evidence(self.stored(("PHASH", "not-hex"), ("PHASH", ""), ("MD5", "abc"), ("OSHASH", None)))
        self.assertEqual((evidence["matched"], evidence["phash_distance"]), ([], None))

    def test_it_is_judged_on_the_scene_chosen_not_the_first_returned(self):
        first = self.stored(("PHASH", THREE_BITS_OFF), scene=OTHER)
        chosen = self.stored(("OSHASH", self.oshash()))
        result = self.match([first, chosen], None)
        self.assertEqual(result["match"]["id"], SCENE.id)
        self.assertEqual(result["fingerprint"]["matched"], ["OSHASH"])
        self.assertEqual(result["fingerprint"]["candidates"], 2, "and the several-hits warning stays")

    def test_a_batch_answer_is_judged_the_same_way(self):
        sent = {"OSHASH": self.oshash(), "PHASH": DECODED_PHASH}
        scene = self.stored(("PHASH", THREE_BITS_OFF))
        evidence = self.evidence(scene, prefetched={"scenes": [scene], "searched": set(sent), "sent": sent})
        self.assertEqual((evidence["matched"], evidence["phash_distance"]), (["PHASH"], 3))

    def test_a_real_batch_remembers_the_hashes_it_sent(self):
        scene = self.stored(("PHASH", THREE_BITS_OFF))
        entry = {**self.file(), "phash": DECODED_PHASH, "phash_algorithm": main.phash_algorithm()}

        class Batches(Provider):
            async def find_by_fingerprints_batch(self, groups):
                return [list(self.scenes) for _group in groups]

        async def run():
            answers = await main._prefetch_stashdb_fingerprints([entry], True)
            return answers[0], await main._match_one_stashdb(entry, asyncio.Semaphore(1), answers[0])

        with mock.patch.object(main, "stashdb", Batches([scene])):
            answer, result = asyncio.run(run())
        self.assertEqual(answer["sent"], {"OSHASH": entry["oshash"], "PHASH": DECODED_PHASH})
        self.assertEqual((result["fingerprint"]["matched"], result["fingerprint"]["phash_distance"]), (["PHASH"], 3))

    def test_the_stored_fingerprints_do_not_travel_with_the_scene(self):
        scene = self.stored(*[("PHASH", f"{number:016x}") for number in range(200)])
        result = self.match([scene], None)
        self.assertNotIn("fingerprints", result["match"])
        self.assertNotIn("fingerprints", json.dumps(result["alternatives"]))


class FingerprintQueryTest(unittest.TestCase):
    def test_stored_fingerprints_are_asked_for_with_a_fingerprint_lookup_only(self):
        from app.api import stashdb as client
        self.assertIn("fingerprints { algorithm hash }", client._Q_FINGERPRINTS)
        for query in (client._Q_SEARCH, client._Q_FIND_SCENE):
            self.assertNotIn("fingerprints {", query)

    def test_a_scene_is_parsed_with_and_without_them(self):
        from app.api.stashdb import StashDBClient
        answer = {"id": "s", "title": "T", "fingerprints": [{"algorithm": "PHASH", "hash": "abc"}]}
        self.assertEqual(StashDBClient._parse(answer).fingerprints, [{"algorithm": "PHASH", "hash": "abc"}])
        self.assertEqual(StashDBClient._parse({"id": "s", "title": "T"}).fingerprints, [])
        self.assertEqual(StashDBClient._parse({"id": "s", "title": "T", "fingerprints": None}).fingerprints, [])


class WordingTest(unittest.TestCase):
    def test_no_locale_claims_verification_or_byte_identity(self):
        for path in (REPOSITORY / "app" / "static" / "locales").glob("*.json"):
            texts = {key: value for key, value in json.loads(path.read_text(encoding="utf-8")).items()
                     if key.startswith("match.fingerprint")}
            joined = " ".join(texts.values()).lower()
            with self.subTest(locale=path.stem):
                self.assertNotIn("verified", joined)
                self.assertNotIn("near-certain", joined)
                self.assertNotIn("exact", joined)

    def test_the_readme_does_not_promise_verified_matches(self):
        readme = (REPOSITORY / "README.md").read_text(encoding="utf-8")
        self.assertIsNone(re.search(r"\bVerified\b[^.]*fingerprint|fingerprint[^.]*\bVerified\b", readme))


if __name__ == "__main__":
    unittest.main()
