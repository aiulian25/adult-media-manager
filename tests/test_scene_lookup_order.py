"""A file is looked up the cheapest sure way first, and searched for only after.

    python -m unittest tests.test_scene_lookup_order

A scene id already on record for the provider being asked is fetched by id and
nothing is searched. A name that reads two ways is settled by the candidates. A
search made with a clue drops the clue once when nothing good comes back.
"""

import asyncio
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

os.environ.setdefault("DATA_DIR", tempfile.mkdtemp(prefix="amm-lookup-test-"))
os.environ.setdefault("AMM_NATIVE", "1")
os.environ.setdefault("AMM_UPDATE_CHECK", "0")

from app import main  # noqa: E402
from app.api.stashdb import StashDBScene  # noqa: E402
from app.api.tpdb import TPDBScene  # noqa: E402
from app.core.catalog import Catalog  # noqa: E402
from app.core.detector import detect  # noqa: E402
from app.core.matcher import rank_candidates  # noqa: E402
from tests.test_api_path_policy import PathFixture  # noqa: E402

TPDB_ID = "4815162"
STASHDB_ID = "0b1c2d3e-4f50-4a6b-8c7d-9e0f1a2b3c4d"
OTHER_STASHDB_ID = "11111111-2222-4333-8444-555555555555"
FILE = {"filename": "Avery Hart - Morning Light (Aurora).mp4", "site": "Aurora",
        "performers": ["Avery Hart"], "scene_title": "Morning Light", "search_text": "Morning Light"}
SCENE = {"title": "Morning Light", "site": "Aurora", "performers": ["Avery Hart"],
         "release_date": "2024-01-12", "duration": 1200}
UNRELATED = {"title": "Dark Road", "site": "Nightfall", "performers": ["Blair Reed"],
             "release_date": "2021-06-30", "duration": 3300}
NFO = """<?xml version="1.0" encoding="UTF-8"?>
<movie><title>Morning Light</title><studio>Aurora</studio>
<uniqueid type="stashdb" default="true">{stashdb}</uniqueid>
<uniqueid type="tpdb">{tpdb}</uniqueid></movie>"""


class Provider:
    """Counts what is asked of it. ``by_id`` answers id lookups, ``searches`` each search in turn."""

    def __init__(self, kind, by_id=None, parsed=(), searches=(), fails=False, search_errors=()):
        self.kind, self.by_id, self.parsed, self.fails = kind, by_id or {}, list(parsed), fails
        self.searches, self.calls, self.last_error = list(searches), [], None
        self.search_errors = list(search_errors)   # the error each search in turn ends with, None for none

    def scene(self, scene_id, details):
        return self.kind(id=scene_id, **details)

    async def by_identifier(self, scene_id):
        self.calls.append(("id", scene_id))
        if self.fails:
            raise ConnectionError("provider unreachable")
        details = self.by_id.get(scene_id)
        return self.scene(scene_id, details) if details else None

    get_scene = find_scene_by_id = by_identifier

    async def parse_filename(self, filename):
        self.calls.append(("parse", filename))
        return [self.scene(f"parsed-{number}", details) for number, details in enumerate(self.parsed)]

    async def search_scene(self, query, **clues):
        self.calls.append(("search", query, {name: value for name, value in clues.items() if value}))
        self.last_error = self.search_errors.pop(0) if self.search_errors else None
        answer = self.searches.pop(0) if self.searches else []
        return [self.scene(f"found-{len(self.calls)}-{number}", details) for number, details in enumerate(answer)]

    async def find_by_fingerprint(self, oshash=None, phash=None):
        self.calls.append(("fingerprint",))
        return []

    def kinds(self):
        return [call[0] for call in self.calls]


class LookupCase(unittest.TestCase):
    def setUp(self):
        patcher = mock.patch.object(main, "_add_known_site", lambda *names: None)
        patcher.start()
        self.addCleanup(patcher.stop)

    def tpdb(self, file_data, **answers):
        provider = Provider(TPDBScene, **answers)
        with mock.patch.object(main, "tpdb", provider):
            return asyncio.run(main._match_one_tpdb(file_data, asyncio.Semaphore(1), True)), provider

    def stashdb(self, file_data, **answers):
        provider = Provider(StashDBScene, **answers)
        prefetched = {"scenes": [], "searched": {"OSHASH", "PHASH"}}
        with mock.patch.object(main, "stashdb", provider):
            return asyncio.run(main._match_one_stashdb(file_data, asyncio.Semaphore(1), prefetched)), provider


