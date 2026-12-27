"""A second source is asked only about rows the chosen one could not resolve, and only if switched on.

    python -m unittest tests.test_second_source

It is off by default. Turned on, a file the chosen provider has no scene for is
put to the other one; a match, a failed lookup or an unconfigured provider is
left as it is. What it costs and gains is counted.
"""

import asyncio
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

os.environ.setdefault("DATA_DIR", tempfile.mkdtemp(prefix="amm-second-source-test-"))
os.environ.setdefault("AMM_NATIVE", "1")
os.environ.setdefault("AMM_UPDATE_CHECK", "0")

from app import main  # noqa: E402
from app.api.stashdb import StashDBScene  # noqa: E402
from app.api.tpdb import TPDBScene  # noqa: E402
from tests.settled_client import SettledClient  # noqa: E402
from tests.test_scene_lookup_order import Provider  # noqa: E402

OSHASH = "00112233aabbccdd"
FILE = {"filename": "Avery Hart - Morning Light (Aurora).mp4", "oshash": OSHASH, "site": "Aurora",
        "performers": ["Avery Hart"], "scene_title": "Morning Light", "search_text": "Morning Light"}
SCENE = {"title": "Morning Light", "site": "Aurora", "performers": ["Avery Hart"],
         "release_date": "2024-01-12", "duration": 1200}
UNRELATED = {"title": "Dark Road", "site": "Elsewhere", "performers": ["Blair Reed"],
             "release_date": "2021-06-30", "duration": 3300}
NOTHING_FOUND = {"searched": {"OSHASH", "PHASH"}, "scenes": []}


class Request:
    async def is_disconnected(self):
        return False


