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


class EvidenceTest(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        catalog = Catalog(self.root / "catalog.db")
        self.addCleanup(catalog.close)
        store = main._JsonStore(self.root / "match_cache.json", dict)
        for target, value in (("catalog", catalog), ("_match_cache_store", store),
                              ("_add_known_site", lambda *a: None)):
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
        async def decode(_path):
            return "f0f0f0f0f0f0f0f0"
        with mock.patch.object(main, "stashdb", Provider(scenes)), \
                mock.patch.object(main, "compute_phash_ffmpeg", decode):
            return asyncio.run(main._match_one_stashdb(self.file(**details), asyncio.Semaphore(1), prefetched))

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
        self.assertLess(result["confidence"], main._FINGERPRINT_FLOOR)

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

        def legacy(cache):
            cache[oshash] = {"scene": {"id": "scene-1", "title": "T"}, "source": "stashdb",
                             "confidence": 90, "match_method": "fingerprint", "user_confirmed": False}
            return True

        main._match_cache_store.mutate(legacy)
        self.assertIsNone(main._match_cache_lookup(oshash, {"oshash": oshash}, "stashdb")["fingerprint"])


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