def with_nfo_ids(**scene_ids):
    return {**FILE, "nfo_metadata": {"scene_ids": scene_ids}}


class RecordedIdTest(LookupCase):
    def test_a_tpdb_id_in_the_nfo_is_fetched_and_nothing_is_searched(self):
        result, provider = self.tpdb(with_nfo_ids(tpdb=TPDB_ID), by_id={TPDB_ID: SCENE}, parsed=[UNRELATED])
        self.assertEqual(provider.calls, [("id", TPDB_ID)])
        self.assertEqual(result["match"]["id"], TPDB_ID)
        self.assertEqual(result["ranking"]["retrieved_by"], main.RETRIEVED_BY_SCENE_ID)
        self.assertGreaterEqual(result["confidence"], main._FINGERPRINT_FLOOR)
        self.assertEqual(result["review_reasons"], [])

    def test_a_stashdb_id_is_fetched_before_any_fingerprint_or_search(self):
        result, provider = self.stashdb(with_nfo_ids(stashdb=STASHDB_ID), by_id={STASHDB_ID: SCENE})
        self.assertEqual(provider.calls, [("id", STASHDB_ID)])
        self.assertEqual(result["match"]["id"], STASHDB_ID)

    def test_the_catalogs_id_counts_for_its_own_provider(self):
        from_catalog = {**FILE, "canonical_scene_id": TPDB_ID, "canonical_source": "tpdb"}
        _result, provider = self.tpdb(from_catalog, by_id={TPDB_ID: SCENE})
        self.assertEqual(provider.calls, [("id", TPDB_ID)])

    def test_another_providers_id_is_not_used(self):
        for file_data in (with_nfo_ids(stashdb=STASHDB_ID),
                          {**FILE, "canonical_scene_id": STASHDB_ID, "canonical_source": "stashdb"}):
            with self.subTest(recorded=sorted(file_data)[-1]):
                _result, provider = self.tpdb(file_data, by_id={STASHDB_ID: SCENE}, parsed=[SCENE])
                self.assertEqual(provider.kinds(), ["parse"])

    def test_an_id_that_is_not_one_is_never_sent(self):
        for not_an_id in ("../../user", "manual", "a" * 65, "id with spaces"):
            with self.subTest(provider="tpdb", recorded=not_an_id[:16]):
                _result, provider = self.tpdb(with_nfo_ids(tpdb=not_an_id), parsed=[SCENE])
                self.assertNotIn("id", provider.kinds())
        for not_an_id in ("../../user", "manual", "not-a-uuid", STASHDB_ID + "/extra"):
            with self.subTest(provider="stashdb", recorded=not_an_id[:16]):
                _result, provider = self.stashdb(with_nfo_ids(stashdb=not_an_id), searches=[[SCENE]])
                self.assertNotIn("id", provider.kinds())

    def test_an_nfo_and_a_catalog_that_disagree_are_not_trusted(self):
        conflicting = {**with_nfo_ids(stashdb=STASHDB_ID),
                       "canonical_scene_id": OTHER_STASHDB_ID, "canonical_source": "stashdb"}
        _result, provider = self.stashdb(conflicting, by_id={STASHDB_ID: SCENE}, searches=[[SCENE]])
        self.assertNotIn("id", provider.kinds())

    def test_a_file_whose_content_changed_is_searched_for_again(self):
        changed = {**with_nfo_ids(tpdb=TPDB_ID), "content_changed": True}
        _result, provider = self.tpdb(changed, by_id={TPDB_ID: SCENE}, parsed=[SCENE])
        self.assertEqual(provider.kinds(), ["parse"])

    def test_an_id_the_provider_no_longer_has_falls_back_to_a_search(self):
        result, provider = self.tpdb(with_nfo_ids(tpdb=TPDB_ID), parsed=[SCENE])
        self.assertEqual(provider.kinds(), ["id", "parse"])
        self.assertEqual(result["ranking"]["retrieved_by"], main.RETRIEVED_BY_PARSE)

    def test_a_provider_that_cannot_be_reached_falls_back_too(self):
        result, provider = self.stashdb(with_nfo_ids(stashdb=STASHDB_ID), by_id={STASHDB_ID: SCENE},
                                        searches=[[SCENE]], fails=True)
        self.assertEqual(provider.kinds()[:2], ["id", "search"])
        self.assertEqual(result["match"]["title"], "Morning Light")

    def test_a_recorded_scene_the_file_disagrees_with_waits_for_a_person(self):
        result, _provider = self.tpdb(with_nfo_ids(tpdb=TPDB_ID), by_id={TPDB_ID: UNRELATED})
        self.assertIn(main.REVIEW_DETAILS, result["review_reasons"])
        self.assertLess(result["confidence"], main._FINGERPRINT_FLOOR)


