"""The scene suggested for a file is the one that fits it best, not the first returned.

    python -m unittest tests.test_candidate_ranking

Whatever order a provider answers in, the same scene leads; a close call says why a
person should decide; and a suggestion ranked under older rules is matched again.
"""

import asyncio
import os
import tempfile
import unittest
from itertools import permutations
from pathlib import Path
from unittest import mock

os.environ.setdefault("DATA_DIR", tempfile.mkdtemp(prefix="amm-ranking-test-"))
os.environ.setdefault("AMM_NATIVE", "1")
os.environ.setdefault("AMM_UPDATE_CHECK", "0")

from app import main  # noqa: E402
from app.api.stashdb import StashDBScene  # noqa: E402
from app.api.tpdb import TPDBScene  # noqa: E402
from app.core import matcher  # noqa: E402
from app.core.matcher import match_performers, match_site, rank_candidates, score_match  # noqa: E402
from tests.test_api_path_policy import PathFixture  # noqa: E402

OSHASH = "00112233aabbccdd"
FILE = {"filename": "Aurora - Avery Hart - Morning Light (2024-01-12).mp4", "oshash": OSHASH,
        "site": "Aurora", "performers": ["Avery Hart"], "scene_title": "Morning Light",
        "release_date": "2024-01-12", "duration_seconds": 1200}
RIGHT = {"id": "right", "source": "tpdb", "title": "Morning Light", "site": "Aurora",
         "performers": ["Avery Hart"], "release_date": "2024-01-12", "duration": 1200}
WRONG = {"id": "wrong", "source": "tpdb", "title": "Dark Road", "site": "Nightfall",
         "performers": ["Blair Reed"], "release_date": "2021-06-30", "duration": 3300}
POOR_MATCHES = [{**WRONG, "id": f"poor-{number}"} for number in range(5)]


def ids(ranking):
    return [candidate.scene["id"] for candidate in ranking.candidates]


class OrderTest(unittest.TestCase):
    def test_the_stronger_scene_leads_whichever_way_round_they_arrive(self):
        for scenes in permutations([RIGHT, WRONG]):
            with self.subTest(first=scenes[0]["id"]):
                ranking = rank_candidates(FILE, list(scenes))
                self.assertEqual(ids(ranking), ["right", "wrong"])
                self.assertTrue(ranking.accepted)

    def test_a_scene_behind_five_poor_ones_is_still_found(self):
        ranking = rank_candidates(FILE, POOR_MATCHES + [RIGHT])
        self.assertEqual(ranking.best.scene["id"], "right")
        self.assertEqual(ranking.best.position, len(POOR_MATCHES))

    def test_one_scene_listed_twice_is_one_candidate(self):
        self.assertEqual(ids(rank_candidates(FILE, [RIGHT, dict(RIGHT), WRONG])), ["right", "wrong"])

    def test_only_one_provider_page_is_scored(self):
        many = [{**WRONG, "id": f"poor-{number}"} for number in range(matcher.RANKED_CANDIDATES_MAX + 5)]
        self.assertEqual(len(rank_candidates(FILE, many).candidates), matcher.RANKED_CANDIDATES_MAX)

    def test_nothing_good_enough_is_not_accepted_but_stays_on_offer(self):
        ranking = rank_candidates(FILE, [WRONG])
        self.assertFalse(ranking.accepted)
        self.assertEqual(ids(ranking), ["wrong"])

    def test_a_title_alone_can_still_carry_a_file_with_nothing_else(self):
        bare = {"scene_title": "Morning Light"}
        ranking = rank_candidates(bare, [{"id": "other", "title": "Dark Road"}, {"id": "right", "title": "Morning Light"}])
        self.assertTrue(ranking.accepted)
        self.assertEqual(ids(ranking), ["right", "other"])


