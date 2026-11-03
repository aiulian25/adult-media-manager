"""F13: a confirmation belongs to one scene, and a cached guess to one provider."""

import asyncio
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

os.environ.setdefault("DATA_DIR", tempfile.mkdtemp(prefix="amm-cache-identity-test-"))
os.environ.setdefault("AMM_NATIVE", "1")
os.environ.setdefault("AMM_UPDATE_CHECK", "0")

from app import main  # noqa: E402
from app.core.catalog import Catalog  # noqa: E402
from tests.settled_client import SettledClient  # noqa: E402

OSHASH = "0123456789abcdef"
SCENE_A = {"id": "a", "title": "Scene A", "source": "tpdb"}
SCENE_B = {"id": "b", "title": "Scene B", "source": "tpdb"}
STASH_SCENE = {"id": "s", "title": "Stash Scene", "source": "stashdb"}
FILE = {"oshash": OSHASH, "filename": "x.mp4"}


class CacheCase(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        store = main._JsonStore(Path(directory.name) / "match_cache.json", dict)
        patcher = mock.patch.object(main, "_match_cache_store", store)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.calls = 0

    def match(self, source, found, refresh=False, alternatives=()):
        async def do_match():
            self.calls += 1
            return {"original": FILE, "match": found, "confidence": 90,
                    "alternatives": list(alternatives), "match_method": "search"}
        updates = {}
        result = asyncio.run(main._cached_match(dict(FILE), do_match, refresh, source, updates))
        main._match_cache_flush(updates)
        return result

    def entry(self):
        return main._match_cache_store.get_key(OSHASH)


class RematchTest(CacheCase):
    def test_a_rematch_to_another_scene_leaves_it_unconfirmed(self):
        main._match_cache_confirm(OSHASH, SCENE_A, "tpdb")
        result = self.match("tpdb", SCENE_B, refresh=True)
        self.assertEqual(result["match"]["id"], "b")
        self.assertFalse(result.get("user_confirmed"))
        self.assertEqual(result["previous_decision"]["title"], "Scene A")

    def test_the_previous_decision_is_kept_untouched(self):
        main._match_cache_confirm(OSHASH, SCENE_A, "tpdb")
        self.match("tpdb", SCENE_B, refresh=True)
        self.assertEqual(self.entry()["scene"]["id"], "a")
        again = self.match("tpdb", SCENE_B)
        self.assertEqual(again["match"]["id"], "a", "the decision answers until a new one is made")
        self.assertTrue(again["user_confirmed"])

    def test_the_same_scene_keeps_its_confirmation_and_refreshes(self):
        main._match_cache_confirm(OSHASH, SCENE_A, "tpdb")
        updated = {**SCENE_A, "title": "Scene A (corrected title)"}
        result = self.match("tpdb", updated, refresh=True)
        self.assertTrue(result["user_confirmed"])
        self.assertEqual(self.entry()["scene"]["title"], "Scene A (corrected title)")
        self.assertTrue(self.match("tpdb", SCENE_B)["user_confirmed"])

    def test_the_same_id_from_another_provider_is_a_different_scene(self):
        main._match_cache_confirm(OSHASH, SCENE_A, "tpdb")
        result = self.match("stashdb", {**SCENE_A, "source": "stashdb"}, refresh=True)
        self.assertFalse(result.get("user_confirmed"))
        self.assertIn("previous_decision", result)

    def test_accepting_the_new_scene_confirms_it(self):
        main._match_cache_confirm(OSHASH, SCENE_A, "tpdb")
        self.match("tpdb", SCENE_B, refresh=True)
        main._match_cache_confirm(OSHASH, SCENE_B, "tpdb")
        result = self.match("tpdb", SCENE_A)
        self.assertEqual(result["match"]["id"], "b")
        self.assertTrue(result["user_confirmed"])

    def test_a_manual_edit_is_not_replaced_by_a_provider_match(self):
        manual = {"id": "manual", "title": "Typed by hand", "source": "manual"}
        main._match_cache_confirm(OSHASH, manual, "manual")
        result = self.match("tpdb", SCENE_A, refresh=True)
        self.assertFalse(result.get("user_confirmed"))
        self.assertEqual(self.entry()["scene"]["title"], "Typed by hand")


class ProviderTest(CacheCase):
    def test_an_automatic_tpdb_result_does_not_answer_for_stashdb(self):
        self.match("tpdb", SCENE_A)
        result = self.match("stashdb", STASH_SCENE)
        self.assertEqual(self.calls, 2, "StashDB was really asked")
        self.assertEqual(result["match"]["source"], "stashdb")

    def test_it_still_answers_for_tpdb(self):
        self.match("tpdb", SCENE_A)
        result = self.match("tpdb", SCENE_B)
        self.assertEqual(self.calls, 1)
        self.assertTrue(result["cached"])
        self.assertEqual(result["match_source"], "tpdb")

    def test_a_user_decision_answers_for_any_provider(self):
        main._match_cache_confirm(OSHASH, SCENE_A, "tpdb")
        result = self.match("stashdb", STASH_SCENE)
        self.assertEqual(self.calls, 0)
        self.assertEqual(result["match"]["id"], "a")
        self.assertTrue(result["user_confirmed"])
        self.assertEqual(result["match_source"], "tpdb")

    def test_cached_results_keep_their_alternatives(self):
        self.match("tpdb", SCENE_A, alternatives=[SCENE_B])
        result = self.match("tpdb", None)
        self.assertEqual([alt["id"] for alt in result["alternatives"]], ["b"])


class LegacyTest(CacheCase):
    def legacy(self, scene, source="tpdb"):
        def apply(cache):
            cache[OSHASH] = {"scene": scene, "source": source, "confidence": 100,
                             "match_method": None, "user_confirmed": True, "updated_at": 0}
            return True
        main._match_cache_store.mutate(apply)
        main._match_cache_store.flush()

    def test_an_old_confirmation_is_shown_for_checking(self):
        self.legacy(SCENE_A)
        result = self.match("tpdb", SCENE_B)
        self.assertEqual(result["match"]["id"], "a")
        self.assertFalse(result["user_confirmed"])
        self.assertTrue(result["confirmation_unverified"])

    def test_it_is_kept_as_evidence_and_never_carried_over(self):
        self.legacy(SCENE_A)
        result = self.match("tpdb", SCENE_B, refresh=True)
        self.assertFalse(result.get("user_confirmed"))
        self.assertEqual(self.entry()["scene"]["id"], "a")
        self.assertTrue(self.entry()["user_confirmed"], "still protected from eviction")

    def test_confirming_it_again_records_the_scene(self):
        self.legacy(SCENE_A)
        main._match_cache_confirm(OSHASH, SCENE_A, "tpdb")
        self.assertTrue(self.match("tpdb", SCENE_B)["user_confirmed"])

    def test_a_tampered_decision_does_not_count(self):
        main._match_cache_confirm(OSHASH, SCENE_A, "tpdb")
        def swap_scene(cache):
            cache[OSHASH]["scene"] = SCENE_B
            return True
        main._match_cache_store.mutate(swap_scene)
        self.assertFalse(self.match("tpdb", SCENE_B)["user_confirmed"])


class EndpointTest(CacheCase):
    def test_confirm_match_records_the_scene_and_its_provider(self):
        client = SettledClient(main.app)
        answer = client.post("/api/confirm-match", json={"oshash": OSHASH, "scene": STASH_SCENE})
        self.assertEqual(answer.status_code, 200)
        self.assertEqual(self.entry()["decision"], {"source": "stashdb", "scene_id": "s"})

    def test_a_rejected_confirmation_stores_nothing(self):
        client = SettledClient(main.app)
        answer = client.post("/api/confirm-match", json={"oshash": OSHASH, "scene": {"id": "x"}})
        self.assertEqual(answer.status_code, 400)
        self.assertIsNone(self.entry())


class CatalogTest(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.catalog = Catalog(Path(directory.name) / "catalog.db")
        self.addCleanup(self.catalog.close)

    def state(self):
        return self.catalog.get_states(["/m/a"])["/m/a"]

    def test_a_different_scene_is_not_confirmed(self):
        self.catalog.mark_organized("/m/a", scene_id="a", source="tpdb", confirmed=True)
        self.catalog.mark_organized("/m/a", scene_id="b", source="tpdb", confirmed=False)
        self.assertFalse(self.state()["user_confirmed"])
        self.assertEqual(self.state()["canonical_scene_id"], "b")

    def test_the_same_scene_stays_confirmed(self):
        self.catalog.mark_organized("/m/a", scene_id="a", source="tpdb", confirmed=True)
        self.catalog.mark_organized("/m/a", scene_id="a", source="tpdb", confirmed=False)
        self.assertTrue(self.state()["user_confirmed"])

    def test_a_sparser_update_keeps_it(self):
        self.catalog.mark_organized("/m/a", scene_id="a", source="tpdb", confirmed=True)
        self.catalog.mark_organized("/m/a", confirmed=False)
        self.assertTrue(self.state()["user_confirmed"])

    def test_another_provider_is_a_different_scene(self):
        self.catalog.mark_organized("/m/a", scene_id="a", source="tpdb", confirmed=True)
        self.catalog.mark_organized("/m/a", scene_id="a", source="stashdb", confirmed=False)
        self.assertFalse(self.state()["user_confirmed"])


if __name__ == "__main__":
    unittest.main()