class ScannedFileTest(LookupCase):
    def test_an_organised_file_included_again_costs_one_id_lookup(self):
        with tempfile.TemporaryDirectory() as directory:
            video = Path(directory) / "Avery Hart - Morning Light (Aurora).mp4"
            video.write_bytes(b"x" * 150_000)
            video.with_suffix(".nfo").write_text(NFO.format(stashdb=STASHDB_ID, tpdb=TPDB_ID), encoding="utf-8")
            entry = main._build_file_entry(video, set(), False, {})
        self.assertEqual((entry["performers"], entry["scene_title"], entry["site"]),
                         (["Avery Hart"], "Morning Light", "Aurora"))
        result, provider = self.tpdb(entry, by_id={TPDB_ID: SCENE}, parsed=[UNRELATED], searches=[[UNRELATED]])
        self.assertEqual(provider.calls, [("id", TPDB_ID)], "no parse and no search")
        self.assertEqual(result["match"]["title"], "Morning Light")


class RenamedFileTest(PathFixture):
    """What a rename leaves behind is enough to find the scene again by its id."""

    def setUp(self):
        super().setUp()
        self.catalog = Catalog(self.root / "catalog.db")
        self.addCleanup(self.catalog.close)
        store = main._JsonStore(self.root / "match_cache.json", dict)
        for target, value in (("catalog", self.catalog), ("_match_cache_store", store),
                              ("_add_known_site", lambda *names: None)):
            patcher = mock.patch.object(main, target, value)
            patcher.start()
            self.addCleanup(patcher.stop)

    def rename_as(self, scene):
        response = self.client.post("/api/rename", json={
            "action": "move", "embed_mode": "nfo_only", "on_conflict": "fail",
            "operations": [{"old_path": str(self.video), "scene_data": scene,
                            "file_data": main._build_file_entry(self.video, set(), False, {}),
                            "template": "{scene}", "flat": True}]})
        result = response.json()["results"][0]
        self.assertTrue(result["success"], response.text)
        return Path(result["new_path"])

    def scanned(self, path):
        entry = main._build_file_entry(path, set(), False, {})
        main._annotate_catalog_states([entry])
        return entry

    def test_the_catalog_records_the_provider_the_scene_came_from(self):
        renamed = self.rename_as({"id": STASHDB_ID, "source": "stashdb", **SCENE})
        entry = self.scanned(renamed)
        self.assertEqual((entry["canonical_scene_id"], entry["canonical_source"]), (STASHDB_ID, "stashdb"))
        self.assertEqual(entry["nfo_metadata"]["scene_ids"], {"stashdb": STASHDB_ID})
        self.assertEqual(main._recorded_scene_id(entry, "stashdb"), STASHDB_ID)
        self.assertIsNone(main._recorded_scene_id(entry, "tpdb"), "the other provider is not asked about it")

    def test_the_catalog_alone_is_enough_when_the_sidecar_is_gone(self):
        renamed = self.rename_as({"id": TPDB_ID, "source": "tpdb", **SCENE})
        renamed.with_suffix(".nfo").unlink()
        entry = self.scanned(renamed)
        self.assertIsNone(entry["nfo_metadata"])
        provider = Provider(TPDBScene, by_id={TPDB_ID: SCENE}, parsed=[UNRELATED])
        with mock.patch.object(main, "tpdb", provider):
            result = asyncio.run(main._match_one_tpdb(entry, asyncio.Semaphore(1), True))
        self.assertEqual(provider.calls, [("id", TPDB_ID)])
        self.assertEqual(result["match"]["id"], TPDB_ID)

    def test_a_decision_the_user_confirmed_is_answered_before_any_id_is_asked_for(self):
        renamed = self.rename_as({"id": TPDB_ID, "source": "tpdb", **SCENE})
        entry = self.scanned(renamed)
        provider = Provider(TPDBScene, by_id={TPDB_ID: UNRELATED})

        async def match():
            return await main._cached_match(
                entry, lambda: main._match_one_tpdb(entry, asyncio.Semaphore(1), True), False, "tpdb", {})

        with mock.patch.object(main, "tpdb", provider):
            result = asyncio.run(match())
        self.assertEqual(provider.calls, [], "the rename confirmed the match; nothing is looked up")
        self.assertTrue(result["user_confirmed"])
        self.assertEqual(result["match"]["title"], "Morning Light")