class ReviewReasonTest(unittest.TestCase):
    def test_a_clear_winner_needs_no_review(self):
        self.assertEqual(rank_candidates(FILE, [WRONG, RIGHT]).review_reasons(), [])
        self.assertEqual(rank_candidates(FILE, [RIGHT]).review_reasons(), [])

    def test_two_equally_good_scenes_keep_provider_order_and_need_a_person(self):
        twin = {**RIGHT, "id": "twin"}
        ranking = rank_candidates(FILE, [twin, RIGHT])
        self.assertEqual(ids(ranking), ["twin", "right"])
        self.assertEqual(ranking.review_reasons(), [matcher.REVIEW_RUNNER_UP])

    def test_an_exact_title_beats_the_same_title_with_a_part_number(self):
        sequel = {**RIGHT, "id": "sequel", "title": "Morning Light Part 2"}
        ranking = rank_candidates(FILE, [sequel, RIGHT])
        self.assertEqual(ids(ranking), ["right", "sequel"])
        self.assertIn(matcher.REVIEW_RUNNER_UP, ranking.review_reasons(), "that close, a person decides")

    def test_a_different_part_number_is_the_first_reason_given(self):
        second_part = {**FILE, "scene_title": "Morning Light Part 2"}
        first_part = {**RIGHT, "title": "Morning Light Part 1"}
        self.assertEqual(rank_candidates(second_part, [first_part]).review_reasons(), [matcher.REVIEW_EPISODE])
        self.assertEqual(rank_candidates(second_part, [{**RIGHT, "title": "Morning Light, Pt. 02"}]).review_reasons(), [])

    def test_a_part_number_on_one_side_only_is_a_difference_too(self):
        sequel = {**RIGHT, "title": "Morning Light Part 2"}
        self.assertEqual(rank_candidates(FILE, [sequel]).review_reasons(), [matcher.REVIEW_EPISODE])
        self.assertEqual(rank_candidates({**FILE, "scene_title": "Morning Light Part 2"}, [RIGHT]).review_reasons(),
                         [matcher.REVIEW_EPISODE])

    def test_the_file_that_is_the_sequel_gets_the_sequel(self):
        sequel = {**RIGHT, "id": "sequel", "title": "Morning Light Part 2"}
        ranking = rank_candidates({**FILE, "scene_title": "Morning Light Part 2"}, [RIGHT, sequel])
        self.assertEqual(ids(ranking), ["sequel", "right"])
        self.assertNotIn(matcher.REVIEW_EPISODE, ranking.review_reasons())

    def test_an_unrelated_title_years_apart_needs_review_however_well_the_rest_agrees(self):
        same_people = {**RIGHT, "title": "Dark Road", "release_date": "2021-06-30"}
        score = score_match(FILE, same_people)
        self.assertGreater(score.agreement, 0.8, "the fixture is a high score")
        self.assertEqual(score.contradictions, [matcher.REVIEW_TITLE_DATE])
        self.assertEqual(score_match(FILE, {**RIGHT, "release_date": "2021-06-30"}).contradictions, [],
                         "the same title on another date is a re-release, not a contradiction")


class FieldRuleTest(unittest.TestCase):
    def test_a_matching_runtime_alone_identifies_nothing(self):
        ranking = rank_candidates({"scene_title": "Red", "duration_seconds": 1200},
                                  [{"id": "xyz", "title": "XYZ", "duration": 1200}])
        self.assertFalse(ranking.accepted)

    def test_a_matching_runtime_still_helps_a_scene_that_something_identifies(self):
        with_runtime = score_match(FILE, RIGHT)
        without = score_match({**FILE, "duration_seconds": None}, RIGHT)
        self.assertGreater(with_runtime.rank, without.rank)
        self.assertLessEqual(with_runtime.agreement, 1.0)

    def test_one_credit_is_counted_for_one_name(self):
        self.assertEqual(match_performers(["Avery Hart", "Avery H"], ["Avery Hart", "Blair Reed"]), 0.5)
        self.assertEqual(match_performers(["Avery H", "Avery Hart"], ["Avery Hart", "Blair Reed"]), 0.5,
                         "the exact name gets the credit whichever is listed first")
        self.assertEqual(match_performers(["Avery Hart", "Blair Reed"], ["Blair Reed", "Avery Hart"]), 1.0)

    def test_a_known_alias_claims_its_credit_before_any_fuzzy_pairing(self):
        aliases = {"Ava H": "Avery Hart"}
        self.assertEqual(match_performers(["Avery H", "Ava H"], ["Avery Hart", "Blair Reed"],
                                          alias_resolver=aliases.get), 0.5)

    def test_a_studio_matches_on_whole_words_only(self):
        self.assertEqual(match_site("Art", "Cartwheel"), 0.0)
        self.assertEqual(match_site("Sweet", "Sweet Sinner"), 0.9)
        self.assertEqual(match_site("SweetSinner", "Sweet Sinner"), 1.0)

    def test_a_known_alias_is_a_strong_studio_match(self):
        aliases = {"SS": "Sweet Sinner"}
        self.assertEqual(match_site("SS", "Sweet Sinner", site_resolver=aliases.get), 1.0)
        self.assertEqual(match_site("SS", "Sweet Sinner"), 0.0, "without the alias the two share nothing")

    def test_an_abbreviated_surname_still_pairs_with_its_one_credit(self):
        self.assertEqual(match_performers(["Avery H"], ["Avery Hart"]), 0.9)