class SecondSourceCase(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.settings = self.root / "settings.json"
        self.tpdb = Provider(TPDBScene)
        self.stashdb = Provider(StashDBScene)
        for target, value in (("_match_cache_store", main._JsonStore(self.root / "match_cache.json", dict)),
                              ("_second_source_stats", main._JsonStore(self.root / "second_source.json", dict)),
                              ("_SETTINGS_FILE", self.settings), ("_add_known_site", lambda *names: None),
                              ("tpdb", self.tpdb), ("stashdb", self.stashdb)):
            patcher = mock.patch.object(main, target, value)
            patcher.start()
            self.addCleanup(patcher.stop)

    def switch(self, on=True):
        self.settings.write_text(json.dumps({main.SECOND_SOURCE: on}))

    def match_tpdb_first(self, file_data=FILE, refresh=False):
        """One file through a TPDB match run, as the routes do it."""
        async def run():
            updates = {}
            sem = asyncio.Semaphore(5)
            first = await main._cached_match(file_data, lambda: main._match_one_tpdb(file_data, sem, True),
                                             refresh, "tpdb", updates)
            result = await main._ask_second_source(first, file_data, main._second_source_for("tpdb"), sem,
                                                   refresh, updates)
            main._match_cache_flush(updates)
            return result
        return asyncio.run(run())

    def counts(self):
        return main._second_source_counts()


class WhenAskedTest(SecondSourceCase):
    def test_it_is_off_unless_switched_on(self):
        self.stashdb.searches = [[SCENE]]
        result = self.match_tpdb_first()
        self.assertIsNone(result["match"])
        self.assertEqual(self.stashdb.calls, [], "the other provider is never asked")
        self.assertNotIn(main.SECOND_SOURCE, result)

    def test_an_unresolved_row_is_put_to_the_other_provider(self):
        self.switch()
        self.tpdb.searches = [[UNRELATED]]
        self.stashdb.searches = [[SCENE]]
        result = self.match_tpdb_first()
        self.assertEqual((result["match"]["title"], result["match"]["source"]), ("Morning Light", "stashdb"))
        self.assertEqual(result[main.SECOND_SOURCE], {"asked": "stashdb", "found": True})
        self.assertEqual([(scene["title"], scene["source"]) for scene in result["alternatives"]],
                         [("Dark Road", "tpdb")], "what the first source came closest with stays on offer")

    def test_a_match_from_the_chosen_provider_is_left_alone(self):
        self.switch()
        self.tpdb.parsed = [SCENE]
        result = self.match_tpdb_first()
        self.assertEqual(result["match"]["source"], "tpdb")
        self.assertEqual(self.stashdb.calls, [])

    def test_a_lookup_that_failed_is_not_papered_over(self):
        self.switch()
        self.tpdb.search_errors = ["network"]
        self.stashdb.searches = [[SCENE]]
        result = self.match_tpdb_first()
        self.assertEqual((result["match"], result["lookup_error"]), (None, "network"))
        self.assertEqual(self.stashdb.calls, [])

    def test_a_provider_that_is_not_configured_is_not_asked(self):
        self.switch()
        with mock.patch.object(main, "stashdb", None):
            self.assertIsNone(main._second_source_for("tpdb"))
            self.assertIsNone(self.match_tpdb_first()["match"])

    def test_it_works_the_other_way_round(self):
        self.switch()
        self.assertEqual(main._second_source_for("stashdb"), "tpdb")
        self.tpdb.parsed = [SCENE]

        async def run():
            sem = asyncio.Semaphore(5)
            first = await main._match_one_stashdb(dict(FILE), sem, NOTHING_FOUND)
            return await main._ask_second_source(first, dict(FILE), "tpdb", sem, False, {})

        result = asyncio.run(run())
        self.assertEqual(result["match"]["source"], "tpdb")

    def test_two_sources_that_find_nothing_leave_the_row_unresolved(self):
        self.switch()
        self.tpdb.searches = [[UNRELATED]]
        self.stashdb.searches = [[{**UNRELATED, "title": "Other Road"}]]
        result = self.match_tpdb_first()
        self.assertIsNone(result["match"])
        self.assertEqual(result[main.SECOND_SOURCE], {"asked": "stashdb", "found": False, "error": None})
        self.assertEqual(sorted(scene["source"] for scene in result["alternatives"]), ["stashdb", "tpdb"])

    def test_a_second_source_that_fails_says_so_and_changes_nothing_else(self):
        self.switch()
        self.stashdb.search_errors = ["rate_limit"]
        result = self.match_tpdb_first()
        self.assertIsNone(result["match"])
        self.assertEqual(result[main.SECOND_SOURCE]["error"], "rate_limit")
        self.assertNotIn("lookup_error", result, "the chosen source did answer")

    def test_field_locks_are_applied_to_what_the_second_source_finds(self):
        self.switch()
        self.stashdb.searches = [[SCENE]]
        with mock.patch.object(main, "_apply_field_choices", wraps=main._apply_field_choices) as applied:
            self.match_tpdb_first()
        self.assertIn("stashdb", [call.args[1] for call in applied.call_args_list])


class RememberedTest(SecondSourceCase):
    def setUp(self):
        super().setUp()
        self.switch()
        self.stashdb.searches = [[SCENE]]
        self.first = self.match_tpdb_first()

    def test_the_next_run_does_not_ask_the_second_source_again(self):
        asked_before = len(self.stashdb.calls)
        again = self.match_tpdb_first()
        self.assertEqual(len(self.stashdb.calls), asked_before)
        self.assertEqual(again["match"]["title"], "Morning Light")
        self.assertEqual(again[main.SECOND_SOURCE], {"asked": "stashdb", "found": True})
        self.assertEqual(self.counts()[main.SECOND_SOURCE_ASKED], 1, "a remembered answer is not an extra request")

    def test_it_counts_what_it_was_asked_and_what_it_found(self):
        self.assertEqual(self.counts(), {"asked": 1, "matched": 1, "confirmed": 0})
        unresolved = {**FILE, "oshash": "ffeeddccbbaa9988", "scene_title": "Unknown", "search_text": "Unknown"}
        self.match_tpdb_first(unresolved)
        self.assertEqual(self.counts(), {"asked": 2, "matched": 1, "confirmed": 0})

    def test_confirming_its_suggestion_is_counted_once(self):
        main._match_cache_confirm(OSHASH, self.first["match"], "stashdb")
        main._match_cache_confirm(OSHASH, self.first["match"], "stashdb")
        self.assertEqual(self.counts()[main.SECOND_SOURCE_CONFIRMED], 1)

    def test_a_confirmed_suggestion_found_again_is_not_counted_again(self):
        main._match_cache_confirm(OSHASH, self.first["match"], "stashdb")
        self.stashdb.searches, self.stashdb.calls = [[SCENE]], []   # the stand-in then gives the same scene id
        again = self.match_tpdb_first(refresh=True)   # a later run proposes the same scene once more
        self.assertEqual(again["match"]["id"], self.first["match"]["id"])
        main._match_cache_confirm(OSHASH, self.first["match"], "stashdb")
        self.assertEqual(self.counts()[main.SECOND_SOURCE_CONFIRMED], 1)

    def test_a_rename_confirms_it_too(self):
        entry = main._make_cache_entry(self.first["match"], "stashdb", 100.0, confirmed=True)
        main._match_cache_flush({OSHASH: entry})
        self.assertEqual(self.counts()[main.SECOND_SOURCE_CONFIRMED], 1)

    def test_confirming_some_other_scene_is_not_its_gain(self):
        main._match_cache_confirm(OSHASH, {"id": "something-else", "title": "Other"}, "tpdb")
        self.assertEqual(self.counts()[main.SECOND_SOURCE_CONFIRMED], 0)

    def test_once_confirmed_it_answers_whichever_source_is_chosen(self):
        main._match_cache_confirm(OSHASH, self.first["match"], "stashdb")
        asked_before = len(self.tpdb.calls)
        again = self.match_tpdb_first()
        self.assertTrue(again["user_confirmed"])
        self.assertEqual(len(self.tpdb.calls), asked_before)
        self.assertNotIn(main.SECOND_SOURCE, again)

    def test_the_counts_are_kept_across_a_restart(self):
        restarted = main._JsonStore(self.root / "second_source.json", dict)
        with mock.patch.object(main, "_second_source_stats", restarted):
            self.assertEqual(self.counts(), {"asked": 1, "matched": 1, "confirmed": 0})


class RouteTest(SecondSourceCase):
    def setUp(self):
        super().setUp()
        self.client = SettledClient(main.app)

    def test_the_setting_is_off_by_default_and_can_be_switched_both_ways(self):
        for name in ("tpdb", "stashdb"):   # saving settings talks to the real clients' budgets
            patcher = mock.patch.object(main, name, None)
            patcher.start()
            self.addCleanup(patcher.stop)
        self.assertIs(self.client.get("/api/settings").json()[main.SECOND_SOURCE], False)
        self.assertEqual(self.client.post("/api/settings", json={main.SECOND_SOURCE: True}).status_code, 200)
        self.assertIs(self.client.get("/api/settings").json()[main.SECOND_SOURCE], True)
        self.client.post("/api/settings", json={"theme": "dark"})
        self.assertIs(self.client.get("/api/settings").json()[main.SECOND_SOURCE], True, "saving something else keeps it")
        self.client.post("/api/settings", json={main.SECOND_SOURCE: False})
        self.assertIs(self.client.get("/api/settings").json()[main.SECOND_SOURCE], False)

    def test_the_settings_show_what_it_has_cost_and_gained(self):
        self.assertEqual(self.client.get("/api/settings").json()["second_source_counts"],
                         {"asked": 0, "matched": 0, "confirmed": 0})

    def test_a_match_request_and_a_match_stream_both_use_it(self):
        self.switch()
        self.stashdb.searches = [[SCENE], [SCENE]]
        matched = self.client.post("/api/match", json={"files": [FILE], "datasource": "tpdb"}).json()["matches"][0]
        self.assertEqual(matched["match"]["source"], "stashdb")

        async def stream():
            session = await main.create_match_session(main.MatchRequest(files=[FILE], datasource="tpdb", refresh=True))
            response = await main.match_stream(Request(), session["session_id"])
            return [chunk async for chunk in response.body_iterator]

        result = next(json.loads(chunk.split("data: ", 1)[1]) for chunk in asyncio.run(stream())
                      if chunk.startswith("event: result"))
        self.assertEqual(result["match"]["match"]["source"], "stashdb")
        self.assertEqual(result["match"][main.SECOND_SOURCE]["asked"], "stashdb")


if __name__ == "__main__":
    unittest.main()