class NfoIdsTest(unittest.TestCase):
    def read(self, text):
        with tempfile.TemporaryDirectory() as directory:
            nfo = Path(directory) / "scene.nfo"
            nfo.write_text(text, encoding="utf-8")
            return main._parse_nfo(nfo)

    def test_every_typed_id_is_read_and_the_first_stays_the_default(self):
        read = self.read(NFO.format(stashdb=STASHDB_ID, tpdb=TPDB_ID))
        self.assertEqual(read["scene_ids"], {"stashdb": STASHDB_ID, "tpdb": TPDB_ID})
        self.assertEqual((read["scene_id"], read["source"]), (STASHDB_ID, "stashdb"))

    def test_an_nfo_without_an_id_has_none(self):
        self.assertEqual(self.read("<movie><title>T</title></movie>")["scene_ids"], {})

    def test_a_recorded_id_is_part_of_what_a_cached_suggestion_rests_on(self):
        self.assertNotEqual(main._match_evidence(FILE), main._match_evidence(with_nfo_ids(tpdb=TPDB_ID)))


class ReadingsTest(unittest.TestCase):
    def test_the_candidates_credits_settle_how_a_name_was_meant(self):
        detection = detect(Path("/in/Aurora.24.01.12.Avery.Morning.Light.Again.XXX.1080p.mp4"))
        self.assertEqual(detection.performers, ["Avery Morning"], "the first guess is two words")
        file_data = {"site": detection.site, "performers": detection.performers,
                     "scene_title": detection.scene_title, "release_date": detection.release_date,
                     "readings": detection.readings}
        single_name = {"id": "right", "title": "Morning Light Again", "site": "Aurora",
                       "performers": ["Avery"], "release_date": "2024-01-12"}
        ranking = rank_candidates(file_data, [single_name])
        self.assertEqual(detection.readings[ranking.best.reading - 1]["performers"], ["Avery"])
        self.assertGreater(ranking.best.score.agreement, 0.99)
        without_readings = rank_candidates({**file_data, "readings": []}, [single_name])
        self.assertLess(without_readings.best.score.agreement, ranking.best.score.agreement)

    def test_the_preferred_reading_wins_when_it_fits_as_well(self):
        file_data = {**FILE, "readings": [dict(site="Aurora", performers=["Avery Hart"], scene_title="Morning Light",
                                               release_date=None)]}
        self.assertEqual(rank_candidates(file_data, [{"id": "s", **SCENE}]).best.reading, 0)