class TPDB:
    def __init__(self, parsed=(), found=()):
        self.parsed, self.found, self.last_error = list(parsed), list(found), None

    async def parse_filename(self, filename):
        return self.parsed

    async def search_scene(self, query, site=None):
        return self.found


class StashDB:
    def __init__(self, by_fingerprint=(), found=()):
        self.by_fingerprint, self.found, self.last_error = list(by_fingerprint), list(found), None

    async def find_by_fingerprint(self, oshash=None, phash=None):
        return self.by_fingerprint

    async def search_scene(self, query, performer=None, studio=None):
        return self.found


def provider_scene(kind, scene):
    return kind(id=scene["id"], title=scene["title"], site=scene["site"], performers=scene["performers"],
                release_date=scene["release_date"], duration=scene["duration"])


class ProviderCase(unittest.TestCase):
    def setUp(self):
        patcher = mock.patch.object(main, "_add_known_site", lambda *names: None)
        patcher.start()
        self.addCleanup(patcher.stop)

    def tpdb(self, **answers):
        answers = {name: [provider_scene(TPDBScene, scene) for scene in scenes] for name, scenes in answers.items()}
        with mock.patch.object(main, "tpdb", TPDB(**answers)):
            return asyncio.run(main._match_one_tpdb(dict(FILE), asyncio.Semaphore(1), True))

    def stashdb(self, prefetched=None, **answers):
        answers = {name: [provider_scene(StashDBScene, scene) for scene in scenes] for name, scenes in answers.items()}
        if prefetched is not None:
            prefetched = {"scenes": [provider_scene(StashDBScene, scene) for scene in prefetched],
                          "searched": {"OSHASH", "PHASH"}}
        with mock.patch.object(main, "stashdb", StashDB(**answers)):
            return asyncio.run(main._match_one_stashdb(dict(FILE), asyncio.Semaphore(1), prefetched))


class TpdbTest(ProviderCase):
    def test_a_parse_suggests_the_stronger_scene_and_offers_the_other(self):
        for scenes in permutations([RIGHT, WRONG]):
            with self.subTest(first=scenes[0]["id"]):
                result = self.tpdb(parsed=scenes)
                self.assertEqual(result["match"]["id"], "right")
                self.assertEqual([scene["id"] for scene in result["alternatives"]], ["wrong"])
                self.assertEqual(result["ranking"]["retrieved_by"], main.RETRIEVED_BY_PARSE)
                self.assertEqual(result["review_reasons"], [])

    def test_a_search_finds_a_scene_listed_sixth(self):
        result = self.tpdb(found=POOR_MATCHES + [RIGHT])
        self.assertEqual(result["match"]["id"], "right")
        self.assertEqual((result["ranking"]["retrieved_by"], result["ranking"]["considered"],
                          result["ranking"]["provider_position"]), (main.RETRIEVED_BY_SEARCH, 6, 5))
        self.assertEqual(len(result["alternatives"]), main._SHOWN_ALTERNATIVES_MAX)

    def test_two_equal_scenes_are_suggested_for_review(self):
        result = self.tpdb(parsed=[RIGHT, {**RIGHT, "id": "twin"}])
        self.assertEqual(result["review_reasons"], [matcher.REVIEW_RUNNER_UP])


    def test_the_same_people_in_an_unrelated_scene_years_apart_wait_for_review(self):
        same_people = {**RIGHT, "id": "other-scene", "title": "Dark Road", "release_date": "2021-06-30"}
        result = self.tpdb(parsed=[same_people])
        self.assertGreaterEqual(result["confidence"], 80, "the score alone would call it High")
        self.assertEqual(result["review_reasons"], [matcher.REVIEW_TITLE_DATE])