class BroadenTest(LookupCase):
    def test_a_good_first_answer_is_not_searched_again(self):
        result, provider = self.stashdb(dict(FILE), searches=[[SCENE]])
        self.assertEqual(provider.calls, [("search", "Morning Light", {"studio": "Aurora"})])
        self.assertEqual(result["match"]["title"], "Morning Light")

    def test_a_studio_that_hides_the_scene_is_dropped_once(self):
        misread = {**FILE, "site": "Avery Hart", "performers": []}
        result, provider = self.stashdb(misread, searches=[[], [SCENE]])
        self.assertEqual(provider.calls, [("search", "Morning Light", {"studio": "Avery Hart"}),
                                          ("search", "Morning Light", {})])
        self.assertEqual(result["match"]["title"], "Morning Light")

    def test_a_weak_first_answer_is_ranked_together_with_the_broader_one(self):
        result, provider = self.tpdb({**FILE, "site": "Nightfall"},
                                     searches=[[{**UNRELATED, "site": "Elsewhere"}], [SCENE]])
        self.assertEqual(provider.kinds(), ["parse", "search", "search"])
        self.assertEqual(result["match"]["title"], "Morning Light")
        self.assertEqual(result["ranking"]["considered"], 2)

    def test_with_no_studio_the_performer_is_the_one_clue(self):
        _result, provider = self.stashdb({**FILE, "site": None}, searches=[[SCENE]])
        self.assertEqual(provider.calls, [("search", "Morning Light", {"performer": "Avery Hart"})])

    def test_a_title_alone_is_searched_once(self):
        _result, provider = self.stashdb({"filename": "Morning Light.mp4", "search_text": "Morning Light"})
        self.assertEqual(provider.calls, [("search", "Morning Light", {})])

    def test_an_unsplit_release_name_is_searched_whole_without_repeating_the_performer(self):
        detection = detect(Path("/in/Aurora.24.01.12.Avery.Hart.Morning.Light.XXX.1080p.mp4"))
        file_data = {"filename": detection.original_filename, "site": None, "performers": detection.performers,
                     "scene_title": detection.scene_title, "search_text": detection.search_text}
        _result, provider = self.stashdb(file_data, searches=[[SCENE]])
        self.assertEqual(provider.calls, [("search", "Avery Hart Morning Light", {})])

    def test_a_search_that_failed_is_not_followed_by_a_broader_one(self):
        for provider_name, match in (("stashdb", self.stashdb), ("tpdb", self.tpdb)):
            for failure in ("rate_limit", "auth", "network"):
                with self.subTest(provider=provider_name, failure=failure):
                    result, provider = match(dict(FILE), searches=[[], [SCENE]], search_errors=[failure])
                    self.assertEqual(provider.kinds().count("search"), 1, "one request, not two")
                    self.assertIsNone(result["match"])
                    self.assertEqual(result["lookup_error"], failure)

    def test_a_broader_search_that_fails_is_a_failure_not_a_miss(self):
        weak = {**UNRELATED, "site": "Elsewhere"}
        for provider_name, match in (("stashdb", self.stashdb), ("tpdb", self.tpdb)):
            with self.subTest(provider=provider_name):
                result, provider = match({**FILE, "site": "Nightfall"}, searches=[[weak], []],
                                         search_errors=[None, "network"])
                self.assertEqual(provider.kinds().count("search"), 2)
                self.assertIsNone(result["match"])
                self.assertEqual(result["lookup_error"], "network", "so the row offers a retry")
                self.assertEqual([scene["title"] for scene in result["alternatives"]], ["Dark Road"],
                                 "and what the first search found is still on offer")

    def test_two_searches_that_find_nothing_good_are_a_miss(self):
        weak = {**UNRELATED, "site": "Elsewhere"}
        for provider_name, match in (("stashdb", self.stashdb), ("tpdb", self.tpdb)):
            with self.subTest(provider=provider_name):
                result, _provider = match({**FILE, "site": "Nightfall"}, searches=[[weak], []])
                self.assertNotIn("lookup_error", result)
                empty, _provider = match({**FILE, "site": "Nightfall"}, searches=[[], []])
                self.assertNotIn("lookup_error", empty)

    def test_a_name_with_no_title_is_searched_by_performer_and_date(self):
        untitled = {"filename": "2024-01-12.mp4", "search_text": "2024-01-12", "scene_title": "2024-01-12",
                    "site": None, "performers": ["Avery Hart"], "release_date": "2024-01-12"}
        _result, provider = self.stashdb(untitled, searches=[[SCENE]])
        self.assertEqual(provider.calls, [("search", "Avery Hart 2024-01-12", {})])
        _result, provider = self.tpdb(untitled, searches=[[SCENE]])
        self.assertEqual(provider.calls[-1], ("search", "Avery Hart 2024-01-12", {}))

    def test_a_name_with_no_title_uses_whatever_it_does_have(self):
        base = {"filename": "000123.mp4", "search_text": "000123", "scene_title": "000123", "site": None}
        cases = {
            "a performer only": ({**base, "performers": ["Avery Hart"]}, "Avery Hart"),
            "a date only": ({**base, "performers": [], "release_date": "2024-01-12"}, "000123"),
            "neither": ({**base, "performers": []}, "000123"),
            "a date that is not one": ({**base, "performers": ["Avery Hart"], "release_date": "2024-02-31"}, "Avery Hart"),
        }
        for label, (file_data, query) in cases.items():
            with self.subTest(case=label):
                _result, provider = self.stashdb(file_data, searches=[[SCENE]])
                self.assertEqual(provider.calls[0][1], query)

    def test_a_title_in_another_script_is_a_title(self):
        named = {"filename": "утро.mp4", "search_text": "Утро 2", "scene_title": "Утро 2", "site": None,
                 "performers": ["Avery Hart"], "release_date": "2024-01-12"}
        _result, provider = self.stashdb(named, searches=[[SCENE]])
        self.assertEqual(provider.calls[0][1], "Утро 2")

    def test_a_failed_search_is_still_reported_as_a_failure(self):
        result, _provider = self.stashdb({"filename": "Morning Light.mp4", "search_text": "Morning Light"},
                                         search_errors=["network"])
        self.assertEqual(result["lookup_error"], "network")


if __name__ == "__main__":
    unittest.main()