class StashdbTest(ProviderCase):
    def test_a_fingerprint_shared_by_two_scenes_suggests_the_one_the_details_fit(self):
        for scenes in permutations([RIGHT, WRONG]):
            with self.subTest(first=scenes[0]["id"]):
                result = self.stashdb(prefetched=scenes)
                self.assertEqual(result["match"]["id"], "right")
                self.assertEqual(result["fingerprint"]["candidates"], 2, "and still says two answered")
                self.assertEqual(result["fingerprint"]["conflicts"], [], "judged on the scene chosen")

    def test_every_distinct_fingerprint_hit_is_counted_even_past_the_ranked_page(self):
        distinct = matcher.RANKED_CANDIDATES_MAX + 5
        hits = [{**WRONG, "id": f"hit-{number % distinct}"} for number in range(distinct + 3)]
        result = self.stashdb(prefetched=hits)
        self.assertEqual(result["fingerprint"]["candidates"], distinct, "repeats count once, none is dropped")
        self.assertEqual(result["ranking"]["considered"], matcher.RANKED_CANDIDATES_MAX)
        self.assertEqual(result["ranking"]["retrieved_by"], main.RETRIEVED_BY_FINGERPRINT)

    def test_one_uncontradicted_fingerprint_is_enough_for_a_file_with_no_readable_name(self):
        unreadable = {"filename": "000123.mp4", "scene_title": "000123", "clean_name": "000123",
                      "performers": [], "site": None, "duration_seconds": RIGHT["duration"]}
        hit = {"scenes": [provider_scene(StashDBScene, RIGHT)], "searched": {"OSHASH", "PHASH"}}
        with mock.patch.object(main, "stashdb", StashDB()):
            result = asyncio.run(main._match_one_stashdb(unreadable, asyncio.Semaphore(1), hit))
        self.assertEqual(result["match"]["id"], "right")
        self.assertEqual(result["confidence"], main._FINGERPRINT_FLOOR)
        self.assertEqual((result["review_reasons"], result["fingerprint"]["conflicts"]), ([], []))

    def test_a_search_that_clears_nothing_still_offers_what_it_found(self):
        result = self.stashdb(prefetched=[], found=[WRONG])
        self.assertIsNone(result["match"])
        self.assertEqual([scene["id"] for scene in result["alternatives"]], ["wrong"])

    def test_a_search_suggests_the_stronger_scene(self):
        result = self.stashdb(prefetched=[], found=[WRONG, RIGHT])
        self.assertEqual(result["match"]["id"], "right")


class CacheTest(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        store = main._JsonStore(Path(directory.name) / "match_cache.json", dict)
        patcher = mock.patch.object(main, "_match_cache_store", store)
        patcher.start()
        self.addCleanup(patcher.stop)

    def remember(self, file_data=FILE, **result):
        async def matched():
            return {"original": file_data, "match": RIGHT, "confidence": 70,
                    "review_reasons": [matcher.REVIEW_RUNNER_UP], **result}
        updates = {}
        asyncio.run(main._cached_match(file_data, matched, True, "tpdb", updates))
        main._match_cache_flush(updates)

    def lookup(self, file_data=FILE):
        return main._match_cache_lookup(OSHASH, file_data, "tpdb")

    def test_a_remembered_suggestion_still_says_why_it_needs_review(self):
        self.remember()
        self.assertEqual(self.lookup()["review_reasons"], [matcher.REVIEW_RUNNER_UP])

    def test_a_suggestion_ranked_under_other_rules_is_matched_again(self):
        self.remember()
        with mock.patch.object(main, "MATCH_RULES_VERSION", main.MATCH_RULES_VERSION + 1):
            self.assertIsNone(self.lookup())

    def test_a_suggestion_ranked_on_other_details_is_matched_again(self):
        self.remember()
        self.assertIsNone(self.lookup({**FILE, "performers": ["Blair Reed"]}))
        self.assertIsNotNone(self.lookup({**FILE, "size": 123}), "a detail the ranking never reads changes nothing")

    def test_a_persons_choice_outlives_both(self):
        main._match_cache_confirm(OSHASH, RIGHT, "tpdb")
        self.remember()   # a later run proposes the same scene, with its doubts
        with mock.patch.object(main, "MATCH_RULES_VERSION", main.MATCH_RULES_VERSION + 1):
            kept = self.lookup({**FILE, "performers": ["Blair Reed"]})
        self.assertTrue(kept["user_confirmed"])
        self.assertEqual(kept["review_reasons"], [])


class LearningTest(PathFixture):
    def rename_as(self, **operation):
        store = main._JsonStore(self.root / "match_cache.json", dict)
        with mock.patch.object(main, "_match_cache_store", store), \
                mock.patch.object(main, "_seed_credit_aliases") as learned:
            response = self.client.post("/api/rename", json={
                "action": "move", "embed_mode": "nfo_only", "on_conflict": "fail",
                "operations": [{"old_path": str(self.video), "scene_data": RIGHT,
                                "file_data": {"path": str(self.video), "oshash": OSHASH},
                                "template": "{scene}", "flat": True, **operation}],
            })
            self.assertTrue(response.json()["results"][0]["success"], response.text)
            return store.get_key(OSHASH), learned.called

    def test_a_rename_confirms_the_match_and_learns_from_it(self):
        entry, learned = self.rename_as()
        self.assertTrue(entry["user_confirmed"])
        self.assertTrue(learned)

    def test_a_disputed_row_nobody_decided_on_is_renamed_but_teaches_nothing(self):
        entry, learned = self.rename_as(disputed=True)
        self.assertIsNone(entry)
        self.assertFalse(learned)


if __name__ == "__main__":
    unittest.main()
